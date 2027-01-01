"""Public projection of frozen declarations, partition roles and grouping descriptors."""

from types import SimpleNamespace

import pytest
from test_verified_variant_evidence import verified
from test_wave16_public_projection import assert_blocked, build_section

from semantica_agent.modules.distillation.field_label_evidence import (
    PublicFieldResolver,
    verified_declaration_lines,
)
from semantica_agent.modules.distillation.native_plan import NativePlan, _business_compatible
from semantica_agent.modules.distillation.public_projection import project_grouping
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

CAPTION = "依赖字段: `col_a`"
HEADING = "## 时间语义"
ROW = "| col_a | ✅ | GROUP BY | — |"


def declaration(assertion, raw, line=1):
    return verified("definition", assertion, line, raw=raw, target="指标甲", unit="不适用")


@pytest.mark.parametrize("marker", ["-", "*", "+", "1.", "2)"])
@pytest.mark.parametrize("prefix", ["", HEADING + "\n"])
def test_source_bullet_can_be_omitted_from_assertion(marker, prefix):
    raw = f"{prefix}{marker} {CAPTION}"
    claim = declaration(prefix + CAPTION, raw)
    matches = list(verified_declaration_lines(claim, raw.splitlines(), {}))
    assert matches == ([(1, 2)] if prefix else [(1,)])


@pytest.mark.parametrize(
    "assertion,raw",
    [
        (CAPTION, f"- {CAPTION}，仅限甲"),
        (CAPTION, f"- {CAPTION}\n* 依赖字段: `col_b`"),
        (CAPTION, f"依赖字段: `col_b`\n- {CAPTION}"),
        (f"- {CAPTION}", f"* {CAPTION}"),
        (f"- {CAPTION}", CAPTION),
        (f"{HEADING}\n{CAPTION}", f"{HEADING}\n仅限甲\n- {CAPTION}"),
    ],
)
def test_bullet_alignment_preserves_full_caption_and_contiguity(assertion, raw):
    claim = declaration(assertion, raw)
    assert not list(verified_declaration_lines(claim, raw.splitlines(), {}))


def test_bullet_alignment_never_combines_sources():
    assertion = f"{HEADING}\n{CAPTION}"
    claim = declaration(assertion, HEADING)
    claim.sources.extend(declaration(assertion, f"- {CAPTION}", 2).sources)
    assert not list(verified_declaration_lines(claim, [HEADING, f"- {CAPTION}"], {}))


@pytest.mark.parametrize("options", [{"table_row": True}, {"grouping": "col_a"}])
def test_rows_require_exact_markers(options):
    raw = f"- {ROW}"
    assert not list(verified_declaration_lines(declaration(ROW, raw), [raw], {}, **options))


TABLE = "cat_a.ns_a.tbl_a"
COLUMNS = ("col_a", "col_b", "col_p")


def catalog(
    partitions=("col_p",), comment="", other="", project="demo", *,
    missing=None, duplicate=False, **metadata,
):
    table = dict(
        table_fqn=TABLE,
        project_id=project,
        batch_id="pin",
        columns=[
            {"column_name": "col_a", "column_comment": other},
            {"column_name": "col_b"},
            {"column_name": "COL_P", "column_comment": comment},
        ],
        partition_columns=partitions,
    )
    if missing:
        del table[missing]
    if duplicate:
        table["columns"].append({"column_name": "col_p"})
    table.update(metadata)
    return PinnedZoneBCatalog.from_tables([table], b_snapshot_ref="pin", project_id=project)


def filter_plan(field="col_p", role=None, **options):
    lines = [
        "SUM(col_b)",
        f"table: {TABLE}",
        "## WHERE 过滤条件",
        "| 条件 | 说明 |",
        "|---|---|",
        f"| {field} = '<time>' | 值仅示例 |",
    ]
    claims = [
        verified(kind, lines[i - 1], i, target="指标甲", object="对象甲", unit="不适用")
        for i, kind in [(1, "formula"), (2, "definition"), (6, "filter")]
    ]
    if role:
        lines.extend([HEADING, role])
        claims.append(declaration(role, role, len(lines)))
    plan = NativePlan(
        {},
        claims,
        True,
        zone_b_catalog=catalog(**options),
        document_texts={("a", "v1"): "\n".join(lines)},
    )
    plan.build()
    assert not any(name in str(plan.docs).casefold() for name in COLUMNS)
    return plan


@pytest.mark.parametrize(
    "comment,expected", [("", "分区字段"), ("分区字段", "分区字段"), ("甲类别", "甲类别")]
)
def test_partition_example_uses_comment_then_unique_role(comment, expected):
    plan = filter_plan(comment=comment)
    assert not plan.review_blockers, plan.review_blockers
    assert [f.public_field for f in plan.claims[0].delivered_facts] == [expected]
    topics = [doc for path, doc in plan.docs.items() if path.startswith("knowledge/")]
    assert any(expected in doc["markdown"] for doc in topics)


@pytest.mark.parametrize(
    "options",
    [
        {"field": "col_a"},
        {"partitions": ()},
        {"partitions": ("col_p", "col_a")},
        {"other": "分区字段"},
        {"project": "other"},
        {"field": "col_a", "other": "分区字段"},
        {"partitions": (), "comment": "分区字段"},
        {"partitions": ("col_a", "col_p"), "comment": "分区字段"},
        {"other": "分区字段", "comment": "分区字段"},
        {"missing": "project_id"},
        {"missing": "batch_id"},
        {"missing": "batch_id", "snapshot_ref": "pin"},
        {"snapshot_ref": "pin", "batch_id": "wrong"},
    ],
)
def test_unproven_or_colliding_partition_filter_blocks(options):
    plan = filter_plan(**options)
    assert any(b["code"] == "FILTER_FIELD_UNPROVEN" for b in plan.review_blockers)


@pytest.mark.parametrize("role", ["分区字段: `col_a`", "| col_a | 分区字段 |"])
@pytest.mark.parametrize("comment", ["", "分区字段"])
def test_zone_a_partition_claim_blocks_conflicting_zone_b_role(role, comment):
    plan = filter_plan(role=role, comment=comment)
    assert any(b["code"] == "FILTER_FIELD_UNPROVEN" for b in plan.review_blockers)
    assert not plan.docs


def test_partition_proof_cannot_be_created_or_transferred_by_copying():
    unproven = catalog(missing="batch_id").tables[0]
    copied = PinnedZoneBCatalog.from_tables([unproven], b_snapshot_ref="pin", project_id="demo")
    assert copied.tables[0].unique_partition_column() is None
    proven = catalog().tables[0]
    assert proven.unique_partition_column() == "col_p"
    for key in ("project_id", "snapshot_ref", "table_fqn"):
        assert proven.model_copy(update={key: "other"}).unique_partition_column() is None


def test_partition_conflict_in_secondary_comment_blocks_even_with_safe_business_label():
    columns = [
        {"column_name": "col_a", "column_business_comment": "甲类别", "comment": " 分区字段 "},
        {"column_name": "col_b"},
        {"column_name": "col_p"},
    ]
    plan = filter_plan(columns=columns)
    assert any(b["code"] == "FILTER_FIELD_UNPROVEN" for b in plan.review_blockers)


def test_partition_requires_unique_column_membership():
    candidate = SimpleNamespace(
        evidence=SimpleNamespace(source_tables=[TABLE]),
        claim=declaration(CAPTION, CAPTION),
    )
    resolver = PublicFieldResolver(candidate, (), {}, (), COLUMNS, catalog(("col_x",)))
    assert resolver.resolve("col_x") is None
    resolver.catalog = catalog()
    assert resolver.resolve("tbl_b.col_p") is None
    assert resolver.resolve("tbl_a.COL_P") == "分区字段"
    resolver.catalog = catalog(duplicate=True)
    assert resolver.resolve("col_p") is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("col_a", "甲类别"),
        ("`col_a`", "甲类别"),
        ("col_a 维度", "甲类别 维度"),
        ("`COL_A`  维度", "甲类别 维度"),
        ("维度：col_a", "维度：甲类别"),
        ("按col_a或`col_a`", "按甲类别或甲类别"),
    ],
)
def test_grouping_projects_descriptors_and_target_fallback(text, expected):
    rule = declaration(ROW, ROW).statement.model_copy(
        update=dict(target=text, object=text, applicable_scope=text, display_label=None)
    )
    projected = project_grouping(rule, "col_a", "甲类别")
    assert projected.assertion == "可按甲类别分组。"
    assert projected.object == projected.applicable_scope == projected.display_label == expected
    assert projected.target == rule.target == text
    assert _business_compatible(projected, restricted=COLUMNS)
    explicit = rule.model_copy(update=dict(display_label=f"甲：{text}"))
    assert project_grouping(explicit, "col_a", "甲类别").display_label == f"甲：{expected}"


@pytest.mark.parametrize(
    "text",
    [
        "col_a_extra",
        "x_col_a",
        "tbl_a.col_a",
        "tbl. col_a",
        "tbl . `col_a`",
        "tbl．col_a",
        "`col_a`\t． tbl",
        "col_a.col_b",
        "tbl_a.`col_a`",
        "`col_a`.col_b",
        "`col_a",
        "col_a`",
        "col_a1",
        "1col_a",
    ],
)
def test_grouping_does_not_rewrite_partial_or_qualified_tokens(text):
    rule = declaration(ROW, ROW).statement.model_copy(
        update=dict(object=text, target=text, display_label=None)
    )
    projected = project_grouping(rule, "col_a", "甲类别")
    assert projected.object == text and projected.display_label is None


@pytest.mark.parametrize("following", ["  仅限甲", "\n\t仅限甲", "- 依赖字段: `col_b` | 仅限甲"])
def test_omitted_bullet_cannot_hide_qualifiers_or_competing_captions(following):
    assert_blocked(build_section("时间语义", CAPTION, raw=f"- {CAPTION}\n{following}"))


@pytest.mark.parametrize("continuation", ["  仅限甲", "\t仅限甲"])
def test_omitted_bullet_checks_continuation_beyond_single_line_anchor(continuation):
    lines = [f"- {CAPTION}", continuation]
    assert not list(verified_declaration_lines(declaration(CAPTION, lines[0], line=1), lines, {}))
    lines_with_blank = [f"- {CAPTION}", "", continuation]
    assert not list(
        verified_declaration_lines(
            declaration(CAPTION, lines_with_blank[0], line=1), lines_with_blank, {}
        )
    )


@pytest.mark.parametrize("scope", ["tbl. col_a", "tbl . `col_a`", "tbl．col_a"])
def test_qualified_grouping_scope_fails_disclosure_validation(scope):
    rule = declaration(ROW, ROW).statement.model_copy(update=dict(applicable_scope=scope))
    projected = project_grouping(rule, "col_a", "甲类别")
    assert projected.applicable_scope == scope
    assert not _business_compatible(projected, restricted=COLUMNS)


def test_grouping_leaves_other_restricted_fields_for_disclosure_guard():
    rule = declaration(ROW, ROW).statement.model_copy(
        update=dict(object="col_a 和 col_b 维度", display_label="乙类别")
    )
    projected = project_grouping(rule, "col_a", "甲类别")
    assert projected.object == "甲类别 和 col_b 维度"
    assert projected.display_label == "乙类别"
    assert not _business_compatible(projected, restricted=COLUMNS)
