"""Public workbench routes must not lose unfinished work before a draft exists."""

from datetime import timedelta

from sqlalchemy.orm import Session
from test_alignment import ROOT, SCAN, data, prepare_warehouse
from test_chat_runs import setup
from test_chat_sessions import chat as chat
from test_feedback import GAP, MCP
from test_project_mcp import account, call, initialize
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import _next

from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.iam.usecases import _utc_now


def test_inbox_projects_blocked_migrations_without_creating_a_second_queue(chat):
    client, _, _ = setup(chat)
    url = "/api/v1/distillation/kb_gamma/inbox"
    ids = [f"{i:032x}" for i in range(5)]
    with Session(client.app.state.engine) as db, db.begin():
        for i, key in enumerate(ids):
            db.add(
                Run(
                    project_id="kb_gamma" if i != 4 else "elsewhere",
                    task_id="task1",
                    user_id="admin",
                    run_id=key,
                    phase="blocked" if i != 3 else "merged",
                    source="migration",
                    target=f"净销售额{i}",
                    frozen={},
                    blocker="退款与发布定义冲突" if i == 0 else "证据不足，缺少单位",
                    blocker_kind="conflict" if i == 0 else "evidence",
                    updated_at=_utc_now() + timedelta(seconds=i),
                )
            )
    first = data(client.get(url, params=dict(source="migration", page_size=1)))
    counts = data(client.get(url + "/summary"))
    assert counts == {
        key: first[key]
        for key in ("actionable_total", "outstanding_total", "by_source", "by_stage")
    }
    assert first["total"] == first["matched_total"] == first["snapshot_total"] == 3
    assert first["by_stage"]["evidence"] == 2 and first["by_stage"]["conflict"] == 1
    assert first["actionable_total"] == 3
    second = data(
        client.get(
            url,
            params=dict(source="migration", page_size=1, page=2, snapshot_id=first["snapshot_id"]),
        )
    )
    assert second["items"][0]["work_id"] != first["items"][0]["work_id"]
    assert "净销售额" in second["items"][0]["title"]
    assert (
        client.get(
            url,
            params=dict(
                source="migration",
                page_size=1,
                page=2,
                stage="conflict",
                snapshot_id=first["snapshot_id"],
            ),
        ).status_code
        == 409
    )
    (row,) = data(client.get(url, params=dict(stage="conflict")))["items"]
    assert row["work_kind"] == "migration" and row["work_id"] == ids[0]
    assert row["requires_action"] and row["has_conflict"] and not row["proposal_id"]
    assert data(client.get(url, params=dict(keyword=ids[1])))["total"] == 1
    assert data(client.get(url, params=dict(keyword="净销售额2")))["total"] == 1
    with Session(client.app.state.engine) as db, db.begin():
        db.get(Run, ids[0]).phase = "merged"
    assert data(client.get(url, params=dict(stage="conflict")))["total"] == 0


def test_gap_opens_its_feedback_from_one_existing_case(chat):
    client, _, _ = setup(chat)
    headers = initialize(client, account(client, project="kb_gamma")[0], MCP)
    call(client, headers, url=MCP, query="订单口径")
    receipt = call(client, headers, "report_knowledge_gap", MCP, **GAP)["structuredContent"]
    url = "/api/v1/distillation/kb_gamma/inbox"
    page = data(client.get(url, params=dict(source="gaps", stage="evidence")))
    (row,) = page["items"]
    assert row["case_id"] and not row["proposal_id"]
    assert row["work_id"] == receipt["gap_id"] and row["work_kind"] == "feedback"
    assert row["requires_action"] and page["by_stage"]["evidence"] == 1


def test_raw_bc_drift_is_actionable_and_ignore_removes_it(warehouse):
    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    for item in gateway.tables_rows:
        if item["table_name"] == "dwd_air_order_issue_di" and item["column_name"] in {
            "order_id",
            "ticket_no",
        }:
            item["column_comment"] = "航司二字码"
    _next(warehouse)
    report = data(client.post(SCAN, json={}))
    issue = next(i for i in report["items"] if not i["proposal_id"])
    url = ROOT + "/inbox"
    page = data(client.get(url, params=dict(source="b_zone_alignment", view="actionable")))
    row = next(r for r in page["items"] if r.get("work_id") == issue["alignment_id"])
    assert row["work_kind"] == "alignment" and row["alignment_side"] == "c_head"
    assert row["stage"] == "evidence"
    body = {k: issue[k] for k in ("reconcile_side", "target_ref", "diff_fingerprint")}
    body.update(expected_scope_epoch=issue["scope_epoch"], reason="已由业务负责人核实")
    for reason in ("", " \t ", "理" * 513):
        response = client.post(ROOT + "/alignment/ignores", json=dict(body, reason=reason))
        assert response.status_code == 422
    record = data(client.post(ROOT + "/alignment/ignores", json=dict(body, reason=" 核实过 ")))
    assert record["reason"] == "核实过"
    assert not any(r.get("work_id") == row["work_id"] for r in data(client.get(url))["items"])


def test_commit_blockers_remain_actionable_and_merged_proposal_counts_once(chat):
    import json

    from test_bc1_distill_inbox_perf import _seed_case_and_proposal

    from semantica_agent.modules.distillation.models import (
        DistillationProposal,
        DistillationRevision,
    )
    from semantica_agent.modules.projects.models import Project

    client, _, _ = setup(chat)
    url = "/api/v1/distillation/kb_gamma/inbox"
    with Session(client.app.state.engine) as db, db.begin():
        _, key = _seed_case_and_proposal(
            db,
            pid="kb_gamma",
            owner=db.get(Project, "kb_gamma").created_by,
            idx=8,
            signal_summaries=[],
            state="APPROVED",
            source="migration",
            proposal_status="approved",
        )
        db.flush()
        db.get(DistillationProposal, key).commit_status = "needs_reconcile"
        db.get(DistillationRevision, "rev_bc1_008").impact_summary_json = json.dumps(
            {"merged_sources": [{"source": "manual"}, {"source": "migration"}]}
        )
    page = data(client.get(url, params=dict(view="actionable", source="manual")))
    assert page["actionable_total"] == 1 and page["by_stage"] == {"delivery": 1}
    (item,) = page["items"]
    assert item["delivery_problem"] == "needs_reconcile"
    assert item["next_action"] == "recover_commit"
    assert item["proposal_id"] == key and item["source_channels"] == ["manual", "migration"]
    assert data(client.get(url + "/summary"))["by_source"] == {"manual": 1, "migration": 1}
    with Session(client.app.state.engine) as db, db.begin():
        db.get(DistillationProposal, key).commit_status = "queued"
    assert not data(client.get(url, params=dict(view="actionable")))["items"]


def test_multiple_cases_share_one_approval_and_one_failed_build(chat, monkeypatch):
    from test_bc1_distill_inbox_perf import _seed_case_and_proposal

    from semantica_agent.modules.distillation.evolution import clustering as c
    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.projects.models import Project

    client, _, _ = setup(chat)
    pid = "kb_gamma"
    url = f"/api/v1/distillation/{pid}/inbox"
    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        first, key = _seed_case_and_proposal(db, pid=pid, owner=owner, idx=1, source="manual")
        second, _ = _seed_case_and_proposal(
            db, pid=pid, owner=owner, idx=2, source="coldstart", proposal_status=None
        )
        db.get(c.Case, second).active_proposal_id = key
        db.add(
            c.Source(
                id="origin",
                project_id=pid,
                proposal_id=key,
                revision_id="rev_bc1_001",
                source_type="migration",
                source_id="migration1",
                evidence_role="BUSINESS_DEFINITION",
                frozen_at=_utc_now(),
            )
        )
    page = data(client.get(url))
    assert page["actionable_total"] == 1 and page["by_stage"] == {"approval": 1}
    (row,) = page["items"]
    assert row["work_key"] == f"proposal:{key}" and row["case_ids"] == [first, second]
    assert row["signal_count"] == 2
    assert row["source_channels"] == ["coldstart", "manual", "migration"]
    with Session(engine) as db, db.begin():
        db.add(
            BackgroundJob(
                job_id="failed_build",
                project_id=pid,
                kind="s07_build",
                state="failed",
                user_id=owner,
                input_version="1",
                dedupe_key=key,
                payload_json="{}",
                created_at=_utc_now(),
                updated_at=_utc_now(),
            )
        )
        db.flush()
        proposal = db.get(DistillationProposal, key)
        proposal.status = "approved"
        proposal.commit_status = "committed"
        db.get(c.Case, first).state = "COMMITTED"
        db.get(c.Case, second).state = "COMMITTED"
        proposal.build_job_id = "failed_build"
    page = data(client.get(url, params=dict(stage="delivery", view="actionable")))
    assert page["actionable_total"] == 1 and page["by_stage"] == {"delivery": 1}
    (row,) = page["items"]
    assert row["delivery_problem"] == "build_failed" and row["next_action"] == "recover_build"
    permissions = ["distill:manage"]
    monkeypatch.setattr(
        "semantica_agent.modules.distillation.evolution.inbox.get_project_effective_permissions",
        lambda *_: permissions,
    )
    assert data(client.get(url + "/summary"))["actionable_total"] == 0
    permissions.append("builds:manage")
    assert data(client.get(url + "/summary"))["actionable_total"] == 1
