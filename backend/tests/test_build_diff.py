"""Compare the published S04/S05/S06 inputs with complete replacement snapshots."""

import json
from copy import deepcopy

import pytest
from sqlalchemy import select
from test_build_sources import compile_project, prepare_warehouse
from test_document_snapshots import ZONE, confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_snapshot_approval import anchor, approve, proposal
from test_zone_b_publication import BASE, CONFIG, pull
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.diff import compare
from semantica_agent.modules.builds.policy import restrict
from semantica_agent.modules.builds.sources import compile_sources
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.snapshot_store import publish

SALES = "hive.air_dw.dws_air_ticket_sales_1d"
ISSUES = "hive.air_dw.dwd_air_order_issue_di"
REFUND = "metric:air__refund_ticket_cnt"
RATIO = "metric:air__refund_ticket_ratio"
NET = "metric:air__net_sales_amt"


def _next(warehouse, pid="proj_dw"):
    base = BASE.replace("proj_dw", pid)
    client, _, factory, root = warehouse
    key = pull(client, base)["batch_id"]
    with factory() as session:
        row = session.get(DtbPullBatch, key)
        tables = list(
            session.scalars(select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == key))
        )
        publish(root, json.loads(row.manifest_json), tables)
    assert client.post(base + "/batches/" + key + "/confirm-import").is_success
    return compile_project(client, pid)


def _report(client, previous, candidate):
    original = deepcopy(candidate)
    with create_session_factory(client.app.state.engine)() as session:
        project = session.get(Project, previous["project_id"])
        report = compare(session, project, previous, candidate)
        assert candidate == original
        assert report == compare(session, project, previous, candidate)
        return report


def _entry(report, name=SALES):
    return next(e for e in report["entries"] if e["table_ref"] == name)


def test_rename_quarantines_three_metrics_without_disabling_unrelated_sales(warehouse):
    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    first = compile_project(client, "proj_dw")
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_comment"] = "新注释"
    intermediate = _next(warehouse)
    comment = _report(client, first, intermediate)
    assert comment["counts"] == dict(UNCHANGED=2, MODIFIED=1, ADDED=0, REMOVED=0)
    assert _entry(comment)["risk"] == "L1" and not comment["disabled"]
    row["column_name"] = "refunded_ticket_cnt"
    current = _next(warehouse)
    report = _report(client, first, current)
    entry = _entry(report)
    assert entry["risk"] == "L3" and entry["evidence"]
    assert all(
        name in str(entry["fields"]) for name in ("refunded_ticket_cnt", "refund_ticket_cnt")
    )
    assert any(REFUND in path and RATIO in path for path in entry["paths"])
    assert {key for key in report["disabled"] if key.startswith("metric:")} == {
        REFUND,
        RATIO,
        "metric:air__net_ticket_cnt",
    }
    assert NET not in report["affected"]
    published = deepcopy(current)
    restrict(published, report["disabled"])
    repeat = _report(client, published, current)
    assert not repeat["disabled"]
    assert REFUND in current["quarantine"]
    with factory.begin() as session:
        session.scalar(
            select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == first["b_version"])
        ).b2_lineage_json = "{}"
    with pytest.raises(ValueError):
        _report(client, first, current)


def test_partition_and_grain_recheck_bindings_and_derived_metrics(warehouse):
    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    first = compile_project(client, "proj_dw")
    row = gateway.tables_rows[0]
    row["seq_no"] = 1
    for i in range(2):
        if i:
            row.update(seq_no=10001, grain=["day_num"])
        report = _report(client, first, _next(warehouse))
        assert {"binding:air__sales_android", REFUND, RATIO, NET} <= report["disabled"].keys()
        assert _entry(report)["risk"] == "L3"


def test_widening_needs_unchanged_nullability_and_compatible_mapping(warehouse, monkeypatch):
    client, gateway, _, _ = warehouse
    original = gateway.poll_query_result

    def integer_first(**kwargs):
        for row in gateway.tables_rows:
            if row["column_name"] == "refund_ticket_cnt":
                row["data_type"] = "INT"
        return original(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(gateway, "poll_query_result", integer_first)
        prepare_warehouse(warehouse)
    first = compile_project(client, "proj_dw")
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["data_type"] = "BIGINT"
    current = _next(warehouse)
    report = _report(client, first, current)
    assert current["evidence"][RATIO]["sql_eligible"]
    assert _entry(report)["risk"] == "L2" and RATIO not in report["disabled"]
    assert RATIO in report["affected"] and NET not in report["affected"]
    row["is_nullable"] = False
    report = _report(client, first, _next(warehouse))
    assert _entry(report)["risk"] == "L3" and RATIO not in report["disabled"]


def test_verified_deletion_and_addition_skip_intermediate_batch(warehouse):
    client, gateway, _, _ = warehouse
    assert client.put(BASE + "/config", json={**CONFIG, "max_deletions": 1}).is_success
    first = _next(warehouse)
    gateway.tables_rows.pop()
    _next(warehouse)
    gateway.tables_rows.append(dict(gateway.tables_rows[0], table_id=120, table_name="tmp_new"))
    report = _report(client, first, _next(warehouse))
    assert report["counts"] == dict(ADDED=1, REMOVED=1, MODIFIED=0, UNCHANGED=1)
    assert _entry(report, "hive.hotel_dw.dwd_hotel_order_di")["risk"] == "L3"


def test_upstream_change_traverses_retired_lineage_without_sql_in_report(warehouse):
    client, gateway, _, _ = warehouse
    task = gateway.tasks_rows[0]
    task.update(
        output_table_name=SALES,
        task_src=f"INSERT OVERWRITE TABLE {SALES} SELECT order_id FROM {ISSUES};",
    )
    prepare_warehouse(warehouse)
    first = compile_project(client, "proj_dw")
    task["task_src"] = f"INSERT OVERWRITE TABLE {SALES} SELECT 1;"
    report = _report(client, first, _next(warehouse))
    assert NET in report["affected"] and NET not in report["disabled"]
    assert "dataset:air.tickets" not in report["disabled"]
    assert any(SALES in p for p in _entry(report, ISSUES)["paths"])
    assert "SELECT" not in str(report) and "INSERT" not in str(report)
    task["task_src"] = f"INSERT OVERWRITE TABLE {SALES} SELECT (a, FROM"
    broken = _report(client, first, _next(warehouse))
    assert broken["impact_known"] and NET not in broken["disabled"]
    assert "table:" + SALES in broken["unknown_lineage_tables"]


def test_new_mentions_use_term_and_scope_and_withdrawal_retires_reviewed_links(kb):
    client, settings = kb
    first = publish_version(client, settings)
    target = "concept:air__order_code"
    draft = proposal(
        client, evidence_items=[dict(anchor(first), target_ref=target, start_line=2, end_line=3)]
    )
    assert approve(client, draft).is_success
    assert client.post(
        "/api/v1/knowledge/proj_kb/zone-c/commits",
        json={"proposal_id": draft["proposal_id"], "revision": 1},
    ).is_success
    before = compile_project(client)
    from test_document_migration import _FakeDualModelClient

    class OtherScope(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["mentions"][0]["applicable_scope"] = "财务订单"
            return result

    client.app.state.zone_a_migration_client = OtherScope()
    confirm(client, settings, stage(client, "财务", filename="finance.md"))
    scoped = compile_project(client)
    assert target not in _report(client, before, scoped)["affected"]
    client.app.state.zone_a_migration_client = _FakeDualModelClient()
    confirm(client, settings, stage(client, "补充", filename="new.md"))
    added = compile_project(client)
    report = _report(client, before, added)
    assert target in report["affected"] and report["documents"]
    assert not report["entries"] and not report["disabled"]
    assert client.patch(
        ZONE + "/documents/" + first["doc_id"] + "/flags", json={"is_deprecated": True}
    ).is_success
    with create_session_factory(client.app.state.engine)() as session:
        current = compile_sources(
            session, settings, session.get(Project, "proj_kb"), allow_stale=True
        )
    report = _report(client, added, current)
    assert target in report["affected"] and "撤回" in str(report["documents"])
    truncated = deepcopy(added)
    truncated["documents"].clear()
    with pytest.raises(ValueError):
        _report(client, added, truncated)
    assert before["mentions"][0]["mention_id"] in report["affected"]
    assert first["doc_id"] not in next(n for n in current["graph"] if n["id"] == target)["sources"]


def test_only_committed_remap_against_exact_snapshot_can_repair_a_removed_column(warehouse):
    from semantica_agent.modules.distillation.models import DistillationRevision

    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    first = compile_project(client, "proj_dw")
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_name"] = "refunded_ticket_cnt"
    missing = _next(warehouse)
    delta = _report(client, first, missing)
    assert REFUND in delta["disabled"] and not missing["evidence"][REFUND]["sql_eligible"]
    published = deepcopy(missing)
    restrict(published, delta["disabled"])
    zone = "/api/v1/knowledge/proj_dw/zone-c"
    preview = client.post(
        zone + "/mapping-ledger/preview",
        json=dict(
            batch_id=missing["b_version"],
            commit_sha=missing["c_commit"],
            action="remap",
            dataset="air.sales",
            field="refunded",
            column="refunded_ticket_cnt",
        ),
    )
    assert preview.is_success, preview.text
    data = preview.json()["data"]
    response = client.post(
        zone + "/drafts",
        json=dict(
            operation="update",
            file_path=data["file_path"],
            base_commit=data["base_commit"],
            yaml_content=data["yaml_content"],
            mapping_batch_id=missing["b_version"],
            mapping_commit_sha=missing["c_commit"],
        ),
    )
    assert response.is_success, response.text
    with factory() as session:
        rev = session.scalars(
            select(DistillationRevision).order_by(DistillationRevision.created_at.desc())
        ).first()
        proposal_id = rev.proposal_id
        approval = dict(
            action="approve", expected_revision=1, expected_manifest_sha256=rev.manifest_sha256
        )
    assert client.post(
        f"/api/v1/distillation/proj_dw/items/{proposal_id}/decide", json=approval
    ).is_success
    assert compile_project(client, "proj_dw") == missing
    response = client.post(zone + "/commits", json={"proposal_id": proposal_id, "revision": 1})
    assert response.is_success, response.text
    fixed = compile_project(client, "proj_dw")
    for prior in (first, published):
        delta = _report(client, prior, fixed)
        for ref in ("field:air.sales.refunded", REFUND, RATIO, "metric:air__net_ticket_cnt"):
            assert ref not in delta["disabled"] and fixed["evidence"][ref]["sql_eligible"]
    later = _next(warehouse)
    assert REFUND not in _report(client, published, later)["disabled"]


def test_unresolved_downstream_cannot_exclude_changed_source(warehouse):
    client, gateway, _, _ = warehouse
    gateway.tasks_rows[0].update(
        output_table_name=SALES, task_src=f"INSERT OVERWRITE TABLE {SALES} SELECT (a, FROM"
    )
    prepare_warehouse(warehouse)
    first = compile_project(client, "proj_dw")
    row = next(r for r in gateway.tables_rows if r["table_name"] == ISSUES.split(".")[-1])
    row["column_name"] = "renamed"
    report = _report(client, first, _next(warehouse))
    assert report["impact_known"] and "table:" + SALES in report["unknown_lineage_tables"]
    assert NET not in report["disabled"]


def test_disabled_lineage_is_local_to_tables(warehouse):
    client, gateway, _, _ = warehouse
    assert client.put(BASE + "/config", json={**CONFIG, "include_lineage": False}).is_success
    gateway.tables_rows[0]["data_type"] = "INT"
    before = _next(warehouse)
    gateway.tables_rows[0]["data_type"] = "BIGINT"
    report = _report(client, before, _next(warehouse))
    assert report["impact_known"] and report["unknown_lineage_tables"]
    assert not report["disabled"]
