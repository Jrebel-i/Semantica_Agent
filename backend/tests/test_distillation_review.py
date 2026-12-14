"""Tests for S11 human review queue, cross-file manifests, concurrency guards, and gating."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.semantics.models import ZoneCCommit, ZoneCFile
from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline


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

    tok = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sid,
        issued_at=now,
        expires_at=now + timedelta(hours=8),
    )
    return {"Authorization": f"Bearer {tok}"}


def test_distillation_review_queue_lifecycle_guards_and_alignment(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _db_path = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        admin_res = bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
    finally:
        engine.dispose()

    viewer_h = _seed_user_headers(
        settings,
        user_id="usr_viewer",
        username="viewer_user",
        role_id="user",
    )

    with TestClient(create_app(settings)) as client:
        tok = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        ).json()["data"]["access_token"]
        admin_h = {"Authorization": f"Bearer {tok}"}

        for pid, pname, ptype in (
            ("proj_dw", "数仓甲", "warehouse"),
            ("proj_kb", "纯知识乙", "knowledge_only"),
        ):
            assert (
                client.post(
                    "/api/v1/projects",
                    headers=admin_h,
                    json={
                        "id": pid,
                        "name": pname,
                        "type": ptype,
                        "initial_members": [{"user_id": admin_res.user_id, "role_id": "admin"}],
                    },
                ).status_code
                == 201
            )

        # 1. Permission check: user lacking `distill:manage` receives 403
        r_forbidden = client.get("/api/v1/distillation/proj_dw/items", headers=viewer_h)
        assert r_forbidden.status_code == 403

        # 2. Pure knowledge project forbids `b_zone_alignment` proposals (422)
        kb_ont_yaml = (
            "layer: ontology\n"
            "template_version: 3\n"
            "concepts:\n"
            "  - ref: concept:kb__term\n"
            "    concept_type: ValueType\n"
            "    display_name: 知识术语\n"
            "    description: 纯知识术语\n"
            "    extends: String\n"
            "    origin: manual\n"
        )
        r_kb_align = client.post(
            "/api/v1/distillation/proj_kb/proposals",
            headers=admin_h,
            json={
                "source": "b_zone_alignment",
                "title": "Illegal KB alignment",
                "files": [
                    {
                        "file_path": "ontology/kb.yaml",
                        "operation": "create",
                        "yaml_content": kb_ont_yaml,
                    }
                ],
            },
        )
        assert r_kb_align.status_code == 422
        assert r_kb_align.json()["code"] == "PROJECT_NO_WAREHOUSE_ZONE"

        # 3. Hook S06 ZoneCDraft -> auto-registers S11 manual proposal in same transaction
        s06_doc = {
            "layer": "ontology",
            "template_version": 3,
            "concepts": [
                {
                    "ref": "concept:air__route_kind",
                    "concept_type": "ValueType",
                    "display_name": "航线类型",
                    "description": "国内/国际航线属性",
                    "extends": "String",
                    "origin": "manual",
                }
            ],
        }
        r_s06_draft = client.post(
            "/api/v1/knowledge/proj_dw/zone-c/drafts",
            headers=admin_h,
            json={
                "file_path": "ontology/route_kind.yaml",
                "operation": "create",
                "structured_doc": s06_doc,
                "commit_message": "新增航线类型概念",
            },
        )
        assert r_s06_draft.status_code == 201
        linked_prop_id = r_s06_draft.json()["data"]["proposal_id"]

        r_queue = client.get(
            "/api/v1/distillation/proj_dw/items?source=manual&status=pending_review",
            headers=admin_h,
        )
        assert r_queue.status_code == 200
        q_items = r_queue.json()["data"]["items"]
        assert len(q_items) == 1
        assert q_items[0]["proposal_id"] == linked_prop_id
        assert q_items[0]["linked_draft_id"] == r_s06_draft.json()["data"]["draft_id"]

        # Project isolation check
        assert (
            client.get(
                f"/api/v1/distillation/proj_kb/items/{linked_prop_id}",
                headers=admin_h,
            ).status_code
            == 404
        )

        # 4. Form (structured_doc) and YAML (yaml_content) yield identical canonical SHA / manifest
        form_prop_resp = client.post(
            "/api/v1/distillation/proj_dw/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "Form vs YAML Parity",
                "files": [
                    {
                        "file_path": "ontology/parity.yaml",
                        "operation": "create",
                        "structured_doc": s06_doc,
                    }
                ],
            },
        )
        assert form_prop_resp.status_code == 200
        form_detail = form_prop_resp.json()["data"]
        yaml_detail = client.get(
            f"/api/v1/distillation/proj_dw/items/{linked_prop_id}",
            headers=admin_h,
        ).json()["data"]
        assert (
            form_detail["files"][0]["content_sha256"] == yaml_detail["files"][0]["content_sha256"]
        )

        # 5. Atomic cross-file validation (ontology + mapping + semantic) + failed batch atomicity
        ont_doc = {
            "layer": "ontology",
            "template_version": 3,
            "concepts": [
                {
                    "ref": "concept:shop__region",
                    "concept_type": "ValueType",
                    "display_name": "销售大区",
                    "description": "区域划分",
                    "extends": "String",
                    "origin": "manual",
                }
            ],
        }
        map_doc = {
            "layer": "mapping",
            "template_version": 1,
            "ref": "mapping:shop__orders",
            "approval_policy": "manual_required",
            "datasets": [
                {
                    "name": "orders",
                    "table_ref": "hive.shop_dw.dws_orders_1d",
                    "grain": ["day_num", "region_code"],
                    "fields": {
                        "day_num": {"column": "day_num"},
                        "region_code": {"column": "region_code"},
                        "net_amt": {"column": "raw_net_sales_amt"},
                    },
                }
            ],
            "concept_mappings": [
                {
                    "ref": "binding:shop__orders_region",
                    "concept_ref": "concept:shop__region",
                    "dataset": "orders",
                    "field": "region_code",
                }
            ],
        }
        sem_doc = {
            "layer": "semantic",
            "template_version": 2,
            "metrics": [
                {
                    "ref": "metric:shop__net_gmv",
                    "display_name": "净成交额",
                    "description": "按净成交汇总",
                    "origin": "manual",
                    "approval_policy": "manual_required",
                    "scope": "dataset",
                    "dataset": "orders",
                    "expression": {"sql": "SUM(net_amt)"},
                    "supported_dimensions": ["concept:shop__region"],
                }
            ],
        }

        # Invalid cross-file batch (bare physical column from peer mapping) must reject atomically
        bad_sem_doc = {
            **sem_doc,
            "metrics": [{**sem_doc["metrics"][0], "expression": {"sql": "SUM(raw_net_sales_amt)"}}],
        }
        r_bad_batch = client.post(
            "/api/v1/distillation/proj_dw/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "Broken Cross-File",
                "files": [
                    {
                        "file_path": "ontology/shop.yaml",
                        "operation": "create",
                        "structured_doc": ont_doc,
                    },
                    {
                        "file_path": "mappings/shop.mapping.yaml",
                        "operation": "create",
                        "structured_doc": map_doc,
                    },
                    {
                        "file_path": "semantic/shop.yaml",
                        "operation": "create",
                        "structured_doc": bad_sem_doc,
                    },
                ],
            },
        )
        assert r_bad_batch.status_code == 422

        # Valid 3-layer batch succeeds & computes affected_metrics + manifest_sha256
        r_cross = client.post(
            "/api/v1/distillation/proj_dw/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "Shop 3-Layer Batch",
                "files": [
                    {
                        "file_path": "ontology/shop.yaml",
                        "operation": "create",
                        "structured_doc": ont_doc,
                    },
                    {
                        "file_path": "mappings/shop.mapping.yaml",
                        "operation": "create",
                        "structured_doc": map_doc,
                    },
                    {
                        "file_path": "semantic/shop.yaml",
                        "operation": "create",
                        "structured_doc": sem_doc,
                    },
                ],
            },
        )
        assert r_cross.status_code == 200
        cross_data = r_cross.json()["data"]
        cross_id = cross_data["proposal_id"]
        assert cross_data["file_count"] == 3
        assert cross_data["affected_metrics"] == ["metric:shop__net_gmv"]
        rev1_manifest = cross_data["manifest_sha256"]

        # 6. Revision conflict + manifest mismatch + approve + re-edit invalidating prior approval
        assert (
            client.patch(
                f"/api/v1/distillation/proj_dw/items/{cross_id}/draft",
                headers=admin_h,
                json={"expected_revision": 99, "summary_note": "stale rev"},
            ).json()["code"]
            == "REVISION_CONFLICT"
        )
        assert (
            client.post(
                f"/api/v1/distillation/proj_dw/items/{cross_id}/decide",
                headers=admin_h,
                json={
                    "action": "approve",
                    "expected_revision": 1,
                    "expected_manifest_sha256": "0" * 64,
                },
            ).json()["code"]
            == "MANIFEST_HASH_MISMATCH"
        )

        # Approve rev 1 & confirm ZERO Zone C file/commit writes occur
        r_approve1 = client.post(
            f"/api/v1/distillation/proj_dw/items/{cross_id}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": rev1_manifest,
                "comment": "rev1 LGTM",
            },
        )
        assert r_approve1.status_code == 200
        assert r_approve1.json()["data"]["status"] == "approved"
        assert r_approve1.json()["data"]["approved_by_username"] == "ops-admin"

        engine = create_db_engine(settings.database_url)
        try:
            with create_session_factory(engine)() as session:
                assert (
                    session.scalar(
                        select(func.count(ZoneCFile.file_id)).where(
                            ZoneCFile.project_id == "proj_dw"
                        )
                    )
                    == 0
                )
                assert (
                    session.scalar(
                        select(func.count(ZoneCCommit.commit_id)).where(
                            ZoneCCommit.project_id == "proj_dw"
                        )
                    )
                    == 0
                )
        finally:
            engine.dispose()

        # Modifying via PATCH /draft bumps to rev 2 and invalidates prior approval
        ont_doc_v2 = {
            **ont_doc,
            "concepts": [{**ont_doc["concepts"][0], "display_name": "销售大区(修订)"}],
        }
        r_patch2 = client.patch(
            f"/api/v1/distillation/proj_dw/items/{cross_id}/draft",
            headers=admin_h,
            json={
                "expected_revision": 1,
                "summary_note": "Adjust display name",
                "files": [
                    {
                        "file_path": "ontology/shop.yaml",
                        "operation": "create",
                        "structured_doc": ont_doc_v2,
                    },
                    {
                        "file_path": "mappings/shop.mapping.yaml",
                        "operation": "create",
                        "structured_doc": map_doc,
                    },
                    {
                        "file_path": "semantic/shop.yaml",
                        "operation": "create",
                        "structured_doc": sem_doc,
                    },
                ],
            },
        )
        assert r_patch2.status_code == 200
        p2 = r_patch2.json()["data"]
        assert p2["current_revision"] == 2
        assert p2["status"] == "pending_review"
        assert p2["approved_revision"] is None
        assert p2["manifest_sha256"] != rev1_manifest

        # Reject rev 2, check retained evidence, block identical replay, then reopen to rev 3
        r_reject = client.post(
            f"/api/v1/distillation/proj_dw/items/{cross_id}/decide",
            headers=admin_h,
            json={
                "action": "reject",
                "expected_revision": 2,
                "expected_manifest_sha256": p2["manifest_sha256"],
                "comment": "Needs more review",
            },
        )
        assert r_reject.status_code == 200
        assert r_reject.json()["data"]["status"] == "rejected"
        assert len(r_reject.json()["data"]["files"]) == 3

        r_replay_dup = client.post(
            "/api/v1/distillation/proj_dw/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "Duplicate Rejected Evidence",
                "files": [
                    {
                        "file_path": "ontology/shop.yaml",
                        "operation": "create",
                        "structured_doc": ont_doc_v2,
                    },
                    {
                        "file_path": "mappings/shop.mapping.yaml",
                        "operation": "create",
                        "structured_doc": map_doc,
                    },
                    {
                        "file_path": "semantic/shop.yaml",
                        "operation": "create",
                        "structured_doc": sem_doc,
                    },
                ],
            },
        )
        assert r_replay_dup.status_code == 409
        assert r_replay_dup.json()["code"] == "DISTILL_DUPLICATE_REJECTED_EVIDENCE"

        r_reopen = client.post(
            f"/api/v1/distillation/proj_dw/items/{cross_id}/reopen",
            headers=admin_h,
            json={"expected_revision": 2, "comment": "Reopen after feedback"},
        )
        assert r_reopen.status_code == 200
        reopened = r_reopen.json()["data"]
        assert reopened["current_revision"] == 3
        assert reopened["status"] == "pending_review"
        assert [d["action"] for d in reopened["decisions"]] == ["approve", "reject", "reopen"]

        # 7. BASE_COMMIT_STALE guard when ZoneCFile advances after proposal creation
        engine = create_db_engine(settings.database_url)
        try:
            commit_zone_c_file_baseline(
                engine,
                "proj_dw",
                file_path="ontology/shop.yaml",
                yaml_content=(
                    "layer: ontology\n"
                    "template_version: 3\n"
                    "concepts:\n"
                    "  - ref: concept:shop__region\n"
                    "    concept_type: ValueType\n"
                    "    display_name: 基线V1\n"
                    "    description: 基线\n"
                    "    extends: String\n"
                    "    origin: manual\n"
                ),
                actor_user_id=admin_res.user_id,
            )
        finally:
            engine.dispose()

        r_stale_base = client.post(
            f"/api/v1/distillation/proj_dw/items/{cross_id}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 3,
                "expected_manifest_sha256": reopened["manifest_sha256"],
            },
        )
        assert r_stale_base.status_code == 409
        assert r_stale_base.json()["code"] == "BASE_COMMIT_STALE"

        # 8. `b_zone_alignment` field pairs + ambiguous candidate gating + clarification -> approve
        r_align = client.post(
            "/api/v1/distillation/proj_dw/proposals",
            headers=admin_h,
            json={
                "source": "b_zone_alignment",
                "title": "Align orders amount column",
                "files": [
                    {
                        "file_path": "ontology/align_col.yaml",
                        "operation": "create",
                        "yaml_content": kb_ont_yaml,
                    }
                ],
                "field_pairs": [
                    {
                        "old_field": "orders.amt",
                        "new_field": "orders.net_amt",
                        "target_asset": "mappings/shop.mapping.yaml",
                        "status": "ambiguous",
                    }
                ],
                "ambiguous_candidates": [
                    {
                        "item_id": "amb_amt",
                        "old_field": "orders.amt",
                        "candidates": ["orders.net_amt", "orders.gross_amt"],
                    }
                ],
            },
        )
        assert r_align.status_code == 200
        align_d = r_align.json()["data"]
        align_id = align_d["proposal_id"]
        assert align_d["unresolved_ambiguities_count"] == 1

        # Blocked with 409 CLARIFICATION_REQUIRED before clarification
        r_block_amb = client.post(
            f"/api/v1/distillation/proj_dw/items/{align_id}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": align_d["manifest_sha256"],
            },
        )
        assert r_block_amb.status_code == 409
        assert r_block_amb.json()["code"] == "CLARIFICATION_REQUIRED"

        # Save clarification via PATCH /draft (rev 1 -> rev 2), then approve cleanly
        r_clarify = client.patch(
            f"/api/v1/distillation/proj_dw/items/{align_id}/draft",
            headers=admin_h,
            json={
                "expected_revision": 1,
                "clarifications": {"amb_amt": "orders.net_amt"},
            },
        )
        assert r_clarify.status_code == 200
        clarified = r_clarify.json()["data"]
        assert clarified["current_revision"] == 2
        assert clarified["unresolved_ambiguities_count"] == 0

        r_align_approve = client.post(
            f"/api/v1/distillation/proj_dw/items/{align_id}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 2,
                "expected_manifest_sha256": clarified["manifest_sha256"],
                "comment": "Clarified to net_amt",
            },
        )
        assert r_align_approve.status_code == 200
        assert r_align_approve.json()["data"]["status"] == "approved"
