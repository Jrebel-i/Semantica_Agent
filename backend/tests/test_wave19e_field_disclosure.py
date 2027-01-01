"""Field evidence, pinned labels and public source metadata."""

from types import SimpleNamespace

import pytest
from test_verified_variant_evidence import verified

from semantica_agent.modules.distillation.field_label_evidence import (
    PublicFieldResolver,
    _field_declaration,
    declared_identifiers,
    structural_field,
    verified_field_labels,
)
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.public_projection import project_public_prose
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.distillation.sql_variant_plan import document_variants
from semantica_agent.semantic_audit.public_text import unsafe_public_text


def definition(text, line=1):
    return verified("definition", text, line, target="Alpha")


@pytest.mark.parametrize(
    "text,token",
    [
        ("fingerprint: `fp_1234abcd`", "fp_1234abcd"),
        ("version: `v1_2`", "v1_2"),
        ("digest: `sha_abcd`", "sha_abcd"),
        ("| fingerprint | `fp_1234abcd` |", "fp_1234abcd"),
        ("| id | `id_abc` |", "id_abc"),
        ("| hash | `deadbeef` |", "deadbeef"),
        ("| version | `v1_2` |", "v1_2"),
        ("Build ID: `job_01`", "job_01"),
        ("Schema Version: `v1_2`", "v1_2"),
        ("版本号: `v1_2`", "v1_2"),
        ("Release Tag: `rel_01`", "rel_01"),
        *[(f"类型: `{method}`", method) for method in ("sum", "avg", "count", "min", "max")],
        *[(f"| 类型 | `{method}` |", method) for method in ("sum", "avg", "count", "min", "max")],
        ("聚合方式：类型: `sum`", "sum"),
    ],
)
def test_metadata_never_supplies_variant_columns_or_cross_target_restrictions(text, token):
    lines = ["SUM(col_a)", "table: db_a.tbl_a", text, "聚合方式：类型: `sum`"]
    claims = [
        verified("formula", lines[0], target="Alpha"),
        definition(lines[1], 2),
        definition(text, 3),
        verified("definition", lines[3], 4, target="Beta"),
    ]
    raw = "\n".join(lines)
    (variant,), _ = document_variants(claims, raw, {}, {})
    assert all(record.field != token for record in variant.contributions)
    assert not variant.field_labels
    assert token not in set(declared_identifiers(claims[2].statement))
    assert structural_field(claims[2].statement) is None
    plan = NativePlan({}, claims, True, document_texts={("a", "v1"): raw})
    plan.build()
    assert token not in plan.restricted_identifiers
    assert {"col_a", "tbl_a"} <= plan.restricted_identifiers
    assert project_public_prose(
        lines[3],
        source_text=lines[3],
        restricted_identifiers=plan.restricted_identifiers,
        strict_sql=False,
    )


@pytest.mark.parametrize(
    "text,field",
    [
        ("Label: col_b", "col_b"),
        ("Label: `col_b`", "col_b"),
        ("状态: col_b", "col_b"),
        ("`col_b` (状态)", "col_b"),
        ("| 状态 | col_b |", "col_b"),
        ("Label: run_date", "run_date"),
        ("Label: job_id", "job_id"),
        ("任务编号: task_id", "task_id"),
        ("Label: userId", "userid"),
    ],
)
def test_unproved_physical_identifiers_stay_restricted_and_never_leak_to_public_tree(text, field):
    lines = ["SUM(col_a)", "table: db_a.tbl_a", text]
    claims = [
        verified("formula", lines[0], target="Alpha"),
        definition(lines[1], 2),
        definition(text, 3),
    ]
    raw = "\n".join(lines)
    (variant,), _ = document_variants(claims, raw, {}, {})
    assert all(record.field != field for record in variant.contributions)
    assert not variant.field_labels
    assert field in set(declared_identifiers(claims[2].statement))
    plan = NativePlan({}, claims, True, document_texts={("a", "v1"): raw})
    plan.build()
    assert field in plan.restricted_identifiers
    serialized = str(plan.docs).casefold()
    assert field not in serialized


@pytest.mark.parametrize(
    "key",
    "fingerprint hash digest checksum version revision id uuid token type kind method mode "
    "status format 类型 方式 状态 版本 指纹 摘要 编号 编码".split(),
)
def test_unconfirmed_technical_keys_do_not_prove_fields_in_either_direction(key):
    for text in (f"{key}: `col_a`", f"col_a ({key})"):
        assert _field_declaration(text) is None
        assert not verified_field_labels([definition(text)], document_text=text)


@pytest.mark.parametrize(
    "token", ["SUM", "avg", "count", "Min", "max", "fp_1234abcd", "sha_abcd", "deadbeef"]
)
def test_label_alone_cannot_turn_methods_or_digests_into_columns(token):
    assert _field_declaration(f"甲项: `{token}`") is None
    assert _field_declaration(f"{token} (Alpha Label)") is None


@pytest.mark.parametrize(
    "text,confirmed,table",
    [
        ("Alpha Label: `col_a`", (), None),
        ("`col_a` (甲项)", (), None),
        ("Alpha: `COL_A`", ("col_a",), None),
        ("label_a: `col_a`", ("col_a",), None),
        ("`col_a` (Alpha)", ("col_a",), None),
        ("Alpha: `db_a.tbl_a.col_a`", (), "db_a.tbl_a"),
        ("| col_a | db_a.tbl_a | — |", (), "db_a.tbl_a"),
        ("| Alpha Label | `col_a` |", (), None),
        ("| 甲项 | `col_a` |", (), None),
    ],
)
def test_independent_proof_and_human_labels_preserve_declarations(text, confirmed, table):
    assert _field_declaration(text, confirmed)[:2] == ("col_a", table)


@pytest.mark.parametrize(
    "caption",
    ["依赖字段", "关联字段", "分区字段", "时间语义: 依赖字段", "dependency field", "source column"],
)
def test_structural_roles_still_prove_and_restrict_fields(caption):
    text = f"{caption}: `col_a`"
    rule = definition(text).statement
    assert _field_declaration(text)[0] == structural_field(rule) == "col_a"
    assert set(declared_identifiers(rule)) == {"col_a"}


def test_discovery_keeps_dimensions_and_explicit_fields_even_when_named_like_methods():
    text = "类型: avg\n聚合方式：类型: count\n| col_a | ✅ | — |\n依赖字段: `sum`, `col_b`"
    rule = definition(text).statement
    assert set(declared_identifiers(rule)) == {"col_a", "col_b", "sum"}
    assert structural_field(rule) is None


@pytest.mark.parametrize("damage", [None, "missing", "changed", "unlinked"])
def test_private_label_requires_exact_frozen_source_and_rule_link(damage):
    text = "Alpha Label: `col_a`"
    claim = definition(text)
    source = claim.sources[0]
    if damage == "missing":
        source.fingerprint = None
    elif damage == "changed":
        text = "- " + text
    elif damage == "unlinked":
        source.rules = []
    labels = verified_field_labels([claim], document_text=text)
    if damage:
        assert not labels
    else:
        (label,) = labels
        assert (label.field, label.label) == ("col_a", "Alpha Label")
        assert label.claim_fingerprint == source.rules[0]["fingerprint"]
        assert label.spans == tuple(claim.spans())


def resolver(*, second="Beta Label", partitions=("col_p",), lines=(), damage=None):
    columns = [
        {"column_name": "col_a", "column_comment": "Alpha Label"},
        {"column_name": "col_b", "column_comment": second},
        {"column_name": "col_p"},
    ]
    if damage == "duplicate":
        columns.append({"column_name": "COL_A", "column_comment": "Alpha Label"})
    tables = ["cat_a.db_a.tbl_a"]
    if damage == "ambiguous":
        tables.append("cat_b.db_a.tbl_a")
    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn=table,
                project_id="demo",
                batch_id="pin",
                columns=columns,
                partition_columns=partitions,
            )
            for table in tables
        ],
        b_snapshot_ref="pin",
        project_id="demo",
    )
    if damage == "stale":
        catalog = catalog.model_copy(update={"b_snapshot_ref": "other"})
    claim = definition("依赖字段: `col_a`")
    if damage == "project":
        claim.sources[0].anchor["project_id"] = "other"
    candidate = SimpleNamespace(claim=claim, evidence=SimpleNamespace(source_tables=["db_a.tbl_a"]))
    return PublicFieldResolver(candidate, (), {}, lines, (), catalog)


def test_unique_pinned_labels_can_be_reused_only_for_the_same_field():
    labels = resolver()
    assert labels.resolve("col_a") == labels.resolve("tbl_a.col_a") == "Alpha Label"
    assert labels.resolve("col_b") == "Beta Label"
    collision = resolver(second="ALPHA Label")
    assert collision.resolve("col_a") == "Alpha Label"
    assert collision.resolve("col_b") is None


@pytest.mark.parametrize("damage", ["ambiguous", "duplicate", "project", "stale"])
def test_pinned_label_requires_unique_field_in_current_project_and_snapshot(damage):
    assert resolver(damage=damage).resolve("col_a") is None


def test_partition_fallback_needs_one_confirmed_uncontested_partition():
    assert resolver().resolve("col_p") == "分区字段"
    assert resolver(partitions=()).resolve("col_p") is None
    assert resolver(partitions=("col_p", "col_b")).resolve("col_p") is None
    assert resolver(lines=["分区字段: `col_b` "]).resolve("col_p") is None


TITLE = "Panel Alpha - QRT - ZX"
DATE = "2026-07-14"
ROW = f"| {TITLE} | 5 | {DATE} |"


@pytest.mark.parametrize(
    "text",
    [
        ROW,
        f"| {DATE} | 5 | {TITLE} |",
        f"来源（频次排序）：看板 {TITLE}；查询次数 4；最近使用 {DATE}。",
    ],
)
def test_complete_dashed_title_metadata_preserves_original_text(text):
    assert not unsafe_public_text(text)
    projected = project_public_prose(text, source_text=text)
    assert projected and projected.text == text


@pytest.mark.parametrize(
    "text",
    [
        ROW.replace(TITLE, "Alpha - Beta"),
        ROW.replace(TITLE, "col_a - col_b"),
        ROW.replace(TITLE, "Panel Alpha - Beta X"),
        ROW.replace(TITLE, "Panel Alpha - Order X"),
        f"| Panel Alpha - Beta X | 5 | 7 | {DATE} |",
        f"| Panel Alpha - Beta X | 5 | - | 1 | {DATE} |",
        ROW.replace("QRT", "Group BY"),
        ROW.replace("QRT", "Select A"),
        ROW.replace("QRT", "Sum A"),
        ROW.replace("QRT", "A"),
        ROW.replace("ZX", "Team col_a"),
        ROW.replace("ZX", "Team B + C"),
        ROW.replace("ZX", "Team B - C"),
        ROW.replace(DATE, "2026-02-30"),
        ROW.replace("| 5 |", "｜ 5 ｜"),
        ROW.replace("| 5 |", r"\| 5 |"),
        f"| {TITLE} | 5 |",
        f"| {TITLE} | {DATE} |",
        f"{ROW}\ncol_a - col_b",
        *[
            row
            for cell in ("SELECT col_a FROM tbl_a", "/* x */", "-- x", "col_a")
            for row in (f"| {cell} {ROW}", f"{ROW} {cell} |")
        ],
    ],
)
def test_dashed_title_never_masks_expressions_extra_cells_or_partial_rows(text):
    assert unsafe_public_text(text)
    assert project_public_prose(text, source_text=text) is None


def test_dashed_title_with_appended_sql_clause_is_rejected_by_projection():
    text = f"{ROW}\nGROUP BY col_a"
    assert project_public_prose(text, source_text=text) is None
