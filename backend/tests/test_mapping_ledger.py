"""Exercise the ledger against a real Git tree and project-scoped B1 snapshots."""

import json
from datetime import UTC, datetime, timedelta

import pytest
import yaml
from fastapi.testclient import TestClient
from native_air import reviewed
from sqlalchemy import select
from test_zone_c_git_commit import _air_docs, _bootstrap_admin_headers, _create_project

from semantica_agent.app import create_app
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.models import DistillationDecision, DistillationRevision
from semantica_agent.modules.warehouse.models import (
    DtbPullBatch,
    DtbPullConfig,
    ZoneBTableSnapshot,
)
from semantica_agent.modules.warehouse.parser import parse_zone_b_tables

ZONE = "/api/v1/knowledge/proj_air/zone-c"
URL = ZONE + "/mapping-ledger"
PATH = "semantic_models/air.semantic_model.yaml"
ANDROID = "concept:channel__android_native_client"
METRICS = {
    "metric:air__refund_ticket_cnt",
    "metric:air__net_ticket_cnt",
    "metric:air__refund_ticket_ratio",
}


def seed_b1(engine, uid, n, *, issued_type="BIGINT"):
    ts = datetime.now(UTC) + timedelta(seconds=n)
    batch = f"b{n}"
    rows = []
    for ds in yaml.safe_load(_air_docs()[PATH])["datasets"]:
        cat, db, table = ds["source"].split(".")
        for i, item in enumerate(ds["fields"], 1):
            col = item["expression"]["sql"]
            if n > 1 and col == "refund_ticket_cnt":
                col = "refund_ticket_num"
            rows.append(
                dict(
                    catalog_name=cat,
                    database_name=db,
                    table_name=table,
                    column_name=col,
                    grain=ds["nonportable_extensions"][0]["data"]["grain"],
                    seq_no=10001 if col == "day_num" else i,
                    data_type=issued_type
                    if col == "issue_ticket_cnt"
                    else "BIGINT"
                    if col.endswith(("_cnt", "_num", "_amt"))
                    else "STRING",
                    query_policy="queryable",
                )
            )
        if ds["name"] == "sales" and n >= 3:
            rows.append(
                {**rows[-1], "column_name": "refund_label", "seq_no": 900, "data_type": "STRING"}
            )
    with create_session_factory(engine).begin() as s:
        cfg = s.get(DtbPullConfig, "proj_air")
        if cfg is None:
            s.add(
                DtbPullConfig(
                    project_id="proj_air",
                    enabled=False,
                    cron_expr="0 2 * * *",
                    timezone="UTC",
                    catalog_whitelist_json='["hive"]',
                    include_lineage=True,
                    sync_dim_index=False,
                    scope_hash="s",
                    approved_scope_hash="s",
                    current_batch_id=batch,
                    created_at=ts,
                    updated_at=ts,
                )
            )
        else:
            cfg.current_batch_id = batch
            cfg.scope_hash = "s"
            cfg.approved_scope_hash = "s"
            cfg.updated_at = ts
        s.add(
            DtbPullBatch(
                batch_id=batch,
                project_id="proj_air",
                trigger_mode="manual",
                triggered_by_user_id=uid,
                status="succeeded",
                snapshot_status="imported",
                current_stage="done",
                scope_snapshot_json="{}",
                scope_hash="s",
                deadline_at=ts,
                started_at=ts,
                finished_at=ts,
                created_at=ts,
                updated_at=ts,
            )
        )
        s.flush()
        for i, t in enumerate(parse_zone_b_tables(raw_rows=rows, whitelist=["hive"])):
            s.add(
                ZoneBTableSnapshot(
                    snapshot_table_id=f"{batch}_{i}",
                    project_id="proj_air",
                    batch_id=batch,
                    previous_batch_id=f"b{n - 1}" if n > 1 else None,
                    table_fqn=t.table_fqn,
                    catalog_name=t.catalog_name,
                    database_name=t.database_name,
                    table_name=t.table_name,
                    query_policy="queryable",
                    columns_json=json.dumps(t.columns),
                    partition_columns_json=json.dumps(t.partition_columns),
                    grain_candidates_json=json.dumps(t.grain_candidates),
                    b1_ossie_yaml=t.b1_ossie_yaml,
                    b1_sha256=t.b1_sha256,
                    schema_core_hash=t.schema_core_hash,
                    schema_meta_hash=t.schema_meta_hash,
                    created_at=ts,
                )
            )


def seed(client, settings):
    uid, headers = _bootstrap_admin_headers(client, settings)
    client.headers.update(headers)
    _create_project(client, headers, project_id="proj_air", admin_user_id=uid)
    seed_b1(client.app.state.engine, uid, 1)
    reviewed(client, "proj_air", _air_docs())
    seed_b1(client.app.state.engine, uid, 2)
    return uid


@pytest.fixture
def ledger(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        uid = seed(client, settings)
        yield client, settings, uid


def test_rename_keeps_old_column_dangling_until_review(ledger):
    client, settings, uid = ledger
    r = client.get(URL, params={"entity_ref": "field:air.sales.refunded"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    items = {a["ref"]: a for a in data["items"]}
    assert data["batch_id"] == "b2"
    field = items["field:air.sales.refunded"]
    assert field["status"] == "dangling"
    assert field["column"] == "refund_ticket_cnt"
    assert set(field["affected_metrics"]) == METRICS
    assert set(data["impact_refs"]) == METRICS
    assert all(not items[k]["sql_eligible"] for k in METRICS)
    assert items["metric:air__net_sales_amt"]["sql_eligible"]
    assert not items["join:air__ticket_terminal"]["sql_eligible"]
    assert "terminal_id" not in items["dataset:air.sales"]["columns"]
    assert items["binding:air__sales_android"]["column"] == "os_type"
    assert items["binding:air__terminal_android"]["column"] == "os_platform_code"


def test_fixed_versions_and_template_impact(ledger):
    client, settings, uid = ledger
    data = client.get(URL, params={"entity_ref": "template:mapping"}).json()["data"]
    assert METRICS <= set(data["impact_refs"])
    snapshot = {"batch_id": "b1", "commit_sha": data["commit_sha"]}
    newer = _air_docs()["ontology/air.ontology.yaml"].replace("安卓原生客户端", "安卓客户端新版本")
    reviewed(client, "proj_air", {"ontology/air.ontology.yaml": newer}, "update")

    old = client.get(URL, params=snapshot)
    assert old.status_code == 200, old.text
    assert old.json()["data"]["read_only"]
    assert "安卓客户端新版本" not in old.text
    assert "安卓客户端新版本" in client.get(URL).text
    for query in [{"batch_id": "not_here"}, {"commit_sha": "HEAD"}]:
        assert client.get(URL, params=query).status_code == 404
    other = client.post(
        "/api/v1/projects",
        json=dict(id="proj_kb", name="KB", type="knowledge_only", initial_members=[]),
    )
    assert other.status_code == 201, other.text
    assert client.get(URL.replace("proj_air", "proj_kb")).status_code == 422
    client.headers.clear()
    denied = client.get(URL, params={"entity_ref": ANDROID})
    assert denied.status_code == 401
    assert "android" not in denied.text and "air.yaml" not in denied.text


def _approve_latest_mapping(client):
    with create_session_factory(client.app.state.engine)() as session:
        rev = session.scalars(
            select(DistillationRevision).order_by(DistillationRevision.created_at.desc())
        ).first()
    approved = client.post(
        f"/api/v1/distillation/proj_air/items/{rev.proposal_id}/decide",
        json=dict(
            action="approve",
            expected_revision=1,
            expected_manifest_sha256=rev.manifest_sha256,
            expected_evidence_sha256=rev.evidence_sha256,
        ),
    )
    return rev, approved


def _remap(batch_id, commit_sha, column):
    return dict(
        batch_id=batch_id,
        commit_sha=commit_sha,
        action="remap",
        dataset="air.sales",
        field="refunded",
        column=column,
    )


def _refund_draft(client, batch_id, head, column):
    return client.post(
        ZONE + "/drafts",
        json=dict(
            file_path=PATH,
            mapping_batch_id=batch_id,
            mapping_commit_sha=head,
            yaml_content=_air_docs()[PATH].replace("sql: refund_ticket_cnt", f"sql: {column}"),
        ),
    )


def test_single_remap_preview_and_draft_frozen_against_both_versions(ledger):
    client, settings, uid = ledger
    data = client.get(URL).json()["data"]
    change = _remap("b2", data["commit_sha"], "refund_ticket_num")
    preview = client.post(URL + "/preview", json=change)
    assert preview.status_code == 200, preview.text
    result = preview.json()["data"]
    expected = yaml.safe_load(_air_docs()[PATH])
    expected["datasets"][0]["fields"][-1]["expression"]["sql"] = "refund_ticket_num"
    assert yaml.safe_load(result["yaml_content"]) == expected
    assert set(result["impact_refs"]) == METRICS
    engine = client.app.state.engine
    with create_session_factory(engine)() as session:
        assert len(session.scalars(select(DistillationRevision)).all()) == 1
    draft = dict(
        file_path=PATH,
        operation="update",
        base_commit=result["base_commit"],
        yaml_content=result["yaml_content"],
        mapping_batch_id="b2",
        mapping_commit_sha=data["commit_sha"],
    )
    for bad in (dict(column="terminal_id"), dict(dataset="other")):
        assert client.post(URL + "/preview", json={**change, **bad}).status_code == 422
    assert (
        client.post(ZONE + "/drafts", json={**draft, "mapping_commit_sha": "old"}).status_code
        == 409
    )
    resp = client.post(ZONE + "/drafts", json=draft)
    assert resp.status_code == 201, resp.text
    assert resp.json()["data"]["status"] == "pending_review"
    with create_session_factory(engine)() as session:
        rev = session.scalars(
            select(DistillationRevision).order_by(DistillationRevision.created_at.desc())
        ).first()
        assert rev.b_snapshot_ref == "b2" and rev.base_c_commit == data["commit_sha"]
        assert set(json.loads(rev.impact_summary_json)["affected_metrics"]) == METRICS
    assert client.get(URL).json()["data"] == data
    decide = f"/api/v1/distillation/proj_air/items/{rev.proposal_id}/decide"
    approval = dict(
        action="approve",
        expected_revision=1,
        expected_manifest_sha256=rev.manifest_sha256,
        expected_evidence_sha256=rev.evidence_sha256,
    )
    for number, issued_type in ((3, "BIGINT"), (4, "DECIMAL"), (5, "STRING")):
        seed_b1(engine, uid, number, issued_type=issued_type)
        for path, body in (
            (ZONE + "/drafts", draft),
            (URL + "/preview", change),
            (decide, approval),
        ):
            denied = client.post(path, json=body)
            assert denied.status_code == 409, denied.text
            assert denied.json()["code"] == "MAPPING_VERSION_STALE"
        assert client.get(URL).json()["data"]["commit_sha"] == data["commit_sha"]
    with create_session_factory(engine)() as session:
        assert len(session.scalars(select(DistillationRevision)).all()) == 2
        assert not session.scalar(
            select(DistillationDecision).filter_by(proposal_id=rev.proposal_id)
        )


def test_binding_preview_validation_and_role_scope(ledger):
    from test_zone_c_git_commit import _seed_user_headers

    client, settings, uid = ledger
    data = client.get(URL).json()["data"]
    change = dict(
        batch_id="b2",
        commit_sha=data["commit_sha"],
        action="bind",
        dataset="air.sales",
        field="os_type",
        concept_ref=ANDROID,
        filter_predicate="os_type = 'android'",
    )
    duplicate = client.post(URL + "/preview", json=change)
    assert duplicate.status_code == 422, duplicate.text
    assert duplicate.json()["code"] == "SEMANTIC_DUPLICATE_BINDING"
    change.update(
        dataset="air.tickets",
        field="terminal_id",
        concept_ref="concept:air__carrier_code",
        filter_predicate="terminal_id = 'sample'",
        role_alias="issuer",
    )
    for invalid in (
        dict(filter_predicate="missing = 'x'"),
        dict(role_alias="a.b"),
        dict(composite_keys=["other"]),
        dict(dataset="other.tickets"),
    ):
        assert client.post(URL + "/preview", json=change | invalid).status_code == 422
    result = client.post(URL + "/preview", json=change)
    assert result.is_success, result.text
    preview = result.json()["data"]
    assert preview["file_path"] == "mappings/air.mapping.yaml"
    doc = yaml.safe_load(preview["yaml_content"])
    assert doc["concept_mappings"][-1] == dict(
        concept="CarrierCode", object_mappings=[dict(expression="tickets.terminal_id")]
    )
    binding = doc["nonportable_extensions"][0]["data"]["bindings"][-1]
    assert binding["fields"] == ["tickets.terminal_id"] and binding["role_alias"] == "issuer"
    assert binding["filter_predicate"] == change["filter_predicate"]
    draft = client.post(
        ZONE + "/drafts",
        json=dict(
            file_path=preview["file_path"],
            operation="update",
            base_commit=preview["base_commit"],
            structured_doc=doc,
            mapping_batch_id="b2",
            mapping_commit_sha=data["commit_sha"],
        ),
    )
    assert draft.status_code == 201, draft.text
    assert client.get(URL).json()["data"] == data
    viewer = _seed_user_headers(settings, user_id="usr_reader", username="other", role_id="user")
    for r in [
        client.get(URL, headers=viewer),
        client.post(URL + "/preview", headers=viewer, json=change),
    ]:
        assert r.status_code == 403
        assert "air.yaml" not in r.text and "terminal_id" not in r.text


def test_entity_detail_shares_physical_gate_and_transitive_refs(ledger):
    client, settings, uid = ledger
    data = client.get(URL).json()["data"]
    detail = client.get(
        ZONE + "/entities", params={"entity_ref": "metric:air__refund_ticket_cnt"}
    ).json()["data"]["selected_entity"]
    assert detail["tree_commit_sha"] == data["commit_sha"]
    assert detail["batch_id"] == "b2" and detail["binding_status"] == "dangling"
    assert not detail["sql_eligible"]
    assert "field:air.sales.refunded" in detail["sources"]
    assert "metric:air__refund_ticket_ratio" in detail["impact_refs"]


def test_remap_rejects_non_numeric_aggregate_in_preview_and_draft(ledger):
    client, _, uid = ledger
    seed_b1(client.app.state.engine, uid, 3)
    head = client.get(URL).json()["data"]["commit_sha"]
    change = _remap("b3", head, "refund_label")
    preview = client.post(URL + "/preview", json=change)
    assert preview.status_code == 422, preview.text
    assert "数值聚合" in preview.json()["message"]
    draft = _refund_draft(client, "b3", head, "refund_label")
    assert draft.status_code == 422, draft.text
    with create_session_factory(client.app.state.engine)() as session:
        assert len(session.scalars(select(DistillationRevision)).all()) == 1


@pytest.mark.parametrize("number, issued_type", [(3, "BIGINT"), (4, "DECIMAL"), (7, "STRING")])
def test_new_batch_after_approval_prevents_git_write(ledger, number, issued_type):
    client, _, uid = ledger
    head = client.get(URL).json()["data"]["commit_sha"]
    resp = _refund_draft(client, "b2", head, "refund_ticket_num")
    assert resp.status_code == 201, resp.text
    rev, approved = _approve_latest_mapping(client)
    assert approved.status_code == 200, approved.text
    seed_b1(client.app.state.engine, uid, number, issued_type=issued_type)
    result = client.post(ZONE + "/commits", json=dict(proposal_id=rev.proposal_id, revision=1))
    assert result.status_code == 409, result.text
    assert result.json()["code"] == "MAPPING_VERSION_STALE"
    assert client.get(URL).json()["data"]["commit_sha"] == head


def test_repeat_pull_does_not_clear_unreviewed_type_drift(ledger):
    client, _, uid = ledger
    for n in (3, 4):
        seed_b1(client.app.state.engine, uid, n, issued_type="DECIMAL")
        items = {a["ref"]: a for a in client.get(URL).json()["data"]["items"]}
        assert items["field:air.sales.issued"]["status"] == "incompatible"
        assert not items["metric:air__net_ticket_cnt"]["sql_eligible"]


@pytest.mark.parametrize("predicate", ["terminal_id", "terminal_id =", "terminal_id = 'x' AND"])
def test_incomplete_or_non_boolean_predicate_is_rejected(ledger, predicate):
    client, _, _ = ledger
    response = client.post(
        URL + "/preview",
        json=dict(
            batch_id="b2",
            commit_sha=client.get(URL).json()["data"]["commit_sha"],
            action="bind",
            dataset="air.tickets",
            field="terminal_id",
            concept_ref="concept:air__carrier_code",
            filter_predicate=predicate,
        ),
    )
    assert response.status_code == 422


def test_derived_metric_requires_current_physical_evidence(ledger):
    client, _, uid = ledger
    path = next(p for p in _air_docs() if p.startswith("semantic"))
    draft = client.post(
        ZONE + "/drafts",
        json=dict(
            file_path=path,
            operation="update",
            yaml_content=_air_docs()[path].replace("当期退票张数率", "退票比率"),
        ),
    )
    assert draft.status_code == 201, draft.text
    rev, approved = _approve_latest_mapping(client)
    assert approved.status_code == 200, approved.text
    seed_b1(client.app.state.engine, uid, 3)
    result = client.post(ZONE + "/commits", json=dict(proposal_id=rev.proposal_id, revision=1))
    assert result.status_code == 409, result.text
    assert result.json()["code"] == "MAPPING_VERSION_STALE"
