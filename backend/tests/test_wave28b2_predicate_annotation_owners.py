"""Synthetic ownership checks for two-cell predicate rows."""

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


@pytest.mark.parametrize(
    "target,name,valid",
    [
        ("指标甲", "col_t", True),
        ("指标甲", "col_b", False),
        ("指标甲", "指标乙", False),
        ("", "col_t", False),
    ],
)
def test_filter_object_requires_its_target_and_exact_column(target, name, valid):
    claim = replace(time_filter("<="), target=target, object_name=name, scope="")
    obligation = item(claim.assertion, "FACT", EXAMPLE, "指标甲时间上界说明")
    assert bool(bind(obligation, claim)) is not valid
    defects = structured_defects(EXAMPLE, claim.text, raw_source=claim.assertion, claims=[claim])
    assert bool(defects) is not valid


def test_only_filter_can_name_the_predicate_column_in_a_pair():
    witness = replace(FILTER, object_name="col_a")
    obligation = item(ROW, "FACT", NOTE)
    assert not bind(obligation, DEFINITION, related=(witness,))
    assert not pair_defects(DEFINITION, witness)
    definition = replace(DEFINITION, object_name="col_a")
    assert bind(obligation, definition, related=(witness,))
    assert pair_defects(definition, witness)


@pytest.mark.parametrize(
    "owner",
    [
        "指标甲口径变体的 col_t 筛选上界的时间值",
        "指标甲上界筛选的时间值",
        "指标甲上界过滤所使用的时间参数值",
        "指标甲上界筛选的取值",
        "指标甲上界筛选的参数值",
        "指标甲上界筛选的示例值",
        "指标甲上界筛选的时间说明",
        "指标甲上界筛选的值",
        "指标甲上界筛选所展示的值",
        "指标甲上界过滤给出的说明",
        "指标甲上界筛选所列出的时间参数值",
        "指标甲上界过滤引用的取值说明",
        "指标甲上界筛选所展示的筛选值",
        "指标甲时间筛选的上界参数值",
        "指标甲时间筛选的上界取值",
        "指标甲的时间筛选上界取值",
        "指标甲的 col_t 上界筛选值",
        "指标甲的 col_t 上限取值",
        "指标甲的 col_t 时间筛选上界取值",
        "指标甲的 col_t 时间上界取值",
        "指标甲时间上界的筛选值",
        "指标甲的完成时间上界取值",
        "指标甲的完成时间筛选上界取值",
        "指标甲指标变体的过滤上界的取值",
    ],
)
@pytest.mark.parametrize("op,direction", [("<=", "上"), (">=", "下")])
def test_qualified_bound_requires_matching_direction(owner, op, direction):
    claim = time_filter(op)
    for word in ("上", "下"):
        obligation = item(claim.assertion, "FACT", "值仅示例", owner.replace("上", word))
        assert bool(bind(obligation, claim)) == (word != direction)


@pytest.mark.parametrize("op,bound,opposite", [("<=", "上界", "下界"), (">=", "下界", "上界")])
def test_presented_bound_requires_matching_column_direction_and_peers(op, bound, opposite):
    claim = replace(time_filter(op), object_name="col_t")
    owner = f"指标甲口径变体的 col_t {bound}筛选所展示的时间值"
    obligation = item(claim.assertion, "FACT", EXAMPLE, owner)
    assert not bind(obligation, claim)
    for wrong in (owner.replace(bound, opposite), owner.replace("col_t", "col_b")):
        assert bind(item(claim.assertion, "FACT", EXAMPLE, wrong), claim)
    assert bind(obligation, replace(claim, object_name="col_b"))
    assert bind(obligation, claim, related=(claim, replace(claim, target="指标乙")))


@pytest.mark.parametrize(
    "note,role,valid",
    [
        ("日期筛选(时间仅示例)", "筛选的日期值", True),
        ("日期筛选(时间仅示例)", "筛选的时间值", False),
        ("日期筛选(时间仅示例)", "筛选所展示的时间值", False),
        ("日期筛选（时间仅示例）", "过滤所使用的时间参数值", False),
        ("业务筛选(值仅示例)", "筛选的时间值", False),
        (EXAMPLE, "筛选的日期值", False),
    ],
)
def test_presented_bound_category_uses_only_the_heading(note, role, valid):
    row = f"| col_t <= 1 | {note} |"
    claim = Claim("filter", row, ("col_t <= 1",), target="指标甲")
    obligation = item(row, "FACT", note, f"指标甲上界{role}")
    assert bool(bind(obligation, claim)) is not valid


@pytest.mark.parametrize(
    "role",
    [
        "筛选所强制的时间值", "筛选所要求的时间值", "筛选必须的时间值", "过滤禁止的时间值",
        "筛选应当展示的时间值", "过滤一律使用的时间值", "筛选的非默认时间值",
        "筛选的规则说明", "筛选的时间规则值", "筛选的取值值", "筛选的筛选值", "过滤的过滤值",
        "筛选的", "筛选的的时间值", "筛选所展示时间值", "筛选时间值", "的说明",
    ],
)
def test_presented_bound_rejects_non_neutral_or_malformed_roles(role):
    claim = time_filter("<=")
    assert bind(item(claim.assertion, "FACT", EXAMPLE, f"指标甲上界{role}"), claim)


@pytest.mark.parametrize(
    "owner",
    [
        "指标甲务必按时间上界筛选所展示的时间值",
        "指标甲请勿使用时间上界筛选所展示的时间值",
        "指标甲切勿使用时间上界筛选所展示的时间值",
        "指标甲必须按时间上界筛选所展示的时间值",
        "指标甲不得使用时间上界筛选所展示的时间值",
        "指标甲严禁按时间上界筛选所展示的时间值",
        "指标甲应按时间上界筛选所展示的时间值",
        "指标甲须使用时间上界筛选所展示的时间值",
        "指标甲 col_t 请勿使用时间上界筛选所展示的时间值",
    ],
)
def test_presented_bound_rejects_directive_field_prefixes(owner):
    claim = time_filter("<=")
    for kind, polarity in (("FACT", "REQUIRED"), ("CONDITION", "NEUTRAL")):
        assert bind(item(claim.assertion, kind, EXAMPLE, owner, polarity), claim)


@pytest.mark.parametrize("role", ["筛选的时间值", "筛选所展示的时间值", "过滤所使用的时间参数值"])
def test_presented_bound_condition_cannot_impose_a_constraint(role):
    claim = time_filter("<=")
    owner = f"指标甲上界{role}"
    assert not bind(item(claim.assertion, "CONDITION", EXAMPLE, owner, "NEUTRAL"), claim)
    for polarity in ("REQUIRED", "EXCLUDED"):
        assert bind(item(claim.assertion, "CONDITION", EXAMPLE, owner, polarity), claim)


@pytest.mark.parametrize(
    "facet",
    [
        "col_b 上界筛选值",
        "col_t2 上界取值",
        "col_t col_b 上界取值",
        "时间筛选筛选上界",
        "的筛选上界",
        "col_t 上界取值值",
        "col_t 上界的日期值",
    ],
)
def test_bound_rejects_invalid_field_or_role(facet):
    claim = time_filter("<=")
    assert bind(item(claim.assertion, "FACT", EXAMPLE, f"指标甲的 {facet}"), claim)


@pytest.mark.parametrize(
    "predicate,head,facet,valid",
    [
        ("col_t <= 1", "业务筛选", "筛选上界的时间值", False),
        ("col_t <= ?", "开始时间筛选", "结束时间上界取值", False),
        ("col_t <= ?", "开始时间筛选", "开始时间上界取值", True),
        ("col_t <= ?", "开始时间筛选", "时间上界取值", True),
        ("col_t = ?", "开始时间筛选", "结束时间筛选", False),
        ("col_t = ?", "开始时间筛选", "开始时间筛选说明", True),
        ("col_t = ?", "开始时间筛选", "日期筛选", False),
    ],
)
def test_column_qualifier_must_agree_with_note(predicate, head, facet, valid):
    row = f"| {predicate} | {head}(值仅示例) |"
    claim = Claim("filter", row, (predicate,), target="指标甲")
    obligation = item(row, "FACT", "值仅示例", f"指标甲的 col_t {facet}")
    assert bool(bind(obligation, claim)) is not valid


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
@pytest.mark.parametrize("outer_pipes", [True, False])
@pytest.mark.parametrize(
    "claim,literal,owner",
    [
        (time_filter("<="), EXAMPLE, "指标甲口径变体的 col_t 筛选上界的时间值"),
        (time_filter("<="), "值仅示例", "指标甲时间筛选的上界取值"),
        (replace(FILTER, conditions=(PRED,)), "≥90%固定", "指标甲的 col_a 默认筛选"),
    ],
)
def test_neutral_annotation_preserves_both_cells(kind, outer_pipes, claim, literal, owner):
    row = claim.assertion
    if not outer_pipes:
        claim = replace(claim, assertion=row.strip("| "))
    obligation = item(row, kind, literal, owner, "NEUTRAL")
    assert not bind(obligation, claim)
    assert bind(obligation, replace(claim, assertion=claim.assertion.replace(literal, "值乙")))
    if literal == "≥90%固定":
        for changed in ("≥80%固定", "≤90%固定"):
            bad = replace(claim, assertion=claim.assertion.replace(literal, changed))
            assert bind(obligation, bad)


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
def test_neutral_annotation_rejects_malformed_predicate_and_definition(kind):
    row = f"| col_t <= | {EXAMPLE} |"
    claim = Claim("filter", row, ("col_t <=",), target="指标甲")
    obligation = item(row, kind, "值仅示例", polarity="NEUTRAL")
    assert [d.code for d in bind(obligation, claim)] == ["FORMULA_OR_UNIT_DRIFT"]
    assert bind(item(ROW, kind, NOTE, polarity="NEUTRAL"), DEFINITION, related=(FILTER,))


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
@pytest.mark.parametrize("polarity", ["REQUIRED", "EXCLUDED"])
def test_bound_annotation_cannot_impose_a_constraint(kind, polarity):
    claim = time_filter("<=")
    assert bind(item(claim.assertion, kind, "值仅示例", "指标甲的 col_t 上界取值", polarity), claim)


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
@pytest.mark.parametrize("outer_pipes", [True, False])
@pytest.mark.parametrize("formula", ["", CALL])
@pytest.mark.parametrize("owner", ["指标甲", "指标甲的 col_t 筛选", "指标甲的时间筛选上界取值"])
def test_optional_annotation_binds_as_one_row_without_bullet_inventory(
    kind, outer_pipes, formula, owner
):
    source = time_filter("<=")
    row = source.assertion
    claim = replace(
        source, assertion=row if outer_pipes else row.strip("| "), formula=formula,
        conditions=(*source.conditions, "值仅示例"),
    )
    obligation = item(row, kind, "值仅示例", owner, "OPTIONAL")
    assert not bind(obligation, claim)
    assert bind(obligation, claim, related=(claim, replace(claim, target="指标乙")))


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
def test_optional_annotation_rejects_wrong_owner_and_unclosed_note(kind):
    claim = time_filter("<=")
    for owner in ("指标甲的 col_b 筛选", "指标甲的时间筛选下界取值"):
        assert bind(item(claim.assertion, kind, EXAMPLE, owner, "OPTIONAL"), claim)
    row = claim.assertion.replace(EXAMPLE, EXAMPLE[:-1])
    malformed = replace(claim, assertion=row, conditions=(*claim.conditions, EXAMPLE[:-1]))
    assert bind(item(row, kind, "值仅示例", polarity="OPTIONAL"), malformed)


@pytest.mark.parametrize(
    "kind,polarity",
    [("CONDITION", "OPTIONAL"), ("SCOPE", "OPTIONAL"), ("FACT", "OPTIONAL"),
     ("CLASSIFICATION", "NEUTRAL")],
)
def test_definition_rejects_optional_or_classification_even_with_witness(kind, polarity):
    obligation = item(ROW, kind, NOTE, polarity=polarity)
    assert bind(obligation, DEFINITION)
    assert bind(obligation, DEFINITION, related=(FILTER,))


@pytest.mark.parametrize("op,bound", [("<=", "上界"), (">=", "下界")])
@pytest.mark.parametrize("polarity", ["NEUTRAL", "OPTIONAL"])
def test_classification_requires_matching_filter_bound(op, bound, polarity):
    claim = time_filter(op)
    owner = f"指标甲的时间筛选{bound}取值"
    obligation = item(claim.assertion, "CLASSIFICATION", EXAMPLE, owner, polarity)
    assert not bind(obligation, claim)
    opposite = time_filter(">=" if op == "<=" else "<=")
    assert bind(item(opposite.assertion, "CLASSIFICATION", EXAMPLE, owner, polarity), opposite)
    assert bind(
        item(claim.assertion, "CLASSIFICATION", EXAMPLE, f"指标甲的 col_b {bound}", polarity),
        claim,
    )
    for forbidden in ("REQUIRED", "EXCLUDED"):
        assert bind(item(claim.assertion, "CLASSIFICATION", EXAMPLE, owner, forbidden), claim)
    assert bind(obligation, replace(claim, statement_type="definition"), related=(claim,))


@pytest.mark.parametrize(
    "head,role,valid",
    [
        ("时间筛选", "值", True),
        ("时间筛选", "的值", True),
        ("时间筛选", "的时间参数值", True),
        ("日期筛选", "的日期筛选值", True),
        ("业务筛选", "的时间参数值", False),
        ("时间筛选", "的日期筛选值", False),
        ("时间筛选", "的时间规则值", False),
        ("时间筛选", "的取值值", False),
    ],
)
def test_bound_value_role_requires_matching_category(head, role, valid):
    row = f"| col_t <= 1 | {head}(值仅示例) |"
    claim = Claim("filter", row, ("col_t <= 1",), target="指标甲")
    obligation = item(row, "FACT", "值仅示例", f"指标甲的上界{role}")
    assert bool(bind(obligation, claim)) is not valid


@pytest.mark.parametrize(
    "head,facet,valid",
    [
        ("业务筛选", "业务筛选约束", True),
        ("时间筛选", "时间筛选值", True),
        ("时间筛选", "筛选值", True),
        ("时间筛选", "时间筛选约束", True),
        ("业务筛选", "约束", False),
        ("业务筛选", "值", False),
        ("业务筛选", "必须筛选约束", False),
        ("业务筛选", "强制筛选约束", False),
        ("业务筛选", "强制约束", False),
        ("业务筛选", "禁止筛选", False),
        ("业务筛选", "规则说明", False),
        ("业务筛选", "列乙筛选", False),
        ("日期筛选", "时间筛选约束", False),
    ],
)
def test_neutral_value_and_constraint_require_a_heading(head, facet, valid):
    row = f"| {PRED} | {head}(值仅示例) |"
    claim = Claim("filter", row, (PRED,), target="指标甲")
    obligation = item(row, "CONDITION", "值仅示例", f"指标甲的{facet}", "NEUTRAL")
    assert bool(bind(obligation, claim)) is not valid


def test_column_annotation_requires_a_consistent_owner_and_role():
    row = f"| {PRED} | 业务筛选(不固定) |"
    claim = Claim("filter", row.strip("| "), (PRED,), target="指标甲", object_name="col_a")
    owner = "指标甲的 col_a 业务筛选"
    obligation = item(row, "CONDITION", "不固定", owner, "NEUTRAL")
    assert not bind(obligation, claim, related=(claim,))
    for peer in (
        replace(claim, target="指标乙", object_name=""),
        replace(claim, target=""),
        replace(claim, object_name="col_b"),
        replace(claim, scope="标题乙"),
        replace(claim, interval=(None, "2025-01-01")),
    ):
        assert bind(obligation, claim, related=(claim, peer))
    for facet in ("col_b 业务筛选", "col_a 规则说明", "col_a 必须筛选", "col_a 与指标乙筛选"):
        assert bind(item(row, "CONDITION", "不固定", f"指标甲的 {facet}", "NEUTRAL"), claim)
    for polarity in ("EXCLUDED", "REQUIRED"):
        assert bind(item(row, "CONDITION", "不固定", owner, polarity), claim)
    for kind in ("FACT", "CLASSIFICATION"):
        assert not bind(item(row, kind, "不固定", owner), claim)
        assert bind(item(row, kind, "不固定", owner, "EXCLUDED"), claim)


@pytest.mark.parametrize(
    "predicate,valid",
    [
        ("(NOT (col_a = 'VAL_A'))", True),
        ("col_a = col_b", False),
        ("fn_x(col_a) = 1", False),
        ("col_a = 1 AND col_a = 2", False),
    ],
)
def test_column_owner_requires_one_direct_predicate(predicate, valid):
    row = f"| {predicate} | {NOTE} |"
    claim = Claim("filter", row, (predicate,), target="指标甲", object_name="col_a")
    assert bool(bind(item(row, "FACT", NOTE), claim)) is not valid
    qualified = item(row, "FACT", NOTE, "指标甲口径变体的 col_a")
    assert bool(bind(qualified, replace(claim, object_name=""))) is not valid


@pytest.mark.parametrize(
    "predicate,column,valid",
    [
        ("a.col_a = b.col_a", "col_a", False),
        ("a.col_a = 1", "col_a", False),
        ("a.col_a = 1", "a.col_a", True),
        ("col_t <= col_t", "col_t", False),
    ],
)
def test_column_identity_includes_qualifiers_and_counts_occurrences(predicate, column, valid):
    row = f"| {predicate} | {NOTE} |"
    claim = Claim("filter", row, (predicate,), target="指标甲", object_name=column)
    assert bool(bind(item(row, "FACT", NOTE), claim)) is not valid
    owner = f"指标甲的 {column} 默认筛选"
    assert bool(bind(item(row, "FACT", NOTE, owner), replace(claim, object_name=""))) is not valid


@pytest.mark.parametrize(
    "predicate,column,valid",
    [
        ("col_t <= fn_x(col_b)", "col_t", False),
        ("a.col_a <= 1", "col_a", False),
        ("a.col_a <= 1", "a.col_a", True),
    ],
)
def test_bound_requires_one_complete_column_identity(predicate, column, valid):
    row = f"| {predicate} | {EXAMPLE} |"
    claim = Claim("filter", row, (predicate,), target="指标甲")
    owner = f"指标甲的 {column} 上界取值"
    assert bool(bind(item(row, "FACT", EXAMPLE, owner), claim)) is not valid


def test_annotation_rejects_double_outer_pipes():
    claim = replace(FILTER, assertion=f"|{ROW}|", conditions=(PRED,))
    assert bind(item(ROW, "FACT", NOTE), claim)


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
@pytest.mark.parametrize(
    "changes",
    [
        dict(target="指标乙"),
        dict(object_name="col_b"),
        dict(scope="标题乙"),
        dict(scope="强制筛选"),
        dict(target="", object_name=""),
        dict(conditions=("col_b = 1",)),
        dict(statement_type="definition", conditions=("col_b = 1",)),
        dict(statement_type="formula", formula="fn_x(2)"),
        dict(exceptions=(PRED,)),
        dict(assertion=ROW.replace("col_a", "col_b")),
    ],
)
def test_plain_owner_requires_consistent_peers(kind, changes):
    obligation = item(ROW, kind, NOTE, "指标甲", "NEUTRAL")
    assert not bind(obligation, FILTER, related=(FILTER, DEFINITION))
    assert bind(obligation, FILTER, related=(FILTER, replace(FILTER, **changes)))


def test_targetless_inheritance_requires_an_unqualified_owner_and_consistent_peers():
    claim = replace(FILTER, target="", scope="")
    obligation = item(ROW, "FACT", NOTE)
    assert not bind(obligation, claim, related=(claim,))
    for owner in ("指标甲与指标乙", "指标甲应当筛选", "指标甲 col_a", "指标甲指标乙"):
        assert bind(item(ROW, "FACT", NOTE, owner), claim)
    for peer in (FILTER, replace(claim, conditions=("col_b = 1",)), replace(claim, scope="标题乙")):
        assert bind(obligation, claim, related=(claim, peer))


@pytest.mark.parametrize(
    "facet", ["应当筛选", "一律筛选", "禁止筛选", "必须筛选", "非默认筛选", "规则说明"]
)
def test_column_role_cannot_add_modality(facet):
    row = f"| {PRED} | 可选筛选(值仅示例) |"
    claim = Claim("filter", row, (PRED,), target="指标甲")
    assert bind(item(row, "FACT", "值仅示例", f"指标甲的 col_a {facet}"), claim)


@pytest.mark.parametrize("facet", ["可选筛选", "可选筛选说明"])
def test_column_role_can_repeat_the_note_heading(facet):
    row = f"| {PRED} | 可选筛选(值仅示例) |"
    claim = Claim("filter", row, (PRED,), target="指标甲")
    assert not bind(item(row, "FACT", "值仅示例", f"指标甲的 col_a {facet}"), claim)


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
@pytest.mark.parametrize("statement", ["filter", "definition"])
@pytest.mark.parametrize("owner", [None, "指标甲", "指标甲的 col_a"])
@pytest.mark.parametrize(
    "note,polarity", [("可选筛选(值仅示例)", "REQUIRED"), ("默认筛选(不固定)", "EXCLUDED")]
)
def test_descriptive_annotation_cannot_impose_polarity(kind, statement, owner, note, polarity):
    row = f"| {PRED} | {note} |"
    claim = Claim(statement, row, (PRED, note), target="指标甲")
    obligation = item(row, kind, note, owner, polarity)
    assert [d.code for d in bind(obligation, claim)] == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize("kind", ["FACT", "CONDITION", "SCOPE"])
@pytest.mark.parametrize("owner", ["指标甲", "指标甲的 col_b"])
def test_unterminated_annotation_never_falls_back_to_generic_binding(kind, owner):
    note = "可选筛选(值仅示例"
    row = f"| {PRED} | {note} |"
    claim = Claim("filter", row, (PRED, note), target="指标甲")
    for literal in ("值仅示例", "可选筛选", note, row, None):
        obligation = item(row, kind, literal, owner, "NEUTRAL")
        assert [d.code for d in bind(obligation, claim)] == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize("kind", ["FACT", "CLASSIFICATION", "CONDITION", "SCOPE"])
@pytest.mark.parametrize("whole_row", [False, True])
def test_definition_needs_a_witness_for_heading_and_row(kind, whole_row):
    row = f"| {PRED} | 可选筛选(值仅示例) |"
    claim = Claim("definition", row, target="指标甲")
    obligation = item(row, kind, row if whole_row else "可选筛选", polarity="NEUTRAL")
    assert [d.code for d in bind(obligation, claim)] == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
@pytest.mark.parametrize("outer_pipes", [True, False])
def test_neutral_annotation_checks_populated_formula_and_ownership(kind, outer_pipes):
    predicate = "col_t <= fn_x(1)"
    row = f"| {predicate} | {EXAMPLE} |"
    claim = Claim(
        "filter", row if outer_pipes else row.strip("| "), (predicate, "值仅示例"),
        formula="fn_x(1)", target="指标甲",
    )
    obligation = item(row, kind, "值仅示例", polarity="NEUTRAL")
    assert not bind(obligation, claim, related=(claim,))
    for bad in (replace(claim, formula="fn_x(2)"), replace(claim, scope="强制筛选")):
        assert bind(obligation, bad)
        assert bind(obligation, claim, related=(claim, bad))
    assert bind(obligation, claim, related=(claim, replace(claim, target="指标乙")))
    optional_row = f"| {predicate} | 可选筛选(值仅示例) |"
    optional_claim = Claim(
        "filter", optional_row, (predicate, "值仅示例"), formula="fn_x(1)", target="指标甲"
    )
    optional_req = item(optional_row, kind, "值仅示例", polarity="REQUIRED")
    assert [d.code for d in bind(optional_req, optional_claim)] == ["FORMULA_OR_UNIT_DRIFT"]
    assert [
        d.code for d in bind(item(row, kind, "值仅示例", polarity="EXCLUDED"), claim)
    ] == ["FORMULA_OR_UNIT_DRIFT"]
    # Omitted literal (None) still enforces object ownership on populated formulas.
    bad_obj = replace(claim, object_name="col_b")
    assert bind(item(row, kind, None, polarity="NEUTRAL"), bad_obj, related=(bad_obj,))


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
def test_omitted_heading_and_row_literals_enforce_polarity_witness_and_peers(kind):
    opt_row = f"| {PRED} | 可选筛选(值仅示例) |"
    def_row = f"| {PRED} | 默认筛选(不固定) |"
    opt_claim = Claim("filter", opt_row, (PRED, "可选筛选(值仅示例)"), target="指标甲")
    def_claim = Claim("filter", def_row, (PRED, "默认筛选(不固定)"), target="指标甲")
    for literal in ("可选筛选", opt_row, None):
        assert [
            d.code for d in bind(item(opt_row, kind, literal, polarity="REQUIRED"), opt_claim)
        ] == ["FORMULA_OR_UNIT_DRIFT"]
    for literal in ("默认筛选", def_row, None):
        assert [
            d.code for d in bind(item(def_row, kind, literal, polarity="EXCLUDED"), def_claim)
        ] == ["FORMULA_OR_UNIT_DRIFT"]
    bare_def = Claim("definition", opt_row, target="指标甲")
    assert [
        d.code for d in bind(item(opt_row, kind, None, polarity="NEUTRAL"), bare_def)
    ] == ["FORMULA_OR_UNIT_DRIFT"]
    other_peer = replace(opt_claim, target="指标乙")
    assert bind(
        item(opt_row, kind, None, polarity="NEUTRAL"), opt_claim, related=(opt_claim, other_peer)
    )


@pytest.mark.parametrize("kind", ["CONDITION", "SCOPE"])
def test_non_ascii_column_owner_enforces_whitelist_and_modality(kind):
    src = "| 列甲 = 'VAL_A' | 可选筛选(值仅示例) |"
    claim = Claim("filter", src, ("列甲 = 'VAL_A'", "值仅示例"), target="指标甲")
    assert not bind(item(src, kind, "值仅示例", "指标甲的列甲筛选", "NEUTRAL"), claim)
    for owner in (
        "指标甲的列甲应当筛选",
        "指标甲的列甲禁止筛选",
        "指标甲的列乙筛选",
        "指标甲的禁止筛选",
    ):
        assert bind(item(src, kind, "值仅示例", owner, "NEUTRAL"), claim)


def test_wave28r2_r1_regressions_heading_filters_pipes_categories_and_compat():
    # B1: heading-only SCOPE/CONDITION enforces exact column and direction preservation.
    pred = "col_t <= fn_x(1)"
    opt_row = f"| {pred} | 可选筛选(值仅示例) |"
    for polarity in ("NEUTRAL", "OPTIONAL"):
        for bad_pred in ("col_b <= fn_x(1)", "col_t >= fn_x(1)"):
            bad_row = f"| {bad_pred} | 可选筛选(值仅示例) |"
            bad = Claim("filter", bad_row, (bad_pred,), target="指标甲")
            assert bind(item(opt_row, "SCOPE", "可选筛选", "指标甲的 col_t 上界值", polarity), bad)
    # B2: OPTIONAL populated formula rejects required physical filters on claim and peer.
    for kind in ("CONDITION", "SCOPE"):
        f_claim = Claim(
            "filter",
            opt_row,
            (pred, "值仅示例"),
            filters=(pred,),
            formula="fn_x(1)",
            target="指标甲",
        )
        opt_ob = item(opt_row, kind, "值仅示例", "指标甲", "OPTIONAL")
        assert bind(opt_ob, f_claim)
        clean = replace(f_claim, filters=())
        assert not bind(opt_ob, clean)
        assert bind(opt_ob, clean, related=(clean, f_claim))
    # B4: asymmetric outer pipes on evidence/claim/witness and malformed double-pipe sources.
    for bad_assert in (f"| {pred} | 可选筛选(值仅示例)", f"{pred} | 可选筛选(值仅示例) |"):
        bad = Claim("filter", bad_assert, (pred, "值仅示例"), target="指标甲")
        assert bind(item(opt_row, "CONDITION", "值仅示例", "指标甲", "OPTIONAL"), bad)
        valid_claim = Claim("filter", opt_row, (pred, "值仅示例"), target="指标甲")
        assert bind(item(bad_assert, "CONDITION", "值仅示例", "指标甲", "OPTIONAL"), valid_claim)
        bad_witness = replace(FILTER, assertion=ROW.removeprefix("| "))
        assert bind(item(ROW, "FACT", NOTE), DEFINITION, related=(DEFINITION, bad_witness))
    for bad_src in (
        "| col_t <= 1 || 时间筛选(值仅示例) |",
        "| col_t <= 1 || 条件甲(值仅示例) |",
    ):
        bare_def = Claim("definition", bad_src, target="指标甲")
        for kind, pol in (
            ("FACT", "NEUTRAL"),
            ("CLASSIFICATION", "NEUTRAL"),
            ("CONDITION", "OPTIONAL"),
        ):
            for lit in (None, "时间筛选"):
                assert bind(item(bad_src, kind, lit, "指标甲", pol), bare_def)
    # B7: bound category matches note heading only, not parenthetical inner content.
    date_note = "| col_t <= 1 | 日期筛选(时间仅示例) |"
    date_claim = Claim("filter", date_note, ("col_t <= 1",), target="指标甲")
    for owner in (
        "指标甲的上界的时间参数值",
        "指标甲的时间上界值",
        "指标甲的 col_t 时间上界值",
    ):
        assert bind(item(date_note, "FACT", "时间仅示例", owner), date_claim)
    # B8: Wave 22-B REQUIRED CONDITION compatibility does not widen to extended suffixes.
    compat_row = f"| {pred} | 条件甲(值仅示例) |"
    compat_claim = Claim(
        "filter", compat_row, (pred, "值仅示例"), formula="fn_x(1)", target="指标甲"
    )
    for widened in ("指标甲的时间筛选约束", "指标甲的时间筛选值"):
        assert bind(item(compat_row, "CONDITION", "值仅示例", widened, "REQUIRED"), compat_claim)
    time_compat_row = f"| {pred} | 时间筛选(值仅示例) |"
    time_compat_claim = Claim(
        "filter", time_compat_row, (pred, "值仅示例"), formula="fn_x(1)", target="指标甲"
    )
    for role in ("筛选的时间值", "筛选所展示的时间值", "过滤所使用的时间参数值"):
        owner = f"指标甲上界{role}"
        assert not bind(
            item(time_compat_row, "CONDITION", "值仅示例", owner, "NEUTRAL"),
            time_compat_claim,
        )
        for polarity in ("REQUIRED", "EXCLUDED"):
            assert bind(
                item(time_compat_row, "CONDITION", "值仅示例", owner, polarity),
                time_compat_claim,
            )
