"""Physical evidence coverage, exact predicate tokens and arithmetic through V3."""

from dataclasses import replace

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item
from test_wave_c_stage1 import _disposition, _obligation

from semantica_agent.modules.documents.semantic_extraction import trace_defects
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory
from semantica_agent.semantic_audit.wire import EvidenceIndex, ResolvedEvidence

DRIFT = "FORMULA_OR_UNIT_DRIFT"
HEADER = "## WHERE 过滤条件\n| 甲标 | 乙标 |\n|---|---|"
UPPER = "col_a <= fn_x('<tick>', '%Y-%m-%d %H:%M:%S')"
NOTE = "甲签(仅示例)"
ROWS = [
    (UPPER.replace("col_a", col).replace("<=", op), NOTE)
    for col in ("col_a", "col_b")
    for op in ("<=", ">=")
]
EXTRA = [
    ("col_a != 'Ab' AND col_b IN ('Ab','cd')", "乙签"),
    ("col_b <= fn_x(fn_y('Ab', -4), 30)", "丙签(≥90%固定)"),
]


def _table(rows, layout="typed", start=16, neighbors=False):
    raw = [HEADER]
    claims, local = [], []
    ids = range(1, len(rows) + 1)
    for i, (pred, note) in enumerate(rows, 1):
        line = 17 + i
        raw.append(f"| {pred} | {note} |")
        text, conditions = {
            "pipes": (raw[-1], []),
            "inline": (f"{pred}；{note}", []),
            "reversed": (f"{note}：{pred}", []),
            "code": (f"`{pred}` | {note}", []),
            "typed": (pred, [note]),
            "inverse": (note, [pred]),
            "labels": (f"甲标：{pred}；乙标：{note}", []),
            "repeated": (f"{pred}；{note}", [note]),
        }[layout]
        claims.append(_claim(text, line, kind="filter", conditions=conditions))
        local.append(_item(line, "FILTER", pred, *(ids if neighbors else [i])))
    broad = [_item(17 + len(rows), "FILTER", rows[0][0], *ids, start=start)]
    return span("s", "\n".join(raw), 15), claims, local, broad


@pytest.mark.parametrize(
    "layout", ["pipes", "inline", "reversed", "code", "typed", "inverse", "labels", "repeated"]
)
@pytest.mark.parametrize(
    "plans,start,neighbors",
    [((2, 2), 16, False), ((2, 2), 16, True)]
    + [((3, 3), start, False) for start in (15, 16, 18)]
    + [((2, 3), start, neighbors) for start in (15, 16, 18) for neighbors in (False, True)],
)
@pytest.mark.parametrize(
    "rows",
    [
        ROWS + EXTRA,
        ROWS,
        ROWS[:2] + [("col_c = 'Ab'", "乙签(≥90%固定)")],
        ROWS + [("col_c = 'cd'", "乙签(不固定)")],
    ],
)
def test_complete_coverage(rows, layout, start, neighbors, plans):
    case = _table(rows, layout, start, neighbors)
    assert not _codes((*case[:2], *(case[i] for i in plans)))


@pytest.mark.parametrize(
    "summary,conditions",
    [
        (UPPER, ["甲签", "仅示例"]),
        (f"甲签：{UPPER}（仅示例）", []),
        (UPPER, ["甲签，仅示例"]),
        (f"{UPPER}；{NOTE}", [UPPER]),
    ],
)
def test_complete_annotation(summary, conditions):
    case = _table(ROWS[:1])
    case[1][0].update(claim=summary, conditions=conditions)
    assert not _codes(case)


@pytest.mark.parametrize("start", [15, 16, 18])
@pytest.mark.parametrize(
    "heading", ["仅丁项时", "仅丁项 >= 7 时", "col_a = 'Ab'", "排除甲项", "仅限甲项", "不含乙项"]
)
def test_heading_restriction_is_required(heading, start):
    source, claims, _, broad = _table(ROWS[:1], start=start)
    source = span("s", source.text.replace("WHERE 过滤条件", heading), 15)
    assert DRIFT in _codes((source, claims, broad))
    claims[0]["scope"] = heading
    assert not _codes((source, claims, broad))


@pytest.mark.parametrize("start", [15, 16, 18])
@pytest.mark.parametrize("bad", ["|---|--|", "|---|---|---|", "|---|xxx|", "|:-|:-|", "|xxx|xxx|"])
def test_data_only_anchor_requires_valid_enclosing_header(bad, start):
    source, claims, _, broad = _table(ROWS[:1], start=start)
    source = span("s", source.text.replace("|---|---|", bad), 15)
    assert DRIFT in _codes((source, claims, broad))


@pytest.mark.parametrize("change", ["4", "100.0%"])
def test_distribution_cannot_borrow_neighbor_values(change):
    lines = [DIST, f"| col_a | {PRED} | 4 | 100.0% |", "| col_b | col_b = 'cd' | 1 | 20.0% |"]
    summary = f"col_a，{PRED}，4，100.0%"
    claims = [
        _claim(summary.replace(change, "1" if change == "4" else "20.0%"), 5),
        _claim(lines[-1], 6),
    ]
    assert DRIFT in _codes(
        (span("s", "\n".join(lines)), claims, [_item(6, "FILTER", "=", 1, 2, start=3)])
    )


@pytest.mark.parametrize("kind", ["FILTER", "BOUNDARY"])
@pytest.mark.parametrize("polarity", ["REQUIRED", "EXCLUDED"])
def test_physical_coordinates(kind, polarity):
    pred = "col_a = 1"
    row = f"| {pred} | 甲签 |"
    source = span("s", row)
    fields = (
        {"exceptions": ["甲签"], "kind": "exception"}
        if polarity == "EXCLUDED"
        else {"conditions": ["甲签"]}
    )
    claim = _claim(pred, 1, **fields)
    item = _item(1, kind, pred, polarity=polarity)
    assert not _codes((source, [claim], [item]))
    fenced = span("s", "```\n" + row + "\n```")
    assert DRIFT in _codes(
        (fenced, [_claim(pred, 2, **fields)], [_item(2, kind, pred, polarity=polarity)])
    )
    mention = materialize_extract_v3(
        Stage1ExtractWireV3(sources=[dict(source_id="s", claims=[claim])]),
        version_id="v",
        spans=[source],
        evidence=EvidenceIndex([source]),
    ).mentions[0]
    anchor = ResolvedEvidence("s", source.section_id, 1, 1, None, None, row)
    vote = SourceAuditVerdict(source_id="s", verdict="PASS", dispositions=[_disposition("o")])

    def findings(ev=anchor, candidate=mention):
        inventory = SourceObligationInventory(
            source_id="s", obligations=[_obligation("o", ev.text, pred, kind, polarity)]
        )
        return {
            d.code
            for d in trace_defects(
                inventory,
                vote,
                {"c1": candidate},
                evidence_by_id={"o": ev},
                span=source,
                role="verifier_1",
            )
        }

    assert not findings()
    stop = row.index("甲签")
    assert DRIFT in findings(replace(anchor, text=row[:stop], start_offset=0, end_offset=stop))
    assert DRIFT in findings(
        candidate=mention.model_copy(update=dict(start_offset=0, end_offset=stop))
    )
    assert DRIFT in findings(replace(anchor, section_id="other"))
    assert DRIFT in findings(replace(anchor, start_line=2, end_line=2))


def test_numeric_annotation_is_not_an_executable_call():
    case = _table([(UPPER, "丙签(≥90%固定)"), ROWS[1]])
    case[1][0]["conditions"] = ["丙签，≥90%固定"]
    assert not _codes(case)


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "line",
        "bounds",
        "notes",
        "extra",
        "fence",
        "delimiter",
        "duplicate",
        "offset_span",
    ],
)
def test_physical_ownership(mutation):
    source, claims, _, broad = _table(ROWS + EXTRA)
    if mutation == "missing":
        claims.pop()
        broad[0][1].pop()
    elif mutation == "line":
        claims[0]["lines"] = [19, 19]
    elif mutation == "bounds":
        claims[0]["claim"], claims[1]["claim"] = claims[1]["claim"], claims[0]["claim"]
    elif mutation == "notes":
        claims[0]["conditions"], claims[-1]["conditions"] = (
            claims[-1]["conditions"],
            claims[0]["conditions"],
        )
    elif mutation == "extra":
        claims[-1]["conditions"].append("OR col_a = 1")
    elif mutation == "fence":
        source = span("s", "```\n" + source.text + "\n```", 14)
    elif mutation == "offset_span":
        row = source.text.splitlines()[3]
        source = replace(span("s", row, 18), start_offset=0, end_offset=len(row))
        claims = claims[:1]
        broad = [_item(18, "FILTER", UPPER)]
    else:
        source = span(
            "s",
            source.text.replace("---", "--")
            if mutation == "delimiter"
            else source.text.replace("乙标", "甲标"),
            15,
        )
    assert DRIFT in _codes((source, claims, broad))


@pytest.mark.parametrize(
    "before,after",
    [
        ("<=", "<"),
        (">=", "<="),
        ("IN", "NOT IN"),
        ("!=", "="),
        ("AND", "OR"),
        ("'Ab'", "'ab'"),
        ("%H", "%h"),
        ("-4", "4"),
        ("-4", "-4.0"),
        ("30)", "30) OR 1=1"),
    ],
)
def test_one_changed_predicate(before, after):
    source, claims, _, broad = _table(ROWS + EXTRA)
    claim = next(c for c in claims if before in c["claim"])
    claim["claim"] = claim["claim"].replace(before, after)
    assert DRIFT in _codes((source, claims, broad))


@pytest.mark.parametrize("quote", ["'", '"', "`"])
def test_quoted_whitespace(quote):
    pred = f"{quote}a b{quote} = col_a"
    case = _table([(pred, NOTE)])
    assert not _codes(case)
    case[1][0]["claim"] = pred.replace("a b", "a  b")
    assert DRIFT in _codes(case)


@pytest.mark.parametrize(
    "pred,note,summary",
    [
        ("col_a = 'Ab' AND col_b <= 30", "col_b", "col_a = 'Ab' AND col_b <= 30 - col_b"),
        ("col_a <= 30", "3", "3 - col_a <= 30"),
    ],
)
def test_subtraction(pred, note, summary):
    assert DRIFT in _codes(
        (span("s", f"| {pred} | {note} |"), [_claim(summary, 1)], [_item(1, "FILTER", "<=")])
    )


PRED = "col_a = 'V1'"
DIST = "## 甲段（乙项 = 不固定）\n\n| 甲标 | 乙标 | 丙项次数 | 丁标 |\n|---|---|---|---|"


def _distribution(summary, conditions, count="4", pct="100.0%", start=1, kind="FILTER"):
    row = f"| col_a | {PRED} | {count} | {pct} |"
    return _codes(
        (
            span("s", DIST + "\n" + row),
            [_claim(summary, start, 5, conditions=conditions)],
            [_item(5, kind, None, start=start)],
        )
    )


def test_distribution_exact_percentage():
    assert DRIFT in _distribution(f"col_a，{PRED}，1，19.0%", [], "1", "20.0%")


def test_approximation_with_partial_literal():
    assert DRIFT in _codes(
        (span("s", "a - b ≈ c"), [_claim("a - b = c", 1)], [_item(1, "FORMULA", "a - b")])
    )


@pytest.mark.parametrize("count,pct", [("4", "100.0%"), ("5", "100.0%"), ("1", "20.0%")])
@pytest.mark.parametrize("start", [1, 3, 5])
def test_distribution(count, pct, start):
    summary = f"甲标 col_a 的乙标为 {PRED} 丙项 {count} 次，丁标 {pct}。"
    for text, fields in [
        (summary, []),
        (summary, [PRED]),
        (f"col_a，{count}，{pct}", [PRED]),
        (f"col_a，{PRED}，{count}，{pct}", []),
    ]:
        assert not _distribution(text, fields, count, pct, start)


@pytest.mark.parametrize(
    "before,after",
    [
        ("4", "5"),
        ("4", "04"),
        ("100.0%", "100%"),
        ("100.0%", "100.0"),
        ("100.0%", "19.0%"),
        ("'V1'", "'v1'"),
        ("col_a", "col_b"),
    ],
)
@pytest.mark.parametrize("kind", ["FILTER", "FACT", "DEFINITION", "SCOPE"])
def test_distribution_mutation(before, after, kind):
    assert DRIFT in _distribution(
        f"col_a，{PRED}，4，100.0%".replace(before, after), [PRED], kind=kind
    )


@pytest.mark.parametrize(
    "source,summary",
    [
        ("`col_a` / `col_b`：两类属性", "`col_a`、`col_b`：两类属性"),
        ("col_a=500 / Canceled", "col_a=500，即 Canceled"),
        ("甲项数/乙项数", "甲项数、乙项数"),
        ("甲类总数/乙类总数", "甲类总数、乙类总数"),
        ("甲项施加乙项", "甲项采用乙项"),
        ("增加说明", "附说明"),
        ("甲项乘坐乙项", "甲项采用乙项"),
        ("减少说明", "略去说明"),
        ("**甲项**", "甲项"),
    ],
)
def test_prose(source, summary):
    assert not _codes((span("s", source), [_claim(summary, 1)], [_item(1, "FORMULA", None)]))


@pytest.mark.parametrize(
    "source,summary",
    [
        ("甲减乙", "甲加乙"),
        ("甲乘乙", "甲加乙"),
        ("甲项数/乙项数", "甲项数*乙项数"),
        ("甲项数/乙项数", "甲项数-乙项数"),
        ("a / b：甲项", "b / a：甲项"),
        ("a - b ≈ c，d - e ≈ f", "a - b = c，d - e ≈ f"),
        ("col_a=500 / Canceled", "col_a=500，即 canceled"),
        ("col_a=500 / Canceled", "col_b=500，即 Canceled"),
        ("col_a=500 / Canceled", "col_a=501，即 Canceled"),
        ("a / b", "b / a"),
        ("甲项数/乙项数", "乙项数/甲项数"),
        ("甲项数 / 乙项数 > 0", "甲项数、乙项数 > 0"),
        ("a / b * 100%", "a / b"),
        ("a - b", "b - a"),
        ("6117-6320=-203", "6117-6320=203"),
        ("a - b ≈ c", "a - b = c"),
        ("fn_x('Ab', -4)", "fn_x('Ab', 4)"),
    ],
)
def test_arithmetic(source, summary):
    assert DRIFT in _codes((span("s", source), [_claim(summary, 1)], [_item(1, "FORMULA", None)]))


def test_r2_non_ascii_where_heading_quoted_pipe_and_approx_symbol():
    heading_text = "## WHERE 状态 = '甲'\n| 条件 | 说明 |\n|---|---|\n| col_a = 'V1' | 甲签 |"
    claim_missing = _claim("col_a = 'V1'", 4, conditions=["甲签"])
    assert DRIFT in _codes((span("s", heading_text), [claim_missing], [_item(4, "FILTER", "=")]))
    claim_kept = _claim("col_a = 'V1'", 4, conditions=["甲签"], scope="WHERE 状态 = '甲'")
    assert not _codes((span("s", heading_text), [claim_kept], [_item(4, "FILTER", "=")]))
    quoted_pipe = "col_a = concat(col_b, '|', col_c)"
    for kind in ("FACT", "DEFINITION", "SCOPE"):
        assert not _codes(
            (span("s", quoted_pipe), [_claim(quoted_pipe, 1)], [_item(1, kind, None)])
        )
    assert not _codes(
        (span("s", "a / b ≈ c"), [_claim("a ÷ b ≈ c", 1)], [_item(1, "FORMULA", None)])
    )
