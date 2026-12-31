from types import SimpleNamespace

import pytest
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict


def context_source(text, scope="Scope"):
    source = frozen_source(text)
    source["readonly_context"] = {"heading_path": [[1, "# Alpha"]]}
    source["mentions"][0].update(business_domain="Alpha", applicable_scope=scope)
    return source


def claim(source, assertion, alias="u1", **fields):
    rule = dict(
        target="X",
        object="X",
        statement_type="definition",
        assertion=assertion,
        business_domain="未说明",
        applicable_scope="未说明",
    )
    return dict(source_id=source["id"], lines=7, mention_ids=[alias], rule=rule | fields)


@pytest.mark.parametrize(
    ("text", "scope"),
    [
        ("| Scope | ok |", "Scope"),
        ("| Scope | expired items excluded |", "Scope"),
        ("| excluded | Scope |", "Scope"),
        ("| Scope | (unsupported) |", "Scope"),
        ("| Region | excludes cancelled orders |", "Region"),
        ("| 范围 | 不含过期项 |", "范围"),
        ("| 范围 | 不包括其他项 |", "范围"),
        ("| 不含过期项 | 范围 |", "范围"),
        (r"| Scope \\| Y excluded | ok |", "Scope"),
        ("Scope | Notes\n--- | ---\nScope | expired items excluded", "Scope"),
        ("Retail orders qualify. The fee excludes tax.", "Retail"),
    ],
)
def test_adjacent_cells_do_not_veto_projection_or_either_claim(text, scope):
    source = context_source(text, scope)
    index = wire.Stage2EvidenceIndex([source])
    assert index.source_payload(source)["mentions"][0].get("applicable_scope") == scope
    claims = [claim(source, "X includes Y"), claim(source, "X includes Z")]
    batch = verify.materialize_stage2_extract_v3("X", [source], dict(claims=claims))
    assert [c.rule.applicable_scope for c in batch.core_definitions] == [scope, scope]
    assert batch.source_coverage[0].pending_reason is None


@pytest.mark.parametrize(
    ("text", "scope"),
    [
        ("| Scope excluding EU | ok |", "Scope"),
        (r"| Scope \| Y excluded | ok |", "Scope"),
        ("Scope: excludes EU", "Scope"),
        ("| Scope excluded | ok |", "Scope"),
        ("| ok | not Scope |", "Scope"),
        ("不包括海外渠道", "海外渠道"),
        ("| 范围不含过期项 | ok |", "范围"),
        ("| Scope | Scope (excluded) |", "Scope"),
        ("| Scope `a|b` excluded | ok |", "Scope"),
        ("Exclude EU|Scope", "Scope"),
        ("排除甲|范围", "范围"),
        ("范围｜不适用", "范围"),
        ("| `Scope` excludes EU | ok |", "Scope"),
        ("| **范围**不含过期项 | ok |", "范围"),
        ("Scope explicitly excludes EU", "Scope"),
        ("范围明确不含过期项", "范围"),
        ("Scope does not include EU", "Scope"),
        ("Exclude EU|UK\n\nRegion | Revenue\n--- | ---\nUS | 100", "UK"),
    ],
)
def test_local_exclusion_still_vetoes_recovery(text, scope):
    source = context_source(text, scope)
    index = wire.Stage2EvidenceIndex([source])
    assert "applicable_scope" not in index.source_payload(source)["mentions"][0]
    batch = verify.materialize_stage2_extract_v3("X", [source], dict(claims=[claim(source, "X")]))
    assert not batch.core_definitions
    assert batch.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON


@pytest.mark.parametrize("missing_first", [True, False])
def test_valid_sibling_reaches_repair_even_after_two_pass_votes(monkeypatch, missing_first):
    source = context_source("X includes Y")
    key = source["id"]
    index = wire.Stage2EvidenceIndex([source])
    valid = claim(source, "X includes Y", applicable_scope="Beta")
    missing = claim(source, "X includes Z")
    claims = [missing, valid] if missing_first else [valid, missing]
    batch = verify.materialize_stage2_extract_v3("X", [source], dict(claims=claims))
    assert [c.rule.assertion for c in batch.grouped()[key]] == ["X includes Y"]
    coverage = batch.source_coverage[0]
    assert coverage.rule_ids == [batch.core_definitions[0].id]
    assert coverage.pending_reason == wire.UNRESOLVED_CONTEXT_REASON

    roles = ("verifier_1", "verifier_2")
    votes = {role: [SourceAuditVerdict(source_id=key, verdict="PASS")] for role in roles}
    policy = SimpleNamespace(verifiers=[SimpleNamespace(role=r) for r in roles])
    journal = SimpleNamespace(calls=SimpleNamespace(policy=policy))
    monkeypatch.setattr(verify, "_parallel", lambda *args, **kwargs: votes)
    decision = verify._audit(journal, [source], batch, {r: [] for r in roles}, 0, index)
    assert key in decision.repairable_source_ids
    assert key not in decision.accepted_source_ids
    payload = wire.repair_payload(index, [source], batch.subset([key]), decision)
    row = payload["sources"][0]
    assert row["pending"] == wire.UNRESOLVED_CONTEXT_REASON
    assert [item["rule"]["assertion"] for item in row["claims"]] == ["X includes Y"]


def test_retained_formula_keeps_original_physical_evidence_index():
    source = context_source("SUM(x_value)")
    formula = claim(
        source, "X total", statement_type="formula", formula=source["text"], applicable_scope="Beta"
    )
    raw = dict(
        claims=[claim(source, "X"), formula],
        physical_evidence=[dict(claim_index=1, evidence=dict(lines=[7, 7]))],
    )
    batch = verify.materialize_stage2_extract_v3("X", [source], raw)
    assert len(batch.formulas_and_grains) == 1
    assert batch.physical_evidence[0].candidate_id == batch.formulas_and_grains[0].id
    assert batch.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON


def test_incomplete_mention_coverage_stays_pending_without_reassigning_mentions():
    source = context_source("Scope X")
    source["mentions"].append(dict(mention_id="other"))
    raw = dict(claims=[claim(source, "X"), claim(source, "Y", alias="u2")])
    batch = verify.materialize_stage2_extract_v3("X", [source], raw)
    assert not batch.core_definitions
    assert batch.source_coverage[0].rule_ids == []
    assert batch.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON


def test_unframed_table_row_with_table_header_context_isolates_adjacent_cell():
    source = context_source("Retail | expired items excluded", "Retail")
    source["readonly_context"]["table_header"] = "Scope | Notes"
    index = wire.Stage2EvidenceIndex([source])
    assert index.source_payload(source)["mentions"][0].get("applicable_scope") == "Retail"
    claims = [claim(source, "X includes Y"), claim(source, "X includes Z")]
    batch = verify.materialize_stage2_extract_v3("X", [source], dict(claims=claims))
    assert [c.rule.applicable_scope for c in batch.core_definitions] == ["Retail", "Retail"]
    assert batch.source_coverage[0].pending_reason is None


def test_pending_cannot_mask_invalid_sibling_or_conflicting_explicit_pending():
    source = context_source("X")
    valid = claim(source, "X", applicable_scope="Beta")
    with pytest.raises(ValueError, match="目标无效"):
        verify.materialize_stage2_extract_v3(
            "X", [source], dict(claims=[valid, claim(source, "Y", target="Z")])
        )
    with pytest.raises(ValueError, match="INVALID_PENDING"):
        verify.materialize_stage2_extract_v3(
            "X",
            [source],
            dict(
                claims=[valid, claim(source, "Y")],
                pending=[dict(source_id=source["id"], reason="?")],
            ),
        )
