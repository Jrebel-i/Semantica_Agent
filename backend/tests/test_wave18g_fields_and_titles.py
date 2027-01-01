"""Frozen declaration alignment and public metadata projection."""

from types import SimpleNamespace

import pytest
from test_verified_variant_evidence import verified
from test_wave17_public_field_projection import TABLE, catalog

from semantica_agent.modules.distillation.field_label_evidence import (
    PublicFieldResolver,
    declared_identifiers,
    structural_field,
    verified_declaration_lines,
)
from semantica_agent.modules.distillation.public_projection import project_public_prose
from semantica_agent.modules.semantics.extensions import rule_has_expression
from semantica_agent.semantic_audit.public_text import (
    contains_sql_arithmetic,
    mask_metadata_title_dashes,
    unsafe_business_formula,
    unsafe_public_text,
)

CAPTION = "依赖字段: `col_t`"
RAW = f"## 时间语义\n- {CAPTION}"
FLAT = f"时间语义：{CAPTION}"
TITLE = "Alpha Beta - Gamma - Delta"
DATE = "2026-08-19"


def declaration(assertion=FLAT, raw=RAW, line=1):
    return verified("definition", assertion, line, raw=raw, target="Alpha")


@pytest.mark.parametrize(
    "assertion,raw",
    [
        (FLAT, RAW),
        (f"## 时间语义 - {CAPTION}", RAW),
        (f"时间语义 {CAPTION}", RAW),
        (f"时间语义 | {CAPTION}", RAW),
        (f"时间语义—{CAPTION}", RAW),
        (
            "Time semantics Dependency field: `col_t`",
            "## Time semantics\n- Dependency field: `col_t`",
        ),
        ("## 时间语义：依赖字段：`col_t`", "## 时间语义\n- 依赖字段：`col_t`"),
        (
            "Time semantics: Dependency field: `col_t`",
            "### Time semantics\n* Dependency field: `col_t`",
        ),
    ],
)
def test_flattened_declaration_proves_both_lines(assertion, raw):
    claim = declaration(assertion, raw)
    assert structural_field(claim.statement) == "col_t"
    assert list(declared_identifiers(claim.statement)) == ["col_t"]
    assert list(verified_declaration_lines(claim, raw.splitlines(), {})) == [(1, 2)]


@pytest.mark.parametrize(
    "assertion",
    [f"仅限甲组：{CAPTION}", f"Only Alpha: {CAPTION}", f"{FLAT}, `col_b`", "时间语义：甲: `col_t`"],
)
def test_flattening_requires_structural_heading_role_and_one_column(assertion):
    assert structural_field(declaration(assertion).statement) is None


@pytest.mark.parametrize(
    "raw",
    [
        FLAT,
        f"- {CAPTION}",
        "## 时间语义",
        RAW.replace("时间", "日期"),
        RAW.replace("依赖", "来源"),
        RAW.replace("col_t", "col_b"),
        RAW.replace("\n", "\n\n"),
        RAW.replace("\n", "\n甲\n"),
        RAW + "\n  仅限甲组",
        RAW + "\n  , `col_b`",
        RAW + "\n- 依赖字段: `col_b`",
        RAW + "\n- 时间语义：依赖字段: `col_b`",
        RAW + "\n- 时间语义：依赖字段: `col_b`, `col_c`",
    ],
)
def test_flattening_requires_exact_adjacent_frozen_lines(raw):
    assert not list(verified_declaration_lines(declaration(raw=raw), raw.splitlines(), {}))


@pytest.mark.parametrize(
    "raw",
    [
        RAW + "\n  仅限甲组",
        RAW + "\n  , `col_b`",
    ],
)
def test_retained_bullet_cannot_skip_continuation_checks(raw):
    claim = declaration(f"时间语义：- {CAPTION}", raw)
    assert not list(verified_declaration_lines(claim, raw.splitlines(), {}))


def test_bulleted_flattened_single_line_still_requires_separate_heading():
    single = f"- {FLAT}"
    claim = declaration(single, single)
    assert not list(verified_declaration_lines(claim, [single], {}))


def test_flattening_cannot_join_excerpts_or_replace_a_pin():
    heading, bullet = RAW.splitlines()
    claim = declaration(raw=heading)
    claim.sources.extend(declaration(raw=bullet, line=2).sources)
    assert not list(verified_declaration_lines(claim, RAW.splitlines(), {}))
    candidate = SimpleNamespace(
        evidence=SimpleNamespace(source_tables=[TABLE]), claim=declaration()
    )
    resolver = PublicFieldResolver(candidate, (), {}, RAW.splitlines(), (), catalog())
    field = structural_field(candidate.claim.statement)
    assert field == "col_t"
    assert resolver.resolve(field) is None
    assert resolver.resolve("col_p")


@pytest.mark.parametrize(
    "text",
    [
        f"甲 {TITLE}，计数 5，日期 {DATE}。",
        f"甲 {TITLE}、计数 4次、日期 {DATE}",
        f"甲：{TITLE}（计数 5 次，日期 {DATE}）",
        f"甲：Alpha Beta\t-\tGamma（计数 5，日期 {DATE}）",
        f"甲: {TITLE} (计数: 12 条, 日期: {DATE})。",
        f"甲 {TITLE}; 计数 3个; 日期 {DATE}",
        f"甲：| {TITLE} | 5 | {DATE} |",
        f"甲：| {TITLE} | 5 次 | {DATE} |",
    ],
)
def test_dated_counted_metadata_preserves_original_text(text):
    masked = mask_metadata_title_dashes(text)
    assert " - " not in masked and "\t-\t" not in masked
    assert not contains_sql_arithmetic(text)
    assert not unsafe_public_text(text)
    assert not rule_has_expression(text)
    projected = project_public_prose(text, source_text=text)
    assert projected and projected.text == text
    assert unsafe_business_formula(text)


@pytest.mark.parametrize(
    "text",
    [
        "Alpha - Beta",
        "Alpha - Beta Gamma",
        "Alpha - Beta - Gamma Delta",
        "SELECT Alpha Beta, Gamma - Delta Echo",
        "a - b",
        "a -\nb",
        "a\n-\nb",
        "a\u200b - b",
        f"甲 Alpha - Beta Gamma，计数 5，日期 {DATE}",
        f"甲 Alpha Beta - Select，计数 5，日期 {DATE}",
        f"甲 Alpha Beta - Sum（计数 5，日期 {DATE}）",
        f"甲（a = 1）：| {TITLE} | 5 | {DATE} |",
        f"甲（a - b）：{TITLE}，计数 5，日期 {DATE}",
        f"甲：| {TITLE} | 5 | {DATE} | a - b |",
        f"甲：{TITLE}（计数 5，日期 {DATE})",
        f"甲：{TITLE}（计数 5，日期 {DATE}，计数 7）",
        f"甲：{TITLE}（计数 5，日期 {DATE}，a - b）",
        f"甲：{TITLE}（计数 5，日期 {DATE}",
        f"甲：{TITLE}（计数 5，日期 2026-02-30）",
        f"甲：{TITLE}（计数 5，日期 {DATE}）；a - b",
        f"甲：{TITLE}，计数 5，日期 {DATE}，a = 1",
        f"甲：{TITLE}，计数 5，日期 {DATE}，a - b",
        *[
            f"甲 {TITLE}，计数 {count}，日期 {DATE}"
            for count in ("5.5", "5x", "5次次", "5+2", "-5")
        ],
    ],
)
def test_invalid_metadata_and_expressions_stay_private(text):
    assert mask_metadata_title_dashes(text) == text
    assert contains_sql_arithmetic(text)
    assert unsafe_public_text(text)
    assert project_public_prose(text, source_text=text) is None


def test_whitespace_in_function_arguments_cannot_establish_a_title():
    assert unsafe_public_text(f"Alpha Beta Gamma(5,   {DATE})")
    assert unsafe_public_text(f"Alpha Beta Gamma(计数 5,   日期 {DATE})")
    assert unsafe_public_text(f"Alpha   Beta Gamma(计数 5, 日期 {DATE})")
    assert project_public_prose(
        f"Alpha   Beta Gamma(计数 5, 日期 {DATE})",
        source_text=f"Alpha   Beta Gamma(计数 5, 日期 {DATE})",
    ) is None


@pytest.mark.parametrize(
    "sql_prefix",
    [
        "SELECT Alpha Beta, Gamma\n- Delta Echo;\n",
        "SELECT Alpha Beta, Gamma\u200b\n- Delta Echo;\n",
        "SELECT Alpha Beta, Gamma\n- Delta AS Echo\nFROM tbl_a\n",
    ],
)
def test_metadata_record_cannot_mask_adjacent_sql_statement(sql_prefix):
    text = f"{sql_prefix}Alpha Beta - Gamma, 5, {DATE}"
    assert mask_metadata_title_dashes(text) == text
    assert unsafe_public_text(text)
    assert rule_has_expression(text)
    assert project_public_prose(text, source_text=text) is None
