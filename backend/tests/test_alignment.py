"""S11.4 exercise the public scan, proposal, and decision boundaries."""

from native_governance_helpers import prepare_warehouse
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import _next

ROOT = "/api/v1/distillation/proj_dw"
SCAN = ROOT + "/alignment/scan"


def data(response):
    assert response.is_success, response.text
    return response.json()["data"]


def test_renamed_physical_field_is_only_a_reviewable_patch(warehouse):
    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_name"] = "refunded_ticket_cnt"
    view = _next(warehouse)
    report = data(client.post(SCAN, json={"limit": 1}))
    assert report["processed"] == 1 and not report["failed"], report
    assert report["b_version"] == view["b_version"]
    assert data(client.get(ROOT + "/alignment"))["b_version"] == view["b_version"]
    stale = client.post(SCAN, json={"expected_b_version": "superseded"})
    assert stale.status_code == 409 and stale.json()["code"] == "ALIGNMENT_STALE"
    first = report["items"][0]
    assert (
        first["alignment_id"]
        and first["alignment_id"]
        == data(client.get(ROOT + "/alignment"))["items"][0]["alignment_id"]
    )
    assert first["target"] == "field:air_order.orders.refunded" and first["direction"] == "b_to_c"
    detail = data(client.get(ROOT + "/items/" + first["proposal_id"]))
    assert detail["source"] == "b_zone_alignment" and detail["status"] == "pending_review"
    assert detail["blocking_count"] and detail["b_snapshot_ref"] == view["b_version"]
    assert "metric:air__refund_ticket_cnt" in detail["affected_metrics"]
    assert detail["field_pairs"][0]["new_field"] == "refunded_ticket_cnt"
    assert detail["files"][0]["structured_doc"]["datasets"][0]["fields"][3]["expression"] == {
        "sql": "refunded_ticket_cnt"
    }


def test_approved_alignment_stays_linked_during_delivery(warehouse):
    from semantica_agent.modules.distillation.models import DistillationProposal

    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_name"] = "refunded_ticket_cnt"
    _next(warehouse)
    issue = data(client.post(SCAN, json={}))["items"][0]
    for status in ("queued", "failed", "needs_reconcile", "conflict"):
        with factory.begin() as db:
            proposal = db.get(DistillationProposal, issue["proposal_id"])
            proposal.status = "approved"
            proposal.commit_status = status
        items = data(client.post(SCAN, json={}))["items"]
        target = next(i for i in items if i["alignment_id"] == issue["alignment_id"])
        assert target["state"] == "pending_publish"
        assert target["proposal_id"] == issue["proposal_id"]
        rows = data(client.get(ROOT + "/inbox"))["items"]
        assert not any(r["work_id"] == issue["alignment_id"] for r in rows)

    body = {k: issue[k] for k in ("reconcile_side", "target_ref", "diff_fingerprint")}
    body.update(expected_scope_epoch=issue["scope_epoch"], reason="已安排人工核对")
    ignores = ROOT + "/alignment/ignores"
    ignored = data(client.post(ignores, json=body))
    for _ in range(2):
        latest = _next(warehouse)
        report = data(client.post(SCAN, json={}))
        assert report["b_version"] == latest["b_version"]
        target = next(i for i in report["items"] if i["alignment_id"] == issue["alignment_id"])
        assert target["state"] == "ignored"
        assert data(client.get(ignores))["items"] == [ignored]
    data(client.delete(ignores + "/" + ignored["ignore_id"]))
    rows = data(client.get(ROOT + "/inbox"))["items"]
    assert not any(r["work_id"] == issue["alignment_id"] for r in rows)


def test_term_search_and_offline_lineage_are_separate_resumable_work(warehouse):
    from warehouse_build_helpers import ISSUES, SALES

    client, gateway, _, _ = warehouse
    gateway.tasks_rows[0].update(
        output_table_name=SALES,
        task_src=f"INSERT OVERWRITE TABLE {SALES} "
        "SELECT COUNT(DISTINCT t.ticket_no) AS issue_ticket_cnt "
        f"FROM {ISSUES} t JOIN {ISSUES} u ON t.order_id=u.order_id "
        "WHERE t.day_num='20250101';",
    )
    prepare_warehouse(warehouse)
    row = next(r for r in gateway.tables_rows if r["column_name"] == "ticket_no")
    row["column_comment"] = "航司二字码"
    _next(warehouse)
    first = data(client.post(SCAN, json={"limit": 1}))
    assert first["processed"] == 1 and first["remaining"] >= 1, first
    assert data(client.get(ROOT + "/alignment")) == first
    second = data(client.post(SCAN, json={}))
    assert not second["remaining"]
    items = first["items"] + second["items"]
    term = next(i for i in items if i["target"] == "concept:air__carrier_code")
    assert term["direction"] == "term_to_b"
    draft = data(client.get(ROOT + "/items/" + term["proposal_id"]))
    assert draft["blocking_count"] and draft["status"] == "pending_review"
    binding = draft["files"][0]["structured_doc"]["concept_mappings"][-1]
    assert binding == dict(
        concept="CarrierCode", object_mappings=[dict(expression="issues.ticket_no")]
    )
    reverse = next(i for i in items if i["target"] == "field:air_order.orders.issued")
    assert reverse["direction"] == "b_to_c"
    assert all(s in str(reverse["evidence"]) for s in ("B2", "B3", "聚合", "过滤", "关联"))
    assert "20250101" not in str(items) and "SELECT" not in str(items)
    repeated = data(client.post(SCAN, json={}))
    assert repeated["coverage_complete"]

    def identities(entries):
        return {
            (i["reconcile_side"], i["scope_epoch"], i["target_ref"], i["diff_fingerprint"]): i[
                "proposal_id"
            ]
            for i in entries
        }

    assert len(repeated["items"]) == len(items) == len(identities(items))
    assert identities(repeated["items"]) == identities(items)
    assert all(i["occurrence_count"] == 2 for i in repeated["items"])


def test_rejection_is_sticky_until_related_evidence_changes(warehouse):
    from warehouse_build_helpers import ISSUES, SALES

    client, gateway, _, _ = warehouse
    task = gateway.tasks_rows[0]
    task.update(
        output_table_name=SALES,
        task_src=f"INSERT OVERWRITE TABLE {SALES} "
        f"SELECT COUNT(t.ticket_no) AS refund_ticket_cnt FROM {ISSUES} t;",
    )
    prepare_warehouse(warehouse)
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_name"] = "refunded_ticket_cnt"
    task["task_src"] = task["task_src"].replace("refund_ticket_cnt", "refunded_ticket_cnt")
    _next(warehouse)
    item = data(client.post(SCAN, json={}))["items"][0]
    assert all(k in str(item["evidence"]) for k in ("B2", "B3"))
    path = ROOT + "/items/" + item["proposal_id"]
    draft = data(client.get(path))
    decision = dict(
        expected_revision=1,
        expected_manifest_sha256=draft["manifest_sha256"],
        expected_evidence_sha256=draft["evidence_sha256"],
    )
    assert client.post(path + "/decide", json=dict(decision, action="approve")).status_code == 409
    assert (
        client.post(
            path + "/decide", json=dict(decision, action="reject", comment="  ")
        ).status_code
        == 422
    )
    data(client.post(path + "/decide", json=dict(decision, action="reject", comment="来源不足")))
    assert data(client.post(SCAN, json={}))["items"][0]["proposal_id"] == item["proposal_id"]
    other = next(r for r in gateway.tables_rows if r["column_name"] == "net_sales_amt")
    other["column_comment"] = "无关字段的变化"
    _next(warehouse)
    assert data(client.post(SCAN, json={}))["items"][0]["proposal_id"] == item["proposal_id"]
    task["task_src"] = task["task_src"].replace("COUNT(", "COUNT(DISTINCT ")
    _next(warehouse)
    fresh = data(client.post(SCAN, json={}))["items"][0]
    assert fresh["previous_proposal_id"] == item["proposal_id"] != fresh["proposal_id"]
    assert "上次" in fresh["reason"] and "去重" in str(fresh["evidence"])
    reopened = client.post(path + "/reopen", json=dict(expected_revision=1))
    assert reopened.status_code == 409 and reopened.json()["code"] == "ALIGNMENT_STALE"
    assert data(client.get(path))["status"] == "rejected"


def test_document_term_can_find_but_cannot_authorize_a_column(warehouse):
    from test_agent_runners_and_probes import PLAT_LITELLM_SECRET
    from test_document_migration import _FakeDualModelClient
    from test_document_snapshots import publish_version, put_migration_models

    client, gateway, _, _ = warehouse
    state = client.app.state
    state.zone_a_migration_client = _FakeDualModelClient()
    data(put_migration_models(client, api_key=PLAT_LITELLM_SECRET))
    version = publish_version(client, state.settings, "初版", "proj_dw")
    prepare_warehouse(warehouse)
    next(r for r in gateway.tables_rows if r["column_name"] == "ticket_no")["column_comment"] = (
        "有效订单"
    )
    _next(warehouse)
    items = data(client.post(SCAN, json={}))["items"]
    assert items and "有效订单" in str(items)
    item = next(i for i in items if version["doc_id"] in str(i["evidence"]))
    assert item["direction"] == "term_to_b" and "ticket_no" in str(item["evidence"])
    assert not item["proposal_id"] and "澄清" in item["reason"]


def test_scan_is_project_scoped_and_requires_an_authorized_delivery(warehouse):
    from test_agent_runners_and_probes import _seed_user

    client, _, _, root = warehouse
    peer = _seed_user(
        client.app.state.settings, user_id="reader", username="reader", role_id="user"
    )
    assert client.post(SCAN, json={}, headers=peer).status_code == 403
    assert client.get(ROOT + "/alignment", headers=peer).status_code == 403
    for limit in (0, 101, True):
        assert client.post(SCAN, json={"limit": limit}).status_code == 422
    assert client.post(SCAN, json={}, headers={"X-Semantica-Project": "other"}).status_code == 404
    assert client.post(SCAN, json={}).status_code == 409
    prepare_warehouse(warehouse)
    root.rename(root.with_name("offline"))
    assert client.post(SCAN, json={}).status_code == 409


def test_equivalent_delivery_refreshes_alignment_without_replacing_the_draft(warehouse):
    import pytest

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.alignment import check_alignment
    from semantica_agent.modules.iam.usecases import resolve_authenticated_session
    from semantica_agent.modules.projects.models import Project

    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_name"] = "refunded_ticket_cnt"
    _next(warehouse)
    item = data(client.post(SCAN, json={}))["items"][0]
    state = client.app.state
    actor = resolve_authenticated_session(
        state.engine, state.settings, client.headers["Authorization"].split()[1]
    )

    def verify():
        with factory() as db:
            check_alignment(db, db.get(Project, "proj_dw"), item["proposal_id"], actor)

    verify()
    other = next(r for r in gateway.tables_rows if r["column_name"] == "net_sales_amt")
    other["column_comment"] = "无关字段变化"
    _next(warehouse)
    assert data(client.post(SCAN, json={}))["items"][0]["proposal_id"] == item["proposal_id"]
    verify()
    path = ROOT + "/items/" + item["proposal_id"]
    data(
        client.patch(
            path + "/draft", json=dict(expected_revision=1, decision_rationale="新基准核对")
        )
    )
    edited = data(client.get(path))
    versions = {edited["b_snapshot_ref"]}
    for _ in range(2):
        latest = _next(warehouse)
        versions.add(latest["b_version"])
        report = data(client.post(SCAN, json={}))
        assert report["b_version"] == latest["b_version"]
        assert report["items"][0]["proposal_id"] == item["proposal_id"]
        current = data(client.get(path))
        assert current["current_revision"] == edited["current_revision"]
        assert current["decision_rationale"] == "新基准核对"
        verify()
    assert len(versions) == 3
    row["column_comment"] = "需要补充证明"
    newer = _next(warehouse)
    with pytest.raises(AppError) as exc:
        verify()
    assert exc.value.code == "ALIGNMENT_STALE"
    latest = data(client.get(ROOT + "/alignment"))
    assert not latest["items"] and latest["b_version"] == newer["b_version"]


def test_ambiguous_term_is_not_bound_by_rank(warehouse):
    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    for row in gateway.tables_rows:
        if row["table_name"] == "dwd_air_order_issue_di" and row["column_name"] in {
            "order_id",
            "ticket_no",
        }:
            row["column_comment"] = "航司二字码"
    _next(warehouse)
    items = data(client.post(SCAN, json={}))["items"]
    term = next(i for i in items if i["target"] == "concept:air__carrier_code")
    assert len(term["evidence"]) == 2 and not term["proposal_id"]
    assert "澄清" in term["reason"]


def test_periodic_reconciliation_recovers_missed_delivery_once(warehouse, monkeypatch):
    from test_wave4_governance_funnel import LATEST, drift_job, run_alignment

    from semantica_agent.modules.distillation.evolution import verification

    client, _, _, _ = warehouse
    engine = client.app.state.engine
    prepare_warehouse(warehouse)
    with monkeypatch.context() as patch:
        patch.setattr(verification, "enqueue_import_alignment", lambda *_: None)
        drift_job(warehouse)
    verification.reconcile_due_alignments(engine)
    job = data(client.get(LATEST))
    assert job["state"] == "pending_dispatch"
    verification.reconcile_due_alignments(engine)
    assert data(client.get(LATEST))["job_id"] == job["job_id"]
    run_alignment(client, job)
    verification.reconcile_due_alignments(engine)
    assert data(client.get(LATEST))["job_id"] == job["job_id"]
    assert data(client.get(ROOT + "/alignment"))["items"]


def test_periodic_reconciliation_waits_for_policy_and_budget(warehouse):
    from test_wave4_governance_funnel import LATEST, drift_job, run_alignment

    from semantica_agent.modules.distillation.evolution.verification import (
        reconcile_due_alignments,
    )

    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    engine = client.app.state.engine
    _, _, first = drift_job(warehouse, cap=1)
    run_alignment(client, first)
    gateway.tables_rows[0]["column_comment"] = "核对新交付"
    second = _next(warehouse)
    assert second["b_version"] != first["b_version"]
    reconcile_due_alignments(engine)
    assert data(client.get(LATEST))["job_id"] == first["job_id"]
    policy = ROOT + "/governance/policy"
    data(client.put(policy, json={"auto_alignment_enabled": False, "auto_alignment_daily_cap": 2}))
    reconcile_due_alignments(engine)
    assert data(client.get(LATEST))["job_id"] == first["job_id"]
    data(client.put(policy, json={"auto_alignment_enabled": True}))
    reconcile_due_alignments(engine)
    assert data(client.get(LATEST))["b_version"] == second["b_version"]
