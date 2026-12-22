"""S16 counts distinct physical locations, never the number of generated rules."""

import pytest
from sqlalchemy.orm import Session
from test_budget_ledger import engine as engine
from test_document_snapshots import kb as kb
from test_snapshot_approval import QUEUE, proposal

from semantica_agent.modules.distillation import evidence_ledger as ledger


def test_coverage_keeps_pending_conflicts_and_exclusions_separate(engine):
    with Session(engine) as db, db.begin():
        run = ledger.create(
            db,
            user_id="review",
            task_id="task",
            frozen={"project_id": "p"},
            target="订单",
            source="migration",
        )
        for n in range(47):
            status = (
                "MERGED"
                if n < 40
                else "PENDING"
                if n < 44
                else "CONFLICTED"
                if n < 46
                else "EXCLUDED"
            )
            db.add(
                ledger.Evidence(
                    run_id=run.run_id,
                    fingerprint=str(n),
                    anchor={},
                    mentions=[{}] * 2,
                    status=status,
                    required=status != "EXCLUDED",
                    reason="核对",
                    rules=[dict(fingerprint="same", status=status)] if n < 40 else [],
                )
            )
        result = ledger.coverage(db, run.run_id)
        assert result["raw_mentions"] == 94 and result["unique_rules"] == 1
        assert result["denominator"] == 46 and result["blocked"]
        assert result["verification_rate"] == result["merge_rate"] == pytest.approx(40 / 46)


def test_empty_is_not_success(engine):
    with Session(engine) as db, db.begin():
        run = ledger.create(
            db,
            user_id="u",
            task_id="t",
            target="订单",
            source="migration",
            frozen={"project_id": "p"},
        )
        stats = ledger.coverage(db, run.run_id)
        assert stats["denominator"] == 0 and stats["blocked"]
        assert stats["verification_rate"] is None and stats["merge_rate"] is None


def test_unfinished_sources_block_single_and_batch_approval(kb):
    from test_chat_sessions import data
    from test_review_batch import decision

    client, _ = kb
    saved = proposal(client)
    path = QUEUE + "/items/" + saved["proposal_id"]
    with Session(client.app.state.engine) as db, db.begin():
        run = ledger.create(
            db,
            user_id="u",
            task_id="t",
            target="订单",
            source="migration",
            frozen={"project_id": "proj_kb"},
        )
        run.proposal_id = saved["proposal_id"]
        run.revision = saved["current_revision"]
        db.add(
            ledger.Evidence(
                run_id=run.run_id,
                fingerprint="f",
                anchor={},
                mentions=[{}],
                status="PENDING",
                required=True,
                reason="未核实",
                rules=[],
            )
        )
    body = decision(saved)
    batch = data(client.post(QUEUE + "/batch-decision", json=dict(items=[body])))
    assert batch["items"][0]["code"] == "SYNTHESIS_UNRESOLVED"
    del body["proposal_id"]
    resp = client.post(path + "/decide", json=body)
    assert resp.status_code == 409 and resp.json()["code"] == "SYNTHESIS_UNRESOLVED"
    assert data(client.get(path))["status"] == "pending_review"


def rule(**changes):
    return (
        dict(
            target="有效订单",
            business_domain="机票",
            object="订单",
            applicable_scope="运营订单",
            effective_from="2025-01-01",
            effective_to=None,
            statement_type="definition",
            assertion="已出票",
            formula=None,
            unit="单",
            precision="整数",
            grain="订单",
            conditions=[],
            exceptions=[],
        )
        | changes
    )


def step(claim, status):
    return dict(rule=claim, status=status, reason="按冻结原文核实")


def pair(kb):
    from test_document_snapshots import confirm, publish_version, stage
    from test_evidence_sources import scope

    client, settings = kb
    publish_version(client, settings, "口径")
    confirm(client, settings, stage(client, "口径", filename="copy.md"))
    params = scope(client)
    run = ledger.discover(**params, task_id="task", target="有效订单")
    return params["engine"], run, params["user_id"]


def test_two_sources_and_partial_verification_on_a_multi_rule_location(kb):
    from sqlalchemy import select

    from semantica_agent.core.errors import AppError

    engine, run, uid = pair(kb)
    a = rule()
    b = rule(statement_type="exception", assertion="排除测试单")
    with Session(engine) as db, db.begin():
        run = db.get(ledger.Run, run.run_id)
        one, two = db.scalars(select(ledger.Evidence.fingerprint)).all()

        def apply(updates, version):
            ledger.change(db, run, updates, user_id=uid, expected_version=version)
            return ledger.coverage(db, run.run_id)

        stats = apply(
            {one: [step(a, "EXTRACTED"), step(b, "EXTRACTED")], two: [step(a, "EXTRACTED")]}, 1
        )
        assert stats["unique_rules"] == stats["unique_sources"] == stats["raw_mentions"] == 2
        stats = apply({one: [step(a, "VERIFIED")], two: [step(a, "VERIFIED")]}, 2)
        assert stats["verified"] == 1 and stats["verification_rate"] == 0.5
        stats = apply({one: [step(b, "VERIFIED"), step(a, "MERGED")], two: [step(a, "MERGED")]}, 3)
        assert stats["verified"] == 2 and stats["merge_rate"] == 0.5 and stats["blocked"]
        with pytest.raises(AppError):
            apply({one: [step(b, "MERGED")]}, 3)
        stats = apply({one: [step(b, "MERGED")]}, 4)
        assert not stats["blocked"] and stats["merged"] == 2
        assert len(db.scalars(select(ledger.Decision)).all()) == 9


def test_formula_wrapper_equivalence_keeps_two_sources_through_merge(kb):
    from sqlalchemy import select

    engine, run, uid = pair(kb)
    a = rule(
        statement_type="formula",
        object=rule()["target"],
        assertion="| 汇总方式 | `SUM(ax)` |",
        formula="SUM(ax)",
    )
    assignment = f"{a['target']} = SUM(ax)"
    b = dict(a, assertion=assignment, formula=assignment)
    with Session(engine) as db, db.begin():
        one, two = db.scalars(select(ledger.Evidence.fingerprint)).all()
        for version, status in enumerate(("EXTRACTED", "VERIFIED", "MERGED"), 1):
            ledger.change(
                db,
                run,
                {one: [step(a, status)], two: [step(b, status)]},
                user_id=uid,
                expected_version=version,
            )
            stats = ledger.coverage(db, run.run_id)
            assert (
                stats["unique_rules"] == stats["unique_sources"] == stats["by_status"][status] == 2
            )
        assert stats["merged"] == 2 and not stats["blocked"]


def test_late_conflict_reopens_all_impacted_locations(kb):
    from sqlalchemy import select

    engine, run, uid = pair(kb)
    with Session(engine) as db, db.begin():
        one, two = db.scalars(select(ledger.Evidence.fingerprint)).all()
        for version, status in enumerate(("EXTRACTED", "VERIFIED", "MERGED"), 1):
            ledger.change(
                db, run, {one: [step(rule(), status)]}, user_id=uid, expected_version=version
            )
        opposite = rule(exceptions=["退票"], effective_from="2025-05-01")
        ledger.change(
            db, run, {two: [step(opposite, "EXTRACTED")]}, user_id=uid, expected_version=4
        )
        stats = ledger.coverage(db, run.run_id)
        assert stats["by_status"]["CONFLICTED"] == 2 and not stats["merged"]
        assert stats["unique_rules"] == 2 and stats["blocked"]


def test_occurrences_are_kept_when_two_mentions_share_one_anchor(kb, monkeypatch):
    from sqlalchemy import select
    from test_document_snapshots import publish_version
    from test_evidence_sources import scope

    from semantica_agent.modules.distillation import evidence_sources

    client, settings = kb
    publish_version(client, settings, "重复位置")
    params = scope(client)
    (first,) = evidence_sources.iter_sources(**params, target="有效订单")
    mention, anchor, text = first
    extra = dict(
        mention, mention_id="other", triage_category="SKIP_DISTILL", mention_role="primary_def"
    )
    monkeypatch.setattr(
        evidence_sources, "iter_sources", lambda *a, **kw: iter([first, (extra, anchor, text)])
    )
    run = ledger.discover(**params, target="有效订单", task_id="t")
    with Session(params["engine"]) as db:
        stats = ledger.coverage(db, run.run_id)
        assert stats["unique_sources"] == 1 and stats["raw_mentions"] == 2 and stats["blocked"]
        item = db.scalars(select(ledger.Evidence)).one()
        assert item.status == "CONFLICTED" and item.required
        assert {m["mention_id"] for m in item.mentions} == {mention["mention_id"], "other"}


def test_same_line_in_two_domains_cannot_count_as_fully_verified(kb, monkeypatch):
    from sqlalchemy import select
    from test_document_snapshots import publish_version
    from test_evidence_sources import scope

    from semantica_agent.modules.distillation import evidence_sources

    client, settings = kb
    publish_version(client, settings, "双口径")
    params = scope(client)
    (first,) = evidence_sources.iter_sources(**params, target="有效订单")
    mention, anchor, text = first
    extra = dict(mention, mention_id="other", business_domain="财务")
    monkeypatch.setattr(
        evidence_sources, "iter_sources", lambda *a, **kw: iter([first, (extra, anchor, text)])
    )
    run = ledger.discover(**params, target="有效订单", task_id="t")
    with Session(params["engine"]) as db, db.begin():
        key = db.scalar(select(ledger.Evidence.fingerprint))
        for version, status in enumerate(("EXTRACTED", "VERIFIED", "MERGED"), 1):
            ledger.change(
                db,
                run,
                {key: [step(rule(), status)]},
                user_id=params["user_id"],
                expected_version=version,
            )
        stats = ledger.coverage(db, run.run_id)
        assert stats["blocked"] and stats["verified"] == 0 and stats["unique_sources"] == 1
        for version, status in enumerate(("EXTRACTED", "VERIFIED", "MERGED"), 4):
            ledger.change(
                db,
                run,
                {key: [step(rule(business_domain="财务"), status)]},
                user_id=params["user_id"],
                expected_version=version,
            )
        stats = ledger.coverage(db, run.run_id)
        assert not stats["blocked"] and stats["unique_rules"] == 2 and stats["merged"] == 1
