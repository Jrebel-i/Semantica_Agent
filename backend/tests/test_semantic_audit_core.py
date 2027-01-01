import pytest
from pydantic import ValidationError

from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import (
    AuditDefect,
    ObligationItem,
    SemanticAuditResponse,
    SourceObligationInventory,
)
from semantica_agent.semantic_audit.diagnostics import (
    classify_validation_error,
    extract_usage_metrics,
)
from semantica_agent.semantic_audit.grounding import (
    claim_local_prose_annotations,
    claim_local_prose_fragment_preserved,
    parse_formula_ast,
    structured_defects,
    validate_public_content,
    validate_quote,
)
from semantica_agent.semantic_audit.policy import evaluate_quorum
from semantica_agent.semantic_audit.wire import ResolvedEvidence


@pytest.mark.parametrize(
    "message,reason",
    [
        *[
            (code, code.lower())
            for code in """INVALID_LINE_ORDER INVALID_SOURCE INVALID_FRAGMENT
        UNKNOWN_SOURCE UNKNOWN_REF INVALID_RANGE INVALID_EVIDENCE INVALID_QUESTION_LINE
        UNGROUNDED_LITERAL MISSING_EVIDENCE UNKNOWN_ALIAS INVALID_ALIASES FOREIGN_EVIDENCE
        EVIDENCE_TOO_LONG INVALID_SKIP MISSING_DISPOSITION SAME_QUESTION_LINE
        INVALID_SOURCE_OWNERSHIP
        INVALID_ROUTE FOREIGN_QUESTION_OWNER INVALID_TEMPORAL_ROUTE INCOMPLETE_TEMPORAL_ROUTE
        DUPLICATE_JSON_FIELD INVALID_JSON_CONSTANT""".split()
        ],
        ("引文不属于冻结来源", "quote_mismatch"),
        ("覆盖范围不符", "coverage_range_mismatch"),
        ("来源缺失、重复或越界", "coverage_incomplete"),
        ("来源覆盖不完整", "coverage_incomplete"),
        ("候选或提及编号重复", "duplicate_id"),
        ("重复义务", "duplicate_obligation"),
        ("来源锚点无效", "invalid_anchor"),
        ("缺陷关联越界", "defect_claim_oob"),
        ("缺陷指向无效规则", "defect_claim_oob"),
        ("义务指向无效规则", "disposition_claim_oob"),
        ("义务关联越界", "disposition_claim_oob"),
        ("PHYSICAL_LEAK", "physical_leak"),
        ("物理证据归属无效", "physical_evidence_owner"),
        ("物理公式不符", "physical_formula_mismatch"),
        ("筛选依据不符", "physical_filter_mismatch"),
        ("引用越界", "reference_oob"),
        ("目标无效", "target_mismatch"),
        ("模型响应结构无效", "invalid_structure"),
        ("JSON", "invalid_json"),
        ("", "validation_error:ValueError"),
    ],
)
def test_classify_validation_error(message, reason):
    assert classify_validation_error(ValueError(message + " 'private document text'")) == reason


def test_v3_wrapped_value_error_has_closed_tag():
    from semantica_agent.semantic_audit.wire import EvidencePointer

    with pytest.raises(ValidationError) as error:
        EvidencePointer(lines=[3, 1])
    assert classify_validation_error(error.value) == "invalid_line_order"


def test_balanced_calls_and_scoped_negation():
    from semantica_agent.semantic_audit.grounding import _extract_calls

    assert _extract_calls("F(G(x,y), Z) / NOT H(y)") == {
        (False, "g", ("x", "y")),
        (False, "f", ("g(x,y)", "z")),
        (True, "h", ("y",)),
    }
    assert {d.code for d in structured_defects("F(x) + NOT H(y)", "F(x) + H(y)")} == {
        "NEGATION_INVERSION"
    }
    assert not structured_defects("F(x) + G(y)", "g(y) + f(X)")


def test_claim_local_prose_annotations_normalizes_split_conditions_and_compounds():
    claims = [
        SemanticClaimView(
            "filter",
            "时间筛选",
            conditions=["值仅示例"],
        ),
        SemanticClaimView("filter", "业务默认筛选，>= 90%固定"),
        SemanticClaimView("filter", "业务筛选，不固定"),
        SemanticClaimView("formula", "来源，查询次数累计，消歧3频率排序数据源"),
        SemanticClaimView("formula", "筛选值分布，多值组合=口径不固定，编排器需验证"),
    ]
    for source, claim in [
        ("时间筛选(值仅示例)", claims[0]),
        ("业务默认筛选(≥90%固定)", claims[1]),
        ("业务筛选(不固定)", claims[2]),
        ("来源（查询次数累计，消歧③频率排序数据源）", claims[3]),
        ("筛选值分布（多值组合 = 口径不固定，编排器需验证）", claims[4]),
    ]:
        assert claim_local_prose_annotations(source, [claim])

    assert claim_local_prose_fragment_preserved("时间筛选(值仅示例)", [claims[0]])
    assert not claim_local_prose_fragment_preserved("前缀，时间筛选(值仅示例)", [claims[0]])


@pytest.mark.parametrize(
    "source,claim",
    [
        ("时间筛选(值仅示例)", SemanticClaimView("filter", "时间筛选；值仅示例")),
        ("时间筛选(值仅示例)", SemanticClaimView("filter", "时间筛选。值仅示例")),
        ("时间筛选(值仅示例)", SemanticClaimView("filter", "时间筛选\n值仅示例")),
    ],
)
def test_claim_local_prose_split_requires_later_clause_or_condition(source, claim):
    assert claim_local_prose_annotations(source, [claim])
    assert not claim_local_prose_annotations(
        source, [SemanticClaimView("filter", "业务汇总其他，测试金额")]
    )


@pytest.mark.parametrize(
    "source,claim",
    [
        ("业务筛选(不固定)", "业务筛选，固定"),
        ("业务默认筛选(≥90%固定)", "业务默认筛选，≥80%固定"),
        ("业务默认筛选(≥90%固定)", "业务默认筛选，≤90%固定"),
        ("时间筛选(值仅示例)", "时间筛选，值仅示例外"),
        ("时间筛选(值仅示例)", "时间筛选，并非值仅示例"),
        ("时间筛选(值仅示例)", "非时间筛选，值仅示例"),
        ("汇总(金额)", "汇总其他，金额"),
        ("时间筛选(值仅示例)", "时间筛选其他；值仅示例"),
        ("时间筛选(值仅示例)", "时间筛选；地区筛选，值仅示例"),
        ("时间筛选(值仅示例)", "时间筛选；地区筛选；值仅示例"),
        ("时间筛选(值仅示例)", "时间筛选（其他）；值仅示例"),
        ("时间筛选(值仅示例)", "时间筛选；并非：值仅示例"),
        ("时间筛选(值仅示例)", "时间筛选：已排除；值仅示例"),
        ("时间筛选(值仅示例)", "时间筛选；排除 值仅示例"),
        ("时间筛选(值仅示例)", "时间筛选；no 值仅示例"),
        (
            "筛选值分布（多值组合 = 口径不固定，编排器需验证）",
            "筛选值分布其他，多值组合=口径不固定，编排器需验证",
        ),
    ],
)
def test_claim_local_prose_annotations_rejects_boundary_negation_and_drift(source, claim):
    assert not claim_local_prose_annotations(source, [SemanticClaimView("filter", claim)])


def test_prose_parenthetical_strict_guards_and_binding_end_to_end():
    from semantica_agent.semantic_audit.binding import validate_semantic_binding
    from semantica_agent.semantic_audit.contracts import ObligationItem
    from semantica_agent.semantic_audit.grounding import prose_parenthetical_preserved
    from semantica_agent.semantic_audit.wire import ResolvedEvidence

    # B1: whitespace-hidden operators and mixed prose+formula same identity stay guarded.
    assert [
        d.code
        for d in structured_defects(
            "汇总金额(交易收入) + F(x)",
            "汇总金额，交易收入 + F(x)",
            claims=[SemanticClaimView("formula", "汇总金额，交易收入 + F(x)")],
        )
    ] == ["FORMULA_OR_UNIT_DRIFT"]
    assert [
        d.code
        for d in structured_defects(
            "汇总金额(交易收入)；汇总金额(交易收入) + F(x)",
            "汇总金额，交易收入；汇总金额，交易收入 + F(x)",
            claims=[SemanticClaimView("formula", "汇总金额，交易收入；汇总金额，交易收入 + F(x)")],
        )
    ] == ["FORMULA_OR_UNIT_DRIFT"]
    assert not claim_local_prose_annotations(
        "时间筛选(值仅示例)",
        [SemanticClaimView("filter", "时间筛选（正式值）", conditions=("值仅示例",))],
    )

    # B5: Unicode dotless i must not match ASCII ID via re.I.
    assert not prose_parenthetical_preserved("代码限定(ID)", "代码限定，ıd")
    assert [
        d.code
        for d in structured_defects(
            "代码限定(ID)；SUM(x)",
            "代码限定，ıd；SUM(x)",
            claims=[SemanticClaimView("filter", "代码限定，ıd；SUM(x)")],
        )
    ] == ["FORMULA_OR_UNIT_DRIFT"]

    # Cross-claim split must not satisfy one parenthetical annotation across two claims.
    assert [
        d.code
        for d in structured_defects(
            "时间筛选(值仅示例)；SUM(x)",
            "时间筛选\n值仅示例；SUM(x)",
            claims=[
                SemanticClaimView("filter", "时间筛选"),
                SemanticClaimView("filter", "值仅示例；SUM(x)"),
            ],
        )
    ] == ["FORMULA_OR_UNIT_DRIFT"]

    # End-to-end Stage 2 binding accepts split/compound prose and rejects B1/B2/B3 mutations.
    for source_text, claim in (
        ("时间筛选(值仅示例)", SemanticClaimView("filter", "时间筛选", conditions=("值仅示例",))),
        (
            "筛选值分布（多值组合 = 口径不固定，编排器需验证）",
            SemanticClaimView("filter", "筛选值分布，多值组合=口径不固定，编排器需验证"),
        ),
    ):
        ev = ResolvedEvidence("s1", "sec", 1, 1, 0, len(source_text), source_text)
        obl = ObligationItem(
            id="o1",
            kind="CONDITION",
            polarity="REQUIRED",
            source_span=source_text,
            value_or_operator=source_text,
        )
        assert not validate_semantic_binding(obl, [claim], ev)

    for bad_source, bad_claim, kind in (
        ("汇总金额(交易收入) + F(x)", "汇总金额，交易收入 + F(x)", "FORMULA"),
        (
            "country IN ('A','B')；时间筛选(值仅示例)",
            "country IN ('A','B')；时间筛选其他；值仅示例",
            "CONDITION",
        ),
        (
            "country IN ('A','B')；时间筛选(值仅示例)",
            "country IN ('A','B')；时间筛选；地区筛选，值仅示例",
            "CONDITION",
        ),
        (
            "country IN ('A','B')；时间筛选(值仅示例)",
            "country IN ('A','B')；时间筛选；并非：值仅示例",
            "CONDITION",
        ),
        (
            "country IN ('A','B')；代码限定(ID)",
            "country IN ('A','B')；代码限定，ıd",
            "CONDITION",
        ),
    ):
        ev = ResolvedEvidence("s1", "sec", 1, 1, 0, len(bad_source), bad_source)
        obl = ObligationItem(
            id="o1",
            kind=kind,
            polarity="REQUIRED",
            source_span=bad_source,
            value_or_operator=bad_source,
        )
        defects = validate_semantic_binding(obl, [SemanticClaimView("filter", bad_claim)], ev)
        assert defects, f"Expected binding defect for {bad_source!r} -> {bad_claim!r}"


def test_parenthetical_prose_keeps_real_calls_and_comparisons_grounded():
    source = "金额（CNY），时间筛选(值仅示例)，指标（示例），SUM(x)，值＞＝１０"
    assert not structured_defects(
        "金额（CNY），时间筛选(值仅示例)，指标（示例），值＞＝１０", "值>=10"
    )
    assert [
        d.code
        for d in structured_defects(
            "金额（CNY），时间筛选(值仅示例)，指标（示例），值＞＝１０", "值<10"
        )
    ] == ["FORMULA_OR_UNIT_DRIFT"]
    assert not structured_defects("SUM（x）+COUNT(y)", "SUM(x)+COUNT(y)")
    assert [d.code for d in structured_defects("汇总（金额）；COUNT(id)", "COUNT(id)")] == [
        "FORMULA_OR_UNIT_DRIFT"
    ]
    for before, after, code in [
        (source, "COUNT(x)，值>=10", "FORMULA_OR_UNIT_DRIFT"),
        (source, "SUM(x)，值<10", "FORMULA_OR_UNIT_DRIFT"),
        ("合计为SUM(x)，结果", "合计为AVG(x)，结果", "FORMULA_OR_UNIT_DRIFT"),
        ("SUM（x）", "AVG（x）", "FORMULA_OR_UNIT_DRIFT"),
        ("sum（x）", "avg（x）", "FORMULA_OR_UNIT_DRIFT"),
        ("sum （x）", "avg （x）", "FORMULA_OR_UNIT_DRIFT"),
        ("sum（金额）", "avg（金额）", "FORMULA_OR_UNIT_DRIFT"),
        ("sum （x）", "sum （金额）", "FORMULA_OR_UNIT_DRIFT"),
        ("汇总（金额）", "汇总（数量）", "FORMULA_OR_UNIT_DRIFT"),
        ("汇总（金额）+SUM(x)", "汇总（数量）+SUM(x)", "FORMULA_OR_UNIT_DRIFT"),
        ("汇总（金额）+SUM(x)", "平均（金额）+SUM(x)", "FORMULA_OR_UNIT_DRIFT"),
        ("SUM（x）", "AVG(x)", "FORMULA_OR_UNIT_DRIFT"),
        ("ROUND（SUM(x),2）", "FLOOR（SUM(x),2）", "FORMULA_OR_UNIT_DRIFT"),
        ("x NOT IN （1,2）", "x IN （1,2）", "NEGATION_INVERSION"),
        ("schema.fn(x)", "schema.fn(y)", "FORMULA_OR_UNIT_DRIFT"),
        ("NOT IN (x)", "IN (x)", "NEGATION_INVERSION"),
    ]:
        assert [d.code for d in structured_defects(before, after)] == [code]


def test_reversed_interval_with_and_without_structured_dates():
    a, b = "2025-01-01", "2025-05-01"
    for candidate, intervals in [
        (f"{b} to {a}", None),
        (f"{b} to {a}", {(a, b)}),
        (f"{b} then {a}", None),
        (f"{a} to {b}", {(b, a)}),
    ]:
        assert {
            d.code for d in structured_defects(f"{a} to {b}", candidate, intervals=intervals)
        } == {"TEMPORAL_DRIFT"}
    assert not structured_defects(f"{a} to {b}", f"{a} then {b}")


def test_classify_unknown_exception_uses_closed_fallback():
    custom = type("UntrustedMarker", (Exception,), {})("private")
    assert classify_validation_error(custom) == "validation_error:Exception"


def test_v3_pointer_diagnostics_hide_unknown_keys():
    from semantica_agent.semantic_audit.wire import InventoryWireV3

    item = dict(kind="FACT", polarity="REQUIRED", evidence={"lines": [True, 1]})
    with pytest.raises(ValidationError) as error:
        InventoryWireV3(inventories=[dict(source_id="s", obligations=[item])])
    assert (
        classify_validation_error(error.value)
        == "schema:int_type:inventories.obligations.evidence.lines"
    )


def _binding_codes(kind, original, claims, *, literal=None, related=()):
    obligation = ObligationItem(
        id="o", kind=kind, polarity="REQUIRED", source_span=original, value_or_operator=literal
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, original)
    defects = validate_semantic_binding(obligation, claims, evidence, related_claims=related)
    return [d.code for d in defects]


_TIME = "day_num <= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S')"
_STATUS = "item_status_name IN ('A', 'B')"
_COUNTRY = "buyer_country IN ('CN', 'HK')"
_TIME_NOTE = "时间筛选(值仅示例)"
_DEFAULT_NOTE = "业务默认筛选(≥90%固定)"
_OPTIONAL_NOTE = "业务筛选(不固定)"
_TIME_ROW = (_TIME, _TIME_NOTE, "<=", "时间筛选，值仅示例")
_STATUS_ROW = (_STATUS, _DEFAULT_NOTE, "IN", "业务默认筛选，≥90%固定")
_COUNTRY_ROW = (_COUNTRY, _OPTIONAL_NOTE, "IN", "业务筛选，不固定")
_FILTER_ROWS = [
    _TIME_ROW,
    (_TIME.replace("<=", ">="), _TIME_NOTE, ">=", "时间筛选：值仅示例"),
    (_TIME, _TIME_NOTE, _TIME_NOTE, "时间筛选，值仅示例"),
    _STATUS_ROW,
    (_STATUS, "业务默认筛选（≥90%固定）", "IN", "业务默认筛选，>= 90%固定"),
    _COUNTRY_ROW,
    (_COUNTRY, _OPTIONAL_NOTE, _OPTIONAL_NOTE, "业务筛选，不固定"),
    ("Amount > 10", _OPTIONAL_NOTE, _OPTIONAL_NOTE, "业务筛选 — 不固定"),
    ("channel IN ('APP', 'WEB')", "订单筛选（仅线上）", "订单筛选（仅线上）", "订单筛选，仅线上"),
]


@pytest.mark.parametrize("predicate,note,literal,prose", _FILTER_ROWS)
def test_filter_parenthetical_binding(predicate, note, literal, prose):
    source = f"| {predicate} | {note} |"
    candidate = f"{predicate}，{prose}"
    claim = SemanticClaimView("filter", candidate)
    assert _binding_codes("FILTER", source, [claim], literal=literal) == []
    assert structured_defects(source, candidate) == []


@pytest.mark.parametrize("predicate,note,literal,prose", _FILTER_ROWS)
def test_filter_parenthetical_quorum(predicate, note, literal, prose):
    from test_wave_c_stage1 import _quorum_decision

    sid, decision = _quorum_decision(
        f"| {predicate} | {note} |", f"{predicate}，{prose}", literal=literal, kind="FILTER"
    )
    assert not decision.defects_by_source[sid]
    assert sid in decision.accepted_source_ids


_DRIFT = "FORMULA_OR_UNIT_DRIFT"
_INVERTED = "NEGATION_INVERSION"
_MISSING = "MISSING_OBLIGATION"


@pytest.mark.parametrize(
    "row,old,new,binding_code,trace_codes",
    [
        (_COUNTRY_ROW, "不固定", "固定", _DRIFT, {_DRIFT}),
        (_TIME_ROW, "时间筛选", "非时间筛选", _INVERTED, {_DRIFT}),
        (_TIME_ROW, "值仅示例", "值仅示例外", _DRIFT, {_DRIFT}),
        (_TIME_ROW, "<=", "<", _DRIFT, {"CONDITION_OMISSION", _MISSING}),
        (_TIME_ROW, "<=", ">=", _DRIFT, {"CONDITION_OMISSION", _MISSING}),
        (_TIME_ROW, "STR_TO_TIME", "TO_DATE", _DRIFT, {_DRIFT}),
        (_STATUS_ROW, "≥90%", "≥80%", _DRIFT, {_DRIFT, _MISSING}),
        (_STATUS_ROW, "≥90%", "≤90%", _DRIFT, {_DRIFT, _MISSING}),
        (_STATUS_ROW, "('A', 'B')", "('A')", _DRIFT, {_DRIFT}),
        (_STATUS_ROW, "IN", "NOT IN", _INVERTED, {_INVERTED}),
    ],
)
def test_mutated_filter_rejected_by_binding_and_quorum(row, old, new, binding_code, trace_codes):
    from test_wave_c_stage1 import _quorum_decision

    predicate, note, literal, prose = row
    source = f"| {predicate} | {note} |"
    candidate = f"{predicate}，{prose}".replace(old, new)
    claim = SemanticClaimView("filter", candidate)
    assert _binding_codes("FILTER", source, [claim], literal=literal) == [binding_code]
    assert {d.code for d in structured_defects(source, candidate)} == trace_codes & {
        _DRIFT,
        _INVERTED,
    }
    sid, decision = _quorum_decision(source, candidate, literal=literal, kind="FILTER")
    assert sid not in decision.accepted_source_ids
    assert {d.code for d in decision.defects_by_source[sid]} == trace_codes


@pytest.mark.parametrize("kind", ["FILTER", "FACT"])
def test_literal_cannot_borrow_another_fields_in_list(kind):
    source = "status IN ('A','B') AND level IN ('Z')"
    claim = SemanticClaimView("filter", "status IN ('Z')")
    assert _binding_codes(kind, source, [claim], literal="status") == [_DRIFT]


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("汇总（金额）+SUM(x)", "汇总，金额+SUM(x)"),
        ("汇总（金额） + SUM(x)", "汇总，金额 + SUM(x)"),
        ("总额=汇总（金额）", "总额=汇总，金额"),
        ("汇总（金额）≥10", "汇总，金额 ≥10"),
        ("汇总（甲-乙）", "汇总，甲-乙"),
        ("汇总（甲+乙）", "汇总，甲+乙"),
        ("汇总（F(x)）", "汇总，F(x)"),
        ("NOT 汇总（金额）", "汇总，金额"),
        ("汇总（金额）", "a汇总，金额"),
        ("汇总（金额）", "汇总，金额外"),
        *[(f"{fn}(x)", f"{fn}，x") for fn in ("SUM", "AVG", "COUNT", "F", "G", "schema.fn", "IN")],
    ],
)
def test_parenthetical_does_not_excuse_formula_drift(source, candidate):
    defects = structured_defects(f"{source} | H(y)", f"{candidate} | H(y)")
    assert [d.code for d in defects] == [_DRIFT]


@pytest.mark.parametrize(
    "literal,prose",
    [
        (_OPTIONAL_NOTE, "业务筛选，固定"),
        (_TIME_NOTE, "未时间筛选，值仅示例"),
        (_TIME_NOTE, "时间筛选，值仅示例外"),
        ("SUM(x)", "SUM，x"),
        ("汇总（金额）+F(x)", "汇总，金额 +F(x)"),
        ("汇总（甲-乙）", "汇总，甲-乙"),
        ("汇总（金额）", "汇总其他，金额"),
    ],
)
def test_filter_quorum_requires_complete_prose_literal(literal, prose):
    from test_wave_c_stage1 import _quorum_decision

    sid, decision = _quorum_decision(
        f"| {_COUNTRY} | {literal} |", f"{_COUNTRY}，{prose}", literal=literal, kind="FILTER"
    )
    assert sid not in decision.accepted_source_ids
    expected = {"CONDITION_OMISSION", _DRIFT}
    if literal == _OPTIONAL_NOTE:
        expected.add(_INVERTED)
    assert {d.code for d in decision.defects_by_source[sid]} == expected


def test_legacy_filter_still_requires_exact_literal():
    from test_wave_c_stage1 import _quorum_decision

    sid, decision = _quorum_decision(
        f"| {_TIME} | {_TIME_NOTE} |",
        f"{_TIME}，时间筛选，值仅示例",
        literal=_TIME_NOTE,
        kind="FILTER",
        legacy=True,
    )
    assert {d.code for d in decision.defects_by_source[sid]} == {"CONDITION_OMISSION", _DRIFT}
    assert sum(d.code == _DRIFT for d in decision.defects_by_source[sid]) == 4


@pytest.mark.parametrize(
    "kind,original,literal,change",
    [
        ("FORMULA", "F(a,b)", None, dict(formula="F(b,a)")),
        ("FORMULA", "a/b/c", None, dict(formula="a/b/d")),
        ("UNIT", "kg", "kg", dict(unit="kg/s")),
        ("CONDITION", "x >= 10%", "10", dict(conditions=("x >= 10",))),
        ("PERIOD", "2025-01-01 to 2025-06-30", None, dict(interval=("2025-06-30", "2025-01-01"))),
        ("NEGATION", "not active", None, dict(assertion="active")),
        ("FORMULA", "a/b", None, dict(statement_type="process", assertion="a/b")),
    ],
)
def test_semantic_binding_detects_structured_drift(kind, original, literal, change):
    linked = SemanticClaimView(**(dict(statement_type="boundary", assertion="changed") | change))
    assert _binding_codes(kind, original, [linked], literal=literal)


def test_semantic_binding_checks_only_the_linked_quantity_on_a_shared_line():
    linked = SemanticClaimView("filter", "x >= 10%")
    source = "x >= 10% and y < 30"
    assert _binding_codes("CONDITION", source, [linked], literal="10") == [_DRIFT]
    structured = SemanticClaimView("filter", "x >= 10%", conditions=("x >= 10%",))
    assert not _binding_codes("CONDITION", source, [structured], literal="10")


_TEMPORAL = "TEMPORAL_DRIFT"
_FINISHED_BY = "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')"


def _fact(original, assertion, expected=None, *, literal=None, **fields):
    return "FACT", original, literal, dict(assertion=assertion, **fields), expected


def _formula(original, formula, expected=None, *, literal=None):
    return "FORMULA", original, literal, dict(formula=formula), expected


def _reference(original, assertion, expected=None, *, literal=None, **fields):
    candidate = dict(statement_type="reference", assertion=assertion, **fields)
    return "REFERENCE", original, literal, candidate, expected


def _condition(original, assertion=None, *, expected=None, literal=None, **fields):
    candidate = dict(assertion=assertion, **fields) if assertion is not None else fields
    return "CONDITION", original, literal, candidate, expected


def _period(original, assertion=None, *, expected=None, literal=None, interval=None):
    candidate = dict(assertion=assertion) if interval is None else dict(interval=interval)
    return "PERIOD", original, literal, candidate, expected


@pytest.mark.parametrize(
    "kind,original,literal,candidate,expected",
    [
        _formula("甲/(乙+丙)", "(乙+丙)/甲", _DRIFT),
        _formula("有效订单 = 甲/(乙+丙)", "(乙+丙)/甲", _DRIFT),
        _formula("有效订单 = 甲/(乙+丙)", "(乙+丙)/甲", _DRIFT, literal="甲/(乙+丙)"),
        _formula("有效订单 = 甲/(乙+丙)", "甲/(乙+丙)"),
        _formula("有效订单 = 甲/(乙+丙)。", "(乙+丙)/甲", _DRIFT),
        _formula("有效订单 = 甲/(乙+丙)。", "(乙+丙)/甲", _DRIFT, literal="甲/(乙+丙)"),
        _formula("有效订单 = 10/(乙+丙)", "10/(乙+丙)"),
        _formula("有效订单 = 10/(乙+丙)", "10/(乙+丙)", literal="10/(乙+丙)"),
        _formula("有效订单 = SUM(a)-SUM(b)", "SUM(b)-SUM(a)", _DRIFT),
        _formula("有效订单 = SUM(a)-SUM(b)", "SUM(a)-SUM(b)"),
        _formula("甲/(乙+丙)", "甲*(乙+丙)", _DRIFT),
        _formula("SUM(a)-SUM(b)", "SUM(b)-SUM(a)", _DRIFT),
        _formula("SUM(a + b)", "SUM(a+b)"),
        _formula("SUM(a + b)", "SUM(b+a)"),
        _formula("F(a)+G(b)", "F(a)", _DRIFT, literal="F(a)"),
        _formula("F(x) and G(y)", "F(x)", _DRIFT, literal="F(x)"),
        _formula("计算方式：汇总(金额)", "汇总(数量)", _DRIFT),
        _formula("计算方式：汇总（金额）", "汇总（数量）", _DRIFT),
        _formula("SUM（x）", "AVG（x）", _DRIFT),
        _formula("sum（x）", "avg（x）", _DRIFT),
        _formula("SUM（x）", "AVG(x)", _DRIFT),
        _formula("SUM（x）+COUNT(y)", "SUM(x)+COUNT(y)"),
        _fact("时间筛选（值仅示例）", "按时间筛选"),
        _fact("汇总（金额）>=10", "COUNT(id)>=10", _DRIFT),
        _formula("汇总（金额）+SUM(x)", "SUM(x)", _DRIFT),
        _formula("汇总（金额）；COUNT(id)", "COUNT(id)", _DRIFT),
        _formula("SUM(x)=AVG(x)；COUNT(id)", "AVG(x)；COUNT(id)", _DRIFT),
        _formula("SUM(x)=AVG(x)", "AVG(x)", _DRIFT),
        _formula("计算方式：汇总（金额）+SUM(x)", "SUM(x)", _DRIFT),
        _formula("计算方式：（汇总（金额））+SUM(x)", "SUM(x)", _DRIFT),
        _formula("计算方式：四舍五入（SUM(x)）", "SUM(x)", _DRIFT),
        _formula("总额=汇总（金额）；笔数=COUNT(id)", "COUNT(id)", _DRIFT),
        _formula("总额=汇总（金额）；笔数=COUNT(id)", "汇总(金额)；COUNT(id)"),
        _formula("汇总(x)=AVG(x)", "AVG(x)", _DRIFT),
        _formula("汇总（金额）=平均（金额）", "平均（金额）", _DRIFT),
        _formula("汇总（金额）=平均（金额）", "汇总（金额）=平均（金额）"),
        _formula("汇总（金额）=平均（金额）", "平均（金额）", _DRIFT, literal="平均（金额）"),
        _fact("金额>=下限", "下限<=金额"),
        _fact("金额>=MIN", "金额不低于MAX", _DRIFT),
        _fact("金额>=MIN", "金额不低于MAX", _DRIFT, literal=">="),
        _fact("金额>=MIN", "金额不低于MAX时计入", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于limits.MAX", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于`limits.MAX`", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于上限", _DRIFT),
        _fact("金额>=limits.MIN", "limits.MIN<=金额"),
        _fact("金额>=limits.MIN", "当limits.MIN<=金额"),
        _fact("金额>=limits.MIN", "limits.MAX<=金额", _DRIFT),
        _fact("limits.MIN<=金额", "金额不低于limits.MIN"),
        _fact("limits.MIN<=金额", "金额不低于上限", _DRIFT),
        _fact(_FINISHED_BY, "完成时间不晚于给定时间"),
        _fact(_FINISHED_BY, "完成时间不晚于2025-12-31"),
        _fact(_FINISHED_BY, "完成时间不晚于2026-12-31", _DRIFT),
        _fact(_FINISHED_BY, "完成时间不晚于2026-12-31，金额不超过上限", _DRIFT),
        _fact("金额>=limits.MIN", "limits.MIN （x）不高于金额", _DRIFT),
        _fact("金额>=下限", "金额大于或等于下限"),
        _fact("金额>=下限", "金额>=下限", _INVERTED, exceptions=("下限小于或等于金额时除外",)),
        _fact(_FINISHED_BY, "完成时间不早于2025-12-31", _DRIFT),
        _fact(_FINISHED_BY, "完成时间不早于给定时间", _DRIFT),
        _fact(_FINISHED_BY, "完成时间不早于给定时间", _DRIFT, literal="2025-12-31"),
        _fact(_FINISHED_BY, "完成时间不早于给定时间，金额不超过10", _DRIFT),
        _fact(_FINISHED_BY, "完成时间不早于给定时间，金额不超过10", _DRIFT, literal="2025-12-31"),
        _fact(_FINISHED_BY, "完成时间不早于给定时间，金额不超过上限", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于（limits.MIN）*2", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于limits.MIN（x）", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于limits.MIN （x）", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于limits.MIN*2", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于limits.MIN * 2", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于limits.MIN * -2", _DRIFT),
        _fact("金额>=limits.MIN", "金额不低于limits.MIN * +2", _DRIFT),
        _fact("金额>=MIN", "金额不低于MIN(x)", _DRIFT),
        _fact("金额>=下限", "金额不低于下限*2", _DRIFT),
        _fact("金额>=(A+B)*C", "金额不低于A+B*C", _DRIFT),
        _fact("金额>=(A+B)*C", "金额不低于(A+B)*C"),
        _fact("金额>=(limits.MIN)", "金额不超过上限", _DRIFT),
        _fact("金额>=limits.MIN", "(limits.MIN)<=金额"),
        _fact("金额>=limits.MIN", "金额＞＝limits.MIN"),
        _reference("详见[规则](甲/规则(旧).md)", "详见甲/规则(旧).md"),
        _reference("详见[规则](甲/规则.md)", "详见其他规则.md", _MISSING),
        _reference("详见[规则](甲/规则.md)", "详见其他规则(旧).md", _MISSING),
        _fact("金额>=10", "金额>=10", literal=">="),
        _fact("金额>=下限", "金额不低于上限", _DRIFT, literal=">="),
        _fact("金额>=下限", "金额不低于", _DRIFT, literal="下限"),
        _fact("日期早于10", "日期不早于10", _DRIFT),
        _fact("日期早于2026-01-01", "日期不早于2026-01-01", _DRIFT),
        _fact("实际金额>=下限且金额<=上限", "金额<=上限", literal="金额"),
        _reference("详见[规则](甲/常见规则.md)", "详见甲/常见规则.md"),
        _reference("详见[规则](甲/规则.md)", "详见乙甲/规则.md", _MISSING),
        _reference("详见[规则](甲/规则.md)", "详见乙/甲/规则.md", _MISSING),
        _reference("详见[规则](甲/规则.md)", "详见../甲/规则.md", _MISSING),
        _reference("详见[规则](甲/规则.md)", "详见/乙/规则.md", _MISSING),
        _reference("详见[甲](a.md)和[乙](b.md)", "详见[甲](b.md)和[乙](a.md)", _MISSING),
        _reference("详见[规则](甲/规则.md)", "详见./甲/规则.md"),
        ("UNIT", "金额>=下限，单位为元", "元", dict(assertion="单位为元", unit="元"), None),
        _fact("金额>=下限且数量<=上限", "数量<=上限", literal="上限"),
        _fact("金额>=下限且数量<=上限", "金额>=下限", _DRIFT, literal="上限"),
        _fact("金额>=下限且数量<=上限", "数量>=上限", _DRIFT, literal="上限"),
        _fact("金额>=下限，已付款", "已付款", literal="已付款"),
        _fact("金额>=下限，数量<=下限值", "金额>=下限", literal="下限"),
        _reference("详见[规则](甲/规则.md)", "详见甲/规则.md"),
        _fact("已确认的订单计入", "订单计入", _INVERTED, exceptions=("已确认除外",)),
        _reference("详见[规则](a.md)", "statement", _MISSING),
        _reference("详见[规则](甲/规则.md)", "详见乙/规则.md", _MISSING),
        _reference("详见[规则](a(b(c))d.md)", "详见[规则](a(b(c))e.md)", _MISSING, literal="规则"),
        _fact("完成时间<=给定时间", "完成时间不晚于给定时间"),
        _fact("日期>=指定时间点", "日期不早于指定时间点"),
        _fact("数量>=下限", "数量不少于下限"),
        _fact("数量<=上限", "数量不超过上限"),
        _fact("日期>=指定时间点", "日期不晚于指定时间点", _DRIFT),
        _fact("数量>=下限", "数量不超过下限", _DRIFT),
        _fact("金额低于下限", "金额不低于下限", _DRIFT),
        _fact("金额不低于下限", "金额低于下限", _DRIFT),
        _fact("金额>=下限", "金额不低于上限", _DRIFT),
        _fact("金额>=下限", "金额不超过下限", _INVERTED, exceptions=("金额不低于下限",)),
        _fact("金额>=下限", "金额不超过下限", _DRIFT, exceptions=("数量不低于下限",)),
        _fact("金额>=下限，数量<=上限", "金额不超过下限，数量不少于上限", _DRIFT),
        _fact("金额>=10，数量<=上限", "金额>=10，数量不少于上限", _DRIFT),
        _fact("金额>=10元", "金额>=10 元"),
        _fact("金额>=下限", "金额不超过下限", _DRIFT, literal="下限"),
        _fact("金额>=下限1", "金额不超过下限1", _DRIFT, literal="下限1"),
        _fact("金额>=10且数量<=上限", "金额>=10", literal="10"),
        _fact("金额>=10元且数量<=上限", "金额>=10元", literal="10元"),
        _fact("金额>=下限×2", "金额不超过下限×2", _DRIFT, literal="2"),
        _fact("金额>=下限", "金额不低于下限（元）×2", _DRIFT),
        _fact("金额>=下限", "金额不低于下限 （元）×2", _DRIFT),
        _fact("金额>=下限", "金额不低于下限 （人民币(CNY)）×2", _DRIFT),
        _fact("金额>=下限", "金额不低于下限 (人民币(CNY))×2", _DRIFT),
        _fact("金额>=下限", "金额不低于下限 （人民币(CNY)）（元）×2", _DRIFT),
        _fact("金额>=下限×2；数量>=2", "金额不超过下限×2；数量>=2", _DRIFT, literal="下限×2"),
        _fact("金额>=10", "金额不得低于10"),
        _fact("金额不得低于10", "金额低于10", _DRIFT),
        _fact("金额不低于+10", "金额低于+10", _DRIFT),
        _fact("日期>=10", "日期不晚于10", _DRIFT),
        *[
            _fact("金额计入", "计入金额", exceptions=(note,))
            for note in ("不满足条件时计入0", "该业务已下线，不适用于当前业务", "时间值仅为示例")
        ],
        _fact("已确认", "适用范围", _INVERTED, exceptions=("已确认",)),
        _fact("已确认", "已确认", _INVERTED, exceptions=("已确认",)),
        _fact("已确认", "已确认", _INVERTED, exceptions=("已确认除外",)),
        _fact("已确认", "已确认", _INVERTED, exceptions=("已确认时除外",)),
        _fact("状态为A", "状态为A", _INVERTED, exceptions=("A",)),
        _fact("状态为A", "状态为A", _INVERTED, exceptions=("A时除外",)),
        _fact("状态为A", "状态为A", _INVERTED, exceptions=("A时除外。",)),
        _fact("状态为甲", "状态为甲", _INVERTED, exceptions=("甲时除外。",)),
        _fact("状态为甲", "状态为甲", _INVERTED, exceptions=("当甲时除外。",)),
        _fact("金额>=下限", "金额>=下限", _INVERTED, exceptions=("下限<=金额",)),
        _fact("状态为A", "状态为A", exceptions=("非A时除外",)),
        _fact("状态为A", "状态为A", exceptions=("非A",)),
        _fact("已确认", "已确认", exceptions=("已确认但未付款",)),
        _fact("已确认", "已确认", _INVERTED, conditions=("已确认",), exceptions=("已确认",)),
        _fact("已确认", "已确认", exceptions=("未确认",)),
        _fact("已确认的订单计入", "已确认的订单计入", exceptions=("未确认的订单不计入",)),
        _fact(
            "历史上针对特定客户收取的服务费；该业务已下线，保留用于历史利润回溯。",
            "历史上针对特定客户收取的服务费，该业务已下线，保留用于历史利润回溯。",
            exceptions=("该业务已下线，不适用于当前业务，仅保留用于历史利润回溯。",),
        ),
        _fact("已确认，已付款", "已付款", _INVERTED, exceptions=("已确认",)),
        _fact("已确认、已付款", "已付款", _INVERTED, exceptions=("已确认",)),
        _fact("已确认且已付款", "已付款", _INVERTED, exceptions=("已确认",)),
        _fact("已确认的订单计入", "订单计入", _INVERTED, exceptions=("已确认",)),
        _fact("已确认，已付款", "规则", _INVERTED, exceptions=("已确认", "已付款")),
        _fact("金额计入", "规则", _INVERTED, exceptions=("金额计入",)),
        _fact("active", "all records", _INVERTED, exceptions=("active",)),
        _fact("include members", "rule", _INVERTED, exceptions=("include members",)),
        _fact("only A", "only A", exceptions=("late payment",)),
        _fact("金额>=10", "金额>=10", exceptions=("数量>=10",)),
        ("FACT", "金额>=10", None, dict(exceptions=("金额至少10",)), _INVERTED),
        ("FACT", "only A", None, dict(exceptions=("a",)), _INVERTED),
        ("FACT", "已确认", None, dict(statement_type="exception"), _INVERTED),
        _reference("见附录", "详见附录说明"),
        _reference(
            "结构关系见[规则说明](../规则说明.md)。",
            "结构关系见规则说明。",
            literal="见[规则说明](../规则说明.md)",
        ),
        _reference("详见[规则](附录甲.md)", "详见[规则](附录乙.md)", _MISSING),
        _reference("详见[规则](附录甲.md)", "详见[规则](附录乙.md)", _MISSING, literal="规则"),
        _reference("详见[规则](甲/规则.md)", "详见[规则](乙/规则.md)", _MISSING),
        _reference("详见[规则](Rules.md)", "详见[规则](rules.md)", _MISSING),
        _reference("详见[规则](a(b)c.md)", "详见[规则](a(b)d.md)", _MISSING, literal="规则"),
        _reference("详见[规则](附录甲.md)", "详见规则，附录乙", _MISSING),
        _reference("详见附录甲", "详见附录乙", _MISSING, literal="附录甲", scope="附录甲"),
        _reference("见附录", "statement", _MISSING),
        _reference("详见附录甲", "详见附录乙", _MISSING, literal="附录甲"),
        _reference("详见附录 2", "详见附录 3", _MISSING),
        ("REFERENCE", "见附录", None, dict(statement_type="skip"), _MISSING),
        ("FACT", "已确认", None, dict(statement_type="reference"), _MISSING),
        _condition("已确认", expected="CLASSIFICATION_LOSS", statement_type="reference"),
        _condition("仅限会员", "排除会员", expected=_INVERTED),
        _condition("仅限会员", expected=_INVERTED, conditions=("已确认",), exceptions=("会员",)),
        _condition("仅限会员", conditions=("仅限会员",), exceptions=("其他情况",)),
        _condition("金额至少10", "排除金额至少10", expected=_INVERTED),
        _condition("金额至少10", "数量至少10", expected=_DRIFT),
        _condition("金额至少10", "订单金额 >= 10"),
        _condition("金额至少10，数量小于10", "金额不低于10", literal="金额至少10", expected=_DRIFT),
        _condition("金额至少10，数量小于10", "数量小于10", literal="10", expected=_DRIFT),
        _condition(
            "甲至少10，乙小于10", "甲不低于10", literal="甲至少10", conditions=("甲不低于10",)
        ),
        _condition("甲至少10，乙小于10", "乙小于10", literal="10", conditions=("乙小于10",)),
        _condition("金额至少10，数量小于10", "金额小于10，数量至少10", expected=_DRIFT),
        _condition("金额至少10，数量小于20", "金额小于10，数量至少20", expected=_DRIFT),
        _condition("金额至少10，排除退款", "排除金额至少10", expected=_INVERTED),
        _condition("金额至少10，排除退款", "金额至少10", exceptions=("退款",)),
        _condition("仅限会员，排除退款", "排除会员", expected=_INVERTED),
        _condition("金额至少10，数量至少10", "金额至少10，单价至少10", expected=_DRIFT),
        _condition(
            "金额至少10，排除退款",
            "金额至少10，排除退款",
            literal="金额至少10",
            conditions=("金额至少10",),
            exceptions=("排除退款",),
        ),
        _condition(
            "仅限会员，排除退款",
            "仅限会员，排除退款",
            literal="仅限会员",
            conditions=("仅限会员",),
            exceptions=("排除退款",),
        ),
        _condition(
            "仅限会员，排除退款", "仅限会员", conditions=("仅限会员",), exceptions=("退款",)
        ),
        _period(
            "自2025-12-24起",
            expected=_TEMPORAL,
            literal="2025-12-24",
            interval=(None, "2025-12-24"),
        ),
        _period("截至2025-12-24", expected=_TEMPORAL, interval=("2025-12-24", None)),
        _period(
            "2025-01-01 .. 2025-06-30",
            "2025-06-30 .. 2025-01-01",
            expected=_TEMPORAL,
            literal="2025-01-01",
        ),
        _period("2025-01-01 .. 2025-06-30", "2025-01-01 .. 2025-06-30"),
        _period("effective from 2025-12-24", "through 2025-12-24", expected=_TEMPORAL),
        _period("starting 2025-12-24", "自2025-12-24起"),
        _period("until 2025-12-24", "截止2025-12-24"),
        _period("before 2025-12-24", expected=_TEMPORAL, interval=("2025-12-24", None)),
        _period(
            "2025-01-01 .. 2025-06-30",
            expected=_TEMPORAL,
            literal="2025-06-30",
            interval=("2025-06-30", "2025-01-01"),
        ),
        ("UNIT", "10%", "%", dict(assertion="10%"), None),
        ("UNIT", "金额单位为元", None, dict(unit="元"), None),
        ("UNIT", "金额 单位 为 元", None, dict(unit="元"), None),
        ("UNIT", "金额 单位 为 元", "元", dict(unit="美元"), _DRIFT),
    ],
)
def test_stage2_bound_dimensions(kind, original, literal, candidate, expected):
    linked = SemanticClaimView(
        **(dict(statement_type="boundary", assertion="statement") | candidate)
    )
    codes = _binding_codes(kind, original, [linked], literal=literal)
    assert codes == ([expected] if expected else [])


def test_reference_obligation_rejects_drift_with_adjacent_skip():
    linked = [
        SemanticClaimView("reference", "详见附录乙"),
        SemanticClaimView("skip", "附录甲"),
    ]
    assert _binding_codes("REFERENCE", "详见附录甲", linked, literal="附录甲") == [_MISSING]


def test_symbolic_comparisons_bound_separately_by_literal():
    src = "金额>=下限，数量<=上限"
    claims = [SemanticClaimView("boundary", part) for part in src.split("，")]
    for claim, literal in zip(claims, ("下限", "上限"), strict=True):
        assert not _binding_codes("FACT", src, [claim], literal=literal, related=claims)


def test_symbolic_comparison_scaling_stays_linear_both_directions(monkeypatch):
    from semantica_agent.semantic_audit import binding

    orig_fn = binding._non_ascii_operand_matches
    for a, c in (
        ("金额>=下限{i}", "金额>=下限{i}时"),
        ("金额>=下限{i}时", "金额>=下限{i}"),
        ("金额>=下限{i}", "总金额>=下限{i}"),
        ("金额{i}时>=下限", "金额{i}>=下限"),
        ("金额{i}+税>=下限", "金额{i}+税>=下限时"),
        ("金额{i}+税>=下限时", "金额{i}+税>=下限"),
        ("金额>=limit{i}", "总金额>=limit{i}"),
        ("金额>=下限{i:03d}", "金额>=下限{i:03d}时"),
        ("金额>=下限{i:03d}时", "金额>=下限{i:03d}"),
    ):
        counts = []
        for n in (90, 180, 360):
            calls = [0]

            def counted(expected, actual, _c=calls):
                _c[0] += 1
                return orig_fn(expected, actual)

            monkeypatch.setattr(binding, "_non_ascii_operand_matches", counted)
            source = "；".join(a.format(i=i) for i in range(n))
            cand = "；".join(c.format(i=i) for i in range(n))
            assert not _binding_codes("FACT", source, [SemanticClaimView("boundary", cand)])
            counts.append(calls[0])
        assert counts[0] > 0 and counts[2] <= counts[0] * 5, (a, c, counts)

    class CountStr(str):
        reads = 0

        def __iter__(self):
            for ch in super().__iter__():
                CountStr.reads += 1
                yield ch

    read_counts = []
    for length in (90, 180, 360):
        CountStr.reads = 0
        ac = binding._build_ac({"甲" * (length - 1): [("x", "y", False)]})
        assert len(binding._ac_substring_buckets(ac, CountStr("甲" * length))) == 2
        read_counts.append(CountStr.reads)
    assert read_counts[0] > 0 and read_counts[2] <= read_counts[0] * 5, read_counts

    src = "金额>=下限；（收入+补贴）×2>=10"
    split_claims = [SemanticClaimView("boundary", part) for part in src.split("；")]
    assert not _binding_codes("FACT", src, split_claims, related=split_claims)
    for broken_pair in (("金额>=（", "下限）"), ("金额>=(", "下限)"), ("金额", "不低于下限")):
        broken = [SemanticClaimView("boundary", part) for part in broken_pair]
        assert _binding_codes("FACT", "金额>=下限", broken, related=broken) == [_DRIFT]


def test_formula_ast_preserves_grouping_order_and_multiplicity():
    assert parse_formula_ast("a + b × c") == parse_formula_ast("c * b + a")
    assert parse_formula_ast("a + b × c") != parse_formula_ast("(a + b) * c")
    assert parse_formula_ast("甲÷乙÷丙") == parse_formula_ast("(甲/乙)/丙")
    assert parse_formula_ast("甲÷乙÷丙") != parse_formula_ast("甲/(乙/丙)")
    assert parse_formula_ast("F(x)+F(x)") != parse_formula_ast("F(x)")
    assert parse_formula_ast("F(x,y)") != parse_formula_ast("F(y,x)")
    assert parse_formula_ast("F(2025-01-01)") == ("call", "f", (("value", "2025-01-01"),))
    assert parse_formula_ast("F(x) and G(y)") is None
    assert parse_formula_ast("a + (b -") is None


def test_separate_formula_obligations_cover_the_same_evidence():
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, "F(x) and G(y)")
    claims = [SemanticClaimView("formula", "statement", formula=f) for f in ["F(x)", "G(y)"]]
    for literal_mode in (True, False):
        for i, c in enumerate(claims):
            obligation = ObligationItem(
                id=str(i),
                kind="FORMULA",
                polarity="REQUIRED",
                source_span=evidence.text,
                value_or_operator=c.formula if literal_mode else None,
            )
            assert not validate_semantic_binding(obligation, [c], evidence, related_claims=claims)
    assert parse_formula_ast("status = 1", allow_assignment=True) is None
    assert structured_defects("COUNT(status = 1)", "COUNT(flag = 1)")


def test_stage2_wire_diagnostics_hide_untrusted_values():
    from semantica_agent.modules.distillation.semantic_wire import Stage2ExtractWireV3

    for field, value, reason in (
        (
            "physical_evidence",
            [{"claim_index": "secret"}],
            "schema:int_type:physical_evidence.claim_index",
        ),
        ("pending", [{"source_id": "secret"}], "schema:missing:pending.reason"),
        (
            "unresolved_subterms",
            [{"source_id": "secret"}],
            "schema:missing:unresolved_subterms.term",
        ),
    ):
        with pytest.raises(ValidationError) as error:
            Stage2ExtractWireV3.model_validate({"claims": [], field: value})
        assert classify_validation_error(error.value) == reason
        assert "secret" not in str(error.value)
    for tag in ("INVALID_CLAIM_INDEX", "INVALID_PENDING"):
        assert classify_validation_error(ValueError(tag)) == tag.lower()


def test_schema_diagnostics():
    from semantica_agent.semantic_audit.contracts import InventoryResponse

    for data, expected in [
        ({}, "schema:missing:inventories"),
        (
            {"inventories": [{"source_id": "s", "obligations": [{}] * 129}]},
            "schema:too_long:inventories.obligations",
        ),
        ({"inventories": [], "private_ascii_key": "private text"}, "schema:extra_forbidden"),
        ({"inventories": [], "mention_role": "private text"}, "schema:extra_forbidden"),
    ]:
        with pytest.raises(ValidationError) as error:
            InventoryResponse.model_validate(data)
        assert classify_validation_error(error.value) == expected


@pytest.mark.parametrize(
    "message,reason",
    [
        ("模型响应超过传输上限", "output_limit:wire_bytes"),
        ("模型响应触发长度截断", "output_limit:finish_reason_length"),
        ("模型输出超出预留上限", "output_limit:completion_tokens"),
        ("模型响应超过配置的字节上限", "output_limit:content_bytes"),
        ("private detail", "budget_error"),
    ],
)
def test_response_budget_diagnostics(message, reason):
    from semantica_agent.modules.distillation.synthesis import ResponseBudgetError
    from semantica_agent.request_budget import BudgetError

    assert classify_validation_error(ResponseBudgetError(message)) == reason
    assert classify_validation_error(BudgetError(message)) == reason


def test_extract_usage_metrics():
    usage = dict(
        prompt_tokens=0,
        completion_tokens=5,
        reasoning_tokens=1,
        completion_tokens_details=dict(reasoning_tokens=3, text="private"),
    )
    assert extract_usage_metrics(
        usage, finish_reason="stop", content_bytes=6, wire_bytes=40
    ) == dict(
        prompt_tokens=0,
        completion_tokens=5,
        reasoning_tokens=3,
        finish_reason="stop",
        content_bytes=6,
        wire_bytes=40,
    )
    assert extract_usage_metrics(
        dict(
            completion_tokens_details=None,
            reasoning_tokens=2,
            prompt_tokens=True,
            completion_tokens="secret",
        ),
        finish_reason="private",
        content_bytes=-1,
    ) == {"reasoning_tokens": 2}
    assert extract_usage_metrics(None) == {}


def audit(verdict="PASS", **kwargs):
    return SemanticAuditResponse(verdicts=[dict(source_id="a", verdict=verdict, **kwargs)])


def test_quorum_never_ignores_an_independent_verifier():
    advice = AuditDefect(code="WORDING_VARIATION", severity="ADVISORY")
    votes = {1: audit(defects=[advice])}

    def decision():
        return evaluate_quorum(["a"], votes, required_verifiers=(1, 2))

    assert decision().blocking_source_ids == {"a"}
    votes[2] = audit("INCOMPLETE")
    assert decision().blocking_source_ids == {"a"}
    votes[2] = audit()
    assert decision().accepted_source_ids == {"a"}
    votes[2] = audit("FAIL_REPAIRABLE", repair_hints=["补齐条件"])
    assert decision().repair_hints_by_source["a"] == ["补齐条件"]
    votes[1] = audit("FAIL_BLOCKING")
    assert decision().blocking_source_ids == {"a"}
    with pytest.raises(ValidationError):
        audit(extra=True)
    with pytest.raises(ValidationError):
        AuditDefect(code="NEGATION_INVERSION", severity="ADVISORY")


@pytest.mark.parametrize("status", [None, "MISSING", "DISTORTED"])
def test_pass_cannot_override_blind_obligations(status):
    inventory = SourceObligationInventory(
        source_id="a",
        obligations=[
            ObligationItem(id="o", kind="EXCEPTION", polarity="EXCLUDED", source_span="测试单除外")
        ],
    )
    rows = [dict(obligation_id="o", disposition=status)] if status else []
    result = evaluate_quorum(
        ["a"],
        {1: audit(dispositions=rows)},
        required_verifiers=(1,),
        inventories_by_verifier={1: [inventory]},
    )
    assert result.repairable_source_ids == {"a"}
    assert result.defects_by_source["a"][0].severity == "SUBSTANTIVE"


@pytest.mark.parametrize(
    "text,changed",
    [
        ("金额 > 100", "金额 >= 100"),
        ("x NOT IN (1)", "x IN (1)"),
        ("combine(a,b)", "combine(b,a)"),
        ("custom(x)", "different(x)"),
        ("SUM(x) / COUNT(y)", "AVG(x) / COUNT(y)"),
        ("ROUND(SUM(x), 2)", "ROUND(AVG(x), 2)"),
        ("SUM(x)", "AVG(x)"),
        ("比例 < 5%", "比例 < 5"),
        ("2026-01-01 至 2026-02-01", "2026-01-01"),
    ],
)
def test_explicit_drift(text, changed):
    assert structured_defects(text, changed)
    assert not structured_defects(text, text)
    validate_quote({"text": text}, text)
    with pytest.raises(ValueError):
        validate_quote({"text": text}, changed + "!")


def test_many_to_many_links_and_exact_frozen_coverage():
    from test_semantic_pipeline import reply

    from semantica_agent.modules.distillation.evidence_identity import evidence_fingerprint
    from semantica_agent.modules.distillation.semantic_verify import validate_primary_v2

    anchor = dict(
        project_id="p",
        doc_id="a",
        version_id="v",
        parser_version="1",
        section_id="s",
        start_line=1,
        end_line=1,
    )
    text = "有效订单须出票，测试单除外。"
    source = dict(
        id=evidence_fingerprint(anchor, text),
        anchor=anchor,
        text=text,
        mentions=[dict(mention_id=m) for m in ["m1", "m2"]],
    )
    answer = reply(dict(sources=[source]))
    first = answer["core_definitions"][0]
    first["mention_ids"] = ["m1", "m2"]
    first["rule"]["assertion"] = "排除测试单后的出票订单"
    second = dict(first, id="r1", mention_ids=["m1"], rule=dict(first["rule"], assertion="已出票"))
    answer["core_definitions"].append(second)
    answer["source_coverage"][0]["rule_ids"].append("r1")

    def validate():
        return validate_primary_v2("有效订单", [source], answer)

    assert len(validate().core_definitions) == 2
    for ids in (["m1"], ["m2", "unknown"], []):
        first["mention_ids"] = ids
        with pytest.raises(ValueError):
            validate()
    first["mention_ids"] = ["m2"]
    second["quote"] = "伪造片段"
    with pytest.raises(ValueError):
        validate()
    second["quote"] = text
    answer["source_coverage"].clear()
    with pytest.raises(ValueError):
        validate()


def test_deterministic_defect_cannot_be_voted_away():
    defect = AuditDefect(code="TEMPORAL_DRIFT", severity="SUBSTANTIVE")
    result = evaluate_quorum(
        ["a"], {1: audit()}, required_verifiers=[1], deterministic_defects_by_source={"a": [defect]}
    )
    assert result.repairable_source_ids == {"a"}


def test_public_prose_isolated():
    import subprocess
    import sys

    from semantica_agent.semantic_audit.contracts import PhysicalEvidenceItem
    from semantica_agent.semantic_audit.grounding import physical_identifiers

    assert not validate_public_content(["仅统计已支付订单，退款除外。"])
    assert not validate_public_content(
        ["指标编码 METRIC-ORDER-FEE-001，采用 UTF-8 与 ISO-8601 格式。"]
    )
    for text in (
        "cat.db.events",
        "status = 'ok'",
        "SUM(cost)",
        "列 Ｂｉｚ＿Ｋｅｙ",
        "a - 1",
        "amount-1",
        "A-1",
        "AMOUNT-1",
        "A - 1",
        "COL_A-1",
        "METRIC-BIZ_KEY-001",
    ):
        # Wave E permits physical terms. A-zone provenance remains private.
        assert validate_public_content([text], restricted_identifiers=["biz_key"]) == []
        assert validate_public_content([text, "a_zone/internal.md"]) == ["PHYSICAL_LEAK"]
    assert "SENSITIVE_CONTENT" in validate_public_content(
        ["毛利 = 收入 - sk-1234567890abcdef"], allow_business_equation=True
    )
    assert validate_public_content(["status = 'ok'"], allow_business_equation=True) == []
    assert not validate_public_content(["毛利 = 收入 - 成本"], allow_business_equation=True)
    bad_item = PhysicalEvidenceItem(
        candidate_id="c1",
        formula="SELECT (((",
        formula_span="SELECT (((",
        source_tables=["db.tbl"],
    )
    with pytest.raises(ValueError):
        physical_identifiers(bad_item)
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, semantica_agent.semantic_audit.grounding as g; "
            "bad = ('sqlalchemy', 'semantica_agent.modules'); "
            "assert not any(m.startswith(bad) for m in sys.modules); "
            "assert g.validate_public_content(['status = 1']) == []; "
            "assert g.validate_public_content(['zone-a/readme']) == ['PHYSICAL_LEAK']",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
