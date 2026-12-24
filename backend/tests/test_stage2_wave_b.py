from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_evidence_ledger import rule
from test_semantic_wire_v3 import frozen_source
from test_stage2_adaptive_execution import Adaptive, analyze, scenario

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import semantic_batches, synthesis_records
from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.modules.distillation.evidence_identity import (
    Rule,
    semantic_fingerprint,
    subject,
)
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run, discover
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
from semantica_agent.modules.distillation.synthesis_router import run_detail
from semantica_agent.request_budget import BudgetError
from semantica_agent.semantic_audit.contracts import AuditDefect


@pytest.mark.parametrize(
    "error",
    [
        BudgetError("budget"),
        TimeoutError("timeout"),
        AppError(status_code=412, code="MODEL_POLICY_INVALID", message="policy"),
        AppError(status_code=412, code="MODEL_WINDOW_UNKNOWN", message="window"),
    ],
)
def test_interrupted_split_retains_completed_leak(kb, error):
    case = scenario(kb, 2)

    class Interrupted(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract" and len(keys) == 1:
                if keys[0] == self.requests[0][1][1]:
                    raise error
                answer["claims"][0]["rule"]["assertion"] = "SUM(PrivateColumn)"
            return super().result(stage, keys, answer)

    gateway = Interrupted()
    done = analyze(case, gateway)
    assert gateway.sizes("extract") == [2, 1, 1]
    with Session(case[0]) as db:
        item = db.get(Evidence, (done.run_id, gateway.requests[0][1][0]))
        assert item.status == "PENDING" and not item.rules
        assert item.reason == "核验未通过 · PHYSICAL_LEAK"


def _discover_target_run(kb, target, task_id, *, tails=None, dual=True, configure=False):
    fake = kb[0].app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kwargs):
        data = generate(**kwargs)
        data["mentions"][0]["normalized_term"] = target
        return data

    fake.generate_structured_candidates = candidates
    engine, settings, snapshot = scenario(
        kb, 1, tails=[target] if tails is None else tails, dual=dual
    )
    run = discover(
        engine,
        settings,
        user_id=snapshot.user_id,
        frozen=snapshot.frozen,
        target=target,
        task_id=task_id,
    )
    if configure:
        calls = semantic_batches.Calls(engine, settings, run, None)
        with Session(engine) as db, db.begin():
            db.get(Run, run.run_id).config = synthesis_records.configuration(
                calls.models, policy=calls.policy
            )
    return engine, settings, snapshot, run


def materialize(source, statement, *, lines=(7, 7), physical=None, restricted=(), **kwargs):
    claim = dict(
        source_id=source["id"],
        lines=list(lines) if isinstance(lines, tuple) else lines,
        rule=statement,
        **kwargs,
    )
    return verify.materialize_stage2_extract_v3(
        statement["target"],
        [source],
        dict(claims=[claim], physical_evidence=physical or []),
        extra_restricted=restricted,
    )


def test_private_source_refs_are_owned_and_nonbinding():
    source = frozen_source("已出票\norders.ticket_status")
    batch = materialize(
        source, rule(), source_evidence_refs=[dict(lines=[8, 8])], restricted=["ticket_status"]
    )
    claim = batch.core_definitions[0]
    assert claim.source_evidence_spans == ["orders.ticket_status"] and not batch.physical_evidence
    assert "ticket_status" not in str(claim.rule.model_dump())
    claim.source_evidence_spans = ["foreign"]
    with pytest.raises(ValueError):
        verify.validate_primary_v2("有效订单", [source], batch.model_dump())
    with pytest.raises(ValueError, match="INVALID_RANGE"):
        materialize(source, rule(), source_evidence_refs=[dict(lines=[9, 9])])
    with pytest.raises(ValueError, match="物理证据归属无效"):
        materialize(
            source,
            rule(),
            physical=[
                dict(claim_index=0, formula="orders.ticket_status", evidence=dict(lines=[8, 8]))
            ],
        )


@pytest.mark.parametrize("lines", [7, [7], [7, 7]])
def test_single_line(lines):
    source = frozen_source("已出票")
    claim = wire.Stage2WireClaim(source_id=source["id"], lines=lines, rule=rule())
    assert claim.lines == [7, 7]
    assert materialize(source, rule(), lines=lines).core_definitions[0].quote == "已出票"


@pytest.mark.parametrize("lines", [6, [8], True, [False], ["7"], [8, 7]])
def test_bad_line(lines):
    with pytest.raises(ValueError):
        materialize(frozen_source("已出票"), rule(), lines=lines)


def test_derived_physical_values_still_require_exact_evidence():
    source = frozen_source("SUM(x)\n  x > 5  ")
    statement = rule(statement_type="formula", formula="有效订单 = SUM(x)", assertion="汇总")
    f = dict(kind="REQUIRED", evidence=dict(lines=[8, 8]))
    item = dict(claim_index=0, evidence=dict(lines=[7, 7]), filters=[f])
    p = materialize(source, statement, physical=[item]).physical_evidence[0]
    assert p.formula == "SUM(x)" and p.filters[0].expression == "x > 5"
    for invalid in [
        dict(item, formula="x"),
        dict(item, evidence=dict(lines=[8, 8])),
        dict(item, filters=[dict(f, expression="x > 6")]),
        dict(item, filters=[dict(f, evidence=dict(lines=[9, 9]))]),
    ]:
        with pytest.raises(ValueError):
            materialize(source, statement, physical=[invalid])


def test_exact_physical_grounding_and_required_predicate():
    source = frozen_source("SUM(x) + 50\nx > 50\nSUM(x)")
    statement = rule(statement_type="formula", formula="有效订单 = SUM(x) + 5", assertion="汇总")
    item = dict(claim_index=0, evidence=dict(lines=[7, 7]), filters=[])
    with pytest.raises(ValueError):
        materialize(source, statement, physical=[dict(item, formula="SUM(x) + 5")])

    statement = rule(statement_type="formula", formula="有效订单 = SUM(x)", assertion="汇总")
    with pytest.raises(ValueError):
        materialize(
            source,
            statement,
            physical=[
                dict(
                    claim_index=0,
                    evidence=dict(lines=[9, 9]),
                    filters=[
                        dict(kind="REQUIRED", expression="x > 5", evidence=dict(lines=[8, 8]))
                    ],
                )
            ],
        )
    with pytest.raises(ValueError):
        materialize(
            source,
            statement,
            physical=[
                dict(
                    claim_index=0,
                    evidence=dict(lines=[9, 9]),
                    filters=[dict(kind="REQUIRED", evidence=dict(lines=[9, 9]))],
                )
            ],
        )


def test_omitted_filter_expression_harvests_pointer_restrictions():
    source = frozen_source("SUM(x)\nPrivateColumn > 3")
    raw = {
        "claims": [
            {
                "source_id": source["id"],
                "rule": {"formula": "有效订单 = SUM(x)"},
            }
        ],
        "physical_evidence": [
            {
                "claim_index": 0,
                "formula": "SUM(x)",
                "filters": [{"kind": "REQUIRED", "evidence": {"lines": [8, 8]}}],
            }
        ],
    }
    harvested = verify.harvest_wire_physical(raw, sources=wire.Stage2EvidenceIndex([source]))
    assert {"x", "PrivateColumn"} <= harvested


def test_missing_obligation_repair_contains_deterministic_inventory_hints():
    source = frozen_source("已出票")
    key = source["id"]
    decision = SimpleNamespace(
        defects_by_source={key: [AuditDefect(code="MISSING_OBLIGATION", severity="SUBSTANTIVE")]},
        repair_hints_by_source={key: []},
    )
    payload = wire.repair_payload(
        wire.Stage2EvidenceIndex([source]),
        [source],
        materialize(source, rule()).model_dump(),
        decision,
    )
    defect = payload["defects"][key][0]
    assert defect["expected_field"] == "claims / obligations"
    assert defect["writable_claim_aliases"] == ["r1"]
    assert defect["available_obligation_aliases"] == []


def test_closed_repair_fields():
    source = frozen_source("已出票")
    key = source["id"]
    expected = dict(
        EXCEPTION_OMISSION="exceptions",
        CONDITION_OMISSION="conditions",
        CLASSIFICATION_LOSS="statement_type",
        FORMULA_OR_UNIT_DRIFT="formula/unit",
        SCOPE_DRIFT="applicable_scope",
    )
    decision = SimpleNamespace(
        defects_by_source={
            key: [AuditDefect(code=code, severity="SUBSTANTIVE") for code in expected]
        },
        repair_hints_by_source={key: []},
    )
    payload = wire.repair_payload(
        wire.Stage2EvidenceIndex([source]),
        [source],
        materialize(source, rule()).model_dump(),
        decision,
    )
    assert {d["code"]: d["expected_field"] for d in payload["defects"][key]} == expected


TARGETS = ["Business Analysis - GPG - AM", "ndc_segment_incentive_cny"]


def test_unlabeled_fingerprint_is_compatible():
    assert semantic_fingerprint(Rule.model_validate(rule())) == (
        "a4b6ad5aa7f5aaa322ac610d0454ef1c269f1eee864b36696cc978097fe1613c"
    )


def test_narrative_topic_uses_public_label():
    source = frozen_source("出票流程\n确认出票")
    statement = dict(
        target=TARGETS[0],
        display_label="出票流程",
        statement_type="process",
        assertion="确认出票",
        business_domain="机票",
    )
    batch = materialize(source, statement, lines=[7, 8])
    narrative = batch.grouped()[source["id"]][0].rule
    plan = NativePlan({}, [Claim(narrative, [SimpleNamespace(anchor=source["anchor"])])], True)
    assert plan.build()
    (topic,) = plan.docs.values()
    assert topic["markdown"].startswith("# 出票流程\n") and TARGETS[0] not in str(topic)
    assert narrative.target == TARGETS[0]


@pytest.mark.parametrize("target", TARGETS)
def test_target_requires_safe_label(target):
    source = frozen_source("有效订单 已出票")
    restricted = [target] if target == TARGETS[1] else []
    for label in [None, target, "SUM(x)", "   "]:
        with pytest.raises(ValueError, match="PHYSICAL_LEAK"):
            materialize(source, rule(target=target, display_label=label), restricted=restricted)
    r = (
        materialize(source, rule(target=target, display_label="有效订单"), restricted=[target])
        .core_definitions[0]
        .rule
    )
    assert subject(r)[0] == target
    assert semantic_fingerprint(r) != semantic_fingerprint(
        r.model_copy(update={"target": "有效订单"})
    )
    assert verify.check_run_public_isolation({"k": [r]}, {}, extra_restricted=[target]) == {}
    assert verify.check_run_public_isolation({"k": [r]}, {}, extra_restricted=["有效订单"])


@pytest.mark.parametrize("target", TARGETS)
def test_verified_public_label_and_structured_fields_survive_merge(kb, target):
    engine, settings, snapshot, run = _discover_target_run(kb, target, "labeled", configure=True)
    with Session(engine) as db, db.begin():
        db.add(
            synthesis_records.BatchRecord(
                run_id=run.run_id,
                stage="repair",
                digest="prior",
                ordinal=0,
                inputs=[],
                state="rejected",
                attempts=[dict(job=None, restricted_identifiers=[target])],
            )
        )
    case = engine, settings, run

    class Labeled(Adaptive):
        def result(self, stage, keys, answer):
            if stage.startswith("inv_"):
                obligations = answer["inventories"][0]["obligations"]
                obligations.append(
                    dict(
                        kind="CONDITION",
                        polarity="REQUIRED",
                        value_or_operator="已出票",
                        evidence=obligations[0]["evidence"],
                    )
                )
            if stage == "extract":
                claim = answer["claims"][0]
                claim["source_evidence_refs"] = [dict(lines=claim["lines"])]
                claim["rule"].update(
                    target=target,
                    display_label="有效订单",
                    conditions=["已出票"],
                    exceptions=["非测试单"],
                )
            return answer

    gateway = Labeled()
    done = analyze(case, gateway)
    with Session(engine) as db:
        item = db.scalars(select(Evidence).filter_by(run_id=done.run_id)).one()
        assert item.status == "MERGED", (item.reason, done.blocker)
        link = item.rules[0]
        r = Rule.model_validate(link["rule"])
        assert done.target == r.target == target and link["fingerprint"] == semantic_fingerprint(r)
        assert not link["physical_evidence"] and "source_evidence_spans" not in str(link)
        assert run_detail(db, done).target == "有效订单"
        plan = NativePlan({}, [Claim(r, [item])], False)
        assert plan.build() and "有效订单" in str(plan.docs) and target not in str(plan.docs)
    audits = [payload["sources"][0] for _, name, payload in gateway.calls if name == "AuditWireV3"]
    assert len(audits) == 2
    for row in audits:
        assert row["allowed_claim_aliases"] == ["r1"]
        assert row["allowed_obligation_aliases"] == ["o1", "o2"]
        assert row["claims"][0]["rule"]["display_label"] == "有效订单"
        assert "source_evidence_spans" not in row["claims"][0]


def test_single_verifier_cannot_approve_a_label_absent_from_evidence(kb):
    case = scenario(kb, 1, dual=False)

    class Paraphrase(Adaptive):
        def result(self, stage, keys, answer):
            if stage in ("extract", "repair"):
                answer["claims"][0]["rule"]["display_label"] = "合格订单"
            return answer

    done = analyze(case, Paraphrase())
    with Session(case[0]) as db:
        item = db.scalars(select(Evidence).filter_by(run_id=done.run_id)).one()
        assert item.status == "PENDING" and "UNSUPPORTED_CLAIM" in item.reason
        assert not item.rules


def test_one_verifier_rejecting_label_blocks_merge(kb):
    case = scenario(kb, 1)

    class Unsupported(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract":
                answer["claims"][0]["rule"]["display_label"] = "未出票订单"
            if stage == "audit_2":
                answer["verdicts"][0].update(
                    verdict="FAIL_BLOCKING", defects=[dict(code="UNSUPPORTED_CLAIM", claim_id="r1")]
                )
            return answer

    done = analyze(case, Unsupported())
    with Session(case[0]) as db:
        item = db.scalars(select(Evidence).filter_by(run_id=done.run_id)).one()
        assert item.status == "PENDING" and "UNSUPPORTED_CLAIM" in item.reason
        assert not item.rules and run_detail(db, done).target == done.target


def test_single_verifier_blocks_unsafe_target_even_with_verbatim_label(kb):
    target = TARGETS[0]
    engine, settings, snapshot, run = _discover_target_run(
        kb,
        target,
        "single_verifier_unsafe",
        tails=["有效订单 " + target],
        dual=False,
        configure=True,
    )
    case = engine, settings, run

    class VerbatimLabel(Adaptive):
        def result(self, stage, keys, answer):
            if stage in ("extract", "repair"):
                answer["claims"][0]["rule"].update(target=target, display_label="有效订单")
            return answer

    done = analyze(case, VerbatimLabel())
    with Session(engine) as db:
        item = db.scalars(select(Evidence).filter_by(run_id=done.run_id)).one()
        assert item.status == "PENDING" and "UNSUPPORTED_CLAIM" in item.reason
        assert not item.rules


def test_formula_assertion_redacts_restricted_identifier_in_draft():
    source = frozen_source("有效订单\nPrivateColumn 汇总已出票订单\nSUM(raw_amount)")
    statement = rule(
        target="PrivateColumn",
        display_label="有效订单",
        statement_type="formula",
        formula="PrivateColumn = SUM(raw_amount)",
        assertion="PrivateColumn 汇总已出票订单",
    )
    batch = materialize(
        source,
        statement,
        lines=[7, 9],
        physical=[dict(claim_index=0, evidence=dict(lines=[9, 9]))],
        restricted=["PrivateColumn"],
    )
    claim = batch.grouped()[source["id"]][0]
    ev = SimpleNamespace(
        anchor=source["anchor"],
        rules=[
            dict(
                fingerprint=semantic_fingerprint(claim.rule),
                physical_evidence=[batch.physical_evidence[0].model_dump()],
            )
        ],
    )
    existing_docs = {
        "ontology/flight.ontology.yaml": dict(
            version="0.3.0.dev0", name="flight", description="机票", ontology=[]
        )
    }
    plan = NativePlan(
        existing_docs,
        [Claim(claim.rule, [ev])],
        True,
        restricted_identifiers={"PrivateColumn", "raw_amount"},
    )
    assert plan.build()
    assert "PrivateColumn" not in str(plan.docs) and "PrivateColumn" not in str(plan.unassigned)
    pending = plan.docs["ontology/flight.ontology.yaml"]["annotations"]["semantica"][
        "pending_metrics"
    ]
    assert len(pending) == 1
    assert (
        pending[0]["display_name"] == "有效订单"
        and pending[0]["business_formula"] != statement["assertion"]
    )


@pytest.mark.parametrize("target", TARGETS)
def test_repeated_planning_for_labeled_target_reuses_existing_rule(target):
    source = frozen_source("有效订单 已出票")
    r = (
        materialize(source, rule(target=target, display_label="有效订单"), restricted=[target])
        .core_definitions[0]
        .rule
    )
    claim1 = Claim(r, [SimpleNamespace(anchor=source["anchor"])])
    plan1 = NativePlan({}, [claim1], False, restricted_identifiers={target})
    assert plan1.build()
    assert claim1.destination == "rule"
    first_docs = plan1.docs
    rule_refs_first = [
        item["ref"]
        for path, doc in first_docs.items()
        if path.startswith("ontology/")
        for item in doc.get("annotations", {}).get("semantica", {}).get("rules", [])
    ]
    assert len(rule_refs_first) == 1

    claim2 = Claim(r, [SimpleNamespace(anchor=source["anchor"])])
    plan2 = NativePlan(first_docs, [claim2], False, restricted_identifiers={target})
    assert not plan2.build()
    assert claim2.destination == "reuse" and claim2.ref == rule_refs_first[0]
    rule_refs_second = [
        item["ref"]
        for path, doc in plan2.docs.items()
        if path.startswith("ontology/")
        for item in doc.get("annotations", {}).get("semantica", {}).get("rules", [])
    ]
    assert rule_refs_second == rule_refs_first


@pytest.mark.parametrize("target", TARGETS)
def test_materialize_proposal_title_uses_public_display_label(kb, target):
    from semantica_agent.modules.distillation import synthesis_draft
    from semantica_agent.modules.distillation.models import DistillationProposal

    engine, settings, snapshot, run = _discover_target_run(
        kb, target, "materialize_title", configure=True
    )
    with Session(engine) as db, db.begin():
        db.add(
            synthesis_records.BatchRecord(
                run_id=run.run_id,
                stage="repair",
                digest="prior_title",
                ordinal=0,
                inputs=[],
                state="rejected",
                attempts=[dict(job=None, restricted_identifiers=[target])],
            )
        )
    case = engine, settings, run

    class LabeledDraft(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract":
                answer["claims"][0]["rule"].update(target=target, display_label="有效订单")
            return answer

    done = analyze(case, LabeledDraft())
    with Session(engine) as db, db.begin():
        live = db.get(Run, done.run_id)
        synthesis_draft.materialize(db, live, settings=settings, user_id=snapshot.user_id)
        proposal = db.scalar(select(DistillationProposal).filter_by(proposal_id=live.proposal_id))
        assert proposal is not None
        assert proposal.title == "有效订单" and target not in proposal.title


def test_malformed_restriction_record_fails_closed_for_public_target(kb):
    target = TARGETS[1]
    engine, settings, snapshot, run = _discover_target_run(kb, target, "malformed_restricted")
    with Session(engine) as db, db.begin():
        db.add(
            synthesis_records.BatchRecord(
                run_id=run.run_id,
                stage="extract",
                digest="corrupt",
                ordinal=0,
                inputs=[],
                state="rejected",
                attempts=[dict(job=None, restricted_identifiers=[target, None])],
            )
        )
    with Session(engine) as db:
        live = db.get(Run, run.run_id)
        assert run_detail(db, live).target == "待核实业务名称"


def test_legacy_compatibility_path_rejects_unverified_display_label():
    from semantica_agent.modules.distillation import semantic_extract as legacy

    source = frozen_source("有效订单 已出票")
    labeled = Rule.model_validate(rule(display_label="有效订单"))
    assert legacy.stage2_agreement_key(source, labeled) is None
    claim = legacy._Claim(id="c1", source_id=source["id"], quote="有效订单 已出票", rule=labeled)
    assert not legacy._grounded("有效订单", source, claim)


def test_exact_private_provenance_coordinates_and_decimal_boundary():
    source = frozen_source("已出票\n重复片段\n重复片段")
    b1 = materialize(source, rule(), source_evidence_refs=[dict(lines=[8, 8])])
    b2 = materialize(source, rule(), source_evidence_refs=[dict(lines=[9, 9])])
    assert (
        b1.core_definitions[0].source_evidence_refs != b2.core_definitions[0].source_evidence_refs
    )
    tampered = b1.model_dump()
    tampered["core_definitions"][0]["source_evidence_refs"] = []
    tampered["core_definitions"][0]["source_evidence_spans"] = ["重复"]
    with pytest.raises(ValueError, match="INVALID_EVIDENCE"):
        verify.validate_primary_v2("有效订单", [source], tampered)

    dec_source = frozen_source("SUM(x) + 5.5")
    dec_stmt = rule(statement_type="formula", formula="有效订单 = SUM(x) + 5", assertion="汇总")
    with pytest.raises(ValueError, match="物理公式不符"):
        materialize(
            dec_source,
            dec_stmt,
            physical=[dict(claim_index=0, formula="SUM(x) + 5", evidence=dict(lines=[7, 7]))],
        )

    long_line = "a" * 260 + " PrivateColumn > 3"
    ref_source = frozen_source("SUM(x)\n" + long_line)
    idx = wire.Stage2EvidenceIndex([ref_source])
    payload = idx.source_payload(ref_source)
    ref_id = payload["refs"][-1][0]
    raw_ref = {
        "claims": [{"source_id": ref_source["id"], "rule": {"formula": "有效订单 = SUM(x)"}}],
        "physical_evidence": [
            {
                "claim_index": 0,
                "formula": "SUM(x)",
                "filters": [{"kind": "REQUIRED", "evidence": {"ref": ref_id}}],
            }
        ],
    }
    assert {"x", "PrivateColumn"} <= verify.harvest_wire_physical(raw_ref, sources=idx)


def test_repair_payload_includes_inventory_obligations():
    from semantica_agent.semantic_audit.contracts import ObligationItem, SourceObligationInventory

    source = frozen_source("已出票且排除测试单")
    key = source["id"]
    idx = wire.Stage2EvidenceIndex([source])
    ev = idx.resolve(key, verify.EvidencePointer(lines=[7, 7]))
    obl1 = ObligationItem(
        id="o_cond",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="已出票且排除测试单",
        value_or_operator="已出票",
    )
    obl2 = ObligationItem(
        id="o_exc",
        kind="EXCEPTION",
        polarity="EXCLUDED",
        source_span="已出票且排除测试单",
        value_or_operator="测试单",
    )
    idx.obligation_evidence["verifier_1", key, obl1.id] = ev
    idx.obligation_evidence["verifier_1", key, obl2.id] = ev
    inventories = {
        "verifier_1": [SourceObligationInventory(source_id=key, obligations=[obl1, obl2])]
    }
    decision = SimpleNamespace(
        defects_by_source={key: [AuditDefect(code="MISSING_OBLIGATION", severity="SUBSTANTIVE")]},
        repair_hints_by_source={key: []},
    )
    p1 = wire.repair_payload(
        idx,
        [source],
        materialize(source, rule()).model_dump(),
        decision,
        inventories=inventories,
        obligation_map=dict(
            by_defect_sig={},
            unmet_by_source={key: {"MISSING": [("verifier_1", key, obl1.id)]}},
        ),
    )
    p2 = wire.repair_payload(
        idx,
        [source],
        materialize(source, rule()).model_dump(),
        decision,
        inventories=inventories,
        obligation_map=dict(
            by_defect_sig={},
            unmet_by_source={key: {"MISSING": [("verifier_1", key, obl2.id)]}},
        ),
    )
    assert p1["sources"][0]["allowed_obligation_aliases"] == ["o1", "o2"]
    assert p1["defects"][key][0]["obligation_id"] == "o1"
    assert p2["defects"][key][0]["obligation_id"] == "o2"
    assert p1 != p2


def test_r2_security_grounding_and_reconciliation_regressions(kb):
    from semantica_agent.modules.distillation.evidence_identity import Narrative
    from semantica_agent.modules.distillation.sql_variant_admission import stable_variant_metric_ref

    raw_source = frozen_source("PrivateColumn")
    raw_omit = {
        "claims": [
            {"source_id": raw_source["id"], "rule": {"formula": "有效订单 = PrivateColumn"}}
        ],
        "physical_evidence": [{"claim_index": 0, "evidence": {"lines": [7, 7]}}],
    }
    assert "PrivateColumn" in verify.harvest_wire_physical(
        raw_omit, sources=wire.Stage2EvidenceIndex([raw_source])
    )

    pred_source = frozen_source("NOT x > 5\nx > 5 + 1\nSUM(x) AND SUM(x)\nNOT SUM(x)\nSUM(x)")
    f_stmt = rule(statement_type="formula", formula="有效订单 = SUM(x)", assertion="汇总")
    for flt in (
        dict(kind="REQUIRED", expression="x > 5", evidence=dict(lines=[7, 7])),
        dict(kind="REQUIRED", expression="x > 5", evidence=dict(lines=[8, 8])),
        dict(kind="REQUIRED", evidence=dict(lines=[9, 9])),
        dict(kind="REQUIRED", evidence=dict(lines=[10, 10])),
    ):
        with pytest.raises(ValueError):
            materialize(
                pred_source,
                f_stmt,
                lines=[11, 11],
                physical=[dict(claim_index=0, evidence=dict(lines=[11, 11]), filters=[flt])],
            )

    def_source = frozen_source("PrivateColumn 已出票")
    r_priv = Rule.model_validate(rule(target="PrivateColumn", display_label=None))
    plan_priv = NativePlan(
        {},
        [Claim(r_priv, [SimpleNamespace(anchor=def_source["anchor"])])],
        False,
        restricted_identifiers={"PrivateColumn"},
    )
    assert not plan_priv.build() and plan_priv.review_blockers
    assert "PrivateColumn" not in str(plan_priv.docs)
    assert "PrivateColumn" not in str(plan_priv.review_blockers)
    assert "privatecolumn" not in str(plan_priv.review_blockers).lower()

    opaque_ref = stable_variant_metric_ref("机票", "ndc_segment_incentive_cny", opaque=True)
    assert "ndc_segment_incentive_cny" not in opaque_ref

    src_c1 = frozen_source("有效订单 = 收入 - 成本")
    src_c2 = frozen_source("有效订单 = 收入 - 税金")
    r_c1 = Rule.model_validate(
        rule(
            target="PrivateColumn",
            display_label="有效订单",
            statement_type="formula",
            formula="PrivateColumn = 收入 - 成本",
            assertion="PrivateColumn 汇总已出票订单 1",
            effective_from="2025-01-01",
        )
    )
    r_c2 = Rule.model_validate(
        rule(
            target="PrivateColumn",
            display_label="有效订单",
            statement_type="formula",
            formula="PrivateColumn = 收入 - 税金",
            assertion="PrivateColumn 汇总已出票订单 2",
            effective_from="2025-06-01",
        )
    )
    c1 = Claim(r_c1, [SimpleNamespace(anchor=src_c1["anchor"])])
    c2 = Claim(r_c2, [SimpleNamespace(anchor=src_c2["anchor"])])
    plan_conf = NativePlan({}, [c1, c2], True, restricted_identifiers={"PrivateColumn"})
    plan_conf.build()
    assert c1.destination == "conflict" and "PrivateColumn" not in str(c1.other)

    src_same = frozen_source("有效订单 已出票")
    r_a = Rule.model_validate(rule(target=TARGETS[0], display_label="有效订单"))
    r_b = Rule.model_validate(rule(target=TARGETS[1], display_label="有效订单"))
    pa = NativePlan({}, [Claim(r_a, [SimpleNamespace(anchor=src_same["anchor"])])], False)
    assert pa.build()
    cb = Claim(r_b, [SimpleNamespace(anchor=src_same["anchor"])])
    pb = NativePlan(pa.docs, [cb], False)
    pb.build()
    assert cb.destination == "conflict"

    src_topic = frozen_source("出票流程\n确认出票")
    proc = Narrative.model_validate(
        dict(
            target=TARGETS[0],
            display_label="出票流程",
            statement_type="process",
            assertion="确认出票",
            business_domain="机票",
        )
    )
    pt = NativePlan({}, [Claim(proc, [SimpleNamespace(anchor=src_topic["anchor"])])], True)
    assert pt.build()
    ref_stmt = Narrative.model_validate(
        dict(
            target=TARGETS[0],
            statement_type="reference",
            assertion="见出票流程",
            business_domain="机票",
        )
    )
    ref_claim = Claim(ref_stmt, [SimpleNamespace(anchor=src_topic["anchor"])])
    pr = NativePlan(pt.docs, [ref_claim], True)
    pr.build()
    assert ref_claim.destination == "reference"

    existing_metric_docs = {
        "ontology/flight.ontology.yaml": dict(
            version="0.3.0.dev0",
            name="flight",
            description="机票",
            ontology=[],
            annotations=dict(
                semantica=dict(
                    schema_version=1,
                    pending_metrics=[
                        dict(
                            ref="metric:flight__count",
                            display_name="有效订单",
                            business_formula="已出票订单计数",
                            pending_reason="待绑定",
                            scope="适用范围：运营订单",
                            depends_on_metrics=[],
                        )
                    ],
                )
            ),
        )
    }
    scen = Narrative.model_validate(
        dict(
            target="场景A",
            display_label="有效订单",
            statement_type="scenario",
            assertion="场景说明",
            business_domain="机票",
            metric_names=["不存在的指标"],
        )
    )
    with pytest.raises(ValueError, match="场景指标缺失"):
        NativePlan(
            existing_metric_docs,
            [Claim(scen, [SimpleNamespace(anchor=src_same["anchor"])])],
            True,
        ).build()

    target = TARGETS[1]
    engine, settings, snapshot, run = _discover_target_run(kb, target, "corrupt_verified_result")
    with Session(engine) as db, db.begin():
        db.add(
            synthesis_records.BatchRecord(
                run_id=run.run_id,
                stage="extract",
                digest="corrupt_res",
                ordinal=0,
                inputs=[],
                state="verified",
                result=dict(
                    core_definitions=[],
                    derived_rules=[],
                    boundary_conditions=[],
                    source_coverage=[],
                    intra_batch_conflicts=None,
                ),
            )
        )
    with Session(engine) as db:
        live = db.get(Run, run.run_id)
        assert run_detail(db, live).target == "待核实业务名称"

    for bad_val in ({}, [], None):
        with Session(engine) as db, db.begin():
            rec = db.scalars(
                select(synthesis_records.BatchRecord).filter_by(
                    run_id=run.run_id, stage="extract", state="verified"
                )
            ).one()
            rec.result = bad_val
        with Session(engine) as db:
            live = db.get(Run, run.run_id)
            assert run_detail(db, live).target == "待核实业务名称"


def test_r3_deep_security_predicate_and_identity_regressions():
    from semantica_agent.modules.distillation.evidence_identity import Narrative
    from semantica_agent.semantic_audit.contracts import ObligationItem, SourceObligationInventory

    uncertain_src = frozen_source("字段 PrivateColumn，用于汇总")
    raw_uncertain = {
        "claims": [
            {"source_id": "invalid_source", "rule": {"formula": "有效订单 = PrivateColumn"}}
        ],
        "physical_evidence": [{"claim_index": 0, "evidence": {"lines": [7, 7]}}],
    }
    assert "PrivateColumn" in verify.harvest_wire_physical(
        raw_uncertain, sources=wire.Stage2EvidenceIndex([uncertain_src])
    )

    nested_src = frozen_source("NOT ((x > 5))\n(x > 5) IS FALSE\nx > 5\n+ 1\nx > 5 - .5\nSUM(x)")
    f_stmt = rule(statement_type="formula", formula="有效订单 = SUM(x)", assertion="汇总")
    for flt in (
        dict(kind="REQUIRED", expression="x > 5", evidence=dict(lines=[7, 7])),
        dict(kind="REQUIRED", expression="x > 5", evidence=dict(lines=[8, 8])),
        dict(kind="REQUIRED", expression="x > 5", evidence=dict(lines=[9, 10])),
        dict(kind="REQUIRED", expression="x > 5", evidence=dict(lines=[11, 11])),
    ):
        with pytest.raises(ValueError):
            materialize(
                nested_src,
                f_stmt,
                lines=[12, 12],
                physical=[dict(claim_index=0, evidence=dict(lines=[12, 12]), filters=[flt])],
            )

    empty_dom_stmt = Narrative.model_validate(
        dict(
            target="PrivateColumn",
            statement_type="process",
            assertion="PrivateColumn 流程",
            business_domain="",
        )
    )
    src_ed = frozen_source("PrivateColumn 流程")
    plan_ed = NativePlan(
        {},
        [Claim(empty_dom_stmt, [SimpleNamespace(anchor=src_ed["anchor"])])],
        False,
        restricted_identifiers={"PrivateColumn"},
    )
    assert not plan_ed.build() and plan_ed.review_blockers
    assert "privatecolumn" not in str(plan_ed.review_blockers).lower()

    ont = {
        "ontology/flight.ontology.yaml": dict(
            version="0.3.0.dev0", name="flight", description="机票", ontology=[]
        )
    }
    s_pf1 = frozen_source("有效订单 = 收入 - 成本")
    s_pf2 = frozen_source("有效订单 = 收入 - 税金")
    r_pf1 = Rule.model_validate(
        rule(
            target="PrivateColumn",
            display_label="有效订单",
            statement_type="formula",
            formula="PrivateColumn = 收入 - 成本",
            assertion="PrivateColumn = 收入 - 成本",
        )
    )
    r_pf2 = Rule.model_validate(
        rule(
            target="PrivateColumn",
            display_label="有效订单",
            statement_type="formula",
            formula="PrivateColumn = 收入 - 税金",
            assertion="PrivateColumn = 收入 - 税金",
        )
    )
    p_pf1 = NativePlan(
        ont,
        [Claim(r_pf1, [SimpleNamespace(anchor=s_pf1["anchor"])])],
        True,
        restricted_identifiers={"PrivateColumn"},
    )
    assert p_pf1.build()
    c_pf2 = Claim(r_pf2, [SimpleNamespace(anchor=s_pf2["anchor"])])
    p_pf2 = NativePlan(
        p_pf1.docs,
        [c_pf2],
        True,
        restricted_identifiers={"PrivateColumn"},
    )
    p_pf2.build()
    assert c_pf2.destination == "conflict" and "PrivateColumn" not in str(c_pf2.other)

    scen_docs = {
        "ontology/flight.ontology.yaml": dict(
            version="0.3.0.dev0",
            name="flight",
            description="机票",
            ontology=[],
            annotations=dict(
                semantica=dict(
                    schema_version=1,
                    pending_metrics=[
                        dict(
                            ref="metric:flight__m1",
                            display_name="有效订单",
                            business_formula="已出票订单",
                            pending_reason="待绑定",
                            scope="适用范围：运营订单",
                            depends_on_metrics=[],
                        )
                    ],
                )
            ),
        )
    }
    sc_a = Narrative.model_validate(
        dict(
            target=TARGETS[0],
            display_label="核销场景",
            statement_type="scenario",
            assertion="场景说明",
            business_domain="机票",
            metric_names=["有效订单"],
        )
    )
    sc_b = Narrative.model_validate(
        dict(
            target=TARGETS[1],
            display_label="核销场景",
            statement_type="scenario",
            assertion="场景说明",
            business_domain="机票",
            metric_names=["有效订单"],
        )
    )
    ps1 = NativePlan(scen_docs, [Claim(sc_a, [SimpleNamespace(anchor=s_pf1["anchor"])])], True)
    assert ps1.build()
    cs2 = Claim(sc_b, [SimpleNamespace(anchor=s_pf1["anchor"])])
    ps2 = NativePlan(ps1.docs, [cs2], True)
    ps2.build()
    assert cs2.destination == "conflict"

    src_topic = frozen_source("出票流程\n确认出票")
    proc = Narrative.model_validate(
        dict(
            target=TARGETS[0],
            display_label="出票流程",
            statement_type="process",
            assertion="确认出票",
            business_domain="机票",
        )
    )
    pt = NativePlan({}, [Claim(proc, [SimpleNamespace(anchor=src_topic["anchor"])])], True)
    assert pt.build()
    wrong_ref = Narrative.model_validate(
        dict(
            target=TARGETS[1],
            display_label="出票流程",
            statement_type="reference",
            assertion="见出票流程",
            business_domain="机票",
        )
    )
    with pytest.raises(ValueError, match="引用专题不存在或不唯一"):
        NativePlan(
            pt.docs, [Claim(wrong_ref, [SimpleNamespace(anchor=src_topic["anchor"])])], True
        ).build()

    src_two = frozen_source("已出票且排除测试单")
    key_two = src_two["id"]
    idx_two = wire.Stage2EvidenceIndex([src_two])
    ev_two = idx_two.resolve(key_two, verify.EvidencePointer(lines=[7, 7]))
    o1 = ObligationItem(
        id="o_1",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="已出票且排除测试单",
        value_or_operator="已出票",
    )
    o2 = ObligationItem(
        id="o_2",
        kind="EXCEPTION",
        polarity="EXCLUDED",
        source_span="已出票且排除测试单",
        value_or_operator="测试单",
    )
    idx_two.obligation_evidence["verifier_1", key_two, o1.id] = ev_two
    idx_two.obligation_evidence["verifier_1", key_two, o2.id] = ev_two
    invs_two = {"verifier_1": [SourceObligationInventory(source_id=key_two, obligations=[o1, o2])]}
    dec_two = SimpleNamespace(
        defects_by_source={
            key_two: [
                AuditDefect(code="MISSING_OBLIGATION", severity="SUBSTANTIVE"),
                AuditDefect(code="MISSING_OBLIGATION", severity="SUBSTANTIVE"),
            ]
        },
        repair_hints_by_source={key_two: []},
    )
    pay_two = wire.repair_payload(
        idx_two,
        [src_two],
        materialize(src_two, rule()).model_dump(),
        dec_two,
        inventories=invs_two,
        obligation_map=dict(
            by_defect_sig={
                (key_two, "MISSING_OBLIGATION", None, None): [("verifier_1", key_two, o1.id)]
            },
            unmet_by_source={
                key_two: {
                    "MISSING": [("verifier_1", key_two, o1.id), ("verifier_1", key_two, o2.id)]
                }
            },
        ),
    )
    assert [d["obligation_id"] for d in pay_two["defects"][key_two]] == ["o1", "o2"]


def test_r4_admitted_restrictions_and_restricted_domain_opaque_ref():
    from test_native_plan import physical_item
    from test_sql_variant_integration import TABLE
    from test_sql_variant_integration import claim as sql_claim

    from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["Amount", "Category", "EventID"],
                grain_candidates=["EventID"],
            )
        ],
        b_snapshot_ref="snapshot",
    )
    c_admitted = sql_claim(text="SUM(Amount)")
    c_admitted.statement = c_admitted.statement.model_copy(update={"display_label": "PrivateLabel"})
    c_admitted.sources[0].rules = [
        dict(
            fingerprint=semantic_fingerprint(c_admitted.statement),
            physical_evidence=[physical_item()],
        )
    ]
    plan_adm = NativePlan(
        {},
        [c_admitted],
        True,
        zone_b_catalog=catalog,
        restricted_identifiers={"PrivateLabel"},
    )
    assert not plan_adm.build() and plan_adm.review_blockers
    assert plan_adm.review_blockers[0]["code"] == "UNSUPPORTED_RESTRICTIONS"
    assert "privatelabel" not in str(plan_adm.review_blockers).lower()

    c_dom = sql_claim(text="SUM(Amount)")
    c_dom.statement = c_dom.statement.model_copy(update={"business_domain": "PrivateDomain"})
    c_dom.sources[0].rules = [
        dict(
            fingerprint=semantic_fingerprint(c_dom.statement),
            physical_evidence=[physical_item()],
        )
    ]
    plan_dom = NativePlan(
        {},
        [c_dom],
        True,
        zone_b_catalog=catalog,
        restricted_identifiers={"PrivateDomain"},
    )
    assert not plan_dom.build() and plan_dom.review_blockers
    assert "privatedomain" not in str(plan_dom.review_blockers).lower()


def test_r4_ast_filter_grounding_rejects_alias_and_parse_failures():
    src = frozen_source(
        "(x > 5) = FALSE AS f\n"
        "(x > 5 OR y = 1) AS eligible\n"
        "x > 5 OR (\n"
        "x > 5 OR y = 1。\n"
        "((x > 5)) AS flag\n"
        "默认筛选：status = '已出票'。\n"
        "WHERE x > 5 AND y = 1\n"
        "SUM(x)"
    )
    stmt = rule(statement_type="formula", formula="有效订单 = SUM(x)", assertion="汇总")
    for line_no in (7, 8, 9, 10, 11):
        with pytest.raises(ValueError):
            materialize(
                src,
                stmt,
                lines=[14, 14],
                physical=[
                    dict(
                        claim_index=0,
                        evidence=dict(lines=[14, 14]),
                        filters=[
                            dict(
                                kind="REQUIRED",
                                expression="x > 5",
                                evidence=dict(lines=[line_no, line_no]),
                            )
                        ],
                    )
                ],
            )
    ok_prose = materialize(
        src,
        stmt,
        lines=[14, 14],
        physical=[
            dict(
                claim_index=0,
                evidence=dict(lines=[14, 14]),
                filters=[
                    dict(
                        kind="REQUIRED",
                        expression="status = '已出票'",
                        evidence=dict(lines=[12, 12]),
                    ),
                    dict(
                        kind="REQUIRED",
                        expression="x > 5",
                        evidence=dict(lines=[13, 13]),
                    ),
                ],
            )
        ],
    )
    assert len(ok_prose.physical_evidence[0].filters) == 2


def test_r4_frozen_identity_for_topics_and_pending_metrics():
    from semantica_agent.modules.distillation.evidence_identity import Narrative

    src = frozen_source("订单流程\n已出票订单进入核销")
    p1 = Narrative.model_validate(
        dict(
            target=TARGETS[0],
            display_label="订单流程",
            statement_type="process",
            assertion="已出票订单进入核销",
            business_domain="机票",
        )
    )
    p2 = Narrative.model_validate(
        dict(
            target=TARGETS[1],
            display_label="订单流程",
            statement_type="process",
            assertion="已出票订单进入核销",
            business_domain="机票",
        )
    )
    c_p1 = Claim(p1, [SimpleNamespace(anchor=src["anchor"])])
    plan_t1 = NativePlan({}, [c_p1], True)
    assert plan_t1.build() and c_p1.destination == "topic"
    c_p2 = Claim(p2, [SimpleNamespace(anchor=src["anchor"])])
    plan_t2 = NativePlan(plan_t1.docs, [c_p2], True)
    assert plan_t2.build() and c_p2.destination == "topic" and c_p2.ref != c_p1.ref

    ont = {
        "ontology/flight.ontology.yaml": dict(
            version="0.3.0.dev0", name="flight", description="机票", ontology=[]
        )
    }
    r_m1 = Rule.model_validate(
        rule(
            target=TARGETS[0],
            display_label="订单净额",
            statement_type="formula",
            formula="订单净额 = 收入 - 成本",
            assertion="订单净额 = 收入 - 成本",
        )
    )
    r_m2 = Rule.model_validate(
        rule(
            target=TARGETS[1],
            display_label="订单净额",
            statement_type="formula",
            formula="订单净额 = 收入 - 成本",
            assertion="订单净额 = 收入 - 成本",
        )
    )
    c_m1 = Claim(r_m1, [SimpleNamespace(anchor=src["anchor"])])
    plan_m1 = NativePlan(ont, [c_m1], True)
    assert plan_m1.build() and c_m1.destination == "pending_metrics"
    c_m2 = Claim(r_m2, [SimpleNamespace(anchor=src["anchor"])])
    plan_m2 = NativePlan(plan_m1.docs, [c_m2], True)
    plan_m2.build()
    assert c_m2.destination == "conflict"

    r_rhs1 = Rule.model_validate(
        rule(
            target="PrivateCol",
            display_label="订单净额",
            statement_type="formula",
            formula="PrivateCol = 收入 - 成本",
            assertion="订单净额按口径计算",
        )
    )
    r_rhs2 = Rule.model_validate(
        rule(
            target="PrivateCol",
            display_label="订单净额",
            statement_type="formula",
            formula="PrivateCol = 收入 - 税金",
            assertion="订单净额按口径计算",
        )
    )
    ev1 = SimpleNamespace(
        anchor=src["anchor"],
        rules=[dict(fingerprint=semantic_fingerprint(r_rhs1), physical_evidence=[])],
    )
    ev2 = SimpleNamespace(
        anchor=src["anchor"],
        rules=[dict(fingerprint=semantic_fingerprint(r_rhs2), physical_evidence=[])],
    )
    c_rhs1 = Claim(r_rhs1, [ev1])
    plan_rhs1 = NativePlan(ont, [c_rhs1], True, restricted_identifiers={"PrivateCol"})
    assert plan_rhs1.build() and c_rhs1.destination == "pending_metrics"
    c_rhs2 = Claim(r_rhs2, [ev2])
    plan_rhs2 = NativePlan(plan_rhs1.docs, [c_rhs2], True, restricted_identifiers={"PrivateCol"})
    plan_rhs2.build()
    assert c_rhs2.destination == "conflict"


def test_r4_verified_checksum_mismatch_blocks_target_and_materialization(kb):
    from semantica_agent.modules.distillation import synthesis_draft
    from semantica_agent.modules.distillation.models import DistillationProposal

    target = TARGETS[1]
    engine, settings, snapshot, run = _discover_target_run(
        kb, target, "checksum_mismatch", configure=True
    )

    class LabeledClean(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract":
                answer["claims"][0]["rule"].update(target=target, display_label="有效订单")
            return answer

    done = analyze((engine, settings, run), LabeledClean())
    with Session(engine) as db, db.begin():
        rec = db.scalars(
            select(synthesis_records.BatchRecord).filter_by(
                run_id=done.run_id, stage="extract", state="verified"
            )
        ).first()
        assert rec is not None
        rec.checksum = "0" * 64
    with Session(engine) as db, db.begin():
        live = db.get(Run, done.run_id)
        assert run_detail(db, live).target == "待核实业务名称"
        out = synthesis_draft.materialize(db, live, settings=settings, user_id=snapshot.user_id)
        assert out is None and live.phase == "blocked"
        assert (
            db.scalar(select(DistillationProposal).filter_by(proposal_id=live.proposal_id)) is None
        )


def test_r4_cross_run_pagination_individual_run_and_scope_redaction(kb):
    from datetime import UTC, datetime

    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.distillation.synthesis_router import (
        _RESTRICTED_UNAVAILABLE,
        _item,
    )

    client, _ = kb
    target = TARGETS[1]
    engine, settings, snapshot, run1 = _discover_target_run(
        kb, target, "shared_task", configure=True
    )
    run2 = discover(
        engine,
        settings,
        user_id=snapshot.user_id,
        frozen=snapshot.frozen,
        target="订单净额",
        task_id="shared_task",
    )
    now = datetime.now(UTC)
    with Session(engine) as db, db.begin():
        prop = DistillationProposal(
            proposal_id="prop_paginated_r4",
            project_id=snapshot.project_id,
            source="migration",
            title="分页脱敏测试",
            summary="分页脱敏测试",
            status="pending_review",
            current_revision=1,
            evidence_fingerprint="fp_r4",
            created_by_user_id=snapshot.user_id,
            created_by_username="admin",
            created_at=now,
            updated_at=now,
        )
        db.add(prop)
        live1 = db.get(Run, run1.run_id)
        live2 = db.get(Run, run2.run_id)
        live1.proposal_id = live2.proposal_id = prop.proposal_id
        live1.revision = live2.revision = 1
        db.add(
            synthesis_records.BatchRecord(
                run_id=run2.run_id,
                stage="repair",
                digest="peer_restrict",
                ordinal=0,
                inputs=[],
                state="rejected",
                attempts=[dict(job=None, restricted_identifiers=[target])],
            )
        )
        row = db.scalars(select(Evidence).filter_by(run_id=run1.run_id)).one()
        stmt = rule(
            target=target,
            applicable_scope=target,
            assertion=f"{target} 汇总已出票订单",
        )
        row.status = "CONFLICTED"
        row.rules = [
            dict(
                fingerprint=semantic_fingerprint(Rule.model_validate(stmt)),
                status="CONFLICTED",
                reason="业务分歧",
                rule=stmt,
                alternatives=[dict(ref="rule:a__r1", path="a.yaml", definition=f"{target} 旧定义")],
            )
        ]
    with Session(engine) as db:
        live1 = db.get(Run, run1.run_id)
        assert run_detail(db, live1).target == "待核实业务名称"
        row = db.scalars(select(Evidence).filter_by(run_id=run1.run_id)).one()
        unavail = _item(row, live1.project_id, restricted=_RESTRICTED_UNAVAILABLE)
        assert target not in (unavail.rules[0].conflict_quote or "")
        assert target not in (unavail.rules[0].scope or "")
        assert target not in (unavail.rules[0].alternatives[0].definition or "")

    resp = client.get(
        f"/api/v1/distillation/{snapshot.project_id}/synthesis-runs/{run1.run_id}/evidence"
    )
    assert resp.status_code == 200
    body = resp.json()["data"]["items"][0]["rules"][0]
    assert target not in (body["conflict_quote"] or "")
    assert target not in (body["scope"] or "")
    assert target not in (body["alternatives"][0]["definition"] or "")

    rev = client.get(
        f"/api/v1/distillation/{snapshot.project_id}/synthesis-reviews/prop_paginated_r4",
        params={"expected_revision": 1, "page": 1, "page_size": 1},
    )
    assert rev.status_code == 200
    rev_data = rev.json()["data"]
    assert all(target not in r["target"] for r in rev_data["runs"])
    assert target not in str(rev_data["items"])


def test_r4_audit_to_repair_preserves_exact_obligation_identity(monkeypatch):
    from semantica_agent.semantic_audit.contracts import (
        ObligationItem,
        SourceObligationInventory,
    )
    from semantica_agent.semantic_audit.wire import AuditWireV3, materialize_audit_v3

    src = frozen_source("已出票且排除测试单")
    key = src["id"]
    idx = wire.Stage2EvidenceIndex([src])
    ev = idx.resolve(key, verify.EvidencePointer(lines=[7, 7]))
    o1 = ObligationItem(
        id="o_1",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="已出票且排除测试单",
        value_or_operator="已出票",
    )
    o2 = ObligationItem(
        id="o_2",
        kind="EXCEPTION",
        polarity="EXCLUDED",
        source_span="已出票且排除测试单",
        value_or_operator="测试单",
    )
    idx.obligation_evidence["verifier_1", key, o1.id] = ev
    idx.obligation_evidence["verifier_1", key, o2.id] = ev
    invs = {"verifier_1": [SourceObligationInventory(source_id=key, obligations=[o1, o2])]}
    batch = materialize(src, rule())
    cid = batch.grouped()[key][0].id
    audit_wire = AuditWireV3.model_validate(
        dict(
            verdicts=[
                dict(
                    source_id=key,
                    verdict="FAIL_REPAIRABLE",
                    dispositions=[
                        dict(obligation_id="o2", disposition="MISSING", claim_ids=[]),
                        dict(obligation_id="o1", disposition="MISSING", claim_ids=[]),
                    ],
                    defects=[
                        dict(
                            code="MISSING_OBLIGATION",
                            obligation_id="o1",
                            detail="缺少已出票条件",
                        )
                    ],
                    repair_hints=[],
                )
            ]
        )
    )
    verdicts = materialize_audit_v3(
        audit_wire,
        role="verifier_1",
        sources=idx,
        inventories={key: invs["verifier_1"][0]},
        claim_aliases={key: {"r1": cid}},
        expected_source_ids=(key,),
    ).verdicts
    journal = SimpleNamespace(
        calls=SimpleNamespace(
            policy=SimpleNamespace(verifiers=[SimpleNamespace(role="verifier_1")])
        )
    )
    monkeypatch.setattr(verify, "_parallel", lambda *a, **kw: {"verifier_1": verdicts})
    obligation_map = {}
    decision = verify._audit(journal, [src], batch, invs, 0, idx, obligation_map=obligation_map)
    payload = wire.repair_payload(
        idx, [src], batch.model_dump(), decision, inventories=invs, obligation_map=obligation_map
    )
    aliases = [d["obligation_aliases"] for d in payload["defects"][key]]
    assert aliases == [["o1"], ["o1"], ["o2"]]


def test_r5_grounding_identity_reconciliation_and_dedup_regressions(kb):
    from datetime import UTC, datetime

    from test_native_plan import physical_item
    from test_sql_variant_integration import TABLE, _mapped_docs
    from test_sql_variant_integration import claim as sql_claim

    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

    src = frozen_source(
        "x > 5 || y = 1\n"
        "x > 5 | 1\n"
        "x > 5 flag\n"
        "x > 5 AND y = 1 AS f\n"
        "x > 5 AND y = 1\n"
        "按业务范围汇总\n"
        "(SUM(x)) + 1\n"
        "- (SUM(x))\n"
        "SUM(x)"
    )
    stmt = rule(statement_type="formula", formula="有效订单 = SUM(x)", assertion="汇总")
    for line_no in (7, 8, 9, 10):
        with pytest.raises(ValueError):
            materialize(
                src,
                stmt,
                lines=[15, 15],
                physical=[
                    dict(
                        claim_index=0,
                        evidence=dict(lines=[15, 15]),
                        filters=[
                            dict(
                                kind="REQUIRED",
                                expression="x > 5",
                                evidence=dict(lines=[line_no, line_no]),
                            )
                        ],
                    )
                ],
            )
    for formula_line in (13, 14):
        with pytest.raises(ValueError):
            materialize(
                src,
                stmt,
                lines=[formula_line, formula_line],
                physical=[dict(claim_index=0, evidence=dict(lines=[formula_line, formula_line]))],
            )
    ok = materialize(
        src,
        stmt,
        lines=[15, 15],
        physical=[
            dict(
                claim_index=0,
                evidence=dict(lines=[15, 15]),
                filters=[
                    dict(
                        kind="REQUIRED",
                        expression="x > 5 AND y = 1",
                        evidence=dict(lines=[11, 11]),
                    ),
                    dict(
                        kind="EXPLANATORY",
                        expression="按业务范围汇总",
                        evidence=dict(lines=[12, 12]),
                    ),
                ],
            )
        ],
    )
    assert len(ok.physical_evidence[0].filters) == 2

    ont = {
        "ontology/flight.ontology.yaml": dict(
            version="0.3.0.dev0", name="flight", description="机票", ontology=[]
        )
    }
    r_p1 = Rule.model_validate(
        rule(
            target="PrivateCol",
            display_label="订单净额",
            statement_type="formula",
            formula="订单净额 = 收入 - 成本",
            assertion="订单净额 = 收入 - 成本",
        )
    )
    r_p2 = Rule.model_validate(
        rule(
            target="订单净额",
            display_label="净利润",
            statement_type="formula",
            formula="订单净额 = 收入 - 成本",
            assertion="订单净额 = 收入 - 成本",
        )
    )
    plan_p1 = NativePlan(ont, [Claim(r_p1, [SimpleNamespace(anchor=src["anchor"])])], True)
    assert plan_p1.build()
    c_p2 = Claim(r_p2, [SimpleNamespace(anchor=src["anchor"])])
    NativePlan(plan_p1.docs, [c_p2], True).build()
    assert c_p2.destination == "conflict"

    r_d1 = Rule.model_validate(rule(target="PrivateDef", display_label="订单规则"))
    r_d2 = Rule.model_validate(rule(target="订单规则"))
    plan_d1 = NativePlan({}, [Claim(r_d1, [SimpleNamespace(anchor=src["anchor"])])], False)
    assert plan_d1.build()
    c_d2 = Claim(r_d2, [SimpleNamespace(anchor=src["anchor"])])
    NativePlan(plan_d1.docs, [c_d2], False).build()
    assert c_d2.destination == "conflict"

    r_c8_1 = Rule.model_validate(
        rule(
            target="PrivateCol",
            display_label="订单净额",
            statement_type="formula",
            formula="PrivateCol = 收入 - 税金",
            assertion="订单净额 = 收入 - 成本",
        )
    )
    r_c8_2 = Rule.model_validate(
        rule(
            target="PrivateCol",
            display_label="订单净额",
            statement_type="formula",
            formula="PrivateCol = 收入 - 成本",
            assertion="订单净额 = 收入 - 成本",
        )
    )
    ev_c8_1 = SimpleNamespace(
        anchor=src["anchor"],
        rules=[dict(fingerprint=semantic_fingerprint(r_c8_1), physical_evidence=[])],
    )
    ev_c8_2 = SimpleNamespace(
        anchor=src["anchor"],
        rules=[dict(fingerprint=semantic_fingerprint(r_c8_2), physical_evidence=[])],
    )
    plan_c8 = NativePlan(
        ont, [Claim(r_c8_1, [ev_c8_1])], True, restricted_identifiers={"PrivateCol"}
    )
    assert plan_c8.build()
    c_c8_2 = Claim(r_c8_2, [ev_c8_2])
    NativePlan(plan_c8.docs, [c_c8_2], True, restricted_identifiers={"PrivateCol"}).build()
    assert c_c8_2.destination == "conflict"

    mapped = _mapped_docs()
    r_m = Rule.model_validate(
        rule(
            target="PrivateCol",
            display_label="订单净额",
            business_domain="demo",
            precision="整数",
            grain="eventid",
            unit="元",
            effective_from=None,
            statement_type="formula",
            formula="PrivateCol = SUM(amount)",
            assertion="PrivateCol = SUM(amount)",
        )
    )
    c_m1 = Claim(r_m, [SimpleNamespace(anchor=src["anchor"])])
    p_m1 = NativePlan(mapped, [c_m1], True, restricted_identifiers={"PrivateCol"})
    assert p_m1.build() and c_m1.destination == "metric"
    c_m2 = Claim(r_m, [SimpleNamespace(anchor=src["anchor"])])
    p_m2 = NativePlan(p_m1.docs, [c_m2], True, restricted_identifiers={"PrivateCol"})
    assert p_m2.build() == [] and c_m2.destination == "reuse"

    r_bad_unit = r_m.model_copy(update={"unit": "PrivateUnit"})
    c_bu = Claim(r_bad_unit, [SimpleNamespace(anchor=src["anchor"])])
    with pytest.raises(ValueError):
        NativePlan(
            mapped, [c_bu], True, restricted_identifiers={"PrivateCol", "PrivateUnit"}
        ).build()

    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["Amount", "Category", "EventID"],
                grain_candidates=["EventID"],
            )
        ],
        b_snapshot_ref="snapshot",
    )
    c_v1 = sql_claim(text="SUM(Amount)")
    c_v1.statement = c_v1.statement.model_copy(update={"display_label": "订单合计"})
    c_v1.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(c_v1.statement), physical_evidence=[physical_item()])
    ]
    p_v1 = NativePlan({}, [c_v1], True, zone_b_catalog=catalog)
    assert p_v1.build() and c_v1.destination == "metric"
    c_v2 = sql_claim(text="SUM(Amount)")
    c_v2.statement = c_v2.statement.model_copy(update={"display_label": "订单总计"})
    c_v2.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(c_v2.statement), physical_evidence=[physical_item()])
    ]
    p_v2 = NativePlan(p_v1.docs, [c_v2], True, zone_b_catalog=catalog)
    p_v2.build()
    assert c_v2.destination == "reuse"

    client, _ = kb
    target = TARGETS[1]
    engine, settings, snapshot, run_a = _discover_target_run(
        kb, target, "same_target_prop", configure=True
    )
    run_b = discover(
        engine,
        settings,
        user_id=snapshot.user_id,
        frozen=snapshot.frozen,
        target=target,
        task_id="same_target_prop_b",
    )
    now = datetime.now(UTC)
    with Session(engine) as db, db.begin():
        prop = DistillationProposal(
            proposal_id="prop_same_target_r5",
            project_id=snapshot.project_id,
            source="migration",
            title="同目标多轮脱敏",
            summary="同目标多轮脱敏",
            status="pending_review",
            current_revision=1,
            evidence_fingerprint="fp_r5",
            created_by_user_id=snapshot.user_id,
            created_by_username="admin",
            created_at=now,
            updated_at=now,
        )
        db.add(prop)
        la = db.get(Run, run_a.run_id)
        lb = db.get(Run, run_b.run_id)
        la.proposal_id = lb.proposal_id = prop.proposal_id
        la.revision = lb.revision = 1
        lb.created_at = la.created_at.replace(year=la.created_at.year - 1)
        db.add(
            synthesis_records.BatchRecord(
                run_id=run_b.run_id,
                stage="repair",
                digest="older_run_restrict",
                ordinal=0,
                inputs=[],
                state="rejected",
                attempts=[dict(job=None, restricted_identifiers=[target])],
            )
        )
        row = db.scalars(select(Evidence).filter_by(run_id=run_a.run_id)).one()
        st = rule(target=target, applicable_scope=target, assertion=f"{target} 口径")
        row.status = "CONFLICTED"
        row.rules = [
            dict(
                fingerprint=semantic_fingerprint(Rule.model_validate(st)),
                status="CONFLICTED",
                reason="业务分歧",
                rule=st,
                alternatives=[
                    dict(
                        ref=f"metric:sales__{target}_v1234",
                        path=f"semantic_models/{target}.yaml",
                        definition=f"{target} 旧定义",
                    )
                ],
            )
        ]
    rev = client.get(
        f"/api/v1/distillation/{snapshot.project_id}/synthesis-reviews/prop_same_target_r5",
        params={"expected_revision": 1, "page": 1, "page_size": 10},
    )
    assert rev.status_code == 200
    assert target not in str(rev.json()["data"])


def test_r5_malformed_verified_result_with_matching_checksum_blocks_materialization(kb):
    from semantica_agent.modules.distillation import synthesis_draft

    target = TARGETS[1]
    engine2, settings2, snap2, run_mal = _discover_target_run(
        kb, target, "malformed_matching_checksum", configure=True
    )

    class LabeledClean2(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract":
                answer["claims"][0]["rule"].update(target=target, display_label="有效订单")
            return answer

    done_mal = analyze((engine2, settings2, run_mal), LabeledClean2())
    with Session(engine2) as db, db.begin():
        rec = db.scalars(
            select(synthesis_records.BatchRecord).filter_by(
                run_id=done_mal.run_id, stage="extract", state="verified"
            )
        ).first()
        rec.result = {"invalid": True}
        rec.checksum = synthesis_records.digest(rec.result)
    with Session(engine2) as db, db.begin():
        live = db.get(Run, done_mal.run_id)
        assert run_detail(db, live).target == "待核实业务名称"
        out = synthesis_draft.materialize(db, live, settings=settings2, user_id=snap2.user_id)
        assert out is None and live.phase == "blocked"


def test_r6_disclosure_grounding_identity_and_label_invariance_regressions(kb):
    from datetime import UTC, datetime

    from test_native_plan import physical_item
    from test_sql_variant_integration import TABLE, _mapped_docs
    from test_sql_variant_integration import claim as sql_claim

    from semantica_agent.modules.distillation.evidence_identity import Narrative
    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.distillation.native_plan import _ref_contains_restricted
    from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
    from semantica_agent.modules.distillation.synthesis_router import (
        _RESTRICTED_UNAVAILABLE,
        _item,
    )

    assert _ref_contains_restricted(
        "metric:sales_8de4e0ea7370__ndc_segment_incen_74a097d2bb51",
        {"ndc_segment_incentive_cny"},
    )

    src = frozen_source(
        "x > 5 | 1。\n"
        "条件：x > 5 | 1\n"
        "x > 5 | 1;\n"
        "x > 5 AS 合格\n"
        "x > 5 合格\n"
        "总额 = ROUND(SUM(x),2)\n"
        "总额 = SUM(x) DIV 2\n"
        "ROUND(SUM(x), 2)。\n"
        "SUM(x) -\n"
        "SUM(x) ||\n"
        "SUM(x)"
    )
    stmt = rule(statement_type="formula", formula="有效订单 = SUM(x)", assertion="汇总")
    for line_no in (7, 8, 9, 10, 11):
        with pytest.raises(ValueError):
            materialize(
                src,
                stmt,
                lines=[17, 17],
                physical=[
                    dict(
                        claim_index=0,
                        evidence=dict(lines=[17, 17]),
                        filters=[
                            dict(
                                kind="REQUIRED",
                                expression="x > 5",
                                evidence=dict(lines=[line_no, line_no]),
                            )
                        ],
                    )
                ],
            )
    for formula_line in (12, 13, 14, 15, 16):
        with pytest.raises(ValueError):
            materialize(
                src,
                stmt,
                lines=[formula_line, formula_line],
                physical=[dict(claim_index=0, evidence=dict(lines=[formula_line, formula_line]))],
            )

    r_def1 = Rule.model_validate(rule(target="PrivateDef", display_label="订单规则"))
    r_def2 = Rule.model_validate(rule(target="PrivateDef", display_label="有效订单规则"))
    p_def1 = NativePlan({}, [Claim(r_def1, [SimpleNamespace(anchor=src["anchor"])])], False)
    assert p_def1.build()
    c_def2 = Claim(r_def2, [SimpleNamespace(anchor=src["anchor"])])
    p_def2 = NativePlan(p_def1.docs, [c_def2], False)
    assert p_def2.build() == [] and c_def2.destination == "reuse"

    ont_path = next(p for p in p_def1.docs if p.startswith("ontology/"))
    draft_plan = NativePlan(
        {},
        [
            Claim(
                Rule.model_validate(rule(target="订单规则")),
                [SimpleNamespace(anchor=src["anchor"])],
            )
        ],
        False,
    )
    draft_plan.include_draft(ont_path, p_def1.docs[ont_path])
    assert draft_plan.build()
    new_ont = next(doc for p, doc in draft_plan.docs.items() if p.startswith("ontology/"))
    assert (
        new_ont["ontology"][0]["annotations"]["semantica"]["ref"]
        != (p_def1.docs[ont_path]["ontology"][0]["annotations"]["semantica"]["ref"])
    )

    from copy import deepcopy

    c_conf = Claim(
        Rule.model_validate(
            rule(target="PrivateDef", display_label="订单规则", assertion="变更口径")
        ),
        [SimpleNamespace(anchor=src["anchor"])],
    )
    scope_text = "机票 · 订单 · 运营订单 · 不适用 · 不适用 · 2025-01-01 · 截止不限"
    conflict_docs = {
        "ontology/PrivateDef.ontology.yaml": dict(
            version="0.3.0.dev0",
            name="flight",
            description="机票",
            ontology=[],
            annotations=dict(
                semantica=dict(
                    schema_version=1,
                    rules=[
                        dict(
                            ref="rule:flight__privatedef_r1",
                            display_name="订单规则",
                            description="PrivateDef 原始定义",
                            scope=scope_text,
                            concept_refs=[],
                            conditions=[],
                            exceptions=[],
                        )
                    ],
                )
            ),
        )
    }
    NativePlan(conflict_docs, [c_conf], False, restricted_identifiers={"PrivateDef"}).build()
    assert c_conf.destination == "conflict"
    assert "privatedef" not in str(c_conf.other).lower()
    assert c_conf.other[0]["path"] == "受限资产路径"

    r_gen = Rule.model_validate(rule(target="订单规则"))
    p_gen_seed = NativePlan({}, [Claim(r_gen, [SimpleNamespace(anchor=src["anchor"])])], False)
    assert p_gen_seed.build()
    gen_rule_docs = deepcopy(p_gen_seed.docs)
    ont_gen = next(doc for p, doc in gen_rule_docs.items() if p.startswith("ontology/"))
    ont_gen["annotations"]["semantica"]["rules"][0]["ref"] = "rule:d1234567890abcdef__r" + "a" * 24
    c_gen = Claim(r_gen, [SimpleNamespace(anchor=src["anchor"])])
    NativePlan(gen_rule_docs, [c_gen], False).build()
    assert c_gen.destination == "conflict"

    proc_priv = Narrative.model_validate(
        dict(
            target="PrivateCol",
            display_label="订单流程",
            statement_type="process",
            assertion="核销步骤",
            business_domain="机票",
        )
    )
    p_proc = NativePlan({}, [Claim(proc_priv, [SimpleNamespace(anchor=src["anchor"])])], True)
    assert p_proc.build()
    ref_diff = Narrative.model_validate(
        dict(
            target="订单流程",
            statement_type="reference",
            assertion="见订单流程",
            business_domain="机票",
        )
    )
    with pytest.raises(ValueError, match="引用专题不存在或不唯一"):
        NativePlan(
            p_proc.docs, [Claim(ref_diff, [SimpleNamespace(anchor=src["anchor"])])], True
        ).build()

    unbound_catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["Amount", "Category", "EventID"],
                grain_candidates=[],
            )
        ],
        b_snapshot_ref="snapshot",
    )
    cu1 = sql_claim(text="SUM(Amount)")
    cu1.statement = cu1.statement.model_copy(update={"display_label": "订单合计"})
    cu1.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(cu1.statement), physical_evidence=[physical_item()])
    ]
    pu1 = NativePlan({}, [cu1], True, zone_b_catalog=unbound_catalog)
    assert pu1.build() and cu1.destination == "pending_metrics"
    cu2 = sql_claim(text="SUM(Amount)")
    cu2.statement = cu2.statement.model_copy(update={"display_label": "订单总计"})
    cu2.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(cu2.statement), physical_evidence=[physical_item()])
    ]
    pu2 = NativePlan(pu1.docs, [cu2], True, zone_b_catalog=unbound_catalog)
    pu2.build()
    assert cu2.destination == "reuse" and not pu2.review_blockers

    mapped = _mapped_docs()
    r_amount_unit = Rule.model_validate(
        rule(
            target="合计",
            business_domain="demo",
            precision="整数",
            grain="eventid",
            unit="Amount",
            effective_from=None,
            statement_type="formula",
            formula="合计 = SUM(amount)",
            assertion="合计 = SUM(amount)",
        )
    )
    with pytest.raises(ValueError):
        NativePlan(
            mapped,
            [Claim(r_amount_unit, [SimpleNamespace(anchor=src["anchor"])])],
            True,
            restricted_identifiers={"Amount"},
        ).build()

    client, _ = kb
    target = TARGETS[1]
    engine, settings, snapshot, run1 = _discover_target_run(
        kb, target, "target_ref_redaction", configure=True
    )
    now = datetime.now(UTC)
    stored_ref = f"metric:sales_8de4e0ea7370__{target}_74a097d2bb51"
    with Session(engine) as db, db.begin():
        prop = DistillationProposal(
            proposal_id="prop_tref_r6",
            project_id=snapshot.project_id,
            source="migration",
            title="目标引用脱敏",
            summary="目标引用脱敏",
            status="pending_review",
            current_revision=1,
            evidence_fingerprint="fp_r6",
            created_by_user_id=snapshot.user_id,
            created_by_username="admin",
            created_at=now,
            updated_at=now,
        )
        db.add(prop)
        live = db.get(Run, run1.run_id)
        live.proposal_id = prop.proposal_id
        live.revision = 1
        db.add(
            synthesis_records.BatchRecord(
                run_id=run1.run_id,
                stage="repair",
                digest="tref_restrict",
                ordinal=0,
                inputs=[],
                state="rejected",
                attempts=[dict(job=None, restricted_identifiers=[target])],
            )
        )
        row = db.scalars(select(Evidence).filter_by(run_id=run1.run_id)).one()
        st = rule(target=target, assertion="安全口径")
        row.status = "MERGED"
        row.rules = [
            dict(
                fingerprint=semantic_fingerprint(Rule.model_validate(st)),
                status="MERGED",
                reason="已合并",
                target_ref=stored_ref,
                rule=st,
            )
        ]
    with Session(engine) as db:
        row = db.scalars(select(Evidence).filter_by(run_id=run1.run_id)).one()
        unavail = _item(row, snapshot.project_id, restricted=_RESTRICTED_UNAVAILABLE)
        assert target not in (unavail.rules[0].target_ref or "")
    for url, params in (
        (
            f"/api/v1/distillation/{snapshot.project_id}/synthesis-runs/{run1.run_id}/evidence",
            {},
        ),
        (
            f"/api/v1/distillation/{snapshot.project_id}/synthesis-reviews/prop_tref_r6",
            {"expected_revision": 1, "page": 1, "page_size": 10},
        ),
    ):
        resp = client.get(url, params=params)
        assert resp.status_code == 200
        assert target not in str(resp.json()["data"])


def test_r7_scoped_ref_fullwidth_grounding_and_same_batch_label_regressions():
    from test_native_plan import physical_item
    from test_sql_variant_integration import TABLE, _mapped_docs
    from test_sql_variant_integration import claim as sql_claim

    from semantica_agent.modules.distillation.evidence_identity import Narrative
    from semantica_agent.modules.distillation.native_plan import _ref_contains_restricted
    from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

    scoped_ref = "metric:sales_e04eb29020ea__ndc_segment_i_74a097d2bb51_s1e14f935770caf14a5b9"
    assert _ref_contains_restricted(scoped_ref, {"ndc_segment_incentive_cny"})
    assert _ref_contains_restricted(
        "metric:sales__zz_74a097d2bb51_s1e14f935770caf14a5b9", {"ndc_segment_incentive_cny"}
    )
    assert _ref_contains_restricted(
        "metric:sales__ndc_segment_i_000000000000_s1e14f935770caf14a5b9",
        {"ndc_segment_incentive_cny"},
    )

    src = frozen_source(
        "NOT （x > 5）\n"
        "（x > 5） = FALSE\n"
        "NOT（x > 5） OR y = 1\n"
        "foo.金额x > 5\n"
        "总额 = ROUND（SUM(x)，2）\n"
        "MAX（SUM(x)） + 5\n"
        "2 * （SUM(x)）\n"
        "SUM(x) DIV\n"
        "SUM(x) AS\n"
        "SUM(x)"
    )
    stmt = rule(statement_type="formula", formula="有效订单 = SUM(x)", assertion="汇总")
    for line_no in (7, 8, 9, 10):
        with pytest.raises(ValueError):
            materialize(
                src,
                stmt,
                lines=[16, 16],
                physical=[
                    dict(
                        claim_index=0,
                        evidence=dict(lines=[16, 16]),
                        filters=[
                            dict(
                                kind="REQUIRED",
                                expression="x > 5",
                                evidence=dict(lines=[line_no, line_no]),
                            )
                        ],
                    )
                ],
            )
    for formula_line in (11, 12, 13, 14, 15):
        with pytest.raises(ValueError):
            materialize(
                src,
                stmt,
                lines=[formula_line, formula_line],
                physical=[dict(claim_index=0, evidence=dict(lines=[formula_line, formula_line]))],
            )

    r_priv = Rule.model_validate(rule(target="PrivateDef", display_label="订单规则"))
    r_flt = Rule.model_validate(
        rule(
            target="订单规则",
            statement_type="filter",
            assertion="仅限有效订单",
            conditions=["有效"],
        )
    )
    p_iso = NativePlan(
        {},
        [
            Claim(r_priv, [SimpleNamespace(anchor=src["anchor"])]),
            Claim(r_flt, [SimpleNamespace(anchor=src["anchor"])]),
        ],
        False,
    )
    assert p_iso.build()
    ont_iso = next(doc for p, doc in p_iso.docs.items() if p.startswith("ontology/"))
    rule_items = ont_iso["annotations"]["semantica"]["rules"]
    assert rule_items[0]["concept_refs"] != rule_items[1]["concept_refs"]

    r_dup1 = Rule.model_validate(rule(target="PrivateDef", display_label="订单规则A"))
    r_dup2 = Rule.model_validate(rule(target="PrivateDef", display_label="订单规则B"))
    p_dup = NativePlan(
        {},
        [
            Claim(r_dup1, [SimpleNamespace(anchor=src["anchor"])]),
            Claim(r_dup2, [SimpleNamespace(anchor=src["anchor"])]),
        ],
        False,
    )
    assert p_dup.build()
    ont_dup = next(doc for p, doc in p_dup.docs.items() if p.startswith("ontology/"))
    assert len(ont_dup["annotations"]["semantica"]["rules"]) == 1

    admitted_cat = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=TABLE,
                columns=["Amount", "Category", "EventID"],
                grain_candidates=["EventID"],
            )
        ],
        b_snapshot_ref="snapshot",
    )
    for cat, expected_dest in (
        (admitted_cat, "metric"),
        (
            PinnedZoneBCatalog.from_tables(
                [
                    dict(
                        table_fqn=TABLE,
                        columns=["Amount", "Category", "EventID"],
                        grain_candidates=[],
                    )
                ],
                b_snapshot_ref="snapshot",
            ),
            "pending_metrics",
        ),
    ):
        a1 = sql_claim(text="SUM(Amount)", doc="d1")
        a2 = sql_claim(text="SUM(Amount)", doc="d2")
        a1.statement = a1.statement.model_copy(update={"display_label": "订单合计"})
        a2.statement = a2.statement.model_copy(update={"display_label": "订单总计"})
        a1.sources[0].rules = [
            dict(
                fingerprint=semantic_fingerprint(a1.statement), physical_evidence=[physical_item()]
            )
        ]
        a2.sources[0].rules = [
            dict(
                fingerprint=semantic_fingerprint(a2.statement), physical_evidence=[physical_item()]
            )
        ]
        p_same = NativePlan({}, [a1, a2], True, zone_b_catalog=cat)
        assert p_same.build() and not p_same.review_blockers
        assert a1.destination == expected_dest and a2.destination == expected_dest

    unbound_cat = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn=TABLE, columns=["Amount", "Category", "EventID"], grain_candidates=[])],
        b_snapshot_ref="snapshot",
    )
    cu = sql_claim(text="SUM(Amount)")
    cu.statement = cu.statement.model_copy(update={"display_label": "订单合计"})
    cu.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(cu.statement), physical_evidence=[physical_item()])
    ]
    pu = NativePlan({}, [cu], True, zone_b_catalog=unbound_cat)
    assert pu.build()
    wrong_ref = Narrative.model_validate(
        dict(
            target="订单合计",
            statement_type="reference",
            assertion="见专题",
            business_domain=cu.statement.business_domain,
        )
    )
    with pytest.raises(ValueError, match="引用专题不存在或不唯一"):
        NativePlan(
            pu.docs, [Claim(wrong_ref, [SimpleNamespace(anchor=src["anchor"])])], True
        ).build()
    good_ref = Narrative.model_validate(
        dict(
            target=cu.statement.target,
            statement_type="reference",
            assertion="见专题",
            business_domain=cu.statement.business_domain,
        )
    )
    c_good = Claim(good_ref, [SimpleNamespace(anchor=src["anchor"])])
    NativePlan(pu.docs, [c_good], True).build()
    assert c_good.destination == "reference"

    mapped = _mapped_docs()
    r_prose_amt = Rule.model_validate(
        rule(
            target="合计",
            business_domain="demo",
            precision="整数",
            grain="eventid",
            unit="元",
            effective_from=None,
            statement_type="formula",
            formula="合计 = SUM(amount)",
            assertion="合计 = SUM(amount)，用 Amount 汇总",
        )
    )
    c_pa = Claim(r_prose_amt, [SimpleNamespace(anchor=src["anchor"])])
    p_pa = NativePlan(mapped, [c_pa], True, restricted_identifiers={"Amount"})
    assert p_pa.build()
    ds_metrics = p_pa.docs["semantic_models/demo.semantic_model.yaml"]["datasets"][0]["metrics"]
    assert "用 Amount 汇总" not in ds_metrics[0]["description"]


def test_r8_remaining_grounding_identity_and_formal_sql_regressions():
    from test_native_plan import physical_item
    from test_sql_variant_integration import TABLE, _mapped_docs
    from test_sql_variant_integration import claim as sql_claim

    from semantica_agent.modules.distillation.evidence_identity import Narrative
    from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
    from semantica_agent.modules.semantics.native import validate_tree

    src = frozen_source(
        "y = 1 OR 金额 = 1 AND x > 5\n"
        "foo.客户金额x > 5\n"
        "NOT “x > 5”\n"
        'cat = "（A）"\n'
        "SUM(x)＋200\n"
        "SUM(x)＊100\n"
        "SUM(x)／100\n"
        "SUM(x)－100\n"
        "SUM(x) AS;\n"
        "SUM(x) LIMIT\n"
        "SUM(x) ORDER\n"
        "SUM(x)"
    )
    stmt = rule(statement_type="formula", formula="有效订单 = SUM(x)", assertion="汇总")
    for expr, line_no in (
        ("x > 5", 7),
        ("金额x > 5", 8),
        ("x > 5", 9),
        ('cat = "(A)"', 10),
    ):
        with pytest.raises(ValueError):
            materialize(
                src,
                stmt,
                lines=[18, 18],
                physical=[
                    dict(
                        claim_index=0,
                        evidence=dict(lines=[18, 18]),
                        filters=[
                            dict(
                                kind="REQUIRED",
                                expression=expr,
                                evidence=dict(lines=[line_no, line_no]),
                            )
                        ],
                    )
                ],
            )
    for formula_line in (11, 12, 13, 14, 15, 16, 17):
        with pytest.raises(ValueError):
            materialize(
                src,
                stmt,
                lines=[formula_line, formula_line],
                physical=[dict(claim_index=0, evidence=dict(lines=[formula_line, formula_line]))],
            )

    r_pub = Rule.model_validate(
        rule(
            target="PrivateDef",
            display_label="订单规则",
            effective_from="2025-01-01",
            effective_to="2025-06-30",
        )
    )
    p_pub = NativePlan({}, [Claim(r_pub, [SimpleNamespace(anchor=src["anchor"])])], False)
    assert p_pub.build()
    r_other_flt = Rule.model_validate(
        rule(
            target="订单规则",
            statement_type="filter",
            assertion="非交叠过滤",
            conditions=["有效"],
            effective_from="2026-01-01",
        )
    )
    p_other = NativePlan(
        p_pub.docs, [Claim(r_other_flt, [SimpleNamespace(anchor=src["anchor"])])], False
    )
    assert p_other.build()
    ont_other = next(doc for p, doc in p_other.docs.items() if p.startswith("ontology/"))
    other_rules = ont_other["annotations"]["semantica"]["rules"]
    assert other_rules[0]["concept_refs"] != other_rules[1]["concept_refs"]

    r_same_d = Rule.model_validate(rule(target="PrivateDef", display_label="订单规则"))
    r_same_f = Rule.model_validate(
        rule(
            target="PrivateDef",
            display_label="不同标签",
            object="子对象",
            applicable_scope="子范围",
            statement_type="filter",
            assertion="仅限有效订单",
            conditions=["有效"],
        )
    )
    p_same_c = NativePlan(
        {},
        [
            Claim(r_same_d, [SimpleNamespace(anchor=src["anchor"])]),
            Claim(r_same_f, [SimpleNamespace(anchor=src["anchor"])]),
        ],
        False,
    )
    assert p_same_c.build()
    ont_sc = next(doc for p, doc in p_same_c.docs.items() if p.startswith("ontology/"))
    assert len(ont_sc["ontology"]) == 1

    unbound_cat = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn=TABLE, columns=["Amount", "Category", "EventID"], grain_candidates=[])],
        b_snapshot_ref="snapshot",
    )
    cu = sql_claim(text="SUM(Amount)")
    cu.statement = cu.statement.model_copy(
        update={
            "target": "OrderTotalGrossRevenue",
            "display_label": "订单合计",
            "business_domain": "统计",
        }
    )
    cu.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(cu.statement), physical_evidence=[physical_item()])
    ]
    pu = NativePlan({}, [cu], True, zone_b_catalog=unbound_cat)
    assert pu.build()
    wrong_dom = Narrative.model_validate(
        dict(
            target="OrderTotalGrossRevenue",
            statement_type="reference",
            assertion="见专题",
            business_domain="机票",
        )
    )
    with pytest.raises(ValueError, match="引用专题不存在或不唯一"):
        NativePlan(
            pu.docs, [Claim(wrong_dom, [SimpleNamespace(anchor=src["anchor"])])], True
        ).build()
    ok_long = Narrative.model_validate(
        dict(
            target="OrderTotalGrossRevenue",
            statement_type="reference",
            assertion="见专题",
            business_domain="统计",
        )
    )
    c_ok_long = Claim(ok_long, [SimpleNamespace(anchor=src["anchor"])])
    NativePlan(pu.docs, [c_ok_long], True).build()
    assert c_ok_long.destination == "reference"

    sc1 = Narrative.model_validate(
        dict(
            target="对账场景",
            display_label="场景甲",
            statement_type="scenario",
            assertion="核对订单总收入",
            business_domain="统计",
            metric_names=["OrderTotalGrossRevenue"],
        )
    )
    sc2 = sc1.model_copy(update={"display_label": "场景乙"})
    p_sc = NativePlan(
        pu.docs,
        [
            Claim(sc1, [SimpleNamespace(anchor=src["anchor"])]),
            Claim(sc2, [SimpleNamespace(anchor=src["anchor"])]),
        ],
        True,
    )
    assert p_sc.build() and not list(validate_tree(p_sc.docs, "warehouse"))

    mapped = _mapped_docs()
    for bad_suffix in ("用 foo.bar 汇总", "用 AVG(other) 汇总"):
        r_sql = Rule.model_validate(
            rule(
                target="合计",
                business_domain="demo",
                precision="整数",
                grain="eventid",
                unit="元",
                effective_from=None,
                statement_type="formula",
                formula="合计 = SUM(amount)",
                assertion=f"合计 = SUM(amount)，{bad_suffix}",
            )
        )
        c_sql = Claim(r_sql, [SimpleNamespace(anchor=src["anchor"])])
        p_sql = NativePlan(mapped, [c_sql], True, restricted_identifiers={"Amount"})
        assert p_sql.build()
        desc = p_sql.docs["semantic_models/demo.semantic_model.yaml"]["datasets"][0]["metrics"][0][
            "description"
        ]
        assert bad_suffix not in desc


def test_r9_grounding_scope_and_dated_scenario_fixes():
    from test_native_plan import physical_item
    from test_sql_variant_integration import TABLE
    from test_sql_variant_integration import claim as sql_claim

    from semantica_agent.modules.distillation.evidence_identity import Narrative
    from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
    from semantica_agent.modules.distillation.semantic_verify import (
        _grounded_filter_expression,
        _grounded_formula_expression,
    )
    from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
    from semantica_agent.modules.semantics.native import validate_tree

    for bad_filter_span in (
        "x < 1 -- 条件：x > 5",
        '备注 = "筛选：x > 5，附注"',
        "备注 = '筛选：x > 5，附注'",
        "NOT 【x > 5】",
    ):
        assert not _grounded_filter_expression("x > 5", bad_filter_span), bad_filter_span

    for bad_formula_span in (
        "SUM(x) AS /* a */",
        "SELECT SUM(x),",
        "SELECT y = SUM(x)",
        "SELECT COUNT(y) FROM t HAVING COUNT(y) = SUM(x)",
        "COUNT(y) -- 原公式：SUM(x)",
        "【SUM(x)】＋100",
    ):
        assert not _grounded_formula_expression("SUM(x)", bad_formula_span), bad_formula_span

    dual_formula_span = f"来自 {TABLE}，SUM(Amount) 与 AVG(Amount)"
    assert _grounded_formula_expression("SUM(Amount)", dual_formula_span)
    assert _grounded_formula_expression("AVG(Amount)", dual_formula_span)

    src = frozen_source("范围样本")
    r_def = Rule.model_validate(
        rule(
            target="PrivateDef",
            display_label="订单规则",
            business_domain="运营",
            object="订单",
            applicable_scope="运营订单 · 国内",
            statement_type="definition",
            assertion="按口径定义",
            effective_from="2025-01-01",
            effective_to="2025-06-30",
        )
    )
    p1 = NativePlan({}, [Claim(r_def, [SimpleNamespace(anchor=src["anchor"])])], False)
    assert p1.build()
    r_flt = Rule.model_validate(
        rule(
            target="OtherFlt",
            display_label="订单规则",
            business_domain="运营",
            object="订单",
            applicable_scope="运营订单 · 国内",
            statement_type="filter",
            assertion="有效状态",
            effective_from="2025-07-01",
            conditions=["有效"],
        )
    )
    c_flt = Claim(r_flt, [SimpleNamespace(anchor=src["anchor"])])
    p2 = NativePlan(p1.docs, [c_flt], False)
    assert p2.build()
    ont_doc = next(doc for p, doc in p2.docs.items() if p.startswith("ontology/"))
    assert len(ont_doc["ontology"]) == 2

    unbound_cat = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn=TABLE, columns=["Amount", "Category", "EventID"], grain_candidates=[])],
        b_snapshot_ref="snapshot",
    )
    cu = sql_claim(text="SUM(Amount)")
    cu.statement = cu.statement.model_copy(
        update={
            "target": "事件总额",
            "display_label": "事件总额",
            "business_domain": "统计",
            "object": "事件",
        }
    )
    cu.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(cu.statement), physical_evidence=[physical_item()])
    ]
    pu = NativePlan({}, [cu], True, zone_b_catalog=unbound_cat)
    assert pu.build()
    r_cust = Rule.model_validate(
        rule(
            target="客户",
            business_domain="统计",
            object="客户",
            applicable_scope="全部",
            statement_type="filter",
            assertion="仅活跃客户",
            conditions=["活跃"],
            effective_from=None,
        )
    )
    c_cust = Claim(r_cust, [SimpleNamespace(anchor=src["anchor"])])
    p_cust = NativePlan(pu.docs, [c_cust], True)
    assert p_cust.build()
    ont_u = next(doc for p, doc in p_cust.docs.items() if p.startswith("ontology/"))
    assert len(ont_u["ontology"]) == 2

    proc = Narrative.model_validate(
        dict(
            target="订单",
            statement_type="process",
            assertion="先审核后入账",
            business_domain="统计",
        )
    )
    p_proc = NativePlan({}, [Claim(proc, [SimpleNamespace(anchor=src["anchor"])])], True)
    assert p_proc.build()
    bad_ref = Narrative.model_validate(
        dict(
            target="订单",
            statement_type="reference",
            assertion="参见订单流程",
            business_domain="机票",
        )
    )
    with pytest.raises(ValueError, match="引用专题不存在或不唯一"):
        NativePlan(
            p_proc.docs, [Claim(bad_ref, [SimpleNamespace(anchor=src["anchor"])])], True
        ).build()

    m_a = Rule.model_validate(
        rule(
            target="合计",
            display_label="订单合计",
            business_domain="统计",
            object="订单",
            applicable_scope="全部",
            statement_type="formula",
            formula="合计 = 订单金额 + 运费",
            assertion="合计 = 订单金额 + 运费",
            effective_from="2025-01-01",
        )
    )
    m_b = Rule.model_validate(
        rule(
            target="另项",
            display_label="合计",
            business_domain="统计",
            object="订单",
            applicable_scope="全部",
            statement_type="formula",
            formula="另项 = 退款金额 + 违约金",
            assertion="另项 = 退款金额 + 违约金",
            effective_from="2025-01-01",
        )
    )
    sc_dated = Narrative.model_validate(
        dict(
            target="核对场景",
            statement_type="scenario",
            assertion="核对合计口径",
            business_domain="统计",
            metric_names=["合计"],
        )
    )
    seed_def = Rule.model_validate(
        rule(
            target="订单主体",
            business_domain="统计",
            object="订单",
            applicable_scope="全部",
            statement_type="definition",
            assertion="统计域订单主体定义",
            effective_from=None,
        )
    )
    p_seed = NativePlan(
        p_proc.docs, [Claim(seed_def, [SimpleNamespace(anchor=src["anchor"])])], True
    )
    assert p_seed.build()
    p_same = NativePlan(
        p_seed.docs,
        [
            Claim(m_a, [SimpleNamespace(anchor=src["anchor"])]),
            Claim(m_b, [SimpleNamespace(anchor=src["anchor"])]),
            Claim(sc_dated, [SimpleNamespace(anchor=src["anchor"])]),
        ],
        True,
    )
    assert p_same.build() and not list(validate_tree(p_same.docs, "warehouse"))
    same_metrics = next(
        s["metric_groups"][0]["metrics"]
        for doc in p_same.docs.values()
        if isinstance(doc, dict)
        for s in doc.get("annotations", {}).get("semantica", {}).get("scenarios", [])
    )

    p_pub = NativePlan(
        p_seed.docs,
        [
            Claim(m_a, [SimpleNamespace(anchor=src["anchor"])]),
            Claim(m_b, [SimpleNamespace(anchor=src["anchor"])]),
        ],
        True,
    )
    assert p_pub.build()
    p_cross = NativePlan(
        p_pub.docs,
        [Claim(sc_dated, [SimpleNamespace(anchor=src["anchor"])])],
        True,
    )
    assert p_cross.build() and not list(validate_tree(p_cross.docs, "warehouse"))
    cross_metrics = next(
        s["metric_groups"][0]["metrics"]
        for doc in p_cross.docs.values()
        if isinstance(doc, dict)
        for s in doc.get("annotations", {}).get("semantica", {}).get("scenarios", [])
    )
    assert cross_metrics == same_metrics

    for bad_filter_r10 in (
        "NOT 《x > 5》",
        "x < 1 # 条件：x > 5",
        r"备注 = 'I\'m 筛选：x > 5，附注'",
        "NOT -- 备注：\nx > 5",
    ):
        assert not _grounded_filter_expression("x > 5", bad_filter_r10), bad_filter_r10

    for bad_formula_r10 in (
        "/*comment*/ SELECT y = SUM(x)",
        "SELECT SUM(x), FROM t",
        "《SUM(x)》＋100",
        "SUM(x) -- 备注：\n+100",
    ):
        assert not _grounded_formula_expression("SUM(x)", bad_formula_r10), bad_formula_r10

    r_evt_flt = Rule.model_validate(
        rule(
            target="事件",
            business_domain="统计",
            object="事件",
            applicable_scope="全部",
            statement_type="filter",
            assertion="仅有效事件",
            conditions=["有效"],
            effective_from=None,
        )
    )
    p_evt1 = NativePlan(pu.docs, [Claim(r_evt_flt, [SimpleNamespace(anchor=src["anchor"])])], True)
    assert p_evt1.build()
    c_evt2 = Claim(r_evt_flt, [SimpleNamespace(anchor=src["anchor"])])
    p_evt2 = NativePlan(p_evt1.docs, [c_evt2], True)
    assert p_evt2.build() == [] and c_evt2.destination == "reuse"

    r_same_lbl_f = Rule.model_validate(
        rule(
            target="PrivateDef",
            display_label="其他标签",
            business_domain="运营",
            object="子对象",
            applicable_scope="子范围",
            statement_type="filter",
            assertion="仅限有效订单",
            conditions=["有效"],
            effective_from=None,
        )
    )
    c_same_lbl_f = Claim(r_same_lbl_f, [SimpleNamespace(anchor=src["anchor"])])
    p_cross_lbl = NativePlan(p1.docs, [c_same_lbl_f], False)
    assert p_cross_lbl.build() and c_same_lbl_f.destination == "rule"

    r_dep = Rule.model_validate(
        rule(
            target="应收",
            business_domain="统计",
            object="订单",
            applicable_scope="全部",
            statement_type="formula",
            formula="应收 = 合计 + 服务费",
            assertion="应收 = 合计 + 服务费",
            effective_from="2025-01-01",
        )
    )
    p_dep_same = NativePlan(
        p_seed.docs,
        [
            Claim(m_a, [SimpleNamespace(anchor=src["anchor"])]),
            Claim(m_b, [SimpleNamespace(anchor=src["anchor"])]),
            Claim(r_dep, [SimpleNamespace(anchor=src["anchor"])]),
        ],
        True,
    )
    assert p_dep_same.build()
    dep_same = next(
        pm["depends_on_metrics"]
        for doc in p_dep_same.docs.values()
        if isinstance(doc, dict)
        for pm in doc.get("annotations", {}).get("semantica", {}).get("pending_metrics", [])
        if pm["display_name"] == "应收"
    )
    p_dep_cross = NativePlan(
        p_pub.docs, [Claim(r_dep, [SimpleNamespace(anchor=src["anchor"])])], True
    )
    assert p_dep_cross.build()
    dep_cross = next(
        pm["depends_on_metrics"]
        for doc in p_dep_cross.docs.values()
        if isinstance(doc, dict)
        for pm in doc.get("annotations", {}).get("semantica", {}).get("pending_metrics", [])
        if pm["display_name"] == "应收"
    )
    assert dep_cross == dep_same

    p_b_only = NativePlan(p_seed.docs, [Claim(m_b, [SimpleNamespace(anchor=src["anchor"])])], True)
    assert p_b_only.build()
    c_a_dup = Claim(
        m_a.model_copy(update={"target": "合计", "display_label": "合计"}),
        [SimpleNamespace(anchor=src["anchor"])],
    )
    c_sc_after_b = Claim(sc_dated, [SimpleNamespace(anchor=src["anchor"])])
    with pytest.raises(ValueError, match="场景引用的指标存在分歧"):
        NativePlan(p_b_only.docs, [c_a_dup, c_sc_after_b], True).build()

    p_a_only = NativePlan(p_seed.docs, [Claim(m_a, [SimpleNamespace(anchor=src["anchor"])])], True)
    assert p_a_only.build()
    p_dep_a_only = NativePlan(
        p_a_only.docs, [Claim(r_dep, [SimpleNamespace(anchor=src["anchor"])])], True
    )
    assert p_dep_a_only.build()
    dep_a_only = next(
        pm["depends_on_metrics"]
        for doc in p_dep_a_only.docs.values()
        if isinstance(doc, dict)
        for pm in doc.get("annotations", {}).get("semantica", {}).get("pending_metrics", [])
        if pm["display_name"] == "应收"
    )
    assert dep_a_only == dep_same

    for bad_filter_r11 in (
        "x < 1 OR -- 备注：\nx > 5",
        "x < 1 OR # 备注：\nx > 5",
        "x > 5 -- 备注：\n OR x < 1",
    ):
        assert not _grounded_filter_expression("x > 5", bad_filter_r11), bad_filter_r11
    assert not _grounded_filter_expression(r"cat = 'I\'m (A)'", r"cat = 'I\'m （A）'")

    for bad_formula_r11 in (
        "SELECT y = -- 备注：\nSUM(x)",
        "SUM(x) -- 备注：\n DIV 100",
        "SELECT SUM(x) FROM t -- 备注：\n WHERE x > 7",
        "AVG(y) = SUM(x)",
    ):
        assert not _grounded_formula_expression("SUM(x)", bad_formula_r11), bad_formula_r11

    from semantica_agent.modules.distillation.synthesis_router import (
        _RESTRICTED_UNAVAILABLE,
        _item,
    )

    ev_row = SimpleNamespace(
        fingerprint="fp_para",
        anchor=src["anchor"],
        status="MERGED",
        required=True,
        reason="",
        mentions=[{"mention_id": "m1"}],
        rules=[
            dict(
                fingerprint="fp_rule_1",
                rule=dict(statement_type="reference", applicable_scope="全部"),
                destination="reference",
                target_ref="knowledge:manual__privatecolumn",
                paragraph="knowledge:manual__privatecolumn#p1",
                status="MERGED",
                reason="ok",
                alternatives=[],
            )
        ],
    )
    masked_known = _item(ev_row, "p", restricted={"privatecolumn"})
    assert "privatecolumn" not in (masked_known.rules[0].target_ref or "")
    assert "privatecolumn" not in (masked_known.rules[0].paragraph or "")
    masked_unavail = _item(ev_row, "p", restricted=_RESTRICTED_UNAVAILABLE)
    assert "privatecolumn" not in (masked_unavail.rules[0].target_ref or "")
    assert "privatecolumn" not in (masked_unavail.rules[0].paragraph or "")

    from semantica_agent.modules.semantics.native import parse_topic

    delivery_doc = parse_topic("knowledge/delivery/custom.md", "# 交付说明\n\n按约定交付。\n")
    ref_delivery = Narrative.model_validate(
        dict(
            target="交付说明",
            statement_type="reference",
            assertion="见交付说明",
            business_domain="delivery",
        )
    )
    c_deliv = Claim(ref_delivery, [SimpleNamespace(anchor=src["anchor"])])
    NativePlan({"knowledge/delivery/custom.md": delivery_doc}, [c_deliv], True).build()
    assert c_deliv.destination == "reference"
