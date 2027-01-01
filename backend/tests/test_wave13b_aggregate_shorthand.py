"""Wave 13B — only frozen aggregate shorthand can survive presentation changes."""

import pytest
from sqlalchemy import select
from test_sql_variant_integration import (
    FIELD_LABELS,
    SINGLE_TABLE,
    _metric_claim,
    _new_run,
    _pinned_document_plan,
    add_document,
    setup_release,
)
from test_sql_variant_integration import sources as sources
from test_sql_variant_integration import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.evidence_identity import (
    evidence_fingerprint,
    parse_statement,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.evidence_ledger import Evidence
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.distillation.sql_variant_plan import (
    aggregate_shorthand,
    document_variants,
)
from semantica_agent.modules.distillation.synthesis_draft import check_routes, materialize
from semantica_agent.modules.documents.models import ZoneADocumentVersion

SOURCE = "- 类型: `sum`\n- 聚合: `SUM(...)`"
FLAT = "类型: `sum`；聚合: `SUM(...)`"


def _metadata(source=SOURCE, assertion=FLAT):
    claim = _metric_claim("definition", assertion)
    anchor = dict(
        claim.sources[0].anchor,
        parser_version="v1",
        section_id="s",
        start_line=1,
        end_line=len(source.splitlines()),
    )
    key = semantic_fingerprint(claim.statement)
    claim.sources = [
        Evidence(
            anchor=anchor,
            fingerprint=evidence_fingerprint(anchor, source),
            rules=[
                dict(
                    rule=claim.statement.model_dump(),
                    fingerprint=key,
                    status="MERGED",
                    destination="rule",
                )
            ],
            mentions=[],
        )
    ]
    return claim


def test_legacy_call_still_requires_original_layout():
    assert aggregate_shorthand(_metadata(assertion=SOURCE).statement) == "SUM"
    assert aggregate_shorthand(_metadata().statement) is None


@pytest.mark.parametrize("separator", ["\n", ";", "；", ",", "，", " ", "\t"])
def test_balanced_formatting(separator):
    rule = _metadata(assertion=f"* 类型：SuM{separator}- 聚合: `sum(...)`").statement
    assert aggregate_shorthand(rule, [SOURCE, SOURCE]) == "SUM"


@pytest.mark.parametrize("method", ["MIN", "MAX"])
def test_single_source_with_matching_method(method):
    rule = _metadata(assertion=f"聚合: {method.lower()}(...)").statement
    assert aggregate_shorthand(rule, f"- 聚合: `{method}(...)`") == method


@pytest.mark.parametrize(
    "assertion,excerpts",
    [
        (FLAT, []), (FLAT, [""]), (FLAT, [None]), (FLAT, ["free prose"]),
        (FLAT, [FLAT]), (FLAT, [SOURCE, ""]), (FLAT, [SOURCE, SOURCE.replace("SUM", "AVG")]),
        (FLAT, [SOURCE, "- 类型: `avg`\n- 聚合: `AVG(...)`"]),
        (FLAT, ["- 类型: `avg`\n- 聚合: `AVG(...)`"]),
        (SOURCE, [SOURCE + "\nWHERE x"]), (FLAT, [SOURCE + "\n仅统计有效记录"]),
        (FLAT, [SOURCE.replace("...", "…")]), (FLAT, [SOURCE.replace("sum", "avg")]),
        ("类型: avg；聚合: SUM(...)", [SOURCE]), (FLAT + "，仅统计有效记录", [SOURCE]),
        ("类型: sum；聚合: SUM(x)", [SOURCE]), ("类型: sum；聚合: SUM(..)", [SOURCE]),
        ("类型: `sum；聚合: SUM(...)`", [SOURCE]), ("类型: sum聚合: SUM(...)", [SOURCE]),
        ("聚合: MEDIAN(...)", ["- 聚合: `MEDIAN(...)`"]),
    ],
)
def test_invalid_shorthand_or_source(assertion, excerpts):
    assert aggregate_shorthand(_metadata(assertion=assertion).statement, excerpts) is None


@pytest.mark.parametrize(
    "field",
    [
        "statement_type", "object", "formula", "effective_from", "effective_to",
        "conditions", "exceptions",
    ],
)
def test_definition_guards(field):
    value = ["x"] if field in ("conditions", "exceptions") else "x"
    rule = _metadata().statement.model_copy(update={field: value})
    assert aggregate_shorthand(rule, [SOURCE]) is None


@pytest.mark.parametrize(
    "change",
    [
        "method", "applicable_scope", "business_domain", "unit", "precision", "grain", "document",
        "ambiguous", "mapping", "fingerprint", "missing", "extra",
    ],
)
def test_unproven_owner(change):
    source = SOURCE + "\nWHERE x" if change == "extra" else SOURCE
    if change == "method":
        source = "- 类型: `avg`\n- 聚合: `AVG(...)`"
    meta = _metadata(source, "类型: avg；聚合: AVG(...)" if change == "method" else FLAT)
    claims = [meta, _metric_claim(text="SUM(Amount)")]
    if change == "document":
        claims[1].sources[0].anchor["doc_id"] = "other"
    elif change == "ambiguous":
        claims.append(_metric_claim(text="SUM(EventID)"))
    elif change == "mapping":
        meta.mapping_evidence.append({"proposed_column": "Amount"})
    elif change == "fingerprint":
        meta.sources[0].fingerprint = "invalid"
    elif change in ("applicable_scope", "business_domain", "unit", "precision", "grain"):
        meta.statement = meta.statement.model_copy(update={change: "different"})
    text = SINGLE_TABLE if change == "missing" else f"{source}\n{SINGLE_TABLE}"
    plan = _pinned_document_plan({}, claims, text)
    plan.build()
    assert meta.destination == "review_blocker"
    assert "AGGREGATE_OWNER_UNPROVEN" in meta.diagnostics


@pytest.mark.parametrize(
    "source,assertion,method",
    [
        (SOURCE, FLAT, "SUM"),
        (SOURCE, SOURCE, "SUM"),
        (SOURCE, "类型: sum; 聚合: SUM(...)", "SUM"),
        ("- 类型: `avg`\n- 聚合: `AVG(…)`", "类型：avg；聚合：AVG(…)", "AVG"),
        ("- 聚合: `COUNT(...)`", "聚合: `COUNT(...)`", "COUNT"),
    ],
)
def test_frozen_route_and_replay(warehouse, sources, source, assertion, method):
    formula = f"{method}(Amount)"
    claim = _metadata(source, assertion)
    assert aggregate_shorthand(claim.statement, [source]) == method
    text = f"{source}\n{SINGLE_TABLE}{FIELD_LABELS}"
    candidates, _ = document_variants([claim, _metric_claim(text=formula)], text, {}, {})
    assert len(candidates) == 1 and candidates[0].metadata == [claim]
    frozen, user, version = setup_release(warehouse, text, formula)
    with warehouse[2].begin() as db:
        run = _new_run(db, user, "aggregate", frozen)
        run.phase = "merged"
        add_document(db, run, version, formula, extra=[("definition", source, "rule")])
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        meta = next(row for row in rows if row.rules[0]["rule"]["assertion"] == source)
        link = meta.rules[0]
        repaired = dict(link["rule"], assertion=assertion)
        key = semantic_fingerprint(parse_statement(repaired))
        meta.rules = [dict(link, rule=repaired, fingerprint=key)]
        db.flush()
        materialize(db, run, settings=warehouse[0].app.state.settings, user_id=user)
        assert run.proposal_id, run.blocker
        proposal = db.get(DistillationProposal, run.proposal_id)
        route = meta.rules[0]
        assert route["destination"] == "metric" and route["shorthand_identity"]
        assert {row.rules[0]["target_ref"] for row in rows} == {route["target_ref"]}
        check_routes(db, proposal, [run])
        for tampered in (
            dict(route, shorthand_identity="changed"),
            {k: v for k, v in route.items() if k != "shorthand_identity"},
            dict(route, rule=dict(repaired, assertion=assertion + "，仅统计有效记录")),
        ):
            meta.rules = [tampered]
            with pytest.raises(AppError):
                check_routes(db, proposal, [run])
        meta.rules = [route]
        doc = db.get(ZoneADocumentVersion, version)
        original = doc.normalized_text
        doc.normalized_text = original.replace(source, source + " WHERE x")
        db.flush()
        with pytest.raises(AppError):
            check_routes(db, proposal, [run])
        # Combined tampering: missing shorthand_identity + tampered source must still fail!
        meta.rules = [{k: v for k, v in route.items() if k != "shorthand_identity"}]
        with pytest.raises(AppError):
            check_routes(db, proposal, [run])
        doc.normalized_text = original
        meta.rules = [route]
        db.flush()
        # Changing formula owner's applicable_scope in replay must fail closed!
        f_row = next(row for row in rows if row.rules[0]["rule"].get("formula") == formula)
        orig_f_rules = f_row.rules
        bad_f_rule = dict(orig_f_rules[0]["rule"], applicable_scope="其他范围")
        f_row.rules = [
            dict(
                orig_f_rules[0],
                rule=bad_f_rule,
                fingerprint=semantic_fingerprint(parse_statement(bad_f_rule)),
            )
        ]
        with pytest.raises(AppError):
            check_routes(db, proposal, [run])
        f_row.rules = orig_f_rules
        # Tampering the formula's frozen excerpt in ZoneADocumentVersion must fail closed!
        doc.normalized_text = original.replace(formula, formula.replace("Amount", "OtherCol"))
        db.flush()
        with pytest.raises(AppError):
            check_routes(db, proposal, [run])
        doc.normalized_text = original


def test_field_label_attachment_cannot_bypass_aggregate_shorthand_guards():
    # Even with fingerprinted rules populated (both legacy AND structured composition),
    # a conflicting or extra-prose shorthand must NEVER attach as a generic field label.
    for structured in (False, True):
        for src, assertion, formula in (
            (SOURCE, SOURCE, "AVG(Amount)"),
            (SOURCE, FLAT, "AVG(Amount)"),
            (SOURCE + "\nWHERE x", SOURCE, "SUM(Amount)"),
            (
                "- 类型: `avg`\n- 聚合: `SUM(...)`",
                "- 类型: `avg`\n- 聚合: `SUM(...)`",
                "SUM(Amount)",
            ),
        ):
            meta = _metadata(src, assertion)
            owner = _metric_claim(text=formula)
            if structured:
                owner.sources = [
                    Evidence(
                        anchor=dict(
                            owner.sources[0].anchor,
                            parser_version="v1",
                            section_id="s",
                            start_line=1,
                            end_line=1,
                        ),
                        fingerprint="fp-owner",
                        rules=[
                            dict(
                                rule=owner.statement.model_dump(),
                                fingerprint=semantic_fingerprint(owner.statement),
                                status="MERGED",
                                destination="metric_candidate",
                                physical_evidence=[],
                            )
                        ],
                        mentions=[],
                    )
                ]
            text = f"{src}\n{SINGLE_TABLE}{FIELD_LABELS}"
            plan = _pinned_document_plan({}, [meta, owner], text)
            plan.build()
            assert meta.destination == "review_blocker"
            assert "AGGREGATE_OWNER_UNPROVEN" in meta.diagnostics


def test_replay_rejects_mutated_wrapper_owner_scope_or_formula_group(warehouse, sources):
    formula = "SUM(Amount)"
    wrapper = f"合计 = {formula}"
    text = f"{SOURCE}\n{wrapper}\n{SINGLE_TABLE}{FIELD_LABELS}"
    frozen, user, version = setup_release(warehouse, text, formula)
    with warehouse[2].begin() as db:
        run = _new_run(db, user, "agg-multi", frozen)
        run.phase = "merged"
        add_document(
            db,
            run,
            version,
            formula,
            extra=[("formula", wrapper, "metric_candidate"), ("definition", SOURCE, "rule")],
        )
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        meta = next(row for row in rows if row.rules[0]["rule"]["assertion"] == SOURCE)
        link = meta.rules[0]
        repaired = dict(link["rule"], assertion=FLAT)
        meta.rules = [
            dict(
                link,
                rule=repaired,
                fingerprint=semantic_fingerprint(parse_statement(repaired)),
            )
        ]
        db.flush()
        materialize(db, run, settings=warehouse[0].app.state.settings, user_id=user)
        assert run.proposal_id, run.blocker
        proposal = db.get(DistillationProposal, run.proposal_id)
        check_routes(db, proposal, [run])
        w_row = next(row for row in rows if row.rules[0]["rule"]["assertion"] == wrapper)
        orig_w = w_row.rules
        # Mutating one wrapper's applicable_scope must fail closed in replay.
        bad_scope = dict(orig_w[0]["rule"], applicable_scope="其他范围")
        w_row.rules = [
            dict(
                orig_w[0],
                rule=bad_scope,
                fingerprint=semantic_fingerprint(parse_statement(bad_scope)),
            )
        ]
        with pytest.raises(AppError):
            check_routes(db, proposal, [run])
        # Mutating one wrapper to a different formula (creating 2 formula groups) must fail closed.
        bad_formula = dict(orig_w[0]["rule"], assertion="SUM(EventID)", formula="SUM(EventID)")
        w_row.rules = [
            dict(
                orig_w[0],
                rule=bad_formula,
                fingerprint=semantic_fingerprint(parse_statement(bad_formula)),
            )
        ]
        with pytest.raises(AppError):
            check_routes(db, proposal, [run])
        w_row.rules = orig_w
