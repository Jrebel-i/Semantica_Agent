"""Exercise the Map boundary using synthetic frozen anchors and model JSON."""

import pytest

from semantica_agent.modules.distillation.evidence_identity import Rule, evidence_fingerprint
from semantica_agent.modules.distillation.semantic_extract import (
    canonical_rule_for_agreement,
    stage2_agreement_key,
    validate_extract,
)

TARGET = "有效订单"


def source(text="有效订单需已出票且非测试单。", line=2, **metadata):
    anchor = dict(
        project_id="p",
        doc_id="orders",
        version_id="1",
        parser_version="v1",
        section_id="s",
        start_line=line,
        end_line=line,
        start_offset=None,
        end_offset=None,
    )
    mention = (
        dict(
            mention_id=f"m{line}",
            business_domain="机票",
            applicable_scope="运营订单",
            effective_from="2025-01-01",
            effective_to=None,
            mention_role="primary_def",
            unresolved_terms=[],
        )
        | metadata
    )
    return dict(id=evidence_fingerprint(anchor, text), text=text, anchor=anchor, mentions=[mention])


def claim(s, key="r1", **changes):
    rule = (
        dict(
            target=TARGET,
            business_domain="机票",
            object="订单",
            applicable_scope="运营订单",
            effective_from="2025-01-01",
            effective_to=None,
            statement_type="definition",
            assertion=s["text"],
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=["非测试单"],
        )
        | changes
    )
    return dict(id=key, source_id=s["id"], quote=s["text"], rule=rule)


def batch(*entries):
    links = {}
    for e in entries:
        links.setdefault(e["source_id"], []).append(e["id"])
    return dict(
        core_definitions=list(entries),
        formulas_and_grains=[],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
        source_coverage=[dict(source_id=s, rule_ids=ids) for s, ids in links.items()],
    )


@pytest.mark.parametrize(
    "expression,operand",
    [
        ("SUM(net_profit_cny)", "net_profit_cny"),
        ("COUNT(DISTINCT order_id)", "order_id"),
        ("avg(price)", "price"),
        ("MAX(a.b)", "a.b"),
        ("MIN(cost + tax)", "cost"),
    ],
)
def test_audited_standalone_aggregate(expression, operand):
    from test_cross_doc_migration import audit_statements, statement

    item = statement(expression, "formula")
    item.update(normalized_term=TARGET, applicable_scope="运营订单", effective_from="2025-01-01")
    result = audit_statements(expression, [item], [item])
    assert not result["verification_diffs"]
    s = source(expression)
    s["mentions"] = [dict(result["verified_mentions"][0], mention_id="m")]
    x = claim(s, object=TARGET, statement_type="formula", formula=expression, exceptions=[])
    answer = batch(x) | dict(core_definitions=[], formulas_and_grains=[x])
    assert not validate_extract(TARGET, [s], answer)[1]
    x["rule"]["object"] = operand
    assert validate_extract(TARGET, [s], answer)[1]
    x["rule"]["object"] = TARGET
    s["mentions"][0]["normalized_term"] = "其他"
    assert validate_extract(TARGET, [s], answer)[1]


CASE_SQL = (
    "SUM(CASE WHEN product_type IN ('A', 'B') AND status IN (100, 200) "
    "AND (group_code = 'G1' OR group_code <> 'G2') AND score >= 1 AND score <= 10 "
    "AND category NOT IN ('X', 'Y') THEN amount_cny - cost ELSE 0 END)"
)


def formula_batch(expression, **changes):
    s = source(expression, mention_role="formula", statement_type="formula", normalized_term=TARGET)
    rule = dict(statement_type="formula", object=TARGET, formula=expression, exceptions=[])
    x = claim(s, **(rule | changes))
    return s, batch(x) | dict(core_definitions=[], formulas_and_grains=[x])


@pytest.mark.parametrize(
    "expression",
    [
        CASE_SQL,
        f"{TARGET} = {CASE_SQL}",
        "SUM(CASE WHEN NOT (x != 0) THEN y / 2 WHEN x < 1 THEN -y ELSE 0 END)",
        "COUNT(DISTINCT order_id)",
        "SUM((amount - cost) * 2)",
        "SUM(CASE WHEN status = 1 THEN amount ELSE 0 END * rate)",
        "SUM(CASE WHEN x = 1 THEN y ELSE 0 END) + 1",
        "SUM(ax) / NULLIF(SUM(bx), 0)",
        "ROUND(COALESCE(SUM(ax), 0), 2)",
    ],
)
def test_formula_preserves_complete_sql(expression):
    s, answer = formula_batch(expression)
    rules, pending = validate_extract(TARGET, [s], answer)
    assert not pending
    assert rules[s["id"]][0].formula == expression


@pytest.mark.parametrize(
    "expression",
    [
        "SUM(amount=price)",
        "SUM(a>10)",
        "SUM(a) > 10",
        "SUM(a) - cost",
        "SUM(a,)",
        "SUM(CASE WHEN x > 0 THEN y END",
        "SUM(CASE WHEN x > 0 THEN y END)",
        "SUM(CASE WHEN x > 0 y ELSE 0 END)",
        "SUM(CASE WHEN THEN y ELSE 0 END)",
        "SUM(CASE WHEN x IN (" + ",".join(["1"] * 260) + ") THEN y ELSE 0 END)",
        "SUM(CASE WHEN x IN (1,) THEN y ELSE 0 END)",
        "SUM(CASE WHEN x IN (a) THEN y ELSE 0 END)",
        "SUM(CASE WHEN x IN (SELECT a FROM t) THEN y ELSE 0 END)",
        "SUM(CASE WHEN x > 0 THEN y = 1 ELSE 0 END)",
        "SUM(CASE WHEN x > 0 THEN y ELSE '0' END)",
        "SUM(CASE WHEN x = 1 THEN y ELSE 0 END) AS total",
        "SUM(CASE x WHEN 1 THEN y ELSE 0 END)",
        "SUM(CASE WHEN x = 1 THEN ELSE 0 END)",
        "SUM(CASE WHEN x = 1 THEN y ELSE END)",
        "SUM(CASE WHEN x IN () THEN y ELSE 0 END)",
        "SUM(CASE WHEN x == 1 THEN y ELSE 0 END)",
        "SUM(CASE WHEN x > 0 THEN y ELSE 0 END) > 10",
        "SUM((SELECT amount FROM orders))",
        "SUM(a); SELECT 1",
        "SUM(a);",
        "SUM(a) -- comment",
        "SUM(/* comment */a)",
        "SUM(a) AS total",
        "SUM(a) OVER ()",
        "SUM(a) trailing",
        "SUM(ROUND(a,2))",
        "SUM(1)",
        "COUNT(*)",
        "SUM(" + "(" * 60 + "a" + ")" * 60 + ")",
        "SUM(" + "+".join(["a"] * 150) + ")",
        "a > 10",
        "a = 10",
        "a NOT IN (1,2)",
    ],
)
def test_predicates_and_invalid_aggregates_never_become_business_formulas(expression):
    for text in (expression, f"{TARGET}={expression}"):
        s, answer = formula_batch(text)
        assert validate_extract(TARGET, [s], answer)[1], text


def test_field_equality_is_not_a_business_formula_even_when_the_target_matches():
    for value in (
        "10",
        "'G1'",
        "'A-B'",
        "TRUE",
        "FALSE",
        "NULL",
        "UNKNOWN",
        "1e2",
        "-1.5E-3",
        "0x10",
    ):
        text = f"group_code = {value}"
        s, answer = formula_batch(text, target="group_code", object="group_code")
        s["mentions"][0]["normalized_term"] = "group_code"
        assert validate_extract("group_code", [s], answer)[1], text
        t = f"{TARGET} = {value}"
        s2, answer2 = formula_batch(t)
        assert validate_extract(TARGET, [s2], answer2)[1], t


@pytest.mark.parametrize(
    "expression",
    [
        "SUM\u00a0(amount)",
        "SUM\u00a0(a,b)",
        "SUM\u3000(a,b)",
        "SUM\u1680(amount)",
        "SUM\u200b(amount)",
        "SUM\ufeff(amount)",
        "SUM\u2060(amount)",
        "SUM（a,b）",
        "ＳＵＭ（amount）",
    ],
)
def test_unicode_whitespace_and_fullwidth_aggregates_blocked_at_extract_and_pending(expression):
    from pydantic import ValidationError

    from semantica_agent.modules.semantics.native import PendingMetric

    for text in (expression, f"{TARGET} = {expression}"):
        s, answer = formula_batch(text)
        assert validate_extract(TARGET, [s], answer)[1], text
        with pytest.raises(ValidationError):
            PendingMetric.model_validate(
                dict(
                    ref="metric:air__valid_order",
                    display_name=TARGET,
                    business_formula=text,
                    pending_reason="待核实",
                )
            )
    ok = PendingMetric.model_validate(
        dict(
            ref="metric:air__valid_order",
            display_name=TARGET,
            business_formula="A类订单(含税) - 退款",
            pending_reason="待核实",
        )
    )
    assert ok.business_formula == "A类订单(含税) - 退款"


@pytest.mark.parametrize(
    "text,formula,unit,grain,precision,allowed",
    [
        (
            "有效订单 = SUM(amount)\n/ COUNT(id)，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\n- cost",
            "有效订单 = SUM(amount)",
            "不适用",
            "不适用",
            "不适用",
            False,
        ),
        (
            "有效订单 = SUM(amount)\nAS total",
            "有效订单 = SUM(amount)",
            "不适用",
            "不适用",
            "不适用",
            False,
        ),
        (
            "有效订单 = SUM(amount)\nOVER ()",
            "有效订单 = SUM(amount)",
            "不适用",
            "不适用",
            "不适用",
            False,
        ),
        (
            "有效订单 = SUM(amount)\n-- comment",
            "有效订单 = SUM(amount)",
            "不适用",
            "不适用",
            "不适用",
            False,
        ),
        (
            "有效订单 = SUM(amount)\n/* comment */",
            "有效订单 = SUM(amount)",
            "不适用",
            "不适用",
            "不适用",
            False,
        ),
        (
            "有效订单 = SUM(amount)\nFILTER (WHERE x = 1)",
            "有效订单 = SUM(amount)",
            "不适用",
            "不适用",
            "不适用",
            False,
        ),
        (
            "有效订单 = SUM(amount)\ntotal",
            "有效订单 = SUM(amount)",
            "不适用",
            "不适用",
            "不适用",
            False,
        ),
        (
            "有效订单 = SUM(amount)\ntotal FROM orders，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\n| cost，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\n\u200b- cost，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\n\ufeff- cost，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\n\u2060- cost，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount),\ncost FROM orders，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount),\ncost\u200b FROM orders，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount),\n0 AS cost FROM orders，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\n－ cost，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\ntotal FROM orders AS o WHERE o.paid，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\ntotal FROM `orders` WHERE paid，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount),\ncost AS c FROM orders WHERE paid，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount),\n0 cost FROM orders，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\ntotal FROM orders WHERE\npaid，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\ntotal FROM\norders，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\ntotal FROM `订单` WHERE paid，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount),\ncost FROM 订单 WHERE paid，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        (
            "有效订单 = SUM(amount)\ntotal FROM 订单 WHERE (\n"
            + " AND\n".join(f"flag{i}" for i in range(7))
            + "\n)\n单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            False,
        ),
        ("SELECT -- comment\nSUM(amount)", "SUM(amount)", "不适用", "不适用", "不适用", False),
        ("amount DIV\nSUM(amount)", "SUM(amount)", "不适用", "不适用", "不适用", False),
        (
            "有效订单\n```sql\nSUM(amount)\n/ COUNT(id)\n```",
            "SUM(amount)",
            "不适用",
            "不适用",
            "不适用",
            False,
        ),
        (
            "有效订单\n```sql\nSELECT\nSUM(amount)\nFROM orders\n```",
            "SUM(amount)",
            "不适用",
            "不适用",
            "不适用",
            False,
        ),
        ("有效订单 = 实付\n- 退款，单位元", "有效订单 = 实付", "元", "不适用", "不适用", False),
        (
            "有效订单 = SUM(amount)\n单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "元",
            "按订单",
            "2",
            True,
        ),
        (
            "有效订单\n```sql\nSUM(amount)\n```\n单位元，按订单，精度2",
            "SUM(amount)",
            "元",
            "按订单",
            "2",
            True,
        ),
        (
            "有效订单 = 实付-退款\n单位元，按订单，精度2",
            "有效订单 = 实付-退款",
            "元",
            "按订单",
            "2",
            True,
        ),
    ],
)
def test_multiline_sql_continuations_are_rejected_while_external_qualifiers_pass(
    text, formula, unit, grain, precision, allowed
):
    s, answer = formula_batch(text, formula=formula, unit=unit, grain=grain, precision=precision)
    assert (not validate_extract(TARGET, [s], answer)[1]) == allowed


@pytest.mark.parametrize(
    "restriction,partial",
    [
        ("仅统计已付款", None),
        ("必须为会员", None),
        ("限会员", None),
        ("每人限一次", None),
        ("适用范围为已付款订单", None),
        ("members only", "only"),
        ("仅统计已付款且已发货", "仅统计已付款"),
        ("仅统计已付款，且已发货", "仅统计已付款"),
        ("仅统计已付款\n且已发货", "仅统计已付款"),
        ("仅统计已付款且\n已发货", "仅统计已付款"),
        ("only include orders from paying members", "only"),
        ("only include orders where payment succeeded", "only"),
        ("only when payment succeeded", "only"),
        ("orders from paying members only", "only"),
        ("orders from members only", "only"),
        ("only from paying members", "only"),
    ],
)
def test_prose_external_restrictions_on_formulas_cannot_be_dropped(restriction, partial):
    text = f"有效订单 = SUM(amount)\n{restriction}，单位元，按订单，精度2"
    for precision in ("2", restriction):
        s_omit, ans_omit = formula_batch(
            text,
            formula="有效订单 = SUM(amount)",
            unit="元",
            grain="按订单",
            precision=precision,
            conditions=[],
        )
        assert validate_extract(TARGET, [s_omit], ans_omit)[1], (restriction, precision)
    if partial is not None:
        s_part, ans_part = formula_batch(
            text,
            formula="有效订单 = SUM(amount)",
            unit="元",
            grain="按订单",
            precision="2",
            conditions=[partial],
        )
        assert validate_extract(TARGET, [s_part], ans_part)[1], (restriction, partial)
    s_keep, ans_keep = formula_batch(
        text,
        formula="有效订单 = SUM(amount)",
        unit="元",
        grain="按订单",
        precision="2",
        conditions=[restriction],
    )
    assert not validate_extract(TARGET, [s_keep], ans_keep)[1], restriction


def test_triple_backtick_inline_restrictions_and_independent_bridged_conjuncts():
    for phrase, field in (
        ("仅统计已付款", "conditions"),
        ("限会员", "conditions"),
        ("每人限一次", "conditions"),
        ("members only", "conditions"),
        ("未退款", "exceptions"),
    ):
        wrapped = f"```{phrase}```"
        text = f"有效订单 = SUM(amount)，单位元，按订单，精度2，{wrapped}。"
        s_drop, ans_drop = formula_batch(
            text, formula="有效订单 = SUM(amount)", unit="元", grain="按订单", precision="2"
        )
        assert validate_extract(TARGET, [s_drop], ans_drop)[1], phrase
        s_keep, ans_keep = formula_batch(
            text,
            formula="有效订单 = SUM(amount)",
            unit="元",
            grain="按订单",
            precision="2",
            **{field: [wrapped]},
        )
        assert not validate_extract(TARGET, [s_keep], ans_keep)[1], phrase

    s_neg, ans_neg = formula_batch(
        "有效订单 = SUM(amount)，仅统计已付款，且未退款，单位元，按订单，精度2",
        formula="有效订单 = SUM(amount)",
        unit="元",
        grain="按订单",
        precision="2",
        conditions=["仅统计已付款"],
        exceptions=["未退款"],
    )
    assert not validate_extract(TARGET, [s_neg], ans_neg)[1]

    s_two, ans_two = formula_batch(
        "有效订单 = SUM(amount)，仅统计已付款，且必须已发货，单位元，按订单，精度2",
        formula="有效订单 = SUM(amount)",
        unit="元",
        grain="按订单",
        precision="2",
        conditions=["仅统计已付款", "必须已发货"],
    )
    assert not validate_extract(TARGET, [s_two], ans_two)[1]
    ans_two["formulas_and_grains"][0]["rule"]["conditions"] = ["仅统计已付款"]
    assert validate_extract(TARGET, [s_two], ans_two)[1]

    # Adjacent triple-backtick English/Chinese restrictions pass after newline or closed fence.
    for raw, formula, cond in (
        (
            "有效订单 = SUM(amount)\n```members only```，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "```members only```",
        ),
        (
            "有效订单\n```sql\nSUM(amount)\n```\n```members only```，单位元，按订单，精度2",
            "SUM(amount)",
            "```members only```",
        ),
        (
            "有效订单 = SUM(amount)\n```仅统计已付款```，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "```仅统计已付款```",
        ),
    ):
        s_adj, ans_adj = formula_batch(
            raw, formula=formula, unit="元", grain="按订单", precision="2", conditions=[cond]
        )
        assert not validate_extract(TARGET, [s_adj], ans_adj)[1], raw
        ans_adj["formulas_and_grains"][0]["rule"]["conditions"] = []
        assert validate_extract(TARGET, [s_adj], ans_adj)[1], raw

    # Retained restrictions followed by SQL continuations remain blocked.
    for raw, formula, cond in (
        (
            "有效订单 = SUM(amount)\n```members only```\n"
            "total FROM\norders WHERE paid，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "```members only```",
        ),
        (
            "有效订单 = SUM(amount)\n```仅统计已付款```\n"
            "total FROM\norders WHERE paid，单位元，按订单，精度2",
            "有效订单 = SUM(amount)",
            "```仅统计已付款```",
        ),
        (
            "有效订单\n```sql\nSUM(amount)\n```\n```members only```\n"
            "total FROM\norders WHERE paid，单位元，按订单，精度2",
            "SUM(amount)",
            "```members only```",
        ),
    ):
        s_after, ans_after = formula_batch(
            raw, formula=formula, unit="元", grain="按订单", precision="2", conditions=[cond]
        )
        assert validate_extract(TARGET, [s_after], ans_after)[1], raw

    # ASCII comma immediately after SQL aggregate is rejected even with retained English prose.
    for phrase in ("only when payment succeeded", "orders from paying members only"):
        s_c, ans_c = formula_batch(
            f"有效订单 = SUM(amount),\n{phrase}，单位元，按订单，精度2",
            formula="有效订单 = SUM(amount)",
            unit="元",
            grain="按订单",
            precision="2",
            conditions=[phrase],
        )
        assert validate_extract(TARGET, [s_c], ans_c)[1], phrase


@pytest.mark.parametrize("punct", ["。", "；"])
def test_standalone_aggregate_with_terminal_punctuation_enforces_canonical_object(punct):
    for raw in (f"SUM(amount){punct}", f"`SUM(amount)`{punct}", "```sql\nSUM(amount)\n```"):
        s, answer = formula_batch(raw, formula="SUM(amount)", object=TARGET)
        assert not validate_extract(TARGET, [s], answer)[1], raw
        s_bad, answer_bad = formula_batch(raw, formula="SUM(amount)", object="amount")
        assert validate_extract(TARGET, [s_bad], answer_bad)[1], raw


def test_sql_formula_retains_only_independently_stated_qualifiers():
    text = f"{TARGET}，`{CASE_SQL}`，金额>=10元，不含样本。"
    s, answer = formula_batch(
        text, formula=CASE_SQL, conditions=["金额>=10元"], exceptions=["不含样本"], unit="元"
    )
    assert not validate_extract(TARGET, [s], answer)[1]
    rule = answer["formulas_and_grains"][0]["rule"]
    for conditions in ([], ["金额>=10元", "score >= 1"]):
        rule["conditions"] = conditions
        assert validate_extract(TARGET, [s], answer)[1]


def test_standalone_sql_object_and_assertion_require_typed_frozen_evidence():
    for change in (
        dict(object="amount_cny"),
        dict(assertion="金额汇总"),
        dict(conditions=["status IN (100, 200)"]),
        dict(exceptions=["category NOT IN ('X', 'Y')"]),
    ):
        s, answer = formula_batch(CASE_SQL, **change)
        s["mentions"][0]["summary_claim"] = "金额汇总"
        assert validate_extract(TARGET, [s], answer)[1]
    for change in (
        dict(normalized_term=None),
        dict(normalized_term="其他"),
        dict(statement_type=None),
        dict(object="金额"),
    ):
        s, answer = formula_batch(CASE_SQL)
        s["mentions"][0].update(change)
        assert validate_extract(TARGET, [s], answer)[1]
    s, answer = formula_batch(CASE_SQL, object="金额")
    s["mentions"][0]["object"] = "金额"
    assert not validate_extract(TARGET, [s], answer)[1]


@pytest.mark.parametrize(
    "expected,reported", [([], ["amount_cny"]), (["业务范围"], []), (["业务范围"], ["业务范围"])]
)
def test_sql_unresolved_subterms_stay_blocking(expected, reported):
    s, answer = formula_batch(CASE_SQL)
    s["mentions"][0]["unresolved_terms"] = expected
    answer["unresolved_subterms"] = [dict(source_id=s["id"], term=t) for t in reported]
    assert validate_extract(TARGET, [s], answer)[1]


FILTER_CELLS = ["group_code = 'G1'", "默认范围(≥90%固定)"]


def filter_batch(cells, **changes):
    text = "| " + " | ".join(cells) + " |"
    s = source(text, statement_type="filter", normalized_term=TARGET)
    data = dict(
        statement_type="filter", object="group_code", conditions=cells, exceptions=[], unit="%"
    )
    x = claim(s, **(data | changes))
    return s, batch(x) | dict(core_definitions=[], filters_and_exclusions=[x])


def test_markdown_requires_whole_qualifying_cells_once_in_source_order():
    s, answer = filter_batch(FILTER_CELLS)
    rules, issues = validate_extract(TARGET, [s], answer)
    assert not issues and rules[s["id"]][0].assertion == s["text"]
    for change in (
        dict(conditions=FILTER_CELLS[:1]),
        dict(conditions=FILTER_CELLS[1:]),
        dict(conditions=[FILTER_CELLS[0], "≥90%固定"]),
        dict(unit="不适用"),
        dict(conditions=FILTER_CELLS[::-1]),
        dict(conditions=FILTER_CELLS * 2),
        dict(exceptions=FILTER_CELLS[:1]),
        dict(object="G1"),
    ):
        s, answer = filter_batch(FILTER_CELLS, **change)
        assert validate_extract(TARGET, [s], answer)[1], change


def test_unframed_markdown_needs_a_matching_header_and_complete_cells():
    text = " | ".join(FILTER_CELLS)
    s = source(text, statement_type="filter", normalized_term=TARGET)
    s["table_header"] = "字段 | 范围"
    x = claim(
        s,
        statement_type="filter",
        object="group_code",
        conditions=FILTER_CELLS,
        exceptions=[],
        unit="%",
    )
    answer = batch(x) | dict(core_definitions=[], filters_and_exclusions=[x])
    assert not validate_extract(TARGET, [s], answer)[1]
    s["table_header"] += " | 说明"
    assert validate_extract(TARGET, [s], answer)[1]


def test_markdown_preserves_escaped_and_inline_pipes_and_negated_cells():
    cells = [*FILTER_CELLS, r"标签\|类型=甲", "``a|`b``=1"]
    s, answer = filter_batch([*cells, "不含样本"], conditions=cells, exceptions=["不含样本"])
    assert not validate_extract(TARGET, [s], answer)[1]
    for bad in ("不含样本", "`x|y=1", "范围(≥90%"):
        s, answer = filter_batch([*cells, bad])
        assert validate_extract(TARGET, [s], answer)[1]


@pytest.mark.parametrize(
    "qualifier,unit",
    [
        ("至少90%", "%"),
        ("仅统计已付款", "不适用"),
        ("必须为会员", "不适用"),
        ("members only", "不适用"),
    ],
)
def test_markdown_retains_established_qualifier_vocabulary_cells(qualifier, unit):
    cells = ["group_code = 'G1'", qualifier]
    s, answer = filter_batch(cells, conditions=cells, unit=unit)
    assert not validate_extract(TARGET, [s], answer)[1]
    s_omit, answer_omit = filter_batch(cells, conditions=[cells[0]], unit=unit)
    assert validate_extract(TARGET, [s_omit], answer_omit)[1]
    s_labeled, answer_labeled = filter_batch([TARGET, *cells], conditions=cells, unit=unit)
    assert not validate_extract(TARGET, [s_labeled], answer_labeled)[1]


def test_markdown_inline_code_field_enforces_canonical_filter_object():
    for expr, field, wrong in (
        ("`group_code` = 'G1'", "group_code", "G1"),
        ("``group_code`` = 'G1'", "group_code", "G1"),
        ("`group_code = 'G1'`", "group_code", "G1"),
        ("``group_code = 'G1'``", "group_code", "G1"),
        ("(group_code = 'G1')", "group_code", "G1"),
        ("day_num <= 30", "day_num", "30"),
        ("group_code IN ('G1', 'G2')", "group_code", "G1"),
    ):
        cells = [expr, "默认范围(≥90%固定)"]
        s, answer = filter_batch(cells, object=field, conditions=cells, unit="%")
        assert not validate_extract(TARGET, [s], answer)[1], expr
        s_bad, answer_bad = filter_batch(cells, object=wrong, conditions=cells, unit="%")
        assert validate_extract(TARGET, [s_bad], answer_bad)[1], expr

    multi = ["group_code = 'G1'", "day_num <= 30"]
    for obj in ("G1", "group_code", "day_num"):
        s_m, ans_m = filter_batch(multi, object=obj, conditions=multi, unit="不适用")
        assert validate_extract(TARGET, [s_m], ans_m)[1], obj

    for compound in (
        "(group_code = 'G1') AND (day_num <= 30)",
        "group_code = 'G1' AND day_num <= 30",
        "group_code = 'G1' AND day_num ≤ 30",
        "`group_code = 'G1'` AND `day_num <= 30`",
        "`group_code = 'G1|G2'` AND `day_num <= 30`",
        r"`group_code = 'G1\|G2'` AND `day_num <= 30`",
    ):
        for obj in ("group_code", "day_num", "G1", "说明"):
            s_c, ans_c = filter_batch(
                [compound, "说明"], object=obj, conditions=[compound], unit="不适用"
            )
            assert validate_extract(TARGET, [s_c], ans_c)[1], (compound, obj)

    for same_field in (
        "(group_code = 'G1') OR (group_code = 'G2')",
        "`group_code = 'G1'` OR `group_code = 'G2'`",
        "`group_code = 'G1|G2'` OR `group_code = 'G3|G4'`",
        r"`group_code = 'G1\|G2'` OR `group_code = 'G3\|G4'`",
    ):
        s_sf, ans_sf = filter_batch(
            [same_field, "说明"], object="group_code", conditions=[same_field], unit="不适用"
        )
        assert not validate_extract(TARGET, [s_sf], ans_sf)[1], same_field
        for wrong in ("G1", "说明"):
            s_sf_bad, ans_sf_bad = filter_batch(
                [same_field, "说明"], object=wrong, conditions=[same_field], unit="不适用"
            )
            assert validate_extract(TARGET, [s_sf_bad], ans_sf_bad)[1], (same_field, wrong)

    s_null, ans_null = filter_batch(
        ["group_code IS NULL", "说明"], conditions=["group_code IS NULL"], unit="不适用"
    )
    assert not validate_extract(TARGET, [s_null], ans_null)[1]
    s_null_drop, ans_null_drop = filter_batch(
        ["group_code IS NULL", "说明"], conditions=[], unit="不适用"
    )
    assert validate_extract(TARGET, [s_null_drop], ans_null_drop)[1]


def test_unframed_markdown_row_with_final_escaped_pipe_passes_strict_parsing():
    cells = ["group_code = 1", r"标签=甲\|"]
    text = " | ".join(cells)
    s = source(text, statement_type="filter", normalized_term=TARGET)
    s["table_header"] = "| 字段 | 说明 |"
    x = claim(
        s,
        statement_type="filter",
        object="group_code",
        conditions=cells,
        exceptions=[],
    )
    answer = batch(x) | dict(core_definitions=[], filters_and_exclusions=[x])
    assert not validate_extract(TARGET, [s], answer)[1]
    for header in (None, "| 字段 | 说明 |"):
        s_unclosed = source(f"| {text}", statement_type="filter", normalized_term=TARGET)
        if header is not None:
            s_unclosed["table_header"] = header
        x_unclosed = claim(
            s_unclosed,
            statement_type="filter",
            object="group_code",
            conditions=cells,
            exceptions=[],
        )
        answer_unclosed = batch(x_unclosed) | dict(
            core_definitions=[], filters_and_exclusions=[x_unclosed]
        )
        assert validate_extract(TARGET, [s_unclosed], answer_unclosed)[1], header


@pytest.mark.parametrize(
    "text,formula,allowed",
    [
        ("有效订单，SUM(amount)", "SUM(amount)", True),
        ("有效订单，`SUM(amount)`", "SUM(amount)", True),
        ("有效订单： `SUM(amount)`", "SUM(amount)", True),
        ("有效订单\n```sql\nSUM(amount)\n```", "SUM(amount)", True),
        ("有效订单，SUM(amount); SELECT 1", "SUM(amount)", False),
        ("有效订单，SUM(amount) - cost", "SUM(amount)", False),
        ("有效订单，SUM(amount)>20", "SUM(amount)>20", False),
        ("有效订单，SUM(amount=price)", "SUM(amount=price)", False),
    ],
)
def test_aggregate_requires_complete_expression(text, formula, allowed):
    s = source(text, mention_role="formula", statement_type="formula")
    x = claim(s, statement_type="formula", formula=formula, exceptions=[])
    answer = batch(x) | dict(core_definitions=[], formulas_and_grains=[x])
    assert (not validate_extract(TARGET, [s], answer)[1]) == allowed


@pytest.mark.parametrize(
    "triage,role",
    [
        ("SKIP_DISTILL", "note"),
        ("SCENARIO_CONTEXT", "context"),
        *((value, "primary_def") for value in (False, [], "", None, "UNKNOWN")),
    ],
)
def test_untyped_invalid_or_narrative_route_cannot_support_definition(triage, role):
    item = source(triage_category=triage, mention_role=role)
    assert validate_extract(TARGET, [item], batch(claim(item)))[1]


def test_stage2_narrative_guard_allows_verified_distribution_and_rejects_rules():
    table = (
        "| status | frequency | sample date |\n|---|---|---|\n"
        "| paid | 12 | 2026-01-01 |\n| new | 5 | 2026-02-01 |\n"
        "| void | 2 | 2026-03-01 |\n| refund | 1 | 2026-04-01 |"
    )
    source_item = source(
        table,
        statement_type="skip",
        mention_role="note",
        triage_category="SKIP_DISTILL",
        effective_from=None,
    )
    answer = batch(
        {
            "id": "r1",
            "source_id": source_item["id"],
            "quote": table,
            "rule": {
                "target": "ADP",
                "assertion": table,
                "statement_type": "skip",
                "business_domain": "机票",
                "applicable_scope": "运营订单",
            },
        }
    )
    assert not validate_extract("ADP", [source_item], answer)[1]
    for bad in ("仅限会员", "退款排除", "金额 >= 10", "2026 年起生效"):
        source_item = source(
            f"{table}\n{bad}",
            statement_type="skip",
            mention_role="note",
            triage_category="SKIP_DISTILL",
            effective_from=None,
        )
        answer = batch(
            {
                "id": "r1",
                "source_id": source_item["id"],
                "quote": source_item["text"],
                "rule": {
                    "target": "ADP",
                    "assertion": source_item["text"],
                    "statement_type": "skip",
                    "business_domain": "机票",
                    "applicable_scope": "运营订单",
                },
            }
        )
        assert validate_extract("ADP", [source_item], answer)[1]


@pytest.mark.parametrize("kind", ["definition", "filter"])
def test_same_anchor_distinct_statements_need_distinct_rules(kind):
    s = source(statement_type="definition", summary_claim="已出票")
    s["mentions"].append(
        dict(s["mentions"][0], mention_id="other", statement_type=kind, summary_claim="非测试单")
    )
    x = claim(s)
    assert validate_extract(TARGET, [s], batch(x))[1]
    assert validate_extract(TARGET, [s], batch(x, dict(x, id="copy")))[1]
    if kind == "filter":
        y = claim(s, "filter", statement_type=kind)
        answer = batch(x, y) | dict(core_definitions=[x], filters_and_exclusions=[y])
        assert not validate_extract(TARGET, [s], answer)[1]


def test_requires_all_groups_and_exact_source_and_rule_links():
    a, b = source(), source(line=20)
    x, y = claim(a), claim(b, "r2")
    response = batch(x, y)
    assert validate_extract(TARGET, [a, b], response) == (
        {a["id"]: [Rule(**x["rule"])], b["id"]: [Rule(**y["rule"])]},
        {},
    )
    for group in response:
        with pytest.raises(ValueError):
            validate_extract(TARGET, [a, b], {k: v for k, v in response.items() if k != group})
    for invalid in (
        batch(x),
        batch(x, claim(b)),
        batch(x, claim(source(line=18), "r2")),
        response | dict(truncated=True),
        response | dict(source_coverage=response["source_coverage"] * 2),
        response
        | dict(
            source_coverage=[
                dict(source_id=a["id"], rule_ids=["r2"]),
                dict(source_id=b["id"], rule_ids=["r1"]),
            ]
        ),
    ):
        with pytest.raises(ValueError):
            validate_extract(TARGET, [a, b], invalid)
    with pytest.raises(ValueError):
        validate_extract(TARGET, [dict(a, anchor=b["anchor"])], batch(x))


def test_grounding_checks_each_mention_context_literal_and_trailing_negation():
    a = source()
    for change in (
        dict(target="订单"),
        dict(target=f" {TARGET} "),
        dict(business_domain="运营"),
        dict(object="客票"),
        dict(applicable_scope="海外"),
        dict(effective_from=None),
        dict(effective_to="2026-01-01"),
        dict(unit="元"),
        dict(grain="按月"),
        dict(precision="2位"),
        dict(conditions=["境外"]),
        dict(assertion="有效订单需已出票"),
        dict(assertion="有效订单需已出票且测试单。"),
        dict(exceptions=[]),
        dict(exceptions=["测试单"]),
        dict(formula="1+2"),
    ):
        rules, pending = validate_extract(TARGET, [a], batch(claim(a, **change)))
        assert rules[a["id"]] == [] and pending[a["id"]]
    claim_a = claim(a)
    for b in (
        source(applicable_scope=""),
        source(mention_role="formula"),
        dict(
            a,
            mentions=a["mentions"]
            + [dict(a["mentions"][0], mention_id="m2", business_domain="运营")],
        ),
    ):
        assert validate_extract(TARGET, [b], batch(claim_a))[1][a["id"]]
    assert validate_extract(TARGET, [a], batch(dict(claim_a, quote="已出票")))[1][a["id"]]


def test_formula_symbols_precision_units_and_filters_must_be_extracted_literally():
    a = source(
        "有效订单=实付-退款，金额>=10.50元，按日，精度0.01，不含税。", mention_role="formula"
    )
    x = claim(
        a,
        statement_type="formula",
        unit="元",
        precision="0.01",
        grain="按日",
        formula="有效订单=实付-退款",
        conditions=["金额>=10.50元"],
        exceptions=["不含税"],
    )

    def extract(**changes):
        return validate_extract(
            TARGET,
            [a],
            batch(x)
            | dict(core_definitions=[], formulas_and_grains=[dict(x, rule=x["rule"] | changes)]),
        )

    assert extract() == ({a["id"]: [Rule(**x["rule"])]}, {})
    for change in (
        dict(unit="万元"),
        dict(unit="不适用"),
        dict(precision="0.0"),
        dict(precision="不适用"),
        dict(grain="不适用"),
        dict(formula="退款-实付"),
        dict(formula="实付"),
        dict(conditions=[]),
        dict(conditions=["金额>10.50元"]),
        dict(conditions=["金额>=10"]),
        dict(exceptions=["含税"]),
        dict(assertion=a["text"].replace("10.50", "10.5")),
    ):
        assert extract(**change)[1][a["id"]], change


def test_each_unknown_and_self_reported_exclusion_remains_an_independent_todo():
    a, b = source(unresolved_terms=["已出票"]), source(line=20)
    answer = batch(claim(a), claim(b, "r2"))
    a_id, b_id = a["id"], b["id"]
    _, pending = validate_extract(TARGET, [a, b], answer)
    assert set(pending) == {a_id}
    answer["unresolved_subterms"] = [dict(source_id=a_id, term="已出票")]
    _, reported = validate_extract(TARGET, [a, b], answer)
    assert set(reported) == {a_id} and reported[a_id] != pending[a_id]
    answer["unresolved_subterms"] = [dict(source_id="other", term="已出票")]
    with pytest.raises(ValueError):
        validate_extract(TARGET, [a, b], answer)
    for field in ("pending_reason", "exclusion_basis"):
        record = {"source_id": b_id, "rule_ids": [], field: "private-answer"}
        _, pending = validate_extract(TARGET, [b], batch() | dict(source_coverage=[record]))
        assert pending[b_id] and "private" not in pending[b_id]


def test_reported_or_omitted_overlapping_conflicts_block_both_sources():
    a, b = source(), source("有效订单需已出票且含测试单。", line=20)
    x, y = claim(a), claim(b, "r2", exceptions=[])
    answer = batch(x, y)
    rules, pending = validate_extract(TARGET, [a, b], answer)
    assert set(pending) == {a["id"], b["id"]} and all(rules.values())
    b["mentions"][0]["effective_from"] = "2022-01-01"
    b["mentions"][0]["effective_to"] = "2024-12-31"
    y["rule"].update(effective_from="2022-01-01", effective_to="2024-12-31")
    assert validate_extract(TARGET, [a, b], answer)[1] == {}
    clash = dict(left_id="r1", right_id="r2", difference="private", reason="private")
    answer["intra_batch_conflicts"] = [clash]
    _, pending = validate_extract(TARGET, [a, b], answer)
    assert set(pending) == {a["id"], b["id"]} and "private" not in str(pending)
    for right in ("r1", "nonexistent"):
        clash["right_id"] = right
        with pytest.raises(ValueError):
            validate_extract(TARGET, [a, b], answer)


def test_one_anchor_can_have_two_claims_but_no_partial_coverage():
    a = source("有效订单需已出票。非测试单。")
    x = claim(a, assertion="有效订单需已出票。", exceptions=[])
    y = claim(a, "r2", assertion="非测试单。", statement_type="exception")
    answer = batch(x, y) | dict(core_definitions=[x], exceptions_and_boundaries=[y])
    rules, pending = validate_extract(TARGET, [a], answer)
    assert not pending and len(rules[a["id"]]) == 2
    assert validate_extract(TARGET, [a], batch(x))[1][a["id"]]


@pytest.mark.parametrize(
    "phrase,bad",
    [
        (
            "有效订单=实付-退款，调整=税额+附加费，按日，精度0.01，金额>=10万元。",
            dict(formula="调整=税额+附加费"),
        ),
        ("有效订单=实付-退款，按日，精度0.01，金额>=10万元。", dict(unit="元")),
        ("有效订单=实付-退款，按日，精度0.01，金额>=10万元。", dict(formula="有效订单=实付")),
        ("有效订单=实付-退款，按日，精度0.01，金额>=10万元。", dict(conditions=["金额>"])),
        (
            "有效订单=实付-退款，按日，精度0.01，金额>=10万元且金额<15万元。",
            dict(conditions=["金额>=10万元"]),
        ),
        (
            "有效订单=实付-退款，按日，精度0.01，金额>=10万元，不含税且非赠品。",
            dict(exceptions=["不含税"]),
        ),
    ],
)
def test_prefixes_do_not_certify_a_whole_clause_or_unit(phrase, bad):
    s = source(phrase, mention_role="formula")
    x = claim(
        s,
        statement_type="formula",
        formula="有效订单=实付-退款",
        conditions=["金额>=10万元"],
        unit="万元",
        grain="按日",
        precision="0.01",
        exceptions=[],
    )
    x["rule"].update(bad)
    answer = batch(x) | dict(core_definitions=[], formulas_and_grains=[x])
    assert s["id"] in validate_extract(TARGET, [s], answer)[1]


def test_cannot_invent_a_second_claim_from_inside_a_negated_statement():
    s = source("有效订单不含税。")
    x = claim(s, exceptions=["不含税"])
    y = claim(s, "r2", statement_type="filter", assertion="含税", exceptions=[])
    answer = batch(x, y) | dict(core_definitions=[x], filters_and_exclusions=[y])
    assert s["id"] in validate_extract(TARGET, [s], answer)[1]


def test_structural_error_does_not_repeat_model_content():
    s = source()
    with pytest.raises(ValueError) as caught:
        validate_extract(TARGET, [s], batch(claim(s)) | {"private-key-name": "private-model-text"})
    assert "private" not in str(caught.value)


def test_non_formula_thresholds_still_require_their_explicit_unit():
    s = source("有效订单金额>=10万元。")
    x = claim(s, conditions=["金额>=10万元"], exceptions=[])
    assert s["id"] in validate_extract(TARGET, [s], batch(x))[1]
    x["rule"]["unit"] = "万元"
    assert not validate_extract(TARGET, [s], batch(x))[1]


def test_multi_claim_split_must_be_at_a_statement_boundary():
    s = source("有效订单不含税。")
    x = claim(s, assertion="有效订单不", exceptions=["不"])
    y = claim(s, "r2", assertion="含税。", statement_type="filter", exceptions=[])
    answer = batch(x, y) | dict(core_definitions=[x], filters_and_exclusions=[y])
    assert s["id"] in validate_extract(TARGET, [s], answer)[1]


def test_equal_filter_needs_an_explicit_condition():
    item = source("有效订单状态=1。")
    _, pending = validate_extract(TARGET, [item], batch(claim(item, exceptions=[])))
    assert item["id"] in pending


def test_nested_formula_is_not_split_at_argument_commas():
    s = source(
        "有效订单=ROUND(实付,2)-退款，按日，精度0.01，金额>=10万元，渠道=甲。",
        mention_role="formula",
    )
    x = claim(
        s,
        statement_type="formula",
        formula="有效订单=ROUND(实付,2)-退款",
        conditions=["金额>=10万元", "渠道=甲"],
        unit="万元",
        grain="按日",
        precision="0.01",
        exceptions=[],
    )
    answer = batch(x) | dict(core_definitions=[], formulas_and_grains=[x])
    assert not validate_extract(TARGET, [s], answer)[1]
    for bad in ("有效订单=ROUND(实付", "金额>=10万元", "渠道=甲"):
        x["rule"]["formula"] = bad
        assert validate_extract(TARGET, [s], answer)[1]


def test_same_anchor_distinct_mention_ids_cannot_collapse_into_one_rule():
    s = source("有效订单不含税。")
    s["mentions"].append(dict(s["mentions"][0], mention_id="m2"))
    x = claim(s, exceptions=["不含税"])
    assert s["id"] in validate_extract(TARGET, [s], batch(x))[1]


def test_markdown_bullet_restriction_strips_list_prefix_and_keeps_rule_strict():
    text = "- 涉及平台 A 时必须区分主平台与子平台；渠道角色不能代替平台识别。"
    s = source(
        text, statement_type="boundary", mention_role="boundary_patch", normalized_term="平台识别"
    )
    x = claim(
        s,
        target="平台识别",
        statement_type="boundary",
        object="主平台与子平台",
        conditions=["涉及平台 A 时必须区分主平台与子平台"],
        exceptions=["渠道角色不能代替平台识别"],
    )
    answer = batch(x) | dict(core_definitions=[], exceptions_and_boundaries=[x])
    assert not validate_extract("平台识别", [s], answer)[1]
    x_missing = claim(
        s,
        target="平台识别",
        statement_type="boundary",
        object="主平台与子平台",
        conditions=[],
        exceptions=["渠道角色不能代替平台识别"],
    )
    ans_missing = batch(x_missing) | dict(
        core_definitions=[], exceptions_and_boundaries=[x_missing]
    )
    assert s["id"] in validate_extract("平台识别", [s], ans_missing)[1]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("包含和未包含部分", False),
        ("纳入和未纳入", False),
        ("有和无", False),
        ("不含税", True),
        ("不能归属到Y", True),
        ("未退款", True),
        ("非测试单", True),
        ("禁止临时方案", True),
    ],
)
def test_negation_detection_masks_only_positive_contrast_pairs(text, expected):
    from semantica_agent.modules.distillation.semantic_extract import _has_genuine_negation

    assert _has_genuine_negation(text) is expected


def test_valid_compound_subject_is_not_a_restriction_but_a_real_clause_is():
    from semantica_agent.modules.distillation.semantic_extract import _is_positive_restriction

    rule = claim(source("有效订单利润"), target="有效订单利润")["rule"]
    from semantica_agent.modules.distillation.evidence_identity import Rule

    parsed = Rule(**rule)
    assert not _is_positive_restriction("有效订单利润", parsed)
    assert _is_positive_restriction("有效期", parsed)
    assert _is_positive_restriction("有效订单仅限国内", parsed)
    assert _is_positive_restriction("有效订单利润需满足条件", parsed)


def test_table_cell_accepts_whole_or_safe_top_level_split_but_requires_both_polarities():
    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.semantic_extract import _qualifiers

    cell = "在整体中作为方案A呈现，不能归属到方案B"
    s, answer = filter_batch(
        [cell], conditions=["在整体中作为方案A呈现"], exceptions=["不能归属到方案B"]
    )
    rule = Rule(**answer["filters_and_exclusions"][0]["rule"])
    assert _qualifiers(rule, [cell], [cell])
    whole = rule.model_copy(update={"conditions": [], "exceptions": [cell]})
    assert _qualifiers(whole, [cell], [cell])
    missing = rule.model_copy(update={"conditions": [], "exceptions": ["不能归属到方案B"]})
    assert not _qualifiers(missing, [cell], [cell])

    quoted_cell = "status = 'A,B'"
    _, quoted_ans = filter_batch([quoted_cell], conditions=[quoted_cell], exceptions=[])
    quoted_rule = Rule(**quoted_ans["filters_and_exclusions"][0]["rule"])
    assert _qualifiers(quoted_rule, [quoted_cell], [quoted_cell])
    bad_split = quoted_rule.model_copy(update={"conditions": ["status = 'A", "B'"]})
    assert not _qualifiers(bad_split, [quoted_cell], [quoted_cell])


def test_statistics_period_definition_does_not_require_bare_period_as_condition():
    text = "- **统计期间**：各来源按自己的业务时间统计同一期间，不把全部来源统一改用订单完成时间。"
    s = source(text, normalized_term="统计期间")
    x = claim(s, target="统计期间", object="统计期间", conditions=[], exceptions=[])
    answer = batch(x)
    assert validate_extract("统计期间", [s], answer)[1]
    x["rule"]["exceptions"] = ["不把全部来源统一改用订单完成时间"]
    s["mentions"][0]["object"] = "统计期间"
    answer = batch(x)
    assert not validate_extract("统计期间", [s], answer)[1]


def test_definition_table_cell_compound_valid_noun_not_forced_as_condition():
    text = "| 整体利润 | 主利润、有效净利、平台利润三类合计 |"
    s = source(text, statement_type="definition", normalized_term="整体利润")
    s["table_header"] = "| 说法 | 含义 |"
    x = claim(s, target="整体利润", object="整体利润", conditions=[], exceptions=[])
    assert not validate_extract("整体利润", [s], batch(x))[1]
    for bad_text, stype, role in (
        ("| 整体利润 | 有效 |", "definition", "primary_def"),
        ("| 整体利润 | 有效期内统计 |", "definition", "primary_def"),
        ("| 整体利润 | 仅统计有效净利 |", "definition", "primary_def"),
        ("| 整体利润 | 有效净利 |", "filter", "primary_def"),
    ):
        sb = source(bad_text, statement_type=stype, mention_role=role, normalized_term="整体利润")
        sb["table_header"] = "| 说法 | 含义 |"
        xb = claim(sb, target="整体利润", statement_type=stype, object="整体利润", conditions=[])
        group = "filters_and_exclusions" if stype == "filter" else "core_definitions"
        ans = batch(xb) | {"core_definitions": [], group: [xb]}
        assert sb["id"] in validate_extract("整体利润", [sb], ans)[1], bad_text


def test_descriptive_two_clause_table_cell_requires_no_spurious_conditions():
    text = "| 指标总利润 | 当前看板中的订单主利润，对应 `db.tbl_a.profit_amt` |"
    s = source(text, statement_type="definition", normalized_term="指标总利润")
    s["table_header"] = "| 名称 | 说明 |"
    x = claim(s, target="指标总利润", object="指标总利润", conditions=[], exceptions=[])
    assert not validate_extract("指标总利润", [s], batch(x))[1]


def test_truncated_negation_and_period_with_threshold_remain_strictly_enforced():
    neg_text = "- 规则：不能归属到方案B。"
    s_neg = source(neg_text, statement_type="boundary", mention_role="boundary_patch")
    x_neg = claim(
        s_neg,
        statement_type="boundary",
        object="规则",
        conditions=[],
        exceptions=["不能"],
    )
    ans_neg = batch(x_neg) | {"core_definitions": [], "exceptions_and_boundaries": [x_neg]}
    assert s_neg["id"] in validate_extract(TARGET, [s_neg], ans_neg)[1]

    period_text = "统计期间金额 >= 100 时计入。"
    s_per = source(period_text, statement_type="definition", normalized_term="统计期间")
    x_per = claim(s_per, target="统计期间", object="统计期间", conditions=[], exceptions=[])
    assert s_per["id"] in validate_extract("统计期间", [s_per], batch(x_per))[1]


def test_different_scope_variants_and_narrative_ignore_false_intra_batch_conflicts():
    s1 = source("SUM(amount_a * rate)", line=12, mention_role="formula", statement_type="formula")
    s1["mentions"][0].update(normalized_term=TARGET, applicable_scope="口径变体A")
    s2 = source("SUM(amount_b * rate)", line=22, mention_role="formula", statement_type="formula")
    s2["mentions"][0].update(normalized_term=TARGET, applicable_scope="口径变体B")
    c1 = claim(
        s1,
        "r1",
        statement_type="formula",
        object=TARGET,
        applicable_scope="口径变体A",
        formula="SUM(amount_a * rate)",
        exceptions=[],
    )
    c2 = claim(
        s2,
        "r2",
        statement_type="formula",
        object=TARGET,
        applicable_scope="口径变体B",
        formula="SUM(amount_b * rate)",
        exceptions=[],
    )
    answer = batch(c1, c2) | dict(
        core_definitions=[],
        formulas_and_grains=[c1, c2],
        intra_batch_conflicts=[
            dict(
                left_id="r1",
                right_id="r2",
                difference="formula differs",
                reason="different variant",
            )
        ],
    )
    rules, pending = validate_extract(TARGET, [s1, s2], answer)
    assert not pending
    assert len(rules[s1["id"]]) == 1 and len(rules[s2["id"]]) == 1

    s3 = source("SUM(amount_b * rate)", line=32, mention_role="formula", statement_type="formula")
    s3["mentions"][0].update(normalized_term=TARGET, applicable_scope="口径变体A")
    c3 = claim(
        s3,
        "r3",
        statement_type="formula",
        object=TARGET,
        applicable_scope="口径变体A",
        formula="SUM(amount_b * rate)",
        exceptions=[],
    )
    conflict_answer = batch(c1, c3) | dict(core_definitions=[], formulas_and_grains=[c1, c3])
    _, same_scope_pending = validate_extract(TARGET, [s1, s3], conflict_answer)
    assert set(same_scope_pending) == {s1["id"], s3["id"]}


def test_only_null_lowercase_note_is_compatible():
    s = source()
    answer = batch(claim(s))
    assert not validate_extract(TARGET, [s], answer | {"filters_and_exclusions_note": None})[1]
    for extra in (
        {"narratives": [claim(s)]},
        {"narratives": None},
        {"Bad_note": None},
        {"a_note": ""},
        {"a_note": []},
        {"a_note": False},
    ):
        with pytest.raises(ValueError):
            validate_extract(TARGET, [s], answer | extra)


@pytest.mark.parametrize("defect", ["flat", "missing", "extra", "quote"])
def test_malformed_claim_quarantines_whole_source_across_groups(defect):
    good, bad = source(), source("说明甲", line=3)
    x, y = claim(good), claim(bad, "r2")
    z = claim(bad, "r3", statement_type="filter")
    answer = batch(x, y, z) | dict(
        core_definitions=[x, y],
        filters_and_exclusions=[z],
        intra_batch_conflicts=[
            dict(left_id="r1", right_id="r3", difference="差异", reason="待核对")
        ],
    )
    if defect == "flat":
        answer["core_definitions"][1] = y["rule"]
    elif defect == "missing":
        del y["rule"]["unit"]
    elif defect == "extra":
        y["rule"]["other"] = None
    else:
        y["quote"] = "改写"
    rules, pending = validate_extract(TARGET, [good, bad], answer)
    assert rules == {good["id"]: [Rule(**x["rule"])], bad["id"]: []}
    assert pending == {bad["id"]: "响应结构无效，已隔离并待回读"}
    assert answer["source_coverage"][1]["rule_ids"] == ["r2", "r3"]


def test_local_drift_cannot_hide_broken_batch_or_ambiguous_assertion():
    a, b = source(), source(line=3)
    x, y = claim(a), claim(b, "r2")
    answer = batch(x, y)
    for entry in (
        y["rule"],
        dict(y["rule"], assertion="改写"),
        dict(y["rule"], source_id="unknown"),
    ):
        with pytest.raises(ValueError):
            validate_extract(TARGET, [a, b], answer | dict(core_definitions=[x, entry]))
    y["rule"]["extra"] = None
    for broken in (
        dict(
            source_coverage=[answer["source_coverage"][0], dict(source_id=b["id"], rule_ids=None)]
        ),
        dict(filters_and_exclusions={}),
        dict(intra_batch_conflicts=[dict(left_id="r2")]),
        dict(unresolved_subterms=[{}]),
    ):
        with pytest.raises(ValueError):
            validate_extract(TARGET, [a, b], answer | broken)


def test_narrative_rule_fields_quarantine_only_the_affected_source():
    s_good = source("SUM(col_a)", line=12, mention_role="formula", statement_type="formula")
    s_good["mentions"][0].update(normalized_term=TARGET, applicable_scope="口径A")
    s_skip = source("# 指标：有效订单", line=1, mention_role="note", statement_type="skip")
    s_skip["mentions"][0].update(
        triage_category="SKIP_DISTILL",
        normalized_term=TARGET,
        applicable_scope="指标概览标题",
    )
    c_good = claim(
        s_good,
        "r1",
        statement_type="formula",
        object=TARGET,
        applicable_scope="口径A",
        formula="SUM(col_a)",
        exceptions=[],
    )
    c_bad_skip = {
        "id": "r2",
        "source_id": s_skip["id"],
        "quote": s_skip["text"],
        "rule": {
            "target": TARGET,
            "business_domain": "交易域",
            "object": TARGET,
            "applicable_scope": "指标概览标题",
            "effective_from": None,
            "effective_to": None,
            "statement_type": "skip",
            "assertion": s_skip["text"],
            "formula": None,
            "unit": "不适用",
            "precision": "不适用",
            "grain": "不适用",
            "conditions": [],
            "exceptions": [],
        },
    }
    answer = {
        "core_definitions": [c_bad_skip],
        "formulas_and_grains": [c_good],
        "filters_and_exclusions": [],
        "exceptions_and_boundaries": [],
        "intra_batch_conflicts": [],
        "unresolved_subterms": [],
        "source_coverage": [
            {"source_id": s_good["id"], "rule_ids": ["r1"]},
            {"source_id": s_skip["id"], "rule_ids": ["r2"]},
        ],
    }
    rules, pending = validate_extract(TARGET, [s_good, s_skip], answer)
    assert len(rules[s_good["id"]]) == 1
    assert rules[s_skip["id"]] == []
    assert pending == {s_skip["id"]: "叙述陈述结构漂移，已隔离并待回读"}


def test_stage2_verbatim_nonzero_else_formula_is_grounded():
    expr = "SUM(CASE WHEN '是' = '是' THEN col_a ELSE col_a - col_b END * rate_col)"
    s = source(expr, line=12, mention_role="formula", statement_type="formula")
    s["mentions"][0].update(normalized_term=TARGET, applicable_scope="口径A")
    c = claim(
        s,
        "r1",
        statement_type="formula",
        object=TARGET,
        applicable_scope="口径A",
        formula=expr,
        exceptions=[],
    )
    answer = batch(c) | dict(core_definitions=[], formulas_and_grains=[c])
    rules, pending = validate_extract(TARGET, [s], answer)
    assert not pending
    assert len(rules[s["id"]]) == 1
    assert rules[s["id"]][0].formula == expr


@pytest.mark.parametrize(
    "kind,role,group",
    [
        ("definition", "primary_def", "core_definitions"),
        ("enum", "enum_dict", "filters_and_exclusions"),
        ("boundary", "boundary_patch", "exceptions_and_boundaries"),
        ("exception", "boundary_patch", "exceptions_and_boundaries"),
    ],
)
def test_two_column_object_is_the_undecorated_label(kind, role, group):
    s = source(
        "| **`属性甲`** | 按对应字段筛选或分组 |",
        statement_type=kind,
        mention_role=role,
        normalized_term=TARGET,
    )
    for obj in ("属性甲", TARGET, "对应字段"):
        x = claim(s, statement_type=kind, object=obj, exceptions=[])
        answer = batch(x) | {"core_definitions": [], group: [x]}
        _, pending = validate_extract(TARGET, [s], answer)
        assert bool(pending) == (obj != "属性甲")
        assert (stage2_agreement_key(s, Rule(**x["rule"])) is None) == bool(pending)


def test_quarantine_rejects_duplicate_claim_ids_and_corrupted_coverage():
    good, bad = source(), source("说明甲", line=3)
    x = claim(good, "r1")
    y_dup = claim(bad, "r1")
    y_dup["rule"]["extra"] = None
    dup_answer = batch(x, y_dup)
    with pytest.raises(ValueError):
        validate_extract(TARGET, [good, bad], dup_answer)

    y_bad = claim(bad, "r2")
    y_bad["rule"]["extra"] = None
    for corrupted_ids in (["r1"], ["r2", "r1"], ["r2", "r999"]):
        corrupt = batch(x, y_bad) | dict(
            source_coverage=[
                dict(source_id=good["id"], rule_ids=["r1"]),
                dict(source_id=bad["id"], rule_ids=corrupted_ids),
            ]
        )
        with pytest.raises(ValueError):
            validate_extract(TARGET, [good, bad], corrupt)

    flat_a, flat_b = source("说明甲", line=3), source("说明乙", line=4)
    ca, cb = claim(flat_a, "r1"), claim(flat_b, "r2")
    shared_unknown = batch(ca, cb) | dict(
        core_definitions=[ca["rule"], cb["rule"]],
        source_coverage=[
            dict(source_id=flat_a["id"], rule_ids=["r1"]),
            dict(source_id=flat_b["id"], rule_ids=["r1"]),
        ],
    )
    with pytest.raises(ValueError):
        validate_extract(TARGET, [flat_a, flat_b], shared_unknown)

    explicit_none = dict(claim(bad, "r2"), id=None)
    none_answer = batch(x, y_bad) | dict(
        core_definitions=[x, explicit_none],
        source_coverage=[
            dict(source_id=good["id"], rule_ids=["r1"]),
            dict(source_id=bad["id"], rule_ids=["r2"]),
        ],
    )
    with pytest.raises(ValueError):
        validate_extract(TARGET, [good, bad], none_answer)


def test_structural_objects_cannot_be_overridden_by_mentions_and_filters_require_unique_field():
    prop = source("| 属性甲 | 说明乙 |", statement_type="definition", normalized_term=TARGET)
    prop["mentions"][0]["object"] = "说明乙"
    c_prop = claim(prop, statement_type="definition", object="说明乙", exceptions=[])
    assert validate_extract(TARGET, [prop], batch(c_prop))[1]

    agg, agg_answer = formula_batch(
        "| 汇总方式 | `SUM(col_a)` |", formula="SUM(col_a)", object="汇总方式"
    )
    agg["mentions"][0]["object"] = "汇总方式"
    assert validate_extract(TARGET, [agg], agg_answer)[1]

    for pred, obj in (
        ("a = 1 AND b = 2", "a"),
        ("a = 1 AND b LIKE 'X%'", "a"),
        ("a = 1 AND b BETWEEN 1 AND 2", "a"),
        ("a = 1 AND LOWER(b) = 2", "a"),
        ("a = b", "a"),
        ("db1.t.id = db2.t.id", "t.id"),
        ("/* note */ a = 1", "a"),
        ("1 = a AND 2 = b", "a"),
        ("a = 1 且 b ≥ 2", "a"),
        ("a = 1 且 b /* note */ = 2", "a"),
        ("a = 1 且 (b) = 2", "a"),
        ("a = 1 且 b IS TRUE", "a"),
        ("a = 1 且 b IS /*note*/ NULL", "a"),
        ("a = 1 且 /*note*/", "a"),
        ("a = 1 且 -- note", "a"),
        ("a = 1 且 同时b ≥ 2", "a"),
        ("a = 1 FOR SHARE", "a"),
        ("a = 1 ORDER BY b", "a"),
    ):
        for raw in (f"| 类别 | {pred} |", pred):
            multi = source(raw, statement_type="filter", normalized_term=TARGET)
            multi["mentions"][0]["object"] = obj
            c_multi = claim(
                multi, statement_type="filter", object=obj, conditions=[pred], exceptions=[]
            )
            assert validate_extract(
                TARGET,
                [multi],
                batch(c_multi) | dict(core_definitions=[], filters_and_exclusions=[c_multi]),
            )[1], (raw, obj)

    for row, cond in (
        ("| 类别 | col_a LIKE 'X%' |", "col_a LIKE 'X%'"),
        ("| **`属性甲`** | 按对应字段筛选或分组 |", "按对应字段筛选或分组"),
    ):
        flt = source(row, statement_type="filter", normalized_term=TARGET)
        for obj in ("类别", "属性甲", "col_a", TARGET):
            c_flt = claim(
                flt, statement_type="filter", object=obj, conditions=[cond], exceptions=[]
            )
            issues = validate_extract(
                TARGET,
                [flt],
                batch(c_flt) | dict(core_definitions=[], filters_and_exclusions=[c_flt]),
            )[1]
            assert bool(issues) == (obj != "col_a" or "LIKE" not in cond)


@pytest.mark.parametrize(
    "sql",
    [
        "zx <= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S')",
        "DATE_TRUNC('day', zx) >= '2026-01-01'",
        *[f"CAST(zx AS {kind}) >= '2026-01-01'" for kind in ("DATE", "DATETIME", "TIMESTAMP")],
        "zx LIKE 'Q%'",
        "zx ILIKE 'q%'",
        "zx LIKE '甲或乙，丙且丁,戊；己'",
        "zx = '甲''或乙'",
        r"zx = '甲\'或乙'",
        r"zx = '甲\\或乙，丙'",
        "zx BETWEEN 1 AND 30",
        "CASE WHEN zx = 'X' THEN 'A' ELSE 'B' END = 'A'",
        "IF(zx=1,2,3) = 2",
        "在本场景内使用 `zx = 'Q'`",
    ],
)
def test_bounded_single_field_filter_requires_complete_condition(sql):
    s, answer = filter_batch(
        ["示意（值仅示例）", sql], object="zx", unit="不适用", conditions=[sql]
    )
    assert not validate_extract(TARGET, [s], answer)[1]
    for cond in ([], [sql[1:]]):
        answer["filters_and_exclusions"][0]["rule"]["conditions"] = cond
        assert validate_extract(TARGET, [s], answer)[1]


@pytest.mark.parametrize(
    "sql",
    [
        "zx = STR_TO_TIME(zy, '%Y')",
        "zx = STR_TO_DATE('a','%Y')",
        "zx=STR_TO_TIME('a','%Y',)",
        "zx=STR_TO_TIME('a',1)",
        "zx=STR_TO_TIME('a','foo')",
        "zx=STR_TO_TIME('a','%Y%')",
        "zx=CAST(1 AS DATE)",
        "zx=1\u00a0OR zx=2",
        "DATE_TRUNC('oops',zx)=1",
        "DATE_TRUNC(zy,zx)=1",
        "CAST(zx AS INT)=1",
        "CAST(zx AS DATE(1))=1",
        "CASE WHEN zx=1 THEN zy ELSE 0 END=1",
        "CASE WHEN zx=1 THEN 1 END=1",
        "CASE WHEN zx=1 1 ELSE 0 END=1",
        "IF(zx=1,2)=2",
        "IF(zx=1,2,3,)=2",
        "zx=1 OR 1=1",
        "zx=1 AND TRUE",
        "zx LIKE 1",
        "zx LIKE 'Q%' ESCAPE fn_x()",
        "zx BETWEEN 1 AND",
        "zx BETWEEN 1 AND zy",
        "zx LIKE 'A%' 或 1",
        "zx LIKE 'A%'，1",
        "zx BETWEEN 1 AND 4 或",
        "zx BETWEEN (NULL) AND (TRUE)",
        "zx IS TRUE",
        "zx IS FALSE",
        "zx IS NOT TRUE",
        "zx IS NOT FALSE",
        "zx IN (1,)",
        "zx=1;",
        "zx=1 -- x",
        "zx=1\u200b",
        "zx=(SELECT zy FROM tx)",
        "zx=fn_x(1)",
        "在本场景内使用 `zx = 1` OR 1=1",
        "在本场景内使用 `zx = 1`，但不含乙",
        "在本场景内使用 `zx = 1` 和 `zx = 2`",
        "(" * 33 + "zx=1" + ")" * 33,
        "zx IN (" + ",".join(["1"] * 256) + ")",
    ],
)
def test_unproven_filter_cannot_be_rescued_by_explicit_object(sql):
    s, answer = filter_batch(["样本甲", sql], object="zx", unit="不适用", conditions=[sql])
    s["mentions"][0]["object"] = "zx"
    assert validate_extract(TARGET, [s], answer)[1]


@pytest.mark.parametrize(
    "sql",
    [
        "zx LIKE 'Q%'",
        "zx ILIKE 'q%'",
        "zx BETWEEN 1 AND 3",
        "在本场景内使用 `zx = 'Q'`",
        "CAST(zx AS DATE) >= '2025-01-01'",
        "CASE WHEN zx=1 THEN 2 ELSE 0 END = 2",
        "zx IS NULL",
        "zx LIKE '不含或，且;；'",
        "zx IN ('甲''或乙', '退款，且运费')",
    ],
)
def test_standalone_positive_filter_cannot_be_moved_to_exceptions(sql):
    s = source(sql, statement_type="filter", normalized_term=TARGET)
    x = claim(s, statement_type="filter", object="zx", exceptions=[sql])
    answer = batch(x) | dict(core_definitions=[], filters_and_exclusions=[x])
    assert validate_extract(TARGET, [s], answer)[1]
    x["rule"].update(conditions=[sql], exceptions=[])
    assert not validate_extract(TARGET, [s], answer)[1]


@pytest.mark.parametrize(
    "sql",
    [
        "zx IS TRUE",
        "zx IS FALSE",
        "zx IS NOT TRUE",
        "zx IS NOT FALSE",
        "zx LIKE 'A%' 或 1",
        "zx BETWEEN 1 AND 4 或",
    ],
)
def test_standalone_unproven_sql_blocks_even_with_literal_qualifiers(sql):
    s = source(sql, statement_type="filter", normalized_term=TARGET)
    x = claim(s, statement_type="filter", object="zx", exceptions=[])
    answer = batch(x) | dict(core_definitions=[], filters_and_exclusions=[x])
    for conditions, exceptions in [([], []), ([sql], []), ([], [sql])]:
        x["rule"].update(conditions=conditions, exceptions=exceptions)
        assert validate_extract(TARGET, [s], answer)[1]


@pytest.mark.parametrize("sql", ["zx IS NOT NULL", "(zx IS NOT NULL)", "zx NOT IN (1,2)"])
def test_negative_filter_requires_complete_exception(sql):
    s = source(sql, statement_type="filter", normalized_term=TARGET)
    x = claim(s, statement_type="filter", object="zx", exceptions=[sql])
    answer = batch(x) | dict(core_definitions=[], filters_and_exclusions=[x])
    assert not validate_extract(TARGET, [s], answer)[1]
    for cond in ([], [sql]):
        x["rule"].update(conditions=cond, exceptions=[])
        assert validate_extract(TARGET, [s], answer)[1]


def test_mixed_filter_cannot_hide_unexplained_sql_tail_in_exception():
    cell = "zx LIKE 'A%'，不含甲 或 1"
    s, answer = filter_batch([cell], object="zx", conditions=[], exceptions=[cell], unit="不适用")
    assert validate_extract(TARGET, [s], answer)[1]


def test_period_filter_accepts_only_complete_matching_interval():
    rhs = "zz.tx >= start_time AND zz.tx < end_time"
    keys = []
    for raw in (
        rhs,
        rhs.replace("AND", "OR"),
        rhs.replace("zz.tx <", "ty <"),
        rhs.replace("start_time", "zz.start_time"),
        rhs + " AND zz.tx=1",
        rhs.replace("start_time", "`start_time`"),
    ):
        s = source("统计期间 = " + raw, statement_type="filter", normalized_term=TARGET)
        for cond in (raw, s["text"], raw.split(" AND")[0]):
            x = claim(s, statement_type="filter", object="zz.tx", conditions=[cond], exceptions=[])
            rules, issues = validate_extract(
                TARGET, [s], batch(x) | dict(core_definitions=[], filters_and_exclusions=[x])
            )
            if raw == rhs and cond in (raw, s["text"]):
                assert not issues
                canonical = canonical_rule_for_agreement(s, rules[s["id"]][0])
                assert canonical.conditions == [rhs]
                keys.append(stage2_agreement_key(s, canonical))
            else:
                assert issues
    assert keys[0] == keys[1]


@pytest.mark.parametrize(
    ("subject", "obj", "scope"),
    [
        (f"看{TARGET}", TARGET, "按本场景统计，并明确范围为样本甲、乙"),
        ("样本甲的样本值", "样本甲的样本值", "在统一统计范围内按对应字段筛选或分组"),
    ],
)
def test_natural_filter_needs_typed_subject_and_complete_operational_scope(subject, obj, scope):
    for value in [
        scope,
        scope + " zx =",
        scope + " `zx`",
        scope + " SELECT zx",
        scope + "\u200b",
        "普通说明",
    ]:
        s, answer = filter_batch([subject, value], object=obj, unit="不适用", conditions=[value])
        assert bool(validate_extract(TARGET, [s], answer)[1]) == (value != scope)
        if value == scope:
            x = answer["filters_and_exclusions"][0]["rule"]
            x["conditions"] = []
            assert validate_extract(TARGET, [s], answer)[1]
            x["conditions"] = [value]
            s["mentions"][0].pop("statement_type")
            assert validate_extract(TARGET, [s], answer)[1]


def test_equivalent_assignment_and_expression_across_two_sources_do_not_conflict():
    text = f"{TARGET} = SUM(col_a)"
    s1 = source(text, line=10, mention_role="formula", statement_type="formula")
    s2 = source(text, line=20, mention_role="formula", statement_type="formula")
    c1 = claim(
        s1,
        "r1",
        statement_type="formula",
        object=TARGET,
        formula=text,
        exceptions=[],
    )
    c2 = claim(
        s2,
        "r2",
        statement_type="formula",
        object=TARGET,
        formula="SUM(col_a)",
        exceptions=[],
    )
    answer = batch(c1, c2) | dict(core_definitions=[], formulas_and_grains=[c1, c2])
    rules, pending = validate_extract(TARGET, [s1, s2], answer)
    assert not pending
    assert len(rules[s1["id"]]) == 1 and len(rules[s2["id"]]) == 1


def test_variant_boilerplate_and_corroborated_special_scope_ground_in_stage2():
    for text, next_line in (
        ("## 筛选值分布（多值组合 = 口径不固定，编排器需验证）", None),
        ("## 来源（查询次数累计，消歧③频率排序数据源）", None),
        ("| 维度 | 可拆 | 来源 | 限制 |", "|---|---|---|---|"),
    ):
        s = source(text, line=10, mention_role="note", statement_type="skip")
        s["source_kind"] = "VARIANT_BOILERPLATE"
        if next_line is not None:
            s["next_line"] = next_line
        s["mentions"][0].update(
            triage_category="SKIP_DISTILL",
            normalized_term=TARGET,
            business_domain="交易域",
            applicable_scope="指标变体",
            effective_from=None,
        )
        c = {
            "id": "r1",
            "source_id": s["id"],
            "quote": text,
            "rule": {
                "target": TARGET,
                "business_domain": "交易域",
                "applicable_scope": "指标变体",
                "statement_type": "skip",
                "assertion": text,
            },
        }
        rules, pending = validate_extract(TARGET, [s], batch(c))
        assert not pending and len(rules[s["id"]]) == 1
        if next_line is not None:
            s_bad = dict(s, next_line="not a separator")
            assert validate_extract(TARGET, [s_bad], batch(c))[1]

    prop_text = "| 物理字段 | `col_a` |"
    s_prop = source(prop_text, line=5, mention_role="note", statement_type="skip")
    s_prop["source_kind"] = "FIELD_SOURCE"
    s_prop["table_header"] = "| 项目 | 口径 |"
    s_prop["source_titles"] = ["特殊样本"]
    s_prop["mentions"][0].update(
        triage_category="SKIP_DISTILL",
        normalized_term="特殊样本",
        business_domain="交易域",
        applicable_scope="特殊样本",
        effective_from=None,
    )
    c_prop = {
        "id": "r1",
        "source_id": s_prop["id"],
        "quote": prop_text,
        "rule": {
            "target": "特殊样本",
            "business_domain": "交易域",
            "applicable_scope": "特殊样本",
            "statement_type": "skip",
            "assertion": prop_text,
        },
    }
    rules_ok, pending_ok = validate_extract("特殊样本", [s_prop], batch(c_prop))
    assert not pending_ok and len(rules_ok[s_prop["id"]]) == 1
    s_uncorroborated = dict(s_prop, source_titles=[])
    assert validate_extract("特殊样本", [s_uncorroborated], batch(c_prop))[1]

    for ref_text in ("见[结构](a.md)", "| 特殊样本 | 使用[结构](../detail.md)中的占比规则 |"):
        s_ref = source(ref_text, line=8, mention_role="context", statement_type="reference")
        s_ref["source_titles"] = ["特殊样本"]
        s_ref["mentions"][0].update(
            triage_category="SCENARIO_CONTEXT",
            normalized_term="特殊样本",
            business_domain="交易域",
            applicable_scope="特殊样本",
            effective_from=None,
        )
        c_ref = {
            "id": "r1",
            "source_id": s_ref["id"],
            "quote": ref_text,
            "rule": {
                "target": "特殊样本",
                "business_domain": "交易域",
                "applicable_scope": "特殊样本",
                "statement_type": "reference",
                "assertion": ref_text,
            },
        }
        ref_rules, ref_pending = validate_extract("特殊样本", [s_ref], batch(c_ref))
        assert not ref_pending and len(ref_rules[s_ref["id"]]) == 1
        assert validate_extract("特殊样本", [dict(s_ref, source_titles=[])], batch(c_ref))[1]

    import json
    from types import SimpleNamespace

    from semantica_agent.modules.distillation import semantic_batches
    from semantica_agent.request_budget import ModelBudget

    models = [
        SimpleNamespace(model="g", window=ModelBudget(window=32768, output=1024, margin=512)),
        SimpleNamespace(model="v", window=ModelBudget(window=32768, output=1024, margin=512)),
    ]
    probe = dict(s_prop, sentinel_internal_field="never_leak")
    packed = semantic_batches._batch("特殊样本", [probe], models, 12_000)
    for req in (packed.generate, packed.verify):
        payload = json.loads(json.loads(req)["messages"][1]["content"])
        assert "comparison_source_ids" not in payload
        wire_src = payload["sources"][0]
        assert set(wire_src.keys()) == {"id", "anchor", "text", "mentions"}


@pytest.mark.parametrize("obj", [TARGET, "汇总方式", "col_a"])
def test_two_column_aggregate_uses_target_in_both_passes(obj):
    s, answer = formula_batch("| 汇总方式 | `SUM(col_a)` |", formula="SUM(col_a)", object=obj)
    rule = Rule(**answer["formulas_and_grains"][0]["rule"])
    assert bool(validate_extract(TARGET, [s], answer)[1]) == (obj != TARGET)
    assert (stage2_agreement_key(s, rule) is None) == (obj != TARGET)


def test_two_distinct_aggregate_cells_cannot_ground_one_formula():
    s, answer = formula_batch("| SUM(col_b) | SUM(col_a) |", formula="SUM(col_a)")
    assert validate_extract(TARGET, [s], answer)[1]


@pytest.mark.parametrize("reverse", [False, True])
def test_assignment_and_expression_have_one_verified_formula(reverse):
    from semantica_agent.modules.distillation.semantic_batches import Batch
    from semantica_agent.modules.distillation.semantic_pipeline import _extract

    expression = "SUM(col_a)"
    text = f"{TARGET} = {expression}"
    s, full = formula_batch(text)
    _, rhs = formula_batch(text, formula=expression)
    verified, issues = _extract(
        Batch([s], b"map", b"verify"),
        TARGET,
        lambda stage, request: full if (stage == "map") == reverse else rhs,
    )
    assert not issues
    (rule,) = verified[s["id"]]
    assert rule.formula == text and rule.assertion == text


@pytest.mark.parametrize(
    "surface",
    [
        "其他 = SUM(col_a)",
        f"{TARGET} =",
        f"{TARGET} = prefix + SUM(col_a)",
        f"{TARGET} = SUM(col_a) + suffix",
        f"{TARGET} = SUM(col_a);",
        f"{TARGET} = SUM(col_a) -- end",
        f"{TARGET} = SUM(col_a)\nFROM tbl_a",
        f"{TARGET} = SUM(col_a), col_b",
    ],
)
def test_assignment_is_never_truncated(surface):
    for formula in (surface, "SUM(col_a)", f"{TARGET} = SUM(col_a)"):
        s, answer = formula_batch(surface, formula=formula)
        assert validate_extract(TARGET, [s], answer)[1]


def test_implicit_definition_subject_accepts_target_and_rejects_invented_label():
    from semantica_agent.modules.distillation.evidence_identity import parse_statement

    text = "- 类型: `sum`\n- 聚合: `SUM(...)`"
    s = source(text, line=183, mention_role="primary_def", statement_type="definition")
    s["mentions"][0].update(normalized_term=TARGET, applicable_scope="口径A")
    c_target = claim(
        s,
        "r1",
        statement_type="definition",
        object=TARGET,
        applicable_scope="口径A",
        formula=None,
        exceptions=[],
    )
    rules, pending = validate_extract(TARGET, [s], batch(c_target))
    assert not pending
    assert len(rules[s["id"]]) == 1
    assert canonical_rule_for_agreement(s, rules[s["id"]][0]) is not None

    c_invented = claim(
        s,
        "r1",
        statement_type="definition",
        object="类型",
        applicable_scope="口径A",
        formula=None,
        exceptions=[],
    )
    bad_rules, bad_pending = validate_extract(TARGET, [s], batch(c_invented))
    assert bad_rules[s["id"]] == []
    assert s["id"] in bad_pending
    assert canonical_rule_for_agreement(s, parse_statement(c_invented["rule"])) is None


def test_table_formula_and_scope_qualifiers_preserve_strict_boundaries():
    row_a = (
        "| 有效订单 | `SUM(col_a)` | `col_b = 'X'` + 最新全量快照 + `dt` 时间范围 | "
        "指定完成期间内的某产品总利润 |"
    )
    s_a = source(row_a, line=70, mention_role="formula", statement_type="formula")
    s_a["mentions"][0].update(normalized_term=TARGET, applicable_scope="订单体系")
    c_a = claim(
        s_a,
        "r1",
        statement_type="formula",
        object=TARGET,
        applicable_scope="订单体系",
        formula="SUM(col_a)",
        conditions=["`col_b = 'X'` + 最新全量快照 + `dt` 时间范围"],
        exceptions=[],
    )
    rules_a, pending_a = validate_extract(
        TARGET, [s_a], batch(c_a) | dict(core_definitions=[], formulas_and_grains=[c_a])
    )
    assert not pending_a
    assert len(rules_a[s_a["id"]]) == 1

    c_cell_only = claim(
        s_a,
        "r1",
        statement_type="formula",
        object=TARGET,
        applicable_scope="订单体系",
        assertion="SUM(col_a)",
        formula="SUM(col_a)",
        conditions=["`col_b = 'X'` + 最新全量快照 + `dt` 时间范围"],
        exceptions=[],
    )
    _, pending_cell_only = validate_extract(
        TARGET,
        [s_a],
        batch(c_cell_only) | dict(core_definitions=[], formulas_and_grains=[c_cell_only]),
    )
    assert s_a["id"] in pending_cell_only

    c_plus_split = claim(
        s_a,
        "r1",
        statement_type="formula",
        object=TARGET,
        applicable_scope="订单体系",
        formula="SUM(col_a)",
        conditions=["`col_b = 'X'`", "最新全量快照", "`dt` 时间范围"],
        exceptions=[],
    )
    _, pending_split = validate_extract(
        TARGET,
        [s_a],
        batch(c_plus_split) | dict(core_definitions=[], formulas_and_grains=[c_plus_split]),
    )
    assert s_a["id"] in pending_split

    row_b = "| 看合计利润、明细汇总 | 使用本指标，产品范围为 `A` 和 `B` |"
    s_b = source(row_b, line=40, mention_role="primary_def", statement_type="definition")
    s_b["mentions"][0].update(normalized_term="合计利润", applicable_scope="订单体系")
    c_b = claim(
        s_b,
        "r2",
        target="合计利润",
        statement_type="definition",
        object="看合计利润、明细汇总",
        applicable_scope="订单体系",
        formula=None,
        conditions=["使用本指标，产品范围为 `A` 和 `B`"],
        exceptions=[],
    )
    rules_b, pending_b = validate_extract("合计利润", [s_b], batch(c_b))
    assert not pending_b
    assert len(rules_b[s_b["id"]]) == 1


@pytest.mark.parametrize("tag", ["(值仅示例)", "（值仅示例）"])
def test_example_metadata_does_not_hide_real_table_condition(tag):
    for tail in ("", "，仅工作日"):
        text = f"| 时间筛选{tag}{tail} | `col_a = 1` |"
        s = source(text, statement_type="filter")
        x = claim(
            s, statement_type="filter", object="col_a", conditions=["`col_a = 1`"], exceptions=[]
        )
        answer = batch(x) | dict(core_definitions=[], filters_and_exclusions=[x])
        if tail:
            assert validate_extract(TARGET, [s], answer)[1]
            x["rule"]["conditions"].insert(0, "仅工作日")
        rules, pending = validate_extract(TARGET, [s], answer)
        assert not pending
        canonical = canonical_rule_for_agreement(s, rules[s["id"]][0])
        assert canonical.assertion == x["quote"] == text
        assert canonical.conditions == x["rule"]["conditions"]


@pytest.mark.parametrize(
    "text,obj",
    [
        ("- 依赖字段: `col_a`\n- 时间过滤：继承外层 WHERE 的时间范围条件", TARGET),
    ],
)
def test_descriptive_metadata_keeps_raw_evidence(text, obj):
    s = source(text, normalized_term=TARGET, statement_type="definition")
    x = claim(s, object=obj, exceptions=[])
    rules, pending = validate_extract(TARGET, [s], batch(x))
    assert not pending
    rule = canonical_rule_for_agreement(s, rules[s["id"]][0])
    assert rule.assertion == text and not rule.conditions and not rule.exceptions


@pytest.mark.parametrize(
    "restriction",
    [
        "仅计入某主体的某金额",
        "不计入某主体的某金额",
        "通过才计入某主体的某金额",
        "若通过计入某主体的某金额",
        "审核通过后计入金额",
        "退款成功时计入金额",
        "退款计入订单金额。",
        "计入已支付且已发货的订单",
        "退款经业务规则调整后计入订单的金额",
        "计入支付且审核通过的订单",
        "计入状态为A的订单",
        "计入工作日的订单",
        "计入周末的订单金额",
        "计入上月的销售收入",
        "计入2025年的营业收入",
        "col_a > 0 计入某主体的某金额",
        "时间过滤：仅在满足某条件时使用",
        "时间过滤：不包含某范围",
        "时间过滤：继承外层 WHERE 的时间范围条件且仅工作日",
        "依赖字段: `col_a`，不含甲类",
        "时间筛选(值仅示例)，自2026年起生效",
    ],
)
def test_operational_metadata_still_requires_qualifiers(restriction):
    s = source(f"| 属性 | {restriction} |", statement_type="definition", normalized_term=TARGET)
    x = claim(s, object="属性", exceptions=[])
    assert validate_extract(TARGET, [s], batch(x))[1]
    x["rule"]["exceptions" if "不" in restriction else "conditions"] = [restriction]
    assert not validate_extract(TARGET, [s], batch(x))[1]
    if restriction.startswith("计入"):
        s_prose = source(restriction, statement_type="definition", normalized_term=TARGET)
        x_prose = claim(s_prose, object=TARGET, exceptions=[])
        assert validate_extract(TARGET, [s_prose], batch(x_prose))[1]


@pytest.mark.parametrize("tail", [" + 1", " / NULLIF(SUM(bx), 0)", " AS alias_x", " FROM table_x"])
def test_composite_formula_cannot_be_truncated(tail):
    expr = "SUM(CASE WHEN x = 1 THEN y ELSE 0 END)"
    s, answer = formula_batch(expr + tail, formula=expr)
    assert validate_extract(TARGET, [s], answer)[1]


def test_table_and_assignment_ignore_only_proven_wrapper_conflict():
    for sql in ("SUM(ax)", "SUM(bx)"):
        a, first = formula_batch("| 汇总方式 | `SUM(ax)` |", formula="SUM(ax)")
        b, second = formula_batch(f"{TARGET} = {sql}", formula=sql)
        x, y = first["formulas_and_grains"][0], second["formulas_and_grains"][0]
        y["id"] = "r2"
        answer = batch(x, y) | dict(core_definitions=[], formulas_and_grains=[x, y])
        for report in ([], [dict(left_id="r1", right_id="r2", difference="包装", reason="核实")]):
            answer["intra_batch_conflicts"] = report
            _, issues = validate_extract(TARGET, [a, b], answer)
            assert set(issues) == (set() if sql == "SUM(ax)" else {a["id"], b["id"]})


def test_property_layouts_preserve_operational_clauses_and_exact_grain():
    for key, value, grain, conditions, exceptions in [
        (
            "业务粒度",
            "样本项 `gx`；不据此声明物理唯一性",
            "样本项 `gx`",
            [],
            ["不据此声明物理唯一性"],
        ),
        (
            "适用范围",
            "甲中的乙扣减；正常样本以负数计入",
            "不适用",
            ["甲中的乙扣减", "正常样本以负数计入"],
            [],
        ),
        ("快照口径", "实际最新全量快照；sx 为快照版本", "不适用", [], []),
        ("币种与方向", "元；保留字段实际正负值", "不适用", [], []),
        ("数据范围", "仅保留正值", "不适用", ["仅保留正值"], []),
    ]:
        s = source(f"| {key} | {value} |", statement_type="definition", normalized_term=TARGET)
        x = claim(s, object=key, grain=grain, conditions=conditions, exceptions=exceptions)
        rules, issues = validate_extract(TARGET, [s], batch(x))
        assert not issues, key
        canonical = canonical_rule_for_agreement(s, rules[s["id"]][0])
        assert key not in canonical.conditions
        x["rule"].update(
            conditions=conditions[1:] if conditions or exceptions else [value], exceptions=[]
        )
        assert validate_extract(TARGET, [s], batch(x))[1]


def test_many_mixed_table_cells_match_only_exact_order():
    cells = [f"仅甲{i}；不含乙{i}" for i in range(40)]
    s = source("| 主体 | " + " | ".join(cells) + " |", statement_type="definition", object="主体")
    x = claim(s, object="主体", exceptions=cells)
    assert not validate_extract(TARGET, [s], batch(x))[1]
    x["rule"]["exceptions"] = cells[::-1]
    assert validate_extract(TARGET, [s], batch(x))[1]


@pytest.mark.parametrize("left", ["只过滤样本甲", "用样本均值代替总值"])
def test_anti_pattern_header_requires_complete_left_exception(left):
    s = source(
        f"| {left} | 仅计入样本乙 |",
        statement_type="boundary",
        mention_role="boundary_patch",
        normalized_term=TARGET,
    )
    s["table_header"] = "| 错误做法 | 正确做法 |"
    x = claim(
        s, object=left, statement_type="boundary", conditions=["仅计入样本乙"], exceptions=[left]
    )
    answer = batch(x) | dict(core_definitions=[], exceptions_and_boundaries=[x])
    rules, issues = validate_extract(TARGET, [s], answer)
    assert not issues
    assert canonical_rule_for_agreement(s, rules[s["id"]][0]).exceptions == [left]
    for change in [dict(exceptions=[]), dict(exceptions=[left[:2]]), dict(conditions=[])]:
        assert validate_extract(
            TARGET, [s], answer | dict(exceptions_and_boundaries=[dict(x, rule=x["rule"] | change)])
        )[1]
    s["table_header"] = "| 做法甲 | 做法乙 |"
    assert validate_extract(TARGET, [s], answer)[1]


@pytest.mark.parametrize("rhs", ["样本共同基础范围", "仅限样本甲", "不含样本乙", "自2026年起生效"])
def test_explicit_property_precedes_implicit_target_and_preserves_restrictions(rhs):
    s = source("数据范围 = " + rhs, statement_type="definition", normalized_term=TARGET)
    x = claim(s, object="数据范围", exceptions=[])
    if not rhs.startswith("样本"):
        assert validate_extract(TARGET, [s], batch(x))[1]
        x["rule"]["exceptions" if rhs.startswith("不") else "conditions"] = [rhs]
    assert not validate_extract(TARGET, [s], batch(x))[1]
    x["rule"]["object"] = TARGET
    assert validate_extract(TARGET, [s], batch(x))[1]


@pytest.mark.parametrize("rhs", ["ax = 1", "SUM(ax)", "ax + bx", "`样本甲", "甲 > 乙"])
def test_invalid_property_body_cannot_ground_assignment(rhs):
    s = source("数据快照 = " + rhs, statement_type="definition", normalized_term=TARGET)
    x = claim(s, object=TARGET, exceptions=[], conditions=[s["text"]])
    assert validate_extract(TARGET, [s], batch(x))[1]


def test_anaphoric_boundary_requires_typed_target_and_full_exception():
    negative = "不能再次追加到样本甲或样本乙之上"
    s = source(
        f"本指标属于[样本甲](../a.md)，{negative}。",
        statement_type="boundary",
        mention_role="boundary_patch",
        normalized_term=TARGET,
    )
    x = claim(s, statement_type="boundary", object=TARGET, exceptions=[negative])
    answer = batch(x) | dict(core_definitions=[], exceptions_and_boundaries=[x])
    assert not validate_extract(TARGET, [s], answer)[1]
    x["rule"]["exceptions"] = [negative[:6]]
    assert validate_extract(TARGET, [s], answer)[1]
    x["rule"]["exceptions"] = [negative]
    s["mentions"][0]["normalized_term"] = "另一目标"
    assert validate_extract(TARGET, [s], answer)[1]


def test_descriptive_difference_does_not_mask_other_negations():
    for phrase in [
        "为不同结构项目",
        "不同意合并",
        "不同步计算",
        "不同时计入",
        "不同于原规则",
        "不同渠道不得重复计算",
    ]:
        s = source(
            f"样本甲和样本乙{phrase}，不因名称相近而合并或重复计入。",
            statement_type="definition",
            normalized_term=TARGET,
        )
        x = claim(s, object=TARGET, exceptions=["不因名称相近而合并或重复计入"])
        assert bool(validate_extract(TARGET, [s], batch(x))[1]) == (phrase != "为不同结构项目")
        x["rule"]["exceptions"] = ["不因名称相近而合并"]
        assert validate_extract(TARGET, [s], batch(x))[1]


def test_stage2_map_system_contains_narrative_and_table_rules():
    from semantica_agent.modules.distillation.semantic_extract import MAP_SYSTEM

    for kind in ("skip", "reference", "process", "scenario"):
        assert f'"statement_type":"{kind}"' in MAP_SYSTEM
        assert f'"id":"claim-{kind}","source_id":"source-{kind}","quote":' in MAP_SYSTEM
    assert "绝不按 + 拆分" in MAP_SYSTEM
    assert "不得把单个单元格作为 assertion" in MAP_SYSTEM


@pytest.mark.parametrize(
    "title",
    ["非标收入", "非ABC指标", "销售额（暂）", "销售额(暂)", "有效订单额", "特殊指标"],
)
def test_grounded_overview_uses_shared_metric_title_classifier(title):
    line = f"# 指标：{title}"
    s = source(line, line=1, mention_role="note", statement_type="skip")
    s["source_kind"] = "OVERVIEW_BOILERPLATE"
    s["mentions"][0].update(
        triage_category="SKIP_DISTILL",
        normalized_term=title,
        business_domain="交易域",
        applicable_scope="指标概览标题",
        effective_from=None,
    )
    c = {
        "id": "r1",
        "source_id": s["id"],
        "quote": line,
        "rule": {
            "target": title,
            "business_domain": "交易域",
            "applicable_scope": "指标概览标题",
            "statement_type": "skip",
            "assertion": line,
        },
    }
    rules, pending = validate_extract(title, [s], batch(c))
    assert not pending
    assert len(rules[s["id"]]) == 1


@pytest.mark.parametrize("title", ["销售额仅限国内", "销售额退款不计入", "非会员订单", "有效期"])
def test_grounded_restricted_metric_title_stays_rejected(title):
    line = f"# 指标：{title}"
    s = source(line, line=1, mention_role="note", statement_type="skip")
    s["source_kind"] = "OVERVIEW_BOILERPLATE"
    s["mentions"][0].update(
        triage_category="SKIP_DISTILL",
        normalized_term=title,
        business_domain="交易域",
        applicable_scope="指标概览标题",
        effective_from=None,
    )
    c = {
        "id": "r1",
        "source_id": s["id"],
        "quote": line,
        "rule": {
            "target": title,
            "business_domain": "交易域",
            "applicable_scope": "指标概览标题",
            "statement_type": "skip",
            "assertion": line,
        },
    }
    rules, pending = validate_extract(title, [s], batch(c))
    assert rules[s["id"]] == []
    assert s["id"] in pending


def test_overview_scope_needs_a_single_corroborated_title():
    title = "特殊样本"
    s = source(
        f"# 指标：{title}",
        mention_role="note",
        statement_type="skip",
        triage_category="SKIP_DISTILL",
        effective_from=None,
        applicable_scope=title,
        normalized_term=title,
    )
    s["source_kind"] = "OVERVIEW_BOILERPLATE"
    c = claim(s)
    c["rule"] = dict(
        statement_type="skip",
        target=title,
        applicable_scope=title,
        business_domain=s["mentions"][0]["business_domain"],
        assertion=s["text"],
    )
    for titles in ([], [title], [title, "其他样本"]):
        s["source_titles"] = titles
        assert bool(validate_extract(title, [s], batch(c))[1]) == (titles != [title])


def test_condition_ticks_are_preserved_in_plus_joined_cells():
    cell = "`zx = 'Q'` + 最新全量快照 + `tx` 时间范围"
    s, answer = formula_batch(
        f"| {TARGET} | `SUM(ax)` | {cell} |", formula="SUM(ax)", conditions=[cell]
    )
    assert not validate_extract(TARGET, [s], answer)[1]
    for changed in (
        [cell.replace("`", "")],
        cell.split(" + "),
        [cell.replace("最新全量快照 + ", "")],
    ):
        answer["formulas_and_grains"][0]["rule"]["conditions"] = changed
        assert validate_extract(TARGET, [s], answer)[1]


def test_grounded_quote_remains_verbatim_for_overview_titles():
    line = "# 指标：非标收入"
    s = source(line, line=1, mention_role="note", statement_type="skip")
    s["source_kind"] = "OVERVIEW_BOILERPLATE"
    s["mentions"][0].update(
        triage_category="SKIP_DISTILL",
        normalized_term="非标收入",
        business_domain="交易域",
        applicable_scope="指标概览标题",
        effective_from=None,
    )
    c = {
        "id": "r1",
        "source_id": s["id"],
        "quote": "指标：非标收入",
        "rule": {
            "target": "非标收入",
            "business_domain": "交易域",
            "applicable_scope": "指标概览标题",
            "statement_type": "skip",
            "assertion": "指标：非标收入",
        },
    }
    rules, pending = validate_extract("非标收入", [s], batch(c))
    assert rules[s["id"]] == []
    assert s["id"] in pending


def test_compound_and_nested_sql_polarity_is_derived_recursively():
    for neg in ("zx NOT IN (1, 2) AND zx NOT IN (3, 4)", "(zx IS NOT NULL) AND (zx <> 2)"):
        s, ans = filter_batch(
            [neg, "说明"], object="zx", conditions=[], exceptions=[neg], unit="不适用"
        )
        assert not validate_extract(TARGET, [s], ans)[1], neg
        s_bad, ans_bad = filter_batch(
            [neg, "说明"], object="zx", conditions=[neg], exceptions=[], unit="不适用"
        )
        assert validate_extract(TARGET, [s_bad], ans_bad)[1], neg

    pos = "NOT (NOT (zx LIKE 'a%'))"
    s, ans = filter_batch(
        [pos, "说明"], object="zx", conditions=[pos], exceptions=[], unit="不适用"
    )
    assert not validate_extract(TARGET, [s], ans)[1]
    s_bad, ans_bad = filter_batch(
        [pos, "说明"], object="zx", conditions=[], exceptions=[pos], unit="不适用"
    )
    assert validate_extract(TARGET, [s_bad], ans_bad)[1]

    mixed = "zx = 1 AND zx <> 2"
    for conds, excs in (([mixed], []), ([], [mixed])):
        s_m, ans_m = filter_batch(
            [mixed, "说明"], object="zx", conditions=conds, exceptions=excs, unit="不适用"
        )
        assert validate_extract(TARGET, [s_m], ans_m)[1]

    for arith in (
        "zx % -2",
        "zx % - 2",
        "zx % - -2",
        "`zx` % - 2",
        "zx * `price`",
        "zx * `unit price`",
        'zx / "tax"',
        "2%zx",
        "zx DIV 2",
        "zx / .5",
        "zx + -1",
        "zx − .25",
        "hive . demo . events",
        "hive .demo",
        "hive. demo",
        "`hive`.`demo`",
        '来源表 "hive"."demo"."events"',
    ):
        s_a, ans_a = filter_batch(
            [arith, "说明"], object="zx", conditions=[arith], exceptions=[], unit="不适用"
        )
        assert validate_extract(TARGET, [s_a], ans_a)[1], arith

    s_fw, ans_fw = filter_batch(
        ["zx = 'A'", "业务默认筛选（≥９０％固定）"],
        object="zx",
        conditions=["zx = 'A'", "业务默认筛选（≥９０％固定）"],
        exceptions=[],
        unit="不适用",
    )
    assert not validate_extract(TARGET, [s_fw], ans_fw)[1]


@pytest.mark.parametrize("title", ["有效到", "有效结束"])
def test_temporal_effective_titles_cannot_ground_overview_skip(title):
    line = f"# 指标：{title}"
    s = source(
        line,
        mention_role="note",
        statement_type="skip",
        triage_category="SKIP_DISTILL",
        effective_from=None,
        applicable_scope=title,
        normalized_term=title,
    )
    s["source_kind"] = "OVERVIEW_BOILERPLATE"
    s["source_titles"] = [title]
    c = claim(s)
    c["rule"] = dict(
        statement_type="skip",
        target=title,
        applicable_scope=title,
        business_domain=s["mentions"][0]["business_domain"],
        assertion=line,
    )
    assert validate_extract(title, [s], batch(c))[1]
