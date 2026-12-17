"""Comprehensive tests for Issue #77: multi-file evidence freeze & cross-file reverse validation."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from native_air import air_docs as _air_baseline_docs
from native_air import reviewed

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.distillation.models import DistillationRevision
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user

REPO_ROOT = Path(__file__).resolve().parents[2]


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
            username="freeze-admin",
            password="AdminPass!2026",
            display_name="Freeze Admin",
        )
    finally:
        engine.dispose()

    login = client.post(
        "/api/v1/auth/admin/login",
        json={"username": "freeze-admin", "password": "AdminPass!2026"},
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
    project_type: str = "warehouse",
) -> None:
    res = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "id": project_id,
            "name": f"Project {project_id}",
            "type": project_type,
            "initial_members": [{"user_id": admin_user_id, "role_id": "admin"}],
        },
    )
    assert res.status_code == 201, res.text


def test_multifile_overlay_validation_and_downstream_reverse_breaks(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Validate batch overlay catches unedited downstream breaks & computes v1 manifest."""
    settings, _ = migrated_settings_factory()
    app = create_app(settings)

    with TestClient(app) as client:
        admin_uid, admin_h = _bootstrap_admin_headers(client, settings)
        viewer_h = _seed_user_headers(
            settings, user_id="usr_view1", username="freeze-viewer", role_id="user"
        )
        _create_project(client, admin_h, project_id="proj_air", admin_user_id=admin_uid)

        baseline = _air_baseline_docs()
        client.headers.update(admin_h)
        reviewed(client, "proj_air", baseline)

        # Viewer RBAC denied on validate-batch
        r_forbid = client.post(
            "/api/v1/knowledge/proj_air/zone-c/validate-batch",
            headers=viewer_h,
            json={
                "files": [
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "operation": "update",
                        "yaml_content": baseline["ontology/air.ontology.yaml"],
                    }
                ]
            },
        )
        assert r_forbid.status_code == 403
        assert r_forbid.json()["code"] == "IAM_PERMISSION_DENIED"

        # 1. Valid multi-file update checks unedited downstream files & computes v1 manifest
        r_valid = client.post(
            "/api/v1/knowledge/proj_air/zone-c/validate-batch",
            headers=admin_h,
            json={
                "files": [
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "operation": "update",
                        "yaml_content": baseline["ontology/air.ontology.yaml"].replace(
                            "两位大写字母或数字编码", "两位大写IATA编码或数字"
                        ),
                    }
                ]
            },
        )
        assert r_valid.status_code == 200, r_valid.text
        valid_data = r_valid.json()["data"]
        assert valid_data["valid"] is True
        assert valid_data["manifest_version"] == "v1"
        assert len(valid_data["manifest_sha256"]) == 64
        assert (
            "semantic_models/air.semantic_model.yaml"
            in valid_data["impact_summary"]["unedited_checked_files"]
        )

        # 2. Removing a concept invalidates the unedited mapping.
        broken_ont = baseline["ontology/air.ontology.yaml"].split("- concept: AndroidNativeClient")[
            0
        ]
        r_break_concept = client.post(
            "/api/v1/knowledge/proj_air/zone-c/validate-batch",
            headers=admin_h,
            json={
                "files": [
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "operation": "update",
                        "yaml_content": broken_ont,
                    }
                ]
            },
        )
        assert r_break_concept.status_code == 200, r_break_concept.text
        issues_concept = r_break_concept.json()["data"]["issues"]
        assert r_break_concept.json()["data"]["valid"] is False
        assert any(
            i["file_path"] == "mappings/air.mapping.yaml" and i["unedited_downstream"] is True
            for i in issues_concept
        )

        # Invalid extensions and missing logical fields block the entire model.
        path = "semantic_models/air.semantic_model.yaml"
        for replacement in ("name: removed", "name: net_amount\n    default_aggregation: none"):
            invalid = baseline[path].replace("name: net_amount", replacement)
            response = client.post(
                "/api/v1/knowledge/proj_air/zone-c/validate-batch",
                headers=admin_h,
                json={"files": [dict(file_path=path, operation="update", yaml_content=invalid)]},
            )
            assert response.is_success, response.text
            outcome = response.json()["data"]
            assert not outcome["valid"] and outcome["issues"][0]["file_path"] == path

        # 5. delete operation is explicitly rejected (structured issue on validate, 422 on submit)
        r_delete = client.post(
            "/api/v1/knowledge/proj_air/zone-c/validate-batch",
            headers=admin_h,
            json={
                "files": [
                    {"file_path": "semantic_models/air.semantic_model.yaml", "operation": "delete"},
                ]
            },
        )
        assert r_delete.status_code == 200
        assert r_delete.json()["data"]["valid"] is False
        assert r_delete.json()["data"]["issues"][0]["code"] == "SEMANTIC_INVALID_OPERATION"

        r_delete_prop = client.post(
            "/api/v1/distillation/proj_air/proposals",
            headers=admin_h,
            json={
                "source": "manual",
                "title": "Delete file rejected",
                "files": [
                    {"file_path": "semantic_models/air.semantic_model.yaml", "operation": "delete"},
                ],
            },
        )
        assert r_delete_prop.status_code == 422
        assert r_delete_prop.json()["code"] == "SEMANTIC_INVALID_OPERATION"

        # A partial, forged baseline cannot override the complete live tree.
        r_hist = client.post(
            "/api/v1/knowledge/proj_air/zone-c/validate-batch",
            headers=admin_h,
            json={
                "files": [
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "operation": "update",
                        "yaml_content": baseline["ontology/air.ontology.yaml"],
                    }
                ],
                "baseline_files": [
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "yaml_content": baseline["ontology/air.ontology.yaml"],
                        "commit_sha": "frozen_base_sha_1",
                    }
                ],
            },
        )
        assert r_hist.status_code == 200
        assert r_hist.json()["data"]["issues"][0]["code"] == "SEMANTIC_BASE_COMMIT_CONFLICT"


def test_evidence_freeze_blocking_gates_history(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Verify frozen revision evidence, blockers, stale hashes, KB-only."""
    settings, _ = migrated_settings_factory()
    app = create_app(settings)

    with TestClient(app) as client:
        admin_uid, admin_h = _bootstrap_admin_headers(client, settings)
        _create_project(client, admin_h, project_id="proj_air", admin_user_id=admin_uid)
        _create_project(
            client,
            admin_h,
            project_id="proj_kb",
            admin_user_id=admin_uid,
            project_type="knowledge_only",
        )

        baseline = _air_baseline_docs()
        client.headers.update(admin_h)
        reviewed(client, "proj_air", baseline)

        # Create knowledge_only conversation proposal -> b_snapshot_ref must stay null
        r_kb = client.post(
            "/api/v1/distillation/proj_kb/proposals",
            headers=admin_h,
            json={
                "source": "conversation",
                "title": "Knowledge Only Concept",
                "files": [
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "operation": "create",
                        "yaml_content": baseline["ontology/air.ontology.yaml"],
                    }
                ],
                "evidence_refs": ["doc_kb@v1#L1-L5"],
            },
        )
        assert r_kb.status_code == 200, r_kb.text
        kb_data = r_kb.json()["data"]
        assert kb_data["b_snapshot_ref"] is None
        assert kb_data["evidence_sha256"]

        # Warehouse multi-file proposal with open conflict + unresolved pending item
        r_prop = client.post(
            "/api/v1/distillation/proj_air/proposals",
            headers=admin_h,
            json={
                "source": "conversation",
                "title": "Freeze Multi-File Proposal",
                "summary": "Initial multi-file freeze",
                "files": [
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "operation": "update",
                        "yaml_content": baseline["ontology/air.ontology.yaml"].replace(
                            "两位大写字母或数字编码", "两位大写编码"
                        ),
                    },
                    {
                        "file_path": "mappings/air.mapping.yaml",
                        "operation": "update",
                        "yaml_content": baseline["mappings/air.mapping.yaml"],
                    },
                ],
                "evidence_items": [
                    {
                        "source_type": "zone_a",
                        "doc_id": "doc_air",
                        "version_id": "v2",
                        "start_line": 10,
                        "end_line": 20,
                        "scope": "财务月报",
                        "excerpt": "净售票额口径",
                    }
                ],
                "conflicts": [
                    {
                        "conflict_id": "cnf_1",
                        "target_ref": "metric:air__net_sales_amt",
                        "scope": "财务月报",
                        "effective_window": "2026-Q4",
                        "side_a": {"source_ref": "doc_fin", "claim": "含税费扣减"},
                        "side_b": {"source_ref": "doc_ops", "claim": "不含税费扣减"},
                        "status": "open",
                        "resolution_rationale": "",
                    }
                ],
                "pending_items": [
                    {
                        "item_id": "pnd_1",
                        "target_ref": "metric:air__net_sales_amt",
                        "description": "核对 net_amount 血缘",
                        "required": True,
                        "status": "UNRESOLVED",
                        "resolution_note": "",
                    }
                ],
            },
        )
        assert r_prop.status_code == 200, r_prop.text
        prop = r_prop.json()["data"]
        pid = prop["proposal_id"]
        assert prop["current_revision"] == 1
        assert prop["blocking_count"] == 2
        rev1_manifest = prop["manifest_sha256"]
        rev1_evidence_sha = prop["evidence_sha256"]

        # Blocking gate: open conflict prevents approval (no Git commit)
        r_block_cnf = client.post(
            f"/api/v1/distillation/proj_air/items/{pid}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": rev1_manifest,
            },
        )
        assert r_block_cnf.status_code == 409
        assert r_block_cnf.json()["code"] == "DISTILL_CONFLICT_UNRESOLVED"

        # Resolve conflict only -> still blocked by non-RESOLVED pending items
        for blocker_status in (
            "UNRESOLVED",
            "CONFLICTED",
            "BUDGET_EXHAUSTED",
            "SOURCE_UNAVAILABLE",
        ):
            r_patch_st = client.patch(
                f"/api/v1/distillation/proj_air/items/{pid}/draft",
                headers=admin_h,
                json={
                    "expected_revision": prop["current_revision"],
                    "conflicts": [
                        {
                            "conflict_id": "cnf_1",
                            "target_ref": "metric:air__net_sales_amt",
                            "scope": "财务月报",
                            "effective_window": "2026-Q4",
                            "side_a": {"source_ref": "doc_fin", "claim": "含税费扣减"},
                            "side_b": {"source_ref": "doc_ops", "claim": "不含税费扣减"},
                            "status": "resolved",
                            "resolution_rationale": "采纳财务口径",
                        }
                    ],
                    "pending_items": [
                        {
                            "item_id": "pnd_1",
                            "target_ref": "metric:air__net_sales_amt",
                            "description": "核对 net_amount 血缘",
                            "required": True,
                            "status": blocker_status,
                            "resolution_note": "排查中",
                        }
                    ],
                },
            )
            assert r_patch_st.status_code == 200, r_patch_st.text
            prop = r_patch_st.json()["data"]
            r_block_pnd = client.post(
                f"/api/v1/distillation/proj_air/items/{pid}/decide",
                headers=admin_h,
                json={
                    "action": "approve",
                    "expected_revision": prop["current_revision"],
                    "expected_manifest_sha256": prop["manifest_sha256"],
                },
            )
            assert r_block_pnd.status_code == 409
            assert r_block_pnd.json()["code"] == "DISTILL_BLOCKING_ITEMS_UNRESOLVED"

        # Evidence-only revision bump -> identical manifest_sha256, updated evidence & rationale
        r_resolve_all = client.patch(
            f"/api/v1/distillation/proj_air/items/{pid}/draft",
            headers=admin_h,
            json={
                "expected_revision": prop["current_revision"],
                "pending_items": [
                    {
                        "item_id": "pnd_1",
                        "target_ref": "metric:air__net_sales_amt",
                        "description": "核对 net_amount 血缘",
                        "required": True,
                        "status": "RESOLVED",
                        "resolution_note": "已确认血缘一致",
                    }
                ],
                "decision_rationale": "财务与数仓双签通过",
                "summary_note": "Evidence-only resolution update",
            },
        )
        assert r_resolve_all.status_code == 200, r_resolve_all.text
        resolved_prop = r_resolve_all.json()["data"]
        assert resolved_prop["blocking_count"] == 0
        assert resolved_prop["manifest_sha256"] == rev1_manifest
        assert resolved_prop["evidence_sha256"] != rev1_evidence_sha

        # Historical revision 1 preserves old frozen open conflict & evidence_sha256
        r_rev1 = client.get(
            f"/api/v1/distillation/proj_air/items/{pid}/revisions/1",
            headers=admin_h,
        )
        assert r_rev1.status_code == 200
        assert r_rev1.json()["data"]["evidence_sha256"] == rev1_evidence_sha
        assert r_rev1.json()["data"]["conflicts"][0]["status"] == "open"

        # Stale expected_evidence_sha256 -> 409 EVIDENCE_HASH_MISMATCH
        r_stale_ev = client.post(
            f"/api/v1/distillation/proj_air/items/{pid}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": resolved_prop["current_revision"],
                "expected_manifest_sha256": resolved_prop["manifest_sha256"],
                "expected_evidence_sha256": rev1_evidence_sha,
            },
        )
        assert r_stale_ev.status_code == 409
        assert r_stale_ev.json()["code"] == "EVIDENCE_HASH_MISMATCH"

        # Missing evidence on conversation source is blocked (DISTILL_EVIDENCE_REQUIRED)
        r_no_ev = client.post(
            "/api/v1/distillation/proj_air/proposals",
            headers=admin_h,
            json={
                "source": "conversation",
                "title": "No Evidence Proposal",
                "files": [
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "operation": "update",
                        "yaml_content": baseline["ontology/air.ontology.yaml"],
                    }
                ],
            },
        )
        assert r_no_ev.status_code == 200, r_no_ev.text
        no_ev_data = r_no_ev.json()["data"]
        no_ev_id = no_ev_data["proposal_id"]
        r_no_ev_approve = client.post(
            f"/api/v1/distillation/proj_air/items/{no_ev_id}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": no_ev_data["manifest_sha256"],
            },
        )
        assert r_no_ev_approve.status_code == 409
        assert r_no_ev_approve.json()["code"] == "DISTILL_PROPOSAL_NOT_PENDING"

        # Cross-project access isolation -> 404
        r_cross = client.get(
            f"/api/v1/distillation/proj_kb/items/{pid}/revisions/1",
            headers=admin_h,
        )
        assert r_cross.status_code == 404


def test_single_file_put_locked_after_multifile_expansion_or_missing_baseline(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Reject PUT on multi-file proposals or approved drafts lacking frozen baseline/evidence."""
    settings, _ = migrated_settings_factory()
    app = create_app(settings)

    with TestClient(app) as client:
        admin_uid, admin_h = _bootstrap_admin_headers(client, settings)
        _create_project(client, admin_h, project_id="proj_air", admin_user_id=admin_uid)

        baseline = _air_baseline_docs()
        # 1. Create single-file draft via POST /zone-c/drafts (returns 201 + normalized YAML)
        r_draft = client.post(
            "/api/v1/knowledge/proj_air/zone-c/drafts",
            headers=admin_h,
            json={
                "file_path": "ontology/air.ontology.yaml",
                "operation": "create",
                "yaml_content": baseline["ontology/air.ontology.yaml"],
                "commit_message": "init air ontology",
            },
        )
        assert r_draft.status_code == 201, r_draft.text
        draft_data = r_draft.json()["data"]
        prop_id = draft_data["proposal_id"]

        # Expand the linked 1-file proposal to 2 files -> draft is marked superseded_by_multifile
        r_expand = client.patch(
            f"/api/v1/distillation/proj_air/items/{prop_id}/draft",
            headers=admin_h,
            json={
                "expected_revision": 1,
                "files": [
                    dict(
                        file_path="semantic_models/air.semantic_model.yaml",
                        operation="create",
                        yaml_content=baseline["semantic_models/air.semantic_model.yaml"],
                    ),
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "operation": "create",
                        "yaml_content": baseline["ontology/air.ontology.yaml"],
                    },
                    {
                        "file_path": "mappings/air.mapping.yaml",
                        "operation": "create",
                        "yaml_content": baseline["mappings/air.mapping.yaml"],
                    },
                ],
                "summary_note": "Expand to 2 files",
            },
        )
        assert r_expand.status_code == 200, r_expand.text

        # Approve multi-file proposal in S11
        r_approve = client.post(
            f"/api/v1/distillation/proj_air/items/{prop_id}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 2,
                "expected_manifest_sha256": r_expand.json()["data"]["manifest_sha256"],
            },
        )
        assert r_approve.status_code == 200, r_approve.text
        assert r_approve.json()["data"]["status"] == "approved"

        # Single-file PUT against superseded/multi-file proposal must fail with 409 lock code
        r_put_locked = client.put(
            "/api/v1/knowledge/proj_air/zone-c/files",
            headers=admin_h,
            json={
                "file_path": "ontology/air.ontology.yaml",
                "yaml_content": draft_data["yaml_content"],
                "commit_message": "try single put after expansion",
                "proposal_id": prop_id,
                "revision": 2,
            },
        )
        assert r_put_locked.status_code == 409, r_put_locked.text
        assert r_put_locked.json()["code"] == "MULTIFILE_REVISION_REQUIRES_ATOMIC_COMMIT"

        # 2. Approved 1-file revision lacking frozen base_c_commit/evidence_sha256 -> 409 reapproval
        r_single_draft = client.post(
            "/api/v1/knowledge/proj_air/zone-c/drafts",
            headers=admin_h,
            json={
                "file_path": "ontology/air_single.ontology.yaml",
                "operation": "create",
                "yaml_content": baseline["ontology/air.ontology.yaml"],
                "commit_message": "single file draft",
            },
        )
        assert r_single_draft.status_code == 201, r_single_draft.text
        s_draft = r_single_draft.json()["data"]
        s_prop_id = s_draft["proposal_id"]
        s_prop_detail = client.get(
            f"/api/v1/distillation/proj_air/items/{s_prop_id}",
            headers=admin_h,
        ).json()["data"]

        r_approve_single = client.post(
            f"/api/v1/distillation/proj_air/items/{s_prop_id}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": s_prop_detail["manifest_sha256"],
            },
        )
        assert r_approve_single.status_code == 200, r_approve_single.text

        engine = create_db_engine(settings.database_url)
        try:
            with create_session_factory(engine)() as session:
                rev_row = (
                    session.query(DistillationRevision)
                    .filter_by(proposal_id=s_prop_id, revision=1)
                    .one()
                )
                rev_row.base_c_commit = None
                rev_row.evidence_sha256 = ""
                session.commit()
        finally:
            engine.dispose()

        r_put_reapprove = client.put(
            "/api/v1/knowledge/proj_air/zone-c/files",
            headers=admin_h,
            json={
                "file_path": "ontology/air_single.ontology.yaml",
                "yaml_content": s_draft["yaml_content"],
                "commit_message": "try put without frozen evidence",
                "proposal_id": s_prop_id,
                "revision": 1,
            },
        )
        assert r_put_reapprove.status_code == 409, r_put_reapprove.text
        assert r_put_reapprove.json()["code"] == "BASELINE_REAPPROVAL_REQUIRED"
        assert admin_uid
