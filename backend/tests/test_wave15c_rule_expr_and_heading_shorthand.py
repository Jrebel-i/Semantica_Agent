"""Wave 15C — prose boundaries and source-backed aggregate metadata."""

import pytest
from sqlalchemy import select
from test_sql_variant_integration import (
    FIELD_LABELS,
    SINGLE_TABLE,
    _metric_claim,
    _new_run,
    _pinned_document_plan,
    add_document,
    setup_release,
)
from test_sql_variant_integration import sources as sources
from test_sql_variant_integration import warehouse as warehouse
from test_wave13b_aggregate_shorthand import FLAT, SOURCE, _metadata

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.evidence_ledger import Evidence
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.distillation.native_plan import _business_rule_compatible
from semantica_agent.modules.distillation.sql_variant_plan import (
    aggregate_shorthand,
    document_variants,
)
from semantica_agent.modules.distillation.synthesis_draft import check_routes, materialize
from semantica_agent.modules.documents.models import ZoneADocumentVersion
from semantica_agent.modules.semantics.extensions import rule_has_expression


@pytest.mark.parametrize(
    "text",
    [
        "## 时间说明\n- 依赖说明", "标题\r\n* 内容", "标题\r- 内容", "- 列表项",
        "甲\n+ 乙", "类别-子类", "维度-属性", "| 类别/标识 | 说明/备注 | Y/N |",
        "| 甲/乙 | 类别/ABC | T/F |", "范围 · 分类-标记/ABC · 全部",
        "Values from completed steps", "继承外层 WHERE 的时间范围条件",
    ],
)
def test_prose_is_not_arithmetic(text):
    assert not rule_has_expression(text)


@pytest.mark.parametrize("label", ["类别-子类", "维度-属性/标识", "分类-标记/ABC", "Y/N"])
def test_dictionary_assertion_and_scope_survive_projection(label):
    row = f"| {label} | 说明/备注 | 示例 |"
    assert not rule_has_expression(row)
    assert not rule_has_expression(f"范围 · {label} · 全部")
    rule = _metric_claim("definition", row, applicable_scope=label).statement
    assert _business_rule_compatible(rule, source_text=row)


@pytest.mark.parametrize(
    "text",
    [
        "收入 - 成本", "净值 / 总额", "甲- 乙", "甲\t/乙", "a - b", "A-B", "a-b", "a/b",
        "A / B", "col_a / col_b", "col_a-col_b", "col_a/col_b", "amount/rate", "x*0.9",
        "a*2", "100 - 20", "指标A - 指标B", "甲/col_a", "Y/N AS ratio", "a − b",
        "100/2", "10-5", "x/100", "a+b", "甲*乙", "X * Y", "甲1-乙", "甲/乙_值",
        "甲/乙/2", "Y/N+1", "Y/N/2", "类别-子类 - 乙", "## 说明\n- 甲 / 乙",
        "SUM(x)", "COUNT(*)", "a >= 1", "a <= 1", "a != 1", "a = 'x'", "a > b", "a < b",
        "CASE WHEN a THEN b END", "SELECT a FROM t", "甲/乙 AS ratio",
        "收入-成本 AS 毛利", "收入/成本 AS 比率", "SELECT 甲/乙 FROM 表",
        "销售额/人数", "收入/成本",
        "100/\n2", "col_a/\ncol_b", "x*\n0.9", "收入 /\n成本", "甲 /\n乙",
    ],
)
def test_expression_still_blocked(text):
    assert rule_has_expression(text)


HEADING = "## 聚合方式\n"
BODY = SOURCE.replace("...", "metric_col")


@pytest.mark.parametrize("prefix", [HEADING, "### 聚合方式\n\n", "###### Summary\n \t\n\n"])
@pytest.mark.parametrize("body", [SOURCE, BODY])
def test_heading_and_both_bullets_share_one_verified_span(prefix, body):
    source = prefix + body
    owner = _metric_claim(text="SUM(metric_col)")
    for assertion in (source, body, FLAT.replace("...", "metric_col") if body == BODY else FLAT):
        meta = _metadata(source, assertion)
        assert aggregate_shorthand(meta.statement, [source]) == "SUM"
        candidates, _ = document_variants([meta, owner], f"{source}\n{SINGLE_TABLE}", {}, {})
        assert len(candidates) == 1 and candidates[0].metadata == [meta]


@pytest.mark.parametrize(
    "source",
    [
        HEADING, HEADING + HEADING + SOURCE, "####### Title\n" + SOURCE, "##Title\n" + SOURCE,
        "##   \n" + SOURCE, HEADING + "说明\n" + SOURCE, HEADING + SOURCE + "\n说明",
        HEADING + SOURCE + "\nWHERE x", HEADING + SOURCE + "\nFILTER (WHERE x)",
        HEADING + SOURCE + "\nSUM(x)", HEADING + SOURCE.replace("sum", "avg"),
        "## WHERE x\n" + SOURCE, "## SUM(other)\n" + SOURCE,
        "## 仅统计有效记录\n" + BODY, "## 聚合方式（排除退单）\n" + BODY,
        "## 不统计退款订单\n" + BODY,
        "## CASE WHEN active THEN x END\n" + BODY, "## SELECT * FROM t\n" + BODY,
        "## 收入 - 成本\n" + BODY,
        HEADING + "- 聚合: `SUM(...)`", HEADING + SOURCE.replace("...", "x + y"),
    ],
)
def test_invalid_heading_span_cannot_prove_shorthand(source):
    assert aggregate_shorthand(_metadata().statement, [source]) is None
    assert aggregate_shorthand(_metadata(source, source).statement, [source]) is None


@pytest.mark.parametrize(
    "change", ["missing", "excerpt", "assertion", "owner", "document", "ambiguous"]
)
def test_heading_requires_unchanged_evidence_and_unique_owner(change):
    source = HEADING + BODY
    meta = _metadata(source, BODY if change != "assertion" else BODY.replace("metric_col", "other"))
    owner = _metric_claim(text="SUM(other)" if change == "owner" else "SUM(metric_col)")
    claims = [meta, owner]
    if change == "document":
        owner.sources[0].anchor["doc_id"] = "other"
    if change == "ambiguous":
        claims.append(_metric_claim(text="SUM(other)"))
    if change == "excerpt":
        source = source.replace("聚合方式", "changed")
    text = SINGLE_TABLE if change == "missing" else f"{source}\n{SINGLE_TABLE}"
    candidates, _ = document_variants(claims, text, {}, {})
    assert not any(
        meta in candidate.metadata or meta in candidate.peers for candidate in candidates
    )


@pytest.mark.parametrize(
    "source",
    [
        HEADING + BODY.replace("sum", "avg"),
        HEADING + BODY + "\nWHERE x",
        HEADING + BODY + "\n其他说明",
        HEADING + BODY + "\nSUM(other)",
        HEADING + HEADING + BODY,
        HEADING + "- 类型: `sum`\n- 聚合: `SUM (EventID)`",
        HEADING + "- 类型: `avg`\n- 聚合 : `SUM(Amount)`",
        "## 仅统计有效记录\n" + BODY,
        "## 聚合方式（排除退单）\n" + BODY,
        "## 不统计退款订单\n" + BODY,
    ],
)
def test_malformed_concrete_shorthand_cannot_attach_as_generic_metadata(source):
    source = source.replace("metric_col", "Amount")
    meta = _metadata(source, source)
    plan = _pinned_document_plan(
        {}, [meta, _metric_claim(text="SUM(Amount)")], f"{source}\n{SINGLE_TABLE}{FIELD_LABELS}"
    )
    plan.build()
    assert meta.destination == "review_blocker"
    assert "AGGREGATE_OWNER_UNPROVEN" in meta.diagnostics


def test_b5_replay_rejects_competing_same_doc_sum_group_under_different_ref(warehouse, sources):
    source = HEADING + SOURCE.replace("...", "Amount")
    text = f"{source}\n{SINGLE_TABLE}{FIELD_LABELS}"
    frozen, user, version = setup_release(warehouse, text, "SUM(Amount)")
    with warehouse[2].begin() as db:
        run = _new_run(db, user, "heading-compete", frozen)
        run.phase = "merged"
        add_document(db, run, version, "SUM(Amount)", extra=[("definition", source, "rule")])
        materialize(db, run, settings=warehouse[0].app.state.settings, user_id=user)
        assert run.proposal_id, run.blocker
        proposal = db.get(DistillationProposal, run.proposal_id)
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        f_row = next(row for row in rows if row.rules[0]["rule"]["statement_type"] == "formula")
        competing = dict(f_row.rules[0])
        competing["rule"] = dict(
            competing["rule"],
            formula="SUM(EventID)",
            assertion="SUM(EventID)",
        )
        competing["target_ref"] = competing["target_ref"] + "_other"
        f_row.rules = [f_row.rules[0], competing]
        db.flush()
        with pytest.raises(AppError):
            check_routes(db, proposal, [run])


def test_heading_cannot_be_invented_or_supplied_in_a_separate_span():
    rule = _metadata(HEADING + BODY, HEADING + BODY).statement
    assert aggregate_shorthand(rule) is None
    assert aggregate_shorthand(rule, []) is None
    assert aggregate_shorthand(rule, [HEADING, BODY]) is None
    assert aggregate_shorthand(rule, ["## Other\n" + BODY]) is None
    assert aggregate_shorthand(rule, [HEADING + BODY, None]) is None


@pytest.mark.parametrize("prefix", [HEADING, "### 聚合方式\n\n"])
def test_frozen_heading_route_and_replay(warehouse, sources, prefix):
    formula = "SUM(Amount)"
    source = prefix + SOURCE.replace("...", "Amount")
    text = f"{source}\n{SINGLE_TABLE}{FIELD_LABELS}"
    frozen, user, version = setup_release(warehouse, text, formula)
    with warehouse[2].begin() as db:
        run = _new_run(db, user, "heading", frozen)
        run.phase = "merged"
        add_document(db, run, version, formula, extra=[("definition", source, "rule")])
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        meta = next(row for row in rows if row.rules[0]["rule"]["assertion"] == source)
        materialize(db, run, settings=warehouse[0].app.state.settings, user_id=user)
        assert run.proposal_id, run.blocker
        proposal = db.get(DistillationProposal, run.proposal_id)
        route = meta.rules[0]
        assert route["destination"] == "metric" and route["shorthand_identity"]
        assert {row.rules[0]["target_ref"] for row in rows} == {route["target_ref"]}
        check_routes(db, proposal, [run])
        doc = db.get(ZoneADocumentVersion, version)
        original = doc.normalized_text
        for replacement in ("", source + " WHERE x", source.replace("Amount", "Other")):
            doc.normalized_text = original.replace(source, replacement)
            db.flush()
            with pytest.raises(AppError):
                check_routes(db, proposal, [run])
        doc.normalized_text = original
        db.flush()
        meta.rules = [{k: v for k, v in route.items() if k != "shorthand_identity"}]
        with pytest.raises(AppError):
            check_routes(db, proposal, [run])
