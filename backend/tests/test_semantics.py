"""Tests for Zone C semantic catalog, native validation and reviewed drafts."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from fastapi.testclient import TestClient
from native_air import MAPPING, MODEL, ONTOLOGY, air_docs, reviewed

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.semantics.models import ZoneCDraft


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


def test_zone_c_catalog_validation_drafts_and_native_import(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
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

    ordinary_h = _seed_user_headers(
        settings, user_id="usr_viewer", username="viewer", role_id="user"
    )

    with TestClient(create_app(settings)) as client:
        tok = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        ).json()["data"]["access_token"]
        admin_h = {"Authorization": f"Bearer {tok}"}

        for pid, pname, ptype in (
            ("proj_dw", "数仓甲", "warehouse"),
            ("proj_kb", "纯知识丙", "knowledge_only"),
            ("proj_empty", "空目录测试", "warehouse"),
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

        # RBAC: user lacking `knowledge:assets` receives 403
        assert (
            client.get("/api/v1/knowledge/proj_dw/zone-c/files", headers=ordinary_h).status_code
            == 403
        )

        # 1. Empty tree & empty entities catalog supported cleanly
        empty_files = client.get("/api/v1/knowledge/proj_empty/zone-c/files", headers=admin_h)
        assert empty_files.status_code == 200
        assert empty_files.json()["data"]["folders"] == []
        assert empty_files.json()["data"]["items"]["total"] == 0

        client.headers.update(admin_h)
        docs = air_docs()
        ont_yaml = docs[ONTOLOGY]
        map_yaml = docs[MAPPING]
        reviewed(client, "proj_dw", docs)
        # Verify catalog pagination, folder tree, Android bindings, and derived -> atomic jump
        files_page1 = client.get(
            "/api/v1/knowledge/proj_dw/zone-c/files?page=1&page_size=2", headers=admin_h
        ).json()["data"]
        assert files_page1["items"]["total"] == 3
        assert files_page1["items"]["total_pages"] == 2
        assert {n["name"] for n in files_page1["folders"]} == {
            "mappings",
            "ontology",
            "semantic_models",
        }

        android_detail = client.get(
            "/api/v1/knowledge/proj_dw/zone-c/entities"
            "?entity_ref=concept:channel__android_native_client",
            headers=admin_h,
        )
        assert android_detail.status_code == 200
        bindings = android_detail.json()["data"]["selected_entity"]["bindings"]
        assert {b["dataset"] for b in bindings} == {"air.sales", "air.terminals"}

        ratio_detail = client.get(
            "/api/v1/knowledge/proj_dw/zone-c/entities?entity_ref=metric:air__refund_ticket_ratio",
            headers=admin_h,
        )
        assert ratio_detail.status_code == 200
        dep_refs = {
            d["entity_ref"]
            for d in ratio_detail.json()["data"]["selected_entity"]["dependency_links"]
        }
        assert dep_refs == {"metric:air__refund_ticket_cnt", "metric:air__raw_issue_ticket_cnt"}

        # Cross-project isolation: proj_empty cannot read proj_dw entities
        assert (
            client.get(
                "/api/v1/knowledge/proj_empty/zone-c/entities"
                "?entity_ref=metric:air__refund_ticket_ratio",
                headers=admin_h,
            ).status_code
            == 404
        )

        path = "semantic_models/margin.semantic_model.yaml"
        model = yaml.safe_load(docs[MODEL])
        model["name"] = "margin"
        for key in ["relationships", "metrics"]:
            model.pop(key)
        model["datasets"] = model["datasets"][:1]
        dataset = model["datasets"][0]
        metric = dataset["metrics"][-1]
        dataset["metrics"] = [metric]
        metric["description"] = "多行公式毛利指标"
        metric["expression"]["sql"] = "SUM(issued)\n- SUM(refunded)"
        metric["expression"]["nonportable_dialects"] = [
            dict(dialect=d, expression="SUM(issued) - SUM(refunded)") for d in ["Doris", "Presto"]
        ]
        extension = metric["nonportable_extensions"][0]["data"]
        extension.pop("supported_dimensions")
        extension["ref"] = "metric:air__margin"
        url = "/api/v1/knowledge/proj_dw/zone-c/validate"
        v_yaml_data = client.post(url, json=dict(file_path=path, structured_doc=model)).json()[
            "data"
        ]
        assert v_yaml_data["valid"], v_yaml_data
        rt = client.post(
            url, json=dict(file_path=path, yaml_content=v_yaml_data["normalized_yaml"])
        ).json()["data"]
        assert rt["structured_doc"] == model
        for invalid in [
            "name: a\nname: b",
            "---\n{}\n---\n{}",
            "[invalid",
            "layer: semantic",
            "version: true",
            v_yaml_data["normalized_yaml"].replace("SUM(issued)", "SUM(unmapped)"),
        ]:
            result = client.post(url, json=dict(file_path=path, yaml_content=invalid)).json()[
                "data"
            ]
            assert not result["valid"] and result["issues"]
        for invalid_path in [
            "../air.yaml",
            "a_zone/input.yaml",
            "ontology/../air.ontology.yaml",
            "overrides/air.ontology.yaml",
            "scenarios/air.yaml",
        ]:
            assert (
                client.post(
                    url, json=dict(file_path=invalid_path, yaml_content=ont_yaml)
                ).status_code
                == 422
            )
        # 4. Save validated draft -> zero commits; unapproved PUT rejected 409; stale commit 409
        with sqlite3.connect(db_path) as conn:
            commits_before = conn.execute("SELECT COUNT(*) FROM zone_c_commits").fetchone()[0]
        assert commits_before == 3  # only the 3 seeded files

        stale_draft = client.post(
            "/api/v1/knowledge/proj_dw/zone-c/drafts",
            headers=admin_h,
            json={
                "file_path": "ontology/air.ontology.yaml",
                "operation": "update",
                "base_commit": "0000stalecommit",
                "yaml_content": ont_yaml,
            },
        )
        assert stale_draft.status_code == 409
        assert stale_draft.json()["code"] == "SEMANTIC_BASE_COMMIT_CONFLICT"

        saved_draft = client.post(
            "/api/v1/knowledge/proj_dw/zone-c/drafts",
            headers=admin_h,
            json={
                "file_path": "semantic_models/margin.semantic_model.yaml",
                "operation": "create",
                "yaml_content": v_yaml_data["normalized_yaml"],
                "commit_message": "add margin draft",
            },
        )
        assert saved_draft.status_code == 201
        draft_data = saved_draft.json()["data"]
        assert draft_data["status"] == "pending_review"

        # Zero commits created by draft
        with sqlite3.connect(db_path) as conn:
            commits_after_draft = conn.execute("SELECT COUNT(*) FROM zone_c_commits").fetchone()[0]
        assert commits_after_draft == 3

        # Unapproved PUT MUST fail with 409 SEMANTIC_APPROVAL_REQUIRED
        put_unapproved = client.put(
            "/api/v1/knowledge/proj_dw/zone-c/files",
            headers=admin_h,
            json={
                "file_path": "semantic_models/margin.semantic_model.yaml",
                "yaml_content": v_yaml_data["normalized_yaml"],
                "commit_message": "bypass attempt",
                "proposal_id": draft_data["proposal_id"],
                "revision": draft_data["revision"],
            },
        )
        assert put_unapproved.status_code == 409
        assert put_unapproved.json()["code"] == "SEMANTIC_APPROVAL_REQUIRED"
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM zone_c_commits").fetchone()[0] == 3

        # A stale approved draft flag cannot replace the actual S11 decision.
        engine = create_db_engine(settings.database_url)
        try:
            with create_session_factory(engine)() as session:
                drf = session.get(ZoneCDraft, draft_data["draft_id"])
                assert drf is not None
                drf.status = "approved"
                session.commit()
        finally:
            engine.dispose()

        forged = client.put(
            "/api/v1/knowledge/proj_dw/zone-c/files",
            headers=admin_h,
            json={
                "file_path": draft_data["file_path"],
                "yaml_content": draft_data["yaml_content"],
                "commit_message": "missing decision",
                "proposal_id": draft_data["proposal_id"],
                "revision": draft_data["revision"],
            },
        )
        assert forged.status_code == 409
        assert forged.json()["code"] == "SEMANTIC_APPROVAL_REQUIRED"
        item = f"/api/v1/distillation/proj_dw/items/{draft_data['proposal_id']}"
        proposal = client.get(item, headers=admin_h).json()["data"]
        approved = client.post(
            f"{item}/decide",
            headers=admin_h,
            json={
                "action": "approve",
                "expected_revision": draft_data["revision"],
                "expected_manifest_sha256": proposal["manifest_sha256"],
            },
        )
        assert approved.status_code == 200, approved.text

        # Tampering YAML after approval is STILL rejected (digest mismatch)!
        tampered_put = client.put(
            "/api/v1/knowledge/proj_dw/zone-c/files",
            headers=admin_h,
            json={
                "file_path": "semantic_models/margin.semantic_model.yaml",
                "yaml_content": v_yaml_data["normalized_yaml"].replace(
                    "多行公式毛利指标", "篡改后口径"
                ),
                "commit_message": "tampered",
                "proposal_id": draft_data["proposal_id"],
                "revision": draft_data["revision"],
            },
        )
        assert tampered_put.status_code == 409
        assert tampered_put.json()["code"] == "SEMANTIC_APPROVAL_REQUIRED"

        # Matching digest commits once and repeats idempotently
        ok_put = client.put(
            "/api/v1/knowledge/proj_dw/zone-c/files",
            headers=admin_h,
            json={
                "file_path": "semantic_models/margin.semantic_model.yaml",
                "yaml_content": v_yaml_data["normalized_yaml"],
                "commit_message": "approved margin metric",
                "proposal_id": draft_data["proposal_id"],
                "revision": draft_data["revision"],
            },
        )
        assert ok_put.status_code == 200
        sha_first = ok_put.json()["data"]["commit_sha"]
        ok_put_2 = client.put(
            "/api/v1/knowledge/proj_dw/zone-c/files",
            headers=admin_h,
            json={
                "file_path": "semantic_models/margin.semantic_model.yaml",
                "yaml_content": v_yaml_data["normalized_yaml"],
                "commit_message": "approved margin metric",
                "proposal_id": draft_data["proposal_id"],
                "revision": draft_data["revision"],
            },
        )
        assert ok_put_2.status_code == 200
        assert ok_put_2.json()["data"]["commit_sha"] == sha_first

        # 5. Pure-knowledge L03 checks
        kb_mapping_reject = client.post(
            "/api/v1/knowledge/proj_kb/zone-c/validate",
            headers=admin_h,
            json={"file_path": "mappings/kb.mapping.yaml", "yaml_content": map_yaml},
        )
        assert kb_mapping_reject.status_code == 200
        assert kb_mapping_reject.json()["data"]["valid"] is False
        reviewed(client, "proj_kb", {ONTOLOGY: ont_yaml})
        kb_ents = client.get(
            "/api/v1/knowledge/proj_kb/zone-c/entities?entity_ref=concept:air__plating_carrier",
            headers=admin_h,
        ).json()["data"]
        assert kb_ents["mapping_summary"] is None
        assert kb_ents["selected_entity"]["binding_status"] == "not_applicable"
        assert kb_ents["selected_entity"]["bindings"] == []
        # Archived project refuses writes
        assert (
            client.patch(
                "/api/v1/projects/proj_kb",
                headers=admin_h,
                json={"status": "archived"},
            ).status_code
            == 200
        )
        arch_draft = client.post(
            "/api/v1/knowledge/proj_kb/zone-c/drafts",
            headers=admin_h,
            json={"file_path": "ontology/air.ontology.yaml", "yaml_content": ont_yaml},
        )
        assert arch_draft.status_code == 409
        assert arch_draft.json()["code"] == "PROJECT_ARCHIVED_READ_ONLY"
