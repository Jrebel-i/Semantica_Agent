"""S16 evidence locations and verified business rules have different identities."""

import pytest

from semantica_agent.modules.distillation.evidence_identity import (
    Narrative,
    Rule,
    classify,
    conflicts,
    evidence_fingerprint,
    semantic_fingerprint,
)

ANCHOR = dict(
    project_id="p",
    doc_id="d",
    version_id="v",
    parser_version="parser",
    section_id="s",
    start_line=1,
    end_line=1,
)
TEXT = "净额=实付-退款"


def test_evidence_identifies_source_independent_of_transient_mentions():
    key = evidence_fingerprint(ANCHOR, TEXT)
    assert len(key) == 64
    assert (
        evidence_fingerprint(
            dict(
                ANCHOR, start_offset=None, end_offset=None, claim_sha256="old", mention_id="another"
            ),
            TEXT,
        )
        == key
    )
    assert evidence_fingerprint(ANCHOR, TEXT + " ") != key
    for changes in (
        dict(project_id="other"),
        dict(doc_id="other"),
        dict(version_id="v2"),
        dict(section_id="new"),
        dict(parser_version="parser2"),
        dict(start_line=20, end_line=20),
        dict(start_offset=4, end_offset=4 + len(TEXT)),
    ):
        assert evidence_fingerprint(dict(ANCHOR, **changes), TEXT) != key
    for changes in (
        dict(section_id=""),
        dict(start_line=True),
        dict(start_line=2),
        dict(end_offset=1),
        dict(start_offset=-1, end_offset=1),
    ):
        with pytest.raises(ValueError):
            evidence_fingerprint(dict(ANCHOR, **changes), TEXT)


def test_exclusion_needs_consistent_background_and_context_without_caveats():
    background = dict(
        triage_category="SCENARIO_CONTEXT",
        mention_role="context",
        business_domain="财务",
        applicable_scope="境内",
        summary_claim="报表展示",
        normalized_term="净额",
    )
    for kind in ("SKIP_DISTILL", "SCENARIO_CONTEXT"):
        item = dict(background, triage_category=kind)
        status, reason = classify(item, "报表展示")
        assert status == "EXCLUDED" and reason
        for text in (
            "不包括赠票",
            "订单金额大于100元方可使用",
            "满100元可用，儿童票免单",
            "每位客户至多三单",
            "须满18岁",
            "仅限会员",
            "上限三个月",
            "详见附表",
            "除儿童外",
            "参照《规则》",
            "适用至明年",
            "见第六章",
            "unless approved",
            "x <= 0",
            "[补充](#notes)",
        ):
            status, reason = classify(item, text)
            assert status == "PENDING" and reason and text not in reason
        for fields in (
            dict(applicable_scope=""),
            dict(business_domain="待核实"),
            dict(unresolved_terms=["代订"]),
            dict(effective_to="明年"),
            dict(effective_from="2000-01-01"),
            dict(summary_claim="退款除外"),
            dict(statement_type="草案"),
            dict(statement_type="boundary"),
            dict(applicable_scope="境内，港澳台除外"),
            dict(applicable_scope="范围未知"),
            dict(summary_claim=["不包括赠票"]),
            dict(exceptions=["儿童"]),
            dict(conditions=["年龄大于12岁"]),
        ):
            assert classify(dict(item, **fields), "报表展示")[0] == "PENDING"
        for role in ("primary_def", "formula", "enum_dict", "boundary_patch"):
            assert classify(dict(item, mention_role=role), "报表展示")[0] == "CONFLICTED"
    for kind in ("DISCUSSION_OR_TEMPORAL", "DEFINITIONAL"):
        assert (
            classify(dict(background, triage_category=kind, mention_role="formula"), TEXT)[0]
            == "PENDING"
        )
    status, reason = classify(
        dict(background, triage_category="private-identifier"), "private-source"
    )
    assert status != "EXCLUDED" and "private" not in reason


RULE = dict(
    target="净额",
    business_domain="财务",
    object="订单",
    applicable_scope="境内",
    effective_from="2026-01-01",
    effective_to="2026-06-30",
    statement_type="formula",
    assertion="实付扣减退款",
    formula="实付-退款",
    unit="元",
    precision="0.01",
    grain="订单日",
    conditions=["金额>=0"],
    exceptions=["不含赠票"],
)


def test_statement_schemas_forbid_even_null_extra_fields():
    from pydantic import ValidationError

    for model, fields in (
        (Rule, RULE),
        (Narrative, dict(target="M", assertion="说明", statement_type="skip")),
    ):
        with pytest.raises(ValidationError) as caught:
            model(**fields, extra_note=None)
        assert [e["type"] for e in caught.value.errors()] == ["extra_forbidden"]


def test_rule_identity_requires_verified_context_and_preserves_expression_details():
    source = Rule(**RULE)
    key = semantic_fingerprint(source)
    assert semantic_fingerprint(Rule(**dict(reversed(list(RULE.items()))))) == key
    for change in (
        dict(target="实付"),
        dict(business_domain="运营"),
        dict(object="客票"),
        dict(applicable_scope="境外"),
        dict(effective_from=None),
        dict(effective_to=None),
        dict(statement_type="definition"),
        dict(assertion="不扣减退款"),
        dict(formula="退款-实付"),
        dict(unit="分"),
        dict(precision="0.010"),
        dict(grain="订单月"),
        dict(conditions=["金额>0"]),
        dict(exceptions=["含赠票"]),
    ):
        assert semantic_fingerprint(Rule(**(RULE | change))) != key
    for field in RULE:
        with pytest.raises(ValueError):
            Rule(**{k: v for k, v in RULE.items() if k != field})
    for change in (
        dict(object="未知"),
        dict(applicable_scope="N/A"),
        dict(object="未提供"),
        dict(formula="不适用"),
        dict(conditions=["\u200b"]),
        dict(business_domain=" "),
        dict(applicable_scope="待定"),
        dict(statement_type="unknown"),
        dict(conditions=["   "]),
        dict(exceptions=["待核实"]),
        dict(effective_from="2026-02-29"),
        dict(effective_to="2025-01-01"),
        dict(effective_to="20260101"),
        dict(precision=0.01),
        dict(formula=None),
        dict(claim_sha256="hidden"),
    ):
        with pytest.raises(ValueError):
            Rule(**(RULE | change))


@pytest.mark.parametrize(
    "surface",
    [
        "SUM(ax)",
        "`SUM(ax)`",
        "净额 = SUM(ax)",
        "`净额 = SUM(ax)`",
        *[
            f"| {key} | {value} |"
            for key in ("汇总方式", "聚合方式")
            for value in ("SUM(ax)", "`SUM(ax)`")
        ],
    ],
)
def test_formula_wrappers_are_nonconflicting_but_distinct(surface):
    left = Rule(
        **dict(
            RULE, formula="净额 = SUM(ax)", assertion="净额 = SUM(ax)", conditions=[], exceptions=[]
        )
    )
    right = left.model_copy(update=dict(formula="SUM(ax)", assertion=surface))
    assert not conflicts(left, right) and not conflicts(right, left)
    assert semantic_fingerprint(left) != semantic_fingerprint(right)
    for change in [
        dict(unit="分"),
        dict(grain="甲"),
        dict(precision="1"),
        dict(effective_from=None),
        dict(exceptions=["不含乙"]),
        dict(formula="SUM(bx)"),
        *[
            dict(assertion=s)
            for s in [
                "其他 = SUM(ax)",
                "SUM(ax)，仅限甲",
                "| 汇总方式 | SUM(ax) | 甲 |",
                "| 描述 | SUM(ax) |",
                "sum(ax)",
                "SUM(ax)+1",
                "净额 = `SUM(ax)`",
            ]
        ],
    ]:
        assert conflicts(left, right.model_copy(update=change))


def test_formula_comparison_skips_distinct_rhs_and_reuses_validation(monkeypatch):
    from semantica_agent.modules.distillation import evidence_identity as identity

    calls = []
    validate = identity.valid_verbatim_aggregate

    def counted(expression):
        calls.append(expression)
        return validate(expression)

    monkeypatch.setattr(identity, "valid_verbatim_aggregate", counted)

    def formula(text):
        return Rule(**dict(RULE, formula=text, assertion=text, conditions=[], exceptions=[]))

    left = formula("净额 = SUM(unique_amount)")
    for i in range(10):
        assert conflicts(left, formula(f"SUM(other_{i})"))
    assert calls == []
    right = formula("SUM(unique_amount)")
    for _ in range(10):
        assert not conflicts(left, right)
    assert len(calls) <= 2


def test_only_incompatible_assertions_sharing_a_window_and_subject_conflict():
    left = Rule(**RULE)
    for change in (
        dict(effective_from="2026-06-30", effective_to=None, formula="实付"),
        dict(effective_from=None, effective_to="2026-01-01", formula="实付"),
        dict(effective_from=None, effective_to=None, exceptions=[]),
        dict(unit="美元"),
        dict(precision="1"),
        dict(grain="人次"),
        dict(assertion="改用应付金额"),
        dict(applicable_scope=RULE["applicable_scope"] + " ", formula="实付"),
    ):
        right = Rule(**(RULE | change))
        assert conflicts(left, right) and conflicts(right, left)
    for change in (
        dict(),
        dict(effective_from=None, effective_to=None),
        dict(effective_from="2026-07-01", effective_to=None, formula="实付"),
        dict(statement_type="filter", formula=None, assertion="仅限已出票"),
        dict(conditions=["金额<0"], formula="实付"),
        dict(object="客票", formula="实付"),
        dict(business_domain="运营", formula="实付"),
        dict(applicable_scope="境外", formula="实付"),
        dict(target="实收", formula="实付"),
    ):
        right = Rule(**(RULE | change))
        assert not conflicts(left, right) and not conflicts(right, left)


SKIP = dict(triage_category="SKIP_DISTILL", mention_role="note", statement_type="skip")


def test_overview_restricted_scope_requires_unique_title_corroboration():
    title = "特殊样本"
    text = f"# 指标：{title}"
    mention = dict(SKIP, normalized_term=title, applicable_scope=title, summary_claim=text)
    for titles in ([], [title], [title, "其他样本"]):
        result, _ = classify(
            mention, text, source_kind="OVERVIEW_BOILERPLATE", source_titles=titles
        )
        assert (result == "EXCLUDED") == (titles == [title])
    for change in (
        dict(conditions=["仅甲"]),
        dict(exceptions=["不含乙"]),
        dict(effective_from="2025-01-01"),
        dict(unresolved_terms=["甲"]),
    ):
        assert (
            classify(
                mention | change, text, source_kind="OVERVIEW_BOILERPLATE", source_titles=[title]
            )[0]
            == "PENDING"
        )


def test_overview_h1_excluded_from_required_evidence(monkeypatch):
    from semantica_agent.modules.distillation import evidence_ledger, evidence_sources

    text = "# 指标：M"
    mention = dict(
        SKIP, normalized_term="M", summary_claim="指标：M", _source_kind="OVERVIEW_BOILERPLATE"
    )
    monkeypatch.setattr(
        evidence_sources, "iter_sources", lambda *a, **kw: [(mention, ANCHOR, text)]
    )
    groups = evidence_ledger.gather_many(None, None, user_id="u", frozen={}, targets=["M"])
    (item,) = groups["M"].values()
    assert item.status == "EXCLUDED" and not item.required
    for title in ("## 指标：M", "前缀 # 指标：M", "# 指标：N"):
        assert classify(mention, title, source_kind="OVERVIEW_BOILERPLATE")[0] == "PENDING"
    for change in (
        dict(conditions=["仅工作日"]),
        dict(applicable_scope="仅限甲类"),
        dict(effective_to="2026-01-01"),
    ):
        assert classify(mention | change, text, source_kind="OVERVIEW_BOILERPLATE")[0] == "PENDING"


def test_two_column_field_source_requires_exact_skip_mention():
    row = "| col_a | db.tbl_a |"
    context = dict(source_kind="FIELD_SOURCE", table_header="| 字段 | 来源表 |")
    mention = dict(SKIP, summary_claim=row)
    assert classify(mention, row, **context)[0] == "EXCLUDED"
    for key in ("statement_type", "mention_role", "summary_claim", "triage_category"):
        assert classify(dict(mention, **{key: None}), row, **context)[0] == "PENDING"


def test_classify_excludes_verified_field_source_overview_and_untruncated_preview_only():
    nav_header = "| 变体 | 指纹 | 聚合 | 表达式 | WHERE(业务) | 可拆维度 | 查询次数 |"
    nav_row = "| [variant_001](variant_001.md) | fp_12345678 | `sum` | SUM(col_a) | — | dim_a | 4 |"
    skip_base = {
        "triage_category": "SKIP_DISTILL",
        "mention_role": "note",
        "statement_type": "skip",
        "business_domain": "测试域",
        "applicable_scope": "测试范围",
        "effective_from": None,
        "effective_to": None,
    }
    assert (
        classify(
            skip_base | {"summary_claim": nav_row},
            nav_row,
            source_kind="NAVIGATION_PREVIEW",
            table_header=nav_header,
        )[0]
        == "EXCLUDED"
    )
    assert (
        classify(
            skip_base | {"summary_claim": "改写后的导航行"},
            nav_row,
            source_kind="NAVIGATION_PREVIEW",
            table_header=nav_header,
        )[0]
        == "PENDING"
    )

    field_header = "| 字段 | 来源表 | 用途 |"
    field_row = "| col_a | db.tbl_a | — |"
    assert (
        classify(
            skip_base | {"summary_claim": field_row},
            field_row,
            source_kind="FIELD_SOURCE",
            table_header=field_header,
        )[0]
        == "EXCLUDED"
    )
    assert (
        classify(
            skip_base | {"summary_claim": "- `db.tbl_a`"},
            "- `db.tbl_a`",
            source_kind="FIELD_SOURCE",
            section_title="涉及表",
        )[0]
        == "EXCLUDED"
    )
    assert (
        classify(
            skip_base | {"summary_claim": "- `db.tbl_a` 仅限国内"},
            "- `db.tbl_a` 仅限国内",
            source_kind="FIELD_SOURCE",
            section_title="涉及表",
        )[0]
        == "PENDING"
    )

    for text, next_line in (
        ("## 筛选值分布（多值组合 = 口径不固定，编排器需验证）", None),
        ("## 来源（查询次数累计，消歧③频率排序数据源）", None),
        ("| 维度 | 可拆 | 来源 | 限制 |", "|---|---|---|---|"),
    ):
        assert (
            classify(
                skip_base | {"summary_claim": text},
                text,
                source_kind="VARIANT_BOILERPLATE",
                next_line=next_line,
            )[0]
            == "EXCLUDED"
        )
    assert (
        classify(
            skip_base | {"summary_claim": "| 维度 | 可拆 | 来源 | 限制 |"},
            "| 维度 | 可拆 | 来源 | 限制 |",
            source_kind="VARIANT_BOILERPLATE",
            next_line="| 普通行 | a | b | c |",
        )[0]
        == "PENDING"
    )
    for text in (
        "# 口径变体：样本额(暂)",
        "- variant_id: `001`",
        "- 业务指标名: `样本额(暂)`",
        "- 指标组: `样本额(暂)`",
    ):
        assert (
            classify(
                skip_base | {"summary_claim": text, "applicable_scope": "样本额(暂)"},
                text,
                source_kind="VARIANT_BOILERPLATE",
                variant_title="样本额(暂)",
                source_titles=["样本额(暂)"],
            )[0]
            == "EXCLUDED"
        )
    assert (
        classify(
            skip_base | {"summary_claim": "- variant_id: `001`", "applicable_scope": "样本额(暂)"},
            "- variant_id: `001`",
            source_kind="VARIANT_BOILERPLATE",
            variant_title=None,
            source_titles=["样本额(暂)"],
        )[0]
        == "PENDING"
    )
    assert (
        classify(
            skip_base
            | {"summary_claim": "- 业务指标名: `样本额(暂)`", "applicable_scope": "样本额(暂)"},
            "- 业务指标名: `样本额(暂)`",
            source_kind="VARIANT_BOILERPLATE",
            variant_title="另一指标",
            source_titles=["样本额(暂)"],
        )[0]
        == "PENDING"
    )
    prop_row = "| 物理字段 | `col_a` |"
    assert (
        classify(
            skip_base | {"summary_claim": prop_row, "applicable_scope": "特殊样本"},
            prop_row,
            source_kind="FIELD_SOURCE",
            table_header="| 项目 | 口径 |",
            source_titles=["特殊样本"],
        )[0]
        == "EXCLUDED"
    )
    assert (
        classify(
            skip_base | {"summary_claim": prop_row, "applicable_scope": "特殊样本"},
            prop_row,
            source_kind="FIELD_SOURCE",
            table_header="| 项目 | 口径 |",
            source_titles=[],
        )[0]
        == "PENDING"
    )

    overview_text = (
        "## 消歧提示\n- 同一业务指标多个口径变体，编排器按「看板名 → 维度 → 频率 → 反问」降级消歧"
    )
    assert (
        classify(
            skip_base | {"summary_claim": overview_text},
            overview_text,
            source_kind="OVERVIEW_BOILERPLATE",
        )[0]
        == "EXCLUDED"
    )
    for bad in ("# 指标：仅限国内", "# 指标：有效到", "# 指标：有效结束"):
        assert (
            classify(
                skip_base | {"summary_claim": bad},
                bad,
                source_kind="OVERVIEW_BOILERPLATE",
            )[0]
            == "PENDING"
        )
    assert (
        classify(
            skip_base | {"summary_claim": overview_text, "effective_from": "2026-01-01"},
            overview_text,
            source_kind="OVERVIEW_BOILERPLATE",
        )[0]
        == "PENDING"
    )
