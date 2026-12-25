import pytest
from pydantic import ValidationError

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
    structured_defects,
    validate_public_content,
    validate_quote,
)
from semantica_agent.semantic_audit.policy import evaluate_quorum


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
    from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
    from semantica_agent.semantic_audit.contracts import ObligationItem
    from semantica_agent.semantic_audit.wire import ResolvedEvidence

    obligation = ObligationItem(
        id="o", kind=kind, polarity="REQUIRED", source_span=original, value_or_operator=literal
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, original)
    linked = SemanticClaimView(**(dict(statement_type="boundary", assertion="changed") | change))
    assert validate_semantic_binding(obligation, [linked], evidence)


def test_semantic_binding_checks_only_the_linked_quantity_on_a_shared_line():
    from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
    from semantica_agent.semantic_audit.contracts import ObligationItem
    from semantica_agent.semantic_audit.wire import ResolvedEvidence

    original = "x >= 10% and y < 30"
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, original)
    obligation = ObligationItem(
        id="o", kind="CONDITION", polarity="REQUIRED", source_span=original, value_or_operator="10"
    )
    linked = SemanticClaimView("filter", "x >= 10%")
    assert not validate_semantic_binding(obligation, [linked], evidence)


@pytest.mark.parametrize(
    "kind,original,literal,candidate,expected",
    [
        ("FORMULA", "甲/(乙+丙)", None, dict(formula="(乙+丙)/甲"), "FORMULA_OR_UNIT_DRIFT"),
        (
            "FORMULA",
            "有效订单 = 甲/(乙+丙)",
            None,
            dict(formula="(乙+丙)/甲"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "有效订单 = 甲/(乙+丙)",
            "甲/(乙+丙)",
            dict(formula="(乙+丙)/甲"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FORMULA", "有效订单 = 甲/(乙+丙)", None, dict(formula="甲/(乙+丙)"), None),
        (
            "FORMULA",
            "有效订单 = 甲/(乙+丙)。",
            None,
            dict(formula="(乙+丙)/甲"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "有效订单 = 甲/(乙+丙)。",
            "甲/(乙+丙)",
            dict(formula="(乙+丙)/甲"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FORMULA", "有效订单 = 10/(乙+丙)", None, dict(formula="10/(乙+丙)"), None),
        ("FORMULA", "有效订单 = 10/(乙+丙)", "10/(乙+丙)", dict(formula="10/(乙+丙)"), None),
        (
            "FORMULA",
            "有效订单 = SUM(a)-SUM(b)",
            None,
            dict(formula="SUM(b)-SUM(a)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FORMULA", "有效订单 = SUM(a)-SUM(b)", None, dict(formula="SUM(a)-SUM(b)"), None),
        ("FORMULA", "甲/(乙+丙)", None, dict(formula="甲*(乙+丙)"), "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "SUM(a)-SUM(b)", None, dict(formula="SUM(b)-SUM(a)"), "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "SUM(a + b)", None, dict(formula="SUM(a+b)"), None),
        ("FORMULA", "SUM(a + b)", None, dict(formula="SUM(b+a)"), None),
        ("FORMULA", "F(a)+G(b)", "F(a)", dict(formula="F(a)"), "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "F(x) and G(y)", "F(x)", dict(formula="F(x)"), "FORMULA_OR_UNIT_DRIFT"),
        (
            "FORMULA",
            "计算方式：汇总(金额)",
            None,
            dict(formula="汇总(数量)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "计算方式：汇总（金额）",
            None,
            dict(formula="汇总（数量）"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FORMULA", "SUM（x）", None, dict(formula="AVG（x）"), "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "sum（x）", None, dict(formula="avg（x）"), "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "SUM（x）", None, dict(formula="AVG(x)"), "FORMULA_OR_UNIT_DRIFT"),
        ("FORMULA", "SUM（x）+COUNT(y)", None, dict(formula="SUM(x)+COUNT(y)"), None),
        ("FACT", "时间筛选（值仅示例）", None, dict(assertion="按时间筛选"), None),
        (
            "FACT",
            "汇总（金额）>=10",
            None,
            dict(assertion="COUNT(id)>=10"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FORMULA", "汇总（金额）+SUM(x)", None, dict(formula="SUM(x)"), "FORMULA_OR_UNIT_DRIFT"),
        (
            "FORMULA",
            "汇总（金额）；COUNT(id)",
            None,
            dict(formula="COUNT(id)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "SUM(x)=AVG(x)；COUNT(id)",
            None,
            dict(formula="AVG(x)；COUNT(id)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "SUM(x)=AVG(x)",
            None,
            dict(formula="AVG(x)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "计算方式：汇总（金额）+SUM(x)",
            None,
            dict(formula="SUM(x)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "计算方式：（汇总（金额））+SUM(x)",
            None,
            dict(formula="SUM(x)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "计算方式：四舍五入（SUM(x)）",
            None,
            dict(formula="SUM(x)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "总额=汇总（金额）；笔数=COUNT(id)",
            None,
            dict(formula="COUNT(id)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "总额=汇总（金额）；笔数=COUNT(id)",
            None,
            dict(formula="汇总(金额)；COUNT(id)"),
            None,
        ),
        (
            "FORMULA",
            "汇总(x)=AVG(x)",
            None,
            dict(formula="AVG(x)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "汇总（金额）=平均（金额）",
            None,
            dict(formula="平均（金额）"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FORMULA",
            "汇总（金额）=平均（金额）",
            None,
            dict(formula="汇总（金额）=平均（金额）"),
            None,
        ),
        (
            "FORMULA",
            "汇总（金额）=平均（金额）",
            "平均（金额）",
            dict(formula="平均（金额）"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FACT", "金额>=下限", None, dict(assertion="下限<=金额"), None),
        ("FACT", "金额>=MIN", None, dict(assertion="金额不低于MAX"), "FORMULA_OR_UNIT_DRIFT"),
        ("FACT", "金额>=MIN", ">=", dict(assertion="金额不低于MAX"), "FORMULA_OR_UNIT_DRIFT"),
        ("FACT", "金额>=MIN", None, dict(assertion="金额不低于MAX时计入"), "FORMULA_OR_UNIT_DRIFT"),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于limits.MAX"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于`limits.MAX`"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于上限"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="limits.MIN<=金额"),
            None,
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="当limits.MIN<=金额"),
            None,
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="limits.MAX<=金额"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "limits.MIN<=金额",
            None,
            dict(assertion="金额不低于limits.MIN"),
            None,
        ),
        (
            "FACT",
            "limits.MIN<=金额",
            None,
            dict(assertion="金额不低于上限"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            None,
            dict(assertion="完成时间不晚于给定时间"),
            None,
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            None,
            dict(assertion="完成时间不晚于2025-12-31"),
            None,
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            None,
            dict(assertion="完成时间不晚于2026-12-31"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            None,
            dict(assertion="完成时间不晚于2026-12-31，金额不超过上限"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="limits.MIN （x）不高于金额"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额大于或等于下限"),
            None,
        ),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额>=下限", exceptions=("下限小于或等于金额时除外",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            None,
            dict(assertion="完成时间不早于2025-12-31"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            None,
            dict(assertion="完成时间不早于给定时间"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            "2025-12-31",
            dict(assertion="完成时间不早于给定时间"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            None,
            dict(assertion="完成时间不早于给定时间，金额不超过10"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            "2025-12-31",
            dict(assertion="完成时间不早于给定时间，金额不超过10"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "finished_time <= STR_TO_TIME('2025-12-31', '%Y-%m-%d')",
            None,
            dict(assertion="完成时间不早于给定时间，金额不超过上限"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于（limits.MIN）*2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于limits.MIN（x）"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于limits.MIN （x）"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于limits.MIN*2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于limits.MIN * 2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于limits.MIN * -2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额不低于limits.MIN * +2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=MIN",
            None,
            dict(assertion="金额不低于MIN(x)"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额不低于下限*2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=(A+B)*C",
            None,
            dict(assertion="金额不低于A+B*C"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=(A+B)*C",
            None,
            dict(assertion="金额不低于(A+B)*C"),
            None,
        ),
        (
            "FACT",
            "金额>=(limits.MIN)",
            None,
            dict(assertion="金额不超过上限"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="(limits.MIN)<=金额"),
            None,
        ),
        (
            "FACT",
            "金额>=limits.MIN",
            None,
            dict(assertion="金额＞＝limits.MIN"),
            None,
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则(旧).md)",
            None,
            dict(statement_type="reference", assertion="详见甲/规则(旧).md"),
            None,
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见其他规则.md"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见其他规则(旧).md"),
            "MISSING_OBLIGATION",
        ),
        ("FACT", "金额>=10", ">=", dict(assertion="金额>=10"), None),
        ("FACT", "金额>=下限", ">=", dict(assertion="金额不低于上限"), "FORMULA_OR_UNIT_DRIFT"),
        ("FACT", "金额>=下限", "下限", dict(assertion="金额不低于"), "FORMULA_OR_UNIT_DRIFT"),
        ("FACT", "日期早于10", None, dict(assertion="日期不早于10"), "FORMULA_OR_UNIT_DRIFT"),
        (
            "FACT",
            "日期早于2026-01-01",
            None,
            dict(assertion="日期不早于2026-01-01"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FACT", "实际金额>=下限且金额<=上限", "金额", dict(assertion="金额<=上限"), None),
        (
            "REFERENCE",
            "详见[规则](甲/常见规则.md)",
            None,
            dict(statement_type="reference", assertion="详见甲/常见规则.md"),
            None,
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见乙甲/规则.md"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见乙/甲/规则.md"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见../甲/规则.md"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见/乙/规则.md"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[甲](a.md)和[乙](b.md)",
            None,
            dict(statement_type="reference", assertion="详见[甲](b.md)和[乙](a.md)"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见./甲/规则.md"),
            None,
        ),
        ("UNIT", "金额>=下限，单位为元", "元", dict(assertion="单位为元", unit="元"), None),
        ("FACT", "金额>=下限且数量<=上限", "上限", dict(assertion="数量<=上限"), None),
        (
            "FACT",
            "金额>=下限且数量<=上限",
            "上限",
            dict(assertion="金额>=下限"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=下限且数量<=上限",
            "上限",
            dict(assertion="数量>=上限"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FACT", "金额>=下限，已付款", "已付款", dict(assertion="已付款"), None),
        ("FACT", "金额>=下限，数量<=下限值", "下限", dict(assertion="金额>=下限"), None),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见甲/规则.md"),
            None,
        ),
        (
            "FACT",
            "已确认的订单计入",
            None,
            dict(assertion="订单计入", exceptions=("已确认除外",)),
            "NEGATION_INVERSION",
        ),
        (
            "REFERENCE",
            "详见[规则](a.md)",
            None,
            dict(statement_type="reference", assertion="statement"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见乙/规则.md"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](a(b(c))d.md)",
            "规则",
            dict(statement_type="reference", assertion="详见[规则](a(b(c))e.md)"),
            "MISSING_OBLIGATION",
        ),
        ("FACT", "完成时间<=给定时间", None, dict(assertion="完成时间不晚于给定时间"), None),
        ("FACT", "日期>=指定时间点", None, dict(assertion="日期不早于指定时间点"), None),
        ("FACT", "数量>=下限", None, dict(assertion="数量不少于下限"), None),
        ("FACT", "数量<=上限", None, dict(assertion="数量不超过上限"), None),
        (
            "FACT",
            "日期>=指定时间点",
            None,
            dict(assertion="日期不晚于指定时间点"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FACT", "数量>=下限", None, dict(assertion="数量不超过下限"), "FORMULA_OR_UNIT_DRIFT"),
        ("FACT", "金额低于下限", None, dict(assertion="金额不低于下限"), "FORMULA_OR_UNIT_DRIFT"),
        ("FACT", "金额不低于下限", None, dict(assertion="金额低于下限"), "FORMULA_OR_UNIT_DRIFT"),
        ("FACT", "金额>=下限", None, dict(assertion="金额不低于上限"), "FORMULA_OR_UNIT_DRIFT"),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额不超过下限", exceptions=("金额不低于下限",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额不超过下限", exceptions=("数量不低于下限",)),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=下限，数量<=上限",
            None,
            dict(assertion="金额不超过下限，数量不少于上限"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=10，数量<=上限",
            None,
            dict(assertion="金额>=10，数量不少于上限"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FACT", "金额>=10元", None, dict(assertion="金额>=10 元"), None),
        ("FACT", "金额>=下限", "下限", dict(assertion="金额不超过下限"), "FORMULA_OR_UNIT_DRIFT"),
        (
            "FACT",
            "金额>=下限1",
            "下限1",
            dict(assertion="金额不超过下限1"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FACT", "金额>=10且数量<=上限", "10", dict(assertion="金额>=10"), None),
        ("FACT", "金额>=10元且数量<=上限", "10元", dict(assertion="金额>=10元"), None),
        ("FACT", "金额>=下限×2", "2", dict(assertion="金额不超过下限×2"), "FORMULA_OR_UNIT_DRIFT"),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额不低于下限（元）×2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额不低于下限 （元）×2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额不低于下限 （人民币(CNY)）×2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额不低于下限 (人民币(CNY))×2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额不低于下限 （人民币(CNY)）（元）×2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "FACT",
            "金额>=下限×2；数量>=2",
            "下限×2",
            dict(assertion="金额不超过下限×2；数量>=2"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        ("FACT", "金额>=10", None, dict(assertion="金额不得低于10"), None),
        ("FACT", "金额不得低于10", None, dict(assertion="金额低于10"), "FORMULA_OR_UNIT_DRIFT"),
        ("FACT", "金额不低于+10", None, dict(assertion="金额低于+10"), "FORMULA_OR_UNIT_DRIFT"),
        ("FACT", "日期>=10", None, dict(assertion="日期不晚于10"), "FORMULA_OR_UNIT_DRIFT"),
        *[
            ("FACT", "金额计入", None, dict(assertion="计入金额", exceptions=(note,)), None)
            for note in ("不满足条件时计入0", "该业务已下线，不适用于当前业务", "时间值仅为示例")
        ],
        (
            "FACT",
            "已确认",
            None,
            dict(assertion="适用范围", exceptions=("已确认",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "已确认",
            None,
            dict(assertion="已确认", exceptions=("已确认",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "已确认",
            None,
            dict(assertion="已确认", exceptions=("已确认除外",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "已确认",
            None,
            dict(assertion="已确认", exceptions=("已确认时除外",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "状态为A",
            None,
            dict(assertion="状态为A", exceptions=("A",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "状态为A",
            None,
            dict(assertion="状态为A", exceptions=("A时除外",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "状态为A",
            None,
            dict(assertion="状态为A", exceptions=("A时除外。",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "状态为甲",
            None,
            dict(assertion="状态为甲", exceptions=("甲时除外。",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "状态为甲",
            None,
            dict(assertion="状态为甲", exceptions=("当甲时除外。",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "金额>=下限",
            None,
            dict(assertion="金额>=下限", exceptions=("下限<=金额",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "状态为A",
            None,
            dict(assertion="状态为A", exceptions=("非A时除外",)),
            None,
        ),
        (
            "FACT",
            "状态为A",
            None,
            dict(assertion="状态为A", exceptions=("非A",)),
            None,
        ),
        (
            "FACT",
            "已确认",
            None,
            dict(assertion="已确认", exceptions=("已确认但未付款",)),
            None,
        ),
        (
            "FACT",
            "已确认",
            None,
            dict(assertion="已确认", conditions=("已确认",), exceptions=("已确认",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "已确认",
            None,
            dict(assertion="已确认", exceptions=("未确认",)),
            None,
        ),
        (
            "FACT",
            "已确认的订单计入",
            None,
            dict(assertion="已确认的订单计入", exceptions=("未确认的订单不计入",)),
            None,
        ),
        (
            "FACT",
            "历史上针对特定客户收取的服务费；该业务已下线，保留用于历史利润回溯。",
            None,
            dict(
                assertion="历史上针对特定客户收取的服务费，该业务已下线，保留用于历史利润回溯。",
                exceptions=("该业务已下线，不适用于当前业务，仅保留用于历史利润回溯。",),
            ),
            None,
        ),
        (
            "FACT",
            "已确认，已付款",
            None,
            dict(assertion="已付款", exceptions=("已确认",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "已确认、已付款",
            None,
            dict(assertion="已付款", exceptions=("已确认",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "已确认且已付款",
            None,
            dict(assertion="已付款", exceptions=("已确认",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "已确认的订单计入",
            None,
            dict(assertion="订单计入", exceptions=("已确认",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "已确认，已付款",
            None,
            dict(assertion="规则", exceptions=("已确认", "已付款")),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "金额计入",
            None,
            dict(assertion="规则", exceptions=("金额计入",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "active",
            None,
            dict(assertion="all records", exceptions=("active",)),
            "NEGATION_INVERSION",
        ),
        (
            "FACT",
            "include members",
            None,
            dict(assertion="rule", exceptions=("include members",)),
            "NEGATION_INVERSION",
        ),
        ("FACT", "only A", None, dict(assertion="only A", exceptions=("late payment",)), None),
        ("FACT", "金额>=10", None, dict(assertion="金额>=10", exceptions=("数量>=10",)), None),
        ("FACT", "金额>=10", None, dict(exceptions=("金额至少10",)), "NEGATION_INVERSION"),
        ("FACT", "only A", None, dict(exceptions=("a",)), "NEGATION_INVERSION"),
        ("FACT", "已确认", None, dict(statement_type="exception"), "NEGATION_INVERSION"),
        (
            "REFERENCE",
            "见附录",
            None,
            dict(statement_type="reference", assertion="详见附录说明"),
            None,
        ),
        (
            "REFERENCE",
            "结构关系见[规则说明](../规则说明.md)。",
            "见[规则说明](../规则说明.md)",
            dict(statement_type="reference", assertion="结构关系见规则说明。"),
            None,
        ),
        (
            "REFERENCE",
            "详见[规则](附录甲.md)",
            None,
            dict(statement_type="reference", assertion="详见[规则](附录乙.md)"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](附录甲.md)",
            "规则",
            dict(statement_type="reference", assertion="详见[规则](附录乙.md)"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](甲/规则.md)",
            None,
            dict(statement_type="reference", assertion="详见[规则](乙/规则.md)"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](Rules.md)",
            None,
            dict(statement_type="reference", assertion="详见[规则](rules.md)"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](a(b)c.md)",
            "规则",
            dict(statement_type="reference", assertion="详见[规则](a(b)d.md)"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见[规则](附录甲.md)",
            None,
            dict(statement_type="reference", assertion="详见规则，附录乙"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见附录甲",
            "附录甲",
            dict(statement_type="reference", assertion="详见附录乙", scope="附录甲"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "见附录",
            None,
            dict(statement_type="reference", assertion="statement"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见附录甲",
            "附录甲",
            dict(statement_type="reference", assertion="详见附录乙"),
            "MISSING_OBLIGATION",
        ),
        (
            "REFERENCE",
            "详见附录 2",
            None,
            dict(statement_type="reference", assertion="详见附录 3"),
            "MISSING_OBLIGATION",
        ),
        ("REFERENCE", "见附录", None, dict(statement_type="skip"), "MISSING_OBLIGATION"),
        ("FACT", "已确认", None, dict(statement_type="reference"), "MISSING_OBLIGATION"),
        ("CONDITION", "已确认", None, dict(statement_type="reference"), "CLASSIFICATION_LOSS"),
        ("CONDITION", "仅限会员", None, dict(assertion="排除会员"), "NEGATION_INVERSION"),
        (
            "CONDITION",
            "仅限会员",
            None,
            dict(conditions=("已确认",), exceptions=("会员",)),
            "NEGATION_INVERSION",
        ),
        (
            "CONDITION",
            "仅限会员",
            None,
            dict(conditions=("仅限会员",), exceptions=("其他情况",)),
            None,
        ),
        ("CONDITION", "金额至少10", None, dict(assertion="排除金额至少10"), "NEGATION_INVERSION"),
        ("CONDITION", "金额至少10", None, dict(assertion="数量至少10"), "FORMULA_OR_UNIT_DRIFT"),
        ("CONDITION", "金额至少10", None, dict(assertion="订单金额 >= 10"), None),
        ("CONDITION", "金额至少10，数量小于10", "金额至少10", dict(assertion="金额不低于10"), None),
        ("CONDITION", "金额至少10，数量小于10", "10", dict(assertion="数量小于10"), None),
        (
            "CONDITION",
            "金额至少10，数量小于10",
            None,
            dict(assertion="金额小于10，数量至少10"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "CONDITION",
            "金额至少10，数量小于20",
            None,
            dict(assertion="金额小于10，数量至少20"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "CONDITION",
            "金额至少10，排除退款",
            None,
            dict(assertion="排除金额至少10"),
            "NEGATION_INVERSION",
        ),
        (
            "CONDITION",
            "金额至少10，排除退款",
            None,
            dict(assertion="金额至少10", exceptions=("退款",)),
            None,
        ),
        (
            "CONDITION",
            "仅限会员，排除退款",
            None,
            dict(assertion="排除会员"),
            "NEGATION_INVERSION",
        ),
        (
            "CONDITION",
            "金额至少10，数量至少10",
            None,
            dict(assertion="金额至少10，单价至少10"),
            "FORMULA_OR_UNIT_DRIFT",
        ),
        (
            "CONDITION",
            "金额至少10，排除退款",
            "金额至少10",
            dict(
                assertion="金额至少10，排除退款",
                conditions=("金额至少10",),
                exceptions=("排除退款",),
            ),
            None,
        ),
        (
            "CONDITION",
            "仅限会员，排除退款",
            "仅限会员",
            dict(
                assertion="仅限会员，排除退款",
                conditions=("仅限会员",),
                exceptions=("排除退款",),
            ),
            None,
        ),
        (
            "CONDITION",
            "仅限会员，排除退款",
            None,
            dict(assertion="仅限会员", conditions=("仅限会员",), exceptions=("退款",)),
            None,
        ),
        (
            "PERIOD",
            "自2025-12-24起",
            "2025-12-24",
            dict(interval=(None, "2025-12-24")),
            "TEMPORAL_DRIFT",
        ),
        ("PERIOD", "截至2025-12-24", None, dict(interval=("2025-12-24", None)), "TEMPORAL_DRIFT"),
        (
            "PERIOD",
            "2025-01-01 .. 2025-06-30",
            "2025-01-01",
            dict(assertion="2025-06-30 .. 2025-01-01"),
            "TEMPORAL_DRIFT",
        ),
        (
            "PERIOD",
            "2025-01-01 .. 2025-06-30",
            None,
            dict(assertion="2025-01-01 .. 2025-06-30"),
            None,
        ),
        (
            "PERIOD",
            "effective from 2025-12-24",
            None,
            dict(assertion="through 2025-12-24"),
            "TEMPORAL_DRIFT",
        ),
        ("PERIOD", "starting 2025-12-24", None, dict(assertion="自2025-12-24起"), None),
        ("PERIOD", "until 2025-12-24", None, dict(assertion="截止2025-12-24"), None),
        (
            "PERIOD",
            "before 2025-12-24",
            None,
            dict(interval=("2025-12-24", None)),
            "TEMPORAL_DRIFT",
        ),
        (
            "PERIOD",
            "2025-01-01 .. 2025-06-30",
            "2025-06-30",
            dict(interval=("2025-06-30", "2025-01-01")),
            "TEMPORAL_DRIFT",
        ),
        ("UNIT", "10%", "%", dict(assertion="10%"), None),
        ("UNIT", "金额单位为元", None, dict(unit="元"), None),
        ("UNIT", "金额 单位 为 元", None, dict(unit="元"), None),
        ("UNIT", "金额 单位 为 元", "元", dict(unit="美元"), "FORMULA_OR_UNIT_DRIFT"),
    ],
)
def test_stage2_bound_dimensions(kind, original, literal, candidate, expected):
    from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
    from semantica_agent.semantic_audit.contracts import ObligationItem
    from semantica_agent.semantic_audit.wire import ResolvedEvidence

    obligation = ObligationItem(
        id="o", kind=kind, polarity="REQUIRED", source_span=original, value_or_operator=literal
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, original)
    linked = SemanticClaimView(
        **(dict(statement_type="boundary", assertion="statement") | candidate)
    )
    defects = validate_semantic_binding(obligation, [linked], evidence)
    assert [d.code for d in defects] == ([expected] if expected else [])


def test_reference_obligation_rejects_drift_with_adjacent_skip():
    from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
    from semantica_agent.semantic_audit.contracts import ObligationItem
    from semantica_agent.semantic_audit.wire import ResolvedEvidence

    obligation = ObligationItem(
        id="o",
        kind="REFERENCE",
        polarity="REQUIRED",
        source_span="详见附录甲",
        value_or_operator="附录甲",
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, "详见附录甲")
    linked = [
        SemanticClaimView("reference", "详见附录乙"),
        SemanticClaimView("skip", "附录甲"),
    ]
    assert [d.code for d in validate_semantic_binding(obligation, linked, evidence)] == [
        "MISSING_OBLIGATION"
    ]


def test_symbolic_comparisons_bound_separately_by_literal():
    from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
    from semantica_agent.semantic_audit.contracts import ObligationItem
    from semantica_agent.semantic_audit.wire import ResolvedEvidence

    src = "金额>=下限，数量<=上限"
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, src)
    claims = [SemanticClaimView("boundary", part) for part in src.split("，")]
    for claim, literal in zip(claims, ("下限", "上限"), strict=True):
        ob = ObligationItem(
            id="o", kind="FACT", polarity="REQUIRED", source_span=src, value_or_operator=literal
        )
        assert not validate_semantic_binding(ob, [claim], evidence, related_claims=claims)


def test_symbolic_comparison_scaling_stays_linear_both_directions(monkeypatch):
    from semantica_agent.semantic_audit import binding
    from semantica_agent.semantic_audit.contracts import ObligationItem
    from semantica_agent.semantic_audit.wire import ResolvedEvidence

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
            ob = ObligationItem(id="o", kind="FACT", polarity="REQUIRED", source_span=source)
            ev = ResolvedEvidence("s", "p", 1, 1, None, None, source)
            claim = binding.SemanticClaimView("boundary", cand)
            assert not binding.validate_semantic_binding(ob, [claim], ev)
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
    ev = ResolvedEvidence("s", "p", 1, 1, None, None, src)
    split_claims = [
        binding.SemanticClaimView("boundary", "金额>=下限"),
        binding.SemanticClaimView("boundary", "（收入+补贴）×2>=10"),
    ]
    assert not binding.validate_semantic_binding(
        ObligationItem(id="o", kind="FACT", polarity="REQUIRED", source_span=src),
        split_claims,
        ev,
        related_claims=split_claims,
    )
    for broken_pair in (("金额>=（", "下限）"), ("金额>=(", "下限)"), ("金额", "不低于下限")):
        ev_broken = ResolvedEvidence("s", "p", 1, 1, None, None, "金额>=下限")
        broken_claims = [binding.SemanticClaimView("boundary", part) for part in broken_pair]
        assert [
            d.code
            for d in binding.validate_semantic_binding(
                ObligationItem(id="o", kind="FACT", polarity="REQUIRED", source_span="金额>=下限"),
                broken_claims,
                ev_broken,
                related_claims=broken_claims,
            )
        ] == ["FORMULA_OR_UNIT_DRIFT"]


def test_formula_ast_preserves_grouping_order_and_multiplicity():
    from semantica_agent.semantic_audit.grounding import parse_formula_ast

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
    from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
    from semantica_agent.semantic_audit.contracts import ObligationItem
    from semantica_agent.semantic_audit.grounding import parse_formula_ast
    from semantica_agent.semantic_audit.wire import ResolvedEvidence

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
        assert validate_public_content([text], restricted_identifiers=["biz_key"])
    assert "SENSITIVE_CONTENT" in validate_public_content(
        ["毛利 = 收入 - sk-1234567890abcdef"], allow_business_equation=True
    )
    assert validate_public_content(["status = 'ok'"], allow_business_equation=True) == [
        "PHYSICAL_LEAK"
    ]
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
            "assert g.validate_public_content(['status = 1']) == ['PHYSICAL_LEAK']",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
