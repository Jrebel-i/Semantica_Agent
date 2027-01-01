"""Synthetic V3 replays for Stage 1 fidelity and physical evidence ownership."""

from dataclasses import replace

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item
from test_wave_c_stage1 import _disposition, _obligation

from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.semantic_extraction import trace_defects
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory
from semantica_agent.semantic_audit.wire import EvidenceIndex, ResolvedEvidence

DRIFT = "FORMULA_OR_UNIT_DRIFT"
INVERSION = "NEGATION_INVERSION"


def replay(source, summary, kind="FACT", **fields):
    line = source.count("\n") + 1
    claim = _claim(summary, line, **fields)
    return _codes((span("s", source), [claim], [_item(line, kind, None)]))


def test_ordinal_needs_the_original_heading_and_owner():
    body = "标题（说明，消歧③条目）"
    source = "## " + body
    assert not replay(source, body.replace("③", "3"))
    for changed in ("④", "4"):
        assert replay(source, body.replace("③", changed))
    assert DRIFT in replay(source, "乙（说明，消歧3条目）")
    assert DRIFT in replay(body, body.replace("③", "3"))
    for literal, changed in [("③④", "34"), ("'③'", "'3'"), ("f('③')", "f('3')")]:
        assert DRIFT in replay(source.replace("③", literal), body.replace("③", changed))


@pytest.mark.parametrize(
    "body,changed",
    [
        ("标题③④条目", "标题34条目"),
        ("标题'③'条目", "标题'3'条目"),
        ("标题③条目", "乙3条目"),
        ("A③B", "A4B"),
    ],
)
def test_ordinary_heading_preserves_owner_and_ordinal(body, changed):
    assert not replay("## " + body, body)
    assert DRIFT in replay("## " + body, changed)


def test_ordinal_cannot_borrow_an_identical_heading_on_another_line():
    heading = "## 标题③条目"
    summary = "标题3条目"
    assert not replay(heading, summary)
    source = span("s", heading + "\n" + heading)
    assert DRIFT in _codes((source, [_claim(summary, 1)], [_item(2, "FACT", None)]))


@pytest.mark.parametrize("order", [("local", "other"), ("other", "local")])
def test_heading_cache_separates_authenticated_and_foreign_evidence(order):
    heading = "## 标题（说明，消歧③条目）"
    source = span("s", heading)
    wire = Stage1ExtractWireV3(
        sources=[dict(source_id="s", claims=[_claim("标题（说明，消歧3条目）", 1)])]
    )
    claim = materialize_extract_v3(
        wire, version_id="v", spans=[source], evidence=EvidenceIndex([source])
    ).mentions[0]
    local = ResolvedEvidence("s", source.section_id, 1, 1, None, None, heading)
    inventory = SourceObligationInventory(
        source_id="s", obligations=[_obligation(key, heading, kind="FACT") for key in order]
    )
    vote = SourceAuditVerdict(
        source_id="s", verdict="PASS", dispositions=[_disposition(key) for key in order]
    )
    defects = trace_defects(
        inventory,
        vote,
        {"c1": claim},
        span=source,
        role="verifier_1",
        evidence_by_id={"local": local, "other": replace(local, section_id="foreign")},
    )
    assert {d._binding[2] for d in defects if d.code == DRIFT} == {"other"}


FILTER = "| 条件 | 说明 |\n|---|---|\n| col_a = 'X' | 说明(不固定) |"
DIST = "| 字段 | 值组合 | 出现次数 | 占比 |\n|---|---|---|---|\n| col_a | col_a = 'X' | 1 | 20.0% |"
PROSE = "col_a 的值组合 col_a = 'X' 出现 1 次，占比 20.0%。"


@pytest.mark.parametrize("separator", ["，说明：", "；"])
def test_filter_annotation(separator):
    summary = "col_a = 'X'" + separator + "说明(不固定)"
    assert not replay(FILTER, summary, "FILTER")
    for change in (
        summary.replace("X", "x"),
        summary.replace("不", ""),
        "col_a = 'X'",
        summary + "，col_b = 1",
    ):
        assert DRIFT in replay(FILTER, change, "FILTER")


@pytest.mark.parametrize(
    "before,after", [("%H", "%h"), ("<=", "<"), ("90", "91"), ("固定", "不固定")]
)
def test_predicate_and_threshold(before, after):
    predicate = "col_a <= f('X', '%H')"
    note = "标记(≥90%固定)"
    source = f"| 条件 | 说明 |\n|---|---|\n| {predicate} | {note} |"
    summary = f"{predicate}，说明：{note}"
    assert not replay(source, summary, "FILTER")
    assert DRIFT in replay(source, summary.replace(before, after), "FILTER")


@pytest.mark.parametrize("label,separator", [("AND col_b =", " "), ("OR", "，"), ("说明", " ")])
def test_partial_labels_require_prose_and_a_prose_boundary(label, separator):
    source = f"| 条件 | {label} |\n|---|---|\n| col_a = 'X' | 2 |"
    assert DRIFT in replay(source, f"col_a = 'X'{separator}{label} 2", "FILTER")


def test_distribution_requires_every_cell_and_exact_row_ownership():
    assert not replay(DIST, PROSE)
    for before, after in [
        ("X", "x"),
        ("=", "!="),
        ("1 次", "2 次"),
        ("20.0%", "20%"),
        ("20.0%", ""),
        ("col_a 的", ""),
        ("。", "，必须满足。"),
    ]:
        assert DRIFT in replay(DIST, PROSE.replace(before, after))
    source = span("s", DIST + "\n" + DIST.splitlines()[-1].replace("X", "Y"))
    for line in (3, 4):
        assert DRIFT in _codes((source, [_claim(PROSE, line)], [_item(4, "FACT", None, start=3)]))
    assert DRIFT in _codes((source, [_claim(PROSE, 4)], [_item(3, "FACT", None)]))


@pytest.mark.parametrize(
    "left,right",
    [
        ("不能再次追加", "不得再次追加"),
        ("不能再次追加", "不得再追加"),
        ("不是乙", "并不是乙"),
        ("可能非空", "可能不为空"),
        ("不要使用乙", "请勿用乙"),
        ("不可取乙", "不得取乙"),
    ],
)
def test_negative_composition(left, right):
    for original, changed in ((left, right), (right, left)):
        source = "仅丙时，甲" + original
        assert not replay(source, "仅丙时，甲" + changed, "NEGATION")
        assert INVERSION in replay(source, "仅丙时，丁" + changed, "NEGATION")
        assert INVERSION in replay(source, "甲" + changed, "NEGATION")


@pytest.mark.parametrize(
    "source,summary",
    [
        ("若丙成立，甲不可取乙", "甲不得取乙"),
        ("甲不可取乙", "甲不得取乙，除丁外"),
        ("甲不可取乙", "甲不得取乙，丁例外"),
        ("甲可能非空", "甲可能不为空，甲必为空"),
    ],
)
def test_negative_equivalence_preserves_surrounding_clauses(source, summary):
    assert INVERSION in replay(source, summary, "NEGATION")


def test_multiple_negative_sentences_keep_their_own_context():
    source = "若丙成立，甲不可取乙。丁不可取戊。"
    summary = "若丙成立，甲不得取乙。丁不得取戊。"
    assert not replay(source, summary, "NEGATION")
    assert INVERSION in replay(source, summary + "己例外。", "NEGATION")


@pytest.mark.parametrize("quotes", ["''", '""', "``", "‘’", "“”", "「」", "『』"])
def test_negation_keeps_quoted_arguments_verbatim(quotes):
    left, right = quotes
    argument = f"{left}不可{right}"
    source = f"甲不可取{argument}。"
    assert not replay(source, f"甲不得取{argument}。", "NEGATION")
    assert INVERSION in replay(source, f"甲不得取{left}不得{right}。", "NEGATION")


def test_prohibition_can_move_an_unchanged_quoted_argument():
    assert not replay("禁止将'甲'计入乙", "'甲'不得计入乙", "NEGATION")
    assert not replay("禁止将「计入」计入乙", "「计入」不得计入乙", "NEGATION")
    assert INVERSION in replay("禁止将「计入」计入乙", "「纳入」不得计入乙", "NEGATION")


def test_inline_code_is_not_negative_prose():
    source = "甲不能再次取`不可`。"
    assert not replay(source, "甲不得再取`不可`。", "NEGATION")
    assert INVERSION in replay(source, "甲不得再取`不得`。", "NEGATION")


def test_assertion_payload_order_and_exceptions():
    source = "甲不能再次取'不能'，乙不可取丁。"
    summary = "甲不得再次取'不能'，乙不得取丁。"
    assert not replay(source, summary, "NEGATION")
    for change in (
        summary.replace("'不能'", "'不得'"),
        summary.replace("不得", "可以"),
        "乙不得取丁，甲不得再次取'不能'。",
        summary + "丙除外。",
    ):
        assert INVERSION in replay(source, change, "NEGATION")
    assert INVERSION in replay(source, summary, "NEGATION", exceptions=["丙"])


def test_standalone_prerequisites():
    assert not replay("条件甲 + 条件乙", "条件甲和条件乙", "FORMULA")
    assert not replay("甲条件 + 乙条件", "甲条件和乙条件", "FORMULA")
    assert DRIFT in replay("条件得分条件 + 乙条件", "条件得分条件和乙条件", "FORMULA")
    assert DRIFT in replay("条件甲 + 条件乙", "条件乙和条件甲", "FORMULA")


@pytest.mark.parametrize(
    "label,suffix",
    [("总分", "得分"), ("合计", "金额"), ("总计", ""), ("甲", "得分"), ("乙", "金额")],
)
def test_arithmetic_condition_operands(label, suffix):
    source = f"| {label} | 条件甲{suffix} + 条件乙{suffix} |"
    assert DRIFT in replay(source, source.replace(" + ", "和"), "FORMULA")


def test_prerequisite_list_preserves_the_whole_row():
    source = "| 指标甲 | 条件甲 + 条件乙 |"
    assert not replay(source, "| 指标甲 | 条件甲和条件乙 |", "FORMULA")
    for changed in ("条件乙和条件甲", "条件甲", "条件甲或条件乙"):
        assert DRIFT in replay(source, f"| 指标甲 | {changed} |", "FORMULA")


@pytest.mark.parametrize(
    "expression",
    ["a + b", "1 + 2", "SUM(DISTINCT a) + b", "CASE WHEN a > 1 THEN a + b END", "甲数量 + 乙数量"],
)
def test_real_operators_are_required(expression):
    source = f"| 指标甲 | {expression} |"
    assert DRIFT in replay(source, source.replace(" + ", "和"), "FORMULA")


def receipt(rows, lines=(1, 3), *, framed=True, **changes):
    source = span("s", "\n".join(f"| {row} |" if framed else row for row in rows))
    candidate = dict(
        lines=list(lines),
        term="指标甲",
        summary="指标甲",
        proposed_table_ref="db.tbl_a",
        proposed_column="col_a",
    )
    candidate.update(changes)
    claim = _claim("指标甲", 1, len(rows))
    claim["term"] = "指标甲"
    answer = dict(sources=[dict(source_id="s", claims=[claim], candidates=[candidate])])
    result = migration._validate_extract([source], "v", "warehouse", answer)
    result.validate_sources([source])
    candidates, blocked, _ = result.sanitize([source], "warehouse")
    return candidates[0], blocked


NAME, COLUMN, TABLE = "名称 | 指标甲", "字段 | col_a", "数据表 | db.tbl_a"


@pytest.mark.parametrize("rows", [[NAME, COLUMN, TABLE], [NAME, TABLE, COLUMN]])
@pytest.mark.parametrize("framed", [True, False])
def test_direct_binding_receipt(rows, framed):
    candidate, blocked = receipt(rows, framed=framed)
    assert not blocked
    assert (candidate["start_line"], candidate["end_line"]) == (1, 3)
    assert candidate["proposed_column"] == "col_a"
    assert candidate["proposed_table_ref"] == "db.tbl_a"


@pytest.mark.parametrize(
    "rows,changes",
    [
        ([COLUMN + " + col_b", TABLE], {"lines": (1, 2)}),
        (["条件 | col_a = 1", TABLE], {"lines": (1, 2)}),
        ([COLUMN, TABLE], {"lines": (1, 2)}),
        ([NAME, COLUMN + " + col_b", TABLE], {}),
        ([NAME, "条件 | col_a = 1", TABLE], {}),
        ([NAME, "辅助字段 | col_a", TABLE], {}),
        ([NAME, COLUMN, TABLE], {"term": "指标乙"}),
        ([NAME, COLUMN, TABLE], {"proposed_column": "col_b"}),
        ([NAME, COLUMN, TABLE], {"lines": (2, 3)}),
        ([NAME, COLUMN, TABLE], {"lines": (2, 3), "framed": False}),
        ([NAME, COLUMN, TABLE, "字段 | col_b"], {}),
    ],
)
def test_invalid_binding_is_blocked(rows, changes):
    candidate, blocked = receipt(rows, **changes)
    assert blocked and candidate["physical_mapping_blocked"]
    assert "proposed_column" not in candidate and "proposed_table_ref" not in candidate
