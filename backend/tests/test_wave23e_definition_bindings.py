"""Synthetic definition tables from candidate ownership through native binding."""

from itertools import permutations
from types import SimpleNamespace

import pytest

from semantica_agent.modules.distillation.evidence_identity import (
    Rule,
    evidence_fingerprint,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.mapping_evidence import CandidateIndex, definition_rows
from semantica_agent.modules.distillation.migration_mappings import (
    BindingOutcome,
    assess_definition_binding,
)
from semantica_agent.modules.distillation.native_plan import Claim
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

HEADER = ["| 属性 | 值 |", "| :--- | ---: |"]
NAME = "| 指标名称 | 指标甲 UNIT_A |"
TABLE = "| 数据表 | `db_a.tbl_a` |"
COLUMN = "| 物理字段 | `col_val` |"
CORE = [NAME, TABLE, COLUMN]
META = [
    "| 业务时间 | col_time |",
    "| 分区字段 | col_part |",
    "| 汇总方式 | SUM |",
    "| 业务粒度 | col_k |",
    "| 单位 | UNIT_A |",
    "| 精度 | 2 |",
    "| 备注 | 文本甲 |",
]
SCHEMA = dict(
    table_fqn="cat_a.db_a.tbl_a",
    query_policy="queryable",
    columns=[dict(name=c) for c in ("col_k", "col_val", "col_time", "col_part", "col_b")],
    grain_candidates=["col_k"],
    partition_columns=["col_part"],
)
OWNER = dict(
    name="group_a",
    ontology=[
        dict(concept="concept_a", identify_by=[], annotations=dict(semantica=dict(ref="concept:a")))
    ],
)
RECEIPT = dict(proposed_table_ref="db_a.tbl_a", proposed_column="col_val", b_column_verified=True)


def evaluate(rows, span, *, mention_span=None, tables=(SCHEMA,), receipt=None, **changes):
    first, last = mention_span or span
    anchor = dict(doc_id="d", version_id="v", section_id="s", start_line=first, end_line=last)
    mention = dict(anchor, mention_id="m", normalized_term="指标甲", statement_type="definition")
    item = dict(
        anchor,
        start_line=span[0],
        end_line=span[1],
        term="指标甲",
        proposed_table_ref="db_a.tbl_a",
        proposed_column="col_val",
    )
    index = CandidateIndex(dict(graph=[dict(zone="B", kind="table", payload=t) for t in tables]))
    index.load_document(dict(doc_id="d", version_id="v", mentions=[mention], candidates=[item]))
    text = "\n".join(rows[first - 1 : last])
    frozen = [dict(text=row, line_no=i, section_id="s") for i, row in enumerate(rows, 1)]
    enriched = index.enrich(mention, text, full_lines=frozen)
    (projected,) = enriched.get("physical_candidates", [None])
    rule = Rule(
        statement_type="definition",
        target="指标甲",
        assertion="指标甲的定义。",
        business_domain="域甲",
        object="对象甲",
        applicable_scope="范围甲",
        effective_from=None,
        effective_to=None,
        grain="不适用",
        precision="不适用",
        unit="UNIT_A",
        formula=None,
        conditions=[],
        exceptions=[],
    ).model_copy(update=changes)
    anchor.update(project_id="p", parser_version="v1")
    source = SimpleNamespace(
        anchor=anchor,
        fingerprint=evidence_fingerprint(anchor, text),
        rules=[dict(fingerprint=semantic_fingerprint(rule), mention_ids=["m"])],
    )
    evidence = receipt or projected
    claim = Claim(rule, sources=[source], mapping_evidence=[evidence] if evidence else [])
    catalog = PinnedZoneBCatalog.from_tables(tables, b_snapshot_ref="b")
    docs = {}
    decision = assess_definition_binding(
        docs, catalog, lambda key: rows if key == ("d", "v") else [], claim, OWNER, "concept:a"
    )
    if decision.outcome != BindingOutcome.BOUND:
        assert not docs
    return projected, decision, docs


@pytest.mark.parametrize("core", [CORE, [NAME, "| 指标字段 | col_val |", TABLE]])
@pytest.mark.parametrize("span", [(3, 5), (1, 12), (3, 9)])
@pytest.mark.parametrize("mention", [None, (3, 3)])
def test_definition_materializes_exact_verified_field(core, span, mention):
    rows = [*HEADER, *core, *META]
    projected, decision, docs = evaluate(rows, span, mention_span=mention)
    assert projected.items() >= RECEIPT.items()
    assert decision.outcome == BindingOutcome.BOUND, decision.message
    (model,) = [doc for path, doc in docs.items() if path.startswith("semantic_models/")]
    (mapping,) = [doc for path, doc in docs.items() if path.startswith("mappings/")]
    assert mapping["semantic_model_ref"]["name"] == model["name"]
    (binding,) = mapping["nonportable_extensions"][0]["data"]["bindings"]
    assert binding["ref"] == decision.ref
    (dataset,) = model["datasets"]
    (field,) = [
        f for f in dataset["fields"] if binding["fields"] == [dataset["name"] + "." + f["name"]]
    ]
    assert dataset["source"] + "." + field["expression"]["sql"] == "cat_a.db_a.tbl_a.col_val"


@pytest.mark.parametrize("span", [(1, 3), (1, 8)])
def test_plain_name_needs_no_unit_suffix(span):
    rows = ["| 指标名称 | 指标甲 |", TABLE, COLUMN, *META[:4], "| 状态 | 甲 |"]
    projected, decision, _ = evaluate(rows, span, unit="不适用")
    assert projected == RECEIPT
    assert decision.outcome == BindingOutcome.BOUND


@pytest.mark.parametrize("roles", list(permutations(CORE)))
def test_roles_can_surround_benign_metadata(roles):
    rows = [*HEADER, roles[0], *META[:5], *roles[1:]]
    assert definition_rows("\n".join(rows)) == ("指标甲 UNIT_A", "db_a.tbl_a", "col_val")
    name_line = rows.index(NAME) + 1
    _, decision, _ = evaluate(rows, (1, len(rows)), mention_span=(name_line, name_line))
    assert decision.outcome == BindingOutcome.BOUND


@pytest.mark.parametrize("position", ["before", "inside", "after"])
@pytest.mark.parametrize(
    "unsafe",
    [
        "| 公式 | col_val + col_b |",
        "| 表达式 | col_val |",
        "| 计算方式 | 甲 |",
        "| 算法 | 甲 |",
        "| 字段 | col_b |",
        "| 指标字段 | col_val |",
        "| 来源表 | db_a.tbl_b |",
        "| 名称 | 指标乙 |",
        "| 条件 | col_b > 0 |",
        "| 筛选 | 甲 |",
        "| 过滤 | 甲 |",
        "| WHERE | 甲 |",
        "| 排除 | 甲 |",
        "| 汇总方式 | col_val + col_b |",
        "| 汇总方式 | SUM(col_b) |",
        "| 汇总方式 | ROUND(col_val) |",
        "| 汇总方式 | SUM(col_val + col_b) |",
        "| 备注 | `   ` |",
        *[
            f"| {key} | 甲 |"
            for key in (
                "来源字段",
                "物理字段：",
                "来源表名",
                "来源列名",
                "_名称_",
                "ｃｏｌｕｍｎ",
                "**来源字段**：",
                "*表名*",
                "`来源列`",
                "计算公式",
                "formula",
                "expression",
                "filter",
                "condition",
                "filter_predicate",
                "角色",
                "role",
            )
        ],
        "| 说明 | col_b IN (1) |",
        "| 备注 | col_val 或 col_b |",
        "| 备注 | col_val,col_b |",
        "| 备注 | 甲 | 乙 |",
        "| 备注 |",
        "| 备注 | 甲",
        "| `字段` | col_b |",
        "| 字段名 | col_b |",
        "| 物理表 | db_a.tbl_b |",
    ],
)
def test_conflict_anywhere_blocks_projection_and_replayed_receipt(position, unsafe):
    rows = [*HEADER, *META[:2], *CORE, *META[2:]]
    rows.insert({"before": 2, "inside": 5, "after": len(rows)}[position], unsafe)
    first = rows.index(NAME) + 1
    last = rows.index(COLUMN) + 1
    projected, decision, _ = evaluate(rows, (first, last), receipt=RECEIPT)
    assert projected == {"physical_mapping_blocked": True}
    assert decision.outcome == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize("operator", list("+-*/×÷=<>≤≥") + ["!="])
def test_metadata_operator_cannot_hide_an_operand(operator):
    rows = [*CORE, f"| 备注 | col_val {operator} col_b |"]
    with pytest.raises(ValueError):
        definition_rows("\n".join(rows))


@pytest.mark.parametrize("boundary", ["", "段落甲"])
def test_conflicts_beyond_table_do_not_change_binding(boundary):
    unsafe = "| 公式 | col_val |"
    rows = [unsafe, boundary, *CORE, *META, boundary, unsafe]
    assert evaluate(rows, (3, 5))[1].outcome == BindingOutcome.BOUND


def test_section_boundaries_and_frozen_rows():
    other = dict(section_id="t", text="| 字段 | col_b |")
    rows = [other, *[dict(section_id="s", text=line) for line in CORE], other]
    text = "\n".join(CORE)
    assert definition_rows(text, full_lines=rows, end_line=4, section_id="s") == (
        "指标甲 UNIT_A",
        "db_a.tbl_a",
        "col_val",
    )
    rows[2]["section_id"] = "t"
    with pytest.raises(ValueError):
        definition_rows(text, full_lines=rows, end_line=4, section_id="s")


@pytest.mark.parametrize("missing", CORE)
def test_nearby_rows_cannot_supply_missing_roles(missing):
    rows = [missing, *(line for line in CORE if line != missing), *META]
    projected, decision, _ = evaluate(rows, (2, len(rows)), receipt=RECEIPT)
    assert projected == {"physical_mapping_blocked": True}
    assert decision.outcome == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize(
    "changes",
    [
        dict(unit="单位乙"),
        dict(formula="col_val + col_b"),
        dict(assertion="指标甲为 SUM(col_val)"),
        dict(assertion="指标甲为 col_val 或 col_b"),
        dict(conditions=["col_b > 0"]),
        dict(receipt=dict(RECEIPT, proposed_predicate="col_b > 0")),
        dict(receipt=dict(RECEIPT, b_column_verified=False)),
        dict(receipt=dict(RECEIPT, verified_b_column_name="col_b")),
    ],
)
def test_metadata_cannot_override_claim_or_receipt(changes):
    assert evaluate([*CORE, *META], (1, 3), **changes)[1].outcome == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize(
    "tables",
    [
        (),
        (dict(SCHEMA, query_policy="denied"),),
        (dict(SCHEMA, columns=[dict(name="col_k"), dict(name="col_part")]),),
        (SCHEMA, dict(SCHEMA, table_fqn="cat_b.db_a.tbl_a")),
    ],
)
def test_metadata_requires_unique_queryable_column(tables):
    projected, decision, _ = evaluate([*CORE, *META], (1, 3), tables=tables, receipt=RECEIPT)
    assert projected == {"physical_mapping_blocked": True}
    assert decision.outcome == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize("index", [2, -1])
def test_extended_receipt_rechecks_both_sides_of_citation(index):
    rows = [*HEADER, META[0], *CORE, *META[1:]]
    receipt, decision, _ = evaluate(rows, (4, 6), mention_span=(4, 4))
    assert decision.outcome == BindingOutcome.BOUND
    rows[index] = "| 公式 | col_val + col_b |"
    projected, replay, _ = evaluate(rows, (4, 6), mention_span=(4, 4), receipt=receipt)
    assert projected == {"physical_mapping_blocked": True}
    assert replay.outcome == BindingOutcome.REVIEW_REQUIRED


def test_extended_receipt_cannot_be_owned_by_a_sibling_row():
    rows = [*HEADER, *CORE, *META]
    receipt, decision, _ = evaluate(rows, (1, len(rows)), mention_span=(3, 3))
    assert decision.outcome == BindingOutcome.BOUND
    projected, replay, _ = evaluate(rows, (1, len(rows)), mention_span=(6, 6), receipt=receipt)
    assert projected is None
    assert replay.outcome == BindingOutcome.REVIEW_REQUIRED


def test_overwide_candidate_does_not_own_plain_prose():
    projected, _, _ = evaluate([TABLE, "指标甲的定义。", COLUMN], (1, 3), mention_span=(2, 2))
    assert projected is None


@pytest.mark.parametrize("aggregation", ["SUM", "AVG", "MIN", "MAX", "COUNT"])
@pytest.mark.parametrize("mention", [None, (1, 1)])
def test_ten_row_definition_allows_prose_and_same_column_aggregation(aggregation, mention):
    rows = [
        *CORE,
        "| 类型 | col_type，用于区分甲、乙、丙等 |",
        "| 范围 | 场景甲、场景乙等项 |",
        "| 不包含 | 项甲、项乙 |",
        "| 业务粒度 | 以 `col_k` 为明细粒度；不声明物理唯一性 |",
        "| 单位 | UNIT_A；使用 col_val |",
        "| 说明 | `col_type`（含甲、乙、丙） |",
        f"| 汇总方式 | `{aggregation}(col_val)` |",
    ]
    projected, decision, _ = evaluate(rows, (1, 10), mention_span=mention)
    assert projected.items() >= RECEIPT.items()
    assert decision.outcome == BindingOutcome.BOUND, decision.message
    for expression in ("SUM(col_b)", "ROUND(col_val)", "SUM(col_val + col_b)"):
        rows[-1] = f"| 汇总方式 | `{expression}` |"
        blocked, replay, _ = evaluate(rows, (1, 10), mention_span=mention, receipt=projected)
        assert blocked == {"physical_mapping_blocked": True}
        assert replay.outcome == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize("column", ["col_somewhere", "col_where_a"])
def test_predicate_substrings_are_identifiers(column):
    rows = [NAME, TABLE, f"| 字段 | {column} |"]
    assert definition_rows("\n".join(rows))[-1] == column


@pytest.mark.parametrize(
    "value",
    [
        r"col_val\|col_b",
        "`col_val` - `col_b`",
        "col_val － col_b",
        "col_val IN (1)",
        "col_val IS NOT NULL",
        "col_val between 1 and 2",
        "col_val like 'x'",
        "col_val OR col_b",
        "WHERE col_val",
        "ROUND(col_val)",
        "SUM(col_b)",
        "SUM(col_val + col_b)",
        *[
            f"col_val {op} col_b"
            for op in (
                "和",
                "或",
                ";",
                "|",
                ",",
                "，",
                "、",
                "%",
                "≤",
                "≥",
                "≠",
                "<",
                ">",
                "!=",
                "＋",
            )
        ],
    ],
)
def test_metadata_and_assertions_reject_expressions_and_column_lists(value):
    projected, decision, _ = evaluate([*CORE, f"| 说明 | {value} |"], (1, 3), receipt=RECEIPT)
    assert projected == {"physical_mapping_blocked": True}
    assert decision.outcome == BindingOutcome.REVIEW_REQUIRED
    assert (
        evaluate(CORE, (1, 3), assertion=f"指标甲为 {value}")[1].outcome
        == BindingOutcome.REVIEW_REQUIRED
    )


@pytest.mark.parametrize(
    "sibling", ["角色", "role", "经办人", "filter_predicate", "条件", "筛选", "过滤"]
)
@pytest.mark.parametrize("mention", [(1, 1), (1, 3), (1, 4)])
def test_role_and_filter_siblings_block_replay(sibling, mention):
    rows = [*CORE, "| 说明 | 甲 |"]
    receipt, decision, _ = evaluate(rows, (1, 3), mention_span=mention)
    assert decision.outcome == BindingOutcome.BOUND
    rows[-1] = f"| 说明 | {sibling} |"
    projected, replay, _ = evaluate(rows, (1, 3), mention_span=mention, receipt=receipt)
    assert projected == {"physical_mapping_blocked": True}
    assert replay.outcome == BindingOutcome.REVIEW_REQUIRED


def test_raw_markdown_delimiter_is_required():
    with pytest.raises(ValueError):
        definition_rows("\n".join([HEADER[0], "| `---` | --- |", *CORE]))


@pytest.mark.parametrize(
    "options",
    [
        dict(full_lines=CORE),
        dict(end_line=3),
        dict(full_lines=CORE, end_line=3.0),
        dict(full_lines=CORE, end_line=True),
    ],
)
def test_frozen_coordinates_must_be_paired_and_integral(options):
    with pytest.raises(ValueError):
        definition_rows("\n".join(CORE), **options)


@pytest.mark.parametrize(
    "change",
    [
        dict(owner_line=True),
        dict(owner_line=None),
        dict(owner_line=4),
        dict(start_offset=0),
        dict(end_offset=2),
    ],
)
def test_extended_receipt_requires_whole_owner_line(change):
    receipt, _, _ = evaluate(CORE, (1, 3), mention_span=(1, 1))
    receipt["definition_anchor"].update(change)
    assert (
        evaluate(CORE, (1, 3), mention_span=(1, 1), receipt=receipt)[1].outcome
        == BindingOutcome.REVIEW_REQUIRED
    )


def test_moving_name_row_invalidates_previous_receipt():
    receipt, _, _ = evaluate(CORE, (1, 3), mention_span=(1, 1))
    assert receipt["definition_anchor"]["owner_line"] == 1
    _, replay, _ = evaluate([TABLE, NAME, COLUMN], (1, 3), mention_span=(2, 2), receipt=receipt)
    assert replay.outcome == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize("mention", [None, (1, 1), (2, 2), (3, 3)])
@pytest.mark.parametrize("extra", [[], ["| 来源字段 | col_b |"]])
def test_unverified_table_receipt_cannot_fall_back_to_direct_mapping(mention, extra):
    receipt = dict(RECEIPT)
    del receipt["b_column_verified"]
    _, decision, _ = evaluate([*CORE, *extra], (1, 3), mention_span=mention, receipt=receipt)
    assert decision.outcome == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize("mention", [None, (1, 1)])
def test_boolean_and_rejected_in_metadata_and_assertion(mention):
    rows = [*CORE, "| 备注 | col_val AND col_b |"]
    projected, decision, _ = evaluate(rows, (1, 4), mention_span=mention, receipt=RECEIPT)
    assert projected == {"physical_mapping_blocked": True}
    assert decision.outcome == BindingOutcome.REVIEW_REQUIRED
    _, decision_assert, _ = evaluate(
        CORE, (1, 3), mention_span=mention, assertion="指标甲为 col_val AND col_b"
    )
    assert decision_assert.outcome == BindingOutcome.REVIEW_REQUIRED


def test_percentage_unit_name_remains_supported_while_modulo_is_rejected():
    rows = ["| 指标名称 | 指标甲 % |", TABLE, COLUMN]
    projected, decision, _ = evaluate(rows, (1, 3), unit="%")
    assert projected.items() >= RECEIPT.items()
    assert decision.outcome == BindingOutcome.BOUND
    bad_rows = [*CORE, "| 备注 | col_val % col_b |"]
    blocked, replay, _ = evaluate(bad_rows, (1, 4), receipt=RECEIPT)
    assert blocked == {"physical_mapping_blocked": True}
    assert replay.outcome == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize("mention", [None, (1, 1), (3, 3)])
def test_unverified_receipt_cannot_bind_english_or_aliased_declaration_keys(mention):
    rows = ["| name | 指标甲 |", "| table | db_a.tbl_a |", "| column | col_val |"]
    unverified = dict(proposed_table_ref="db_a.tbl_a", proposed_column="col_b")
    _, decision, _ = evaluate(rows, (1, 3), mention_span=mention, receipt=unverified)
    assert decision.outcome == BindingOutcome.REVIEW_REQUIRED


@pytest.mark.parametrize(
    "rows,cite_span",
    [
        (
            [
                "| 项目 | 口径 |",
                "| :--- | :--- |",
                "| 指标名称 | 指标甲 XYZ |",
                "| 指标字段 | col_val |",
                "| 数据表 | db_a.tbl_a |",
                "| 业务时间 | col_time |",
                "| 分区字段 | col_part，表示全量快照版本 |",
                "| 业务粒度 | 以 `col_k` 为明细粒度；不声明物理唯一性 |",
                "| 单位 | XYZ；使用 col_val |",
                "| 不包含 | 项甲、项乙 |",
            ],
            (3, 5),
        ),
        (
            [
                "| 项目 | 口径 |",
                "| :--- | :--- |",
                "| 指标名称 | 指标甲 XYZ |",
                "| 数据表 | `db_a.tbl_a` |",
                "| 物理字段 | `col_val` |",
                "| 汇总方式 | `SUM(col_val)` |",
                "| 业务粒度 | 明细项 `col_k`；不据此声明物理唯一性 |",
                "| 业务时间 | `col_time`，记录完成时间 |",
                "| 适用范围 | 场景甲；正常情况以负数计入 |",
                "| 单位与方向 | XYZ；保留字段实际正负值 |",
            ],
            (3, 5),
        ),
        (
            [
                "| 项目 | 口径 |",
                "| :--- | :--- |",
                "| 指标名称 | 指标甲 XYZ |",
                "| 数据表 | `db_a.tbl_a` |",
                "| 物理字段 | `col_val` |",
                "| 汇总方式 | `SUM(col_val)` |",
                "| 单位与方向 | XYZ；保留字段实际正负值 |",
            ],
            (3, 6),
        ),
    ],
)
def test_stage1_sanitization_through_four_layer_definition_binding(rows, cite_span):
    from test_wave22a_s1_fidelity import receipt as stage1_receipt

    out, blocked = stage1_receipt(
        rows,
        cite_span,
        framed=False,
        proposed_table_ref="db_a.tbl_a",
        proposed_column="col_val",
    )
    assert not blocked, blocked
    assert out["proposed_table_ref"] == "db_a.tbl_a"
    assert out["proposed_column"] == "col_val"
    projected, decision, docs = evaluate(
        rows,
        (out["start_line"], out["end_line"]),
        mention_span=(3, 3),
        unit="XYZ",
    )
    assert projected is not None and projected.get("b_column_verified") is True
    assert decision.outcome == BindingOutcome.BOUND, decision.message
    assert any(path.startswith("semantic_models/") for path in docs)
    assert any(path.startswith("mappings/") for path in docs)
