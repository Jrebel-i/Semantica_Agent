"""S17.6 public extraction and frozen migration boundaries."""

import json
from itertools import product

import pytest
from native_adp_helpers import REVIEW, build_release, data, prepare
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_build_incremental import execute
from test_document_snapshots import confirm
from test_native_knowledge_topics import decide
from test_native_knowledge_topics import sources as sources
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.distillation.evidence_identity import evidence_fingerprint
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.distillation.semantic_extract import validate_extract
from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.documents.statements import (
    is_observed_distribution_text,
    narrative_restricted,
    validate_statement_route,
)
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job


def narrative(text, kind="process", target="ADP"):
    anchor = dict(
        project_id="proj_dw",
        doc_id="adp",
        version_id="v1",
        parser_version="v2",
        section_id="sec_1",
        start_line=2,
        end_line=2,
    )
    key = evidence_fingerprint(anchor, text)
    mention = dict(
        mention_id="m",
        statement_type=kind,
        triage_category="SCENARIO_CONTEXT",
        mention_role="context",
        unresolved_terms=[],
    )
    source = dict(id=key, anchor=anchor, text=text, mentions=[mention])
    answer = dict(
        core_definitions=[],
        formulas_and_grains=[],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
        source_coverage=[dict(source_id=key, rule_ids=["p"])],
    )
    answer["core_definitions"].append(
        dict(
            id="p",
            source_id=key,
            quote=text,
            rule=dict(statement_type=kind, target=target, assertion=text),
        )
    )
    return source, answer


@pytest.mark.parametrize(
    "text",
    [
        "退款不予结算。",
        "退款无需计费。",
        "订单永不结算。",
        "仅本月有效。",
        "本月起执行。",
        "Excluded orders are never settled.",
    ],
)
def test_restricted_statements_never_become_skip_or_process(text):
    for kind in ("skip", "process"):
        source, answer = narrative(text, kind)
        if kind == "skip":
            source["mentions"][0].update(triage_category="SKIP_DISTILL", mention_role="note")
        assert validate_extract("ADP", [source], answer)[1], text
        from semantica_agent.modules.distillation.evidence_identity import classify

        mention = dict(
            source["mentions"][0],
            normalized_term="订单",
            summary_claim=text,
            section_id="sec_1",
            start_line=1,
            end_line=1,
            business_domain="机票",
            applicable_scope="订单",
        )
        assert classify(mention, text)[0] == "PENDING"
        assert "RESTRICTED_STATEMENT" in {
            d["code"] for d in audit_statements(text, [mention], [mention])["verification_diffs"]
        }


def test_shorthand_has_one_structured_route():
    from semantica_agent.modules.documents.statements import ROUTE_CONTRACT

    assert (
        "SUM(...) shorthand without a full operand is definition/primary_def/DEFINITIONAL, "
        "never aggregation or skip."
    ) in ROUTE_CONTRACT


def test_statement_route_matrix_is_closed_and_exact():
    valid = {
        "definition": ("primary_def", "DEFINITIONAL"),
        "formula": ("formula", "DEFINITIONAL"),
        "enum": ("enum_dict", "DEFINITIONAL"),
        "filter": ("primary_def", "DEFINITIONAL"),
        "exception": ("boundary_patch", "DEFINITIONAL"),
        "boundary": ("boundary_patch", "DISCUSSION_OR_TEMPORAL"),
        "process": ("context", "SCENARIO_CONTEXT"),
        "scenario": ("context", "SCENARIO_CONTEXT"),
        "reference": ("context", "SCENARIO_CONTEXT"),
        "skip": ("note", "SKIP_DISTILL"),
    }
    for statement_type, (role, triage) in valid.items():
        _, ok = validate_statement_route(
            dict(statement_type=statement_type, mention_role=role, triage_category=triage),
            allow_defaults=False,
        )
        assert ok, statement_type
    for role in (
        "condition",
        "field_source",
        "table_reference",
        "aggregation",
        "time_semantics",
        "dimension",
        "source_ranking",
    ):
        assert not validate_statement_route(
            dict(statement_type="definition", mention_role=role, triage_category="DEFINITIONAL"),
            allow_defaults=False,
        )[1]
    assert not validate_statement_route(
        dict(statement_type="formula", mention_role="primary_def", triage_category="DEFINITIONAL"),
        allow_defaults=False,
    )[1]
    assert not validate_statement_route(
        dict(
            statement_type="filter", mention_role="primary_def", triage_category="SCENARIO_CONTEXT"
        ),
        allow_defaults=False,
    )[1]


def test_narrative_guard_allows_metadata_and_verified_distribution_only():
    assert not narrative_restricted("variant_001.md", statement_type="skip")
    assert not narrative_restricted("历史口径说明", statement_type="reference")
    assert not narrative_restricted("查询时填写 <time>", statement_type="process")
    table = (
        "| status | frequency | sample date |\n|---|---|---|\n"
        "| paid | 12 | 2026-01-01 |\n| new | 5 | 2026-02-01 |"
    )
    assert is_observed_distribution_text(table)
    assert not narrative_restricted(table, statement_type="skip")
    for bad in ("仅限会员", "退款排除", "金额 >= 10", "2026 年起生效"):
        assert narrative_restricted(
            f"| status | frequency |\n|---|---|\n| paid | {bad} |",
            statement_type="skip",
        )


FREQUENCY_TABLE = (
    "| 来源看板 | 查询次数 | 最近使用 |\n|---|---|---|\n"
    "| 订单 | 5 | 2026-01-01 |\n| 支付 | 4 | 2026-02-01 |\n"
    "| 退款 | 3 | 2026-03-01 |\n| 出票 | 1 | 2026-04-01 |"
)


def audit_skip(text, summary):
    item = dict(
        statement(summary, "skip", "SKIP_DISTILL"),
        mention_role="note",
        end_line=len(text.splitlines()),
    )
    return {d["code"] for d in audit_statements(text, [item], [item])["verification_diffs"]}


@pytest.mark.parametrize(
    "text",
    [
        FREQUENCY_TABLE.replace("订单", "审核 2 次"),
        FREQUENCY_TABLE.replace("订单", "仅限会员"),
        FREQUENCY_TABLE.replace("来源看板", "审核 2 次"),
        FREQUENCY_TABLE.replace("2026-01-01", "2026-01-01 起"),
        FREQUENCY_TABLE + "\n按 30% 结算",
        "| 商品 | frequency | 默认折扣比例 |\n|---|---|---|\n| 订单 | 5 | 10% |",
        "| 商品 | frequency | 最低购买次数 |\n|---|---|---|\n| 订单 | 5 | 10 |",
        "| 商品 | 比例(defaultDiscount) |\n|---|---|\n| 订单 | 5 |",
        "订单 {{amount >= 10}}",
        "amount<limit>cost",
        "amount <limit> cost",
        "金额<limit>成本",
        "金额 <limit> 成本",
        "金额 <limit> cost",
        "(金额) <limit> (成本)",
        "order.value <limit> order.cost",
        "parameter <limit> `order.cost`",
        "parameter <limit> 〔cost〕",
        "订单参数 <limit> 退款金额",
        "{{NOT.eligible}}",
        "订单NOT.eligible",
        "event_date >= <time>",
        "field.10",
        "NOT.eligible",
        "schema.SUM(amount)",
        "金额SUM(amount)",
        "金额AVG(amount)",
        "金额MIN(a)",
        "金额MAX(a)",
        "金额COUNT(a)",
        "见附表",
        "参照第六章",
        "[变体](https://example.org/a.md)",
        "退款需审批",
        "退款应审批",
        "退款应提交审批",
        "退款应在到账后审批",
        "退款应接受审批",
        "退款应允许撤销",
        "退款应变为待审核状态",
        "退款应用原支付渠道退回",
        "退款应用系统默认渠道退回",
        "退款应用系统余额抵扣",
        "订单口径为已支付订单",
        "订单口径：已支付订单",
        "订单口径 ：已支付订单",
        "订单口径包括已支付订单",
        "订单口径说明：包括已支付订单",
        "订单定义为已支付订单",
        "订单公式为金额乘以数量",
        "订单口径变更",
        "草案",
        "不无限制",
    ],
)
def test_skip_rejects_substantive_text_in_both_stages(text):
    assert "RESTRICTED_STATEMENT" in audit_skip(text, text)
    item, answer = narrative(text, "skip")
    item["mentions"][0].update(triage_category="SKIP_DISTILL", mention_role="note")
    assert validate_extract("ADP", [item], answer)[1]


@pytest.mark.parametrize(
    "text",
    [
        FREQUENCY_TABLE,
        "| 商品 | 比例(%) |\n|---|---|\n| 订单 | 5% |",
        "| 商品 | 比例（％） |\n|---|---|\n| 订单 | 5％ |",
        "[变体](variant_001.md)",
        "查询时填写 <time>",
        "查询时填写 <time> 参数",
        "供应商对应历史口径说明",
    ],
)
def test_skip_accepts_clean_observations_and_navigation_in_both_stages(text):
    assert not audit_skip(text, text)
    item, answer = narrative(text, "skip")
    item["mentions"][0].update(triage_category="SKIP_DISTILL", mention_role="note")
    assert not validate_extract("ADP", [item], answer)[1]


@pytest.mark.parametrize(
    "invented",
    [
        "审核 2 次",
        "按 30% 结算",
        "2026-01-01 起",
        "退款需审批",
        "查询 40 次",
        "次数 5.4",
        "次数 -5",
        "次数 5/4",
        "次数 5 / 4",
        "计算结果 5 − 4",
        "计算结果 (5) − (4)",
        "计算结果 −(5)",
        "计算结果 `5` − `4`",
        "【5】 − 【4】",
        "_(5)_ / _(4)_",
        "_【2026-01-01】_起",
        "_(5)_ - _(4)_",
        "_(5)_ * _(4)_",
        "_(5)_ ∕ _(4)_",
        "_(5)_ ⁄ _(4)_",
        "_(5)_ ∗ _(4)_",
        "_(5)_ ≧ _(4)_",
        "(5) · (4)",
        "(5) 乘以 (4)",
        "【2026-01-01】起",
        "5 ^ 4",
        "次数 −5",
        "次数 54",
    ],
)
def test_skip_summary_can_only_reuse_exact_observations(invented):
    summary = "订单 5 2026-01-01 支付 4 2026-02-01 退款 3 2026-03-01 出票 1 2026-04-01"
    assert not audit_skip(FREQUENCY_TABLE, summary)
    assert "RESTRICTED_STATEMENT" in audit_skip(FREQUENCY_TABLE, summary + " " + invented)


def test_phase4_navigation_preview_and_provenance_align_across_stages():
    from semantica_agent.modules.distillation.evidence_identity import classify
    from semantica_agent.modules.documents import notices
    from semantica_agent.modules.documents.migrator import audit_dual_model_outputs
    from semantica_agent.modules.documents.statements import (
        is_verified_provenance_span,
        is_verified_provenance_text,
        provenance_section_lines,
        table_header_for_row,
    )

    # 1. Verified NAVIGATION_PREVIEW with truncated SQL passes Stage 1 & Stage 2 as exact skip.
    nav_doc = (
        "## 变体对比（消歧用）\n"
        "| 变体 | 指纹 | 聚合 | 表达式 | 可拆维度 | 查询次数 |\n"
        "|---|---|---|---|---|---|\n"
        "| [variant_001](variant_001.md) | fp_a1b2c3d4 | `sum` | "
        "SUM(CASE WHEN item_status = 400 AND NOT product_type IN ('BAGGAGE')... | "
        "product_type, item_source | 1 |\n"
        "| [variant_002](variant_002.md) | fp_1234abcd | `sum` | 仅限会员 | product_type | 2 |\n"
        "| [variant_003](variant_003.md) | fp_deadbeef | `sum` | 仅限会员，不含退票... | "
        "product_type | 3 |"
    )
    nav_lines = [
        dict(text=line, line_no=n, section_id="sec_1")
        for n, line in enumerate(nav_doc.splitlines(), 1)
    ]
    assert table_header_for_row(nav_lines, 4) == nav_lines[1]["text"]
    assert table_header_for_row(nav_lines, 5) == nav_lines[1]["text"]
    assert table_header_for_row(nav_lines, 6) == nav_lines[1]["text"]
    preview_notes = [
        dict(code="NAVIGATION_PREVIEW", start_line=4, end_line=4, extension_line=12),
        dict(code="NAVIGATION_PREVIEW", start_line=5, end_line=5, extension_line=12),
        dict(code="NAVIGATION_PREVIEW", start_line=6, end_line=6, extension_line=12),
    ]
    clean_row = nav_lines[3]["text"]
    dirty_row = nav_lines[4]["text"]
    fake_trunc_row = nav_lines[5]["text"]
    clean_skip = dict(
        statement(clean_row, "skip", "SKIP_DISTILL"),
        mention_role="note",
        start_line=4,
        end_line=4,
        applicable_scope="导航",
    )
    dirty_skip = dict(clean_skip, summary_claim=dirty_row, start_line=5, end_line=5)
    fake_trunc_skip = dict(clean_skip, summary_claim=fake_trunc_row, start_line=6, end_line=6)
    # Stage 1 guard + audit allow exact clean preview and block normative prose/ref/struct.
    v_clean = dict(verified_mentions=[clean_skip], verification_diffs=[])
    notices.guard(v_clean, preview_notes, lines=nav_lines)
    assert not v_clean["verification_diffs"]
    assert not audit_statements(nav_doc, [clean_skip], [clean_skip], review_notices=preview_notes)[
        "verification_diffs"
    ]
    for blocked in (dirty_skip, fake_trunc_skip):
        v_blocked = dict(verified_mentions=[blocked], verification_diffs=[])
        notices.guard(v_blocked, preview_notes, lines=nav_lines)
        assert {d["code"] for d in v_blocked["verification_diffs"]} == {"RESTRICTED_STATEMENT"}
        assert "RESTRICTED_STATEMENT" in {
            d["code"]
            for d in audit_statements(nav_doc, [blocked], [blocked], review_notices=preview_notes)[
                "verification_diffs"
            ]
        }
    ref_on_preview = dict(
        clean_skip,
        triage_category="SCENARIO_CONTEXT",
        statement_type="reference",
        mention_role="context",
    )
    v_ref = dict(verified_mentions=[ref_on_preview], verification_diffs=[])
    notices.guard(v_ref, preview_notes, lines=nav_lines)
    assert {d["code"] for d in v_ref["verification_diffs"]} == {"PREVIEW_AS_DEFINITION"}
    # Frozen legacy replay keeps backward-compatible default route handling in notices.guard.
    legacy_skip = dict(
        start_line=4,
        end_line=4,
        triage_category="SKIP_DISTILL",
        summary_claim="导航概览",
    )
    v_legacy = dict(verified_mentions=[legacy_skip], verification_diffs=[])
    notices.guard(v_legacy, preview_notes, lines=nav_lines, legacy=True)
    assert not v_legacy["verification_diffs"]
    # Malformed null/scalar arrays in LLM payloads never crash notices.guard or audit.
    notices.guard(
        dict(verified_mentions=None, verification_diffs=[]),
        [*preview_notes, "bad_notice"],
        lines=nav_lines,
    )
    for bad_gen, bad_ver in (
        (
            dict(candidates=[], mentions=None, pending_verification_items=[]),
            dict(status="warning", verified_mentions=None, verification_diffs=[]),
        ),
        (
            dict(candidates=1, mentions=1, pending_verification_items=1),
            dict(
                status="warning",
                verified_mentions=[
                    dict(clean_skip, summary_claim=123, effective_from="2026-01-01")
                ],
                verification_diffs=1,
                pending_verification_items=1,
            ),
        ),
    ):
        malformed_audit = audit_dual_model_outputs(
            project_id="proj_test",
            project_type="general",
            doc_id="doc_test",
            version_id="ver_test",
            content_sha256="a" * 64,
            parser_version="md_v2",
            normalized_text="标题",
            sections=[dict(section_id="sec_1", title="T", level=1, start_line=1, end_line=1)],
            lines=[dict(line_no=1, text="标题", section_id="sec_1")],
            parser_warnings=[],
            generated_payload=bad_gen,
            verification_payload=bad_ver,
            review_notices=[*preview_notes, "bad_notice"],
        )
        assert any(
            d["code"] == "INCOMPLETE_RESPONSE" for d in malformed_audit["verification_diffs"]
        )
    # Stage 2 classify + validate_extract agree on clean preview vs dirty preview.
    assert (
        classify(
            clean_skip,
            clean_row,
            source_kind="NAVIGATION_PREVIEW",
            table_header=nav_lines[1]["text"],
        )[0]
        == "EXCLUDED"
    )
    src_clean, ans_clean = narrative(clean_row, "skip")
    src_clean.update(source_kind="NAVIGATION_PREVIEW", table_header=nav_lines[1]["text"])
    src_clean["mentions"][0].update(triage_category="SKIP_DISTILL", mention_role="note")
    assert not validate_extract("ADP", [src_clean], ans_clean)[1]
    src_dirty, ans_dirty = narrative(dirty_row, "skip")
    src_dirty.update(source_kind="NAVIGATION_PREVIEW", table_header=nav_lines[1]["text"])
    src_dirty["mentions"][0].update(triage_category="SKIP_DISTILL", mention_role="note")
    assert validate_extract("ADP", [src_dirty], ans_dirty)[1]

    # 2. Strict PROVENANCE section vs fake heading with business rule or bad timestamp.
    prov_doc = (
        "## 来源与置信度\n"
        "- `auto` — 自动解析自 QuickBI SQL query\n"
        "- 表达式归一化可能丢失边界情况\n"
        "- 生成时间: 2026-04-12T10:30:00+08:00"
    )
    prov_lines = [
        dict(text=line, line_no=n, section_id="sec_1")
        for n, line in enumerate(prov_doc.splitlines(), 1)
    ]
    assert provenance_section_lines(prov_lines) == {2, 3, 4}
    assert is_verified_provenance_span(prov_lines, 2, 4)
    prov_body = "\n".join(row["text"] for row in prov_lines[1:])
    prov_skip = dict(
        statement(prov_body, "skip", "SKIP_DISTILL"),
        mention_role="note",
        start_line=2,
        end_line=4,
        applicable_scope="元信息",
    )
    assert not audit_statements(prov_doc, [prov_skip], [prov_skip])["verification_diffs"]
    assert classify(prov_skip, prov_body, source_kind="PROVENANCE")[0] == "EXCLUDED"
    src_prov, ans_prov = narrative(prov_body, "skip")
    src_prov["source_kind"] = "PROVENANCE"
    src_prov["mentions"][0].update(triage_category="SKIP_DISTILL", mention_role="note")
    assert not validate_extract("ADP", [src_prov], ans_prov)[1]
    # Unpunctuated arbitrary bullets are never verified as provenance and stay PENDING in Stage 2.
    unverified_prov = "## 来源\n- 订单金额"
    unverified_lines = [
        dict(text=line, line_no=n, section_id="sec_1")
        for n, line in enumerate(unverified_prov.splitlines(), 1)
    ]
    assert not provenance_section_lines(unverified_lines)
    assert not is_verified_provenance_text("- 订单金额")
    unverified_skip = dict(
        statement("- 订单金额", "skip", "SKIP_DISTILL"),
        mention_role="note",
        start_line=2,
        end_line=2,
        applicable_scope="元信息",
    )
    assert classify(unverified_skip, "- 订单金额", source_kind="PROVENANCE")[0] == "PENDING"
    for fake_prov in (
        "## 来源\n- `auto` — 自动解析自 QuickBI SQL query\n- 退款不予结算",
        "## 来源\n- 生成时间：2026-10-01 06:30，次日生效",
    ):
        fake_lines = [
            dict(text=line, line_no=n, section_id="sec_1")
            for n, line in enumerate(fake_prov.splitlines(), 1)
        ]
        assert not provenance_section_lines(fake_lines)
        fake_body = "\n".join(row["text"] for row in fake_lines[1:])
        assert not is_verified_provenance_text(fake_body)
        fake_skip = dict(
            statement(fake_body, "skip", "SKIP_DISTILL"),
            mention_role="note",
            start_line=2,
            end_line=len(fake_lines),
            applicable_scope="元信息",
        )
        assert "RESTRICTED_STATEMENT" in {
            d["code"]
            for d in audit_statements(fake_prov, [fake_skip], [fake_skip])["verification_diffs"]
        }


def test_phase4_hyphenated_id_narrative_dates_skip_verbatim_and_row_anchors():
    # 1. Hyphenated technical ID allowed in reference, while qualifier-bearing ID stays blocked.
    ref_text = "- 整体利润场景通过 `requires: [AIR-API-BUYER-ACCESS-FEE-001]` 引用本场景。"
    ref_item = dict(
        statement(ref_text, "reference", "SCENARIO_CONTEXT"),
        mention_role="context",
        effective_from="2026-01-01",
    )
    # Inherited doc-level effective_from absent from source span is symmetrically canonicalized.
    res = audit_statements(ref_text, [ref_item], [ref_item])
    assert not res["verification_diffs"]
    assert res["verified_mentions"][0]["effective_from"] is None
    for bad_id in (
        "- 通过 `NOT-ALLOWED-001` 引用本场景。",
        "- 指标 A-100 参考本场景。",
        "- 金额 USD-50 参考本场景。",
    ):
        bad_ref = dict(statement(bad_id, "reference", "SCENARIO_CONTEXT"), mention_role="context")
        assert "RESTRICTED_STATEMENT" in {
            d["code"] for d in audit_statements(bad_id, [bad_ref], [bad_ref])["verification_diffs"]
        }
    # Explicit date IN the anchored narrative span is NOT cleared and still blocks.
    dated_ref_text = "- 2026-01-01 起引用本场景。"
    dated_ref = dict(
        statement(dated_ref_text, "reference", "SCENARIO_CONTEXT"),
        mention_role="context",
        effective_from="2026-01-01",
    )
    assert "RESTRICTED_STATEMENT" in {
        d["code"]
        for d in audit_statements(dated_ref_text, [dated_ref], [dated_ref])["verification_diffs"]
    }
    # 2. Verbatim skip passes while paraphrased '用途未注明' / '仅为历史频次样本' stay blocked.
    source_row = "| air_profit_cny | dm.dm_air_adp_order_item_metrics_df | — |"
    assert not audit_skip(source_row, source_row)
    assert "RESTRICTED_STATEMENT" in audit_skip(
        source_row, "air_profit_cny 的来源表为 dm.dm_air_adp_order_item_metrics_df，用途未注明。"
    )
    assert "RESTRICTED_STATEMENT" in audit_skip(
        FREQUENCY_TABLE, "订单 5 2026-01-01，仅为历史频次样本。"
    )
    # 3. 7-row attribute table: row-level anchors pass; broad 7-row anchor missing qualifiers fails.
    attr_table = (
        "| 指标名称 | 接入费 |\n"
        "| 指标字段 | `trade_amount_cny` |\n"
        "| 数据表 | `app.api_fee_df` |\n"
        "| 业务粒度 | 流水级 |\n"
        "| 业务范围 | 底层已限定类型，无需筛选 |\n"
        "| 生效范围 | 自 2026-01-01 起生效，排除更早记录 |\n"
        "| 备注 | 仅作统计 |"
    )
    row_def = dict(
        statement(
            "指标字段 trade_amount_cny，数据表 app.api_fee_df，业务粒度流水级。", "definition"
        ),
        mention_role="primary_def",
        start_line=1,
        end_line=4,
    )
    row_scope = dict(
        statement("底层已限定类型，无需筛选。", "filter"),
        mention_role="primary_def",
        start_line=5,
        end_line=5,
    )
    row_eff = dict(
        statement("自 2026-01-01 起生效，排除更早记录。", "boundary"),
        mention_role="boundary_patch",
        start_line=6,
        end_line=6,
        effective_from="2026-01-01",
    )
    assert not audit_statements(
        attr_table, [row_def, row_scope, row_eff], [row_def, row_scope, row_eff]
    )["verification_diffs"]
    broad_def = dict(row_def, start_line=1, end_line=7)
    assert "MISSING_QUALIFIER" in {
        d["code"]
        for d in audit_statements(attr_table, [broad_def], [broad_def])["verification_diffs"]
    }


@pytest.mark.parametrize("name", ["c2u_rate", "b2c_rate", "v2_col", "col_2"])
def test_digits_only_in_technical_identifiers(name):
    assert not narrative_restricted(name, statement_type="skip")
    for suffix in (" 仅限会员", " only", " = 1", " 2026-01-01", " 5%", " 2"):
        assert narrative_restricted(name + suffix, statement_type="skip")


def test_undetected_placeholder_requires_an_empty_row():
    for row in ("| (未检测) | — | — | — |", "| （ 未检测 ） | | - |"):
        assert not narrative_restricted(row, statement_type="skip", _check_table=False)
        assert narrative_restricted(row, statement_type="process")
    for row in ("(未检测)", "| (未检测) | 仅限会员 |", "| (未检测) | 说明 |"):
        assert narrative_restricted(row, statement_type="skip")


def test_preview_predicates_require_exact_context():
    from semantica_agent.modules.documents.statements import is_clean_navigation_preview_row

    def preview(value, header="WHERE(预览)"):
        return is_clean_navigation_preview_row(f"| {value} |", f"| {header} |")

    def observed(value):
        return is_observed_distribution_text(f"| 值组合 | 查询次数 |\n|---|---|\n| {value} | 1 |")

    for value in ("SUM(col_a)", "SUM(col_a / NULLIF(col_b, 0))", "SUM(col_a..."):
        assert preview(value, "表达式") and not preview(value)
    for value in ("a = 'X'; b = 'Y...", "a IN ('X', 'Y'); b = 'Z'", "a = 1; b IN ('Y…"):
        assert preview(value) and preview(value, "WHERE")
        assert not preview(value, "备注")
    for predicate in ("flag = 'X'", "flag IN (1, 2)", "flag NOT IN ('X', 'Y')"):
        value = f"CASE WHEN {predicate} THEN 'abc…"
        assert observed(value) and preview(value)
    for value in (
        "CASE WHEN flag IN ('A-1', 'B...",
        "CASE WHEN flag IN ('Group 1', 'Group 2...",
    ):
        assert observed(value) and preview(value)
    assert preview("code = 'ACME Travel'; flag = 'B...")
    for value in (
        "a = 'X...; b = 1",
        "a = 1; b = 2 AND flag = 1",
        "a = 1; SELECT col_a",
        "a = 1; 仅限会员",
        "a = 1; b = 2 --...",
        "CASE WHEN flag = 1 THEN 'abc",
        "CASE WHEN flag = 1 THEN 'abc ELSE 0 END...",
        "CASE WHEN flag = 1 OR b = 2 THEN 'abc...",
        "CASE WHEN flag IN (SELECT col_a) THEN 'abc...",
        "CASE WHEN SUM(flag) = 1 THEN 'abc...",
        "CASE WHEN flag = 1 THEN 'abc --...",
        "CASE WHEN flag = 1 THEN '仅限会员...",
    ):
        assert not observed(value) and not preview(value), value


def test_scope_exception_requires_exact_skip_evidence():
    from semantica_agent.modules.documents.review import is_clean_overview_boilerplate
    from semantica_agent.modules.documents.statements import is_clean_field_source_row

    header = "| 字段 | 来源表 | 用途 |"
    row = "| c2u_rate | cat.db.tbl | — |"
    assert is_clean_field_source_row(row, header)
    assert is_clean_field_source_row("| `c2u_rate` | `db.tbl` | — |", header)
    assert is_clean_field_source_row("| col_a | db.tbl | 展示 |", header)
    for bad in ("| a.b | db.tbl | - |", "| a | tbl | - |", "| a | db.tbl | 仅限会员 |"):
        assert not is_clean_field_source_row(bad, header)
    assert not is_clean_field_source_row(row, "| 字段 | 来源表 | 条件 |")
    banner = "> 变体 2 个 | 来源看板：`demo` | 生成：2026-01-01 12:00"
    overview = f"# 指标：示例\n\n{banner}\n## 变体对比\n## 消歧规则\n## 指标概览"
    for text in ("# 指标：仅限国内", "# 指标：X，退款不计入", "## 变体对比", overview + "\n正文"):
        assert not is_clean_overview_boilerplate([dict(text=s) for s in text.splitlines()], text)
    for doc, claim, start in (
        (header + "\n|---|---|---|\n" + row, row, 3),
        (overview, overview, 1),
    ):
        item = dict(
            statement(claim, "skip", "SKIP_DISTILL"),
            mention_role="note",
            applicable_scope="口径1",
            start_line=start,
            end_line=len(doc.splitlines()),
        )
        assert not audit_statements(doc, [item], [item], policy="wave4")["verification_diffs"]
        assert audit_statements(doc, [item], [item])["verification_diffs"]
        for change in (
            dict(summary_claim=claim + "改写"),
            dict(conditions=["限制"]),
            dict(exceptions=["例外"]),
            dict(unresolved_terms=["待核实"]),
        ):
            bad = item | change
            assert audit_statements(doc, [bad], [bad], policy="wave4")["verification_diffs"], change


def test_phase4b_observed_distribution_rows_filter_values_and_overview_banner():
    from semantica_agent.modules.distillation.evidence_identity import classify
    from semantica_agent.modules.documents.review import is_source_note

    # 1. Row-only slice inside observed distribution table passes Stage 1 & Stage 2.
    freq_doc = "| 看板 | 查询次数 | 最近使用 |\n|---|---|---|\n| 机票业绩月报 | 1 | 2026-08-19 |"
    row_text = "| 机票业绩月报 | 1 | 2026-08-19 |"
    header_text = "| 看板 | 查询次数 | 最近使用 |"
    row_skip = dict(
        statement(row_text, "skip", "SKIP_DISTILL"),
        mention_role="note",
        start_line=3,
        end_line=3,
        applicable_scope="来源频次",
    )
    assert not audit_statements(freq_doc, [row_skip], [row_skip])["verification_diffs"]
    assert (
        classify(
            row_skip,
            row_text,
            source_kind="OBSERVED_DISTRIBUTION",
            table_header=header_text,
        )[0]
        == "EXCLUDED"
    )
    src_row, ans_row = narrative(row_text, "skip")
    src_row.update(source_kind="OBSERVED_DISTRIBUTION", table_header=header_text)
    src_row["mentions"][0].update(triage_category="SKIP_DISTILL", mention_role="note")
    assert not validate_extract("ADP", [src_row], ans_row)[1]

    # 2. Filter-value distribution table with SQL predicates & continuation rows passes verbatim,
    # while normative prose or aggregate formulas in 值组合 stay blocked.
    dist_doc = (
        "| 字段 | 值组合 | 出现次数 | 占比 |\n"
        "|---|---|---|---|\n"
        "| gpg_buyer_group | gpg_buyer_group = 'Group3' | 5 | 100.0% |\n"
        "|  | NOT main_carrier IN ('UO', '5J', 'TR', ... | 71 | 4.9% |"
    )
    dist_skip = dict(
        statement(dist_doc, "skip", "SKIP_DISTILL"),
        mention_role="note",
        start_line=1,
        end_line=4,
        applicable_scope="观测样本分布",
    )
    assert not audit_statements(dist_doc, [dist_skip], [dist_skip])["verification_diffs"]
    assert classify(dist_skip, dist_doc, source_kind="OBSERVED_DISTRIBUTION")[0] == "EXCLUDED"
    for bad_cell in (
        "仅限国内机票，不含退票",
        "status = 'OK'，仅限国内",
        "status = 'OK' only domestic",
        "status = 'OK' -- only domestic",
        "status = 'OK' abc",
        "status = 'OK' ... only domestic",
        "status IN (",
        "SUM(amount) > 10",
        "status = 'OK' AND active = 1",
    ):
        bad_dist = (
            "| 字段 | 值组合 | 出现次数 | 占比 |\n"
            "|---|---|---|---|\n"
            f"| status | {bad_cell} | 5 | 100.0% |"
        )
        bad_skip = dict(
            statement(bad_dist, "skip", "SKIP_DISTILL"),
            mention_role="note",
            start_line=1,
            end_line=3,
            applicable_scope="观测样本分布",
        )
        assert "RESTRICTED_STATEMENT" in {
            d["code"]
            for d in audit_statements(bad_dist, [bad_skip], [bad_skip])["verification_diffs"]
        }
        assert classify(bad_skip, bad_dist, source_kind="OBSERVED_DISTRIBUTION")[0] == "PENDING"

    # 3. Overview banner passes verbatim via is_source_note; normative/off-format stay blocked.
    banner = (
        "> 变体 2 个 | 来源看板: `Business Analysis - GPG - AM`, `机票业绩月报` "
        "| 生成: 2026-09-18 14:10"
    )
    assert is_source_note([{"text": banner}], banner)
    banner_skip = dict(
        statement(banner, "skip", "SKIP_DISTILL"),
        mention_role="note",
        start_line=1,
        end_line=1,
        applicable_scope="元信息",
    )
    assert not audit_statements(banner, [banner_skip], [banner_skip])["verification_diffs"]
    for bad_banner in (
        "> 变体 1 个 | 来源看板: `仅限国内` | 生成: 2026-09-18 14:10",
        "> 变体 1 个 | 来源看板: `Board` | 生成时间: 2026-09-18 14:10",
        "> 变体 1 个 | 来源看板: `Board` | 生成: 2026-09-18 14:10:30Z",
    ):
        assert not is_source_note([{"text": bad_banner}], bad_banner)
        bad_banner_skip = dict(banner_skip, summary_claim=bad_banner)
        assert "RESTRICTED_STATEMENT" in {
            d["code"]
            for d in audit_statements(bad_banner, [bad_banner_skip], [bad_banner_skip])[
                "verification_diffs"
            ]
        }


def test_same_anchor_requires_each_distinct_statement():
    # 7dd3e8f (#125). Replacing a missing statement with a duplicate cannot restore coverage.
    claims = ["订单按原价结算。", "订单按月入账。", "订单依据发票核算。"]
    mentions = [
        dict(
            normalized_term="订单",
            summary_claim=s,
            section_id="sec_1",
            start_line=1,
            end_line=1,
            triage_category="DEFINITIONAL",
        )
        for s in claims
    ]
    for size in (2, 3):
        text, expected = "".join(claims[:size]), list(range(size))
        for length in range(size + 2):
            for order in product(expected, repeat=length):
                checked = [mentions[i] for i in order]
                result = audit_statements(text, mentions[:size], checked)
                codes = [d["code"] for d in result["verification_diffs"]]
                assert codes == ([] if sorted(order) == expected else ["MISSING_STATEMENT"])


def audit_statements(text, mentions, checked, *, review_notices=None, policy="wave5"):
    from semantica_agent.modules.documents.migrator import audit_dual_model_outputs

    return audit_dual_model_outputs(
        project_id="proj_dw",
        project_type="warehouse",
        doc_id="doc",
        version_id="v1",
        content_sha256="a" * 64,
        parser_version="v2",
        normalized_text=text,
        lines=[
            dict(text=line, line_no=n, section_id="sec_1")
            for n, line in enumerate(text.splitlines(), 1)
        ],
        sections=[dict(section_id="sec_1")],
        parser_warnings=[],
        generated_payload=dict(mentions=mentions, candidates=[]),
        verification_payload=dict(
            status="ok",
            verified_mentions=checked,
            verification_diffs=[],
            pending_verification_items=[],
        ),
        policy=policy,
        review_notices=review_notices,
    )


def statement(text, kind="definition", category="DEFINITIONAL"):
    return dict(
        normalized_term="订单",
        summary_claim=text,
        section_id="sec_1",
        start_line=1,
        end_line=1,
        triage_category=category,
        statement_type=kind,
        business_domain="机票",
        applicable_scope="订单",
    )


@pytest.mark.parametrize(
    "kind,role",
    [
        ("formula", "formula"),
        ("filter", "primary_def"),
        ("enum", "enum_dict"),
        ("exception", "boundary_patch"),
        ("boundary", "boundary_patch"),
        ("", "primary_def"),
    ],
)
def test_statement_default_role(kind, role):
    item = statement("SUM(amount)", kind)
    result = audit_statements(item["summary_claim"], [item], [dict(item, mention_role=role)])
    assert not result["verification_diffs"]
    assert (
        audit_statements("SUM(amount)", [item], [item])["verified_mentions"][0]["mention_role"]
        == role
    )


def test_statement_route_checks_both_declarations():
    text = "提交申请"
    valid = statement(text, "process", "SCENARIO_CONTEXT")
    for bad in (
        dict(valid, statement_type="formula"),
        dict(valid, statement_type="unknown"),
        dict(valid, mention_role="note"),
    ):
        for left, right in ((bad, bad), (valid, bad), (bad, valid)):
            issues = audit_statements(text, [left], [right])["verification_diffs"]
            assert {i["code"] for i in issues} == {"INVALID_STATEMENT_ROUTE"}
    changed = dict(valid, statement_type="scenario")
    issues = audit_statements(text, [valid], [changed])["verification_diffs"]
    assert {i["code"] for i in issues} == {"STATEMENT_ROUTE_CHANGED"}


@pytest.mark.parametrize("threshold", ["> 10", "> 200", ">=20", "> 20.5", ""])
def test_statement_qualifiers_ignore_case_but_preserve_thresholds(threshold):
    text = "NOT active, amount > 20"
    item = statement("not active, amount >20")
    assert not audit_statements(text, [item], [item])["verification_diffs"]
    changed = statement("not active, amount " + threshold)
    issues = audit_statements(text, [changed], [changed])["verification_diffs"]
    assert "MISSING_QUALIFIER" in {i["code"] for i in issues}


@pytest.mark.parametrize(
    "text,kind,allowed",
    [
        ("1. 提交申请", "process", True),
        ("2) 审核通过", "process", True),
        ("3、 如未完成则退出", "process", False),
        ("1. 审核 2 次", "process", False),
        ("生成时间：2026-10-01 06:30", "skip", True),
        ("生成时间：2026-10-01 06:30，次日生效", "skip", False),
    ],
)
def test_statement_narrative_guards_match_across_stages(text, kind, allowed):
    category = "SKIP_DISTILL" if kind == "skip" else "SCENARIO_CONTEXT"
    item = statement(text, kind, category)
    result = audit_statements(text, [item], [item])
    source, answer = narrative(text, kind)
    source["mentions"] = [dict(result["verified_mentions"][0], mention_id="m")]
    answer["core_definitions"][0]["rule"].update(business_domain="机票", applicable_scope="订单")
    pending = validate_extract("ADP", [source], answer)[1]
    assert (not result["verification_diffs"]) == allowed
    assert (not pending) == allowed


def test_flow_without_unit_or_grain_is_a_verified_statement():
    source, answer = narrative("支付与结算可能发生在不同日期。")
    try:
        claims, issues = validate_extract("ADP", [source], answer)
    except ValueError as exc:
        raise AssertionError("纯流程被强制要求提供量纲") from exc
    assert not issues and claims[source["id"]][0].assertion == source["text"]
    for text in ("退款不计入成交额", "仅自2025年起生效", "例外订单须扣减", "GMV=支付金额"):
        source, answer = narrative(text)
        assert validate_extract("ADP", [source], answer)[1]


TASKS = REVIEW + "/synthesis-tasks"
ZONE = "/api/v1/knowledge/proj_dw/zone-a"


def upload(client, name, statements):
    def generate(**kwargs):
        mentions = []
        candidates = []
        for i, (target, kind, text) in enumerate(statements, 2):
            anchor = dict(section_id="sec_1", start_line=i, end_line=i)
            role = {
                "process": "context",
                "scenario": "context",
                "definition": "primary_def",
                "formula": "formula",
                "skip": "note",
                "reference": "context",
                "exception": "boundary_patch",
            }[kind]
            category = (
                "SKIP_DISTILL"
                if kind == "skip"
                else "SCENARIO_CONTEXT"
                if role == "context"
                else "DEFINITIONAL"
            )
            mentions.append(
                dict(
                    **anchor,
                    normalized_term=target,
                    statement_type=kind,
                    mention_role=role,
                    triage_category=category,
                    summary_claim=text,
                    unresolved_terms=[],
                    business_domain="机票",
                    applicable_scope="订单",
                )
            )
            candidates.append(dict(**anchor, term=target, summary=text))
        return dict(mentions=mentions, candidates=candidates, pending_verification_items=[])

    client.app.state.zone_a_migration_client.generate_structured_candidates = generate
    body = "\n".join(["# " + name, *[s[2] for s in statements]]) + "\n"
    item = data(
        client.post(
            ZONE + "/documents", files=[("files", (name + ".md", body.encode(), "text/markdown"))]
        )
    )["items"][0]
    task = data(client.post(f"{ZONE}/migration-tasks/{item['task_id']}/run"))
    assert task["status"] == "migrating", task
    return confirm(client, client.app.state.settings, task)


class MapClient:
    def complete(self, **kwargs):
        payload = json.loads(json.loads(kwargs["request"])["messages"][1]["content"])
        answer = narrative("流程")[1]
        answer["source_coverage"].clear()
        answer["core_definitions"].clear()
        for i, source in enumerate(payload["sources"]):
            text = source["text"]
            kind = source["mentions"][0]["statement_type"]
            rule = dict(
                statement_type=kind,
                target=payload["target"],
                assertion=text,
                business_domain="机票",
                applicable_scope="订单",
            )
            if kind == "scenario":
                rule["metric_names"] = ["GMV"]
            group = "core_definitions"
            if kind in ("formula", "definition", "exception"):
                rule.update(
                    object="订单",
                    unit="不适用",
                    precision="不适用",
                    grain="不适用",
                    effective_from=None,
                    effective_to=None,
                    formula=None,
                    conditions=["退款计入订单金额"] if "计入" in text else [],
                    exceptions=[text.rstrip("。").split("，")[-1]] if "退款排除" in text else [],
                )
                if kind == "formula":
                    group = "formulas_and_grains"
                    rule["formula"] = text.rstrip("。").split("，")[0]
                    if "SUM(" in text and "order_code" in text:
                        rule.update(unit="元", precision="0.01", grain="order_code")
                if kind == "exception":
                    group = "exceptions_and_boundaries"
            answer[group].append(dict(id=str(i), source_id=source["id"], quote=text, rule=rule))
            answer["source_coverage"].append(dict(source_id=source["id"], rule_ids=[str(i)]))
        return answer


def finish_migration(client, *runs):
    # Wave F materializes a warehouse task once all its targets have stopped.
    assert all(not run.proposal_id for run in runs)
    ready = {run.run_id for run in runs if run.phase == "merged"}
    with Session(client.app.state.engine) as db:
        barrier = db.scalars(
            select(BackgroundJob).filter_by(kind="synthesis", state="pending_dispatch")
        ).one_or_none()
    if not ready:
        assert barrier is None
        return
    assert barrier and barrier.dedupe_key.startswith("barrier:")
    payload = json.loads(barrier.payload_json)
    assert payload["barrier_task_id"] == runs[0].task_id and payload["run_id"] in ready
    execute(client, barrier.job_id)


def migrate(client, key, *, model=None):
    preview = data(client.post(TASKS + "/preview", json=dict(mode="full")))
    body = dict(mode="full", preview_digest=preview["preview_digest"], idempotency_key=key)
    task = data(client.post(TASKS, json=body))
    assert task == data(client.post(TASKS, json=body))
    path = TASKS + "/" + task["task_id"]
    state = client.app.state
    results = []
    for run in data(client.get(path))["items"]:
        rid = run["synthesis_run_id"]
        with Session(state.engine) as db:
            jid = db.scalar(
                select(BackgroundJob.job_id).filter_by(
                    kind="synthesis", dedupe_key=f"{rid}:{run['version']}"
                )
            )
        assert jid, run
        result = analyze(
            state.engine,
            state.settings,
            rid,
            client=model or MapClient(),
            job=claim_job(state.engine, jid),
        )
        results.append(result)
    finish_migration(client, *results)
    return data(client.get(path))["items"]


def test_three_documents_one_topic_two_scenarios_and_one_pending_metric(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    upload(
        client,
        "ADP 流程",
        [
            ("ADP 流程", "process", "出票后按订单结算。"),
            ("ADP", "scenario", "ADP 查看 GMV。"),
            ("大盘", "scenario", "大盘查看 GMV。"),
        ],
    )
    upload(client, "指标字典", [("GMV", "formula", "GMV=订单成交金额。")])
    upload(client, "结算政策", [("结算订单", "definition", "结算订单指已支付订单，退款排除。")])
    build_release(client)
    runs = migrate(client, "first")
    assert all(r["phase"] == "merged" for r in runs), [(r["target"], r["blocker"]) for r in runs]
    ids = {r["proposal_id"] for r in runs}
    assert len(ids) == 1 and None not in ids
    pid = ids.pop()
    item = data(client.get(REVIEW + "/items/" + pid))
    assert {f["layer"] for f in item["files"]} == {"knowledge", "ontology"}
    root = next(f for f in item["files"] if f["layer"] == "ontology")["structured_doc"][
        "annotations"
    ]["semantica"]
    (metric,) = root["pending_metrics"]
    assert len(root["scenarios"]) == 2 and all(
        s["metric_groups"][0]["metrics"] == [metric["ref"]] for s in root["scenarios"]
    )
    assert root["rules"][0]["exceptions"] == ["退款排除"]
    (topic,) = [f for f in item["files"] if f["layer"] == "knowledge"]
    assert topic["yaml_content"].strip() == "# ADP 流程\n\n出票后按订单结算。"
    (paragraph,) = item["impact_summary"]["topic_evidence"]
    assert len(paragraph["source_evidence_refs"]) == 1
    assert len({a["doc_id"] for a in item["evidence_items"]}) == 3
    scenarios = {s["display_name"]: s for s in root["scenarios"]}
    assert scenarios["ADP"]["knowledge_refs"] == [
        {"ref": paragraph["knowledge_ref"], "purpose": "background"}
    ]
    assert not scenarios["大盘"].get("knowledge_refs")
    assert not metric.get("knowledge_refs")
    assert {r["proposal_id"] for r in migrate(client, "repeat")} == {pid}
    with warehouse[2]() as db:
        assert len(list(db.scalars(select(DistillationProposal)))) == 1
    page = REVIEW + "/synthesis-reviews/" + pid
    review = data(client.get(page, params={"expected_revision": 1}))
    assert {link["destination"] for row in review["items"] for link in row["rules"]} == {
        "topic",
        "rule",
        "scenario",
        "pending_metrics",
    }
    for row in review["items"]:
        for link in row["rules"]:
            is_topic = link["destination"] == "topic"
            assert bool(link["paragraph"]) == is_topic
            assert link["topic_owners"] == ([scenarios["ADP"]["ref"]] if is_topic else [])
    assert client.get(page, params={"expected_revision": 2}).status_code == 409
    assert (
        client.get(page, params={"expected_revision": 1}, headers={"Authorization": ""}).status_code
        == 401
    )
    from test_native_knowledge_topics import commit

    assert {r["outcome"] for r in runs} == {"pending_review"}
    commit(client, item)
    assert data(client.get(TASKS))["items"][0]["outcomes"] == {"committed": len(runs)}
    build_release(client)
    assert data(client.get(TASKS))["items"][0]["outcomes"] == {"published": len(runs)}
    published = migrate(client, "published")
    assert {r["outcome"] for r in published} == {"reused"}
    assert all(
        not r["proposal_id"] and r["coverage"]["destinations"] == {"reuse": 1} for r in published
    ), published
    with warehouse[2]() as db:
        assert len(list(db.scalars(select(DistillationProposal)))) == 1


@pytest.mark.parametrize(
    "kind,text",
    [
        ("process", "订单支付后进入结算。"),
        ("formula", "利润率=订单利润/订单金额。"),
        ("skip", "会议签到。"),
    ],
)
def test_single_destination_without_invented_dataset(warehouse, sources, kind, text):
    client = warehouse[0]
    prepare(warehouse)
    upload(client, "结算", [("利润率" if kind == "formula" else "结算", kind, text)])
    build_release(client)
    for key in ["first", "repeat"]:
        (run,) = migrate(client, key)
        assert run["phase"] == "merged" and not run["coverage"]["blocked"], run
    with warehouse[2]() as db:
        proposals = list(db.scalars(select(DistillationProposal)))
        if kind == "skip":
            assert proposals == []
            return
        (proposal,) = proposals
        item = data(client.get(REVIEW + "/items/" + proposal.proposal_id))
        if kind == "process":
            assert [f["layer"] for f in item["files"]] == ["knowledge"]
        else:
            assert (
                not item["files"]
                and item["impact_summary"]["unassigned_metric"]["business_formula"] == text
            )
            assert item["current_revision"] == 1


@pytest.mark.parametrize(
    "a,b",
    [
        ("订单金额按含税计算。", "订单金额按净额计算。"),
        ("退款计入订单金额。", "订单金额中退款排除。"),
    ],
)
def test_disagreement_preserves_both_originals(warehouse, sources, a, b):
    client = warehouse[0]
    prepare(warehouse)
    for name, text in [("字典", a), ("政策", b)]:
        upload(client, name, [("订单金额", "definition", text)])
    build_release(client)
    (run,) = migrate(client, "review")
    assert run["phase"] == "blocked" and run["blocker_kind"] == "conflict", run
    assert run["review_kind"] == "conflict"
    evidence = data(client.get(REVIEW + "/synthesis-runs/" + run["synthesis_run_id"] + "/evidence"))
    assert {r["rules"][0]["conflict_quote"] for r in evidence["items"]} == {a, b}
    assert len({r["anchor"]["doc_id"] for r in evidence["items"]}) == 2
    assert not run["proposal_id"]


def test_process_link_cannot_be_removed_from_its_verified_owner(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    upload(
        client,
        "出票",
        [
            ("出票", "definition", "出票指订单出票完成。"),
            ("出票流程", "process", "核实后发送行程单。"),
        ],
    )
    build_release(client)
    runs = migrate(client, "topic-owner")
    path = REVIEW + "/items/" + runs[0]["proposal_id"]
    proposal = data(client.get(path))
    files = []
    for file in proposal["files"]:
        entry = {k: file[k] for k in ("file_path", "operation")}
        if file["layer"] == "ontology":
            doc = entry["structured_doc"] = file["structured_doc"]
            (concept,) = doc["ontology"]
            assert concept["annotations"]["semantica"].pop("knowledge_refs")
        else:
            entry["yaml_content"] = file["yaml_content"]
        files.append(entry)
    updated = data(client.patch(path + "/draft", json=dict(expected_revision=1, files=files)))
    response = decide(client, updated)
    assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_UNRESOLVED"
    assert not data(client.get(path))["decisions"]


def test_verified_logical_mapping_and_pending_precision_change_together(warehouse, sources):
    import yaml
    from native_adp_helpers import MAPPING, MODEL, ONTOLOGY, commit_adp, native_files

    client = warehouse[0]
    prepare(warehouse)
    docs = {f["file_path"]: yaml.safe_load(f["yaml_content"]) for f in native_files()}
    ds = docs[MODEL]["datasets"][0]
    ds["nonportable_extensions"] = [
        dict(vendor_name="SEMANTICA", data=dict(schema_version=1, grain=["order_code"]))
    ]
    upload(
        client,
        "运营分析",
        [
            ("订单终端", "definition", "订单终端对应逻辑字段 os_type。"),
            ("订单实收", "formula", "订单实收=SUM(pay_amount)，单位元，精度0.01，粒度order_code。"),
            ("支付流程", "process", "订单支付后进入结算。"),
        ],
    )
    commit_adp(
        client, [dict(file_path=p, structured_doc=d, operation="create") for p, d in docs.items()]
    )
    build_release(client)
    runs = migrate(client, "logical")
    assert all(r["phase"] == "merged" for r in runs), runs
    item = data(client.get(REVIEW + "/items/" + runs[0]["proposal_id"]))
    files = {f["file_path"]: f["structured_doc"] for f in item["files"]}
    assert set(files) >= {MAPPING, ONTOLOGY} and MODEL not in files
    (pending,) = files[ONTOLOGY]["annotations"]["semantica"]["pending_metrics"]
    assert "精度" in pending["pending_reason"] and not pending.get("knowledge_refs")
    review = data(
        client.get(
            REVIEW + "/synthesis-reviews/" + runs[0]["proposal_id"], params={"expected_revision": 1}
        )
    )
    bindings = files[MAPPING]["nonportable_extensions"][0]["data"]["bindings"]
    (mapped,) = [link for row in review["items"] for link in row["rules"] if link["mapping_refs"]]
    assert mapped["display_name"] == "订单终端"
    assert mapped["mapping_refs"] == [bindings[-1]["ref"]]
    assert files[ONTOLOGY]["ontology"][0] == docs[ONTOLOGY]["ontology"][0]
    assert files[MAPPING]["concept_mappings"][0] == docs[MAPPING]["concept_mappings"][0]
    assert (
        files[MAPPING]["concept_mappings"][1]["object_mappings"][0]["expression"]
        == "orders.os_type"
    )
    data(decide(client, item))


def test_gmv_review_retains_original_comparison_when_existing_definition_is_kept(
    warehouse, sources
):
    from native_adp_helpers import commit_adp, native_files

    client = warehouse[0]
    prepare(warehouse)
    upload(client, "新口径", [("GMV", "formula", "GMV=订单净额。")])
    commit_adp(client, native_files())
    build_release(client)
    (run,) = migrate(client, "different")
    assert run["phase"] == "blocked" and run["review_kind"] == "conflict"
    assert data(client.get(TASKS))["items"][0]["outcomes"] == {"conflict": 1}
    path = REVIEW + "/synthesis-runs/" + run["synthesis_run_id"]
    body = dict(
        decision="keep",
        reason="原文未说明退款归属日，保留原支付金额定义",
        expected_version=run["version"],
        idempotency_key="gmv-keep",
    )
    assert data(client.post(path + "/review", json=body))["phase"] == "kept"
    current = data(client.get(path))
    assert (
        current["review_kind"] is None and current["review_history"][0]["reason"] == body["reason"]
    )
    assert not current["proposal_id"]
    assert data(client.get(TASKS))["items"][0]["outcomes"] == {"kept": 1}
    assert (
        data(client.get(TASKS + "/" + run["task_id"]))["items"][0]["review_history"]
        == current["review_history"]
    )
    (item,) = data(client.get(path + "/evidence"))["items"]
    (link,) = item["rules"]
    assert link["conflict_quote"] == "GMV=订单净额。"
    assert "订单支付金额" in link["alternatives"][0]["definition"]


def test_published_synonym_is_reviewed_when_basis_changes(warehouse, sources):
    from native_adp_helpers import commit_adp, native_files

    client = warehouse[0]
    prepare(warehouse)
    upload(client, "新口径", [("GMV", "formula", "GMV=订单净额。")])
    commit_adp(client, native_files())
    rid = build_release(client)
    (run,) = migrate(client, "different")
    assert run["phase"] == "blocked" and not run["proposal_id"]
    (item,) = data(client.get(REVIEW + "/synthesis-runs/" + run["synthesis_run_id"] + "/evidence"))[
        "items"
    ]
    (link,) = item["rules"]
    assert link["conflict_quote"] == "GMV=订单净额。"
    assert link["alternatives"][0]["ref"] == "metric:air__gmv"
    assert "订单支付金额" in link["alternatives"][0]["definition"]
    path = REVIEW + "/synthesis-runs/" + run["synthesis_run_id"]
    work = data(client.get(REVIEW + "/inbox", params={"stage": "conflict", "source": "migration"}))
    assert [r["work_id"] for r in work["items"]] == [run["synthesis_run_id"]]
    assert client.post(path + "/metric-impact", json={}).status_code == 404
    decision = dict(
        expected_version=run["version"] + 1,
        decision="keep",
        reason="待退款口径确认后再修订",
        idempotency_key="gmv-old-version",
    )
    assert client.post(path + "/review", json=decision).status_code == 409
    current = data(client.get(path))
    assert current["release_id"] == rid and current["review_kind"] == "conflict"
    assert not current["review_history"]


def test_seven_sources_resume_and_retry_with_one_topic(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    for i in range(7):
        upload(client, f"流程{i}", [("支付", "process", "订单支付后进入结算。")])
    build_release(client)
    state = client.app.state
    budgets = state.settings.platform_model_budgets
    for name, limit in list(budgets.items()):
        budgets[name] = limit.model_copy(update={"output": 1350})
    (run,) = migrate(client, "seven")
    assert run["phase"] == "blocked" and run["coverage"]["verified"] == 6, run
    path = REVIEW + "/synthesis-runs/" + run["synthesis_run_id"]

    class Missing(MapClient):
        def complete(self, **kwargs):
            return {}

    for key, model in [("invalid", Missing()), ("retry", MapClient())]:
        receipt = data(
            client.post(
                path + "/resume", json=dict(expected_version=run["version"], idempotency_key=key)
            )
        )
        result = analyze(
            state.engine,
            state.settings,
            run["synthesis_run_id"],
            client=model,
            job=claim_job(state.engine, receipt["job_id"]),
        )
        finish_migration(client, result)
        run = data(client.get(path))
        if key == "invalid":
            assert (
                run["phase"] == "blocked"
                and not run["proposal_id"]
                and run["coverage"]["verified"] == 6
            )
    assert run["phase"] == "merged" and run["coverage"]["routed_statements"] == 7, run
    item = data(client.get(REVIEW + "/items/" + run["proposal_id"]))
    (section,) = item["impact_summary"]["topic_evidence"]
    assert len(section["source_evidence_refs"]) == 7
    with warehouse[2]() as db:
        assert db.scalars(select(DistillationProposal)).one().proposal_id == run["proposal_id"]


def test_reference_needs_uniquely_published_topic(warehouse, sources):
    from test_native_knowledge_topics import bind, commit, propose, topic

    client = warehouse[0]
    prepare(warehouse)
    span = upload(client, "索引", [("ADP 流程", "reference", "详见 ADP 流程。")])
    origin = {k: span[k] for k in ("doc_id", "version_id")}
    commit(client, propose(client, [topic()], bind([dict(**origin, start_line=2, end_line=2)])))
    build_release(client)
    for key in ("reference", "reference-repeat"):
        (run,) = migrate(client, key)
        assert run["coverage"]["destinations"] == {"reference": 1} and not run["proposal_id"], run


def test_missing_negation_blocks_before_extraction(warehouse, sources):
    client = warehouse[0]
    fake = client.app.state.zone_a_migration_client
    verify = fake.verify_structured_candidates

    def omit(**kwargs):
        result = verify(**kwargs)
        result["verified_mentions"][0]["summary_claim"] = "退款计入订单金额"
        return result

    fake.verify_structured_candidates = omit
    from test_document_snapshots import stage

    task = stage(client, "退款不计入订单金额。", "proj_dw")
    assert task["status"] == "verify_warning"
    detail = data(client.get(f"{ZONE}/documents/{task['doc_id']}"))
    assert "MISSING_QUALIFIER" in {d["code"] for d in detail["verification_diffs"]}


def test_edited_draft_cannot_drop_verified_exception(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    upload(client, "结算", [("订单", "definition", "订单按原价结算，退款排除。")])
    build_release(client)
    (run,) = migrate(client, "exception")
    path = REVIEW + "/items/" + run["proposal_id"]
    proposal = data(client.get(path))
    (file,) = proposal["files"]
    doc = file["structured_doc"]
    change = dict(file_path=file["file_path"], operation="create", structured_doc=doc)
    for revision, exceptions in enumerate(([], ["退款计入"]), start=1):
        doc["annotations"]["semantica"]["rules"][0]["exceptions"] = exceptions
        body = dict(expected_revision=revision, files=[change])
        edited = data(client.patch(path + "/draft", json=body))
        assert edited["current_revision"] == revision + 1
        response = decide(client, edited)
        assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_UNRESOLVED"
        assert not data(client.get(path))["decisions"]


def test_pending_chain_keeps_direct_dependencies_out_of_model(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    upload(
        client,
        "利润字典",
        [
            ("订单", "definition", "订单指已出票订单。"),
            ("利润", "formula", "利润=订单收入-成本。"),
            ("利润率", "formula", "利润率=利润/订单收入。"),
            ("利润率同比", "formula", "利润率同比=利润率/去年同期，按订单统计。"),
        ],
    )
    build_release(client)
    runs = migrate(client, "chain")
    assert all(r["phase"] == "merged" for r in runs), runs
    item = data(client.get(REVIEW + "/items/" + runs[0]["proposal_id"]))
    (file,) = item["files"]
    assert file["layer"] == "ontology"
    pending = {
        m["display_name"]: m
        for m in file["structured_doc"]["annotations"]["semantica"]["pending_metrics"]
    }
    chain = ("利润", "利润率", "利润率同比")
    assert set(pending) == set(chain)
    for i, metric in enumerate(chain):
        expected = [pending[chain[i - 1]]["ref"]] if i else []
        assert pending[metric]["depends_on_metrics"] == expected


def combined(warehouse):
    client = warehouse[0]
    prepare(warehouse)
    upload(
        client,
        "流程",
        [("流程", "process", "出票后按订单结算。"), ("大盘", "scenario", "大盘查看 GMV。")],
    )
    upload(
        client,
        "指标",
        [("GMV", "formula", "GMV=订单成交金额。"), ("利润率", "formula", "利润率=订单利润/GMV。")],
    )
    upload(
        client,
        "结算",
        [("订单", "definition", "订单指出票订单。"), ("票价", "definition", "票价是订单金额。")],
    )
    build_release(client)
    runs = migrate(client, "combined")
    assert all(r["phase"] == "merged" for r in runs), runs
    path = REVIEW + "/items/" + runs[0]["proposal_id"]
    return client, runs, path, data(client.get(path))


@pytest.mark.parametrize(
    "change", ["concept_refs", "scope", "depends_on_metrics", "unit", "members", "topic_source"]
)
def test_approval_checks_original_semantics_and_source(warehouse, sources, change):
    client, _, path, item = combined(warehouse)
    files = [{k: f[k] for k in ("file_path", "operation", "yaml_content")} for f in item["files"]]
    ontology = next(f for f in files if f["file_path"].endswith(".yaml"))
    import yaml

    doc = yaml.safe_load(ontology.pop("yaml_content"))
    ontology["structured_doc"] = doc
    root = doc["annotations"]["semantica"]
    metrics = {m["display_name"]: m for m in root["pending_metrics"]}
    payload = dict(expected_revision=1, files=files)
    if change == "concept_refs":
        root["rules"][0][change] = list(root["rules"][1][change])
    elif change == "scope":
        root["rules"][0][change] = "所有渠道"
    elif change == "depends_on_metrics":
        assert metrics["利润率"][change] == [metrics["GMV"]["ref"]]
        metrics["利润率"][change] = []
    elif change == "unit":
        metrics["GMV"][change] = "万元"
    elif change == "members":
        root["scenarios"][0]["metric_groups"][0]["metrics"] = [metrics["利润率"]["ref"]]
    else:
        rows = item["impact_summary"]["topic_evidence"]
        binding = {k: rows[0][k] for k in ("knowledge_ref", "section_anchor", "content_sha256")}
        first = rows[0]["source_evidence_refs"][0]
        other = next(r for r in item["evidence_items"] if r["doc_id"] != first["doc_id"])
        binding["source_evidence_refs"] = [
            {k: other[k] for k in ("doc_id", "version_id", "start_line", "end_line")}
        ]
        payload = dict(expected_revision=1, topic_bindings=[binding])
    edited = data(client.patch(path + "/draft", json=payload))
    response = decide(client, edited)
    assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_UNRESOLVED", (
        response.text[:300]
    )
    assert not data(client.get(path))["decisions"]


def reanalyze(client, run, path):
    receipt = data(
        client.post(
            REVIEW + "/synthesis-runs/" + run["synthesis_run_id"] + "/reanalyze",
            json=dict(expected_version=run["version"], idempotency_key="again"),
        )
    )
    state = client.app.state
    result = analyze(
        state.engine,
        state.settings,
        receipt["synthesis_run_id"],
        client=MapClient(),
        job=claim_job(state.engine, receipt["job_id"]),
    )
    assert result.phase == "merged", result.blocker
    preview = data(client.get(path + "/re-reason"))
    assert preview and preview["draft"]["files"]
    return data(
        client.patch(
            path + "/draft",
            json=dict(expected_revision=run["revision"], preview_id=preview["preview_id"]),
        )
    )


@pytest.mark.parametrize("target", ["大盘", "流程"])
def test_single_target_reanalysis_preserves_other_targets(warehouse, sources, target):
    client, runs, path, item = combined(warehouse)
    updated = reanalyze(client, next(r for r in runs if r["target"] == target), path)
    assert updated["manifest_sha256"] == item["manifest_sha256"]
    assert sorted(e["evidence_id"] for e in updated["evidence_items"]) == sorted(
        e["evidence_id"] for e in item["evidence_items"]
    )
    assert len(updated["impact_summary"]["topic_evidence"]) == len(
        item["impact_summary"]["topic_evidence"]
    )
    assert not updated["synthesis_blocked"]
    data(decide(client, updated))


def test_old_merged_run_requires_reanalysis_before_approval(warehouse, sources):
    from semantica_agent.modules.distillation.evidence_ledger import Evidence

    client = warehouse[0]
    prepare(warehouse)
    upload(client, "订单", [("订单", "definition", "订单指出票订单。")])
    build_release(client)
    (run,) = migrate(client, "old")
    path = REVIEW + "/items/" + run["proposal_id"]
    query = select(Evidence).filter_by(run_id=run["synthesis_run_id"])
    with warehouse[2]() as db:
        links = db.scalar(query).rules
    keys = {key for link in links for key in link}
    assert {"destination", "target_ref"} <= keys
    legacy = {"fingerprint", "mention_ids", "rule", "status", "reason"}
    for keep in (keys - {"destination"}, keys - {"target_ref"}, legacy):
        with warehouse[2].begin() as db:
            db.scalar(query).rules = [
                {k: v for k, v in link.items() if k in keep} for link in links
            ]
        old = data(client.get(REVIEW + "/synthesis-runs/" + run["synthesis_run_id"]))
        assert old["coverage"]["blocked"] and "重新分析" in (old["blocker"] or "")
        assert old["coverage"]["recovery"] == old["blocker"]
        denied = decide(client, data(client.get(path)))
        assert denied.status_code == 409 and "重新分析" in denied.json()["message"]
        assert denied.json()["code"] == "SYNTHESIS_REANALYSIS_REQUIRED"
    data(decide(client, reanalyze(client, old, path)))


def test_reviews_require_all_grants_and_migration_ownership(warehouse, sources):
    from test_native_adp import create_project, member
    from test_native_knowledge_topics import propose, topic

    from semantica_agent.modules.iam.models import IamRole

    client, _, _, item = combined(warehouse)
    url = REVIEW + "/synthesis-reviews/" + item["proposal_id"] + "?expected_revision=1"
    response = client.get(url)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    headers = member(warehouse, "reviewer", "ask:chat")
    required = {"distill:manage", "knowledge:assets", "ask:chat"}
    for perm in [None, *sorted(required)]:
        with warehouse[2].begin() as db:
            db.get(IamRole, "reviewer").permissions_json = json.dumps(sorted(required - {perm}))
        response = client.get(url, headers=headers)
        assert response.status_code == (403 if perm else 200), response.text[:200]
        if perm:
            assert not response.json()["data"]
    create_project(client, "proj_other", "knowledge_only")
    manual = propose(client, [topic()])
    for other in [
        url.replace("proj_dw", "proj_other"),
        url.replace(item["proposal_id"], manual["proposal_id"]),
    ]:
        response = client.get(other)
        assert response.status_code in (404, 409) and not response.json()["data"]


@pytest.mark.parametrize("assigned", [False, True])
def test_formula_nested_equality_preserves_operands_and_existing_metric_identity(assigned):
    from types import SimpleNamespace

    from test_semantic_extract import CASE_SQL, TARGET, formula_batch

    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.native_plan import NativePlan
    from semantica_agent.modules.distillation.statement_identity import same_metric

    formula = f"{TARGET} = {CASE_SQL}" if assigned else CASE_SQL
    _, answer = formula_batch(formula)
    rule = Rule(**answer["formulas_and_grains"][0]["rule"])
    plan = NativePlan({}, [], True)
    metrics = {
        name: name for name in (TARGET, "amount", "g1", "sum", "status", "amount_cny", "group_code")
    }
    assert plan.dependencies(rule, metrics) == ["amount_cny", "group_code", "status"]
    asset = SimpleNamespace(
        dataset="sales",
        payload=dict(unit=rule.unit, description=formula + "\nscope", expression={"sql": CASE_SQL}),
    )
    assert same_metric(rule, asset, "scope", {})
    asset.payload["expression"]["sql"] = CASE_SQL.replace("'G1'", "'G3'")
    assert not same_metric(rule, asset, "scope", {})


@pytest.mark.parametrize(
    "sql", ["SUM(amount_cny)", "SUM(CASE WHEN group_code = 'G1' THEN amount_cny ELSE 0 END)"]
)
def test_formula_unbound_physical_sql_without_spans_requires_review(sql):
    from test_semantic_extract import TARGET, formula_batch

    from semantica_agent.modules.distillation.native_plan import Claim, NativePlan

    source, answer = formula_batch(sql)
    rules, issues = validate_extract(TARGET, [source], answer)
    assert not issues
    claim = Claim(rules[source["id"]][0])
    plan = NativePlan({}, [claim], True)
    assert not plan.build() and plan.review_blockers[0]["code"] == "EVIDENCE_MISSING"
    assert not plan.unassigned and not plan.docs and claim.destination == "review_blocker"


@pytest.mark.parametrize("peer", ["g1", "amount", "status"])
def test_sql_literals_and_columns_do_not_reference_business_periods(peer):
    from types import SimpleNamespace

    from test_semantic_extract import CASE_SQL, TARGET, formula_batch

    from semantica_agent.modules.distillation.native_plan import Claim, NativePlan

    source, answer = formula_batch(CASE_SQL)
    rules, issues = validate_extract(TARGET, [source], answer)
    assert not issues
    rule = rules[source["id"]][0]
    current = Claim(
        rule.model_copy(update=dict(target="Current", object="Current")),
        [SimpleNamespace(anchor=source["anchor"])],
    )
    earlier = Claim(
        rule.model_copy(
            update=dict(
                target=peer,
                object=peer,
                effective_from=None,
                effective_to="2024-12-31",
                assertion=f"{peer}=销售额",
                formula=f"{peer}=销售额",
            )
        )
    )
    plan = NativePlan({}, [current, earlier], True)
    assert plan.build() and not plan.review_blockers
    assert current.destination == earlier.destination == "pending_metrics"
    assert not plan.assets[current.ref].payload["depends_on_metrics"]


@pytest.mark.parametrize("column", ["pay_amount", "unbound_total"])
def test_missing_sql_field_stays_pending_without_fake_dataset(warehouse, sources, column):
    from native_adp_helpers import commit_adp, native_files

    client = warehouse[0]
    prepare(warehouse)
    upload(client, "实收", [("实收", "formula", f"实收=SUM({column})，按订单统计。")])
    commit_adp(client, native_files()[:1])
    build_release(client)
    (run,) = migrate(client, "sql")
    assert run["phase"] == "merged" and run["coverage"]["destinations"] == {"pending_metrics": 1}
    item = data(client.get(REVIEW + "/items/" + run["proposal_id"]))
    (ontology,) = item["files"]
    assert ontology["layer"] == "ontology"
    (pending,) = ontology["structured_doc"]["annotations"]["semantica"]["pending_metrics"]
    assert pending["pending_reason"] and not pending.get("knowledge_refs")
    assert "见关联专题" not in pending["business_formula"]
    assert column not in pending["business_formula"]
    assert not item["impact_summary"].get("topic_evidence")


def test_effective_periods_coexist_and_overlapping_variants_keep_both_sides():
    import yaml
    from native_adp_helpers import ONTOLOGY, native_files

    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.native_plan import Claim, NativePlan

    docs = {ONTOLOGY: yaml.safe_load(native_files()[0]["yaml_content"])}

    def formula(start, end, basis):
        text = f"GMV=订单{basis}"
        return Claim(
            Rule(
                target="GMV",
                business_domain="机票",
                object="订单",
                applicable_scope="订单",
                effective_from=start,
                effective_to=end,
                statement_type="formula",
                assertion=text,
                formula=text,
                unit="元",
                precision="0.01",
                grain="订单",
                conditions=[],
                exceptions=[],
            )
        )

    a = formula(None, "2025-01-31", "含税金额")
    b = formula("2025-02-01", None, "净额")
    plan = NativePlan(docs, [a, b], True)
    (change,) = plan.build()
    entries = change.structured_doc["annotations"]["semantica"]["pending_metrics"]
    assert len(entries) == 2 and a.ref != b.ref
    again = NativePlan(plan.docs, [Claim(a.statement), Claim(b.statement)], True)
    assert not again.build() and all(c.destination == "reuse" for c in again.claims)
    c = formula("2025-01-31", None, "净额")
    conflict = NativePlan(docs, [a, c], True)
    assert not conflict.build()
    identical = Claim(a.statement.model_copy(update={"effective_to": "2025-02-10"}))
    matching = NativePlan(docs, [Claim(a.statement), identical], True)
    assert matching.build() and all(x.destination == "pending_metrics" for x in matching.claims)
    assert a.destination == c.destination == "conflict"
    assert (
        a.other[0]["definition"] == c.statement.assertion
        and c.other[0]["definition"] == a.statement.assertion
    )


@pytest.mark.parametrize("suffix", ("manual", "retained_v2"))
def test_manual_metric_with_uncompiled_precision_blocks_scenario_but_reuses_rule(
    warehouse, sources, suffix
):
    import yaml
    from native_adp_helpers import MODEL, ONTOLOGY, commit_adp, native_files

    client = warehouse[0]
    prepare(warehouse)
    docs = {f["file_path"]: yaml.safe_load(f["yaml_content"]) for f in native_files()}
    ds = docs[MODEL]["datasets"][0]
    ds["metrics"][0]["nonportable_extensions"][0]["data"]["unit"] = "元"
    ds["metrics"][0]["description"] = "对订单实付金额求和，精度0.01。"
    docs[ONTOLOGY]["annotations"] = dict(
        semantica=dict(
            schema_version=1,
            rules=[
                dict(
                    ref=f"rule:air__{suffix}",
                    display_name="订单编号",
                    scope="订单",
                    description="订单编号用于识别订单。",
                    concept_refs=["concept:air__order_code"],
                )
            ],
            scenarios=[
                dict(
                    ref=f"scenario:air__{suffix}",
                    display_name="大盘",
                    description="大盘查看 GMV。",
                    metric_groups=[dict(name="收入", metrics=["metric:air__gmv"])],
                )
            ],
        )
    )
    upload(
        client,
        "说明",
        [
            (
                "GMV",
                "formula",
                "GMV=SUM(pay_amount)，单位元，精度0.01，粒度order_code，按订单统计。",
            ),
            ("大盘", "scenario", "大盘查看 GMV。"),
            ("订单编号", "definition", "订单编号用于识别订单。"),
        ],
    )
    commit_adp(
        client, [dict(file_path=p, structured_doc=d, operation="create") for p, d in docs.items()]
    )
    build_release(client)
    runs = migrate(client, "manual")
    by_target = {r["target"]: r for r in runs}
    assert by_target["GMV"]["blocker_code"] == "METRIC_CONFLICT"
    assert by_target["GMV"]["review_kind"] == "conflict"
    assert by_target["大盘"]["blocker_kind"] == "dependency"
    assert by_target["大盘"]["review_kind"] == "evidence"
    assert by_target["订单编号"]["review_kind"] is None
    from semantica_agent.modules.distillation.evidence_ledger import Run
    from semantica_agent.modules.distillation.synthesis_review import pending_migration_review

    with warehouse[2]() as db:
        assert set(db.scalars(select(Run.target).where(pending_migration_review()))) == {
            "GMV",
            "大盘",
        }
    assert not any(r["proposal_id"] for r in runs)
    reused = by_target["订单编号"]
    assert reused["coverage"]["destinations"] == {"reuse": 1}
    evidence = data(
        client.get(REVIEW + "/synthesis-runs/" + reused["synthesis_run_id"] + "/evidence")
    )
    assert {link["target_ref"] for row in evidence["items"] for link in row["rules"]} == {
        f"rule:air__{suffix}"
    }


def test_review_round2_guards_statements_identity_and_non_overlapping_concept_rules():
    from copy import deepcopy

    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
    from semantica_agent.modules.distillation.statement_identity import asset_identity, same_metric
    from semantica_agent.modules.documents.statements import restricted, statement_key
    from semantica_agent.modules.semantics.mapping_types import build_assets

    # B1: qualifiers reject "下周起按月结算" and "Refunds cannot be settled"
    assert restricted("下周起按月结算。")
    assert restricted("Refunds cannot be settled.")

    # B2: statement_key distinguishes same-anchor same-summary with different scope/effective window
    base = dict(
        section_id="sec_1",
        start_line=2,
        end_line=2,
        normalized_term="订单",
        summary_claim="订单按原价结算。",
    )
    assert statement_key({**base, "applicable_scope": "国内"}) != statement_key(
        {**base, "applicable_scope": "海外"}
    )
    assert statement_key({**base, "effective_from": "2025-01-01"}) != statement_key(
        {**base, "effective_from": "2026-01-01"}
    )

    # B3: asset_identity detects scenario metric_groups edits and formal metric semantic edits
    docs = {
        "ontology/air.ontology.yaml": dict(
            version="0.3.0.dev0",
            name="air",
            description="航旅",
            ontology=[
                dict(
                    concept="Order",
                    type="ValueType",
                    extends=["String"],
                    description="订单按原价结算",
                    annotations=dict(
                        semantica=dict(
                            schema_version=1, ref="concept:air__order", display_name="订单"
                        )
                    ),
                )
            ],
            annotations=dict(
                semantica=dict(
                    schema_version=1,
                    rules=[
                        dict(
                            ref="rule:air__order_2025",
                            display_name="订单",
                            scope="订单",
                            description="2025年订单按原价结算",
                            concept_refs=["concept:air__order"],
                            effective_from="2025-01-01",
                            effective_to="2025-12-31",
                        )
                    ],
                    scenarios=[
                        dict(
                            ref="scenario:air__board",
                            display_name="大盘",
                            description="大盘",
                            metric_groups=[dict(name="核心", metrics=["metric:air__gmv"])],
                        )
                    ],
                )
            ),
        ),
        "semantic_models/air.semantic_model.yaml": dict(
            version="0.3.0.dev0",
            name="air_model",
            datasets=[
                dict(
                    name="orders",
                    source="dw.orders",
                    fields=[
                        dict(
                            name="pay_amount",
                            type="DOUBLE",
                            expression=dict(sql="pay_amount"),
                        )
                    ],
                    nonportable_extensions=[
                        dict(
                            vendor_name="SEMANTICA", data=dict(schema_version=1, grain=["order_id"])
                        )
                    ],
                    metrics=[
                        dict(
                            name="gmv",
                            display_name="GMV",
                            description="对订单实付金额求和，精度0.01",
                            expression=dict(sql="SUM(pay_amount)"),
                            nonportable_extensions=[
                                dict(
                                    vendor_name="SEMANTICA",
                                    data=dict(
                                        schema_version=1,
                                        ref="metric:air__gmv",
                                        unit="元",
                                        supported_dimensions=["biz_date"],
                                    ),
                                )
                            ],
                        )
                    ],
                )
            ],
        ),
    }
    assets_a = build_assets(docs, include_yaml=False)
    docs_edited = deepcopy(docs)
    docs_edited["ontology/air.ontology.yaml"]["annotations"]["semantica"]["scenarios"][0][
        "metric_groups"
    ] = [dict(name="改名分组", metrics=["metric:air__gmv"])]
    docs_edited["semantic_models/air.semantic_model.yaml"]["datasets"][0]["metrics"][0][
        "nonportable_extensions"
    ][0]["data"]["supported_dimensions"] = ["channel"]
    assets_b = build_assets(docs_edited, include_yaml=False)
    assert asset_identity(assets_a["scenario:air__board"]) != asset_identity(
        assets_b["scenario:air__board"]
    )
    assert asset_identity(assets_a["metric:air__gmv"]) != asset_identity(
        assets_b["metric:air__gmv"]
    )

    # B5a: manual formal metric with precision mismatch does NOT reuse
    r_bad_prec = Rule(
        target="GMV",
        business_domain="航旅",
        object="订单",
        applicable_scope="订单",
        effective_from=None,
        effective_to=None,
        assertion="GMV=SUM(pay_amount)，按订单统计。",
        statement_type="formula",
        formula="GMV=SUM(pay_amount)",
        unit="元",
        precision="1",
        grain="order_id",
        conditions=[],
        exceptions=[],
    )
    assert not same_metric(r_bad_prec, assets_a["metric:air__gmv"], "scope", assets_a)

    # B5b: non-overlapping time-windowed definition on existing concept+rule adds new rule cleanly
    r_2026 = Rule(
        target="订单",
        business_domain="航旅",
        object="订单",
        applicable_scope="订单",
        assertion="2026年订单按净额结算",
        statement_type="definition",
        formula=None,
        unit="不适用",
        precision="不适用",
        grain="不适用",
        conditions=[],
        exceptions=[],
        effective_from="2026-01-01",
        effective_to="2026-12-31",
    )
    claim = Claim(statement=r_2026)
    plan = NativePlan(docs, [claim], warehouse=True)
    changes = plan.build()
    assert claim.destination == "rule" and changes


def test_preserves_qualifiers_exempts_only_exact_structured_table_subject_cell():
    from semantica_agent.modules.documents.statements import preserves_qualifiers

    row = "| 有效净利 | `app.demo_metrics` | `biz_date` | 已定义渠道来源；其他维度未确认完整支持 |"
    claim = (
        "数据源为 app.demo_metrics，业务时间为 biz_date，已定义渠道来源；其他维度未确认完整支持。"
    )
    assert not preserves_qualifiers(row, claim)
    assert preserves_qualifiers(row, claim, term="有效净利")
    assert preserves_qualifiers(row.replace("有效净利", "**有效净利**"), claim, term="有效净利")
    # Remaining-cell qualifiers remain strictly enforced.
    assert not preserves_qualifiers(
        row, "数据源为 app.demo_metrics，业务时间为 biz_date，已定义渠道来源。", term="有效净利"
    )
    # Repeated qualifier in a later cell is still enforced even when stripped from cell 0.
    assert not preserves_qualifiers("| 有效净利 | 需在有效期内统计 |", "按期统计", term="有效净利")
    # Predicates, thresholds, sentence punctuation, partial matches, and prose stay enforced.
    assert not preserves_qualifiers(
        "| 有效状态 != 'void' | 正式订单 |", "正式订单", term="有效状态 != 'void'"
    )
    assert not preserves_qualifiers("| >= 90% 订单 | 固定范围 |", "固定范围", term=">= 90% 订单")
    assert not preserves_qualifiers("| 有效 | 启用状态 |", "启用状态", term="有效")
    assert not preserves_qualifiers("| 有效期内 | 统计范围 |", "统计范围", term="有效期内")
    assert not preserves_qualifiers("| 不含测试单 | 正式订单 |", "正式订单", term="不含测试单")
    assert not preserves_qualifiers(
        "| 有效净利，不含测试单 | 统计范围 |", "统计范围", term="有效净利，不含测试单"
    )
    assert not preserves_qualifiers(row, claim, term="有效")
    assert not preserves_qualifiers("有效净利统计范围未确认。", "统计范围未确认。", term="有效净利")

    # End-to-end Stage 1 audit: structured mention passes; narrative/skip mention does not.
    table = f"| 指标 | 数据源 | 业务时间 | 筛选能力 |\n| --- | --- | --- | --- |\n{row}"
    structured = dict(
        statement(claim, "definition"),
        normalized_term="有效净利",
        mention_role="primary_def",
        start_line=3,
        end_line=3,
    )
    assert not audit_statements(table, [structured], [structured])["verification_diffs"]
    skipped = dict(
        statement(claim, "skip", "SKIP_DISTILL"),
        normalized_term="有效净利",
        mention_role="note",
        start_line=3,
        end_line=3,
    )
    assert "MISSING_QUALIFIER" in {
        d["code"] for d in audit_statements(table, [skipped], [skipped])["verification_diffs"]
    }


def test_untruncated_navigation_preview_and_pending_filter_guards():
    from semantica_agent.modules.documents import notices
    from semantica_agent.modules.documents.migrator import audit_dual_model_outputs

    doc_lines = [
        {"line_no": 1, "section_id": "sec_1", "text": "# 指标：测试利润"},
        {"line_no": 2, "section_id": "sec_2", "text": "## 变体对比（消歧用，一次读全）"},
        {
            "line_no": 3,
            "section_id": "sec_2",
            "text": "| 变体 | 指纹 | 聚合 | 表达式 | WHERE(业务) | 可拆维度 | 查询次数 |",
        },
        {"line_no": 4, "section_id": "sec_2", "text": "|---|---|---|---|---|---|---|"},
        {
            "line_no": 5,
            "section_id": "sec_2",
            "text": (
                "| [variant_001](variant_001.md) | fp_12345678 | `sum` | "
                "SUM(col_a) | — | dim_a | 4 |"
            ),
        },
    ]
    sections = [
        {
            "section_id": "sec_1",
            "title": "指标：测试利润",
            "level": 1,
            "start_line": 1,
            "end_line": 1,
        },
        {
            "section_id": "sec_2",
            "title": "变体对比（消歧用，一次读全）",
            "level": 2,
            "start_line": 2,
            "end_line": 5,
        },
    ]
    notes = [
        {
            "code": "NAVIGATION_PREVIEW",
            "start_line": 5,
            "end_line": 5,
            "target_path": "variant_001.md",
            "extension_line": None,
            "message": "已定位详情文档 variant_001.md。",
        }
    ]
    verbatim_row = doc_lines[4]["text"]
    mention = {
        "normalized_term": "测试利润",
        "triage_category": "SKIP_DISTILL",
        "mention_role": "note",
        "statement_type": "skip",
        "summary_claim": verbatim_row,
        "section_id": "sec_2",
        "start_line": 5,
        "end_line": 5,
        "business_domain": "测试域",
        "applicable_scope": "测试范围",
        "effective_from": None,
        "effective_to": None,
    }
    verification = {
        "status": "ok",
        "verified_mentions": [mention],
        "verification_diffs": [
            {"code": "MODEL_REVIEW", "start_line": 5, "end_line": 5, "message": "预览行待核对"}
        ],
        "pending_verification_items": [
            {"start_line": 5, "end_line": 5, "reason": "导航预览待查详情"}
        ],
    }
    notices.guard(verification, notes, lines=doc_lines)
    assert [d["code"] for d in verification["verification_diffs"]] == ["MODEL_REVIEW"]

    def audit_preview(payload):
        return audit_dual_model_outputs(
            project_id="proj_test",
            project_type="warehouse",
            doc_id="doc_1",
            version_id="ver_1",
            content_sha256="a" * 64,
            parser_version="zone_a_parser_v2",
            normalized_text="\n".join(row["text"] for row in doc_lines),
            lines=doc_lines,
            sections=sections,
            parser_warnings=[],
            generated_payload={
                "candidates": [],
                "mentions": [mention],
                "pending_verification_items": [],
            },
            verification_payload=payload,
            review_notices=notes,
        )

    audited = audit_preview(verification)
    assert audited["final_status"] == "verify_warning"
    assert audited["verification_diffs"] == verification["verification_diffs"]
    assert audited["pending_verification_items"] == verification["pending_verification_items"]

    paraphrased = dict(mention, summary_claim="variant_001 求和 col_a")
    bad_ver = {
        "status": "ok",
        "verified_mentions": [paraphrased],
        "verification_diffs": [],
        "pending_verification_items": [],
    }
    notices.guard(bad_ver, notes, lines=doc_lines)
    assert any(d["code"] == "RESTRICTED_STATEMENT" for d in bad_ver["verification_diffs"])

    multi_line_pending = {
        "status": "ok",
        "verified_mentions": [mention],
        "verification_diffs": [],
        "pending_verification_items": [
            {"start_line": 4, "end_line": 5, "reason": "跨行待核对项必须保留"}
        ],
    }
    kept = audit_preview(multi_line_pending)
    assert len(kept["pending_verification_items"]) == 1

    server_diff = {
        "status": "ok",
        "verified_mentions": [mention],
        "verification_diffs": [
            {
                "code": "RESTRICTED_STATEMENT",
                "start_line": 5,
                "end_line": 5,
                "message": "导航行含有限定陈述",
            }
        ],
        "pending_verification_items": [],
    }
    kept_diff = audit_preview(server_diff)
    assert any(d["code"] == "RESTRICTED_STATEMENT" for d in kept_diff["verification_diffs"])

    obs_lines = [
        {"line_no": 1, "section_id": "sec_1", "text": "| 字段 | 值组合 | 出现次数 | 占比 |"},
        {"line_no": 2, "section_id": "sec_1", "text": "|---|---|---|---|"},
        {
            "line_no": 3,
            "section_id": "sec_1",
            "text": "| status | status NOT IN ('A', 'B') | 12 | 50% |",
        },
    ]
    obs_sections = [
        {"section_id": "sec_1", "title": "筛选值分布", "level": 2, "start_line": 1, "end_line": 3}
    ]
    obs_paraphrase = {
        "normalized_term": "筛选值分布",
        "triage_category": "SKIP_DISTILL",
        "mention_role": "note",
        "statement_type": "skip",
        "summary_claim": "观测样本",
        "section_id": "sec_1",
        "start_line": 3,
        "end_line": 3,
        "business_domain": "测试域",
        "applicable_scope": "测试范围",
        "effective_from": None,
        "effective_to": None,
    }
    obs_audit = audit_dual_model_outputs(
        project_id="proj_test",
        project_type="warehouse",
        doc_id="doc_2",
        version_id="ver_1",
        content_sha256="b" * 64,
        parser_version="zone_a_parser_v2",
        normalized_text="\n".join(row["text"] for row in obs_lines),
        lines=obs_lines,
        sections=obs_sections,
        parser_warnings=[],
        generated_payload={
            "candidates": [],
            "mentions": [obs_paraphrase],
            "pending_verification_items": [],
        },
        verification_payload={
            "status": "ok",
            "verified_mentions": [obs_paraphrase],
            "verification_diffs": [],
            "pending_verification_items": [],
        },
    )
    assert obs_audit["final_status"] == "verify_warning"
    assert any(d["code"] == "MISSING_QUALIFIER" for d in obs_audit["verification_diffs"])


def test_overview_boilerplate_and_table_source_line_predicates():
    from semantica_agent.modules.documents.review import is_clean_overview_boilerplate
    from semantica_agent.modules.documents.statements import is_clean_table_source_line

    clean_block = [
        {"text": "## 变体对比（消歧用，一次读全）"},
        {"text": "| 变体 | 指纹 | 聚合 | 表达式 | WHERE(业务) | 可拆维度 | 查询次数 |"},
        {"text": "|---|---|---|---|---|---|---|"},
    ]
    assert is_clean_overview_boilerplate(clean_block, "\n".join(row["text"] for row in clean_block))
    tips_block = [
        {"text": "## 消歧提示"},
        {"text": "- 同一业务指标多个口径变体，编排器按「看板名 → 维度 → 频率 → 反问」降级消歧"},
        {"text": "- 选定变体后读对应 `variant_NNN.md` 拿字段映射 / 过滤条件 / 聚合方式"},
    ]
    assert is_clean_overview_boilerplate(tips_block, "\n".join(row["text"] for row in tips_block))
    assert is_clean_overview_boilerplate(
        [tips_block[1]],
        "同一业务指标多个口径变体，编排器按「看板名 → 维度 → 频率 → 反问」降级消歧",
    )
    assert is_clean_overview_boilerplate(
        [{"text": "同一业务指标多个口径变体，编排器按「看板名 → 维度 → 频率 → 反问」降级消歧"}],
        "同一业务指标多个口径变体，编排器按「看板名 → 维度 → 频率 → 反问」降级消歧",
    )
    assert not is_clean_overview_boilerplate([{"text": "## 变体对比"}], "## 变体对比")
    assert not is_clean_overview_boilerplate(
        [{"text": "|---|---|---|---|---|---|---|"}], "|---|---|---|---|---|---|---|"
    )

    from semantica_agent.modules.documents import references
    from semantica_agent.modules.documents.statements import observed_distribution_for_span

    preview_row = (
        "| [variant_001](variant_001.md) | fp_12345678 | `sum` | SUM(col_a) | "
        "CASE WHEN grp IN ('G1', 'G2... | dim_a | 10 |"
    )
    target_with_dup_trunc = (
        "## WHERE 过滤条件\n"
        "| CASE WHEN grp IN ('G1', 'G2', 'G3') THEN 1 END | 筛选 |\n"
        "## 筛选值分布\n"
        "| grp | CASE WHEN grp IN ('G1', 'G2... | 10 | 50% |\n"
    )
    assert references._extension(preview_row, target_with_dup_trunc) == {"extension_line": 2}
    target_ambiguous = (
        "| CASE WHEN grp IN ('G1', 'G2', 'G3') THEN 1 END | A |\n"
        "| CASE WHEN grp IN ('G1', 'G2', 'G4') THEN 1 END | B |\n"
    )
    assert references._extension(preview_row, target_ambiguous) == {}

    obs_doc = [
        {"line_no": 1, "text": "| 字段 | 值组合 | 出现次数 | 占比 |"},
        {"line_no": 2, "text": "|---|---|---|---|"},
        {"line_no": 3, "text": "| grp | grp = 'G1' | 5 | 50% |"},
    ]
    assert observed_distribution_for_span(obs_doc, 1, 1)[0]
    assert not is_clean_overview_boilerplate([{"text": "# 指标：仅限国内"}], "# 指标：仅限国内")
    assert not is_clean_overview_boilerplate(
        [{"text": "| 变体 | 指纹 | 聚合 | 表达式 | WHERE(业务) | 可拆维度 |"}],
        "| 变体 | 指纹 | 聚合 | 表达式 | WHERE(业务) | 可拆维度 |",
    )
    assert not is_clean_overview_boilerplate(
        [{"text": "- 同一业务指标多个口径变体，编排器仅限管理员消歧"}],
        "- 同一业务指标多个口径变体，编排器仅限管理员消歧",
    )

    assert is_clean_table_source_line("- `db.tbl_a`", "涉及表")
    assert is_clean_table_source_line("- catalog.schema.tbl_a", "## 涉及表")
    assert not is_clean_table_source_line("- `db.tbl_a`", "说明")
    assert not is_clean_table_source_line("- `db.tbl_a` 仅用于展示", "涉及表")
    assert not is_clean_table_source_line("- `db.*`", "涉及表")
    assert not is_clean_table_source_line("- `tbl_a`", "涉及表")
    assert not is_clean_table_source_line("- `a.b.c.d`", "涉及表")


def test_track1_extension_rejects_truncated_echo_and_keeps_full_continuation():
    from semantica_agent.modules.documents.references import _extension

    preview = "| [详情](detail.md) | `CASE WHEN col_a...` |"
    target = (
        "| CASE WHEN col_a = 1 THEN metric_a | 业务默认筛选 |\n"
        "| CASE WHEN col_a... | 794 | 100.0% |"
    )
    assert _extension(preview, target) == {"extension_line": 1}


def test_track1_extension_ignores_observed_distribution_mirror_and_rejects_cross_line_ambiguity():
    from semantica_agent.modules.documents.references import _extension

    preview = "| [详情](detail.md) | `CASE WHEN col_a...` |"
    with_dist_mirror = (
        "| 条件 | 说明 |\n"
        "|---|---|\n"
        "| CASE WHEN col_a = 1 THEN metric_a | 业务默认筛选 |\n\n"
        "| 字段 | 筛选值 | 查询次数 | 占比 |\n"
        "|---|---|---|---|\n"
        "| col_a | CASE WHEN col_a = 1 THEN metric_a | 794 | 100.0% |"
    )
    assert _extension(preview, with_dist_mirror) == {"extension_line": 3}
    ambiguous_two_lines = (
        "| CASE WHEN col_a = 1 THEN metric_a | 业务默认筛选 |\n"
        "| CASE WHEN col_a = 1 THEN metric_a | 业务筛选 |"
    )
    assert _extension(preview, ambiguous_two_lines) == {}


def test_track1_extension_fail_closed_for_same_line_and_conflicting_tails():
    from semantica_agent.modules.documents.references import _extension

    preview = "| [详情](detail.md) | `CASE WHEN col_a...` |"
    same_line = "| CASE WHEN col_a = 1 THEN metric_a CASE WHEN col_a = 1 THEN metric_a |"
    conflicting = (
        "| CASE WHEN col_a = 1 THEN metric_a | filter_a |\n"
        "| CASE WHEN col_a = 2 THEN metric_a | filter_b |"
    )
    assert _extension(preview, same_line) == {}
    assert _extension(preview, conflicting) == {}


def test_track1_source_note_and_overview_claim_prefixes_are_bounded():
    from semantica_agent.modules.documents.review import (
        is_clean_overview_boilerplate,
        is_source_note,
    )

    banner = "> 变体 1 个 | 来源看板: `board_a` | 生成: 2026-01-01 09:00"
    assert is_source_note([{"text": banner}], banner[2:])
    assert not is_source_note([{"text": banner}], banner.replace("board_a", "board_b"))
    assert not is_source_note([{"text": banner}], ">> " + banner[2:])
    rows = [{"text": "# 指标：销售额"}, {"text": ""}, {"text": banner}]
    claim = "指标：销售额\n\n" + banner[2:]
    assert is_clean_overview_boilerplate(rows, claim)
    assert not is_clean_overview_boilerplate(rows, "指标：销售额\n" + banner[2:])


def test_track1_metric_title_lexical_forms_are_narrow():
    from semantica_agent.modules.documents.review import _is_clean_metric_title

    accepted = ("非标收入", "非ABC指标", "有效订单额", "特殊指标", "销售额(暂)", "销售额（暂）")
    rejected = (
        "非会员订单",
        "有效期",
        "特殊情况除外",
        "销售额暂不可取数",
        "销售额仅限国内",
        "销售额退款不计入",
        "销售额（暂）仅限国内",
    )
    assert all(_is_clean_metric_title(title) for title in accepted)
    assert not any(_is_clean_metric_title(title) for title in rejected)


def test_track1_overview_classifier_rejects_unknown_title_restrictions():
    from semantica_agent.modules.documents.review import is_clean_overview_boilerplate

    for title in ("销售额仅限国内", "销售额退款不计入", "销售额（暂）仅限国内"):
        line = f"# 指标：{title}"
        assert not is_clean_overview_boilerplate([{"text": line}], line)


def test_track1_legacy_guard_preserves_route_and_clean_preview_bypass():
    from semantica_agent.modules.documents import notices
    from semantica_agent.modules.documents.statements import validate_statement_route

    lines = [
        {"line_no": 1, "text": "## 导航"},
        {"line_no": 2, "text": "| 变体 | 表达式 |"},
        {"line_no": 3, "text": "|---|---|"},
        {"line_no": 4, "text": "| [详情](detail.md) | SUM(metric_a) |"},
    ]
    notes = [{"code": "NAVIGATION_PREVIEW", "start_line": 4, "end_line": 4}]
    clean = {
        "start_line": 4,
        "end_line": 4,
        "summary_claim": lines[3]["text"],
        "triage_category": "SKIP_DISTILL",
        "mention_role": "note",
        "statement_type": "skip",
    }
    checked = {"verified_mentions": [clean], "verification_diffs": []}
    notices.guard(checked, notes, lines=lines, legacy=True)
    assert not checked["verification_diffs"]
    assert validate_statement_route(clean)[1]
    bad_route = dict(clean, triage_category="DEFINITIONAL")
    checked = {"verified_mentions": [bad_route], "verification_diffs": []}
    notices.guard(checked, notes, lines=lines, legacy=True)
    assert {item["code"] for item in checked["verification_diffs"]} == {"PREVIEW_AS_DEFINITION"}


def test_track1_historical_template_guidance_ignores_overview_hints():
    from semantica_agent.modules.documents.review import template_guidance

    rows = [
        {"line_no": 1, "text": "# 指标：销售额"},
        {"line_no": 2, "text": "> 变体 1 个 | 来源看板: `board_a` | 生成: 2026-01-01 09:00"},
    ]
    assert "概览标题行" not in template_guidance(rows, historical=True)
    assert "生成横幅行" not in template_guidance(rows, historical=True)

    from semantica_agent.modules.documents.statements import preserves_qualifiers

    assert preserves_qualifiers(
        "| country_pair IN ('NO-CN', 'IF-XX', 'PER-XX') | 业务筛选 |",
        "country_pair 业务筛选",
    )
    assert not preserves_qualifiers(
        "| country_pair NOT IN ('NO-CN', 'IF-XX') | 业务筛选 |",
        "country_pair IN ('NO-CN', 'IF-XX') 业务筛选",
    )
    assert not preserves_qualifiers(
        "| col_a IS NOT NULL | 必填 |",
        "col_a IS NULL 必填",
    )
    assert not preserves_qualifiers(
        "| country_pair IN ('NO-CN') | 仅限国内，不含退票 |",
        "country_pair 仅限国内",
    )
    assert not preserves_qualifiers(
        "| amount >= 100 | 2026-01-01 起生效 |",
        "amount >= 100",
    )
    assert not preserves_qualifiers(
        "| status = 'OK' | only active orders except refunds |",
        "status active orders",
    )


def _check_exact_skip(document, first, last, kind, header=None, notes=None):
    from semantica_agent.modules.distillation.evidence_identity import classify
    from semantica_agent.modules.documents import notices

    lines = [
        dict(text=line, line_no=n, section_id="sec_1")
        for n, line in enumerate(document.splitlines(), 1)
    ]
    text = "\n".join(document.splitlines()[first - 1 : last])
    item = dict(
        statement(text, "skip", "SKIP_DISTILL"),
        mention_role="note",
        start_line=first,
        end_line=last,
        applicable_scope="",
    )
    checked = dict(verified_mentions=[item], verification_diffs=[])
    notices.guard(checked, notes or [], lines)
    assert not checked["verification_diffs"]
    audit = audit_statements(document, [item], [item], review_notices=notes)
    assert audit["final_status"] == "migrating", audit["verification_diffs"]
    assert (
        classify(audit["verified_mentions"][0], text, source_kind=kind, table_header=header)[0]
        == "EXCLUDED"
    )
    assert (
        classify(
            dict(item, applicable_scope="仅限国内"), text, source_kind=kind, table_header=header
        )[0]
        == "PENDING"
    )
    source, answer = narrative(text, "skip")
    source.update(source_kind=kind, table_header=header)
    source["mentions"][0].update(triage_category="SKIP_DISTILL", mention_role="note")
    assert not validate_extract("ADP", [source], answer)[1]


def test_overview_exact_title_and_banner_across_stages():
    from semantica_agent.modules.documents import review

    doc = (
        "# 指标：销售额\n\n> 变体 2 个 | 来源看板: `dashboard_a`, `dashboard_b` | "
        "生成: 2026-01-01 09:00"
    )
    for start, end in ((1, 1), (3, 3), (1, 3)):
        _check_exact_skip(doc, start, end, "OVERVIEW_BOILERPLATE")
    hints = review.template_guidance(
        [dict(text=t) for t in (doc + "\n```\n" + doc + "\n```").splitlines()]
    )
    assert "概览标题行=[1]" in hints and "生成横幅行=[3]" in hints and "dashboard_a" not in hints


def test_overview_paraphrase_and_normative_names_stay_blocked():
    from semantica_agent.modules.documents.review import is_clean_overview_boilerplate

    banner = "> 变体 1 个 | 来源看板: `dashboard_a` | 生成: 2026-01-01 09:00"
    for summary in (banner.replace("dashboard_a", "dashboard_b"), banner[:-6]):
        assert not is_clean_overview_boilerplate([dict(text=banner)], summary)
    for text in ("# 指标：销售额仅限国内", "# 指标：销售额退款不计入"):
        assert not is_clean_overview_boilerplate([dict(text=text)], text)


@pytest.mark.parametrize("suffix", ["", " * 100"])
def test_navigation_ratio_expression_across_stages(suffix):
    from semantica_agent.modules.documents import notices

    header = "| 变体 | 表达式 |"
    doc = (
        f"## 导航\n{header}\n|---|---|\n| [详情](detail.md) | "
        f"SUM(sales_amount) / NULLIF(SUM(order_count), 0){suffix} |"
    )
    notes = notices.collect(
        [dict(text=t) for t in doc.splitlines()],
        [dict(reason="link_exists", line=4, path="detail.md")],
        [],
    )
    assert notes[0]["code"] == "NAVIGATION_PREVIEW"
    _check_exact_skip(doc, 4, 4, "NAVIGATION_PREVIEW", header, notes)


def test_navigation_ratio_rejects_unsafe_expression():
    from semantica_agent.modules.documents.statements import is_clean_navigation_preview_row

    expr = "SUM(sales_amount) / SUM(order_count)"
    for column in ("WHERE", "摘要", "维度", "filter"):
        assert not is_clean_navigation_preview_row(
            f"| [详情](detail.md) | {expr} |", f"| 变体 | {column} |"
        )
    for tail in (
        " -- comment",
        " /* comment */",
        " 仅限国内",
        " UNION SELECT 1",
        "; SELECT 1",
        " + (SELECT 1)",
        " + unsupported()",
        ",",
    ):
        assert not is_clean_navigation_preview_row(
            f"| [详情](detail.md) | {expr}{tail} |", "| 变体 | 公式 |"
        )


_OBS_HEADER = "| 值组合 | 出现次数 |"
_OBS_PREFIX = _OBS_HEADER + "\n|---|---|"


@pytest.mark.parametrize("ellipsis", ["...", "…"])
def test_observed_truncated_or_predicate(ellipsis):
    row = f"| `region_group IN ('G1', 'G2') OR supplier_g{ellipsis}` | 15 |"
    _check_exact_skip(f"{_OBS_PREFIX}\n{row}", 3, 3, "OBSERVED_DISTRIBUTION", _OBS_HEADER)


def test_observed_truncated_or_negative_matrix():
    from semantica_agent.modules.documents.statements import extract_observed_distribution_tokens

    for tail in (
        "OR b = 1",
        "AND supplier_g...",
        "OR ...",
        "OR SELECT...",
        "OR supplier_g... 仅限国内",
        "OR x... OR y...",
        "OR x....",
        "OR x/*comment*/...",
    ):
        assert not extract_observed_distribution_tokens(
            f"{_OBS_PREFIX}\n| a IN ('G1') {tail} | 4 |"
        )[0]
    for header, value in (("WHERE", "G1"), ("值组合", "仅限国内")):
        assert not extract_observed_distribution_tokens(
            _OBS_PREFIX.replace("值组合", header) + f"\n| a IN ('{value}') OR supplier_g... | 4 |"
        )[0]


def test_observed_multirow_verbatim_and_lossy_summary():
    rows = [f"| region_group NOT IN ('G{i}') OR supplier_g... | {i} |" for i in range(1, 68)]
    doc = "\n".join([_OBS_PREFIX, *rows])
    items = [
        dict(statement(row, "skip", "SKIP_DISTILL"), mention_role="note", start_line=n, end_line=n)
        for n, row in enumerate(rows, 3)
    ]
    assert not audit_statements(doc, items, items)["verification_diffs"]
    lost = dict(items[0], end_line=69, summary_claim="观测样本")
    assert "MISSING_QUALIFIER" in {
        d["code"] for d in audit_statements(doc, [lost], [lost])["verification_diffs"]
    }


def test_observed_header_and_empty_scope_stage2_parity():
    from semantica_agent.modules.distillation.evidence_identity import classify
    from semantica_agent.modules.documents.statements import observed_distribution_for_span

    doc = _OBS_PREFIX + "\n| a IN ('G1') | 3 |"
    for end in (1, 2):
        _check_exact_skip(doc, 1, end, "OBSERVED_DISTRIBUTION", _OBS_PREFIX)
    item = dict(
        statement(_OBS_HEADER, "skip", "SKIP_DISTILL"), mention_role="note", applicable_scope=""
    )
    assert (
        classify(item, _OBS_HEADER, source_kind="OBSERVED_DISTRIBUTION", table_header=_OBS_HEADER)[
            0
        ]
        == "EXCLUDED"
    )
    restricted_scope_item = dict(item, applicable_scope="仅限国内")
    assert (
        classify(
            restricted_scope_item,
            _OBS_HEADER,
            source_kind="OBSERVED_DISTRIBUTION",
            table_header=_OBS_HEADER,
        )[0]
        == "PENDING"
    )
    for bad in (doc.replace("a IN ('G1')", "仅限国内"), "```\n" + doc + "\n```"):
        lines = [dict(text=t) for t in bad.splitlines()]
        index = bad.splitlines().index(_OBS_HEADER) + 1
        assert not observed_distribution_for_span(lines, index, index)[0]


def test_wave3_exploratory_filter_rows_cover_live_shapes():
    from semantica_agent.modules.documents.statements import exploratory_filter_table_row

    predicate = "entity_code NOT IN ('PER', '中文实体')"
    for header in (
        "| 条件 | 说明 |",
        "| 条件 | 类型 |",
        "| 筛选条件 | 说明 |",
        "| condition | description |",
        "| filter | kind |",
    ):
        assert exploratory_filter_table_row(f"| {predicate} | 业务筛选(不固定) |", header) == (
            predicate,
            "业务筛选(不固定)",
        )
    assert exploratory_filter_table_row(
        "| event_time >= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S') | 时间筛选(值仅示例) |",
        "| condition | type |",
    )
    assert exploratory_filter_table_row(
        "| CASE WHEN region = 'E' THEN 'East' ELSE 'West' END = 'East' | 业务筛选(不固定) |",
        "| filter | note |",
    )
    assert (
        exploratory_filter_table_row(
            f"| {predicate} | 业务筛选(不固定) | extra |", "| 条件 | 类型 |"
        )
        is None
    )
    assert (
        exploratory_filter_table_row(f"| {predicate} | 业务筛选(固定) |", "| 条件 | 类型 |") is None
    )
    assert (
        exploratory_filter_table_row(
            "| 这是说明文字 = 这是说明文字 | 业务筛选(不固定) |", "| 条件 | 类型 |"
        )
        is None
    )
    assert exploratory_filter_table_row(
        "| CASE WHEN 'day' = 'day' THEN event_time ELSE "
        "CAST(DATE_TRUNC('EVENT_TIME', 'day') AS DATE) END "
        "<= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S') | 时间筛选(值仅示例) |",
        "| 条件 | 说明 |",
    )
    for unsafe in (
        "status = 'unterminated",
        "(status = 1",
        "status = 1 UNION SELECT secret",
        "status = 1; DROP TABLE t",
        "status = (SELECT secret FROM t)",
        "status = LOWER('OK')",
        "COALESCE(status, 'OK') = 'OK'",
        "CAST(status AS INT) = 1",
    ):
        assert (
            exploratory_filter_table_row(f"| {unsafe} | 业务筛选(不固定) |", "| 条件 | 说明 |")
            is None
        )


def test_wave3_preserves_mention_qualifiers_blocks_paraphrased_exploratory_predicate():
    from semantica_agent.modules.documents.migrator import _preserves_mention_qualifiers

    header = "| 条件 | 说明 |"
    row = "| status = 'OK' | 业务筛选(不固定) |"
    paraphrased = {
        "start_line": 4,
        "end_line": 4,
        "start_offset": None,
        "end_offset": None,
        "summary_claim": "status active orders 业务筛选(不固定)",
        "applicable_scope": "业务筛选(不固定)",
    }
    assert not _preserves_mention_qualifiers(row, header, paraphrased, term=None)
    changed_literal = dict(paraphrased, summary_claim="status = 'ACTIVE' 业务筛选(不固定)")
    assert not _preserves_mention_qualifiers(row, header, changed_literal, term=None)
    exact_split = dict(paraphrased, summary_claim="status = 'OK'")
    assert _preserves_mention_qualifiers(row, header, exact_split, term=None)
    short_in_row = "| entity_code IN ('A', 'B', '中文实体', 'PER-X') | 业务筛选(不固定) |"
    for shortened in (
        "entity_code IN ('A', ...) 业务筛选(不固定)",
        "entity_code IN (...) 业务筛选(不固定)",
        "entity_code IN ('WRONG', ...) 业务筛选(不固定)",
    ):
        attempt = dict(paraphrased, summary_claim=shortened)
        assert not _preserves_mention_qualifiers(short_in_row, header, attempt, term=None)
    many_values = ", ".join(f"'CODE_{i:03d}'" for i in range(60))
    long_in_row = f"| entity_code IN ({many_values}) | 业务筛选(不固定) |"
    assert _preserves_mention_qualifiers(
        long_in_row,
        header,
        dict(
            paraphrased,
            summary_claim=(
                "entity_code IN ('CODE_000', 'CODE_001', 'CODE_002', ...) 业务筛选(不固定)"
            ),
        ),
        term=None,
        policy="wave4",
    )
    assert _preserves_mention_qualifiers(
        long_in_row,
        header,
        dict(
            paraphrased,
            summary_claim="entity_code IN ('CODE_000', 'CODE_001', 'CODE_002', …) 业务筛选(不固定)",
        ),
        term=None,
        policy="wave4",
    )
    assert not _preserves_mention_qualifiers(
        long_in_row,
        header,
        dict(paraphrased, summary_claim="entity_code IN ('CODE_000', ...) 业务筛选(不固定)"),
        term=None,
    )
    omitted_label = dict(exact_split, applicable_scope="其他范围")
    assert not _preserves_mention_qualifiers(row, header, omitted_label, term=None)
    table_lines = [
        {"line_no": 1, "section_id": "sec_1", "text": "| 条件 | 类型 |"},
        {"line_no": 2, "section_id": "sec_1", "text": "|---|---|"},
        {"line_no": 3, "section_id": "sec_1", "text": "| col IN (1, 2, 3, 4) | 业务筛选(不固定) |"},
    ]
    multiline_bypass = {
        "start_line": 2,
        "end_line": 3,
        "start_offset": None,
        "end_offset": None,
        "summary_claim": "col IN (1, 2, 3, ...) 业务筛选(不固定)",
        "applicable_scope": "业务筛选(不固定)",
        "statement_type": "filter",
    }
    assert not _preserves_mention_qualifiers(
        "|---|---|\n| col IN (1, 2, 3, 4) | 业务筛选(不固定) |",
        None,
        multiline_bypass,
        term=None,
        lines=table_lines,
    )
    offset_bypass = dict(multiline_bypass, start_line=3, end_line=3, start_offset=2, end_offset=17)
    assert not _preserves_mention_qualifiers(
        "col IN (1, 2, 3",
        "| 条件 | 类型 |",
        offset_bypass,
        term=None,
        lines=table_lines,
    )


def test_wave3_sql_literal_masking_preserves_qualifiers():
    from semantica_agent.modules.documents.statements import preserves_qualifiers

    assert preserves_qualifiers(
        "entity_code NOT IN ('PER', '中文实体')", "entity_code NOT IN ('PER', '中文实体')"
    )
    assert not preserves_qualifiers(
        "entity_code NOT IN ('PER', '中文实体')", "entity_code IN ('PER', '中文实体')"
    )
    assert preserves_qualifiers("label LIKE N'仅限中文实体'", "label LIKE N'仅限中文实体'")
    assert preserves_qualifiers("label = E'中文实体'", "label = E'中文实体'")
    assert not preserves_qualifiers("label = '仅限中文实体", "label = '中文实体")
    assert not preserves_qualifiers("label = '仅限中文\n实体'", "label = '中文\n实体")


def test_wave3_current_guidance_adds_scenario_and_filter_hints_only():
    from semantica_agent.modules.documents import review

    lines = [
        {"line_no": 1, "text": "需要结构占比时读取外层[详情](topic.md)，不另行定义分母。"},
        {"line_no": 2, "text": "| 条件 | 说明 |"},
        {"line_no": 3, "text": "| --- | --- |"},
        {"line_no": 4, "text": "| entity_code = 'A' | 业务筛选(不固定) |"},
    ]
    current = review.template_guidance(lines, policy="wave3")
    historical = review.template_guidance(lines, historical=True)
    assert "条件禁令行=[1]" in current
    assert "筛选条件两列表行=[4]" in current
    assert "boundary/exception + DEFINITIONAL" in current
    assert "条件禁令行" not in historical
    assert "筛选条件两列表行" not in historical


def test_wave3_notice_copy_filter_requires_exact_text_and_location():
    from semantica_agent.modules.documents.notices import remove_verbatim_notice_copies

    note = {"code": "DOCUMENT_REVIEW", "message": "文档仍处于审核阶段。", "start_line": 2}
    items = [
        {"reason": note["message"], "start_line": 2, "code": "DOCUMENT_REVIEW"},
        {"reason": note["message"] + " 额外分析", "start_line": 2},
        {"reason": note["message"], "start_line": 3},
        {"reason": note["message"], "start_line": 2, "code": "SCHEMA"},
    ]
    kept = remove_verbatim_notice_copies(items, [note], text_field="reason")
    assert kept == items[1:]


_VARIANT_LINES = (
    "## 筛选值分布（多值组合 = 口径不固定，编排器需验证）",
    "## 来源（查询次数累计，消歧③频率排序数据源）",
    "| 维度 | 可拆 | 来源 | 限制 |",
)


def _wave4_mention(text, line=1, kind="skip", scope="", **values):
    role, category = {
        "skip": ("note", "SKIP_DISTILL"),
        "reference": ("context", "SCENARIO_CONTEXT"),
        "filter": ("primary_def", "DEFINITIONAL"),
    }[kind]
    return dict(
        statement(text, kind, category),
        start_line=line,
        end_line=line,
        applicable_scope=scope,
        mention_role=role,
        **values,
    )


def _audit_codes(doc, item, generated=None):
    audit = audit_statements(doc, [item] if generated is None else generated, [item])
    return {diff["code"] for diff in audit["verification_diffs"]}


@pytest.mark.parametrize("text", _VARIANT_LINES)
def test_variant_fixed_structure_verbatim_skip(text):
    doc = text + "\n|:---|---:|:---:|---|"
    item = _wave4_mention(text)
    assert not _audit_codes(doc, item)
    for change in (
        dict(summary_claim=text[1:]),
        dict(start_offset=0, end_offset=len(text)),
        dict(effective_from="2025-01-01"),
        dict(conditions=["条件"]),
        dict(applicable_scope="仅限样例"),
        dict(end_line=2),
    ):
        assert _audit_codes(doc, dict(item, **change))


def test_variant_header_requires_exact_separator_and_heading():
    from semantica_agent.modules.documents.review import is_clean_variant_boilerplate

    first, second, header = _VARIANT_LINES
    for text in (
        first[3:],
        second + "，仅限样例",
        first.replace("需", "必须"),
        header + " 备注 |",
        first + "\nx = 1",
    ):
        assert not is_clean_variant_boilerplate(
            [dict(text=text)], text, next_line="|---|---|---|---|"
        )
    for separator in (None, "", "|---|---|---|", "|---|---|---|--|", "| A | B | C | D |"):
        assert not is_clean_variant_boilerplate([dict(text=header)], header, next_line=separator)


@pytest.mark.parametrize(
    "header", ["| 项目 | 口径 |", "| 项目 | 内容 |", "| 属性 | 说明 |", "| 项 | 值 |"]
)
def test_property_source_schema_and_scope(header):
    from semantica_agent.modules.documents.statements import is_clean_field_source_row

    for key, value in (
        ("数据表", "db.table_a"),
        ("数据表", "cat.db.table_a"),
        ("物理字段", "col_2"),
    ):
        for ref in (value, f"`{value}`"):
            row = f"| {key} | {ref} |"
            assert is_clean_field_source_row(row, header)
            doc = f"# 指标：特殊样本\n{header}\n|---|---|\n{row}"
            assert not _audit_codes(doc, _wave4_mention(row, 4, scope="特殊样本"))
            for scope in ("仅限样例", "特殊样本除外", "特殊其他"):
                assert "RESTRICTED_STATEMENT" in _audit_codes(
                    doc, _wave4_mention(row, 4, scope=scope)
                )
    _check_exact_skip(doc, 4, 4, "FIELD_SOURCE", header)


def test_property_source_rejects_malformed_rows_and_rules():
    from semantica_agent.modules.documents.statements import is_clean_field_source_row

    header = "| 项目 | 口径 |"
    for value in (
        "a",
        "a.b.c.d",
        "db.SELECT",
        "db.only",
        "db.a WHERE x = 1",
        "db.a,db.b",
        "`db.a",
        "``db.a``",
    ):
        assert not is_clean_field_source_row(f"| 数据表 | {value} |", header)
    for value in ("db.col", "SUM(col)", "col（仅限样本）", "col`", "not", "Like", "valid", "a | b"):
        assert not is_clean_field_source_row(f"| 物理字段 | {value} |", header)
    row = "| 数据表 | db.table_a |"
    for invalid in (None, "| 项目 | 说明 |", header + "\r", header + " 备注 |"):
        assert not is_clean_field_source_row(row, invalid)
    assert not is_clean_field_source_row(row + "\n", header)
    assert is_clean_field_source_row("| col | db.tbl |", "| 字段 | 表 |")
    assert is_clean_field_source_row("| col | db.tbl | 展示 |", "| 字段 | 表 | 用途 |")


@pytest.mark.parametrize("subject", ["特殊样本", "特殊样本占总量多少？"])
def test_special_reference_requires_unambiguous_source_and_clean_cells(subject):
    row = f"| {subject} | 使用[结构](../detail.md)中的占比规则 |"
    item = _wave4_mention(row, 2, "reference", "特殊样本")
    doc = "# 特殊样本\n" + row
    assert not _audit_codes(doc, item)
    for heading in ("# 普通样本", "## 特殊样本", "特殊样本", "# 特殊其他"):
        assert "RESTRICTED_STATEMENT" in _audit_codes(heading + "\n" + row, item)
    for prefix in ("~~~\n# 特殊样本\n~~~", "# 特殊样本\n# 特殊其他"):
        n = len(prefix.splitlines()) + 1
        assert _audit_codes(prefix + "\n" + row, dict(item, start_line=n, end_line=n))
    for bad in (
        row.replace("使用", "仅在指定条件下使用"),
        row.replace("[结构](../detail.md)", "结构"),
        row.replace(subject, "特殊样本除外"),
    ):
        changed = dict(item, summary_claim=bad)
        assert _audit_codes(doc, changed)
        assert _audit_codes(doc.replace(row, bad), changed)
    assert _audit_codes(doc, dict(item, applicable_scope="特殊样本，仅限示例"))


@pytest.mark.parametrize(
    "suffix", ["情况", "处理", "例外", "规则", "条件", "说明", "样本除外", "样本≥100", "only"]
)
def test_special_metric_rule_suffix_rejected(suffix):
    title = "特殊" + suffix
    item = _wave4_mention("见[示例](a.md)", 2, "reference", title)
    assert _audit_codes(f"# 指标：{title}\n见[示例](a.md)", item)


_DEFAULT_LABEL = "业务默认筛选(≥90%固定)"
_VARIABLE_LABEL = "业务筛选(不固定)"
_TIME_LABEL = "时间筛选(值仅示例)"


def _filter_document(predicate, label):
    return f"| 条件 | 类型 |\n|---|---|\n| {predicate} | {label} |"


def test_time_filter_punctuation_preserves_sql_arguments():
    predicate = "col_date <= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S')"
    doc = _filter_document(predicate, _TIME_LABEL)
    for label in ("时间筛选，值仅示例", "时间筛选（值仅示例）", "时间筛选, 值仅示例"):
        for claim in (f"{predicate}，{label}。", f"{label}；{predicate}"):
            assert not _audit_codes(doc, _wave4_mention(claim, 3, "filter"))
    for label in ("时间筛选", "时间筛选，值示例", "时间筛选，值仅", "时间筛选，值不仅是示例"):
        assert "MISSING_QUALIFIER" in _audit_codes(
            doc, _wave4_mention(predicate, 3, "filter", label)
        )


def test_default_filter_layouts_and_label_semantics():
    from semantica_agent.modules.documents.statements import exploratory_filter_table_row

    sql = "NOT col_type IN ('A B', 'C')"
    doc = _filter_document(sql, _DEFAULT_LABEL)
    for claim, scope in (
        (sql, _DEFAULT_LABEL),
        (_DEFAULT_LABEL, sql),
        (sql + "," + _DEFAULT_LABEL, ""),
        (sql + "；业务默认筛选，≥90%固定", "样例"),
    ):
        assert not _audit_codes(doc, _wave4_mention(claim, 3, "filter", scope))
    for old, new in (
        ("默认", ""),
        ("≥90%", ""),
        ("≥", ">"),
        ("≥", "≤"),
        ("90", "80"),
        ("%", ""),
        ("固定", "不固定"),
    ):
        bad = _DEFAULT_LABEL.replace(old, new)
        assert exploratory_filter_table_row(f"| {sql} | {bad} |", "| 条件 | 类型 |") is None
        assert "MISSING_QUALIFIER" in _audit_codes(doc, _wave4_mention(sql, 3, "filter", bad))
    for claim, scope in (
        (sql[4:], _DEFAULT_LABEL),
        (sql.replace("A B", "AB"), _DEFAULT_LABEL),
        (sql + "，业务默认筛选", "≥90%固定"),
        (sql + "," + _DEFAULT_LABEL, "仅限示例"),
    ):
        assert "MISSING_QUALIFIER" in _audit_codes(doc, _wave4_mention(claim, 3, "filter", scope))
    for size in (128, 129):
        predicate = "x = '" + "a" * (size - 6) + "'"
        codes = _audit_codes(
            _filter_document(predicate, _DEFAULT_LABEL),
            _wave4_mention(_DEFAULT_LABEL, 3, "filter", predicate),
        )
        assert ("MISSING_QUALIFIER" in codes) == (size > 128)


_LONG_VALUES = r"'A, B', 'C''D', 'E\'F'"


@pytest.mark.parametrize(
    "prefix,tail",
    [
        ("col IN (", ")"),
        ("NOT col IN (", ")"),
        ("NOT col NOT IN (", ")"),
        ("col NOT IN (", ")"),
        ("CASE WHEN col IN (", ") THEN 1 ELSE 0 END"),
        ("CASE WHEN NOT col IN (", ") THEN 'yes' END"),
        ("CASE WHEN col NOT IN (", ") THEN 1 ELSE 0 END >= 1"),
    ],
)
def test_long_filter_canonical_abbreviation_and_independent_audit(prefix, tail):
    from semantica_agent.modules.documents import statements

    sql = prefix + _LONG_VALUES + ", '" + "z" * 500 + "'" + tail
    expected = prefix + _LONG_VALUES + ", ..." + tail
    doc = _filter_document(sql, _VARIABLE_LABEL)
    item = _wave4_mention(expected, 3, "filter", _VARIABLE_LABEL)
    assert not _audit_codes(doc, item)
    assert statements.exploratory_filter_abbreviation(sql) == expected
    assert not _audit_codes(doc, dict(item, summary_claim=sql))
    for bad in {
        expected.replace("col", "other"),
        expected.replace("A, B", "A,B"),
        prefix + "..." + tail,
        prefix + "'A, ..." + tail,
        "第68行所列全部取值",
        expected.replace(" ELSE 0", ""),
        expected.replace(" THEN 1", " THEN 0"),
        expected.replace(" >= 1", ""),
        expected.split(" THEN")[0],
        expected.replace("NOT ", ""),
    } - {expected}:
        changed = dict(item, summary_claim=bad)
        assert "MISSING_QUALIFIER" in _audit_codes(doc, changed)
        assert "MISSING_STATEMENT" in _audit_codes(doc, item, [changed])
    for label in (_TIME_LABEL, _DEFAULT_LABEL):
        assert "MISSING_QUALIFIER" in _audit_codes(
            _filter_document(sql, label), dict(item, applicable_scope=label)
        )
    assert "MISSING_QUALIFIER" in _audit_codes(
        doc, item, [dict(item, summary_claim=expected.replace("A, B", "A,  B"))]
    )


def test_long_filter_abbreviation_rejects_invalid_or_unsupported_shapes():
    from semantica_agent.modules.documents.statements import exploratory_filter_abbreviation

    sql = "col IN (1, -2, 3, '" + "x" * 500 + "')"
    assert exploratory_filter_abbreviation(sql) == "col IN (1, -2, 3, ...)"
    negative = sql.replace("3,", "-3,").replace("')", "', -4)")
    assert exploratory_filter_abbreviation(negative) == "col IN (1, -2, -3, ...)"
    for bad in (
        sql.replace("1,", "1,,"),
        "NOT NOT " + sql,
        sql + " FOR UPDATE",
        sql[:-1],
        sql + " -- note",
        sql + " OR y = 1",
        sql + "; SELECT 1",
        sql.replace("1, ", ""),
        sql.replace("3,", "NULL,"),
        sql.replace("3,", "3+4,"),
        sql.replace("1,", "SELECT 1,"),
        sql[:-2] + "...",
        f"CASE WHEN {sql} THEN 1 WHEN a = 1 THEN 2 END",
        f"CASE WHEN {sql} THEN col END",
        f"CASE WHEN {sql} THEN CASE WHEN a = 1 THEN 1 END END",
    ):
        assert exploratory_filter_abbreviation(bad) is None


def test_short_filter_typed_mentions_require_full_or_canonical_predicate():
    sql = "col IN (1, 2, 3, 4)"
    doc = _filter_document(sql, _VARIABLE_LABEL)
    assert not _audit_codes(
        doc, _wave4_mention("col IN (1, 2, 3, ...)", 3, "filter", _VARIABLE_LABEL)
    )
    for partial in ("col IN (...)", "col IN (1, ...)", "col IN (1, 2, ...)"):
        for claim in (partial, f"{partial} {_VARIABLE_LABEL}"):
            assert "MISSING_QUALIFIER" in _audit_codes(
                doc, _wave4_mention(claim, 3, "filter", _VARIABLE_LABEL)
            )
    item = _wave4_mention(sql, 3, "filter", _VARIABLE_LABEL)
    assert not _audit_codes(doc, item)
    for changed in (dict(start_offset=0, end_offset=len(doc.splitlines()[-1])), dict(start_line=2)):
        assert "MISSING_QUALIFIER" in _audit_codes(doc, dict(item, **changed))


@pytest.mark.parametrize("count", [3, 4, 5, 20])
@pytest.mark.parametrize("size", [499, 500, 501])
def test_wave5_literal_count_and_route(count, size):
    from semantica_agent.modules.documents.statements import exploratory_row_abbreviation

    values = ",".join(str(i) for i in range(1, count))
    sql = f"col_a IN ({values},'')"
    sql = sql[:-2] + "x" * (size - len(sql)) + "')"
    assert len(sql) == size
    short = "col_a IN (1,2,3, ...)"
    assert exploratory_row_abbreviation(sql, _VARIABLE_LABEL) == (short if count >= 4 else None)
    for label in (_TIME_LABEL, _DEFAULT_LABEL, "unknown"):
        assert not exploratory_row_abbreviation(sql, label)
    if count >= 4:
        doc = _filter_document(sql, _VARIABLE_LABEL)
        item = _wave4_mention(short, 3, "filter", _VARIABLE_LABEL)
        assert not _audit_codes(doc, item)
        for bad in (
            dict(statement_type="definition"),
            dict(start_offset=0, end_offset=len(doc.splitlines()[-1])),
            dict(start_line=2),
        ):
            assert "MISSING_QUALIFIER" in _audit_codes(doc, item | bad)


@pytest.mark.parametrize("invalid", ["fence", "separator", "header"])
def test_wave5_abbreviation_requires_valid_unfenced_table(invalid):
    from semantica_agent.modules.documents import review

    doc = _filter_document("x IN (1,2,3,4)", _VARIABLE_LABEL)
    if invalid == "fence":
        doc = f"```md\n{doc}\n```"
    elif invalid == "separator":
        doc = doc.replace("|---|---|", "|---|---|---|")
    else:
        doc = doc.replace("| 条件 | 类型 |", "| 条件 | 类型 | 说明 |")
    assert "可缩写列表行" not in review.template_guidance([dict(text=t) for t in doc.splitlines()])
    for short in (
        "x IN (1,2,3, ...)",
        "x IN (...)",
        "x IN (…)",
        "x IN （…）",
        "x IN (1, ..., 4)",
        "x IN /* note */ (...)",
    ):
        item = _wave4_mention(short, 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL)
        swapped = dict(item, summary_claim=_VARIABLE_LABEL, applicable_scope=short)
        assert "MISSING_QUALIFIER" in _audit_codes(doc, item)
        assert "MISSING_QUALIFIER" in _audit_codes(doc, swapped)
    quoted_doc = doc.replace("x IN (1,2,3,4)", "x IN ('A)','B','C','D')")
    quoted_short = "x IN ('A)','B','C', ...)"
    q_item = _wave4_mention(quoted_short, 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL)
    assert "MISSING_QUALIFIER" in _audit_codes(
        quoted_doc, dict(q_item, summary_claim=_VARIABLE_LABEL, applicable_scope=quoted_short)
    )
    diff_lhs_doc = doc.replace("x IN (1,2,3,4)", "x IN (...)")
    for bad_scope in (
        "y IN (…)",
        "x NOT IN (…)",
        "NOT x IN (…)",
        "NOT ( x IN (…))",
        "x IN (…) IS FALSE",
        "NOT ( TRUE AND x IN (…) )",
    ):
        diff_lhs_item = _wave4_mention(
            bad_scope, 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL
        )
        assert "MISSING_QUALIFIER" in _audit_codes(
            diff_lhs_doc,
            dict(diff_lhs_item, summary_claim=_VARIABLE_LABEL, applicable_scope=bad_scope),
        )
    postfix_doc = doc.replace("x IN (1,2,3,4)", "x IN (...) IS FALSE")
    for dropped in ("x IN (…)", "x IN (...)"):
        p_item = _wave4_mention(dropped, 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL)
        assert "MISSING_QUALIFIER" in _audit_codes(
            postfix_doc,
            dict(p_item, summary_claim=_VARIABLE_LABEL, applicable_scope=dropped),
        )
    offset_item = dict(
        _wave4_mention("x IN (...)", 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL),
        summary_claim=_VARIABLE_LABEL,
        applicable_scope="x IN (...)",
        start_offset=2,
        end_offset=12,
    )
    assert "MISSING_QUALIFIER" in _audit_codes(postfix_doc, offset_item)
    full_false_doc = doc.replace("x IN (1,2,3,4)", "x IN (1,2,3,4) IS FALSE")
    assert "MISSING_QUALIFIER" in _audit_codes(
        full_false_doc,
        dict(
            _wave4_mention(
                "x IN (1,2,3,4)", 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL
            ),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope="x IN (1,2,3,4)",
        ),
    )
    assert "MISSING_QUALIFIER" in _audit_codes(
        doc,
        dict(
            _wave4_mention(
                "x IN (1,2,3,4) IS FALSE", 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL
            ),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope="x IN (1,2,3,4) IS FALSE",
        ),
    )
    assert "MISSING_QUALIFIER" in _audit_codes(
        doc,
        dict(
            _wave4_mention(
                "x NOT IN (1,2,3,4)", 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL
            ),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope="x NOT IN (1,2,3,4)",
        ),
    )
    not_prefix_doc = doc.replace("x IN (1,2,3,4)", "NOT x IN (1,2,3,4)")
    assert "MISSING_QUALIFIER" in _audit_codes(
        not_prefix_doc,
        dict(
            _wave4_mention(
                "x IN (1,2,3,4)", 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL
            ),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope="x IN (1,2,3,4)",
            start_offset=6,
            end_offset=20,
        ),
    )
    assert "MISSING_QUALIFIER" in _audit_codes(
        full_false_doc,
        dict(
            _wave4_mention(
                "y IN (1,2,3,4) IS FALSE", 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL
            ),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope="y IN (1,2,3,4) IS FALSE",
        ),
    )
    swap_doc = doc.replace("x IN (1,2,3,4)", "x IN (1,2,3,4) IS TRUE OR y IN (1,2,3,4) IS FALSE")
    assert "MISSING_QUALIFIER" in _audit_codes(
        swap_doc,
        dict(
            _wave4_mention(
                "x IN (1,2,3,4) IS FALSE OR y IN (1,2,3,4) IS TRUE",
                4 if invalid == "fence" else 3,
                "filter",
                _VARIABLE_LABEL,
            ),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope="x IN (1,2,3,4) IS FALSE OR y IN (1,2,3,4) IS TRUE",
        ),
    )
    assert "MISSING_QUALIFIER" in _audit_codes(
        postfix_doc,
        dict(
            _wave4_mention("y IS FALSE", 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope="y IS FALSE",
        ),
    )
    comment_doc = doc.replace("x IN (1,2,3,4)", "x IN (1,2,3,4) IS /* label */ FALSE")
    assert "MISSING_QUALIFIER" in _audit_codes(
        comment_doc,
        dict(
            _wave4_mention(
                "x IN (1,2,3,4)", 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL
            ),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope="x IN (1,2,3,4)",
        ),
    )
    for src_pred, bad_pred in (
        ("x IN ('A','B')", "x NOT IN ('A','B')"),
        ("x IN ( 1,2,3,4)", "x NOT IN ( 1,2,3,4)"),
        ("x IN (-1,2)", "x NOT IN (-1,2)"),
        ("x IN ('A--B') IS FALSE", "x IN ('A--B')"),
        ('x IN ("A--B") IS FALSE', 'x IN ("A--B")'),
        ("x IN ('A\\'--B') IS FALSE", "x IN ('A\\'--B')"),
        ("x IN ('Ａ')", "x IN ('A')"),
        ("x IN ('A|B')", "x IN ('A|C')"),
        ("x IS NULL", "x IS NOT NULL"),
        ("x LIKE 'A%'", "x NOT LIKE 'A%'"),
        ("x BETWEEN 1 AND 4", "x NOT BETWEEN 1 AND 4"),
        ("x = 'A'", "x != 'A'"),
        ("x = 'A'", "x = 'B'"),
        ("x = 'A'", "全部"),
        ("x = 'A|B'", "x = 'A|C'"),
        ("(x) = 'A'", "全部"),
        ("LOWER(x) = 'a'", "全部"),
        ("x = 'https://example.org'", "全部"),
        ("x IN (1,2,3,4)", "全部"),
    ):
        var_doc = doc.replace("x IN (1,2,3,4)", src_pred)
        assert "MISSING_QUALIFIER" in _audit_codes(
            var_doc,
            dict(
                _wave4_mention(bad_pred, 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL),
                summary_claim=_VARIABLE_LABEL,
                applicable_scope=bad_pred,
            ),
        )
    for prose_src, prose_claim, prose_scope in (
        (
            "第 i 项占比 = 第 i 项金额 / 总额 × 100%",
            "第 i 项占比 = 第 i 项金额 / 总额 × 100%。",
            "各项占比",
        ),
        (
            "| 有效条件 | 先生成 `is_valid`，再筛选 `is_valid = 'Y'`；说明 |",
            "有效条件：先生成 is_valid，再筛选 is_valid = 'Y'；说明。",
            "有效范围",
        ),
        (
            "| 子项 | SUM(val) | 上述条件 + kind = 'A' | 说明 |",
            "子项 = SUM(val)，必选条件为上述条件 + kind = 'A'，说明。",
            "有效范围",
        ),
        (
            "- 时间：`dt >= start_dt AND dt < end_dt`，左闭右开。",
            "时间：dt >= start_dt AND dt < end_dt，左闭右开。",
            "dt >= start_dt AND dt < end_dt",
        ),
    ):
        p_item = _wave4_mention(prose_claim, 1, "filter", prose_scope)
        assert not _audit_codes(prose_src, p_item)
    not_quoted_doc = doc.replace("x IN (1,2,3,4)", "NOT x IN ('A','B')")
    assert "MISSING_QUALIFIER" in _audit_codes(
        not_quoted_doc,
        dict(
            _wave4_mention(
                "x IN ('A','B')", 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL
            ),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope="x IN ('A','B')",
            start_offset=6,
            end_offset=20,
        ),
    )
    long_pred = "x IN (" + "'a'," * 29 + "...) IS FALSE"
    assert len(long_pred) > 128
    long_doc = doc.replace("x IN (1,2,3,4)", long_pred)
    assert "MISSING_QUALIFIER" in _audit_codes(
        long_doc,
        dict(
            _wave4_mention(long_pred, 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL),
            summary_claim=_VARIABLE_LABEL,
            applicable_scope=long_pred,
        ),
    )
    short = "x IN (1,2,3, ...)"
    item = _wave4_mention(short, 4 if invalid == "fence" else 3, "filter", _VARIABLE_LABEL)
    full = dict(item, summary_claim="x IN (1,2,3,4)")
    for generated, verified in ((item, item), (item, full), (full, item)):
        result = audit_statements(doc, [generated], [verified])
        codes = {d["code"] for d in result["verification_diffs"]}
        assert ("MISSING_STATEMENT" if verified == full else "MISSING_QUALIFIER") in codes
        assert result["verified_mentions"][0]["summary_claim"] == verified["summary_claim"]


def test_wave5_case_restores_distinct_predicates_before_hashing():
    from semantica_agent.modules.documents.statements import exploratory_filter_abbreviation

    sql = (
        "CASE WHEN x IN ('A,','B)','C','D') THEN 'a' WHEN x LIKE '%q%' THEN 'b' "
        "WHEN NOT y NOT IN (1, 2,-3,4 ) THEN 'c' WHEN z IS NOT NULL THEN 'd' "
        "WHEN z IN (1,2) THEN 'e' WHEN x = -2 THEN 'f' ELSE 'g' END <> 'a'"
    )
    short = sql.replace(",'D'", ", ...").replace(",4 ", ", ... ")
    item = _wave4_mention(short, 3, "filter", _VARIABLE_LABEL)
    hashes = set()
    for predicate in (sql, sql.replace("'D'", "'E'")):
        assert exploratory_filter_abbreviation(predicate) == short
        doc = _filter_document(predicate, _VARIABLE_LABEL)
        result = audit_statements(doc, [item], [item])
        assert not result["verification_diffs"]
        (mention,) = result["verified_mentions"]
        assert mention["summary_claim"] == predicate
        hashes.add(mention["claim_sha256"])
        assert item["summary_claim"] == short
        assert "MISSING_STATEMENT" in _audit_codes(doc, item, [dict(item, summary_claim=predicate)])
    assert len(hashes) == 2
    for bad in (
        "NOT NOT z IN (1,2)",
        "z IN (1,,2)",
        "z IN (1,2,)",
        "z IN (1,x)",
        "z IN (SELECT x)",
        "z = 1 AND x = 2",
        "z = abs(1)",
        "z IN (1,2) OR x = 1",
    ):
        assert exploratory_filter_abbreviation(sql.replace("z IN (1,2)", bad)) is None
    for before, after in (("<>", "="), ("'a'", "'q'"), ("NOT ", ""), ("...", "…"), ("-3", "3")):
        assert _audit_codes(doc, dict(item, summary_claim=short.replace(before, after)))


def test_special_title_scopes_only_for_verified_metadata_or_reference():
    title = "特殊样本"
    for text, kind in ((_VARIANT_LINES[0], "skip"), ("见[结构](a.md)", "reference")):
        item = _wave4_mention(text, 2, kind, title)
        doc = f"# 指标: {title}\n{text}"
        assert not _audit_codes(doc, item)
        for values in (
            dict(exceptions=["例外"]),
            dict(unresolved_terms=["未决"]),
            dict(effective_to="2025-02-01"),
        ):
            assert "RESTRICTED_STATEMENT" in _audit_codes(doc, dict(item, **values))
    assert _audit_codes(f"# {title}\n普通说明", _wave4_mention("普通说明", 2, scope=title))


def test_wave5_hints_cover_over_one_hundred_lists_and_exclude_fragments():
    from semantica_agent.modules.documents import review

    rows = [
        dict(text=text)
        for text in _filter_document("col_a IN (1,2,3,4)", _VARIABLE_LABEL).splitlines()
    ]
    rows.extend([rows[-1]] * 101)
    index = review.build_template_index(rows)
    assert "规则适用于本片全部符合条件的行" in review.template_guidance(rows)
    hints = review.render_template_guidance(index, whole_line_numbers={104})
    assert "可缩写列表行=[104]" in hints and "col_a" not in hints
    assert not review.render_template_guidance(index, whole_line_numbers=set())


def test_wave5_scenario_hints_and_coverage():
    from semantica_agent.modules.documents import review

    rows = [
        "每个组件必须先按照自身场景口径独立计算",
        "先在相同范围内汇总，再按样本计算",
        "先汇总金额，再计算占比",
        "单项查询直接汇总该字段，同时聚合",
        "先聚合金额，不需要逐项查表",
        "先计算后展示，不平均订单级占比",
        "先提交申请，再进入审核",
        "## 样本",
        "### 示例",
        "本文为组件内部细项，结构关系见[样本](sample.md)",
        "- 样本场景通过 `requires: [AAA-BBB-001]` 引用本场景。",
        "| 看样本 | 路由到样本场景，并引用本指标 |",
        "仅查询样本时无需重算",
        "标准回答示例不改变样本定义",
        "保留负数且不将样本重复追加",
        "无有效数据或汇总金额为 `NULL`：不推算样本率。",
        "| 错误做法 | 正确做法 |",
        "|---|---|",
        "| 取平均 | 先汇总金额，再计算占比 |",
        "不直接平均订单级占比",
        "直接汇总金额",
    ]
    hints = review.template_guidance([dict(text=t) for t in [*rows, "````", "```", *rows, "````"]])
    for expected in (
        "计算口径行=[1, 2, 3, 4, 21]",
        "计算禁令或免除行=[5, 6, 20]",
        "跨文档关系行=[10, 11, 12]",
        "条件禁令行=[13, 14, 15, 16]",
        "反模式/错正对照表行=[19]",
        "如果准备填写 primary_def 或 DEFINITIONAL，禁止填写 process",
    ):
        assert expected in hints
    item = dict(
        _wave4_mention(rows[18], 19, "filter"),
        statement_type="boundary",
        mention_role="boundary_patch",
    )
    doc = "\n".join(rows)
    assert not _audit_codes(doc, item)
    assert "INVALID_ANTI_PATTERN" in _audit_codes(
        doc, dict(item, summary_claim="先汇总金额，再计算占比")
    )
    short = dict(
        item, start_line=1, end_line=1, summary_claim="不推算样本率。", applicable_scope=rows[15]
    )
    assert "MISSING_QUALIFIER" in _audit_codes(rows[15], short)


def test_wave5_property_coverage_is_independent():
    rows = [
        "| 项目 | 口径 |",
        "|---|---|",
        "| 数据表 | grp_x.tbl_sample |",
        "| 物理字段 | `col_a` |",
    ]
    doc = "\n".join(rows)
    a, b = (_wave4_mention(rows[i - 1], i) for i in (3, 4))
    assert not audit_statements(doc, [a, b], [a, b])["verification_diffs"]
    for invalid in (
        [a],
        [a, a, b],
        [dict(a, end_line=4)],
        [dict(a, summary_claim="grp_x.tbl_sample"), b],
        [dict(a, start_offset=0, end_offset=len(rows[2])), b],
        [dict(a, conditions=["样本"]), b],
    ):
        for generated, verified in ((invalid, [a, b]), ([a, b], invalid), (invalid, invalid)):
            assert any(
                d["code"].endswith("PROPERTY_SOURCE")
                for d in audit_statements(doc, generated, verified)["verification_diffs"]
            )


def test_wave5_title_scope_and_variant_context():
    from semantica_agent.modules.documents import review, statements

    for title in (
        "样本额",
        "非标收入",
        "有效样本额",
        "样本有效净额",
        "样本有效退回利润",
        "特殊样本",
        "非ABC指标",
        "样本额(暂)",
        "样本额（暂）",
    ):
        assert statements.is_clean_metric_title(title)
        heading = f"# 口径变体：{title}"
        for row in ("- variant_id: `001`", f"- 业务指标名: `{title}`", f"- 指标组: `{title}`"):
            assert review.is_clean_variant_boilerplate([dict(text=row)], row, variant_title=title)
            assert not review.is_clean_variant_boilerplate([dict(text=row)], row)
            assert not _audit_codes(heading + "\n" + row, _wave4_mention(row, 2))
            assert _audit_codes(heading + "\n## 说明\n" + row, _wave4_mention(row, 3))
            assert not review.is_clean_variant_boilerplate(
                [dict(text=row)], row, variant_title=title, in_header_block=False
            )
        row = f"| {title} | 见[样本](sample.md) |"
        doc = heading + "\n" + row
        item = _wave4_mention(row, 2, "reference", title)
        assert not _audit_codes(doc, item)
        for change in (
            dict(conditions=["条件"]),
            dict(exceptions=["例外"]),
            dict(unresolved_terms=["样本"]),
            dict(effective_from="2025-01-01"),
        ):
            assert _audit_codes(doc, item, [dict(item, **change)])
            assert _audit_codes(doc, dict(item, **change))
        for conflict in ("# 其他样本", "- 业务指标名: `其他样本`"):
            assert not statements.corroborated_metric_titles(
                [dict(text=t) for t in (heading, conflict)]
            )
    for bad in (
        "有效时段",
        "有效至",
        "有效到",
        "有效结束",
        "有效天数",
        "有效月份",
        "有效年份",
        "有效截止",
        "样本有效时段金额",
        "样本有效状态利润",
        "有效期内",
        "有效状态",
        "有效时间",
        "特殊情况",
        "特殊处理",
        "非正式",
        "非会员订单",
        "暂定口径",
        "样本有效名称",
        "样本额(暂)仅限示例",
        "样本额，备注",
        "样本额\u2028",
    ):
        assert not statements.is_clean_metric_title(bad)
    for invalid in (
        "- variant_id: `００１`",
        "- variant_id: `1`",
        "- variant_id: `001`\u2028",
        "- 指标组: `其他样本`",
    ):
        assert not review.is_clean_variant_boilerplate(
            [dict(text=invalid)], invalid, variant_title="样本额"
        )


def test_wave4_guidance_positions_ignore_fences_and_workflow():
    from semantica_agent.modules.documents.review import template_guidance

    sql = "col IN ('A', 'B', 'C', '" + "x" * 500 + "')"
    rows = [
        "# 示例",
        "本文为示例引用的指标文档；组合关系见[详情](../a.md)。",
        "本文为组件内部细项，结构关系见[详情](b.md)",
        "本文为仅限样例内部细项，结构关系见[详情](b.md)",
        *_VARIANT_LINES,
        "|---|---|---|---|",
        "先分别汇总数值，再相除",
        "每个组件必须先独立计算",
        "不得直接相加各项比率",
        "无需逐项查表",
        "先提交申请，再进入审核",
        "| 项目 | 口径 |",
        "|---|---|",
        "| 数据表 | db.table_a |",
        *_filter_document(sql, _VARIABLE_LABEL).splitlines(),
        f"| x = 1 | {_DEFAULT_LABEL} |",
        "本文为组件内部细项，结构关系见[详情](b.md)",
    ]
    lines = [dict(text=t) for t in [*rows, "```", *rows, "```"]]
    hints = template_guidance(lines, policy="wave4")
    assert "跨文档关系行=[2, 3]" in hints and "reference/context/SCENARIO_CONTEXT" in hints
    assert "疑似导航预览行=[]" in hints and "变体固定结构行=[5, 6, 7]" in hints
    assert "计算顺序或约束行=[9, 10, 11, 12]" in hints
    assert "process/context" in hints and "boundary/boundary_patch/DEFINITIONAL" in hints
    assert "物理来源行=[16]" in hints and "筛选条件两列表行=[19, 20]" in hints
    assert "长列表行=[19]" in hints and ", ..." in hints and sql not in hints
    assert template_guidance(lines, historical=True) == ""
    assert len(hints.encode()) < 4096


def test_wave4_historical_request_bytes_and_guidance_identity():
    from hashlib import sha256

    from semantica_agent.modules.documents import batches, migrator, review
    from semantica_agent.request_budget import ModelBudget

    lines = [
        dict(text=t)
        for t in ["先汇总再相除", "| 条件 | 类型 |", "|---|---|", "| x = 'A' | 业务筛选(不固定) |"]
    ]
    budget = ModelBudget(window=16384, output=1024, margin=512)
    old = review.template_guidance(lines, historical=True)
    current = review.template_guidance(lines)
    for stage, digest in (
        ("generate", "9e6d181efb7493968a9cdd82c0856e24f1d8892bda4643d5c57863d59c0876cb"),
        ("verify", "059fd2958a13e0b9ffd046ed2226c8daa9db46ba9a1b543ffbbb967cbb68b197"),
    ):
        request = migrator.serialize_request(
            stage, "model", budget, review_guidance=old, lines=lines
        )
        assert sha256(request).hexdigest() == digest
        budget.check(
            migrator.serialize_request(stage, "model", budget, review_guidance=current, lines=lines)
        )

    def identity(hints):
        source = dict(review_guidance=dict(generate=hints, verify=hints))
        return batches.plan_digest(
            source, "v1", "digest", "local", [batches.Model("model", budget)] * 2, []
        )

    assert identity(old) != identity(current)


def test_previous_rendered_guidance_replays_under_frozen_plan():
    from semantica_agent.modules.documents import batches, review
    from semantica_agent.request_budget import ModelBudget

    lines = [dict(line_no=1, section_id="s", text="先汇总再相除")]
    budget = ModelBudget(window=16384, output=1024, margin=512)
    models = [batches.Model(name, budget) for name in ("g", "v")]
    sections = [dict(title="示例", start_line=1, level=1)]
    args = (lines, sections, "v1", "digest", "local", models)
    previous = {stage: review.GUIDANCE + example for stage, example in review.EXAMPLES.items()}
    source = dict(review_guidance=previous)
    frozen = batches.plan_for_task(source, *args, None)
    assert batches.plan_for_task(source, *args, frozen[2]) == frozen
    current = {stage: text + review.template_guidance(lines) for stage, text in previous.items()}
    assert batches.plan_for_task(dict(review_guidance=current), *args, None)[2] != frozen[2]


def test_wave4_hints_do_not_override_dual_audit():
    row = "本文为样本内部细项，结构关系见[结构](a.md)"
    item = _wave4_mention(row, 1, "reference")
    assert "MISSING_STATEMENT" in _audit_codes(row, item, [])
    assert "STATEMENT_ROUTE_CHANGED" in _audit_codes(row, item, [_wave4_mention(row)])
    assert "INVALID_STATEMENT_ROUTE" in _audit_codes(
        row, dict(item, statement_type="process", triage_category="DEFINITIONAL")
    )
