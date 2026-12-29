"""Physical failures follow the live snapshot. Governance survives batch replacement."""

import json

import pytest
from native_adp_helpers import JOBS, commit_adp, data, native_files, prepare
from sqlalchemy import select
from test_build_diff import NET, RATIO, REFUND, _next
from test_build_incremental import execute, submit
from test_build_sources import prepare_warehouse
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.builds.models import RuntimeDisable


def test_import_rechecks_only_pinned_paths_and_recovers_without_republish(warehouse, monkeypatch):
    from semantica_agent.modules.builds import diff, sources

    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    execute(client, submit(client, "full", JOBS))
    (proof,) = data(client.get(JOBS))["root_cause_groups"]
    assert proof["cause_code"] == "join_proof" and proof["root_ref"] == "join:air__ticket_terminal"
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_name"] = "new_refund"
    _next(warehouse)
    with factory() as db:
        assert db.scalar(select(RuntimeDisable)) is None

    def forbidden(*args, **kwargs):
        raise AssertionError("Online reads must not compile HEAD or compare snapshots")

    with monkeypatch.context() as patch:
        patch.setattr(diff, "compare", forbidden)
        patch.setattr(sources, "compile_sources", forbidden)
        page = data(client.get(JOBS))
    group, existing = page["root_cause_groups"]
    assert page["root_cause_count"] == 2 and existing == proof
    assert group["category"] == "physical" and group["cause_code"] == "b1_missing_column"
    assert group["affected_count"] == len(set(group["affected_refs"]))
    assert {REFUND, RATIO} <= set(group["affected_refs"])
    assert NET not in group["affected_refs"]
    from test_zone_b_publication import pull

    staged = pull(client)
    assert staged["snapshot_status"] == "staged_readonly"
    assert data(client.get(JOBS))["root_cause_groups"] == [group, proof]
    row["column_name"] = "refund_ticket_cnt"
    _next(warehouse)
    restored = data(client.get(JOBS))
    assert restored["current"] == page["current"]
    assert restored["root_cause_groups"] == [proof]
    assert {row["ref"] for row in restored["impacts"]} == set(proof["affected_refs"])


def test_unparsed_lineage_does_not_block_strict_publication(warehouse):
    client, gateway, factory, _ = warehouse
    prepare(warehouse)
    commit_adp(client, native_files())
    execute(client, submit(client, "full", JOBS))
    table = "hive.air_dw.eligible_orders"
    gateway.tasks_rows[0].update(
        output_table_name=table, task_src=f"INSERT OVERWRITE TABLE {table} SELECT (a, FROM"
    )
    _next(warehouse)
    client.app.state.settings.build_strict_isolation = True
    execute(client, submit(client, "incremental", JOBS))
    page = data(client.get(JOBS))
    assert "table:" + table in page["report"]["unknown_lineage_tables"]
    assert not page["report"]["disabled"] and not page["impacts"]
    with factory() as db:
        assert db.scalar(select(RuntimeDisable)) is None


def test_temporary_view_endpoints_do_not_mark_physical_lineage_unknown(warehouse, monkeypatch):
    from test_build_diff import ISSUES, SALES, _report
    from test_build_sources import compile_project

    from semantica_agent.modules.builds import diff as build_diff
    from semantica_agent.modules.builds.table_diff import Table
    from semantica_agent.modules.builds.table_diff import tables as real_tables

    client, _, _, _ = warehouse
    prepare_warehouse(warehouse)
    before = compile_project(client, "proj_dw")
    current = _next(warehouse)

    def _tables_with_temp_views(session, view):
        loaded = real_tables(session, view)
        if view["b_version"] != current["b_version"] or SALES not in loaded:
            return loaded
        sale = loaded[SALES]
        lineage = {
            **sale.lineage,
            "tasks": [{"task_identity_key": "t1", "parse_status": "parsed"}],
            "edges": [
                {
                    "source_table_fqn": ISSUES,
                    "target_table_fqn": None,
                    "source_resolution_status": "resolved",
                    "target_resolution_status": "temporary_view",
                },
                {
                    "source_table_fqn": None,
                    "target_table_fqn": SALES,
                    "source_resolution_status": "temporary_view",
                    "target_resolution_status": "resolved",
                },
                {
                    "source_table_fqn": ISSUES,
                    "target_table_fqn": SALES,
                    "source_resolution_status": "resolved",
                    "target_resolution_status": "resolved",
                },
            ],
        }
        return {**loaded, SALES: Table(sale.entry, sale.schema, lineage)}

    monkeypatch.setattr(build_diff, "tables", _tables_with_temp_views)
    report = _report(client, before, current)
    assert not {"table:" + SALES, "table:" + ISSUES}.intersection(report["unknown_lineage_tables"])
    assert not report["disabled"]


def test_migration_preserves_independent_causes_and_requires_explicit_apply(warehouse):
    from semantica_agent.modules.builds.impacts import (
        B_HISTORICAL_CAUSES,
        cause,
        classify_legacy_disables,
        entries,
        prune_b_historical_disables,
    )
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.iam.models import AuthAuditLog

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    job = submit(client, "full", JOBS)
    execute(client, job)
    pid = "proj_dw"
    with factory.begin() as db:
        view = json.loads(db.get(Build, job).manifest)
        stale = [cause(view, REFUND, code, code) for code in sorted(B_HISTORICAL_CAUSES)]
        stale.extend(
            cause(view, REFUND, "unknown", reason, reason)
            for reason in (
                "数据集缺少经证明的物理粒度",
                "field:x 未通过校验",
                "退款不可用于生成 SQL",
                "B 区待重验 · sales",
                "B 区依赖范围未知",
            )
        )
        for reason in (
            "删除表，原引用悬空",
            "查询权限变化",
            "分区变化",
            "主键变化",
            "分区证明变化",
            "B 区待重验 · hive.air_dw.orders · 粒度变化",
        ):
            code = "grain_proof" if reason.endswith("粒度变化") else "unknown"
            stale.append(cause(view, REFUND, code, f"{view['b_version']} · {reason}", reason))
        keep = [
            cause(view, REFUND, code, code)
            for code in (
                "evidence_damaged",
                "source_withdrawn",
                "business_conflict",
                "missing_exception",
                "deprecated",
            )
        ]
        keep[0]["approvals"] = [["proposal", 7]]
        grain = stale[-1]["reason"]
        for identity in ({"table_fqn": "hive.air_dw.orders"}, {"declaration_id": "decl"}):
            keep.append(dict(cause(view, REFUND, "grain_proof", str(identity), grain), **identity))
        keep.append(
            dict(cause(view, REFUND, "unknown", "manual", "未通过校验"), confirmed_at="confirmed")
        )
        uncertain = cause(view, REFUND, "unknown", "legacy", "来源不明")
        raw = json.dumps([*stale, *keep, uncertain])
        db.add(RuntimeDisable(project_id=pid, ref=REFUND, source_job_id=job, reasons=raw))
        db.add(
            RuntimeDisable(
                project_id=pid, ref=NET, source_job_id=job, reasons=json.dumps(["B 区依赖范围未知"])
            )
        )
    with factory.begin() as db:
        plan = classify_legacy_disables(db, pid)
        assert prune_b_historical_disables(db, pid) == plan
        assert db.get(RuntimeDisable, (pid, REFUND)).reasons == raw
        assert {i["id"] for i in plan["b_historical"] if i["ref"] == REFUND} == {
            i["id"] for i in stale
        }
        assert {i["id"] for i in plan["governance_preserved"]} == {i["id"] for i in keep}
        assert plan["unclassified_review"] == [{"id": uncertain["id"], "ref": REFUND}]
        assert set(entries(db, view)) == {i["id"] for i in [*keep, uncertain]}
        assert prune_b_historical_disables(db, pid, dry_run=False) == plan
    with factory() as db:
        assert db.get(RuntimeDisable, (pid, NET)) is None
        assert json.loads(db.get(RuntimeDisable, (pid, REFUND)).reasons) == [*keep, uncertain]
        assert not classify_legacy_disables(db, pid)["b_historical"]
        audit = db.scalar(
            select(AuthAuditLog).filter_by(project_id=pid, action="prune_b_historical_disables")
        )
        assert audit.reason_code == "removed=16,preserved=8,review=1"


def test_deleted_metric_stays_blocked_after_isolated_release_and_rollback(warehouse):
    from native_adp_helpers import MODEL, build_release
    from test_build_diff import _report
    from test_build_rollback import _rollback_url
    from test_native_scoped_metrics import documents
    from test_withdrawal_disable_propagation import GMV, search

    client, gateway, *_ = warehouse
    prepare(warehouse)
    commit_adp(client, native_files())
    first = build_release(client)
    assert search(warehouse, first)["evidence"][GMV]["sql_eligible"]
    gateway.tables_rows[1]["column_name"] = "renamed"
    _next(warehouse)
    isolated = build_release(client)
    assert not search(warehouse, isolated)["evidence"][GMV]["sql_eligible"]
    model = documents()[MODEL]
    del model["datasets"][0]["metrics"]
    commit_adp(client, [dict(operation="update", file_path=MODEL, structured_doc=model)])
    retired = build_release(client)
    assert GMV not in search(warehouse, retired)["evidence"]
    with warehouse[2]() as db:
        from semantica_agent.modules.builds.policy import baseline

        previous = baseline(db, "proj_dw", isolated)
        candidate = baseline(db, "proj_dw", retired)
    # The compiler also omits explicitly deprecated metrics from evidence,
    # preserving the retirement reason in quarantine.
    candidate["quarantine"][GMV] = ["已废弃：旧口径"]
    assert _report(client, previous, candidate)["disabled"][GMV] == ["已废弃：旧口径"]
    gateway.tables_rows[1]["column_name"] = "paid_cny"
    _next(warehouse)
    rollback = data(client.post(_rollback_url(first, JOBS), json=dict(expected_release_id=retired)))
    assert GMV in rollback["disabled"]
    assert not search(warehouse, first)["evidence"][GMV]["sql_eligible"]
    (group,) = data(client.get(JOBS))["root_cause_groups"]
    assert group["cause_code"] == "deprecated" and group["root_ref"] == GMV


def test_legacy_column_changes_stop_blocking_restored_table(warehouse):
    from test_withdrawal_disable_propagation import GMV

    from semantica_agent.modules.builds.diff import reason_code
    from semantica_agent.modules.builds.impacts import (
        active_blocks,
        cause,
        classify_legacy_disables,
    )
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.table_diff import classify, tables

    client, gateway, factory, _ = warehouse
    prepare(warehouse)
    commit_adp(client, native_files())
    job = submit(client, "full", JOBS)
    execute(client, job)
    row = gateway.tables_rows[1]
    original = row.copy()
    row.update(query_policy="lineage_only", is_nullable=False, seq_no=10001)
    restricted = _next(warehouse)
    row.clear()
    row.update(original)
    restored = _next(warehouse)
    table = "hive.air_dw.eligible_orders"
    pid = "proj_dw"
    with factory.begin() as db:
        view = json.loads(db.get(Build, job).manifest)
        _, changes = classify(table, tables(db, view)[table], tables(db, restricted)[table])
        reasons = [r for level, r, _, _ in changes if level == "L3"]
        assert {
            "查询权限变化",
            "paid_cny 可空性变化",
            "paid_cny 分区状态变化",
            "paid_cny 位置变化",
        } <= set(reasons)
        # Legacy compare emitted bare table reasons and prefixed dependent reasons.
        for ref, prefix in (("table:" + table, ""), (GMV, f"B 区待重验 · {table} · ")):
            items = [
                cause(view, ref, reason_code(text), f"{restricted['b_version']} · {text}", text)
                for text in (prefix + reason for reason in reasons)
            ]
            db.add(
                RuntimeDisable(
                    project_id=pid, ref=ref, source_job_id=job, reasons=json.dumps(items)
                )
            )
        db.flush()
        plan = classify_legacy_disables(db, pid)
        assert len(plan["b_historical"]) == 2 * len(reasons), plan
        assert GMV not in active_blocks(db, restored)
        from semantica_agent.modules.builds.impacts import _classification

        for extra in (
            ("unknown", "支付金额 可空性变化"),
            ("unknown", "支付金额 分区状态变化"),
            ("unknown", "支付金额 位置变化"),
            ("unknown", "3d_amount 位置变化"),
        ):
            item = cause(view, GMV, extra[0], extra[1], extra[1])
            assert _classification(item) == "b_historical", extra
        uncertain = [
            cause(view, GMV, code, text, text)
            for code, text in (
                ("unknown", "人工备注 paid_cny 位置变化"),
                ("unknown", "人工备注（支付金额） 位置变化"),
                ("unknown", "人工备注、paid_cny 位置变化"),
                ("unknown", "B 区待重验 · orders · 人工备注 paid_cny 位置变化"),
                ("physical", f"B 区待重验 · {table} · 待人工核对"),
                ("unknown", f"B 区待重验 · {table} · 旧原因未分类"),
            )
        ]
        confirmed = dict(
            cause(view, GMV, "unknown", "confirmed", "paid_cny 位置变化"), confirmed_at="confirmed"
        )
        physical = cause(
            view, GMV, "physical", "legacy", f"B 区待重验 · {table} · paid_cny 位置变化"
        )
        db.get(RuntimeDisable, (pid, GMV)).reasons = json.dumps([*uncertain, confirmed, physical])
        db.flush()
        plan = classify_legacy_disables(db, pid)
        assert {i["id"] for i in plan["unclassified_review"]} == {i["id"] for i in uncertain}
        assert plan["governance_preserved"] == [dict(ref=GMV, id=confirmed["id"])]
        assert dict(ref=GMV, id=physical["id"]) in plan["b_historical"]
        assert GMV in active_blocks(db, view)


@pytest.mark.parametrize("drifted_type", ["STRING", "INT", "DOUBLE"])
def test_isolated_type_drift_tracks_live_semantics_and_keeps_release_gate(warehouse, drifted_type):
    from native_adp_helpers import build_release
    from test_withdrawal_disable_propagation import GMV

    from semantica_agent.modules.builds.policy import baseline
    from semantica_agent.modules.builds.views import _runtime_blocks
    from semantica_agent.modules.projects.models import Project

    client, gateway, factory, _ = warehouse
    prepare(warehouse)
    commit_adp(client, native_files())
    build_release(client)
    gateway.tables_rows[1]["data_type"] = drifted_type
    _next(warehouse)
    isolated = build_release(client)
    (initial,) = data(client.get(JOBS))["root_cause_groups"]
    assert initial["cause_code"] == "b1_type_drift" and GMV in initial["affected_refs"]
    _next(warehouse)
    (group,) = data(client.get(JOBS))["root_cause_groups"]
    assert group["cause_code"] == "b1_type_drift" and GMV in group["affected_refs"]
    assert group["root_ref"] == "table:hive.air_dw.eligible_orders"
    if drifted_type in ("INT", "DOUBLE"):
        gateway.tables_rows[1]["data_type"] = "DOUBLE" if drifted_type == "INT" else "INT"
        _next(warehouse)
        (switched,) = data(client.get(JOBS))["root_cause_groups"]
        assert switched["cause_code"] == "b1_type_drift" and GMV in switched["affected_refs"]
    gateway.tables_rows[1]["data_type"] = "BIGINT"
    _next(warehouse)
    assert not data(client.get(JOBS))["root_cause_groups"]
    with factory() as db:
        project = db.get(Project, "proj_dw")
        view = baseline(db, "proj_dw", isolated)
        blocks = _runtime_blocks(
            db, client.app.state.settings, project, view, include_quarantine=True
        )
        assert blocks[GMV] == ["固定发布未授予 SQL 执行资格"]
    rebuilt = build_release(client)
    with factory() as db:
        assert baseline(db, "proj_dw", rebuilt)["evidence"][GMV]["sql_eligible"]
    assert not data(client.get(JOBS))["impacts"]


def test_semantic_type_checks_cover_composite_keys_variants_and_join_alignment():
    from copy import deepcopy

    from test_mapping_physical import JOIN, _air, _tables

    from semantica_agent.modules.builds.table_diff import current_physical_failures
    from semantica_agent.modules.semantics.validator import load_strict_yaml

    assets, rows = _air()
    entity = assets["concept:air__plating_carrier"].payload
    entity["identify_by"].append("second_code")
    entity["relations"].append(dict(entity["relations"][0], name="second_code"))
    binding = "binding:air__sales_plating"
    assets[binding].payload["composite_keys"].append("main_carrier")
    assets[binding].payload["fields"].append("sales.main_carrier")
    assets[NET].payload["metric_variants"] = [{"sql": "SUM(issued)"}]
    tables = {
        "table:" + name: dict(
            id="table:" + name, zone="B", payload=load_strict_yaml(t.b1_ossie_yaml)
        )
        for name, t in _tables(rows).items()
    }
    graph = [
        dict(id=k, zone="C", kind=a.kind, payload=a.payload)
        for k, a in assets.items()
        if a.kind == "concept"
    ]
    evidence = {
        ref: dict(payload=a.payload, table_ref=a.table_ref, column=a.column, sql_eligible=True)
        for ref, a in assets.items()
    }
    view = dict(graph=[*graph, *tables.values()], evidence=evidence)
    broken = deepcopy(tables)
    targets = {
        "field:air.sales.main_carrier": "BIGINT",
        "field:air.sales.issued": "STRING",
        "field:air.terminals.terminal_id": "BIGINT",
        "field:air.terminals.day_num": "DATE",
    }
    for ref, value in targets.items():
        asset = assets[ref]
        columns = broken["table:" + asset.table_ref]["payload"]["columns"]
        next(c for c in columns if c["name"] == asset.column)["data_type"] = value
    findings = {
        (r, f)
        for r, code, _, f in current_physical_failures(view, broken)
        if code == "b1_type_drift"
    }
    assert {
        (binding, "field:air.sales.main_carrier"),
        (NET, "field:air.sales.issued"),
        (JOIN, "field:air.terminals.terminal_id"),
        (JOIN, "field:air.terminals.day_num"),
    } <= findings
    # Even if the raw fields were eligible, their bad types cannot anchor recovery.
    view["graph"] = [*graph, *broken.values()]
    assert not list(current_physical_failures(view, tables))


def test_staged_pull_keeps_delivered_join_and_pending_build(warehouse, monkeypatch):
    from test_join_proofs import JOIN, METRIC, approved, release
    from test_zone_b_publication import pull

    from semantica_agent.modules.builds import worker
    from semantica_agent.modules.builds.join_guard import join_blocks
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.semantics.join_proofs import report_for

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    digest, item = approved(client)
    # Stage after source compilation, immediately before the worker's publication fence.
    publish = worker._publish

    def stage_then_publish(*args):
        assert pull(client)["snapshot_status"] == "staged_readonly"
        return publish(*args)

    monkeypatch.setattr(worker, "_publish", stage_then_publish)
    read = release(warehouse)
    view = read().manifest
    assert view["evidence"][JOIN]["sql_eligible"]
    assert pull(client)["snapshot_status"] == "staged_readonly"
    assert not data(client.get(JOBS))["root_cause_groups"]
    with factory() as db:
        project = db.get(Project, "proj_dw")
        assert report_for(db, view["join_proofs"][JOIN]["scope"], digest)
        assert not join_blocks(db, project, view, actor_user_id=None, permission="ask:chat")
    assert read().manifest["evidence"][METRIC]["sql_eligible"]
    assert read().manifest["b_version"] == view["b_version"]
    detail = data(client.get(f"/api/v1/distillation/proj_dw/items/{item['proposal_id']}"))
    assert detail["delivery"]["eligibility"] == "eligible"


def test_same_commit_republished_on_new_batch_matches_delivery_detail(warehouse):
    from native_adp_helpers import REVIEW, build_release
    from test_distillation_review_projections import _assert_delivery

    client, gateway, *_ = warehouse
    prepare(warehouse)
    commit_adp(client, native_files())
    build_release(client)
    gateway.tables_rows.append(dict(gateway.tables_rows[1], column_name="unrelated", seq_no=4))
    _next(warehouse)
    release = build_release(client)
    (card,) = data(client.get(REVIEW + "/items", params={"status": "approved"}))["items"]
    detail = data(client.get(f"{REVIEW}/items/{card['proposal_id']}"))
    delivery = _assert_delivery(card, detail)
    assert delivery["current_release"] == release
    assert delivery["eligibility"] == "eligible"
    assert delivery["effective"]
    gateway.tables_rows[1]["data_type"] = "STRING"
    _next(warehouse)
    (blocked,) = data(client.get(REVIEW + "/items", params={"status": "approved"}))["items"]
    detail = data(client.get(f"{REVIEW}/items/{card['proposal_id']}"))
    assert _assert_delivery(blocked, detail)["eligibility"] == "blocked"
    build_release(client)
    (isolated,) = data(client.get(REVIEW + "/items", params={"status": "approved"}))["items"]
    detail = data(client.get(f"{REVIEW}/items/{card['proposal_id']}"))
    delivery = _assert_delivery(isolated, detail)
    assert delivery["eligibility"] == "blocked" and not delivery["effective"]


def test_missing_column_groups_merge_aliases_but_keep_governance_ids():
    from semantica_agent.modules.builds.usecases import root_cause_groups

    def missing(ref, table):
        return dict(
            id=ref,
            ref=ref,
            table_fqn=table,
            column="paid_cny",
            cause_code="b1_missing_column",
            reason="缺列 paid_cny",
        )

    a = missing("field:a", "Hive.Air.Orders")
    b = missing("field:b", "hive.air.orders")
    governance = [dict(id=i, ref="metric:m", cause_code="deprecated", reason="废弃") for i in "xy"]
    groups = root_cause_groups({"field:a": [a], "field:b": [b], "metric:m": [a, b, *governance]})
    assert len(groups) == 3
    (physical,) = [g for g in groups if g.category == "physical"]
    assert physical.affected_refs == ["field:a", "field:b", "metric:m"]
