"""S16.3 reduce verified claims without trusting model conflict resolution."""

import json

import pytest
from test_evidence_identity import RULE

from semantica_agent.modules.distillation.evidence_identity import Rule, semantic_fingerprint
from semantica_agent.request_budget import ModelBudget

WINDOW = ModelBudget(window=5000, output=640, margin=250)


def claim(**changes):
    return Rule(
        **(
            RULE
            | dict(
                conditions=[],
                exceptions=[],
                assertion="按订单实收",
                formula=None,
                statement_type="definition",
            )
            | changes
        )
    )


def forbidden(*args):
    pytest.fail("程序可确定的结论不应调用模型")


def reduce(by_source, *, window=WINDOW, invoke=forbidden):
    from semantica_agent.modules.distillation.semantic_reduce import reduce_rules

    return reduce_rules(by_source, window=window, model="test", invoke=invoke)


def test_duplicate_origins_share_rule_but_not_conflict_exemptions():
    old = claim(assertion="实收含税")
    new = claim(assertion="实收不含税", effective_from=old.effective_to, effective_to=None)
    other = claim(assertion="实收不含税", business_domain="运营")
    assert reduce({"a": [old], "b": [old, old]}) == ({semantic_fingerprint(old): old}, {})
    rules, blocked = reduce({"b": [old], "other": [other], "a": [old], "last": [new]})
    assert rules == {semantic_fingerprint(other): other}
    assert set(blocked) == {"a", "b", "last"}
    assert all("税" not in reason for reason in blocked.values())


def test_dimensions_and_independent_scopes_fit_when_history_does_not():
    calls = []

    def invoke(stage, request):
        assert stage == "reduce"
        assert len(request) <= WINDOW.input_limit
        packet = json.loads(request)
        assert packet["max_tokens"] == WINDOW.output_reserve
        data = json.loads(packet["messages"][1]["content"])
        assert len(data["rules"]) == 2
        for key, body in data["rules"].items():
            assert key == semantic_fingerprint(Rule(**body))
        calls.append((data["dimension"], request))
        return {"review": []}

    claims = {
        f"{region}-{kind}-{n}": [
            claim(
                applicable_scope=region,
                statement_type=kind,
                formula="实付-退款" if kind == "formula" else None,
                conditions=[f"渠道={n}"],
            )
        ]
        for region in ("北", "南")
        for kind in ("definition", "formula", "filter", "boundary")
        for n in (1, 2)
    }
    expected = {semantic_fingerprint(r): r for rules in claims.values() for r in rules}
    assert (
        len(json.dumps([r.model_dump() for r in expected.values()]).encode()) > WINDOW.input_limit
    )
    assert reduce(claims, invoke=invoke) == (expected, {})
    assert len(calls) == 8
    assert {d for d, _ in calls} == {
        "core_definitions",
        "formulas_and_grains",
        "filters_and_exclusions",
        "exceptions_and_boundaries",
    }
    first = calls.copy()
    calls.clear()
    reduce(dict(reversed(list(claims.items()))), invoke=invoke)
    assert calls == first


@pytest.mark.parametrize("option", [dict(target_input=400), dict(output=100)])
def test_unsplittable_group_stops_before_call_without_losing_independent_group(option):
    a = claim(conditions=["机票"])
    b = claim(conditions=["火车票"])
    independent = claim(effective_from="2026-07-01", effective_to=None)
    rules, blocked = reduce(
        {"a": [a], "b": [b], "safe": [independent]}, window=WINDOW.model_copy(update=option)
    )
    assert rules == {semantic_fingerprint(independent): independent}
    assert set(blocked) == {"a", "b"}
    assert all("窗口" in reason for reason in blocked.values())


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"review": ["invented"]},
        {"review": "invalid"},
        {"review": [], "thinking": "private"},
        {"review": ["a" * 2000]},
        None,
    ],
)
def test_bad_model_reply_fails_closed(reply):
    from semantica_agent.modules.distillation.semantic_reduce import ReducerProtocolError

    with pytest.raises(ReducerProtocolError) as exc:
        reduce(
            {"a": [claim(conditions=["机票"])], "b": [claim(conditions=["火车票"])]},
            invoke=lambda *_: reply,
        )
    assert "private" not in str(exc.value)


@pytest.mark.parametrize(
    "changes",
    [
        dict(statement_type="formula", formula="票价", assertion="金额不含税"),
        dict(statement_type="filter", conditions=["未含税"]),
        dict(statement_type="boundary", exceptions=["不含税"]),
        dict(statement_type="exception", assertion="非会员订单不适用"),
        dict(statement_type="formula", formula="票价", unit="美元"),
        dict(statement_type="filter", grain="客票"),
        dict(statement_type="boundary", precision="整数"),
    ],
)
def test_cross_dimension_disagreement_on_last_day_blocks_both_sides(changes):
    earlier = claim(assertion="金额含税")
    last = claim(**changes, effective_from=earlier.effective_to, effective_to=None)
    disjoint = claim(assertion="金额含税", effective_from="2024-01-01", effective_to="2024-12-31")
    rules, blocked = reduce({"earlier": [earlier], "last": [last], "disjoint": [disjoint]})
    assert rules == {semantic_fingerprint(disjoint): disjoint}
    assert set(blocked) == {"earlier", "last"}
    assert all("冲突" in msg for msg in blocked.values())


def test_cross_dimension_inverted_filter_and_last_negative_are_never_lost():
    for first, last in (("只计入已出票", "不计入已出票"), ("票价>=100", "票价<100")):
        a = claim(conditions=[first])
        b = claim(statement_type="filter", assertion=last)
        assert set(reduce({"a": [a], "b": [b]})[1]) == {"a", "b"}


@pytest.mark.parametrize("formula", ["${实付}-退款", "AGG(sales.refund_ticket_cnt)"])
def test_formula_dependency_requires_covered_interval_and_verified_context(formula):
    rule = claim(statement_type="formula", formula=formula)
    name = "实付" if "$" in formula else "sales.refund_ticket_cnt"
    other = claim(target=name, business_domain="运营")
    assert set(reduce({"formula": [rule], "other": [other]})[1]) == {"formula"}
    partial = claim(target=name, effective_from="2026-02-01")
    assert set(reduce({"formula": [rule], "short": [partial]})[1]) == {"formula"}
    covered = claim(target=name, effective_from=None, effective_to=None)
    assert reduce({"formula": [rule], "verified": [covered]})[1] == {}


@pytest.mark.parametrize(
    "formula", ["SUM(za.ax)", "净额 = SUM(za.ax)", "SUM(za.ax)/NULLIF(SUM(zb.bx),0)"]
)
def test_verified_sql_operands_need_no_business_definition(formula):
    r = claim(statement_type="formula", formula=formula, assertion=formula)
    assert reduce({"s": [r]}) == ({semantic_fingerprint(r): r}, {})


@pytest.mark.parametrize(
    "formula",
    [
        "za.ax+1",
        "AGG(za.ax)",
        "其他 = SUM(za.ax)",
        "SUM(za.ax)+${甲}",
        "SUM(ax) /* ${甲} */",
        "${未闭合",
        "${ }",
        "SUM(CASE WHEN ax = '${甲}' THEN bx ELSE 0 END)",
    ],
)
def test_dotted_or_explicit_unverified_dependencies_still_block(formula):
    assert "s" in reduce({"s": [claim(statement_type="formula", formula=formula)]})[1]


@pytest.mark.parametrize(
    "rhs",
    [
        "a . b + 1",
        "a..b + 1",
        "AGG(a . b)",
        "a．b + 1",
        "a．．b + 1",
        "AGG(a．b)",
        "a1.2 * x",
        "a1．2 * x",
        "a1 .2 * x",
        "a .25 * x",
        "1 .25 * x",
        "(a) .25 * x",
        "[a] .25 * x",
        "a[1] .25 * x",
        "x * .25 [a]",
        "x * .25 a",
        "x * (.25) a",
        "x * (.25) [a]",
        "x * .25 THEN",
        "x * 25 THEN",
        "x * 25 [a]",
        "x * 2 ** 3",
        "x * .25 + END",
        "x * .25 # THEN",
        "x * 25 + WITH",
        "x * 25 + EXCEPT",
        "x * 25 + INTERVAL",
        "x * 25 + 1e999",
        "x * 25 + (x)()",
        "x * 25 + 1/0",
        "x * 25 + 0/0",
        "x * 25 + 损坏(x,)",
        "x * 25 + 1e9_9",
        "x * 25 + WITH(x)",
        "x * 25 + 1/(0^2)",
        "x * 25 + 损坏(α)",
        "x * 25 + 1/((1e100) % 3)",
        "x * 25 + 1/((1e30+1)-1e30-1)",
        "x * 25 + 1/((1000000000000000000000000000001)-1000000000000000000000000000000-1)",
        "x * 25 + 1/(9007199254740993.0-9007199254740992-1)",
        "x * 25 + 1/(0.10000000000000001*100000000000000000-10000000000000001)",
        "x * 25 + 1/" + "+" * 1100 + "1",
        "x * 25 + " + "1" + "0" * 309,
        "x (.25)",
        "1.2.3 * x",
        "1.2e-3.4 * x",
        ".a",
        "a.",
        "SUM(a . b)",
    ],
)
def test_malformed_dotted_dependencies_block(rhs):
    text = "订单金额 = " + rhs
    r = claim(target="订单金额", statement_type="formula", formula=text, assertion=text)
    assert "s" in reduce({"s": [r]})[1]


@pytest.mark.parametrize(
    "rhs",
    [
        "0.01 * x",
        ".25 * x",
        "x × .25",
        "x ÷ .25",
        "x − .25",
        "1.2e-3 * x",
        "1.5 * x / 100.0",
        "SUM(a.col)",
        "SUM(a.x) / NULLIF(SUM(b.y), 0)",
        "SUM(CASE WHEN a.x = 'A..B' THEN a.y ELSE 0 END)",
        "SUM(CASE WHEN a.x = '...' THEN a.y ELSE 0 END)",
        "SUM(CASE WHEN a.x = '…' THEN a.y ELSE 0 END)",
        "SUM(CASE WHEN a.x = 'Ａ..Ｂ' THEN a.y ELSE 0 END)",
    ],
)
def test_decimal_and_verified_aggregate_dependencies_pass(rhs):
    text = "订单金额 = " + rhs
    r = claim(target="订单金额", statement_type="formula", formula=text, assertion=text)
    assert not reduce({"s": [r]})[1]


def test_wrapper_equivalence_keeps_origins_and_model_readback():
    a = claim(
        statement_type="formula", formula="SUM(za.ax)", assertion="| 汇总方式 | `SUM(za.ax)` |"
    )
    b = claim(statement_type="formula", formula="净额 = SUM(za.ax)", assertion="净额 = SUM(za.ax)")
    pair = {"a": [a], "b": [b]}
    assert reduce(pair, invoke=lambda *_: {"review": []}) == (
        {semantic_fingerprint(r): r for r in (a, b)},
        {},
    )
    assert set(reduce(pair, invoke=lambda *_: {"review": [semantic_fingerprint(a)]})[1]) == {"a"}


@pytest.mark.parametrize(
    "change",
    [
        dict(object="主体乙"),
        dict(applicable_scope="范围乙"),
        dict(grain="样本粒度乙"),
        dict(conditions=["仅样本乙"]),
        dict(exceptions=["不含样本乙"]),
    ],
)
def test_explicit_reference_requires_all_definition_constraints(change):
    formula = claim(statement_type="formula", formula="${样本甲} + 1")
    dep = claim(target="样本甲", **change)
    assert set(reduce({"f": [formula], "d": [dep]})[1]) == {"f"}


def test_verified_rhs_does_not_suppress_dotted_business_target():
    formula = claim(
        target="sample.term", statement_type="formula", formula="sample.term = SUM(za.ax)"
    )
    assert set(reduce({"f": [formula]})[1]) == {"f"}


def test_equivalent_wrappers_keep_numeric_conflicts():
    sql = "SUM(CASE WHEN (ax > 3) AND (ax < 2) THEN bx ELSE 0 END)"
    a = claim(statement_type="formula", formula=sql, assertion=f"| 汇总方式 | `{sql}` |")
    b = claim(statement_type="formula", formula=sql, assertion=f"{a.target} = {sql}")
    assert set(reduce({"a": [a], "b": [b]})[1]) == {"a", "b"}


def test_model_can_only_request_readback_and_never_rewrite():
    a, b = claim(conditions=["会员"]), claim(conditions=["游客"])
    key = semantic_fingerprint(a)

    def flag(*_):
        return {"review": [key]}

    rules, blocked = reduce({"a": [a], "both": [a, b], "b": [b]}, invoke=flag)
    assert rules == {semantic_fingerprint(b): b}
    assert set(blocked) == {"a", "both"}


@pytest.mark.parametrize(
    "first,second",
    [
        ("运费计入订单金额", "退款不计入订单金额"),
        ("运费计入订单金额中", "退款不计入订单金额中"),
        ("订单金额中税费排除", "税金计入"),
    ],
)
def test_distinct_subjects_do_not_conflict(first, second):
    def item(text, kind="definition"):
        return claim(target="订单金额", statement_type=kind, assertion=text + "。")

    for sources in (
        {"a": [item(first + "，" + second)]},
        {"a": [item(first)], "b": [item(second, "filter")]},
    ):
        rules, blocked = reduce(sources)
        assert not blocked and len(rules) == len(sources)


@pytest.mark.parametrize(
    "first,second",
    [
        ("退款计入订单金额", "订单金额中退款排除"),
        ("退款计入订单金额中", "订单金额中退款排除"),
        ("退款计入订单金额中", "在订单金额中退款排除"),
        ("退款计入订单金额中", "在订单金额中退款不计入"),
        ("退款计入订单金额中", "其中在订单金额中退款排除"),
        ("退款计入订单金额中", "退款应从订单金额中排除"),
        ("退款计入订单金额中", "但是退款应从订单金额中排除"),
        ("退款计入订单金额中", "对于退款应从订单金额中排除"),
        ("退款计入订单金额中", "退款不得计入订单金额"),
        ("退款计入订单金额中", "退款不应该计入订单金额"),
        ("订单金额按含税价计算", "订单金额不含税"),
        ("订单金额按含税价计算", "订单金额不应当含税"),
        ("订单金额按含税价计算", "订单金额不允许含税"),
        ("订单金额按含税价计算", "订单金额不应当再含税"),
        ("订单金额按含税价计算", "订单金额不得按含税价计算"),
        ("订单金额按含税价计算", "订单金额不应再按含税价计算"),
        ("订单金额按含税价计算", "订单金额不得采用含税价计算"),
        ("订单金额按含税价计算", "订单金额不能使用含税价计算"),
        ("退款计入订单金额中", "退款不得再计入订单金额"),
        ("退款计入订单金额中", "退款不得被计入订单金额"),
        ("退款被计入订单金额", "退款不得被计入订单金额"),
        ("退款应被计入订单金额", "退款不得被计入订单金额"),
        ("退款可以计入订单金额", "退款不得计入订单金额"),
        ("退款可被计入订单金额", "退款不得被计入订单金额"),
        ("退款计入订单金额", "退款严禁计入订单金额"),
        ("退款能够计入订单金额", "退款不能够计入订单金额"),
        ("退款计入订单金额", "退款不许计入订单金额"),
        ("退款计入订单金额", "退款绝不计入订单金额"),
        ("退款计入订单金额", "退款绝对不计入订单金额"),
        ("退款计入订单金额", "退款坚决不计入订单金额"),
        ("退款计入订单金额", "退款一概不计入订单金额"),
        ("退款计入订单金额内", "退款在订单金额内排除"),
        ("在订单金额中计入退款", "订单金额中退款排除"),
        ("订单金额中退款计入", "退款不计入订单金额"),
        ("订单金额中税费排除", "税费计入订单金额"),
        ("订单金额中税费排除", "税费计入订单金额中"),
    ],
)
def test_same_subject_conflicts_in_either_order(first, second):
    a = claim(target="订单金额", assertion=first + "。")
    b = claim(target="订单金额", statement_type="filter", assertion=second + "。")
    assert set(reduce({"a": [a], "b": [b]})[1]) == {"a", "b"}
    combined = claim(target="订单金额", assertion=f"{first}，{second}。")
    assert set(reduce({"a": [combined]})[1]) == {"a"}


def test_mixed_negative_clauses_do_not_hide_tax_basis():
    one = claim(assertion="按含税金额且不含服务费确认")
    two = claim(statement_type="filter", assertion="按未含税金额确认")
    assert set(reduce({"one": [one], "two": [two]})[1]) == {"one", "two"}
    contradictory = claim(assertion="按含税金额", conditions=["金额不含税"])
    assert set(reduce({"source": [contradictory]})[1]) == {"source"}


def test_dependency_with_extra_unmet_conditions_does_not_confirm_a_formula():
    price = claim(target="票价", conditions=["渠道=线上"])
    calc = claim(statement_type="formula", formula="${票价} * 0.8")
    assert set(reduce({"definition": [price], "formula": [calc]})[1]) == {"formula"}
    matched = claim(target="票价")
    assert not reduce({"definition": [matched], "formula": [calc]})[1]


def test_splitting_does_not_break_connected_periods_or_merge_disjoint_ones():
    parts = []

    def invoke(stage, request):
        data = json.loads(json.loads(request)["messages"][1]["content"])
        parts.append(len(data["rules"]))
        return {"review": []}

    rows = {
        day: [
            claim(conditions=[day], effective_from="2026-01-" + day, effective_to="2026-01-" + stop)
        ]
        for day, stop in (("01", "04"), ("02", "03"), ("04", "05"), ("06", "07"), ("07", "08"))
    }
    assert not reduce(rows, invoke=invoke)[1]
    assert parts == [3, 2]


def test_exact_serialized_input_limit_and_every_valid_review_id_fit():
    rows = {"one": [claim(conditions=["渠道=甲"])], "two": [claim(conditions=["渠道=乙"])]}
    measured = []

    def invoke(_, request):
        flags = list(json.loads(json.loads(request)["messages"][1]["content"])["rules"])
        answer = {"review": flags}
        measured.append(dict(target_input=len(request), output=len(json.dumps(answer))))
        return answer

    assert set(reduce(rows, invoke=invoke)[1]) == set(rows)
    exact = WINDOW.model_copy(update=measured[0])
    assert set(reduce(rows, window=exact, invoke=invoke)[1]) == set(rows)
    assert len(measured) == 2
    for field, value in measured[0].items():
        _, blocked = reduce(rows, window=exact.model_copy(update={field: value - 1}))
        assert all("窗口" in msg for msg in blocked.values())


def test_reduce_respects_rule_partition_even_with_a_large_model():
    sources = {str(i): [claim(conditions=[f"城市{i}"])] for i in range(32)}
    rules, blocked = reduce(sources, window=ModelBudget(window=64000, output=8000, margin=1000))
    assert not rules and blocked.keys() == sources.keys()


def test_disjoint_numeric_bounds_fail_within_and_across_rules():
    a = claim(conditions=["金额>100"])
    b = claim(statement_type="boundary", conditions=["金额<100.00"])
    assert set(reduce({"a": [a], "b": [b]})[1]) == {"a", "b"}
    assert reduce({"a": [claim(conditions=["金额≥10", "金额<5"])]})[1]
    assert not reduce({"a": [claim(conditions=["金额≥10", "金额≤10"])]})[1]


def test_configured_reduce_partition_allows_larger_connected_group():
    sources = {str(i): [claim(conditions=[f"城市{i}"])] for i in range(32)}
    expanded = ModelBudget(
        window=262144,
        output=65536,
        margin=8192,
        target_input=64000,
        synthesis_output=16000,
        synthesis_response_bytes=131072,
        synthesis_reduce_bytes=48000,
    )
    payloads = []

    def accept(_, request):
        payloads.append(json.loads(request)["messages"][1]["content"].encode())
        return {"review": []}

    rules, blocked = reduce(sources, window=expanded, invoke=accept)
    assert not blocked and len(rules) == 32
    (payload,) = payloads
    for offset in (-1, 0, 1):
        payloads.clear()
        window = expanded.model_copy(update={"synthesis_reduce_bytes": len(payload) + offset})
        accepted, pending = reduce(sources, window=window, invoke=accept)
        if offset < 0:
            assert not payloads and not accepted and pending.keys() == sources.keys()
        else:
            assert payloads == [payload] and accepted == rules and not pending
