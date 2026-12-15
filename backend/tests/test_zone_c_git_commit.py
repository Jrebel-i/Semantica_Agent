"""Tests for Issue #36: idempotent atomic Zone C Git commits, recovery, and conflict guards."""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.distillation import usecases as review
from semantica_agent.modules.distillation.models import (
    DistillationDecision,
    DistillationProposal,
    DistillationRevision,
)
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import (
    bootstrap_admin_user,
    resolve_authenticated_session,
)
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter, resolve_project_git_repo
from semantica_agent.modules.semantics.models import ZoneCCommitRun, ZoneCFile
from semantica_agent.modules.semantics.usecases import (
    CommitApprovedRevisionInput,
    commit_approved_revision,
    commit_zone_c_file_baseline,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
INIT_C_ZONE = REPO_ROOT / "init" / "c_zone"


def _seed_user_headers(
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

    token = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sid,
        issued_at=now,
        expires_at=now + timedelta(hours=8),
    )
    return {"Authorization": f"Bearer {token}"}


def _bootstrap_admin_headers(client: TestClient, settings: Settings) -> tuple[str, dict[str, str]]:
    engine = create_db_engine(settings.database_url)
    try:
        admin_res = bootstrap_admin_user(
            engine,
            username="git-admin",
            password="AdminPass!2026",
            display_name="Git Admin",
        )
    finally:
        engine.dispose()

    login = client.post(
        "/api/v1/auth/admin/login",
        json={"username": "git-admin", "password": "AdminPass!2026"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["data"]["access_token"]
    return admin_res.user_id, {"Authorization": f"Bearer {token}"}


def _create_project(
    client: TestClient,
    headers: dict[str, str],
    *,
    project_id: str,
    admin_user_id: str,
) -> None:
    res = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "id": project_id,
            "name": f"Project {project_id}",
            "type": "warehouse",
            "initial_members": [{"user_id": admin_user_id, "role_id": "admin"}],
        },
    )
    assert res.status_code == 201, res.text


def _air_docs() -> dict[str, str]:
    return {
        "ontology/air.yaml": (INIT_C_ZONE / "ontology/air.yaml").read_text(encoding="utf-8"),
        "mappings/air.mapping.yaml": (INIT_C_ZONE / "mappings/air.mapping.yaml").read_text(
            encoding="utf-8"
        ),
        "semantic/air.yaml": (INIT_C_ZONE / "semantic/air.yaml").read_text(encoding="utf-8"),
    }


def _git_count(repo_dir: Path) -> int:
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-list", "--count", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(res.stdout.strip())


def test_atomic_multifile_git_commit_idempotency_and_approval_guards(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Verify real atomic Git commit, S11 outbox & reopen cancellation, RBAC, and replay."""
    settings, _ = migrated_settings_factory()
    app = create_app(settings)

    with TestClient(app) as client:
        admin_uid, admin_h = _bootstrap_admin_headers(client, settings)
        viewer_h = _seed_user_headers(
            settings, user_id="usr_git_view", username="git-viewer", role_id="user"
        )
        _create_project(client, admin_h, project_id="proj_air", admin_user_id=admin_uid)
        _create_project(client, admin_h, project_id="proj_other", admin_user_id=admin_uid)

        base_docs = _air_docs()
        engine = create_db_engine(settings.database_url)
        try:
            for path, yaml_text in base_docs.items():
                commit_zone_c_file_baseline(
                    engine,
                    "proj_air",
                    file_path=path,
                    yaml_content=yaml_text,
                    actor_user_id=admin_uid,
                    zone_c_git_root=settings.resolved_zone_c_git_root,
                )
        finally:
            engine.dispose()

        repo_dir = resolve_project_git_repo(
            "proj_air",
            zone_c_git_root=settings.resolved_zone_c_git_root,
            database_url=settings.database_url,
        )
        assert _git_count(repo_dir) == 3

        # Propose coordinated update across ALL 3 layers (ontology + mapping + semantic)
        ont_v2 = base_docs["ontology/air.yaml"].replace(
            "两位大写字母或数字编码", "两位大写IATA航司代码"
        )
        map_v2 = base_docs["mappings/air.mapping.yaml"].replace(
            "filter_predicate: \"os_type = 'android'\"",
            "filter_predicate: \"os_type = 'android' AND net_amount IS NOT NULL\"",
        )
        sem_v2 = base_docs["semantic/air.yaml"].replace(
            "按票面销售扣减退票金额", "按实收票款扣减退票与税费"
        )

        r_prop = client.post(
            "/api/v1/distillation/proj_air/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "Coordinated 3-layer air update",
                "files": [
                    {
                        "file_path": "ontology/air.yaml",
                        "operation": "update",
                        "yaml_content": ont_v2,
                    },
                    {
                        "file_path": "mappings/air.mapping.yaml",
                        "operation": "update",
                        "yaml_content": map_v2,
                    },
                    {
                        "file_path": "semantic/air.yaml",
                        "operation": "update",
                        "yaml_content": sem_v2,
                    },
                ],
                "evidence_refs": ["doc_air@v2#L1-L20"],
            },
        )
        assert r_prop.status_code == 200, r_prop.text
        prop = r_prop.json()["data"]
        pid = prop["proposal_id"]

        # 1. Admin CANNOT commit before S11 approval
        r_unapproved = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits",
            headers=admin_h,
            json={"proposal_id": pid, "revision": 1},
        )
        assert r_unapproved.status_code == 409
        assert r_unapproved.json()["code"] == "SEMANTIC_APPROVAL_REQUIRED"
        assert _git_count(repo_dir) == 3

        # Viewer RBAC rejected & cross-project access rejected
        assert (
            client.post(
                "/api/v1/knowledge/proj_air/zone-c/commits",
                headers=viewer_h,
                json={"proposal_id": pid, "revision": 1},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/knowledge/proj_other/zone-c/commits",
                headers=admin_h,
                json={"proposal_id": pid, "revision": 1},
            ).status_code
            == 409
        )

        # Approve rev 1 -> queues BackgroundJob + ZoneCCommitRun without writing Git
        r_approve_1 = client.post(
            f"/api/v1/distillation/proj_air/items/{pid}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": prop["manifest_sha256"],
            },
        )
        assert r_approve_1.status_code == 200, r_approve_1.text
        approved_1 = r_approve_1.json()["data"]
        assert approved_1["commit_status"] == "queued"
        assert approved_1["commit_job_id"]
        assert _git_count(repo_dir) == 3

        # Reopen after approval -> cancels old commit job & supersedes run, blocking rev 1 commit
        r_reopen = client.post(
            f"/api/v1/distillation/proj_air/items/{pid}/reopen",
            headers=admin_h,
            json={"expected_revision": 1, "comment": "Need wording tweak before commit"},
        )
        assert r_reopen.status_code == 200, r_reopen.text
        reopened = r_reopen.json()["data"]
        assert reopened["current_revision"] == 2
        assert reopened["commit_status"] is None

        r_old_rev = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits",
            headers=admin_h,
            json={"proposal_id": pid, "revision": 1},
        )
        assert r_old_rev.status_code == 409
        assert r_old_rev.json()["code"] == "SEMANTIC_APPROVAL_REQUIRED"

        # Single-file PUT still forbidden on multi-file proposals
        r_put_blocked = client.put(
            "/api/v1/knowledge/proj_air/zone-c/files",
            headers=admin_h,
            json={
                "file_path": "ontology/air.yaml",
                "yaml_content": ont_v2,
                "commit_message": "try single put",
                "proposal_id": pid,
                "revision": 2,
            },
        )
        assert r_put_blocked.status_code == 409
        assert r_put_blocked.json()["code"] == "MULTIFILE_REVISION_REQUIRES_ATOMIC_COMMIT"

        # Re-approve rev 2 -> commit with tampered manifest rejected (409 MANIFEST_HASH_MISMATCH)
        r_approve_2 = client.post(
            f"/api/v1/distillation/proj_air/items/{pid}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 2,
                "expected_manifest_sha256": reopened["manifest_sha256"],
            },
        )
        assert r_approve_2.status_code == 200
        r_bad_manifest = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits",
            headers=admin_h,
            json={
                "proposal_id": pid,
                "revision": 2,
                "expected_manifest_sha256": "0" * 64,
            },
        )
        assert r_bad_manifest.status_code == 409
        assert r_bad_manifest.json()["code"] == "MANIFEST_HASH_MISMATCH"
        assert _git_count(repo_dir) == 3

        # 2. Execute atomic 3-file commit to Git + idempotent replay
        r_commit = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits",
            headers=admin_h,
            json={
                "proposal_id": pid,
                "revision": 2,
                "expected_manifest_sha256": reopened["manifest_sha256"],
                "commit_message": "feat: atomic 3-layer air update",
            },
        )
        assert r_commit.status_code == 200, r_commit.text
        c_data = r_commit.json()["data"]
        assert c_data["status"] == "committed"
        assert c_data["idempotent_replay"] is False
        assert c_data["recovered_from_git"] is False
        assert len(c_data["commit_sha"]) == 40
        assert c_data["build_job_id"]
        assert _git_count(repo_dir) == 4

        # Inspect real Git HEAD commit on disk: all 3 files + exact trailers in ONE commit
        adapter = ZoneCGitAdapter(repo_dir)
        head = adapter.inspect_head_commit()
        assert head is not None
        assert head.commit_sha == c_data["commit_sha"]
        assert head.parent_sha == c_data["parent_commit_sha"]
        assert head.trailers["Semantica-Project"] == "proj_air"
        assert head.trailers["Semantica-Proposal"] == pid
        assert head.trailers["Semantica-Revision"] == "2"
        assert head.trailers["Semantica-Manifest-SHA256"] == reopened["manifest_sha256"]
        assert not head.has_non_zone_c_changes
        assert set(head.changed_files.keys()) == {
            "ontology/air.yaml",
            "mappings/air.mapping.yaml",
            "semantic/air.yaml",
        }

        # Idempotent replay returns identical commit_sha & build_job_id without a 5th commit
        r_replay = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits",
            headers=admin_h,
            json={"proposal_id": pid, "revision": 2},
        )
        assert r_replay.status_code == 200
        replay_data = r_replay.json()["data"]
        assert replay_data["idempotent_replay"] is True
        assert replay_data["commit_sha"] == c_data["commit_sha"]
        assert replay_data["build_job_id"] == c_data["build_job_id"]
        assert _git_count(repo_dir) == 4

        # GET /zone-c/commits lists run + current_head
        r_list = client.get(
            f"/api/v1/knowledge/proj_air/zone-c/commits?proposal_id={pid}",
            headers=admin_h,
        )
        assert r_list.status_code == 200
        assert r_list.json()["data"]["current_head"] == c_data["commit_sha"]
        assert len(r_list.json()["data"]["items"]) == 2  # rev 1 superseded + rev 2 committed

        # Verify single deduplicated S07 build job and updated Project.git_head in DB
        engine = create_db_engine(settings.database_url)
        try:
            with create_session_factory(engine)() as session:
                proj = session.get(Project, "proj_air")
                assert proj is not None and proj.git_head == c_data["commit_sha"]
                s07_jobs = (
                    session.query(BackgroundJob)
                    .filter_by(
                        project_id="proj_air",
                        kind="s07_build",
                        dedupe_key=f"s07_build:proj_air:{c_data['commit_sha']}",
                    )
                    .all()
                )
                assert len(s07_jobs) == 1
        finally:
            engine.dispose()


def test_crash_recovery_reconcile_and_tamper_mismatch_rejection(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Crash after Git write-back reconciles DB safely once; forged trailers are rejected."""
    settings, _ = migrated_settings_factory()
    app = create_app(settings)

    with TestClient(app) as client:
        admin_uid, admin_h = _bootstrap_admin_headers(client, settings)
        _create_project(client, admin_h, project_id="proj_air", admin_user_id=admin_uid)
        base_docs = _air_docs()

        engine = create_db_engine(settings.database_url)
        try:
            for path, yaml_text in base_docs.items():
                commit_zone_c_file_baseline(
                    engine,
                    "proj_air",
                    file_path=path,
                    yaml_content=yaml_text,
                    actor_user_id=admin_uid,
                    zone_c_git_root=settings.resolved_zone_c_git_root,
                )
        finally:
            engine.dispose()

        repo_dir = resolve_project_git_repo(
            "proj_air",
            zone_c_git_root=settings.resolved_zone_c_git_root,
            database_url=settings.database_url,
        )

        ont_v2 = base_docs["ontology/air.yaml"].replace(
            "两位大写字母或数字编码", "两位大写数字IATA编码"
        )
        r_prop = client.post(
            "/api/v1/distillation/proj_air/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "Crash Recovery Test",
                "files": [
                    {
                        "file_path": "ontology/air.yaml",
                        "operation": "update",
                        "yaml_content": ont_v2,
                    },
                    {
                        "file_path": "mappings/air.mapping.yaml",
                        "operation": "update",
                        "yaml_content": base_docs["mappings/air.mapping.yaml"],
                    },
                ],
                "evidence_refs": ["doc_air@v2#L1-L5"],
            },
        )
        prop = r_prop.json()["data"]
        pid = prop["proposal_id"]

        r_app = client.post(
            f"/api/v1/distillation/proj_air/items/{pid}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": prop["manifest_sha256"],
            },
        )
        assert r_app.status_code == 200

        # Simulate process crash immediately after Git commit succeeds, BEFORE DB writeback
        engine = create_db_engine(settings.database_url)
        try:
            actor_session = resolve_authenticated_session(
                engine,
                settings,
                admin_h["Authorization"].split(" ", 1)[1],
            )

            def _crash_hook(_new_sha: str) -> None:
                raise RuntimeError("SIMULATED_CRASH_AFTER_GIT_BEFORE_DB")

            with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_GIT_BEFORE_DB"):
                commit_approved_revision(
                    engine,
                    "proj_air",
                    CommitApprovedRevisionInput(proposal_id=pid, revision=1),
                    actor=actor_session,
                    request_id="req_crash_1",
                    zone_c_git_root=settings.resolved_zone_c_git_root,
                    after_git_commit_hook=_crash_hook,
                )

            # Confirm Git advanced to 4 commits while DB still has pre-crash state
            assert _git_count(repo_dir) == 4
            with create_session_factory(engine)() as session:
                p_row = session.get(DistillationProposal, pid)
                assert p_row is not None and p_row.commit_status == "queued"
                assert (
                    session.query(BackgroundJob)
                    .filter_by(project_id="proj_air", kind="s07_build")
                    .count()
                    == 0
                )
        finally:
            engine.dispose()

        # Reconcile recovers from HEAD without creating a 5th Git commit
        r_reconcile = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits/reconcile",
            headers=admin_h,
            json={"proposal_id": pid, "revision": 1},
        )
        assert r_reconcile.status_code == 200, r_reconcile.text
        rec_data = r_reconcile.json()["data"]
        assert rec_data["status"] == "committed"
        assert rec_data["recovered_from_git"] is True
        assert rec_data["build_job_id"]
        assert _git_count(repo_dir) == 4

        engine = create_db_engine(settings.database_url)
        try:
            with create_session_factory(engine)() as session:
                s07_jobs = (
                    session.query(BackgroundJob)
                    .filter_by(project_id="proj_air", kind="s07_build")
                    .all()
                )
                assert len(s07_jobs) == 1
                proj = session.get(Project, "proj_air")
                assert proj is not None and proj.git_head == rec_data["commit_sha"]
        finally:
            engine.dispose()

        # Forged/tampered commit claiming next proposal revision with mismatched content is rejected
        ont_v3 = ont_v2.replace("两位大写数字IATA编码", "两位IATA编码v3")
        r_prop2 = client.post(
            "/api/v1/distillation/proj_air/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "Tamper Detection Test",
                "files": [
                    {
                        "file_path": "ontology/air.yaml",
                        "operation": "update",
                        "yaml_content": ont_v3,
                    }
                ],
                "evidence_refs": ["doc_air@v2#L1-L5"],
            },
        )
        prop2 = r_prop2.json()["data"]
        pid2 = prop2["proposal_id"]
        assert (
            client.post(
                f"/api/v1/distillation/proj_air/items/{pid2}/decide",
                headers=admin_h,
                json={
                    "action": "approve",
                    "expected_revision": 1,
                    "expected_manifest_sha256": prop2["manifest_sha256"],
                },
            ).status_code
            == 200
        )

        # Write a rogue commit directly to HEAD with matching trailers but altered file bytes
        adapter = ZoneCGitAdapter(repo_dir)
        adapter.commit_files_atomically(
            files=[("ontology/air.yaml", ont_v3 + "\n# tampered externally\n")],
            commit_message="forged commit",
            trailers={
                "Semantica-Project": "proj_air",
                "Semantica-Proposal": pid2,
                "Semantica-Revision": "1",
                "Semantica-Manifest-SHA256": prop2["manifest_sha256"],
                "Semantica-Evidence-SHA256": prop2["evidence_sha256"],
            },
        )
        r_mismatch = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits/reconcile",
            headers=admin_h,
            json={"proposal_id": pid2, "revision": 1},
        )
        assert r_mismatch.status_code == 409
        assert r_mismatch.json()["code"] == "COMMIT_RECONCILE_MISMATCH"


def test_concurrent_baseline_drift_conflict_preserves_draft_and_allows_rebase(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Two proposals on same baseline: first commits, second fails keeping manual edits."""
    settings, _ = migrated_settings_factory()
    app = create_app(settings)

    with TestClient(app) as client:
        admin_uid, admin_h = _bootstrap_admin_headers(client, settings)
        _create_project(client, admin_h, project_id="proj_air", admin_user_id=admin_uid)
        base_docs = _air_docs()

        engine = create_db_engine(settings.database_url)
        try:
            for path, yaml_text in base_docs.items():
                commit_zone_c_file_baseline(
                    engine,
                    "proj_air",
                    file_path=path,
                    yaml_content=yaml_text,
                    actor_user_id=admin_uid,
                    zone_c_git_root=settings.resolved_zone_c_git_root,
                )
        finally:
            engine.dispose()

        repo_dir = resolve_project_git_repo(
            "proj_air",
            zone_c_git_root=settings.resolved_zone_c_git_root,
            database_url=settings.database_url,
        )

        # Proposal A and Proposal B start from the SAME HEAD
        ont_a = base_docs["ontology/air.yaml"].replace("出票承运人", "出票方航司")
        ont_b = base_docs["ontology/air.yaml"].replace("主飞承运人", "实际执飞航司")

        prop_a = client.post(
            "/api/v1/distillation/proj_air/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "User A Edit",
                "files": [
                    {"file_path": "ontology/air.yaml", "operation": "update", "yaml_content": ont_a}
                ],
                "evidence_refs": ["doc_a#1"],
            },
        ).json()["data"]
        prop_b = client.post(
            "/api/v1/distillation/proj_air/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "User B Edit",
                "files": [
                    {"file_path": "ontology/air.yaml", "operation": "update", "yaml_content": ont_b}
                ],
                "evidence_refs": ["doc_b#1"],
            },
        ).json()["data"]

        # Approve both before either commits
        assert (
            client.post(
                f"/api/v1/distillation/proj_air/items/{prop_a['proposal_id']}/decide",
                headers=admin_h,
                json={
                    "action": "approve",
                    "expected_revision": 1,
                    "expected_manifest_sha256": prop_a["manifest_sha256"],
                },
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/v1/distillation/proj_air/items/{prop_b['proposal_id']}/decide",
                headers=admin_h,
                json={
                    "action": "approve",
                    "expected_revision": 1,
                    "expected_manifest_sha256": prop_b["manifest_sha256"],
                },
            ).status_code
            == 200
        )

        # User A commits first -> succeeds (commit #4)
        r_commit_a = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits",
            headers=admin_h,
            json={"proposal_id": prop_a["proposal_id"], "revision": 1},
        )
        assert r_commit_a.status_code == 200
        sha_a = r_commit_a.json()["data"]["commit_sha"]
        assert _git_count(repo_dir) == 4

        # User B commit -> 409 BASE_COMMIT_STALE, no 5th commit, manual content intact
        r_commit_b = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits",
            headers=admin_h,
            json={"proposal_id": prop_b["proposal_id"], "revision": 1},
        )
        assert r_commit_b.status_code == 409
        assert r_commit_b.json()["code"] == "BASE_COMMIT_STALE"
        assert _git_count(repo_dir) == 4

        # Confirm User B proposal reset to pending_review, conflict recorded, and YAML preserved
        b_after = client.get(
            f"/api/v1/distillation/proj_air/items/{prop_b['proposal_id']}",
            headers=admin_h,
        ).json()["data"]
        assert b_after["status"] == "pending_review"
        assert b_after["approved_revision"] is None
        assert b_after["commit_status"] == "conflict"
        assert b_after["commit_error_code"] == "BASE_COMMIT_STALE"
        assert "实际执飞航司" in b_after["files"][0]["yaml_content"]

        # Confirm conflict history & live file still holds User A's committed content
        engine = create_db_engine(settings.database_url)
        try:
            with create_session_factory(engine)() as session:
                zcf = (
                    session.query(ZoneCFile)
                    .filter_by(project_id="proj_air", file_path="ontology/air.yaml")
                    .one()
                )
                assert zcf.commit_sha == sha_a
                assert "出票方航司" in zcf.yaml_content
                decs = (
                    session.query(DistillationDecision)
                    .filter_by(proposal_id=prop_b["proposal_id"])
                    .all()
                )
                assert [d.action for d in decs] == ["approve", "commit_conflict"]
                run_b = (
                    session.query(ZoneCCommitRun)
                    .filter_by(proposal_id=prop_b["proposal_id"], revision=1)
                    .one()
                )
                assert run_b.status == "conflict"
        finally:
            engine.dispose()

        # User B rebases onto new HEAD, saves rev 2, re-approves & commits cleanly
        merged_ont = ont_a.replace("主飞承运人", "实际执飞航司")
        r_b_patch = client.patch(
            f"/api/v1/distillation/proj_air/items/{prop_b['proposal_id']}/draft",
            headers=admin_h,
            json={
                "expected_revision": 1,
                "files": [
                    {
                        "file_path": "ontology/air.yaml",
                        "operation": "update",
                        "yaml_content": merged_ont,
                    }
                ],
                "summary_note": "Rebased onto User A commit",
            },
        )
        assert r_b_patch.status_code == 200
        b_rev2 = r_b_patch.json()["data"]
        assert b_rev2["base_c_commit"] == sha_a

        assert (
            client.post(
                f"/api/v1/distillation/proj_air/items/{prop_b['proposal_id']}/decide",
                headers=admin_h,
                json={
                    "action": "approve",
                    "expected_revision": 2,
                    "expected_manifest_sha256": b_rev2["manifest_sha256"],
                },
            ).status_code
            == 200
        )
        r_commit_b2 = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits",
            headers=admin_h,
            json={"proposal_id": prop_b["proposal_id"], "revision": 2},
        )
        assert r_commit_b2.status_code == 200
        assert r_commit_b2.json()["data"]["status"] == "committed"
        assert _git_count(repo_dir) == 5
        assert _air_docs  # unused sentinel suppressed


ZONE = "/api/v1/knowledge/proj_air/zone-c"
ITEMS = "/api/v1/distillation/proj_air/items"


@pytest.fixture
def manual_revision(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> Iterator[tuple[TestClient, Settings, dict]]:
    settings, _ = migrated_settings_factory()
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        client.headers.update(headers)
        _create_project(client, headers, project_id="proj_air", admin_user_id=uid)
        path = "ontology/air.yaml"
        yaml_text = _air_docs()[path]
        engine = create_db_engine(settings.database_url)
        try:
            commit_zone_c_file_baseline(
                engine,
                "proj_air",
                file_path=path,
                yaml_content=yaml_text,
                actor_user_id=uid,
                zone_c_git_root=settings.resolved_zone_c_git_root,
            )
        finally:
            engine.dispose()
        draft = client.post(
            f"{ZONE}/drafts",
            json={
                "file_path": path,
                "operation": "update",
                "yaml_content": yaml_text.replace("出票承运人", "出票方航司"),
            },
        )
        assert draft.status_code == 201, draft.text
        yield client, settings, draft.json()["data"]


def _approve_manual(client: TestClient, draft: dict) -> dict:
    url = f"{ITEMS}/{draft['proposal_id']}"
    detail = client.get(url).json()["data"]
    result = client.post(
        f"{url}/decide",
        json={
            "action": "approve",
            "expected_revision": detail["current_revision"],
            "expected_manifest_sha256": detail["manifest_sha256"],
        },
    )
    assert result.status_code == 200, result.text
    return {
        "proposal_id": draft["proposal_id"],
        "revision": detail["current_revision"],
        "file_path": detail["files"][0]["file_path"],
        "yaml_content": detail["files"][0]["yaml_content"],
        "commit_message": "Approved manual revision",
    }


def _manual_repo(settings: Settings) -> ZoneCGitAdapter:
    return ZoneCGitAdapter(
        resolve_project_git_repo(
            "proj_air",
            zone_c_git_root=settings.resolved_zone_c_git_root,
            database_url=settings.database_url,
        )
    )


def test_manual_put_rejects_stale_git_head(manual_revision):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    repo = _manual_repo(settings)
    sha, _ = repo.commit_files_atomically(
        files=[("ontology/other.yaml", _air_docs()["ontology/air.yaml"])],
        commit_message="Another revision",
        trailers={},
    )
    res = client.put(f"{ZONE}/files", json=payload)
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "BASE_COMMIT_STALE"
    assert repo.get_head_sha() == sha
    assert (
        client.get(f"{ITEMS}/{draft['proposal_id']}").json()["data"]["status"] == "pending_review"
    )


def test_manual_path_change_tracks_approved_file(manual_revision):
    client, settings, draft = manual_revision
    path = "ontology/new.yaml"
    patch = client.patch(
        f"{ITEMS}/{draft['proposal_id']}/draft",
        json={
            "expected_revision": 1,
            "files": [
                {
                    "file_path": path,
                    "operation": "create",
                    "yaml_content": draft["yaml_content"].replace("concept:", "concept:new_"),
                }
            ],
        },
    )
    assert patch.status_code == 200, patch.text
    payload = _approve_manual(client, draft)
    linked = client.get(f"{ZONE}/files").json()["data"]["drafts"][0]
    assert (linked["file_path"], linked["operation"], linked["base_commit"]) == (
        path,
        "create",
        None,
    )
    wrong = client.put(f"{ZONE}/files", json={**payload, "file_path": draft["file_path"]})
    assert wrong.status_code == 409
    correct = client.put(f"{ZONE}/files", json=payload)
    assert correct.status_code == 200, correct.text
    replay = client.post(
        f"{ZONE}/commits", json={"proposal_id": draft["proposal_id"], "revision": 2}
    )
    assert replay.json()["data"]["commit_sha"] == correct.json()["data"]["commit_sha"]
    assert _git_count(_manual_repo(settings).repo_dir) == 2


def test_manual_interrupted_staging_excluded_from_next_revision(manual_revision):
    client, settings, draft = manual_revision
    repo = _manual_repo(settings)
    orphan = repo.repo_dir / "c_zone/ontology/unrelated.yaml"
    orphan.write_text(draft["yaml_content"])
    subprocess.run(["git", "-C", str(repo.repo_dir), "add", "--", str(orphan)], check=True)
    result = client.put(f"{ZONE}/files", json=_approve_manual(client, draft))
    assert result.status_code == 200, result.text
    assert repo.inspect_head_commit().changed_files == {draft["file_path"]: draft["content_sha256"]}


def _interrupt_commit(client: TestClient, settings: Settings, target: dict) -> None:
    engine = create_db_engine(settings.database_url)
    try:
        actor = resolve_authenticated_session(
            engine, settings, client.headers["Authorization"].split()[1]
        )

        def interrupt(_sha: str) -> None:
            raise RuntimeError("interrupted")

        with pytest.raises(RuntimeError, match="interrupted"):
            commit_approved_revision(
                engine,
                "proj_air",
                CommitApprovedRevisionInput(**target),
                actor=actor,
                request_id="manual",
                zone_c_git_root=settings.resolved_zone_c_git_root,
                after_git_commit_hook=interrupt,
            )
    finally:
        engine.dispose()


def test_manual_put_recovers_git_commit_once(manual_revision):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    target = {"proposal_id": draft["proposal_id"], "revision": 1}
    _interrupt_commit(client, settings, target)
    repo = _manual_repo(settings)
    head = repo.get_head_sha()
    res = client.put(f"{ZONE}/files", json=payload)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["commit_sha"] == head
    assert client.post(f"{ZONE}/commits", json=target).json()["data"]["recovered_from_git"]
    assert repo.get_head_sha() == head


@pytest.mark.parametrize("mode", ["approve", "commit", "reconcile"])
def test_manual_frozen_content_drift_rejected(manual_revision, mode):
    client, settings, draft = manual_revision
    target = {"proposal_id": draft["proposal_id"], "revision": 1}
    url = f"{ITEMS}/{draft['proposal_id']}"
    detail = client.get(url).json()["data"]
    if mode != "approve":
        _approve_manual(client, draft)
    if mode == "reconcile":
        _interrupt_commit(client, settings, target)
    repo = _manual_repo(settings)
    head = repo.get_head_sha()
    engine = create_db_engine(settings.database_url)
    try:
        with create_session_factory(engine)() as session:
            revision = session.query(DistillationRevision).filter_by(**target).one()
            files = json.loads(revision.files_json)
            files[0]["yaml_content"] = draft["yaml_content"].replace("出票方航司", "未审内容")
            revision.files_json = json.dumps(files)
            session.commit()
        if mode == "approve":
            res = client.post(
                f"{url}/decide",
                json={
                    "action": "approve",
                    "expected_revision": 1,
                    "expected_manifest_sha256": detail["manifest_sha256"],
                },
            )
        else:
            suffix = "/reconcile" if mode == "reconcile" else ""
            res = client.post(f"{ZONE}/commits{suffix}", json=target)
        assert res.status_code == 409, res.text
        assert res.json()["code"] == "MANIFEST_HASH_MISMATCH"
        with create_session_factory(engine)() as session:
            assert session.query(BackgroundJob).filter_by(kind="s07_build").count() == 0
            if mode == "approve":
                assert session.query(BackgroundJob).filter_by(kind="zone_c_commit").count() == 0
            assert "未审内容" not in session.query(ZoneCFile).one().yaml_content
        assert repo.get_head_sha() == head
    finally:
        engine.dispose()


def test_manual_concurrent_patch_returns_conflict(manual_revision, monkeypatch):
    client, _, draft = manual_revision
    barrier = threading.Barrier(2, timeout=10)
    validate = review.validate_zone_c_batch_overlay

    def simultaneous_validation(**kwargs):
        result = validate(**kwargs)
        barrier.wait()
        return result

    monkeypatch.setattr(review, "validate_zone_c_batch_overlay", simultaneous_validation)
    url = f"{ITEMS}/{draft['proposal_id']}"

    def edit(note):
        return client.patch(
            f"{url}/draft", json={"expected_revision": 1, "decision_rationale": note}
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, loser = sorted(pool.map(edit, ["first", "second"]), key=lambda r: r.status_code)
    assert (winner.status_code, loser.status_code) == (200, 409)
    assert loser.json()["code"] == "REVISION_CONFLICT"
    assert client.get(url).json()["data"]["current_revision"] == 2


def _independent_draft(client):
    response = client.post(
        f"{ZONE}/drafts",
        json={
            "file_path": "ontology/shop.yaml",
            "operation": "create",
            "yaml_content": """layer: ontology
template_version: 3
concepts:
  - ref: concept:shop__region
    concept_type: ValueType
    display_name: 门店区域
    description: 门店区域
    extends: String
    origin: manual
""",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


@pytest.mark.parametrize("mode", ["approve", "commit", "recover"])
def test_independent_approval_keeps_reviewed_base_and_actual_parent(manual_revision, mode):
    client, settings, draft = manual_revision
    repo = _manual_repo(settings)
    before = repo.get_head_sha()
    other = _approve_manual(client, _independent_draft(client))
    if mode != "approve":
        payload = _approve_manual(client, draft)
    result = client.put(f"{ZONE}/files", json=other)
    assert result.status_code == 200, result.text
    parent = repo.get_head_sha()
    assert parent != before
    if mode == "approve":
        payload = _approve_manual(client, draft)
    target = {"proposal_id": draft["proposal_id"], "revision": 1}
    if mode == "recover":
        _interrupt_commit(client, settings, target)
    result = client.put(f"{ZONE}/files", json=payload)
    assert result.status_code == 200, result.text
    run = client.post(f"{ZONE}/commits", json=target).json()["data"]
    assert run["base_c_commit"] == before and run["parent_commit_sha"] == parent
    assert repo.inspect_head_commit().parent_sha == parent
    assert run["recovered_from_git"] == (mode == "recover")
    assert _git_count(repo.repo_dir) == 3


@pytest.mark.parametrize("direction", ["source", "consumer"])
def test_other_path_does_not_hide_a_dependency_change(manual_revision, direction):
    client, settings, draft = manual_revision
    related = client.post(
        f"{ZONE}/drafts",
        json={
            "file_path": "ontology/shop.yaml",
            "operation": "create",
            "yaml_content": """layer: ontology
template_version: 3
concepts:
  - ref: concept:shop__region
    concept_type: ValueType
    display_name: 门店区域
    description: 门店区域
    extends: String
    origin: manual
rules:
  - ref: rule:shop__issuer
    display_name: 票务归属
    description: 按出票方航司归属
    concept_refs: ['concept:air__plating_carrier']
""",
        },
    )
    assert related.status_code == 201, related.text
    air = _approve_manual(client, draft)
    shop = _approve_manual(client, related.json()["data"])
    first, second = (air, shop) if direction == "source" else (shop, air)
    assert client.put(f"{ZONE}/files", json=first).status_code == 200
    rejected = client.put(f"{ZONE}/files", json=second)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "BASE_COMMIT_STALE"
    assert _git_count(_manual_repo(settings).repo_dir) == 2


def test_frozen_evidence_must_match_the_approved_digest(manual_revision):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    with create_session_factory(client.app.state.engine)() as db:
        rev = db.query(DistillationRevision).filter_by(proposal_id=draft["proposal_id"]).one()
        rev.decision_rationale = "审批后修改"
        db.commit()
    rejected = client.put(f"{ZONE}/files", json=payload)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "EVIDENCE_HASH_MISMATCH"
    assert _git_count(_manual_repo(settings).repo_dir) == 1


def test_compare_and_swap_rejects_a_late_head_change(manual_revision, monkeypatch):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    repo = _manual_repo(settings)
    run = ZoneCGitAdapter._run_git
    raced = []

    def advance(self, args, **kwargs):
        if args[0] == "update-ref" and not raced:
            run(self, ["commit", "--allow-empty", "-m", "Concurrent edit"])
            raced.append(repo.get_head_sha())
        return run(self, args, **kwargs)

    monkeypatch.setattr(ZoneCGitAdapter, "_run_git", advance)
    result = client.put(f"{ZONE}/files", json=payload)
    assert result.status_code == 409, result.text
    assert raced == [repo.get_head_sha()]
    assert _git_count(repo.repo_dir) == 2
    assert repo.get_file_content_at_head(draft["file_path"]) != payload["yaml_content"]
    path = repo.repo_dir / "c_zone" / draft["file_path"]
    assert path.read_text() == repo.get_file_content_at_head(draft["file_path"])


def test_broken_path_baseline_rejects_approval(manual_revision):
    client, _, draft = manual_revision
    with create_session_factory(client.app.state.engine)() as db:
        rev = db.query(DistillationRevision).filter_by(proposal_id=draft["proposal_id"]).one()
        manifest = rev.manifest_sha256
        rev.base_commits_json = "broken"
        db.commit()
    result = client.post(
        f"{ITEMS}/{draft['proposal_id']}/decide",
        json=dict(action="approve", expected_revision=1, expected_manifest_sha256=manifest),
    )
    assert result.status_code == 409, result.text


def test_reconcile_pre_upgrade_interruption_with_exact_parent(manual_revision):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    target = dict(proposal_id=draft["proposal_id"], revision=1)
    repo = _manual_repo(settings)
    with create_session_factory(client.app.state.engine)() as db:
        rev = db.query(DistillationRevision).filter_by(**target).one()
        summary = json.loads(rev.impact_summary_json)
        summary.pop("review_dependencies")
        rev.impact_summary_json = json.dumps(summary)
        rev.evidence_sha256 = review._compute_evidence_sha256(
            impact_summary=summary,
            base_c_commit=rev.base_c_commit,
            a_snapshot_ref=rev.a_snapshot_ref,
            b_snapshot_ref=rev.b_snapshot_ref,
            config_version=rev.config_version,
            evidence_refs=[],
            evidence_items=[],
            pending_items=[],
            conflicts=[],
            field_pairs=[],
            ambiguous_candidates=[],
            clarifications={},
            decision_rationale="",
        )
        db.query(DistillationDecision).filter_by(
            **target
        ).one().evidence_sha256 = rev.evidence_sha256
        sha, _ = repo.commit_files_atomically(
            files=[(payload["file_path"], payload["yaml_content"])],
            commit_message="Approved",
            trailers={
                "Semantica-Project": "proj_air",
                "Semantica-Proposal": draft["proposal_id"],
                "Semantica-Revision": "1",
                "Semantica-Manifest-SHA256": rev.manifest_sha256,
                "Semantica-Evidence-SHA256": rev.evidence_sha256,
            },
        )
        db.commit()
    result = client.post(f"{ZONE}/commits/reconcile", json=target)
    assert result.status_code == 200, result.text
    assert result.json()["data"]["commit_sha"] == sha
