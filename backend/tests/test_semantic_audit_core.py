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
