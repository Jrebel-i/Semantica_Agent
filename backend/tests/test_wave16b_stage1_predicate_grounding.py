"""Stage 1 V3 replay with synthetic vocabulary and the recorded evidence coordinates."""

from dataclasses import replace

import pytest
from test_stage1_wave_b import span
from test_wave_c_stage1 import _disposition, _obligation

from semantica_agent.modules.documents.semantic_extraction import trace_defects
from semantica_agent.modules.documents.semantic_migration import _decide
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory
from semantica_agent.semantic_audit.wire import (
    AuditWireV3,
    EvidenceIndex,
    InventoryWireV3,
    ResolvedEvidence,
    materialize_audit_v3,
    materialize_inventory_v3,
)

FORMAT = "%Y-%m-%d %H:%M:%S"
UPPER = f"ts_col <= STR_TO_TIME('<tick>', '{FORMAT}')"
LOWER = UPPER.replace("<=", ">=")
QUALIFIER = "示例占位"
ANNOTATION = f"旁签({QUALIFIER})"
NOTE = f"旁签，{QUALIFIER}"
PRED = "grp_col = 'V1'"
NUMERIC = f"| {PRED} | 印记(≥90%合格) |"
HEADER = "| 标签 | 规则串 | 传送箱数 | 比例 |"
DELIMITER = "|---|---|---|---|"
ROW = f"| grp_col | {PRED} | 4 | 100.0% |"
TABLE = f"{HEADER}\n{DELIMITER}\n{ROW}"
PROSE = f"标签 grp_col 的规则串 {PRED} 传送 4 箱，比例 100.0%。"
FLAT = f"grp_col，{PRED}；4，100.0%"
LABELED = f"标签: grp_col，规则串: {PRED}，传送箱数: 4，比例: 100.0%"
DRIFT = "FORMULA_OR_UNIT_DRIFT"


def _claim(text, start, end=None, kind="definition", **extra):
    return dict(term="T", claim=text, lines=[start, end or start], type=kind, **extra)


def _item(line, kind, value, *links, polarity="NEUTRAL", start=None):
    obligation = dict(kind=kind, polarity=polarity, evidence=dict(lines=[start or line, line]))
    if isinstance(value, int):
        obligation["value_ref"] = f"l{value}"
    else:
        obligation["value_or_operator"] = value
    return obligation, [f"m{i}" for i in links or (1,)]


def _required(line, kind, value, *links):
    return _item(line, kind, value, *links, polarity="REQUIRED")


def _replay(cases):
    spans = [case[0] for case in cases]
    evidence = EvidenceIndex(spans)
    sources = [dict(source_id=s.source_id, claims=claims) for s, claims, *_ in cases]
    result = materialize_extract_v3(
        Stage1ExtractWireV3(sources=sources), version_id="v", spans=spans, evidence=evidence
    )
    aliases = {
        row.source_id: {f"m{i}": mid for i, mid in enumerate(row.mention_ids, 1)}
        for row in result.source_coverage
    }
    inventories, votes = {}, {}
    for index, role in enumerate(("verifier_1", "verifier_2")):
        rows, verdicts = [], []
        for source, _, *plans in cases:
            items = plans[index] if len(plans) == 2 else plans[0]
            rows.append(dict(source_id=source.source_id, obligations=[o for o, _ in items]))
            dispositions = [
                dict(obligation_id=f"o{i}", disposition="COVERED", claim_ids=links)
                for i, (_, links) in enumerate(items, 1)
            ]
            verdicts.append(
                dict(source_id=source.source_id, verdict="PASS", dispositions=dispositions)
            )
        inventory = materialize_inventory_v3(
            InventoryWireV3(inventories=rows),
            role=role,
            sources=evidence,
            expected_source_ids=tuple(aliases),
        )
        inventories[role] = {row.source_id: row for row in inventory.inventories}
        audit = materialize_audit_v3(
            AuditWireV3(verdicts=verdicts),
            role=role,
            sources=evidence,
            inventories=inventories[role],
            claim_aliases=aliases,
        )
        votes[role] = {vote.source_id: vote for vote in audit.verdicts}
    return _decide(spans, result, inventories, votes, evidence=evidence), aliases


def _codes(case):
    decision, _ = _replay([case])
    key = case[0].source_id
    codes = {d.code for d in decision.defects_by_source[key]}
    assert (key in decision.repairable_source_ids) == bool(codes)
    assert (key in decision.accepted_source_ids) == (not codes)
    return codes


def _typed(predicate=UPPER, note=NOTE):
    line = 18 if predicate == UPPER else 19
    row = f"| {predicate} | {ANNOTATION} |"
    claims = [_claim(predicate, line, kind="filter", conditions=[note])]
    scope = _item(line, "SCOPE", QUALIFIER)
    first = [
        _required(line, "FILTER", predicate),
        _required(line, "BOUNDARY", 1),
        _required(line, "DEFINITION", FORMAT),
        scope,
    ]
    second = [_required(line, "BOUNDARY", predicate), scope]
    return span("p1_s4", row, line), claims, first, second


def _table(text=TABLE, summary=PROSE, start=24, end=26, **fields):
    return (
        span("p1_s5", text, 24),
        [_claim(summary, start, end, **fields)],
        [_item(26, "FILTER", "=")],
    )


@pytest.fixture(params=["first", "second", "both"])
def typed_case(request):
    def build(predicate=UPPER, note=NOTE):
        source, claims, first, second = _typed(predicate, note)
        plans = {"first": (first,), "second": (second,), "both": (first, second)}
        return source, claims, *plans[request.param]

    return build


@pytest.mark.parametrize("predicate", [UPPER, LOWER])
@pytest.mark.parametrize("note", [NOTE, ANNOTATION])
def test_typed_time_predicate_mixed_inventory(typed_case, predicate, note):
    assert not _codes(typed_case(predicate, note))


@pytest.mark.parametrize("summary", [PROSE, FLAT, LABELED, ROW])
def test_header_and_single_row(summary):
    assert not _codes(_table(summary=summary))


@pytest.mark.parametrize("kind", ["FACT", "SCOPE", "DEFINITION", "BOUNDARY"])
def test_inventory_kind_does_not_change_owned_annotation(kind):
    source, claims, *_ = _typed()
    assert not _codes((source, claims, [_item(18, kind, QUALIFIER)]))


@pytest.mark.parametrize("note", [NOTE, ANNOTATION], ids=["comma", "parenthesized"])
@pytest.mark.parametrize(
    "before,after",
    [
        ("<=", "<"),
        (">=", ">"),
        ("<=", ">="),
        ("%Y", "%y"),
        ("%M", "%m"),
        ("<tick>", "<TICK>"),
        ("tick", "ｔｉｃｋ"),
        ("ts_col ", "_ts_col_"),
        ("STR_TO_TIME", "OTHER"),
        (")", ") OR x"),
        (")", ") AND extra"),
        ("ts_col", "TS_COL"),
        ("'", ""),
        ("'<tick>'", "'<tick>"),
    ],
)
def test_typed_predicate_mutation(typed_case, note, before, after):
    predicate = LOWER if before == ">=" else UPPER
    case = typed_case(predicate, note)
    case[1][0]["claim"] = predicate.replace(before, after)
    assert DRIFT in _codes(case)


@pytest.mark.parametrize(
    "changes",
    [
        dict(conditions=[]),
        dict(conditions=["旁签，示例替换"]),
        dict(conditions=[], exceptions=[NOTE]),
        dict(conditions=[NOTE, "extra"]),
        dict(exceptions=["extra"]),
        dict(scope="extra"),
        dict(effective_from="2026-01-01"),
        dict(effective_to="2026-01-02"),
    ],
)
def test_annotation_must_be_one_complete_positive_condition(typed_case, changes):
    case = typed_case()
    case[1][0].update(changes)
    assert DRIFT in _codes(case)


def test_split_annotation_and_neighbor_reuse():
    source, claims, first, second = _typed()
    claims[0]["conditions"] = []
    claims.append(_claim(NOTE, 18))
    for _, links in first + second:
        links[:] = ["m1", "m2"]
    assert DRIFT in _codes((source, claims, first, second))
    neighbor = span("s", source.text + "\n" + _typed(LOWER)[0].text, 18)
    assert DRIFT in _codes(
        (neighbor, [_claim(UPPER, 19, conditions=[NOTE])], [_item(18, "BOUNDARY", UPPER)])
    )


@pytest.mark.parametrize(
    "rendered,ok",
    [
        ("≥90%", True),
        (">=90%", True),
        (">90%", False),
        ("≥80%", False),
        ("≥90", False),
    ],
)
def test_numeric_annotation(rendered, ok):
    summary = f"{PRED}；印记({rendered}合格)。"
    codes = _codes((span("s", NUMERIC), [_claim(summary, 1)], [_required(1, "FILTER", "=")]))
    assert (not codes) if ok else DRIFT in codes


@pytest.mark.parametrize(
    "operator,expected",
    [
        ("<", {"CONDITION_OMISSION", "MISSING_OBLIGATION"}),
        ("NOT IN", {"NEGATION_INVERSION"}),
    ],
)
def test_operator_only_diagnosis(operator, expected):
    if operator == "NOT IN":
        original = "IN"
        source = "| x IN ('V1') | 印记(≥90%合格) |"
        candidate = "x NOT IN ('V1')；印记，≥90%合格"
    else:
        original = "<="
        source = f"| x <= F('V1') | {ANNOTATION} |"
        candidate = f"x < F('V1')；{NOTE}"
    assert (
        _codes((span("s", source), [_claim(candidate, 1)], [_required(1, "FILTER", original)]))
        == expected
    )


@pytest.mark.parametrize("count", ["折叠 4 张", "折叠4张", "折叠4 张", "折叠 4张"])
@pytest.mark.parametrize("start", [24, 26])
def test_unrelated_header_vocabulary(count, start):
    source = (
        f"| 代号 | 表达式 | 折叠张数 | 比率 |\n{DELIMITER}\n| col_a | col_a IN ('Z') | 4 | 9% |"
    )
    text = f"代号 col_a 的表达式 col_a IN ('Z') {count}，比率 9%。"
    assert not _codes(
        (span("s", source, 24), [_claim(text, start, 26)], [_item(26, "FILTER", "IN")])
    )


@pytest.mark.parametrize(
    "before,after",
    [
        ("4", "5"),
        ("4", ""),
        ("4", "４"),
        ("100.0%", "99.0%"),
        ("%", ""),
        ("4 箱，比例 100.0%", "100.0% 箱，比例 4"),
        ("grp_col 的", "的"),
        ("V1", "V2"),
        ("V1", "v1"),
        ("=", "!="),
        ("箱", "包"),
        ("箱", ""),
        ("比例", "额外 比例"),
        ("4", "4 4"),
        ("。", " OR x"),
        ("的", "或"),
        ("的", "的的"),
        ("。", "。。"),
        ("4", "04"),
        ("4", "4.0"),
    ],
)
def test_header_prose_mutation(before, after):
    assert DRIFT in _codes(_table(summary=PROSE.replace(before, after)))


@pytest.mark.parametrize(
    "extra",
    [
        dict(conditions=["grp_col != 'V1'"]),
        dict(exceptions=[PRED]),
        dict(scope="other"),
        dict(effective_to="2026-01-02"),
        dict(effective_from="2026-01-01"),
    ],
)
def test_qualifiers_cannot_compete_with_prose(extra):
    assert DRIFT in _codes(_table(**extra))


@pytest.mark.parametrize(
    "text",
    [
        TABLE.replace("标签", "比例"),
        TABLE.replace("标签", ""),
        TABLE.replace("标签", "标识"),
        TABLE.replace(DELIMITER, "|---|---|---|"),
        TABLE.replace(DELIMITER, "|---|---|---|--|"),
        TABLE.replace(DELIMITER, ""),
        TABLE.replace("'V1'", "'V1"),
        TABLE[1:],
        TABLE[:-1],
    ],
)
def test_invalid_table(text):
    assert DRIFT in _codes(_table(text))


@pytest.mark.parametrize(
    "prefix", ["```\n", "~~~\n", HEADER + "\n" + DELIMITER + "\n" + ROW + "\n\n"]
)
def test_fenced_or_borrowed_header(prefix):
    table = TABLE if prefix.startswith(("```", "~~~")) else TABLE.replace("标签", "其他")
    source = span("s", prefix + table, 24 - prefix.count("\n"))
    assert DRIFT in _codes((source, *_table()[1:]))


def test_claim_must_own_one_row_and_its_complete_header():
    assert DRIFT in _codes(_table(start=25))
    for tail in (ROW.replace("V1", "V2"), "## next"):
        assert DRIFT in _codes(_table(TABLE + "\n" + tail, end=27))
    assert DRIFT in _codes(_table(TABLE + "\n" + ROW, start=27, end=27))
    source = span("s", HEADER + "\n\n" + DELIMITER + "\n" + ROW, 23)
    assert DRIFT in _codes((source, *_table()[1:]))


@pytest.mark.parametrize(
    "summary,start", [(PROSE, 24), (PROSE, 26), (LABELED, 24), (FLAT, 24), (ROW, 24)]
)
def test_raw_identifier_survives_projection(summary, start):
    assert DRIFT in _codes(_table(TABLE.replace("grp_col =", "_grp_col_="), summary, start))
    mutated = summary.replace("grp_col =", "_grp_col_=")
    assert DRIFT in _codes(_table(summary=mutated, start=start))
    assert not _codes(_table(TABLE.replace(PRED, f"`{PRED}`"), summary, start))
    assert not _codes(_table(summary=summary.replace(PRED, f"`{PRED}`"), start=start))


@pytest.mark.parametrize("marker", ["-", "*", "+", "1.", "1)"])
@pytest.mark.parametrize("typed", [True, False])
def test_list_item_fence(marker, typed):
    # The ordered marker adds a literal before the row. Use the direct predicate
    # reference in the second inventory so this exercises fence ownership.
    source, claims, *plans = _typed() if typed else _table()
    indent = " " * (len(marker) + 1)
    body = "\n".join(indent + line for line in source.text.splitlines())
    fenced = f"{marker} ```\n{body}\n{indent}```"
    assert DRIFT in _codes((span("s", fenced, source.start_line - 1), claims, plans[-1]))


@pytest.mark.parametrize("typed", [True, False])
def test_indented_inner_backticks_do_not_close_list_fence(typed):
    source, claims, *plans = _typed() if typed else _table()
    body = "\n".join("      " + line for line in source.text.splitlines())
    fenced = f"- ```markdown\n      ```\n{body}\n      ```\n  ```"
    assert DRIFT in _codes((span("s", fenced, source.start_line - 2), claims, plans[-1]))


@pytest.mark.parametrize("summary", [FLAT, PROSE])
@pytest.mark.parametrize("prev_row", ["| a | b | c | d |", "|| b | c | d |"])
def test_header_starts_contiguous_block(summary, prev_row):
    prefix = f"| A | B | C | D |\n{DELIMITER}\n{prev_row}\n"
    for gap in ("", "\n", "text\n"):
        source = span("s", prefix + gap + TABLE, 21 - gap.count("\n"))
        assert (DRIFT in _codes((source, *_table(summary=summary)[1:]))) == (not gap)


@pytest.mark.parametrize("label", ["`标签`", "` `", "`` 标签 ``"])
def test_header_content_must_be_nonempty_and_unique(label):
    assert DRIFT in _codes(_table(TABLE.replace("比例", label), FLAT))


def test_flat_row_cannot_exhaust_budget_then_fall_back_to_regex():
    # Each pair of colons doubles the number of parses before the final cell.
    labels = [f"c{i}" for i in range(22)]
    rows = [labels, ["---"] * len(labels), [PRED, *([":", "x"] * 10), "y"]]
    source = "\n".join("|" + "|".join(row) + "|" for row in rows)
    assert DRIFT in _codes(_table(source, PRED + " : : x" * 10 + " y"))


def test_ambiguous_or_over_budget_header_prose():
    flat = f"| A | B | C |\n|---|---|---|\n| {PRED} | : | y |"
    assert DRIFT in _codes(_table(flat, f"{PRED} : : y"))
    # The colon can be the second label or the inter-column separator.
    text = f"| A | : | C |\n|---|---|---|\n| {PRED} | x | y |"
    for tail in (" 的", " "):
        assert DRIFT in _codes(_table(text, f"A {PRED} : : x{tail}C y"))
    labels = [f"c{i}" for i in range(129)]
    values = [PRED] + ["x"] * 128
    rows = [labels, ["---"] * len(labels), values]
    source = "\n".join("|" + "|".join(row) + "|" for row in rows)
    field = " 的".join(f"{k} {v}" for k, v in zip(labels, values, strict=True))
    assert DRIFT in _codes(_table(source, field))
    assert DRIFT in _codes(_table(source, " ".join(values)))


@pytest.mark.parametrize("typed", [True, False])
def test_evidence_must_be_complete_local_and_unfenced(typed):
    source, claims, *_ = _typed() if typed else _table()
    key, line = source.source_id, source.end_line
    row = source.text.splitlines()[-1]
    claim = materialize_extract_v3(
        Stage1ExtractWireV3(sources=[dict(source_id=key, claims=claims)]),
        version_id="v",
        spans=[source],
        evidence=EvidenceIndex([source]),
    ).mentions[0]
    anchor = ResolvedEvidence(key, source.section_id, line, line, None, None, row)
    inventory = SourceObligationInventory(
        source_id=key,
        obligations=[
            _obligation("o", row, "<=" if typed else "=", "BOUNDARY" if typed else "FILTER")
        ],
    )
    vote = SourceAuditVerdict(source_id=key, verdict="PASS", dispositions=[_disposition("o")])

    def findings(ev=anchor, item=claim, context=source, fenced=None):
        return {
            (d._binding, d.code)
            for d in trace_defects(
                inventory,
                vote,
                {"c1": item},
                evidence_by_id={"o": ev},
                span=context,
                role="verifier_1",
                fenced_lines=fenced,
            )
        }

    assert not findings()
    drift = (("verifier_1", key, "o", ("c1",)), DRIFT)
    assert drift in findings(replace(anchor, start_offset=0, end_offset=len(row) - 1))
    assert drift in findings(item=claim.model_copy(update=dict(start_offset=5, end_offset=8)))
    assert drift in findings(context=replace(source, start_offset=1, end_offset=len(row)))
    assert drift in findings(context=replace(source, text=source.text + " extra |"))
    assert drift in findings(replace(anchor, section_id="other"))
    assert drift in findings(replace(anchor, source_id="other"))
    assert drift in findings(item=claim.model_copy(update=dict(section_id="other")))
    assert drift in findings(fenced={line})
    assert drift in findings(context=span(key, "```\n" + source.text, source.start_line - 1))


def _placeholder(unresolved):
    text = "## 轮次\n| A | B | C | D |\n" + DELIMITER + "\n| (尚待补充) | — | — | — |\n"
    summary = "轮次尚待补充。"
    return (
        span("p1_s10", text, 45),
        [_claim(summary, 45, 48, "boundary", unresolved=[summary] if unresolved else [])],
        [_item(48, "FACT", "(尚待补充)")],
        [_item(48, "FACT", "尚待补充")],
    )


def test_explicit_unresolved_remains_blocking():
    assert _codes(_placeholder(True)) == {"UNRESOLVED_REFERENCE"}
    assert not _codes(_placeholder(False))


def _predicate_inventory():
    first, second, claims = [], [], []
    rows = ["## A", "| A | B |", "|---|---|"]
    for mid, predicate in enumerate((UPPER, LOWER), 1):
        line = 17 + mid
        rows.append(f"| {predicate} | {ANNOTATION} |")
        claims.append(_claim(predicate, line, kind="filter", conditions=[NOTE]))
        scope = _item(line, "SCOPE", QUALIFIER, mid)
        first.extend(
            [
                _required(line, "FILTER", predicate, mid),
                _required(line, "BOUNDARY", 3 * mid - 2, mid),
                _required(line, "DEFINITION", FORMAT, mid),
                scope,
            ]
        )
        second.extend([_required(line, "BOUNDARY", predicate, mid), scope])
    rows.extend([NUMERIC, ""])
    claims.append(_claim(f"{PRED}；印记(≥90%合格)。", 20, kind="filter"))
    numeric = _required(20, "FILTER", PRED, 3)
    first.extend(
        [
            numeric,
            _required(20, "CONDITION", 7, 3),
            _required(20, "FILTER", "'V1'", 3),
            _item(20, "CLASSIFICATION", "印记", 3),
            _item(20, "BOUNDARY", 8, 3),
            _item(20, "BOUNDARY", 9, 3),
        ]
    )
    second.extend([numeric, _item(20, "FACT", "≥90%合格", 3)])
    return span("p1_s4", "\n".join(rows), 15), claims, first, second


def _table_inventory():
    title = "轨迹 = 可变，须复查"
    source = span("p1_s5", f"## B（{title}）\n\n{TABLE}\n", 22)
    claims = [_claim(title, 22, kind="boundary", conditions=["轨迹"]), _claim(PROSE, 24, 26)]
    plans = []
    for item, start in [
        (_item(22, "DEFINITION", "可变"), 26),
        (_item(22, "CLASSIFICATION", 1), 24),
    ]:
        plans.append(
            [
                item,
                _required(22, "CONDITION", "须复查"),
                _item(26, "FILTER", PRED, 2),
                _item(26, "FACT", 3, 2, start=start),
                _item(26, "FACT", 4, 2, start=start),
            ]
        )
    return source, claims, *plans


def _recorded_cases():
    # Preserve both inventories' line pointers, literal aliases and disposition links.
    attrs = ["key: `abc`", "id: `001`", "name: `T`", "label: `A`", "class: `T`"]
    condition = "NOT col_a IN ('X', 'Y')"
    formula = f"SUM(CASE WHEN {condition} THEN col_b ELSE 0 END)"
    shared = [
        _required(12, "FORMULA", formula),
        _required(12, "CONDITION", condition),
        _required(12, "FORMULA", 1),
    ]
    refs = ["col_a", "col_b"]
    ref_rows = [f"| {name} | ns.tab | — |" for name in refs]
    date = "2026-08-19"
    return [
        (span("p1_s1", "# T\n"), [_claim("T", 1)], []),
        (
            span("p1_s2", "## T\n- " + "\n- ".join(attrs) + "\n", 3),
            [_claim(text, i) for i, text in enumerate(attrs, 4)],
            [
                _item(i + 3, "CLASSIFICATION" if i == 5 else "FACT", v, i)
                for i, v in enumerate(["abc", 1, "T", "A", "T"], 1)
            ],
        ),
        (
            span("p1_s3", f"## F\n```\n{formula}\n```\n", 10),
            [_claim(formula, 12, kind="formula")],
            [
                shared[0],
                _required(12, "FORMULA", "SUM"),
                shared[1],
                _item(12, "NEGATION", "'X'", polarity="EXCLUDED"),
                _item(12, "NEGATION", "'Y'", polarity="EXCLUDED"),
                _required(12, "FORMULA", "col_b"),
                shared[2],
            ],
            shared,
        ),
        _predicate_inventory(),
        _table_inventory(),
        (
            span("p1_s6", "## C\n| A | B | C |\n|---|---|---|\n" + "\n".join(ref_rows) + "\n", 28),
            [_claim(f"{name}，ns.tab", i) for i, name in enumerate(refs, 31)],
            [_item(31, "REFERENCE", "ns.tab"), _item(32, "REFERENCE", "ns.tab", 2)],
            [
                _item(31, "REFERENCE", "ns.tab", start=29),
                _item(32, "REFERENCE", "ns.tab", 2, start=29),
            ],
        ),
        (
            span("p1_s7", "## D\n- `ns.tab`\n", 34),
            [_claim("`ns.tab`", 34, 35, "reference")],
            [_item(35, "REFERENCE", "ns.tab")],
            [_item(35, "REFERENCE", "ns.tab", start=34)],
        ),
        (
            span("p1_s8", "## E\n- A: `sum`\n- B: `SUM(...)`\n", 37),
            [_claim("A: `sum`", 38), _claim("B: `SUM(...)`", 39, kind="formula")],
            *[
                [_item(38, "CLASSIFICATION", "sum", start=i), _item(39, "FORMULA", "SUM(...)", 2)]
                for i in (38, 37)
            ],
        ),
        (
            span("p1_s9", "## F\n- A: `ts_col`\n- B: 沿用上游 WHERE 子句\n", 41),
            [_claim("A: `ts_col`", 41, 42), _claim("B: 沿用上游 WHERE 子句", 43, kind="filter")],
            [
                _required(42, "REFERENCE", "ts_col"),
                _required(43, "FILTER", "沿用上游 WHERE 子句", 2),
            ],
        ),
        _placeholder(True),
        (
            span(
                "p1_s11", f"## A（甲，乙）\n| A | B | C |\n|---|---|---|\n| Z | 4 | {date} |\n", 50
            ),
            [_claim("甲，乙", 50, kind="reference"), _claim(f"Z，4，{date}", 51, 53)],
            *[
                [
                    _item(50, first, "甲"),
                    _item(50, second, "乙"),
                    _item(53, "REFERENCE", "Z", 2),
                    _item(53, "FACT", 1, *links),
                    _item(53, "FACT", 2, 2),
                ]
                for first, second, links in [
                    ("DEFINITION", "SCOPE", [2]),
                    ("FACT", "REFERENCE", [1, 2]),
                ]
            ],
        ),
        (
            span("p1_s12", "## G\n- `glide` — 平移\n- 或有偏移", 55),
            [_claim("`glide`，平移", 55, 56), _claim("或有偏移", 57, kind="boundary")],
            [
                _item(56, "CLASSIFICATION", "glide"),
                _item(56, "DEFINITION", "平移"),
                _item(57, "FACT", "或有偏移", 2),
            ],
        ),
    ]


def test_full_recorded_inventory_decision():
    decision, aliases = _replay(_recorded_cases())
    assert decision.repairable_source_ids == {"p1_s10"}
    assert [d.code for d in decision.defects_by_source["p1_s10"]] == ["UNRESOLVED_REFERENCE"]
    assert len(decision.accepted_source_ids) == 11
    assert sum(len(aliases[key]) for key in decision.accepted_source_ids) == 23
