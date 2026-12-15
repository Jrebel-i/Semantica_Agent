"""Tests for Zone C semantic catalog, strict 3-layer validation, drafts, and legacy import."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.semantics.models import ZoneCDraft
from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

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

    tok = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sid,
        issued_at=now,
        expires_at=now + timedelta(hours=8),
    )
    return {"Authorization": f"Bearer {tok}"}


def test_vendored_schema_matches_init_assets_schema() -> None:
    vendored = (
        REPO_ROOT
        / "backend"
        / "src"
        / "semantica_agent"
        / "modules"
        / "semantics"
        / "assets.schema.yaml"
    ).read_bytes()
    canonical = (INIT_C_ZONE / "templates" / "assets.schema.yaml").read_bytes()
    assert vendored == canonical


def test_zone_c_catalog_validation_drafts_and_legacy_import(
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

        # 2. Seed validated baseline from init/c_zone sanitized examples into proj_dw
        engine = create_db_engine(settings.database_url)
        try:
            ont_yaml = (INIT_C_ZONE / "ontology" / "air.yaml").read_text(encoding="utf-8")
            map_yaml = (INIT_C_ZONE / "mappings" / "air.mapping.yaml").read_text(encoding="utf-8")
            sem_yaml = (INIT_C_ZONE / "semantic" / "air.yaml").read_text(encoding="utf-8")
            c_ont = commit_zone_c_file_baseline(
                engine,
                "proj_dw",
                file_path="ontology/air.yaml",
                yaml_content=ont_yaml,
                actor_user_id=admin_res.user_id,
            )
            commit_zone_c_file_baseline(
                engine,
                "proj_dw",
                file_path="mappings/air.mapping.yaml",
                yaml_content=map_yaml,
                actor_user_id=admin_res.user_id,
            )
            commit_zone_c_file_baseline(
                engine,
                "proj_dw",
                file_path="semantic/air.yaml",
                yaml_content=sem_yaml,
                actor_user_id=admin_res.user_id,
            )
        finally:
            engine.dispose()

        # Verify catalog pagination, folder tree, Android bindings, and derived -> atomic jump
        files_page1 = client.get(
            "/api/v1/knowledge/proj_dw/zone-c/files?page=1&page_size=2", headers=admin_h
        ).json()["data"]
        assert files_page1["items"]["total"] == 3
        assert files_page1["items"]["total_pages"] == 2
        assert {n["name"] for n in files_page1["folders"]} == {"mappings", "ontology", "semantic"}

        android_detail = client.get(
            "/api/v1/knowledge/proj_dw/zone-c/entities"
            "?entity_ref=concept:channel__android_native_client",
            headers=admin_h,
        )
        assert android_detail.status_code == 200
        bindings = android_detail.json()["data"]["selected_entity"]["bindings"]
        assert {b["dataset"] for b in bindings} == {"sales", "terminals"}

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

        # 3. Validation matrix (positive Form<->YAML multiline round-trip + negative rule cases)
        multiline_doc = {
            "layer": "semantic",
            "template_version": 2,
            "metrics": [
                {
                    "ref": "metric:air__custom_margin",
                    "display_name": "多行公式毛利指标",
                    "description": "保留多行公式、必选条件、方言覆写与变体。",
                    "origin": "manual",
                    "approval_policy": "manual_required",
                    "scope": "dataset",
                    "dataset": "sales",
                    "expression": {
                        "sql": "ROUND(\n  SUM(net_amount - 0),\n  2\n)",
                        "nonportable_dialects": [
                            {"dialect": "Doris", "expression": "ROUND(SUM(net_amount), 2)"},
                            {"dialect": "Presto", "expression": "ROUND(SUM(net_amount), 2)"},
                        ],
                    },
                    "required_filters": ["day_num BETWEEN :start_day AND :end_day"],
                    "metric_variants": [
                        {"name": "净额口径", "sql": "SUM(net_amount)"},
                        {"name": "全额口径", "sql": "SUM(issued)"},
                    ],
                    "supported_dimensions": ["concept:air__plating_carrier"],
                    "evidence_refs": ["example:air/margin#s1"],
                }
            ],
        }
        r_form_to_yaml = client.post(
            "/api/v1/knowledge/proj_dw/zone-c/validate",
            headers=admin_h,
            json={"file_path": "semantic/margin.yaml", "structured_doc": multiline_doc},
        )
        assert r_form_to_yaml.status_code == 200
        v_yaml_data = r_form_to_yaml.json()["data"]
        assert v_yaml_data["valid"] is True
        assert (
            "sql: |-" in v_yaml_data["normalized_yaml"]
            or "sql: |\n" in v_yaml_data["normalized_yaml"]
        )

        r_yaml_to_form = client.post(
            "/api/v1/knowledge/proj_dw/zone-c/validate",
            headers=admin_h,
            json={
                "file_path": "semantic/margin.yaml",
                "yaml_content": v_yaml_data["normalized_yaml"],
            },
        )
        assert r_yaml_to_form.status_code == 200
        rt_metric = r_yaml_to_form.json()["data"]["structured_doc"]["metrics"][0]
        assert rt_metric["expression"]["sql"] == multiline_doc["metrics"][0]["expression"]["sql"]
        assert len(rt_metric["metric_variants"]) == 2
        assert len(rt_metric["expression"]["nonportable_dialects"]) == 2
        assert rt_metric["evidence_refs"] == ["example:air/margin#s1"]

        # Negative validation checks
        bad_cases = [
            # Illegal path
            (
                "../secret.yaml",
                "layer: ontology\ntemplate_version: 3\nconcepts: []\n",
                422,
                "SEMANTIC_INVALID_PATH",
            ),
            # Duplicate YAML key at nested level
            (
                "ontology/dup.yaml",
                "layer: ontology\ntemplate_version: 3\nconcepts:\n"
                "  - ref: concept:air__dup_key\n    concept_type: ValueType\n"
                "    display_name: 甲\n    display_name: 乙\n"
                "    description: d\n    extends: String\n    origin: manual\n",
                200,
                "SEMANTIC_DUPLICATE_KEY",
            ),
            # Unknown template version
            (
                "ontology/badver.yaml",
                "layer: ontology\ntemplate_version: 99\nconcepts: []\n",
                200,
                "SEMANTIC_UNKNOWN_TEMPLATE",
            ),
            # Unknown field rejected strictly
            (
                "ontology/unknown_fld.yaml",
                "layer: ontology\ntemplate_version: 3\nextra_field: 1\nconcepts:\n"
                "  - ref: concept:air__x1\n    concept_type: ValueType\n"
                "    display_name: x\n    description: d\n"
                "    extends: String\n    origin: manual\n",
                200,
                "SEMANTIC_UNKNOWN_FIELD",
            ),
            # Ontology embedded table_ref & formula
            (
                "ontology/phys.yaml",
                "layer: ontology\ntemplate_version: 3\nconcepts:\n"
                "  - ref: concept:air__x2\n    concept_type: ValueType\n"
                "    display_name: x\n    description: d\n    extends: String\n    origin: manual\n"
                "    table_ref: hive.air_dw.tbl\n",
                200,
                "SEMANTIC_ONTOLOGY_FORBIDDEN_PHYSICAL",
            ),
            # EntityType identify_by targeting another EntityType (not ValueType)
            (
                "ontology/bad_id.yaml",
                "layer: ontology\ntemplate_version: 3\nconcepts:\n"
                "  - ref: concept:air__bad_ent\n    concept_type: EntityType\n"
                "    display_name: BadEnt\n    description: d\n    origin: manual\n"
                "    identify_by: [plating]\n"
                "    relations:\n"
                "      - {name: plating, type: identified-by, "
                "target: 'concept:air__plating_carrier', verbalizes: v}\n",
                200,
                "SEMANTIC_IDENTIFY_BY_TARGET_NOT_VALUE_TYPE",
            ),
            # Mapping self-declared verified + missing composite_keys
            (
                "mappings/bad.mapping.yaml",
                "layer: mapping\ntemplate_version: 1\nref: mapping:air__bad\n"
                "approval_policy: manual_required\nverified: true\n"
                "datasets:\n  - name: bad_ds\n    table_ref: hive.air_dw.bad_tbl\n"
                "    grain: [k]\n    fields:\n      k: {column: k}\n"
                "concept_mappings:\n  - ref: binding:air__bad_b\n"
                "    concept_ref: concept:air__plating_carrier\n"
                "    dataset: bad_ds\n    field: k\n",
                200,
                "SEMANTIC_SELF_DECLARED_VERIFICATION",
            ),
            # Atomic metric using bare physical column instead of logical `net_amount`
            (
                "semantic/phys_col.yaml",
                "layer: semantic\ntemplate_version: 2\nmetrics:\n"
                "  - ref: metric:air__phys_col\n    display_name: bad\n    description: d\n"
                "    origin: manual\n    approval_policy: manual_required\n"
                "    scope: dataset\n    dataset: sales\n"
                "    expression: {sql: 'SUM(net_sales_amt)'}\n",
                200,
                "SEMANTIC_BARE_PHYSICAL_COLUMN",
            ),
            # Derived dimension outside dependency intersection
            (
                "semantic/bad_dim.yaml",
                "layer: semantic\ntemplate_version: 2\nmetrics:\n"
                "  - ref: metric:air__bad_ratio\n    display_name: bad\n    description: d\n"
                "    origin: manual\n    approval_policy: manual_required\n"
                "    scope: derived\n"
                "    depends_on_metrics:\n"
                "      - 'metric:air__refund_ticket_cnt'\n"
                "      - 'metric:air__raw_issue_ticket_cnt'\n"
                "    expression:\n"
                "      sql: 'AGG(sales.refund_ticket_cnt) / "
                "NULLIF(AGG(sales.raw_issue_ticket_cnt), 0)'\n"
                "    supported_dimensions: ['concept:channel__android_native_client']\n",
                200,
                "SEMANTIC_DERIVED_DIM_OUT_OF_INTERSECTION",
            ),
            # Derived depends_on mismatch + conflict
            (
                "semantic/bad_deps.yaml",
                "layer: semantic\ntemplate_version: 2\nmetrics:\n"
                "  - ref: metric:air__bad_deps\n    display_name: bad\n    description: d\n"
                "    origin: manual\n    approval_policy: manual_required\n"
                "    scope: derived\n"
                "    depends_on_metrics: ['metric:air__refund_ticket_cnt']\n"
                "    expression:\n"
                "      sql: 'AGG(sales.refund_ticket_cnt) + AGG(sales.raw_issue_ticket_cnt)'\n",
                200,
                "SEMANTIC_DEPENDS_ON_MISMATCH",
            ),
            # Derived cycle
            (
                "semantic/cycle.yaml",
                "layer: semantic\ntemplate_version: 2\nmetrics:\n"
                "  - ref: metric:air__cyc_a\n    display_name: cyc\n    description: d\n"
                "    origin: manual\n    approval_policy: manual_required\n"
                "    scope: derived\n"
                "    depends_on_metrics: ['metric:air__cyc_b']\n"
                "    expression: {sql: 'AGG(sales.cyc_b)'}\n"
                "  - ref: metric:air__cyc_b\n    display_name: cyc\n    description: d\n"
                "    origin: manual\n    approval_policy: manual_required\n"
                "    scope: derived\n"
                "    depends_on_metrics: ['metric:air__cyc_a']\n"
                "    expression: {sql: 'AGG(sales.cyc_a)'}\n",
                200,
                "SEMANTIC_DERIVED_CYCLE",
            ),
            # Supported vs unsupported dimensions conflict
            (
                "semantic/dim_conflict.yaml",
                "layer: semantic\ntemplate_version: 2\nmetrics:\n"
                "  - ref: metric:air__dim_conf\n    display_name: conf\n    description: d\n"
                "    origin: manual\n    approval_policy: manual_required\n"
                "    scope: dataset\n    dataset: sales\n    expression: {sql: 'SUM(net_amount)'}\n"
                "    supported_dimensions: ['concept:air__plating_carrier']\n"
                "    unsupported_dimensions: ['concept:air__plating_carrier']\n",
                200,
                "SEMANTIC_DIMENSION_CONFLICT",
            ),
        ]
        for path, yml, exp_status, exp_code in bad_cases:
            resp = client.post(
                "/api/v1/knowledge/proj_dw/zone-c/validate",
                headers=admin_h,
                json={"file_path": path, "yaml_content": yml},
            )
            assert resp.status_code == exp_status, f"Unexpected status for {path}: {resp.text}"
            if exp_status == 200:
                payload = resp.json()["data"]
                assert payload["valid"] is False
                assert exp_code in {i["code"] for i in payload["issues"]}, (
                    f"Missing {exp_code} in {payload['issues']}"
                )
            else:
                assert resp.json()["code"] == exp_code

        # 4. Save validated draft -> zero commits; unapproved PUT rejected 409; stale commit 409
        with sqlite3.connect(db_path) as conn:
            commits_before = conn.execute("SELECT COUNT(*) FROM zone_c_commits").fetchone()[0]
        assert commits_before == 3  # only the 3 seeded files

        stale_draft = client.post(
            "/api/v1/knowledge/proj_dw/zone-c/drafts",
            headers=admin_h,
            json={
                "file_path": "ontology/air.yaml",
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
                "file_path": "semantic/margin.yaml",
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
                "file_path": "semantic/margin.yaml",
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
                "file_path": "semantic/margin.yaml",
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
                "file_path": "semantic/margin.yaml",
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
                "file_path": "semantic/margin.yaml",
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
        assert "SEMANTIC_PURE_KNOWLEDGE_FORBIDS_MAPPING" in {
            i["code"] for i in kb_mapping_reject.json()["data"]["issues"]
        }

        engine = create_db_engine(settings.database_url)
        try:
            commit_zone_c_file_baseline(
                engine,
                "proj_kb",
                file_path="ontology/air.yaml",
                yaml_content=ont_yaml,
                actor_user_id=admin_res.user_id,
            )
        finally:
            engine.dispose()
        kb_ents = client.get(
            "/api/v1/knowledge/proj_kb/zone-c/entities?entity_ref=concept:air__plating_carrier",
            headers=admin_h,
        ).json()["data"]
        assert kb_ents["mapping_summary"] is None
        assert kb_ents["selected_entity"]["binding_status"] == "not_applicable"
        assert kb_ents["selected_entity"]["bindings"] == []

        # 6. Legacy dual-template import -> strips states, flags review_items, idempotent!
        legacy_concepts = """concepts:
  - ref: concept:legacy__ticket
    concept_type: EntityType
    display_name: 旧客票
    description: 遗留双模板概念
    synonyms: [客票, 客票, 电子客票]
    evidence_refs: ['doc:legacy/ticket#s1']
    approved: true
    certification: {status: passed}
    maps_to_b_zone:
      table_ref: hive.air_dw.dwd_ticket
      column: ticket_no
      natural_language_condition: 仅统计已出票记录
"""
        legacy_metrics = """metrics:
  - ref: metric:legacy__ticket_cnt
    display_name: 旧客票张数
    description: 遗留多表指标
    base_table_refs: ['hive.air_dw.dwd_ticket', 'hive.air_dw.dim_terminal']
    sql: COUNT(ticket_no)
    required_filters: ['day_num >= :d']
    metric_variants:
      - {name: 全量, sql: COUNT(ticket_no)}
    dialect_expressions:
      Presto: COUNT(DISTINCT ticket_no)
    verified: true
"""
        imp1 = client.post(
            "/api/v1/knowledge/proj_dw/zone-c/import-legacy",
            headers=admin_h,
            json={
                "domain": "legacy",
                "legacy_concepts_yaml": legacy_concepts,
                "legacy_metrics_yaml": legacy_metrics,
            },
        )
        assert imp1.status_code == 200
        imp1_d = imp1.json()["data"]
        assert len(imp1_d["created_drafts"]) == 3
        assert len(imp1_d["stripped_legacy_states"]) >= 3
        cats = {r["category"] for r in imp1_d["review_items"]}
        assert {"missing_identify_by", "unreconstructed_condition", "multi_table_formula"} <= cats

        # Re-running legacy import skips duplicate drafts without duplicating
        imp2 = client.post(
            "/api/v1/knowledge/proj_dw/zone-c/import-legacy",
            headers=admin_h,
            json={
                "domain": "legacy",
                "legacy_concepts_yaml": legacy_concepts,
                "legacy_metrics_yaml": legacy_metrics,
            },
        )
        assert imp2.status_code == 200
        assert imp2.json()["data"]["created_drafts"] == []
        assert len(imp2.json()["data"]["skipped_duplicate_paths"]) == 3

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
            json={"file_path": "ontology/air.yaml", "yaml_content": ont_yaml},
        )
        assert arch_draft.status_code == 409
        assert arch_draft.json()["code"] == "PROJECT_ARCHIVED_READ_ONLY"
        assert c_ont.commit_sha
