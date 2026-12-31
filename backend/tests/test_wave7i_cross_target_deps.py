"""Frozen warehouse formula dependencies across independently verified targets."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from test_native_knowledge_topics import sources as sources
from test_sql_variant_integration import add_document, setup_release
from test_wave6e_settlement import PAIR, item
from test_wave_f_reduce_and_preview import Journal, rule
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation import semantic_pipeline as pipeline
from semantica_agent.modules.distillation import semantic_reduce as reducer
from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.operations.models import PlatformModelConfig

TOTAL = "Total = ${Base} * 2"
BASE = "Base = Operand + 1"


def formula(text=TOTAL, **fields):
    return rule(
        target=text.split(" = ")[0],
        statement_type="formula",
        formula=text,
        assertion=text,
        **fields,
    )


def reduce(*items, defer=True):
    options = {"defer_cross_target_refs": True} if defer else {}
    return reducer.reduce_rules_v2(
        {str(i): [r] for i, r in enumerate(items)}, journal=Journal(), **options
    )


def failures(*items, reserved=(), docs=None):
    names = {r.target for r in items} | set(reserved)
    return draft._formula_dependencies(items, names, docs or {})


def test_reduction_defers_only_with_task_context_and_keeps_original_identity():
    total = formula()
    assert reduce(total, defer=False)[1] == {"0": "UNRESOLVED_REFERENCE"}
    assert reduce(total) == ({semantic_fingerprint(total): total}, {})
    assert not failures(total, rule(target="Base"))
    assert not failures(total, formula(BASE))
    assert not failures(formula("Total = Base * 2"), formula(BASE))
    assert failures(total) == {"Total"}


@pytest.mark.parametrize(
    "text",
    [
        "Total = ${Base",
        "Total = ${Total} + 1",
        "Total = src.value + 1",
        "Total = ${src.value} + src.value",
        "Total = src.value + ${src.value}",
    ],
)
def test_no_deferral_of_invalid_local_or_unverified_dotted_operands(text):
    assert reduce(formula(text))[1] == {"0": "UNRESOLVED_REFERENCE"}


@pytest.mark.parametrize(
    "change",
    [
        {"business_domain": "Other"},
        {"object": "Other"},
        {"applicable_scope": "Other"},
        {"grain": "Other"},
        {"effective_from": "2026-01-02"},
        {"effective_to": "2026-12-30"},
        {"conditions": ["Extra"]},
        {"exceptions": ["Extra"]},
    ],
)
def test_context_mismatch_is_never_deferred_locally_or_accepted_across_runs(change):
    total = formula(effective_from="2026-01-01", effective_to="2026-12-31")
    base = rule(target="Base", **change)
    assert reduce(total, base)[1] == {"0": "UNRESOLVED_REFERENCE"}
    assert failures(total, base) == {"Total"}


def test_local_rivals_and_conflicted_definitions_cannot_be_deferred():
    total = formula()
    variants = [rule(index, target="Base") for index in (1, 2)]
    assert reduce(total, *variants)[1]["0"] == "UNRESOLVED_REFERENCE"
    journal = Journal()
    journal.verdict = lambda a, b, role: "CONTRADICTORY"
    _, blocked = reducer.reduce_rules_v2(
        {"consumer": [total], "local": variants}, journal=journal, defer_cross_target_refs=True
    )
    assert blocked["local"] == reducer._CONFLICT
    assert blocked["consumer"] == "UNRESOLVED_REFERENCE"


def test_inclusive_period_and_subsets_select_one_definition():
    total = formula(
        effective_from="2026-01-01",
        effective_to="2026-12-31",
        conditions=["A", "B"],
        exceptions=["X", "Y"],
    )
    base = rule(
        target="Base",
        effective_from="2026-01-01",
        effective_to="2026-12-31",
        conditions=["A"],
        exceptions=["X"],
        grain="不适用",
    )
    assert not failures(total, base, rule(target="Base", effective_to="2025-12-31"))
    assert failures(total, base, rule(target="Base")) == {"Total"}
    assert failures(total, rule(target="Base", statement_type="filter")) == {"Total"}


def test_known_bare_operands_share_checks_without_treating_sql_columns_as_targets():
    base = rule(target="Base", object="Other")
    assert failures(formula("Total = Base * 2"), base) == {"Total"}
    assert not failures(formula("Total = SUM(Base)"), base)
    assert not failures(formula("Total = BaseRate * 2"), base)
    assert failures(formula(), formula("Base = Total + 1")) == {"Total", "Base"}


def test_cycles_and_missing_leaves_block_their_consumers_only():
    total = formula()
    other = formula("Output = ${Total} + ${Independent}")
    independent = rule(target="Independent")
    expected = {"Output", "Total", "Base"}
    for name in ("Total", "Missing"):
        base = formula(f"Base = ${{{name}}} + 1")
        assert failures(total, other, independent, base) == expected
        assert failures(base, total, independent, other) == expected
    assert not failures(other, total, formula(BASE), independent)


def test_three_node_cycle_blocks_downstream_but_not_independent_target():
    assert failures(
        formula("A = ${B} + 1"),
        formula("B = ${C} + 1"),
        formula("C = ${A} + 1"),
        formula("D = ${A} + 1"),
        formula("E = Operand + 1"),
    ) == {"A", "B", "C", "D"}


def native_base(kind, text, **fields):
    owner = item(kind, text, 1, "Base")
    owner.statement = owner.statement.model_copy(update=fields)
    claims = [owner, item("definition", "Level describes a group", 2)]
    plan = NativePlan({}, claims, True, document_texts={PAIR: text + "\nLevel describes a group"})
    plan.build()
    root = next(iter(plan.docs.values()))["annotations"]["semantica"]
    return plan, next(
        entry
        for key in ("pending_metrics", "rules")
        for entry in root.get(key, [])
        if entry["ref"] == owner.ref
    )


@pytest.mark.parametrize("leaf", ["Missing", "Total"])
def test_published_formula_traverses_missing_leaf_and_cross_tree_cycle(leaf):
    plan, entry = native_base("formula", f"Base = ${{{leaf}}} + 1")
    total = item("formula", TOTAL, 1, "Total").statement
    assert failures(total, docs=plan.docs) == {"Total"}
    # Even with complete provenance the published formula is not a leaf.
    entry.update(statement_type="formula", conditions=[], exceptions=[])
    assert failures(total, docs=plan.docs) == {"Total"}


def test_published_bare_formula_cycle_and_recorded_chain_blocked():
    plan, entry = native_base("formula", "Base = Total + 1")
    entry.update(statement_type="formula", conditions=[], exceptions=[])
    total = item("formula", TOTAL, 1, "Total").statement
    assert failures(total, docs=plan.docs) == {"Total"}

    plan2, base = native_base("formula", "Base = Leaf + 1")
    base.update(statement_type="formula", conditions=[], exceptions=[])
    root = next(iter(plan2.docs.values()))["annotations"]["semantica"]
    leaf = dict(
        base,
        display_name="Leaf",
        ref=base["ref"] + "_leaf",
        business_formula="Leaf = ${Missing} + 1",
    )
    base["depends_on_metrics"] = [leaf["ref"]]
    root["pending_metrics"].append(leaf)
    assert failures(total, docs=plan2.docs) == {"Total"}


def test_published_chain_requires_the_recorded_metric_and_reaches_nested_leaves():
    plan, base = native_base("formula", "Base = ${Leaf} + 1")
    base.update(statement_type="formula", conditions=[], exceptions=[])
    root = next(iter(plan.docs.values()))["annotations"]["semantica"]
    leaf = dict(
        base, display_name="Leaf", ref=base["ref"] + "_leaf", business_formula="Leaf = Operand + 1"
    )
    root["pending_metrics"].append(leaf)
    total = item("formula", TOTAL, 1, "Total").statement
    assert not failures(total, docs=plan.docs)
    base["depends_on_metrics"] = [leaf["ref"]]
    assert not failures(total, docs=plan.docs)
    leaf["business_formula"] = "Leaf = ${Missing} + 1"
    assert failures(total, docs=plan.docs) == {"Total"}
    leaf["business_formula"] = "Leaf = Operand + 1"
    base["depends_on_metrics"] = [leaf["ref"] + "_other"]
    assert failures(total, docs=plan.docs) == {"Total"}


def test_published_restrictions_and_filter_cannot_be_inferred_as_definitions():
    total = item("formula", TOTAL, 1, "Total").statement
    plan, entry = native_base("formula", BASE, conditions=["Active"], exceptions=["Deleted"])
    assert "conditions" not in entry and "exceptions" not in entry
    assert failures(total, docs=plan.docs) == {"Total"}
    plan, entry = native_base("filter", "Base is active")
    assert failures(total, docs=plan.docs) == {"Total"}
    entry["statement_type"] = "filter"
    assert failures(total, docs=plan.docs) == {"Total"}


@pytest.mark.parametrize("kind", ["definition", "formula"])
def test_frozen_native_assets_require_matching_scope_and_cannot_mask_failed_runs(kind):
    text = BASE if kind == "formula" else "Base describes a group"
    plan, entry = native_base(kind, text)
    total = item("formula", TOTAL, 1, "Total").statement
    assert failures(total, docs=plan.docs) == {"Total"}
    entry.update(statement_type=kind, conditions=[], exceptions=[])
    assert not failures(total, docs=plan.docs)
    for field in ("conditions", "exceptions", "statement_type"):
        value = entry.pop(field)
        assert failures(total, docs=plan.docs) == {"Total"}
        entry[field] = value
    assert failures(total, docs=plan.docs, reserved=["Base"]) == {"Total"}
    assert failures(total.model_copy(update={"object": "Other"}), docs=plan.docs) == {"Total"}


@pytest.mark.parametrize("mode", ["external", "same_task", "bare"])
def test_approval_rechecks_final_graph_after_draft_edits(monkeypatch, mode):
    text = "Base describes a group"
    owner = item("definition", text, 1, "Base")
    baseline = NativePlan({}, [owner], True, document_texts={PAIR: text})
    external = mode == "external"
    if external:
        baseline.build()
    expression = "Total = Base * 2" if mode == "bare" else TOTAL
    claim = item("formula", expression, 2, "Total")
    claims = [claim] if external else [owner, claim]
    plan = NativePlan(baseline.docs, claims, True, document_texts={PAIR: text + "\n" + expression})
    plan.build()
    by_key = {semantic_fingerprint(c.statement): c for c in claims}
    db = Mock()
    db.scalars.return_value = [
        SimpleNamespace(
            anchor=c.sources[0].anchor,
            status="MERGED",
            rules=[dict(fingerprint=k, rule=c.statement.model_dump())],
        )
        for k, c in by_key.items()
    ]
    db.execute.return_value = []
    db.scalar.return_value = SimpleNamespace(
        evidence_items_json=json.dumps([a.model_dump() for a in draft._anchors([claim])]),
        evidence_refs_json="[]",
    )
    runs = [
        SimpleNamespace(
            run_id=c.statement.target,
            version=1,
            target=c.statement.target,
            project_id="demo",
            task_id="task",
            previous_id=None,
        )
        for c in claims
    ]
    proposal = SimpleNamespace(project_id="demo", proposal_id="p", current_revision=1)
    monkeypatch.setattr(draft, "_record", Mock())
    draft._record_routes(db, runs, by_key, "user", plan)
    (path,) = plan.docs
    if external:
        for docs in (baseline.docs, plan.docs):
            docs[path]["annotations"]["semantica"]["rules"][0]["statement_type"] = "definition"
    edited = deepcopy(plan.docs[path])
    monkeypatch.setattr(
        draft,
        "_load_baseline_file_records",
        Mock(return_value={p: SimpleNamespace(structured_doc=d) for p, d in baseline.docs.items()}),
    )
    monkeypatch.setattr(draft, "publication_closed", Mock(return_value=True))
    monkeypatch.setattr(draft, "verify_review_evidence", Mock(return_value={}))
    monkeypatch.setattr(
        draft,
        "reviewed_files",
        Mock(
            return_value=(
                [dict(file_path=path, operation="update", layer="ontology", yaml_content="edited")],
            )
        ),
    )
    monkeypatch.setattr(draft, "load_zone_c", Mock(return_value=edited))
    draft.check_routes(db, proposal, runs)
    if external:
        runs[0].previous_id = "previous"
        db.get.return_value = SimpleNamespace(
            project_id="demo", run_id="previous", task_id="original", previous_id=None
        )
        db.execute.return_value = [("Base",)]
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, runs)
        db.execute.return_value = []
    rules = edited["annotations"]["semantica"]["rules"]
    rules.append(dict(rules[0], ref=rules[0]["ref"] + "_rival", description="Rival"))
    with pytest.raises(AppError):
        draft.check_routes(db, proposal, runs)
    rules.pop()
    rules[0]["display_name"] = "Replacement"
    with pytest.raises(AppError):
        draft.check_routes(db, proposal, runs)
    rules[0]["display_name"] = "Base"
    metrics = edited["annotations"]["semantica"]["pending_metrics"]
    metrics.append(
        dict(
            metrics[0],
            ref=metrics[0]["ref"] + "_rival_base",
            display_name="Base",
            business_formula="Base = Operand + 3",
            depends_on_metrics=[],
        )
    )
    with pytest.raises(AppError):
        draft.check_routes(db, proposal, runs)
    metrics.pop()
    metrics.append(
        dict(
            metrics[0],
            ref=metrics[0]["ref"] + "_bad",
            display_name="Bad",
            business_formula="Bad = ${Missing} + 5",
            depends_on_metrics=[],
        )
    )
    with pytest.raises(AppError):
        draft.check_routes(db, proposal, runs)
    metrics.pop()
    rules[0]["conditions"] = ["Extra"]
    with pytest.raises(AppError) as exc:
        draft.check_routes(db, proposal, runs)
    assert exc.value.code == "SYNTHESIS_UNRESOLVED"


def test_reanalysis_reserves_failed_peer_from_original_task(warehouse, sources, monkeypatch):
    frozen, user, version = setup_release(warehouse, document=BASE, formula=TOTAL)
    with warehouse[2].begin() as db:

        def create(task, target):
            return ledger.create(
                db, user_id=user, task_id=task, frozen=frozen, target=target, source="migration"
            )

        create("original", "Base").phase = "failed"
        previous = create("original", "Total")
        previous.phase = "superseded"
        total = create("retry", "Total")
        total.previous_id, total.phase = previous.run_id, "merged"
        add_document(db, total, version, formula=TOTAL, formula_only=True)
        plan, entry = native_base("formula", BASE)
        entry.update(
            statement_type="formula",
            conditions=[],
            exceptions=[],
            scope="统计 · 事件 · 全部 · 不适用 · 不适用 · 起始不限 · 截止不限",
        )
        statement = next(iter(draft._claims(db, [total]).values())).statement
        assert not failures(statement, docs=plan.docs)
        monkeypatch.setattr(
            draft,
            "_load_baseline_file_records",
            Mock(return_value={p: SimpleNamespace(structured_doc=d) for p, d in plan.docs.items()}),
        )
        draft.materialize(db, total, settings=warehouse[0].app.state.settings, user_id=user)
        assert total.blocker_code == "UNRESOLVED_REFERENCE"
        assert not total.proposal_id


def test_resume_verified_formula_while_sibling_is_still_running(warehouse, sources, monkeypatch):
    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    settings.stage2_verification_protocol = "semantic_v2"
    with factory.begin() as db:
        config = db.get(PlatformModelConfig, "default")
        config.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            config.default_verify_model
        ]
    frozen, user, version = setup_release(warehouse, document=BASE, formula=TOTAL)
    with factory.begin() as db:
        for target in ("Base", "Total"):
            run = ledger.create(
                db, user_id=user, task_id="task", frozen=frozen, target=target, source="migration"
            )
            run.config = ledger.pin_stage2_policy(db, settings)
        add_document(db, run, version, formula=TOTAL, formula_only=True)
        row = db.scalar(select(ledger.Evidence).filter_by(run_id=run.run_id))
        row.status = "VERIFIED"
        row.rules = [dict(row.rules[0], status="VERIFIED")]
        original = row.rules[0]["fingerprint"]
        run_id = run.run_id

    # The fixture supplies the verified excerpt directly, without another model request.
    def frozen_source(engine, settings, run, user_id, pending):
        return [dict(pending[0], text=TOTAL)]

    monkeypatch.setattr(pipeline, "_pending", frozen_source)
    done = pipeline.analyze(client.app.state.engine, settings, run_id)
    assert done.phase == "merged" and not done.blocker, done.blocker
    with factory.begin() as db:
        row = db.scalar(select(ledger.Evidence).filter_by(run_id=run_id))
        assert row.status == "MERGED" and row.rules[0]["fingerprint"] == original
        assert not draft.eligible_runs(db, done.project_id, done.task_id)
        assert not done.proposal_id


@pytest.mark.parametrize(
    "state", ["missing", "blocked", "merged", "definition", "dropped", "other_task", "quarantined"]
)
def test_materialization_requires_a_merged_peer(warehouse, sources, state):
    text = "Base describes an event" if state == "definition" else BASE
    frozen, user, version = setup_release(warehouse, document=text, formula=TOTAL)
    with warehouse[2].begin() as db:

        def merged(target, text):
            run = ledger.create(
                db, user_id=user, task_id="task", frozen=frozen, target=target, source="migration"
            )
            run.phase = "merged"
            add_document(db, run, version, formula=text, formula_only=True)
            return run

        total = merged("Total", TOTAL)
        if state != "missing":
            base = merged("Base", text)
            row = db.scalar(select(ledger.Evidence).filter_by(run_id=base.run_id))
            if state in ("definition", "dropped"):
                link = row.rules[0]
                statement = draft.parse_statement(link["rule"])
                if state == "definition":
                    statement = statement.model_copy(
                        update={"statement_type": "definition", "formula": None}
                    )
                else:
                    statement = statement.model_copy(update={"display_label": "zone-a/a.md"})
                row.rules = [
                    dict(
                        link,
                        rule=statement.model_dump(),
                        fingerprint=semantic_fingerprint(statement),
                        destination="rule" if state == "definition" else "metric_candidate",
                    )
                ]
            if state == "other_task":
                base.task_id = "other"
            if state == "quarantined":
                row.status, row.rules = "QUARANTINED", []
                base.phase = "blocked"
            if state == "blocked":
                draft.set_run_blocker(
                    base, kind="evidence", code="EVIDENCE_MISSING", message="blocked"
                )
        draft.materialize(db, total, settings=warehouse[0].app.state.settings, user_id=user)
        link = db.scalar(select(ledger.Evidence).filter_by(run_id=total.run_id)).rules[0]
        if state == "definition":
            assert total.proposal_id and total.proposal_id == base.proposal_id, (
                total.blocker,
                base.blocker,
            )
            assert link["destination"] == "pending_metrics"
            db.flush()
            proposal = db.get(draft.DistillationProposal, total.proposal_id)
            draft.check_routes(db, proposal, [total, base])
            revision = db.scalar(
                select(draft.DistillationRevision).filter_by(
                    proposal_id=proposal.proposal_id, revision=proposal.current_revision
                )
            )
            docs = {
                f["file_path"]: draft.load_zone_c(f["file_path"], f["yaml_content"])
                for f in draft.reviewed_files(revision)[0]
            }
            consumer = draft.parse_statement(link["rule"])

            def resolve():
                return draft._formula_dependencies(
                    [consumer], {"Total"}, docs, db=db, project_id=total.project_id
                )

            assert resolve() == {"Total"}
            proposal.status, proposal.approved_revision = "approved", proposal.current_revision
            db.flush()
            assert not resolve()
        elif state == "merged":
            assert not total.blocker and not base.blocker
            assert link.get("proposal_id") or total.proposal_id
        else:
            if state == "dropped":
                assert base.blocker_code == "LABEL_UNPROVEN"
            assert total.blocker_code == "UNRESOLVED_REFERENCE"
            assert not total.proposal_id and not link.get("proposal_id")
