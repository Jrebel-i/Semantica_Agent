"""Frozen formula ownership, placeholder declarations and receipt presence."""

import pytest
from test_verified_variant_evidence import verified
from test_wave19f_variant_ownership import variants

from semantica_agent.modules.distillation import sql_variant_plan as plan
from semantica_agent.modules.distillation.evidence_identity import Narrative, semantic_fingerprint
from semantica_agent.modules.distillation.verified_variant_evidence import (
    ContributionKind,
    DeliveryKind,
)

TARGET = "target_a"
TITLE = f"口径变体：{TARGET}"
CAPTION = "计算表达式"
FORMULA = "SUM(col_a)"
TABLE = "db_a.tbl_a"
FIELD = f"| col_a | {TABLE} | — |"
GROUP = "| col_b | ✅ | GROUP BY | — |"
PREDICATE = "| col_c = 1 | 必须执行 |"
WHERE = f"## WHERE 过滤条件\n| 条件 | 说明 |\n| --- | --- |\n{PREDICATE}"
SHORT = "- 聚合: `SUM(...)`"


def claim(kind, assertion, line, scope="全部", *, target=TARGET, **kwargs):
    return verified(
        kind,
        assertion,
        line,
        target=target,
        object=target,
        applicable_scope=scope,
        business_domain="domain_a",
        unit="不适用",
        **kwargs,
    )


@pytest.mark.parametrize("title", [TARGET, TITLE])
def test_formula_caption_inherits_only_its_single_root(title):
    text = (
        f"# {title}\n## {CAPTION}\n{FORMULA}\n## 涉及字段\n{FIELD}\n"
        f"## 涉及表\n- `{TABLE}`\n{WHERE}\n## 聚合方式\n{SHORT}"
    )
    owner = claim("formula", FORMULA, 3, CAPTION)
    field = claim("definition", FIELD, 5, "涉及字段")
    table = claim("definition", TABLE, 7, title, raw=f"- `{TABLE}`")
    predicate = claim("filter", PREDICATE, 11, title)
    aggregate = claim("definition", SHORT, 13, title)
    (candidate,) = variants(text, owner, field, table, predicate, aggregate)
    assert all(peer in candidate.peers for peer in (field, table, predicate))
    assert candidate.metadata == [aggregate]
    assert candidate.evidence.source_tables == [TABLE]
    assert candidate.evidence.filter_predicates == ["col_c = 1"]
    assert not candidate.filter_mismatch


@pytest.mark.parametrize(
    "damage",
    [
        "wrong_root",
        "second_root",
        "second_formula",
        "same_formula",
        "scope",
        "target",
        "setext",
        "merged",
        "text_a",
        "SUM(col_b)",
        "fenced",
        "nested",
        "dropped",
        "excluded",
    ],
)
def test_caption_cannot_prove_ambiguous_or_unrelated_ownership(damage):
    title = "target_b" if damage == "wrong_root" else TITLE
    heading = f"## {CAPTION}"
    if damage == "fenced":
        heading = f"```\n{heading}\n```"
    if damage in ("text_a", "SUM(col_b)"):
        heading += f"\n{damage}"
    if damage == "nested":
        heading += "\n### Formula"
    text = f"# {title}\n{heading}\n{FORMULA}\n## 涉及字段\n{FIELD}"
    n = len(text.splitlines())
    owner = claim("formula", FORMULA, n - 2, "公式" if damage == "scope" else CAPTION)
    peer = claim(
        "definition", FIELD, n, "涉及字段", target="target_b" if damage == "target" else TARGET
    )
    claims = [owner, peer]
    if damage == "setext":
        text += "\ntarget_b\n==="
    if damage == "merged":
        text += f"\n## {CAPTION}\n{FORMULA}"
        owner.sources.extend(claim("formula", FORMULA, n + 2, CAPTION).sources)
    if damage == "second_root":
        text += "\n# target_b"
    if damage in ("second_formula", "same_formula"):
        other = FORMULA if damage == "same_formula" else "SUM(col_b)"
        text += f"\n## {CAPTION}\n{other}"
        claims.append(claim("formula", other, n + 2, CAPTION))
    candidates = variants(
        text,
        *claims,
        dropped_lines={2} if damage == "dropped" else set(),
        excluded_spans={TARGET: {("a", "v1", 1, 1)}} if damage == "excluded" else {},
    )
    assert candidates and all(peer not in c.peers for c in candidates)


def test_qualified_formula_h1_owns_field_without_caption_h2():
    text = f"# 公式：{TARGET}\n{FORMULA}\n## 涉及字段\n{FIELD}"
    field = claim("definition", FIELD, 4, "涉及字段")
    (candidate,) = variants(text, claim("formula", FORMULA, 2, "公式"), field)
    assert field in candidate.peers
    assert candidate.evidence.source_tables == [TABLE]


@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("gap", ["", "\n"])
def test_caption_owns_first_expression_inside_fence(fence, gap):
    text = f"# {TITLE}\n## {CAPTION}\n{gap}{fence}sql\n{FORMULA}\n{fence}\n## 涉及字段\n{FIELD}"
    n = len(text.splitlines())
    owner = claim("formula", FORMULA, n - 3, CAPTION)
    owner.sources.extend(claim("formula", FORMULA, n - 3, CAPTION).sources)
    field = claim("definition", FIELD, n, "涉及字段")
    (candidate,) = variants(text, owner, field)
    assert field in candidate.peers


@pytest.mark.parametrize(
    "prefix", ["```sql\ntext_a", "~~~sql\nSUM(col_b)", "```sql\n```", "```sql\n```sql"]
)
def test_caption_rejects_content_or_second_fence_before_expression(prefix):
    text = f"# {TITLE}\n## 涉及字段\n{FIELD}\n## {CAPTION}\n{prefix}\n{FORMULA}"
    owner = claim("formula", FORMULA, len(text.splitlines()), CAPTION)
    field = claim("definition", FIELD, 3, "涉及字段")
    (candidate,) = variants(text, owner, field)
    assert field not in candidate.peers


@pytest.mark.parametrize("prefix", ["text_a", "SUM(col_b)"])
def test_wide_formula_span_cannot_hide_intervening_content(prefix):
    span = f"{prefix}\n{FORMULA}"
    text = f"# {TITLE}\n## {CAPTION}\n{span}\n## 涉及字段\n{FIELD}"
    owner = claim("formula", FORMULA, 3, CAPTION, raw=span)
    field = claim("definition", FIELD, 6, "涉及字段")
    (candidate,) = variants(text, owner, field)
    assert field not in candidate.peers


def test_fenced_headings_cannot_authorize_matching_caption_scopes():
    text = f"~~~\n# {TITLE}\n## {CAPTION}\n~~~\n{FORMULA}\n{FIELD}"
    owner = claim("formula", FORMULA, 5, CAPTION)
    field = claim("definition", FIELD, 6, CAPTION)
    (candidate,) = variants(text, owner, field)
    assert field not in candidate.peers
    assert not candidate.evidence.source_tables


@pytest.mark.parametrize(
    "change",
    [{}, {"effective_from": "2030-02-01"}, {"effective_to": "2030-11-01"}, {"target": "target_b"}],
)
def test_caption_filter_requires_equal_interval_and_exact_target_even_for_alias(change):
    dates = {"effective_from": "2030-01-01", "effective_to": "2030-12-31"}
    text = f"# {TITLE}\n## {CAPTION}\n{FORMULA}\n{WHERE}"
    owner = claim("formula", FORMULA, 3, CAPTION, display_label="target_b", **dates)
    peer = claim("filter", PREDICATE, 7, TITLE, **(dates | change))
    (candidate,) = variants(text, owner, peer)
    assert (peer in candidate.peers) is (not change)
    assert candidate.evidence.filter_predicates == ([] if change else ["col_c = 1"])
    assert candidate.filter_mismatch is bool(change)


def declaration(row, assertion):
    owner = claim("formula", FORMULA, 1)
    peer = claim("definition", assertion, 2, raw=row)
    (candidate,) = variants(f"{FORMULA}\n{row}", owner, peer)
    return candidate


@pytest.mark.parametrize("dash", ["—", "-"])
def test_exact_field_copy_preserves_private_binding(dash):
    row = FIELD.replace("—", dash)
    candidate = declaration(row, f"{row}；col_a 的来源表为 {TABLE}，用途未注明。")
    assert candidate.evidence.source_tables == [TABLE]
    assert any(
        r.kind == ContributionKind.SOURCE_COLUMN
        and r.field == "col_a"
        and r.table == TABLE
        and r.delivery == DeliveryKind.PRIVATE_BINDING_EVIDENCE
        and r.spans[0].start_line == 2
        for r in candidate.contributions
    )


@pytest.mark.parametrize(
    "note",
    [
        "限制栏未列出限制",
        "限制栏为 —，未列明限制",
        "限制栏未注明限制",
        "无限制说明",
    ],
)
def test_exact_group_copy_preserves_dimension(note):
    candidate = declaration(GROUP, f"{GROUP}；可按 col_b 维度拆解，来源为 GROUP BY，{note}。")
    assert candidate.evidence.dimension_columns == ["col_b"]


@pytest.mark.parametrize("method", ["GROUP BY", "字段推断"])
@pytest.mark.parametrize("dash", ["—", "-"])
def test_exact_dimension_copy_preserves_method(method, dash):
    row = GROUP.replace("GROUP BY", method).replace("—", dash)
    candidate = declaration(row, f"{row}；可按 col_b 维度拆解，来源为 {method}，无限制说明。")
    assert candidate.evidence.dimension_columns == ["col_b"]


@pytest.mark.parametrize(
    "frozen,assertion",
    [
        (GROUP.replace("—", "备注"), GROUP + "；备注为空，col_x。"),
        (GROUP, "  " + GROUP + "；备注为空，col_x。"),
        (FIELD.replace("—", "备注"), FIELD + "；备注为空，col_x。"),
        ("  " + GROUP, GROUP + "；无限制说明。"),
        (GROUP + "  ", GROUP + "；无限制说明。"),
        (GROUP, GROUP + "；备注为空，col_x。"),
        (GROUP, GROUP + "；可按 col_b 维度拆解，来源为 字段推断，无限制说明。"),
        (GROUP, GROUP.lstrip("| ") + "；备注为空，col_x。"),
        (FIELD, FIELD.lstrip("| ") + "；备注为空，col_x。"),
    ],
)
def test_invalid_copy_cannot_supply_any_evidence(frozen, assertion):
    candidate = declaration(frozen, assertion)
    assert not candidate.peers
    assert not candidate.contributions
    assert not candidate.evidence.source_tables
    assert not candidate.evidence.dimension_columns
    assert not candidate.evidence.filter_predicates


@pytest.mark.parametrize(
    "extra",
    [
        "排除",
        "禁止",
        "不得",
        "仅限",
        "不含",
        "不适用",
        "col_x",
        "db_x.tbl_x",
    ],
)
@pytest.mark.parametrize("row,note", [(FIELD, "用途未注明"), (GROUP, "无限制说明")])
def test_placeholder_prose_cannot_add_facts(row, note, extra):
    candidate = declaration(row, f"{row}；{note}，{extra}。")
    assert not candidate.peers and not candidate.contributions


@pytest.mark.parametrize(
    "frozen,copy",
    [
        (FIELD.replace("—", "仅限 x_a"), FIELD),
        (FIELD, FIELD.replace("col_a", "col_x")),
        (GROUP, GROUP.replace("—", "-")),
        (GROUP.replace("—", "仅限 x_a"), GROUP),
    ],
)
def test_placeholder_requires_exact_frozen_line(frozen, copy):
    note = "用途未注明" if "col_a" in frozen else "无限制说明"
    assert not declaration(frozen, f"{copy}；{note}。").peers


def test_placeholder_cannot_authorize_other_lines_in_the_same_span():
    candidate = declaration(f"{GROUP}\n{FIELD}", f"{GROUP}；无限制说明。")
    assert not candidate.peers and not candidate.contributions


@pytest.mark.parametrize("receipt", [None, []])
def test_only_absent_receipt_allows_legacy_predicate_inference(receipt):
    owner = claim("formula", FORMULA, 1)
    if receipt is None:
        del owner.sources[0].rules[0]["physical_evidence"]
    assert plan.structured_evidence(owner) == receipt
    (candidate,) = variants(f"{FORMULA}\n{WHERE}", owner)
    assert candidate.filter_mismatch is (receipt is not None)
    assert candidate.evidence.filter_predicates == (["col_c = 1"] if receipt is None else [])


def test_caption_with_process_narrative_peer_does_not_crash():
    text = f"# {TITLE}\n## {CAPTION}\n{FORMULA}\n## 说明\n按流程说明执行。"
    owner = claim("formula", FORMULA, 3, CAPTION)
    narrative = claim("definition", "按流程说明执行。", 5, "全部")
    narrative.statement = Narrative(
        target=TARGET,
        assertion="按流程说明执行。",
        statement_type="process",
        business_domain="domain_a",
        applicable_scope="全部",
    )
    narrative.sources[0].rules[0]["fingerprint"] = semantic_fingerprint(narrative.statement)
    (candidate,) = variants(text, owner, narrative)
    assert candidate.claim is owner


def test_caption_rejects_competing_compound_ratio_prefix_in_span():
    text = f"# {TITLE}\n## {CAPTION}\n{FORMULA} / SUM(col_b)\n{FORMULA}\n## 涉及字段\n{FIELD}"
    owner = claim(
        "formula",
        FORMULA,
        3,
        CAPTION,
        end_line=4,
        raw=f"{FORMULA} / SUM(col_b)\n{FORMULA}",
    )
    field = claim("definition", FIELD, 6, "涉及字段")
    (candidate,) = variants(text, owner, field)
    assert field not in candidate.peers
    assert not candidate.evidence.source_tables


@pytest.mark.parametrize(
    "header,row,expected_tables,expected_dims",
    [
        ("| 字段 | 来源表 | 说明 |", FIELD, [TABLE], []),
        ("| 维度 | 可拆 | 来源 | 限制 |", GROUP, [], ["col_b"]),
    ],
)
def test_exact_row_inside_multiline_table_span_preserves_evidence(
    header, row, expected_tables, expected_dims
):
    sep = "| --- |" + " --- |" * (header.count("|") - 2)
    table = f"{header}\n{sep}\n{row}"
    text = f"# {TITLE}\n## {CAPTION}\n{FORMULA}\n## 涉及字段\n{table}"
    owner = claim("formula", FORMULA, 3, CAPTION)
    decl = claim("definition", row, 5, "涉及字段", end_line=7, raw=table)
    (candidate,) = variants(text, owner, decl)
    assert candidate.evidence.source_tables == expected_tables
    assert candidate.evidence.dimension_columns == expected_dims
