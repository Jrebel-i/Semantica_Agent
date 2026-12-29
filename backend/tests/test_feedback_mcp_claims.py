"""MCP claims through registration, frozen investigation and review admission."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import _seed_user
from test_build_sources import prepare_warehouse
from test_chat_runs import setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_document_snapshots import kb as kb
from test_feedback import ROOT
from test_investigation import worker as worker
from test_join_proofs import release
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.distillation import feedback, investigation, usecases
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.models import Project


def register(db, pid="kb_gamma", **overrides):
    project = db.get(Project, pid, with_for_update=True)
    build = db.scalar(select(Build).filter_by(project_id=pid))
    args = dict(
        project=project,
        uid=project.created_by,
        channel="gaps",
        ref="session",
        release=build.release_id,
        backend=build.storage_backend,
        question="退款周期如何确定",
        missing=["退款周期"],
        searched=["退款规则"],
    )
    return feedback.register(db, **{**args, **overrides})


def test_reject_invalid_claim_dates(chat):
    client, _, _ = setup(chat)
    with Session(client.app.state.engine) as db:
        for dates in (
            dict(effective_from="2026-02-30"),
            dict(effective_to="20260101"),
            dict(effective_from="2026-02-01", effective_to="2026-01-31"),
        ):
            with pytest.raises(AppError) as error:
                register(db, **dates)
            assert error.value.code == "INVALID_FEEDBACK"


CLAIM = dict(
    source_kind="mcp_supplement",
    contribution_kind="concept",
    expected="退款周期从申请日开始计算",
    domain_key="售后",
    scope_context="境内订单",
    effective_from="2026-01-01",
    effective_to="2026-12-31",
)


def test_freeze_claim_and_separate_business_identities(chat):
    client, _, _ = setup(chat)
    with Session(client.app.state.engine) as db:
        row, receipt = register(db, **CLAIM)
        mention = db.scalar(select(feedback.Mention).filter_by(receipt_id=receipt.receipt_id))
        for fields in (mention.fields, row.details, feedback.item(row).model_dump()):
            assert fields["source_kind"] == "mcp_supplement"
            assert fields["contribution_kind"] == "concept"
            assert fields["requires_manual_review"] is True
            assert fields["scope"] == "境内订单"
            for key in ("domain_key", "effective_from", "effective_to"):
                assert fields[key] == CLAIM[key]
        assert register(db, **CLAIM)[1].registration_kind == "replayed"
        for change in (
            dict(domain_key="交易"),
            dict(effective_from="2026-02-01"),
            dict(scope_context="全部订单"),
            dict(contribution_kind="business_rule"),
            dict(channel="correction", source_kind="mcp_correction", contribution_kind=None),
        ):
            other, _ = register(db, **{**CLAIM, **change})
            assert other.item_id != row.item_id
        # Explicit caller scope_version must still keep distinct claim dimensions separate.
        s1, _ = register(db, **{**CLAIM, "scope_version": "fixed", "domain_key": "域A"})
        s2, _ = register(db, **{**CLAIM, "scope_version": "fixed", "domain_key": "域B"})
        assert s1.item_id != s2.item_id
        # Distinct redacted questions must remain isolated even for MCP active claims.
        q1, _ = register(db, **{**CLAIM, "question": "联系13800138001核对退款"})
        q2, _ = register(db, **{**CLAIM, "question": "联系13800138002核对退款"})
        assert q1.item_id != q2.item_id
        for bad in (
            dict(source_kind="other"),
            dict(contribution_kind="other"),
            dict(source_kind="mcp_supplement", contribution_kind=None),
            dict(source_kind="mcp_supplement", contribution_kind="mapping"),
            dict(channel="gaps", source_kind="mcp_gap", contribution_kind="concept"),
            dict(channel="correction", source_kind="mcp_correction", contribution_kind="concept"),
            dict(channel="gaps", source_kind="mcp_correction"),
            dict(channel="correction", source_kind="mcp_supplement", contribution_kind="concept"),
        ):
            with pytest.raises(AppError) as error:
                register(db, **bad)
            assert error.value.code == "INVALID_FEEDBACK"


def test_chat_only_supplement_without_original_creates_blocked_review(chat, monkeypatch):
    client, _, _ = setup(chat)
    engine = client.app.state.engine
    headers = _seed_user(chat[1], user_id="peer", username="peer", role_id="user")
    assert client.put(
        "/api/v1/projects/kb_gamma/members",
        json=dict(expected_version=1, members=[dict(user_id="peer", role_id="user")]),
    ).is_success
    assert client.get(ROOT + "/inbox", headers=headers).status_code == 403
    with Session(engine) as db, db.begin():
        row, _ = register(db, uid="peer", **CLAIM)
        assert row.details["frozen"]["base_c_commit"]
        key, job = row.item_id, row.job_id
    requests = []

    def complete(self, **kwargs):
        requests.append(kwargs["request"])
        return dict(definition="", citations=[])

    monkeypatch.setattr(investigation.HttpInvestigator, "complete", complete)
    assert run_claimed_job(engine, job, settings=chat[1]) == "succeeded"
    result = data(client.get(ROOT + "/gaps/items/" + key))
    assert result["status"] == "UNRESOLVED" and result["proposal_id"], result["remaining"]
    proposal = data(client.get(ROOT + "/items/" + result["proposal_id"]))
    assert proposal["title"] == "待归属：退款周期"
    assert proposal["status"] == "pending_review" and not proposal["files"]
    assert any(
        a["source_type"] == "conversation"
        and a["target_ref"] == key
        and a["excerpt"] == CLAIM["expected"]
        for a in proposal["evidence_items"]
    )
    checks = [p["description"] for p in proposal["pending_items"] if p["required"]]
    assert "unassigned: 待维护者确认业务域归属与本体" in checks
    for name in ("domain_key", "scope_context", "effective_from", "effective_to"):
        assert CLAIM[name] in " ".join(checks)
    assert all(value.encode() in requests[0] for value in CLAIM.values())


def test_validate_short_tables_against_frozen_batch(warehouse):
    from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot

    prepare_warehouse(warehouse)
    release(warehouse)
    with warehouse[2]() as db:
        snapshot = db.scalar(select(ZoneBTableSnapshot))
        name = snapshot.table_fqn
        assert all(len(part) < 32 for part in name.split("."))
        row, _ = register(db, "proj_dw", tables=[name], validate_all_tables=True)
        assert row.details["frozen"]["b_snapshot_ref"] == snapshot.batch_id
        with pytest.raises(AppError) as error:
            register(db, "proj_dw", tables=[name, "hive.test.absent"], validate_all_tables=True)
        assert error.value.code == "INVALID_FEEDBACK"
        db.scalar(select(Build).filter_by(project_id="proj_dw")).b_version = "other"
        db.flush()
        with pytest.raises(AppError) as error:
            register(db, "proj_dw", tables=[name], validate_all_tables=True)
        assert error.value.code == "INVALID_FEEDBACK"
        # Active MCP supplements enforce full B-table validation automatically.
        with pytest.raises(AppError) as error:
            register(
                db,
                "proj_dw",
                source_kind="mcp_supplement",
                contribution_kind="mapping",
                tables=["hive.test.absent"],
            )
        assert error.value.code == "INVALID_FEEDBACK"


def test_suggested_baseline_ontology_cannot_replace_a_cited_mention(worker, monkeypatch):
    from types import SimpleNamespace

    from semantica_agent.modules.semantics import baselines

    ontology = dict(version="0.3.0.dev0", name="orders", description="售后", ontology=[])
    baseline = {"ontology/orders.ontology.yaml": SimpleNamespace(structured_doc=ontology)}
    monkeypatch.setattr(baselines, "load_baseline_file_records", lambda *_: baseline)
    worker.items = []
    worker.complete = lambda **kw: dict(definition="", citations=[])
    result = worker.run(
        source_kind="mcp_supplement",
        contribution_kind="concept",
        expected_definition=CLAIM["expected"],
        domain_key="售后",
        target="退款周期",
    )
    assert result.status == "UNRESOLVED" and result.proposal.title == "待归属：退款周期"
    assert not result.proposal.files and not ontology["ontology"]


def test_warehouse_mapping_only_when_relevant(worker, monkeypatch):
    from semantica_agent.modules.distillation import paged_tools

    worker.frozen["project_type"] = "warehouse"
    real_search = paged_tools.search_evidence
    seen_zones = []

    def tracking_search(*args, **kwargs):
        zone = kwargs.get("zone") if "zone" in kwargs else args[6]
        seen_zones.append(zone)
        return real_search(*args, **kwargs)

    monkeypatch.setattr(paged_tools, "search_evidence", tracking_search)
    for source, kind, tables, needs_mapping in (
        ("mcp_supplement", "concept", [], False),
        ("mcp_supplement", "business_rule", [], False),
        ("mcp_supplement", "metric", [], False),
        ("mcp_supplement", "mapping", [], True),
        ("mcp_supplement", "concept", ["hive.test.orders"], True),
        ("mcp_gap", None, [], True),
    ):
        seen_zones.clear()
        result = worker.run(source_kind=source, contribution_kind=kind, tables=tables)
        assert ("B" in seen_zones) == needs_mapping
        assert result.proposal and result.proposal.files
        assert any("绑定" in p.description for p in result.proposal.pending_items) == needs_mapping
        assert result.status == ("UNRESOLVED" if needs_mapping else "RESOLVED")


@pytest.mark.parametrize("shared", [False, True])
def test_resolved_supplement_never_calls_auto_approval(chat, monkeypatch, shared):
    client, _, _ = setup(chat)
    engine = client.app.state.engine
    settings = chat[1].model_copy(update={"distillation_require_manual_approval": False})
    definition = "有效订单需已出票且非测试单。初版"
    with Session(engine) as db, db.begin():
        # The literal 订单 is grounded without the fixture's unresolved child of 有效订单.
        args = dict(question="订单如何计算", missing=["订单"])
        claim, _ = register(
            db,
            **args,
            source_kind="mcp_supplement",
            contribution_kind="concept",
            expected=definition,
        )
        primary = claim
        if shared:
            primary, _ = register(db, **args, source_kind="mcp_gap")
            primary.details = dict(primary.details, expert_hint=definition)
            feedback.enqueue(db, primary, db.get(Project, "kb_gamma").created_by, retry=True)
            claim.job_id = primary.job_id
        key, job = primary.item_id, primary.job_id

    monkeypatch.setattr(
        investigation.HttpInvestigator,
        "complete",
        lambda self, **kw: dict(definition=definition, citations=[1]),
    )
    monkeypatch.setattr(
        usecases,
        "_maybe_auto_approve_in_session",
        lambda *args, **kw: pytest.fail("必审反馈进入自动审批"),
    )
    assert run_claimed_job(engine, job, settings=settings) == "succeeded"
    result = data(client.get(ROOT + "/gaps/items/" + key))
    assert result["status"] == "RESOLVED" and result["proposal_id"], result["remaining"]
    proposal = data(client.get(ROOT + "/items/" + result["proposal_id"]))
    assert proposal["status"] == "pending_review"


def test_legacy_identity_and_manual_review_survive_merge(chat):
    client, _, _ = setup(chat)
    with Session(client.app.state.engine) as db:
        for channel, label in (("correction", "web_correction"), ("gaps", "mcp_gap")):
            row, receipt = register(db, channel=channel, source_kind=label)
            assert register(db, channel=channel)[1].receipt_id == receipt.receipt_id
            assert feedback.item(row).requires_manual_review
            register(db, channel=channel, expected="需核对申请日")
            merged, _ = register(db, channel=channel, ref="another")
            assert merged.item_id == row.item_id and merged.details["requires_manual_review"]
            merged.details = {
                k: v for k, v in merged.details.items() if k != "requires_manual_review"
            }
            if channel == "gaps":
                merged.details["expected_definition"] = "需核对申请日"
            assert feedback.item(merged).requires_manual_review


def test_legacy_resolved_gap_merge_does_not_reenqueue_on_compat_backfill(chat):
    client, _, _ = setup(chat)
    with Session(client.app.state.engine) as db:
        row, _ = register(db, channel="gaps", ref="sess_1")
        row.status = "RESOLVED"
        row.details = {
            k: v
            for k, v in row.details.items()
            if k not in ("requires_manual_review", "source_kind")
        }
        row.details["proposal_id"] = "prop_existing"
        before_version = row.content_version
        before_job = row.job_id
        db.flush()
        merged, receipt = register(db, channel="gaps", ref="sess_2", source_kind="mcp_gap")
        assert merged.item_id == row.item_id
        assert receipt.registration_kind == "merged"
        assert not receipt.auto_draft_triggered
        assert merged.status == "RESOLVED"
        assert merged.content_version == before_version
        assert merged.job_id == before_job
        assert merged.details["proposal_id"] == "prop_existing"
        assert feedback._comparable_details(
            "gaps", {k: v for k, v in merged.details.items() if k != "requires_manual_review"}
        ) == feedback._comparable_details("gaps", merged.details)


def test_legacy_queued_gap_returns_to_triage_without_spending_budget(chat, monkeypatch):
    client, _, _ = setup(chat)
    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        row, _ = register(db, source_kind="mcp_gap")
        row.details = dict(row.details, calls=3, attempts=[])
        feedback.enqueue(db, row, db.get(Project, "kb_gamma").created_by)
        key, job = row.item_id, row.job_id

    monkeypatch.setattr(
        investigation, "investigate", lambda *args, **kwargs: pytest.fail("缺口未经分诊调用模型")
    )
    assert run_claimed_job(engine, job, settings=chat[1]) == "succeeded"
    result = data(client.get(ROOT + "/gaps/items/" + key))
    assert result["status"] == "pending_triage" and result["proposal_id"] is None
    assert result["calls"] == 3 and result["requires_manual_review"]
