"""Exercise the Map boundary using synthetic frozen anchors and model JSON."""

import pytest

from semantica_agent.modules.distillation.evidence_identity import Rule, evidence_fingerprint
from semantica_agent.modules.distillation.semantic_extract import validate_extract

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
    "expression",
    ["SUM(amount)", "COUNT(DISTINCT order_id)", "avg(price)", "MAX(a.b)", "MIN(cost + tax)"],
)
def test_audited_standalone_aggregate(expression):
    from test_cross_doc_migration import audit_statements, statement

    item = statement(expression, "formula")
    item.update(normalized_term=TARGET, applicable_scope="运营订单", effective_from="2025-01-01")
    result = audit_statements(expression, [item], [item])
    assert not result["verification_diffs"]
    s = source(expression)
    s["mentions"] = [dict(result["verified_mentions"][0], mention_id="m")]
    field = expression.split("(")[1].removeprefix("DISTINCT ").split(")")[0].split()[0]
    x = claim(s, object=field, statement_type="formula", formula=expression, exceptions=[])
    answer = batch(x) | dict(core_definitions=[], formulas_and_grains=[x])
    assert not validate_extract(TARGET, [s], answer)[1]
    s["mentions"][0]["normalized_term"] = "其他"
    assert validate_extract(TARGET, [s], answer)[1]


@pytest.mark.parametrize(
    "text,formula,allowed",
    [
        ("有效订单，SUM(amount)", "SUM(amount)", True),
        ("有效订单，`SUM(amount)`", "SUM(amount)", True),
        ("有效订单： `SUM(amount)`", "SUM(amount)", True),
        ("有效订单\n```sql\nSUM(amount)\n```", "SUM(amount)", True),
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
