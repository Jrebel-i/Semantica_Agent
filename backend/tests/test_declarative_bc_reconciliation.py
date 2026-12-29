"""Exercise ADR 0004 through delivered snapshots, Git, review and release APIs."""

import json
from datetime import UTC, datetime

from identity_helpers import seed_user_headers
from native_governance_helpers import prepare_warehouse
from sqlalchemy import select
from test_alignment import ROOT, SCAN, data
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import _next

from semantica_agent.modules.distillation.alignment import AlignmentIgnore, Scan, Target
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.iam.models import IamRole
from semantica_agent.modules.projects.models import Project, ProjectMember

PID = "proj_dw"
ALIGN = ROOT + "/alignment"
IGNORES = ALIGN + "/ignores"


def column(gateway, name):
    return next(r for r in gateway.tables_rows if r["column_name"] == name)


def rename(warehouse):
    row = column(warehouse[1], "refund_ticket_cnt")
    row["column_name"] = "refunded_ticket_cnt"
    _next(warehouse)
    return row


def scan(client, **kwargs):
    return data(client.post(SCAN, json=kwargs))


def test_repeat_and_redelivery_keep_one_proposal(warehouse):
    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    with factory() as db:
        original = set(db.scalars(select(DistillationProposal.proposal_id)))
    rename(warehouse)
    first = scan(client)["items"][0]
    assert first.get("state") == "in_review" and first["proposal_id"]
    assert first["diff_kind"] == "column_missing"
    assert first["expected"]["column"] == "refund_ticket_cnt"
    assert first["observed"]["candidates"] == ["refunded_ticket_cnt"]
    for count in (2, 3):
        if count == 3:
            column(gateway, "net_sales_amt")["column_comment"] = "无关修改"
            _next(warehouse)
        again = scan(client)["items"][0]
        assert again["proposal_id"] == first["proposal_id"]
        assert again["diff_fingerprint"] == first["diff_fingerprint"]
        assert again["occurrence_count"] == count and again["generation"] == count
        with factory() as db:
            targets = db.scalars(select(Target)).all()
            proposals = db.scalars(select(DistillationProposal.proposal_id)).all()
            assert len(proposals) == len(original) + 1
            assert set(proposals) == original | {first["proposal_id"]}
            assert len(targets) == 1
            assert {
                (t.project_id, t.reconcile_side, t.scope_epoch, t.target_ref, t.diff_fingerprint)
                for t in targets
            } == {(PID, "c_head", 1, first["target_ref"], first["diff_fingerprint"])}
            assert targets[0].occurrence_count == count


def listed(client, **params):
    return data(client.get(ALIGN, params=params))["items"]


def ignore_body(item):
    return dict(
        reconcile_side=item["reconcile_side"],
        target_ref=item["target_ref"],
        diff_fingerprint=item["diff_fingerprint"],
        expected_scope_epoch=item["scope_epoch"],
        reason="待数仓确认",
    )


def test_ignore_replay_cancel_and_new_epoch(warehouse):
    from semantica_agent.modules.warehouse.models import DtbPullConfig

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    rename(warehouse)
    first = scan(client)["items"][0]
    body = ignore_body(first)
    assert (
        client.post(
            IGNORES, json={k: v for k, v in body.items() if k != "expected_scope_epoch"}
        ).status_code
        == 422
    )
    record = data(client.post(IGNORES, json=body))
    assert data(client.post(IGNORES, json=body)) == record
    assert data(client.get(IGNORES))["items"] == [record]
    assert listed(client, state="ignored")[0]["proposal_id"] == first["proposal_id"]
    _next(warehouse)
    ignored = scan(client)["items"][0]
    assert ignored["state"] == "ignored" and ignored["proposal_id"] == first["proposal_id"]
    data(client.delete(IGNORES + "/" + record["ignore_id"]))
    assert listed(client, state="open")[0]["diff_fingerprint"] == first["diff_fingerprint"]
    data(client.post(IGNORES, json=body))
    with factory.begin() as db:
        db.get(DtbPullConfig, "proj_dw").scope_epoch += 1
    assert data(client.get(IGNORES))["items"] == []
    newest = scan(client)["items"][0]
    assert newest["state"] == "in_review" and newest["scope_epoch"] == first["scope_epoch"] + 1
    replay = client.post(IGNORES, json=body)
    assert replay.status_code == 409 and replay.json()["code"] == "ALIGNMENT_SCOPE_EPOCH_MISMATCH"
    with factory() as db:
        assert not db.scalar(select(AlignmentIgnore).filter_by(project_id=PID, scope_epoch=2))


def test_resolved_target_survives_unignore(warehouse):
    client = warehouse[0]
    prepare_warehouse(warehouse)
    row = rename(warehouse)
    item = scan(client)["items"][0]
    record = data(client.post(IGNORES, json=ignore_body(item)))
    row["column_name"] = "refund_ticket_cnt"
    _next(warehouse)
    assert scan(client)["coverage_complete"]
    assert data(client.get(IGNORES))["items"] == [record]
    resolved = listed(client, state="resolved")
    assert [i["diff_fingerprint"] for i in resolved] == [item["diff_fingerprint"]]
    data(client.delete(IGNORES + "/" + record["ignore_id"]))
    assert listed(client, state="resolved") == resolved and not listed(client)


def test_ignore_permissions_and_archive(warehouse):
    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    rename(warehouse)
    body = ignore_body(scan(client)["items"][0])
    headers = seed_user_headers(client.app.state.settings, user_id="peer", username="peer")
    now = datetime.now(UTC)
    with factory.begin() as db:
        db.add(
            ProjectMember(
                project_id=PID, user_id="peer", role_id="user", created_at=now, updated_at=now
            )
        )
    for permission in (None, "knowledge:assets", "distill:manage"):
        if permission:
            with factory.begin() as db:
                db.get(IamRole, "user").permissions_json = json.dumps([permission])
        auth = headers if permission else {"Authorization": ""}
        expected = 403 if permission else 401
        assert client.get(IGNORES, headers=auth).status_code == expected
        assert client.post(IGNORES, headers=auth, json=body).status_code == expected
        assert client.delete(IGNORES + "/missing", headers=auth).status_code == expected
    record = data(client.post(IGNORES, json=body))
    with factory.begin() as db:
        db.get(Project, PID).status = "archived"
    assert client.post(IGNORES, json=body).status_code == 409
    assert client.delete(IGNORES + "/" + record["ignore_id"]).status_code == 409


def test_only_complete_generation_closes_absent_and_reopens_recurring(warehouse):
    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    row = rename(warehouse)
    first = scan(client)["items"][0]
    row["column_name"] = "refund_ticket_cnt"
    column(gateway, "net_sales_amt")["data_type"] = "STRING"
    column(gateway, "ticket_no")["column_comment"] = "航司二字码"
    _next(warehouse)
    page = scan(client, limit=1)
    assert page["remaining"] and not page["coverage_complete"]
    assert not listed(client, state="resolved")
    assert first["proposal_id"] in {i["proposal_id"] for i in listed(client, state="in_review")}
    last = scan(client)
    assert last["generation"] == page["generation"] and last["coverage_complete"]
    assert listed(client, state="resolved")[0]["diff_fingerprint"] == first["diff_fingerprint"]
    items = page["items"] + last["items"]
    assert any("b1_type_drift" in i["reason_codes"] for i in items)
    assert any(i["direction"] == "term_to_b" for i in items)
    rename(warehouse)
    again = scan(client)["items"][0]
    assert again["state"] == "open" and again["occurrence_count"] == 2
    assert again["proposal_id"] == first["proposal_id"]


def test_live_is_separate_and_staged_does_not_mask_delivery(warehouse):
    from native_adp_helpers import build_release
    from test_zone_b_publication import pull

    client, _, _, _ = warehouse
    prepare_warehouse(warehouse)
    assert client.post(SCAN, json={"reconcile_side": "c_live"}).status_code == 409
    build_release(client)
    rename(warehouse)
    assert pull(client)["snapshot_status"] == "staged_readonly"
    head = scan(client)
    live = scan(client, reconcile_side="c_live")
    assert head["b_version"] == live["b_version"]
    assert head["items"][0]["proposal_id"] and not live["items"][0]["proposal_id"]
    assert live["items"][0]["reconcile_side"] == "c_live"
    scan(client)
    assert listed(client, reconcile_side="c_live")[0]["occurrence_count"] == 1
    assert listed(client)[0]["occurrence_count"] == 2


def test_preaggregation_is_a_current_risk_without_a_previous_batch(warehouse):
    from warehouse_build_helpers import ISSUES, SALES

    client, gateway, _, _ = warehouse
    gateway.tasks_rows[0].update(
        output_table_name=SALES,
        task_src=f"INSERT OVERWRITE TABLE {SALES} "
        f"SELECT COUNT(t.ticket_no) AS issue_ticket_cnt FROM {ISSUES} t GROUP BY t.order_id;",
    )
    prepare_warehouse(warehouse)
    items = scan(client)["items"]
    assert any("b3_pre_aggregated" in i["reason_codes"] for i in items)


def test_failure_on_earlier_page_cannot_close_missing_targets(warehouse, monkeypatch):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation import alignment

    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    column(gateway, "net_sales_amt")["data_type"] = "STRING"
    _next(warehouse)
    before = scan(client)["items"][0]
    column(gateway, "net_sales_amt")["data_type"] = "BIGINT"
    column(gateway, "ticket_no")["column_comment"] = "航司二字码"
    rename(warehouse)

    def reject(*args, **kwargs):
        raise AppError.conflict("SOURCE_CHANGED", "待核对")

    with monkeypatch.context() as patch:
        patch.setattr(alignment, "validate_ledger_draft", reject)
        first = scan(client, limit=1)
    assert first["failed"] == 1 and first["remaining"]
    last = scan(client)
    assert not last["coverage_complete"] and last["failed_count"] == 1
    assert not listed(client, state="resolved")
    assert scan(client)["coverage_complete"]
    assert listed(client, state="resolved")[0]["diff_fingerprint"] == before["diff_fingerprint"]


def test_review_after_equivalent_delivery_commits_and_leaves_live_unchanged(warehouse):
    from native_adp_helpers import ZONE, build_release

    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    build_release(client)
    rename(warehouse)
    item = scan(client)["items"][0]
    path = ROOT + "/items/" + item["proposal_id"]
    original = data(client.get(path))
    column(gateway, "net_sales_amt")["column_comment"] = "无关修改"
    _next(warehouse)
    assert scan(client)["items"][0]["proposal_id"] == item["proposal_id"]
    approved = approve_rename(client, item, original=original)
    data(client.post(ZONE + "/commits", json=approved))
    assert scan(client)["coverage_complete"]
    assert listed(client, state="resolved")[0]["proposal_id"] == item["proposal_id"]
    live = scan(client, reconcile_side="c_live")["items"][0]
    assert live["diff_kind"] == "column_missing" and live["state"] == "pending_publish"
    assert live["proposal_id"] == item["proposal_id"]
    build_release(client)
    assert scan(client, reconcile_side="c_live")["coverage_complete"]
    assert not listed(client, reconcile_side="c_live")


def approve_rename(client, item, *, original=None):
    path = ROOT + "/items/" + item["proposal_id"]
    redelivered = original is not None
    original = original or data(client.get(path))
    draft = data(
        client.patch(
            path + "/draft",
            json=dict(
                expected_revision=1,
                pending_items=[
                    dict(p, status="RESOLVED", resolution_note="已核实改名")
                    for p in original["pending_items"]
                ],
                field_pairs=[dict(p, status="matched") for p in original["field_pairs"]],
                decision_rationale="核对新批次",
            ),
        )
    )
    decision = dict(
        action="approve",
        expected_revision=2,
        expected_manifest_sha256=draft["manifest_sha256"],
        expected_evidence_sha256=draft["evidence_sha256"],
    )
    if redelivered:
        stale = dict(decision, expected_evidence_sha256=original["evidence_sha256"])
        assert client.post(path + "/decide", json=stale).status_code == 409
        data(client.post(IGNORES, json=ignore_body(item)))
    data(client.post(path + "/decide", json=decision))
    return dict(proposal_id=item["proposal_id"], revision=2)


def test_historical_ledger_uses_first_delivery_instead_of_first_pull(warehouse):
    from native_adp_helpers import ZONE
    from test_zone_b_publication import pull

    client, gateway, _, _ = warehouse
    column(gateway, "net_sales_amt")["data_type"] = "STRING"
    assert pull(client)["snapshot_status"] == "staged_readonly"
    prepare_warehouse(warehouse)
    ledger = ZONE + "/mapping-ledger"
    first = data(client.get(ledger))["batch_id"]
    _next(warehouse)
    historical = data(client.get(ledger, params={"batch_id": first}))
    assert historical["read_only"]
    field = next(i for i in historical["items"] if i.get("column") == "net_sales_amt")
    assert field["status"] == "valid" and not field["sql_eligible"]


def test_staged_pull_does_not_invalidate_approved_alignment(warehouse):
    from native_adp_helpers import ZONE
    from test_zone_b_publication import pull

    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    rename(warehouse)
    report = scan(client)
    approved = approve_rename(client, report["items"][0])
    column(gateway, "refunded_ticket_cnt")["column_name"] = "another_name"
    staged = pull(client)
    assert staged["snapshot_status"] == "staged_readonly"
    assert staged["batch_id"] != report["b_version"]
    assert data(client.post(ZONE + "/commits", json=approved))["commit_sha"]


def test_commit_publish_and_rollback_automatically_refresh_alignment(warehouse):
    from native_adp_helpers import JOBS, ZONE, build_release
    from test_build_rollback import _rollback_url
    from test_wave4_governance_funnel import LATEST, drift_job, run_alignment

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    old = build_release(client)
    _, _, initial = drift_job(warehouse, cap=4)
    run_alignment(client, initial)
    seen = {initial["job_id"]}

    def refresh(side):
        job = data(client.get(LATEST))
        assert job["job_id"] not in seen and job["b_version"] == initial["b_version"]
        seen.add(job["job_id"])
        run_alignment(client, job)
        with factory() as db:
            record = db.get(Scan, (PID, side))
            assert record.coverage_complete and record.b_version == initial["b_version"]
            return record.inputs

    approved = approve_rename(client, listed(client)[0])
    commit = data(client.post(ZONE + "/commits", json=approved))
    assert refresh("c_head")["c_commit"] == commit["commit_sha"]
    new = build_release(client)
    assert refresh("c_live")["release_id"] == new
    assert not listed(client, reconcile_side="c_live")
    data(client.post(_rollback_url(old, JOBS), json=dict(expected_release_id=new)))
    assert refresh("c_live")["release_id"] == old
    reopened = listed(client, reconcile_side="c_live", state="open")
    assert [item["diff_kind"] for item in reopened] == ["column_missing"]


def test_alignment_failure_rolls_back_only_the_optional_job(warehouse, monkeypatch):
    from native_adp_helpers import ZONE, build_release
    from test_wave4_governance_funnel import LATEST, drift_job, run_alignment

    from semantica_agent.modules.distillation.evolution import verification

    client = warehouse[0]
    prepare_warehouse(warehouse)
    _, _, initial = drift_job(warehouse)
    run_alignment(client, initial)
    approved = approve_rename(client, listed(client)[0])
    enqueue = verification.enqueue_project_alignment
    attempts = []

    def fail_after_enqueue(db, pid):
        job = enqueue(db, pid)
        db.flush()
        attempts.append(job.job_id)
        raise RuntimeError("alignment unavailable")

    monkeypatch.setattr(verification, "enqueue_project_alignment", fail_after_enqueue)
    assert data(client.post(ZONE + "/commits", json=approved))["commit_sha"]
    assert build_release(client)
    assert len(attempts) == 2 and initial["job_id"] not in attempts
    assert data(client.get(LATEST))["job_id"] == initial["job_id"]


def assert_revocation_rejects_write(warehouse, kind, revoke):
    import pytest

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation import alignment
    from semantica_agent.modules.iam.usecases import resolve_authenticated_session

    client, _, factory, _ = warehouse
    state = client.app.state
    actor = resolve_authenticated_session(
        state.engine, state.settings, client.headers["Authorization"].split()[1]
    )
    with factory() as db:
        generation = db.get(Scan, (PID, "c_head")).generation
        snapshot = alignment.discover(
            db, state.settings, db.get(Project, PID), actor.user.user_id, "c_head"
        )
    assert not any(c.diff_kind == kind for _, c in snapshot[2])
    revoke()
    with pytest.raises(AppError) as error, factory.begin() as db:
        project, actor = alignment._warehouse(db, PID, actor, True)
        alignment.reconcile(db, project, actor, "race", snapshot, 60)
    assert error.value.code == "ALIGNMENT_STALE"
    with factory() as db:
        assert db.get(Scan, (PID, "c_head")).generation == generation


def test_revoke_grain_between_discovery_and_write_rejects_scan(warehouse):
    from native_adp_helpers import commit_adp, native_files
    from test_grain_declarations import _confirm, _empty, _revoke

    client, _, item = _empty(warehouse)
    commit_adp(client, native_files())
    assert any(i["diff_kind"] == "grain_unverified" for i in scan(client)["items"])
    (declaration,) = _confirm(client, item)
    assert_revocation_rejects_write(
        warehouse, "grain_unverified", lambda: _revoke(client, item, declaration["declaration_id"])
    )
    with warehouse[2]() as db:
        assert db.scalar(select(Target).filter_by(diff_kind="grain_unverified")).state == "open"


def test_join_revocation_and_new_approval_are_side_specific(warehouse):
    from native_adp_helpers import build_release
    from test_join_proofs import JOIN, approved
    from test_join_proofs import prepare_warehouse as prepare_join

    client = warehouse[0]
    prepare_join(warehouse)
    assert any(i["diff_kind"] == "join_proof" for i in scan(client)["items"])
    sha, proposal = approved(client)
    build_release(client)
    for side in ("c_head", "c_live"):
        assert not any(
            i["diff_kind"] == "join_proof" for i in scan(client, reconcile_side=side)["items"]
        )

    def revoke():
        data(
            client.post(
                ROOT + "/items/" + proposal["proposal_id"] + "/revoke-join",
                json=dict(revision=1, ref=JOIN, report_sha256=sha, reason="复查重复键"),
            )
        )

    assert_revocation_rejects_write(warehouse, "join_proof", revoke)
    for side in ("c_head", "c_live"):
        issue = next(
            i for i in scan(client, reconcile_side=side)["items"] if i["diff_kind"] == "join_proof"
        )
        assert issue["target_ref"] == JOIN and "撤销" in issue["reason"]
    approved(client)
    assert scan(client)["coverage_complete"]
    assert issue["diff_fingerprint"] in {
        i["diff_fingerprint"] for i in listed(client, state="resolved")
    }
    assert any(
        i["diff_kind"] == "join_proof" for i in scan(client, reconcile_side="c_live")["items"]
    )


def test_rename_filter_changes_fingerprint(warehouse):
    from warehouse_build_helpers import ISSUES, SALES

    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    task = gateway.tasks_rows[0]
    sql = f"INSERT OVERWRITE TABLE {SALES} SELECT t.order_id AS refunded_ticket_cnt FROM {ISSUES} t"
    task.update(output_table_name=SALES, task_src=sql + ";")
    rename(warehouse)
    first = scan(client)["items"][0]
    assert "B2" in str(first["evidence"]) and "聚合" not in str(first["evidence"])
    data(client.post(IGNORES, json=ignore_body(first)))
    task["task_src"] = sql + " WHERE t.day_num='20250101';"
    _next(warehouse)
    next_item = scan(client)["items"][0]
    assert "过滤" in str(next_item["evidence"])
    assert first["diff_fingerprint"] != next_item["diff_fingerprint"]
    assert next_item["state"] == "in_review"


def test_legacy_review_uses_verified_snapshot_or_reports_unknown(warehouse, monkeypatch):
    from semantica_agent.modules.distillation import usecases
    from semantica_agent.modules.distillation.models import DistillationRevision
    from semantica_agent.modules.warehouse.models import DtbPullBatch

    client, gateway, factory, _ = warehouse
    with monkeypatch.context() as patch:
        patch.setattr(usecases, "_dataset_contracts", lambda *args: {})
        prepare_warehouse(warehouse)
    with factory() as db:
        revision = db.scalars(select(DistillationRevision).filter_by(project_id=PID)).one()
        assert "dataset_contracts" not in json.loads(revision.impact_summary_json)
        old = revision.b_snapshot_ref
    column(gateway, "refund_ticket_cnt")["data_type"] = "INT"
    _next(warehouse)
    issue = next(i for i in scan(client)["items"] if i["diff_kind"] == "type_changed")
    assert issue["severity"] == "hard" and issue["observed"]["data_type"] == "int"
    with factory.begin() as db:
        db.get(DtbPullBatch, old).manifest_sha256 = "0" * 64
    assert any(i["diff_kind"] == "contract_unverified" for i in scan(client)["items"])


def test_auto_alignment_rescans_live_after_release_switch(warehouse):
    from native_adp_helpers import build_release
    from test_wave4_governance_funnel import LATEST, drift_job, run_alignment

    client = warehouse[0]
    prepare_warehouse(warehouse)
    build_release(client)
    _, _, job = drift_job(warehouse)
    run_alignment(client, job)
    assert data(client.post(LATEST + "/trigger"))["job_id"] == job["job_id"]
    build_release(client)
    assert scan(client)["coverage_complete"]
    retry = data(client.post(LATEST + "/trigger"))
    assert retry["job_id"] != job["job_id"]
    run_alignment(client, retry)
    assert data(client.get(ALIGN, params={"reconcile_side": "c_live"}))["coverage_complete"]


def test_auto_alignment_reconciles_delivered_batch_and_closes_after_repair(warehouse):
    from test_wave4_governance_funnel import LATEST, drift_job, run_alignment
    from test_zone_b_publication import pull

    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    _, _, job = drift_job(warehouse)
    assert pull(client)["snapshot_status"] == "staged_readonly"
    assert data(client.post(LATEST + "/trigger"))["job_id"] == job["job_id"]
    run_alignment(client, job)
    first = listed(client)[0]
    assert first["generation"] == 1 and first["coverage_complete"]
    column(gateway, "refunded_ticket_cnt")["column_name"] = "refund_ticket_cnt"
    _next(warehouse)
    run_alignment(client, data(client.get(LATEST)))
    last = data(client.get(ALIGN))
    assert last["generation"] == 2 and last["coverage_complete"]
    assert listed(client, state="resolved")[0]["proposal_id"] == first["proposal_id"]
