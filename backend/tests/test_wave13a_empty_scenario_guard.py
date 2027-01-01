"""Scenario membership must be proven before a candidate reaches native validation."""

import json

import pytest
from sqlalchemy import select
from test_native_knowledge_topics import sources as sources
from test_sql_variant_integration import add_document, claim, setup_release
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation.evidence_identity import (
    Narrative,
    evidence_fingerprint,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.feedback import digest
from semantica_agent.modules.distillation.models import DistillationRevision
from semantica_agent.modules.distillation.native_plan import (
    Claim,
    NativePlan,
    PlanBlocker,
    _domain,
)
from semantica_agent.modules.distillation.synthesis_draft import materialize
from semantica_agent.modules.semantics.batch_validator import (
    BatchFileChangeInput,
    validate_zone_c_batch_overlay,
)


def scenario(**fields):
    data = dict(
        statement_type="scenario",
        target="甲类",
        assertion="甲类概览。",
        business_domain="统计",
        applicable_scope="全部",
    )
    data.update(fields)
    return Claim(Narrative(**data))


def boundary():
    return claim("boundary", "甲类仅包含第一组。", target="甲类")


@pytest.mark.parametrize("fields", [{"metric_names": []}, {}], ids=["empty", "omitted"])
def test_scenario_requires_members_with_existing_owner(fields):
    baseline = NativePlan({}, [boundary()], True)
    assert baseline.build()
    current = scenario(**fields)
    plan = NativePlan(baseline.docs, [current], True)
    with pytest.raises(PlanBlocker, match="场景缺少可核验的指标成员") as error:
        plan.scenario(current, {})
    assert error.value.code == "DEPENDENCY_UNPROVEN"
    assert error.value.target == current.statement.target
    assert plan.docs == baseline.docs and not current.destination


def test_empty_scenario_without_owner_keeps_missing_owner_precedence():
    current = scenario(metric_names=[])
    plan = NativePlan({}, [current], True)
    with pytest.raises(PlanBlocker, match="场景须有真实归属本体") as error:
        plan.scenario(current, {})
    assert error.value.code == "DEPENDENCY_UNPROVEN"
    assert error.value.target == current.statement.target
    assert not plan.docs and not current.destination


def test_sibling_boundary_cannot_authorize_an_empty_scenario():
    claims = [scenario(metric_names=[]), boundary()]
    plan = NativePlan({}, claims, True)
    with pytest.raises(PlanBlocker, match="场景缺少可核验的指标成员") as error:
        plan.build()
    assert error.value.code == "DEPENDENCY_UNPROVEN"
    assert not plan.docs and not any(c.destination for c in claims)


@pytest.fixture
def admitted():
    first = claim("formula", "指标甲 = 甲值 + 乙值", target="指标甲")
    second = claim("formula", "指标乙 = 甲值 - 乙值", target="指标乙")
    plan = NativePlan({}, [boundary(), first, second], True)
    assert plan.build()
    assert first.destination == second.destination == "pending_metrics"
    return plan.docs, first.ref, second.ref


@pytest.mark.parametrize("ambiguous", [False, True], ids=["missing", "ambiguous"])
def test_nonempty_unresolved_members_keep_dependency_ambiguous(admitted, ambiguous):
    docs, _, second = admitted
    plan = NativePlan(docs, [], True)
    # A same-batch reference can disagree with the frozen metric for the same name.
    current = scenario(metric_names=["指标甲" if ambiguous else "指标丙"])
    with pytest.raises(PlanBlocker) as error:
        plan.scenario(current, {"指标甲": second} if ambiguous else {})
    assert error.value.code == "DEPENDENCY_AMBIGUOUS"
    assert plan.docs == docs and not current.destination


def test_admitted_members_preserve_order_identity_and_reuse(admitted):
    docs, first, second = admitted
    current = scenario(metric_names=["指标乙", "指标甲", "指标乙"])
    plan = NativePlan(docs, [current], True)
    assert plan.build() and current.destination == "scenario"
    (stored,) = plan.owner("统计")[1]["annotations"]["semantica"]["scenarios"]
    expected_ref = f"scenario:{_domain('统计')}__s{digest('甲类')[:20]}"
    assert current.ref == expected_ref
    assert stored["ref"] == expected_ref
    (group,) = stored["metric_groups"]
    assert group["metrics"] == [second, first]

    same = scenario(metric_names=["指标乙", "指标甲"])
    assert not NativePlan(plan.docs, [same], True).build()
    assert (same.destination, same.ref) == ("reuse", current.ref)
    changed = scenario(metric_names=["指标甲"])
    assert not NativePlan(plan.docs, [changed], True).build()
    assert changed.destination == "conflict"


def test_native_overlay_still_rejects_an_empty_metric_group(admitted):
    docs, _, _ = admitted
    plan = NativePlan(docs, [scenario(metric_names=["指标甲"])], True)
    assert plan.build()
    path, owner = plan.owner("统计")
    (stored,) = owner["annotations"]["semantica"]["scenarios"]
    stored["metric_groups"][0]["metrics"] = []
    result = validate_zone_c_batch_overlay(
        baseline_files={}, project_type="warehouse",
        changes=[BatchFileChangeInput(path, "create", structured_doc=owner)],
    )
    assert not result.valid
    (issue,) = result.issues
    assert issue.code == "SEMANTIC_SCHEMA_VIOLATION"
    assert issue.path == "annotations.semantica.scenarios[0].metric_groups[0].metrics"


def test_barrier_isolates_empty_scenario_and_validates_both_peers(warehouse, sources):
    client, _, factory, _ = warehouse
    empty = scenario(metric_names=[]).statement
    limit = boundary().statement
    peers = {"乙类": "乙类指第二组。", "丙类": "丙类指第三组。"}
    document = "\n".join([limit.assertion, *peers.values()])
    frozen, user, version = setup_release(warehouse, document, empty.assertion)
    with factory.begin() as db:
        def merged(target, kind, text):
            run = ledger.create(
                db, user_id=user, task_id="task", frozen=frozen, target=target, source="migration"
            )
            run.phase = "merged"
            add_document(db, run, version, extra=[(kind, text, "rule")])
            return run

        affected = merged(empty.target, "boundary", limit.assertion)
        sibling = db.scalar(select(ledger.Evidence).filter_by(run_id=affected.run_id))
        line = sibling.anchor["start_line"] - 1
        anchor = dict(sibling.anchor, start_line=line, end_line=line)
        key = semantic_fingerprint(empty)
        db.add(ledger.Evidence(
            run_id=affected.run_id,
            fingerprint=evidence_fingerprint(anchor, empty.assertion),
            anchor=anchor,
            mentions=[dict(mention_id=key)],
            required=True,
            status="MERGED",
            reason="核实",
            rules=[dict(
                rule=empty.model_dump(), fingerprint=key, mention_ids=[key],
                destination="scenario", status="MERGED", reason="核实",
            )],
        ))
        clean = [merged(target, "definition", text) for target, text in peers.items()]
        materialize(db, affected, settings=client.app.state.settings, user_id=user)
        assert affected.phase == "blocked" and affected.blocker_code == "DEPENDENCY_UNPROVEN"
        assert affected.proposal_id is None
        (proposal_id,) = {run.proposal_id for run in clean}
        assert proposal_id and all(not run.blocker for run in clean)
        revision = db.scalar(select(DistillationRevision).filter_by(proposal_id=proposal_id))
        (file,) = json.loads(revision.files_json)
        doc = file["structured_doc"]
        root = doc["annotations"]["semantica"]
        assert not root.get("scenarios")
        assert {rule["display_name"] for rule in root["rules"]} == set(peers)
        change = BatchFileChangeInput(file["file_path"], file["operation"], structured_doc=doc)
        result = validate_zone_c_batch_overlay(
            baseline_files={}, project_type="warehouse", changes=[change]
        )
        assert result.valid and not result.issues


def test_barrier_isolates_empty_scenario_without_blocking_dependent_sibling_scenario(
    warehouse, sources
):
    """B (valid scenario) depends on C (metric); adding A (empty scenario) must isolate ONLY A."""
    client, _, factory, _ = warehouse
    empty = scenario(target="空场景甲", assertion="空场景甲概览。", metric_names=[]).statement
    limit = claim("boundary", "空场景甲仅包含第一组。", target="空场景甲").statement
    valid_scen = scenario(
        target="有效场景乙", assertion="有效场景乙概览。", metric_names=["指标丙"]
    ).statement
    metric_text = "指标丙 = 甲值 + 乙值"
    metric_def = "指标丙是业务统计指标。"
    document = "\n".join([limit.assertion, valid_scen.assertion, metric_text, metric_def])
    frozen, user, version = setup_release(warehouse, document, empty.assertion)
    with factory.begin() as db:
        def add_scenario_row(run, stmt, base_anchor, anchor_line):
            anchor = dict(base_anchor, start_line=anchor_line, end_line=anchor_line)
            key = semantic_fingerprint(stmt)
            db.add(ledger.Evidence(
                run_id=run.run_id,
                fingerprint=evidence_fingerprint(anchor, stmt.assertion),
                anchor=anchor,
                mentions=[dict(mention_id=key)],
                required=True,
                status="MERGED",
                reason="核实",
                rules=[dict(
                    rule=stmt.model_dump(), fingerprint=key, mention_ids=[key],
                    destination="scenario", status="MERGED", reason="核实",
                )],
            ))

        run_a = ledger.create(
            db, user_id=user, task_id="task-dep", frozen=frozen, target="空场景甲",
            source="migration",
        )
        run_a.phase = "merged"
        add_document(db, run_a, version, extra=[("boundary", limit.assertion, "rule")])
        a_ev = db.scalar(select(ledger.Evidence).filter_by(run_id=run_a.run_id))
        add_scenario_row(run_a, empty, a_ev.anchor, a_ev.anchor["start_line"] - 1)

        run_c = ledger.create(
            db, user_id=user, task_id="task-dep", frozen=frozen, target="指标丙",
            source="migration",
        )
        run_c.phase = "merged"
        add_document(db, run_c, version, metric_text, extra=[("definition", metric_def, "rule")])

        run_b = ledger.create(
            db, user_id=user, task_id="task-dep", frozen=frozen, target="有效场景乙",
            source="migration",
        )
        run_b.phase = "merged"
        add_scenario_row(run_b, valid_scen, a_ev.anchor, a_ev.anchor["start_line"] + 1)

        materialize(db, run_a, settings=client.app.state.settings, user_id=user)
        assert run_a.phase == "blocked" and run_a.blocker_code == "DEPENDENCY_UNPROVEN"
        assert run_a.proposal_id is None
        assert run_b.proposal_id and not run_b.blocker
        assert run_c.proposal_id and not run_c.blocker
        assert run_b.proposal_id == run_c.proposal_id
        revision = db.scalar(
            select(DistillationRevision).filter_by(proposal_id=run_b.proposal_id)
        )
        files = json.loads(revision.files_json)
        changes = [
            BatchFileChangeInput(f["file_path"], f["operation"], structured_doc=f["structured_doc"])
            for f in files
        ]
        result = validate_zone_c_batch_overlay(
            baseline_files={}, project_type="warehouse", changes=changes
        )
        assert result.valid and not result.issues
        ont = next(f["structured_doc"] for f in files if f["file_path"].startswith("ontology/"))
        scen_names = [s["display_name"] for s in ont["annotations"]["semantica"]["scenarios"]]
        assert scen_names == ["有效场景乙"]
