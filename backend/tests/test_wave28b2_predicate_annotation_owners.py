"""Synthetic FACT ownership checks for two-cell predicate rows."""

from dataclasses import replace

import pytest
from test_wave19d_stage2_decision import rule
from test_wave22b_grounding_binding import item
from test_wave27b_binding_and_grounding import bind

from semantica_agent.modules.distillation.semantic_decision import evaluate_sources
from semantica_agent.modules.distillation.semantic_verify import BatchSemanticExtractV2
from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory
from semantica_agent.semantic_audit.grounding import structured_defects
from semantica_agent.semantic_audit.wire import EvidenceIndex, ResolvedEvidence

EXAMPLE = "时间筛选(值仅示例)"
CALL = "fn_x('<time>', '%Y-%m-%d %H:%M:%S')"
PRED = "col_a = 'VAL_A'"
NOTE = "默认筛选(≥90%固定)"
ROW = f"| {PRED} | {NOTE} |"
FILTER = Claim("filter", ROW, (PRED, "≥90%固定"), target="指标甲", scope="标题甲")
DEFINITION = Claim("definition", ROW, target="指标甲", scope="标题甲")


def time_filter(op):
    predicate = f"col_t {op} {CALL}"
    row = f"| {predicate} | {EXAMPLE} |"
    return Claim("filter", row, (predicate,), target="指标甲", scope="主题：指标甲")


@pytest.mark.parametrize(
    "op,bound,role",
    [
        ("<=", "上界", "取值"),
        ("<", "上限", "筛选"),
        ("<=", "截止", "参数"),
        ("<", "不晚于", "示例"),
        (">=", "下界", "取值"),
        (">", "下限", "筛选"),
        (">=", "起始", "参数"),
        (">", "不早于", "示例"),
    ],
)
@pytest.mark.parametrize("literal", [EXAMPLE, "值仅示例"])
def test_bound_owner_follows_the_source_comparison(op, bound, role, literal):
    claim = time_filter(op)
    owner = f"指标甲时间{bound}的{role}说明"
    obligation = item(claim.assertion, "FACT", literal, owner)
    assert not bind(obligation, claim)
    opposite = time_filter(op.translate(str.maketrans("<>", "><")))
    assert bind(item(opposite.assertion, "FACT", literal, owner), opposite)


@pytest.mark.parametrize(
    "owner",
    [
        "指标乙时间上界的取值说明",
        "指标甲与指标乙时间上界的取值说明",
        "指标甲指标乙时间上界的取值说明",
        "指标甲时间下界的取值说明",
        "指标甲的时间下界的取值说明",
        "指标甲时间下界取值说明",
        "指标甲时间下界时间上界的取值说明",
        "指标甲时间上界的筛选说明与指标甲",
        "指标甲时间上界的规则说明",
        "指标甲col_b上界的取值说明",
        "指标甲时间上界的取值说明及指标乙",
    ],
)
def test_bound_owner_rejects_other_subjects_fields_and_roles(owner):
    claim = time_filter("<=")
    assert bind(item(claim.assertion, "FACT", EXAMPLE, owner), claim)


@pytest.mark.parametrize(
    "predicate,facet",
    [
        ("开始时间 <= 1", "结束时间"),
        ("数量 <= 1", "结束时间"),
        ("col_t <= col_b", "时间"),
        ("col_t <= col_b", "结束时间"),
        ("col_t <= 1", "日期"),
    ],
)
def test_named_bound_requires_matching_field_and_bound_value(predicate, facet):
    row = f"| {predicate} | {EXAMPLE} |"
    claim = Claim("filter", row, (predicate, EXAMPLE), target="指标甲")
    obligation = item(row, "FACT", EXAMPLE, f"指标甲{facet}上界的取值说明")
    assert [d.code for d in bind(obligation, claim)] == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize("predicate,facet", [("开始时间 <= 1", "开始时间"), ("col_t <= ?", "时间")])
def test_matching_field_and_bound_value_are_supported(predicate, facet):
    row = f"| {predicate} | {EXAMPLE} |"
    claim = Claim("filter", row, (predicate, EXAMPLE), target="指标甲")
    assert not bind(item(row, "FACT", EXAMPLE, f"指标甲{facet}上界的取值说明"), claim)


@pytest.mark.parametrize("owner", ["针对指标甲的时间下界的取值说明", "时间下界说明指标甲"])
def test_alternative_owner_order_cannot_reverse_direction(owner):
    claim = time_filter("<=")
    assert bind(item(claim.assertion, "FACT", EXAMPLE, owner), claim)


@pytest.mark.parametrize(
    "owner", ["指标甲的时间上界说明", "指标甲时间上界说明", "指标甲的时间上界"]
)
def test_short_bound_descriptions_require_unique_ownership(owner):
    claim = time_filter("<=")
    obligation = item(claim.assertion, "FACT", EXAMPLE, owner)
    assert not bind(obligation, claim)
    assert bind(obligation, claim, related=(claim, replace(claim, target="指标乙")))


@pytest.mark.parametrize("bound", ["下界", "上界"])
def test_bound_owner_cannot_be_inherited_without_target(bound):
    claim = time_filter("<=")
    unowned = replace(claim, target="", scope="", conditions=(*claim.conditions, EXAMPLE))
    assert bind(item(claim.assertion, "FACT", EXAMPLE, f"指标甲时间{bound}"), unowned)


def test_qualified_owner_cannot_move_to_another_predicate_or_context():
    claim = time_filter("<=")
    obligation = item(claim.assertion, "FACT", "值仅示例", "指标甲时间上界的取值说明")
    for old, new in [
        ("col_t", "col_b"),
        ("<=", "<"),
        ("值仅示例", "值固定"),
        ("<time>", "<other>"),
    ]:
        bad = replace(
            claim,
            assertion=claim.assertion.replace(old, new),
            conditions=(claim.conditions[0].replace(old, new),),
        )
        assert bind(obligation, bad)
    for bad in (
        replace(claim, target=""),
        replace(claim, scope="主题：指标乙"),
        replace(claim, interval=("2025-01-01", None)),
        replace(claim, conditions=(claim.conditions[0], "值固定")),
    ):
        assert bind(obligation, bad)
    for peer in (
        replace(claim, target="指标乙"),
        replace(claim, scope="标题乙"),
        replace(claim, interval=(None, "2025-01-01")),
    ):
        assert bind(obligation, claim, related=(claim, peer))
    assert bind(obligation.model_copy(update={"polarity": "EXCLUDED"}), claim)


@pytest.mark.parametrize("predicate", ["col_t = 1", "col_t <= 1 AND col_b < 2", "1 < col_t"])
def test_bound_requires_one_direct_field_comparison(predicate):
    row = f"| {predicate} | {EXAMPLE} |"
    claim = Claim("filter", row, (predicate, EXAMPLE), target="指标甲")
    assert bind(item(row, "FACT", EXAMPLE, "指标甲时间上界的取值说明"), claim)


def pair_defects(definition, witness, text=ROW, extra=""):
    return structured_defects(
        text,
        witness.text + "\n" + definition.text + extra,
        raw_source=ROW,
        claims=[witness, definition],
        allow_subset=True,
    )


@pytest.mark.parametrize("literal", [NOTE, "≥90%固定"])
@pytest.mark.parametrize("assertion", [ROW, NOTE])
def test_definition_retains_the_default_with_one_local_filter(literal, assertion):
    definition = replace(DEFINITION, assertion=assertion)
    obligation = item(ROW, "FACT", literal)
    assert not bind(obligation, definition, related=(definition, FILTER))
    assert not pair_defects(definition, FILTER, literal)
    assert pair_defects(definition, FILTER, literal, "\n必须筛选")
    assert not structured_defects(
        ROW,
        definition.text + "\n" + FILTER.text,
        raw_source=ROW,
        claims=[definition, FILTER],
        allow_subset=True,
    )


@pytest.mark.parametrize(
    "changes",
    [
        dict(target="指标乙"),
        dict(scope="标题乙"),
        dict(interval=("2025-01-01", None)),
        dict(interval=(None, "2025-01-01")),
        dict(exceptions=(PRED,)),
        dict(filters=(PRED,)),
        dict(conditions=("col_b = 'VAL_A'",)),
        dict(formula=PRED),
        dict(unit="项甲"),
    ],
)
def test_neither_claim_can_change_context_or_escalate_the_default(changes):
    obligation = item(ROW, "FACT", NOTE)
    assert bind(obligation, replace(DEFINITION, **changes), related=(FILTER,))
    assert pair_defects(replace(DEFINITION, **changes), FILTER)
    assert pair_defects(DEFINITION, replace(FILTER, **changes))
    assert bind(obligation, DEFINITION, related=(replace(FILTER, **changes),))


@pytest.mark.parametrize(
    "old,new",
    [
        ("VAL_A", "VAL_B"),
        ("col_a", "col_b"),
        ("=", "!="),
        ("90%", "80%"),
        ("≥", "≤"),
        ("默认", "必须"),
        ("默认", "非默认"),
        ("默认", ""),
        ("固定", "不固定"),
    ],
)
def test_both_copies_must_preserve_predicate_frequency_and_role(old, new):
    obligation = item(ROW, "FACT", "≥90%固定")
    changed = ROW.replace(old, new)
    assert bind(obligation, replace(DEFINITION, assertion=changed), related=(FILTER,))
    bad = replace(
        FILTER, assertion=changed, conditions=tuple(c.replace(old, new) for c in FILTER.conditions)
    )
    assert bind(obligation, DEFINITION, related=(bad,))
    assert pair_defects(DEFINITION, bad)
    assert pair_defects(replace(DEFINITION, assertion=changed), FILTER)


@pytest.mark.parametrize("filter_line", [1, 2])
def test_identical_rows_require_the_same_resolved_anchor(filter_line):
    def record(key, claim):
        return dict(
            id=key,
            source_id="s",
            quote=ROW,
            mention_ids=[key],
            rule=rule(
                ROW,
                claim.statement_type,
                target=claim.target,
                object=claim.target,
                applicable_scope=claim.scope,
                conditions=list(claim.conditions),
                exceptions=[],
            ),
        )

    batch = BatchSemanticExtractV2(
        core_definitions=[record("d", DEFINITION)],
        filters_and_exclusions=[record("f", FILTER)],
        formulas_and_grains=[],
        exceptions_and_boundaries=[],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
        source_coverage=[dict(source_id="s", rule_ids=["d", "f"])],
    )
    inventory = SourceObligationInventory(
        source_id="s",
        obligations=[
            item(ROW, "FACT", literal).model_copy(update={"id": key})
            for key, literal in [("d", NOTE), ("f", "≥90%固定")]
        ],
    )
    vote = SourceAuditVerdict(
        source_id="s",
        verdict="PASS",
        dispositions=[
            dict(obligation_id=key, disposition="COVERED", claim_ids=[key]) for key in ("d", "f")
        ],
    )
    index = EvidenceIndex(())
    for key, line in [("d", 1), ("f", filter_line)]:
        index.obligation_evidence["a", "s", key] = ResolvedEvidence(
            "s", "", line, line, None, None, ROW
        )
    result, _ = evaluate_sources(
        [dict(id="s", text=ROW + "\n" + ROW)],
        batch,
        {"a": [inventory]},
        {"a": [vote]},
        ["a"],
        index,
        [],
    )
    defects = [d.code for d in result.defects_by_source["s"] if d.claim_id == "d"]
    assert defects == ([] if filter_line == 1 else ["FORMULA_OR_UNIT_DRIFT"])


def test_annotation_cannot_move_to_a_different_source_row():
    definition = replace(DEFINITION, assertion=NOTE)
    for other in (ROW.replace("col_a", "col_b"), ROW.replace("VAL_A", "VAL_B")):
        assert bind(item(other, "FACT", NOTE), definition, related=(definition, FILTER))
    assert bind(item(ROW, "FACT", "≥80%固定"), definition, related=(FILTER,))


@pytest.mark.parametrize("predicate", ["col_t + 1", "col_t", "col_t <="])
def test_invalid_predicate_cannot_fall_back_to_generic_fact(predicate):
    row = f"| {predicate} | {EXAMPLE} |"
    claim = Claim("filter", row, (predicate,), target="指标甲")
    obligation = item(row, "FACT", "值仅示例", "指标乙时间下界的取值说明")
    assert [d.code for d in bind(obligation, claim)] == ["FORMULA_OR_UNIT_DRIFT"]
    assert structured_defects("值仅示例", claim.text, raw_source=row, claims=[claim])


def test_extra_cell_cannot_bypass_filter_witness():
    row = ROW.replace(" | 默认", " | 甲 | 默认")
    definition = replace(DEFINITION, assertion=row)
    witness = replace(FILTER, assertion=row)
    for literal in (NOTE, "≥90%", row):
        defects = bind(item(row, "FACT", literal), definition)
        assert [d.code for d in defects] == ["FORMULA_OR_UNIT_DRIFT"]
    assert structured_defects(
        row,
        witness.text + "\n" + definition.text,
        raw_source=row,
        claims=[witness, definition],
        allow_subset=True,
    )


def test_partial_frequency_requires_a_filter_witness():
    obligation = item(ROW, "FACT", "≥90%")
    assert [d.code for d in bind(obligation, DEFINITION)] == ["FORMULA_OR_UNIT_DRIFT"]
    assert not bind(obligation, DEFINITION, related=(DEFINITION, FILTER))
    assert not pair_defects(DEFINITION, FILTER, "≥90%")


@pytest.mark.parametrize("object_name", [PRED, "指标甲"])
def test_definition_can_name_its_exact_predicate_or_target(object_name):
    definition = replace(DEFINITION, object_name=object_name)
    assert not bind(item(ROW, "FACT", NOTE), definition, related=(definition, FILTER))
    assert not pair_defects(definition, FILTER)


@pytest.mark.parametrize("side", ["definition", "filter"])
def test_competing_object_cannot_share_a_predicate(side):
    definition, witness = (
        replace(c, object_name="指标乙") if c.statement_type == side else c
        for c in (DEFINITION, FILTER)
    )
    assert bind(item(ROW, "FACT", NOTE), definition, related=(definition, witness))
    assert pair_defects(definition, witness)


def test_bound_claim_and_peer_cannot_name_a_competing_object():
    claim = time_filter("<=")
    other = replace(claim, object_name="指标乙")
    obligation = item(claim.assertion, "FACT", EXAMPLE, "指标甲时间上界的取值说明")
    assert bind(obligation, other)
    assert bind(obligation, claim, related=(claim, other))
    assert structured_defects(EXAMPLE, other.text, raw_source=claim.assertion, claims=[other])


@pytest.mark.parametrize("scope", ["强制筛选", "必选", "必填筛选", "必须", "排除", "非默认"])
def test_matching_scopes_cannot_override_default_role(scope):
    definition = replace(DEFINITION, scope=scope)
    witness = replace(FILTER, scope=scope)
    assert bind(item(ROW, "FACT", NOTE), definition, related=(definition, witness))
    assert pair_defects(definition, witness)


@pytest.mark.parametrize("owner", ["指标甲的必须筛选说明", "指标甲的非默认筛选说明"])
def test_attribution_cannot_invert_default_role(owner):
    assert bind(item(ROW, "FACT", NOTE, owner), DEFINITION, related=(DEFINITION, FILTER))


def test_no_missing_ambiguous_or_unrelated_witness():
    obligation = item(ROW, "FACT", NOTE)
    for related in (
        (),
        (DEFINITION,),
        (FILTER, FILTER),
        (FILTER, replace(FILTER, target="指标乙")),
        (replace(FILTER, assertion=ROW + "\n" + ROW),),
    ):
        assert bind(obligation, DEFINITION, related=related)
    for owner in ("指标乙", "指标甲与指标乙"):
        assert bind(item(ROW, "FACT", NOTE, owner), DEFINITION, related=(FILTER,))
    assert bind(item(ROW, "FACT", NOTE, polarity="EXCLUDED"), DEFINITION, related=(FILTER,))
    assert bind(item(ROW, "CLASSIFICATION", NOTE), DEFINITION, related=(FILTER,))
    assert bind(obligation, replace(DEFINITION, assertion="≥90%固定"), related=(FILTER,))


def test_specific_note_time_field_rejects_conflicting_bound_prefix():
    row = "| col_t <= ? | 开始时间筛选(值仅示例) |"
    claim = Claim("filter", row, ("col_t <= ?", "开始时间筛选(值仅示例)"), target="指标甲")
    assert bind(item(row, "FACT", "值仅示例", "指标甲结束时间上界的取值说明"), claim)
    assert not bind(item(row, "FACT", "值仅示例", "指标甲开始时间上界的取值说明"), claim)


@pytest.mark.parametrize("target", ["截止时间", "起始时间"])
def test_direction_word_inside_exact_target_name_is_not_treated_as_bound_facet(target):
    claim = replace(time_filter("<="), target=target, scope=f"主题：{target}")
    assert not bind(item(claim.assertion, "FACT", EXAMPLE, target), claim)
    assert not bind(item(claim.assertion, "FACT", EXAMPLE, f"{target}的取值说明"), claim)
