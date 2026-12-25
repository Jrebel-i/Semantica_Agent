"""Tests for S04.2 Zone A dual-model migration, parser v2, checkpoints, and stale guards."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.documents.migrator import DualModelCallError
from semantica_agent.modules.documents.models import ZoneAConceptMention, ZoneADocument
from semantica_agent.modules.documents.parser import PARSER_VERSION, parse_document_bytes
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.semantics.models import ZoneCCommit, ZoneCFile

TEST_KEK = "v1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


class _FakeDualModelClient:
    """Deterministic programmable two-stage Generate + Verify migration client."""

    def __init__(self) -> None:
        self.generate_calls: list[dict[str, Any]] = []
        self.verify_calls: list[dict[str, Any]] = []
        self.fail_generate = False
        self.fail_verify = False
        self.fabricate_physical_mapping = False
        self.force_temporal_warning = False

    def generate_structured_candidates(self, **kwargs: Any) -> dict[str, Any]:
        self.generate_calls.append(kwargs)
        if self.fail_generate:
            raise DualModelCallError(
                stage="generate",
                code="MIGRATION_GENERATE_TIMEOUT",
                message="Simulated generate gateway timeout",
            )
        candidates: list[dict[str, Any]] = [
            {
                "term": "有效订单",
                "section_id": "sec_1",
                "start_line": 2,
                "end_line": 3,
                "summary": "已出票且非测试单",
            }
        ]
        if self.fabricate_physical_mapping:
            candidates[0]["proposed_table_ref"] = "hive.fake_dw.unconfirmed_orders"
            candidates[0]["proposed_column"] = "fake_status_col"

        triage = "DISCUSSION_OR_TEMPORAL" if self.force_temporal_warning else "DEFINITIONAL"
        return {
            "candidates": candidates,
            "mentions": [
                {
                    "section_id": "sec_1",
                    "start_line": 2,
                    "end_line": 3,
                    "normalized_term": "有效订单",
                    "triage_category": triage,
                    "mention_role": "primary_def",
                    "summary_claim": "\n".join(
                        line["text"].replace("有效订单需", "有效订单须")
                        for line in kwargs["lines"]
                        if 2 <= line["line_no"] <= 3
                    )
                    or "已出票且非测试单",
                    "unresolved_terms": ["已出票"],
                    "business_domain": "机票",
                    "applicable_scope": "" if self.force_temporal_warning else "运营订单",
                    "effective_from": None,
                    "statement_type": "定义",
                    "source_authority": "self_proclaimed_official",
                }
            ],
            "pending_verification_items": [],
        }

    def verify_structured_candidates(self, **kwargs: Any) -> dict[str, Any]:
        self.verify_calls.append(kwargs)
        if self.fail_verify:
            raise DualModelCallError(
                stage="verify",
                code="MIGRATION_VERIFY_502",
                message="Simulated verify gateway 502 error",
            )
        gen = kwargs["generated_payload"]
        return {
            "status": "ok",
            "verification_diffs": [],
            "pending_verification_items": [],
            "verified_mentions": gen.get("mentions", []),
        }


def _seed_user(
    settings: Settings,
    *,
    user_id: str,
    username: str,
    role_id: str,
) -> dict[str, str]:
    engine = create_db_engine(settings.database_url)
    now = datetime.now(UTC)
    sid = f"sess_{user_id}"
    try:
        with create_session_factory(engine)() as session:
            session.add(
                IamUser(
                    user_id=user_id,
                    username=username,
                    display_name=username,
                    auth_method="password",
                    status="active",
                    role_id=role_id,
                    password_hash=hash_password("MemberPass!2026"),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                AuthSession(
                    session_id=sid,
                    user_id=user_id,
                    auth_method="password",
                    issued_at=now,
                    expires_at=now + timedelta(hours=8),
                )
            )
            session.commit()
    finally:
        engine.dispose()

    tok = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sid,
        issued_at=now,
        expires_at=now + timedelta(hours=8),
    )
    return {"Authorization": f"Bearer {tok}"}


def test_markdown_parser_v2_fences_hints_tables_and_soft_anchors() -> None:
    """Verify parser v2 protects code fences, captures outbound hints/table headers, and warns."""
    md = "\n".join(
        [
            "# 口径规范",
            "参见 [状态码速查](rules/status.md#issued) 与 《财务补充通知》。",
            "```markdown",
            "# fence_ignored_heading",
            "[ignored_link](secret.md)",
            "```",
            "| 状态码 | 含义 |",
            "| --- | --- |",
            "| ISSUED | 已出票 |",
            "~~~sql",
            "# unclosed fence stays warning",
        ]
    ).encode("utf-8")
    parsed = parse_document_bytes(
        filename="spec.md",
        raw_bytes=md,
        max_upload_bytes=1024 * 1024,
        max_uncompressed_bytes=4 * 1024 * 1024,
    )
    assert PARSER_VERSION == "zone_a_parser_v2"
    assert [s.title for s in parsed.sections] == ["口径规范"]
    assert len(parsed.outbound_hints) == 2
    assert parsed.outbound_hints[0]["kind"] == "relative_link"
    assert parsed.outbound_hints[0]["fragment"] == "issued"
    assert parsed.outbound_hints[1]["kind"] == "doc_citation"
    assert parsed.table_blocks[0]["headers"] == ["状态码", "含义"]
    assert parsed.table_blocks[0]["header_line_no"] == 7
    assert any(w["code"] == "UNCLOSED_CODE_FENCE" for w in parsed.parser_warnings)


def test_migration_timeout_boundaries(monkeypatch):
    from types import SimpleNamespace

    from pydantic import ValidationError

    from semantica_agent.modules.documents.usecases import _call_is_active

    monkeypatch.delenv("SEMANTICA_ZONE_A_MIGRATION_TIMEOUT_SECONDS", raising=False)
    assert Settings(_env_file=None).zone_a_migration_timeout_seconds == 180
    for value in (29, 901):
        with pytest.raises(ValidationError):
            Settings(zone_a_migration_timeout_seconds=value)
    now = datetime.now(UTC)
    for value in (30, 180, 600, 900):
        settings = Settings(zone_a_migration_timeout_seconds=value)
        for stage in ("generating", "verifying"):
            task = SimpleNamespace(
                stage=stage, outstanding_call_id="call", batch_plan_sha256="plan", updated_at=now
            )
            end = now + timedelta(seconds=value + 60)
            assert _call_is_active(task, end - timedelta(seconds=1), timeout_seconds=value)
            assert not _call_is_active(task, end, timeout_seconds=value)
            task.batch_plan_sha256 = None
            assert not _call_is_active(task, now, timeout_seconds=value)
        assert settings.zone_a_migration_timeout_seconds == value


def test_migration_lease_matches_heartbeat(migrated_settings_factory, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from semantica_agent.modules.jobs import usecases as jobs

    settings, _ = migrated_settings_factory()
    job = SimpleNamespace(kind="zone_a.migrate", state="queued", job_id="job", attempt=1)
    job.lease_token = "lease"
    session = Mock()
    session.get.return_value = job
    monkeypatch.setattr(jobs, "create_session_factory", lambda engine: lambda: nullcontext(session))
    claim = Mock(return_value=job)
    heartbeat = Mock(side_effect=lambda *args: nullcontext())
    monkeypatch.setattr(jobs, "claim_job", claim)
    monkeypatch.setattr(jobs, "job_heartbeat", heartbeat)
    monkeypatch.setattr(jobs, "complete_job", lambda *args, **kwargs: True)
    for timeout, lease, expected in ((180, 30, 240), (600, 30, 660), (600, 800, 800)):
        settings.zone_a_migration_timeout_seconds = timeout
        handler = Mock(return_value=jobs.JobExecutionOutcome(status="succeeded"))
        outcome = jobs.run_claimed_job(
            None, job.job_id, handlers={job.kind: handler}, settings=settings, lease_seconds=lease
        )
        assert outcome == "succeeded"
        assert claim.call_args.kwargs["lease_seconds"] == expected
        heartbeat.assert_called_with(None, job, expected)


def test_dual_model_migration_checkpoints_warnings_stale_guard_and_l03(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Verify Platform SK isolation, resume checkpoints, warning preservation, stale guard, L03."""
    base_settings, _db_path = migrated_settings_factory()
    settings = base_settings.model_copy(
        update={
            "credential_master_keys": TEST_KEK,
            "credential_active_key_version": "v1",
        }
    )
    engine = create_db_engine(settings.database_url)
    try:
        bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
    finally:
        engine.dispose()

    fake_client = _FakeDualModelClient()
    settings.zone_a_migration_timeout_seconds = 600
    app = create_app(settings)
    assert app.state.zone_a_migration_client._timeout == 600
    app.state.zone_a_migration_client = fake_client

    with TestClient(app) as client:
        tok = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        ).json()["data"]["access_token"]
        admin_h = {"Authorization": f"Bearer {tok}"}

        maint_h = _seed_user(settings, user_id="usr_maint", username="maint", role_id="maintainer")

        # Pure-knowledge project (L03) + warehouse project
        assert (
            client.post(
                "/api/v1/projects",
                headers=admin_h,
                json={
                    "id": "proj_kb",
                    "name": "纯知识项目",
                    "type": "knowledge_only",
                    "initial_members": [{"user_id": "usr_maint", "role_id": "maintainer"}],
                },
            ).status_code
            == 201
        )

        # Bind personal LiteLLM SK for maintainer, while Platform SK is STILL missing -> must fail!
        assert (
            client.put(
                "/api/v1/me/credentials/litellm-sk",
                headers=maint_h,
                json={"api_key": "sk-personal-never-used-by-s04"},
            ).status_code
            == 200
        )

        md_v1 = (
            b"# \xe8\xae\xa2\xe5\x8d\x95\xe5\x8f\xa3\xe5\xbe\x84\n"
            b"\xe6\x9c\x89\xe6\x95\x88\xe8\xae\xa2\xe5\x8d\x95\xe9\x9c\x80\xe5\xb7\xb2\xe5\x87\xba\xe7\xa5\xa8\xe4\xb8\x94\xe9\x9d\x9e\xe6\xb5\x8b\xe8\xaf\x95\xe5\x8d\x95\xe3\x80\x82\n"
            b"\xe8\xaf\xa6\xe8\xa7\x81 [status](rules/status.md#ok)\n"
        )
        up1 = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=maint_h,
            data={"folder_path": "core"},
            files=[("files", ("order_rule.md", md_v1, "text/markdown"))],
        )
        assert up1.status_code == 200
        doc_id = up1.json()["data"]["items"][0]["doc_id"]
        v1_id = up1.json()["data"]["items"][0]["version_id"]
        task1_id = up1.json()["data"]["items"][0]["task_id"]

        # Running without Platform SK -> fails at platform_sk, ZERO model calls!
        r_no_plat = client.post(
            f"/api/v1/knowledge/proj_kb/zone-a/migration-tasks/{task1_id}/run",
            headers=maint_h,
        )
        assert r_no_plat.status_code == 412
        assert len(fake_client.generate_calls) == 0

        # Configure Platform model gateway + Platform SK
        assert (
            client.put(
                "/api/v1/admin/platform-sk",
                headers=admin_h,
                json={
                    "base_url": "https://litellm-gateway.internal.corp/v1",
                    "api_key": "sk-platform-only-key-9999",
                    "secret_action": "replace",
                    "default_distill_model": "qwen-plus",
                    "default_verify_model": "qwen-max",
                    "expected_version": 1,
                },
            ).status_code
            == 200
        )

        # Retry task 1 and run dual-model migration (v1 happy path)
        assert (
            client.post(
                f"/api/v1/knowledge/proj_kb/zone-a/migration-tasks/{task1_id}/retry",
                headers=maint_h,
            ).status_code
            == 200
        )
        r_run1 = client.post(
            f"/api/v1/knowledge/proj_kb/zone-a/migration-tasks/{task1_id}/run",
            headers=maint_h,
        )
        assert r_run1.status_code == 200
        t1_data = r_run1.json()["data"]
        assert t1_data["status"] == "migrating"
        assert t1_data["stage"] == "staged_candidate"
        assert t1_data["completed_stages"] == ["generated", "verified"]
        assert t1_data["requires_human_review"] is True
        assert len(fake_client.generate_calls) == 1
        assert len(fake_client.verify_calls) == 1

        from test_document_snapshots import confirm

        confirm(client, settings, t1_data, maint_h)
        # Confirm published_version_id=v1, mentions stripped self-authority, zero Zone C writes
        d1 = client.get(
            f"/api/v1/knowledge/proj_kb/zone-a/documents/{doc_id}",
            headers=maint_h,
        ).json()["data"]
        assert d1["published_version_id"] == v1_id
        assert len(d1["mentions"]) == 1
        assert d1["mentions"][0]["source_authority"] is None
        assert len(d1["outbound_hints"]) == 1

        engine = create_db_engine(settings.database_url)
        try:
            with create_session_factory(engine)() as session:
                assert (
                    session.scalar(
                        select(func.count(ZoneCFile.file_id)).where(
                            ZoneCFile.project_id == "proj_kb"
                        )
                    )
                    == 0
                )
                assert (
                    session.scalar(
                        select(func.count(ZoneCCommit.commit_id)).where(
                            ZoneCCommit.project_id == "proj_kb"
                        )
                    )
                    == 0
                )
                assert (
                    session.scalar(
                        select(func.count(ZoneAConceptMention.mention_id)).where(
                            ZoneAConceptMention.version_id == v1_id
                        )
                    )
                    == 1
                )
        finally:
            engine.dispose()

        # Upload v2: simulate Verify stage failure, then retry & resume WITHOUT re-running Generate!
        md_v2 = md_v1 + "\n# 新增补充\n测试规则\n".encode()
        up2 = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=maint_h,
            data={"folder_path": "core"},
            files=[("files", ("order_rule.md", md_v2, "text/markdown"))],
        )
        v2_id = up2.json()["data"]["items"][0]["version_id"]
        task2_id = up2.json()["data"]["items"][0]["task_id"]

        fake_client.fail_verify = True
        r_v2_fail = client.post(
            f"/api/v1/knowledge/proj_kb/zone-a/migration-tasks/{task2_id}/run",
            headers=maint_h,
        )
        assert r_v2_fail.status_code == 200
        assert r_v2_fail.json()["data"]["status"] == "failed"
        assert r_v2_fail.json()["data"]["failure_stage"] == "verify"
        assert r_v2_fail.json()["data"]["completed_stages"] == ["generated"]
        assert len(fake_client.generate_calls) == 2

        # v1 remains published_version_id while v2 failed
        d_mid = client.get(
            f"/api/v1/knowledge/proj_kb/zone-a/documents/{doc_id}",
            headers=maint_h,
        ).json()["data"]
        assert d_mid["published_version_id"] == v1_id

        # Retry + resume v2 cleanly without re-calling Generate (generate_calls stays 2)!
        # Note: v2 reuses persisted Stage 1 checkpoint (advancing published_version_id to v2),
        # while fabricate_physical_mapping/force_temporal_warning hit fresh v3 next.
        settings.zone_a_migration_timeout_seconds = 180
        fake_client.fail_verify = False
        fake_client.fabricate_physical_mapping = True
        fake_client.force_temporal_warning = True
        assert (
            client.post(
                f"/api/v1/knowledge/proj_kb/zone-a/migration-tasks/{task2_id}/retry",
                headers=maint_h,
            ).status_code
            == 200
        )
        r_v2_resume = client.post(
            f"/api/v1/knowledge/proj_kb/zone-a/migration-tasks/{task2_id}/run",
            headers=maint_h,
        )
        assert r_v2_resume.status_code == 200
        assert r_v2_resume.json()["data"]["status"] == "migrating"
        confirm(client, settings, r_v2_resume.json()["data"], maint_h)
        assert len(fake_client.generate_calls) == 2
        assert len(fake_client.verify_calls) == 3

        # Upload v3 and test fabricated mapping stripping + independent `is_deprecated` flag
        md_v3 = (
            md_v2 + b"\n## v3\n\xe5\xb7\xb2\xe5\x87\xba\xe7\xa5\xa8\xe8\xa7\x84\xe5\x88\x99 v3\n"
        )
        up3 = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=maint_h,
            data={"folder_path": "core"},
            files=[("files", ("order_rule.md", md_v3, "text/markdown"))],
        )
        v3_id = up3.json()["data"]["items"][0]["version_id"]
        task3_id = up3.json()["data"]["items"][0]["task_id"]

        r_v3_warn = client.post(
            f"/api/v1/knowledge/proj_kb/zone-a/migration-tasks/{task3_id}/run",
            headers=maint_h,
        )
        assert r_v3_warn.status_code == 200
        assert r_v3_warn.json()["data"]["status"] == "verify_warning"

        d_warn = client.get(
            f"/api/v1/knowledge/proj_kb/zone-a/documents/{doc_id}?version_id={v3_id}",
            headers=maint_h,
        ).json()["data"]
        assert d_warn["published_version_id"] == v2_id
        assert len(d_warn["pending_verification_items"]) >= 1
        assert "proposed_table_ref" not in d_warn["structured_candidates"][0]
        diff_codes = {d["code"] for d in d_warn["verification_diffs"]}
        assert {"FABRICATED_MAPPING_BLOCKED", "TEMPORAL_OR_SCOPE_AMBIGUOUS"} <= diff_codes

        # Independent `is_deprecated` toggle MUST NOT clobber `verify_warning` status
        r_dep = client.patch(
            f"/api/v1/knowledge/proj_kb/zone-a/documents/{doc_id}/flags",
            headers=maint_h,
            json={"is_deprecated": True},
        )
        assert r_dep.status_code == 200
        assert r_dep.json()["data"]["is_deprecated"] is True
        assert r_dep.json()["data"]["migration_status"] == "verify_warning"

        # Stale-task guard: upload v4 so v3 becomes older, then retry+run task3 -> stale_ignored!
        md_v4 = md_v3 + b"\n## v4\n\xe6\x9c\x80\xe6\x96\xb0 v4\n"
        up4 = client.post(
            "/api/v1/knowledge/proj_kb/zone-a/documents",
            headers=maint_h,
            data={"folder_path": "core"},
            files=[("files", ("order_rule.md", md_v4, "text/markdown"))],
        )
        v4_id = up4.json()["data"]["items"][0]["version_id"]

        fake_client.fabricate_physical_mapping = False
        fake_client.force_temporal_warning = False
        client.post(
            f"/api/v1/knowledge/proj_kb/zone-a/migration-tasks/{task3_id}/retry",
            headers=maint_h,
        )
        r_stale = client.post(
            f"/api/v1/knowledge/proj_kb/zone-a/migration-tasks/{task3_id}/run",
            headers=maint_h,
        )
        assert r_stale.status_code == 200
        assert r_stale.json()["data"]["stale_ignored"] is True
        assert r_stale.json()["data"]["stage"] == "stale_ignored"

        # Verify v4 doc status & published_version_id (v2) were NOT overwritten by stale task3!
        engine = create_db_engine(settings.database_url)
        try:
            with create_session_factory(engine)() as session:
                doc_row = session.get(ZoneADocument, doc_id)
                assert doc_row is not None
                assert doc_row.latest_version_id == v4_id
                assert doc_row.migration_status == "pending"
                assert doc_row.published_version_id == v2_id
        finally:
            engine.dispose()
