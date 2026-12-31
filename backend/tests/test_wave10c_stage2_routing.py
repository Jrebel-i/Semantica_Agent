"""Stage 2 projection, private evidence disposition and isolation diagnostics."""

from types import SimpleNamespace

import pytest
from test_wave6e_settlement import PAIR, item, narrative
from test_wave9d_four_layer_materialization import EXAMPLE, REQUIRED, variant

from semantica_agent.modules.distillation.mapping_evidence import classify_binding_need
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.public_projection import project_public_prose
from semantica_agent.modules.distillation.synthesis_draft import _block_target
from semantica_agent.modules.semantics.extensions import rule_has_expression

ROW = "| raw_value | ns.records | — |"
TITLE = "| Business Analysis - GPG - AM | 5 | 2026-08-19 |"


@pytest.mark.parametrize(
    "text",
    [
        TITLE,
        "| Operations Review - APAC - HQ | 4 | 2026-08-19 |",
        "| Sales Report - APAC - Q1 | 12 | 2026-07-01 |",
    ],
)
def test_title_separators_preserve_the_original_text(text):
    assert not rule_has_expression(text)
    assert project_public_prose(text, source_text=text).text == text


@pytest.mark.parametrize(
    "text",
    [
        "Gross - Net",
        "Revenue - Cost",
        "| Gross - Net |",
        "| Revenue - Cost |",
        "| X - Y - Z |",
        "Gross - Net Margin",
        "Gross - Cost Profit",
        "| Gross Profit - Operating Expenses | 2026-08-19 |",
        "Business Analysis - GPG - AM",
        "| Gross - Net | 5 | 2026-08-19 |",
        "| Operations Review - X | 2026-08-19 |",
        "| Operations Review - HQ | 4 |",
        "| Operations Review - HQ | 2026-02-30 |",
        "| Operations Review - HQ | 2026-08-19 | value |",
        "| Operations Review - HQ | 2026-08-19 | >5 |",
        "| Operations Review - AS | 2026-08-19 |",
        "gross - net",
        "revenue - cost",
        "a - b",
        "price - 1",
        "100 - discount",
        "gross-net AS margin",
        "total_a - total_b",
        "a.b - c.d",
        "SUM(a) - SUM(b)",
        "(a + b) - c",
        "net_margin = gross - cost",
        "Gross - Net AS Margin",
        "| Report Title - 3 |",
        "| Report Title - ABC | a - b |",
        "A - B",
    ],
)
def test_expression_stays_private(text):
    assert rule_has_expression(text)
    assert project_public_prose(text, source_text=text) is None


@pytest.mark.parametrize(
    "text",
    [
        "## 来源（查询次数累计，消歧③频率排序数据源）",
        "| 看板 | 查询次数 | 最近使用 |",
        "来源：查询频次统计",
        "查询频率排序",
    ],
)
def test_query_telemetry_does_not_request_binding(text):
    statement = dict(statement_type="definition", assertion=text)
    assert classify_binding_need(statement) == "not_required"
    assert classify_binding_need(statement, has_explicit_mapping=True) == "missing_b_metadata"


@pytest.mark.parametrize(
    "text",
    [
        "请查询历史订单",
        "按日期查询记录",
        "查询数量大于零的订单",
        "查询统计结果",
        "查询日志中失败的请求",
        "列出查询次数为零的用户",
        "找出查询次数最多的十个用户",
        "查询次数少于5次的用户",
        "请按查询次数大于5筛选订单",
        "按查询频率排序",
        "查询次数不低于5",
        "查询频次 >= 5",
        "按维度查询",
        "按日期查询",
        "取数口径",
        "逻辑字段",
        "查询数据",
        "查询原始数据",
        "查询次数及绑定",
        "枚举",
    ],
)
def test_query_request_requires_binding(text):
    assert (
        classify_binding_need(dict(statement_type="definition", assertion=text))
        == "missing_physical_declaration"
    )


def test_verified_declaration_blocks_public_sibling():
    lines = [ROW, "Use raw_value only after approval"]
    claims = [item("definition", text, n) for n, text in enumerate(lines, 1)]
    plan = NativePlan({}, claims, True, document_texts={PAIR: "\n".join(lines)})
    assert plan.build() == []
    assert claims[0].blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert claims[1].blocker_code == "DEPENDENCY_BLOCKED"
    assert not plan.docs


@pytest.mark.parametrize("value", ["`Approved`", "`Gold`", "`NA`", "- example.com"])
def test_identifier_shaped_values_are_never_skipped(value):
    claim = item("definition", value, 2)
    plan = NativePlan({}, [claim], True, document_texts={PAIR: f"## Allowed values\n{value}"})
    plan.build()
    assert claim.destination != "skip"


@pytest.mark.parametrize(
    "text",
    [
        "状态 = 有效，排除过期记录",
        "α = β, γ",
        "总额 = 收入减成本，按日计算",
        "status = active, check first",
        "x = 1，确认后使用",
        "甲类 = 乙类",
    ],
)
def test_heading_does_not_authorize_a_predicate(text):
    source = f"### {text}"
    claim = item("boundary", text, raw=source)
    plan = NativePlan({}, [claim], True, document_texts={PAIR: source})
    plan.build()
    assert claim.blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize(
    "target, text",
    [
        ("Level", "`raw_value`"),
        ("Level", "Use raw_value only after approval"),
        ("raw_value", "A classification"),
    ],
)
def test_restricted_identifier_blocks_public_definition(target, text):
    claim = item("definition", text, target=target)
    plan = NativePlan(
        {}, [claim], True, document_texts={PAIR: text}, restricted_identifiers={"raw_value"}
    )
    assert plan.build() == []
    assert claim.blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not plan.docs


def test_restricted_identifier_blocks_public_scope():
    claim = item("definition", "A classification", target="Level")
    claim.statement = claim.statement.model_copy(update={"grain": "row_key"})
    plan = NativePlan(
        {},
        [claim],
        True,
        document_texts={PAIR: "A classification"},
        restricted_identifiers={"row_key"},
    )
    assert plan.build() == []
    assert claim.blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not plan.docs


@pytest.mark.parametrize("declaration", [ROW, "- ns.records"])
def test_physical_only_target_creates_no_public_asset(declaration):
    claim = item("definition", declaration, target="raw_value")
    plan = NativePlan({}, [claim], True, document_texts={PAIR: declaration})
    assert plan.build() == []
    assert claim.destination == "review_blocker" and not plan.docs


@pytest.mark.parametrize(
    "text",
    [
        "Use ns.records only after approval",
        "| raw_value | ns.records | required |",
        "| raw_value (required) | ns.records | — |",
        "| Approved | ns.records | — |",
    ],
)
def test_mixed_evidence_requires_review(text):
    claim = item("definition", text)
    plan = NativePlan({}, [claim], True, document_texts={PAIR: text})
    plan.build()
    assert claim.blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not plan.docs


def test_unowned_field_table_requires_review():
    row = "| value | ns.records |"
    source = f"| field | table |\n| --- | --- |\n{row}"
    claim = item("definition", row, 3)
    plan = NativePlan({}, [claim], True, document_texts={PAIR: source})
    plan.build()
    assert claim.destination == "review_blocker" and not plan.docs


@pytest.mark.parametrize("defect", ["source", "link", "drift", "condition"])
def test_no_private_disposition_for_incomplete_evidence(defect):
    claim = item("definition", ROW, conditions=["Only on request"] if defect == "condition" else [])
    if defect == "source":
        claim.sources[0].status = "QUARANTINED"
    if defect == "link":
        claim.sources[0].rules[0]["status"] = "QUARANTINED"
    plan = NativePlan(
        {}, [claim], True, document_texts={PAIR: ROW + (" changed" if defect == "drift" else "")}
    )
    plan.build()
    assert claim.blocker_code == "BUSINESS_RULE_UNSUPPORTED"


def test_blocker_details_distinguish_collateral_sibling_and_downstream():
    plan = variant([])
    table = plan.claims[1].statement.assertion
    plan.claims[1] = item("definition", table, 2, "Source")
    plan.claims.extend(
        [
            item("definition", "Use ns.records only after approval", 9, "Total"),
            narrative("scenario", "Compare totals", 10, "Comparison", metric_names=["Total"]),
        ]
    )
    plan.build()
    for target, cause in [
        ("Total", "same_target_collateral"),
        ("Source", "verified_sibling"),
        ("Comparison", "external_dependency"),
    ]:
        run = SimpleNamespace(target=target)
        _block_target(run, plan)
        assert "DEPENDENCY_BLOCKED" in run.blocker_details["codes"]
        assert run.blocker_details["dependency_causes"] == [cause]
        assert "ns.records" not in str(run.blocker_details)


def test_mixed_sibling_and_external_causes_on_same_target():
    plan = variant([])
    table = plan.claims[1].statement.assertion
    plan.claims[1] = item("definition", table, 2, "Sales")
    plan.claims.extend(
        [
            item("definition", "Use ns.records only after approval", 9, "Total"),
            narrative("scenario", "Compare totals", 10, "Sales", metric_names=["Total"]),
        ]
    )
    plan.build()
    run = SimpleNamespace(target="Sales")
    _block_target(run, plan)
    assert run.blocker_details["dependency_causes"] == [
        "external_dependency",
        "verified_sibling",
    ]


@pytest.mark.parametrize("row", [EXAMPLE, REQUIRED])
@pytest.mark.parametrize("missing", [True, False])
def test_unverified_where_rows_never_disappear(row, missing):
    plan = variant([row], missing=(0,) if missing else ())
    if not missing:
        plan.claims[-1].sources[0].status = "QUARANTINED"
    plan.build()
    assert plan.claims[0].blocker_code == "FILTER_EVIDENCE_MISMATCH"
    assert not plan.docs and not plan.dropped_filter_lines
