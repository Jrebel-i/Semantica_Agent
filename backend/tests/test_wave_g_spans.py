from dataclasses import asdict, replace
from math import ceil
from types import SimpleNamespace

import pytest

from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.migrator import DualModelCallError
from semantica_agent.modules.documents.parser import parse_document_bytes
from semantica_agent.modules.documents.semantic_spans import (
    _context,
    group_spans,
    partition,
    source_payload,
    subdivide_spans,
)
from semantica_agent.modules.documents.structural_index import build_structural_index
from semantica_agent.modules.operations.model_policy import ModelSpec
from semantica_agent.request_budget import ModelBudget
from semantica_agent.semantic_audit.wire import EvidenceIndex

TABLE = [
    "# One",
    "## Two",
    "| a | b |",
    "| --- | --- |",
    *[f"| {n} | {'z' * 90} |" for n in range(400)],
]


def document(text):
    lines = [
        dict(line_no=n, text=t, section_id="a" if n == 1 else "b") for n, t in enumerate(text, 1)
    ]
    sections = [dict(section_id=s, start_line=n, level=n) for n, s in enumerate("ab", 1)]
    return lines, sections


def args(text, limit=4096):
    budget = ModelBudget(window=128000, output=16000, margin=512)
    primary = ModelSpec("primary", "m", budget, True, 1000000)
    verifier = replace(primary, role="verifier_1", model="n")
    policy = SimpleNamespace(primary=primary, verifiers=(verifier,), policy_digest="p", base_url="")
    return (
        SimpleNamespace(zone_a_max_batch_bytes=limit),
        policy,
        *document(text),
        "v",
        "hash",
        "knowledge_only",
    )


def test_large_table():
    params = args(TABLE)
    pieces, _ = migration.prepare_plan(*params, file_format="markdown")
    assert 30000 < len("\n".join(TABLE).encode()) < 50000
    assert [r for p in pieces for r in p.lines] == params[2]
    assert len(pieces) > 1
    assert pieces[0].lines[3]["line_no"] == 4
    for i, piece in enumerate(pieces, 1):
        spans = group_spans(piece, i)
        assert [r for span in spans for r in span.lines] == piece.lines
        if i > 1:
            context = source_payload(piece, spans)["context"]
            assert context[:4] == [[n, TABLE[n - 1]] for n in range(1, 5)]
            assert [n for n, _ in context] == sorted({n for n, _ in context})
            assert sum(len(t.encode()) for _, t in context) <= 1536


SQL = [
    "# One",
    "## Two",
    "```sql",
    "SELECT 1;",
    "SELECT a, b",
    "FROM t",
    "WHERE NOT",
    "  (a = 2 OR b IS NULL);",
    "```",
]


@pytest.mark.parametrize(
    "fmt,text,expected_digest",
    [
        (
            "markdown",
            ["plain", "words " * 500],
            "f967446c12f518c6786caeca9b186c4ecde6590fb2e4de85e0b985daf9864ebe",
        ),
        (
            "markdown",
            ["[[one]]", "== a ==", "b " * 200],
            "b61f1a9cf946228907e65c8a4167d70da2c5d6e29b4e26c04f48299473eb97d4",
        ),
        ("docx", TABLE[:10], "7afcb537f22e110fd878cc694c6773c304a54422586e30a13fa723729d5d7d0a"),
        ("pdf", SQL, "dfcd0d3e3c670fa9e8f762f5c8c4bdc8f305c67d4d48547639733454ef6e7e80"),
        (
            "markdown",
            TABLE[:6] + ["| bad |"],
            "06186806cb18cd1e311904dbc1985f609667074d0ab5202a77d4ec88c0fa91a3",
        ),
        (
            "markdown",
            SQL[:3] + ["SELECT FROM ;", SQL[-1]],
            "b405e179a286883e64e7acbe98aad0958ca1612529cec11e588c535a7020f656",
        ),
        (
            "markdown",
            SQL[:3] + ["do something", SQL[-1]],
            "b3456e069e0539b7973f5387136c5c0eb29d34d8b986792cfa111930eb1bba4c",
        ),
    ],
)
def test_passthrough(fmt, text, expected_digest):
    params = args(text, 256)
    _, policy, lines, sections, *identity = params
    index = build_structural_index(lines, sections, fmt)
    assert index.is_empty
    original = migration.prepare_plan(*params)
    assert migration.prepare_plan(*params, file_format=fmt) == original
    assert migration.prepare_plan(*params, structural_index=index) == original
    pieces, digest = original
    assert digest == expected_digest  # Generated independently with bd396ab.
    assert migration.plan_digest_v3(policy, *identity, pieces, structural_index=index) == digest

    def accept(*_):
        pass

    other = partition(lines, sections, 256, accept, structural_index=index)
    assert other == pieces == partition(lines, sections, 256, accept)
    for i, (a, b) in enumerate(zip(pieces, other, strict=True), 1):
        before = group_spans(a, i)
        after = group_spans(b, i, index)
        assert before == after
        assert subdivide_spans(before) == subdivide_spans(after, index)

        def body(payload):
            return migration._request(policy.primary, "extract", payload)[0]["prepared"].body_bytes

        assert body(source_payload(a, before)) == body(
            source_payload(b, after, structural_index=index)
        )


def test_sql_statement_boundaries():
    params = args(SQL)
    lines, sections = params[2:4]
    index = build_structural_index(lines, sections, "markdown")
    assert index.sql_blocks[0].statement_ranges == ((4, 4), (5, 8))
    assert index.density_factor(3, 9) == 1.25
    pieces, _ = migration.prepare_plan(*params, file_format="markdown")
    span = group_spans(pieces[0], 1)[-1]
    assert span.text == "\n".join(SQL[1:])
    assert subdivide_spans([span])[0][0].end_line == 5
    runner = migration.Runner(
        SimpleNamespace(), None, params[1], "v", file_format="markdown", structural_index=index
    )
    left, right = runner._subdivide([span])
    assert left[0].end_line == 4
    assert right[0].text == "\n".join(SQL[4:])
    assert source_payload(pieces[0], right)["context"] == [[1, "# One"], [2, "## Two"]]
    for limit in (len("\n".join(SQL[4:8]).encode()), 62):
        parts = partition(lines, sections, limit, lambda *_: None, index)
        assert [row for p in parts for row in p.lines] == lines
        assert all(p.lines[-1]["line_no"] not in (5, 6, 7) for p in parts)


def test_sql_span_limit_keeps_predicates_and_verbatim_text():
    text = (
        SQL[:3]
        + [
            row
            for n in range(6)
            for row in [f"SELECT '{'x' * 850}' AS a", "FROM t", f"WHERE NOT (b = {n});"]
        ]
        + SQL[-1:]
    )
    lines, sections = document(text)
    index = build_structural_index(lines, sections, "markdown")
    ranges = index.sql_blocks[0].statement_ranges
    assert len(ranges) == 6
    for limit in (1100, 4000, 9000):
        parts = partition(lines, sections, limit, lambda *_: None, index)
        spans = [s for i, p in enumerate(parts, 1) for s in group_spans(p, i)]
        assert "\n".join(s.text for s in spans) == "\n".join(text)
        for start, end in ranges:
            assert sum(s.contains(start, end) for s in spans) == 1


def test_fitting_table_moves_to_next_piece_before_splitting():
    text = ["x" * 700, *TABLE[1:10]]
    lines, sections = document(text)
    index = build_structural_index(lines, sections, "markdown")
    parts = partition(lines, sections, 800, lambda *_: None, index)
    assert len(parts) == 2
    assert parts[1].lines == lines[1:]
    assert len(group_spans(parts[1], 2)) == 1

    same_sec = ["# One", "x" * 650, *TABLE[2:9]]
    _, _, s_lines, s_secs, *_ = parsed(same_sec, 800)
    s_index = build_structural_index(s_lines, s_secs, "markdown")
    s_parts = partition(s_lines, s_secs, 800, lambda *_: None, s_index)
    assert len(s_parts) == 2
    assert s_parts[1].lines == s_lines[2:]


def test_runtime_header_is_read_only():
    params = args(TABLE[:18])
    pieces, _ = migration.prepare_plan(*params, file_format="markdown")
    piece = pieces[0]
    span = group_spans(piece, 1)[-1]
    index = build_structural_index(*params[2:4], "markdown")
    left, right = subdivide_spans([span], index)
    assert left[0].start_line == 2
    payload = source_payload(piece, right, structural_index=index)
    assert payload["context"] == [[n, TABLE[n - 1]] for n in range(1, 5)]
    assert payload["sources"][0]["rows"][0][0] == right[0].start_line
    with pytest.raises(ValueError, match="INVALID_RANGE"):
        migration._validate_extract(
            right,
            "v",
            "knowledge_only",
            dict(
                sources=[
                    dict(
                        source_id=right[0].source_id,
                        claims=[dict(lines=[3, 3], term="a", type="definition", claim="a")],
                    )
                ]
            ),
        )


def test_context_drops_under_pressure():
    lines, sections = document(TABLE[:60])
    index = build_structural_index(lines, sections, "markdown")

    def check(piece, spans):
        if piece.context:
            raise DualModelCallError(stage="plan", code="MODEL_WINDOW_EXCEEDED", message="full")

    parts = partition(lines, sections, 1024, check, index)
    assert len(parts) > 1
    for i, p in enumerate(parts, 1):
        assert not source_payload(p, group_spans(p, i))["context"]


@pytest.mark.parametrize("text", [TABLE[:18], SQL])
def test_density_digest_and_legacy_replay(text):
    params = args(text)
    _, policy, lines, sections, *identity = params
    index = build_structural_index(lines, sections, "markdown")
    pieces, digest = migration.prepare_plan(*params, file_format="markdown")
    assert migration.prepare_task_plan(*params, file_format="markdown")[:2] == (pieces, digest)
    assert digest == migration.plan_digest_v3(policy, *identity, pieces, structural_index=index)
    assert digest != migration.plan_digest_v3(policy, *identity, pieces)
    if index.tables:
        changed = replace(index, tables=(replace(index.tables[0], column_count=3),))
        assert digest != migration.plan_digest_v3(
            policy, *identity, pieces, structural_index=changed
        )
    legacy = migration.prepare_plan(*params, legacy_replacement=True)
    assert (
        migration.prepare_plan(
            *params, legacy_replacement=True, file_format="markdown", structural_index=index
        )
        == legacy
    )
    assert (
        migration.prepare_task_plan(
            *params, file_format="markdown", frozen_replacement_digest=legacy[1]
        )[:2]
        == legacy
    )
    span = group_spans(pieces[0], 1)[-1]
    assert index.density_factor(span.start_line, span.end_line) == 1.25
    payload = source_payload(pieces[0], [span])
    # Only table data rows (lines 5..) or SQL content lines (lines 4..8) carry 1.25x density.
    dense_start = (
        index.tables[0].separator_line + 1
        if index.tables
        else index.sql_blocks[0].content_start_line
    )
    dense_end = index.tables[0].end_line if index.tables else index.sql_blocks[0].content_end_line
    extra = sum(
        (len(r["text"].encode()) + (1 if idx else 0)) * 0.25
        for idx, r in enumerate(span.lines)
        if dense_start <= r["line_no"] <= dense_end
    )
    expected = migration.estimate_stage(
        "stage1_extract",
        sources=1,
        source_bytes=ceil(len(span.text.encode()) + extra),
    )
    assert migration._estimate("extract", payload, 0, [span], index) == expected
    assert migration._estimate("extract", payload, 0, structural_index=index) == expected
    assert expected.visible_tokens > migration._estimate("extract", payload, 0).visible_tokens


def test_runtime_window_drops_context_before_splitting_source():
    params = args(TABLE[:18])
    piece = migration.prepare_plan(*params, file_format="markdown")[0][0]
    index = build_structural_index(*params[2:4], "markdown")
    span = group_spans(piece, 1)[-1]
    _, right = subdivide_spans([span], index)
    payload = source_payload(piece, right)
    model = params[1].primary
    execution = {"path": "R"}

    def request(model, payload):
        return migration._request(
            model, "extract", payload, execution=execution, structural_index=index
        )[0]

    narrow = request(model, dict(payload, context=[]))["prepared"].body_bytes
    budget = model.window
    tight = replace(
        model,
        window=budget.model_copy(update=dict(window=len(narrow) + budget.output + budget.margin)),
    )
    assert request(tight, payload)["prepared"].body_bytes == narrow
    assert payload["context"]


def test_density_reduces_packing_at_capacity():
    params = args(TABLE[:38])
    index = build_structural_index(*params[2:4], "markdown")
    piece = migration.prepare_plan(*params, file_format="markdown")[0][0]
    spans = group_spans(piece, 1)[-2:]
    payload = source_payload(piece, spans)
    plain = migration._estimate("extract", payload, 0, spans)
    primary = params[1].primary
    model = replace(
        primary, window=primary.window.model_copy(update=dict(output=plain.visible_tokens))
    )

    def prepare(group):
        return source_payload(piece, group), None

    assert len(migration._packed(model, "extract", spans, prepare)) == 1
    assert len(migration._packed(model, "extract", spans, prepare, structural_index=index)) == 2


def parsed(text, limit=1024, output=16000):
    doc = parse_document_bytes(
        filename="input.md",
        raw_bytes="\n".join(text).encode(),
        max_upload_bytes=1000000,
        max_uncompressed_bytes=1000000,
    )
    settings, policy, _, _, *identity = args(text, limit)
    policy.primary = replace(
        policy.primary, window=policy.primary.window.model_copy(update={"output": output})
    )
    policy.verifiers = (replace(policy.verifiers[0], window=policy.primary.window),)
    return (
        settings,
        policy,
        list(map(asdict, doc.lines)),
        list(map(asdict, doc.sections)),
        *identity,
    )


def planned(params):
    pieces, _ = migration.prepare_plan(*params, file_format="markdown")
    return [s for i, p in enumerate(pieces, 1) for s in group_spans(p, i)]


def test_table_soft_anchor_is_an_evidence_boundary():
    params = parsed(["# H", *(["x"] * 117), "a | b", "---|---", "1. first | x", "second | y"])
    assert params[2][119]["section_id"] != params[2][120]["section_id"]
    spans = planned(params)
    assert [(s.start_line, s.end_line) for s in spans[-2:]] == [(1, 120), (121, 122)]
    evidence = EvidenceIndex(spans)
    assert evidence.payload(spans[-1].source_id)["rows"] == [
        [121, "1. first | x"],
        [122, "second | y"],
    ]


def table(width):
    return ["|" + "x" * (width - 4) + "|b|", "|---|---|", "|a|b|", "|c|d|"]


@pytest.mark.parametrize("width,output", [(1020, 16000), (700, 400)])
def test_header_capacity_fallback(width, output):
    rows = table(width)
    spans = planned(parsed(rows, output=output))
    assert [r["text"] for s in spans for r in s.lines] == rows
    assert all(len(s.text.encode()) <= 1024 for s in spans)


def test_header_pair_can_be_subdivided():
    params = parsed(table(1020), 1030)
    index = build_structural_index(*params[2:4], "markdown")
    pair = planned(params)[0]
    assert pair.end_line == 2
    left, right = subdivide_spans([pair], index)
    assert [left[0].text, right[0].text] == table(1020)[:2]


@pytest.mark.parametrize("limit", [2048, 604])
def test_sql_literal_keeps_every_owned_offset(limit):
    literal = "SELECT '" + "a" * 596 + " " * 604 + "',1"
    params = parsed(["```sql", literal, "```"], limit, 400)
    index = build_structural_index(*params[2:4], "markdown")
    assert index.density_factor(2, 2) > 1
    pieces, _ = migration.prepare_plan(*params, structural_index=index)
    batches = [group_spans(p, i) for i, p in enumerate(pieces, 1)]
    assert all(batches)
    spans = [s for batch in batches for s in batch if s.start_line <= 2 <= s.end_line]
    assert "".join(s.lines[2 - s.start_line]["text"] for s in spans) == literal
    if limit == 2048:
        assert len(spans) == 1 and spans[0].start_offset is None
    else:
        assert [(s.start_offset, s.end_offset) for s in spans] == [
            (0, 604),
            (604, 1208),
            (1208, len(literal)),
        ]
        assert EvidenceIndex(spans).payload(spans[1].source_id)["rows"] == [[2, " " * 604]]


def test_multiline_sql_whitespace_line_never_loses_owned_span():
    params = parsed(["```sql", "SELECT 'a", " " * 604, "b', 2;", "```"], 2048, 400)
    index = build_structural_index(*params[2:4], "markdown")
    assert index.sql_blocks[0].statement_ranges == ((2, 4),)
    pieces, _ = migration.prepare_plan(*params, structural_index=index)
    batches = [group_spans(p, i) for i, p in enumerate(pieces, 1)]
    assert all(batches)
    spans = [s for batch in batches for s in batch]
    ev = EvidenceIndex(spans)
    reconstructed = [row for s in spans for row in ev.payload(s.source_id)["rows"]]
    assert [3, " " * 604] in reconstructed


def test_runtime_cut_before_commented_statement_and_same_line_statements():
    params = parsed(["# H", "```sql", "-- " + "x" * 700, "SELECT a", "FROM t", "WHERE b=1;", "```"])
    index = build_structural_index(*params[2:4], "markdown")
    assert index.sql_blocks[0].statement_ranges == ((4, 6),)
    left, right = subdivide_spans([planned(params)[-1]], index)
    assert left[0].end_line == 1 and right[0].contains(4, 6)
    inner_left, inner_right = subdivide_spans(right, index)
    assert inner_left[0].end_line == 3 and inner_right[0].contains(4, 6)

    chained = parsed(["```sql", "SELECT a", "FROM t; SELECT b", "FROM u;", "```"])
    c_index = build_structural_index(*chained[2:4], "markdown")
    assert c_index.sql_blocks[0].statement_ranges == ((2, 3), (3, 4))
    c_left, c_right = subdivide_spans([planned(chained)[-1]], c_index)
    assert c_left[0].end_line in (1, 4)
    holder = c_right[0] if c_left[0].end_line == 1 else c_left[0]
    assert holder.contains(2, 3) and holder.contains(3, 4)


def test_single_row_runtime_continuation_drops_context_on_window_limit():
    params = parsed(table(32))
    piece = migration.prepare_plan(*params, file_format="markdown")[0][0]
    index = build_structural_index(*params[2:4], "markdown")
    span = group_spans(piece, 1)[0]
    _, right = subdivide_spans([span], index)
    assert right[0].start_line == right[0].end_line == 4
    payload = source_payload(piece, right, structural_index=index)
    assert payload["context"]
    model = params[1].primary
    execution = {"path": "R"}

    def request(m, p):
        return migration._request(m, "extract", p, execution=execution, structural_index=index)[0]

    narrow = request(model, dict(payload, context=[]))["prepared"].body_bytes
    budget = model.window
    tight = replace(
        model,
        window=budget.model_copy(update=dict(window=len(narrow) + budget.output + budget.margin)),
    )
    assert request(tight, payload)["prepared"].body_bytes == narrow


def test_mixed_table_and_unstructured_pseudocode_matches_baseline():
    rows = [
        *table(300),
        "",
        "p" * 1673,
        "```sql",
        "do something " + "z" * 300,
        "end " + "z" * 150,
        "```",
    ]
    params = parsed(rows, 4096)
    index = build_structural_index(*params[2:4], "markdown")
    assert index.tables[0].end_line == 4 and not index.sql_blocks
    spans = planned(params)
    assert [(s.start_line, s.end_line) for s in spans] == [(1, 6), (7, 10)]
    base_pieces, _ = migration.prepare_plan(*params)
    base_spans = [s for i, p in enumerate(base_pieces, 1) for s in group_spans(p, i)]
    assert [(s.source_id, s.start_line, s.end_line, s.text) for s in spans] == [
        (s.source_id, s.start_line, s.end_line, s.text) for s in base_spans
    ]


def test_large_header_never_leaks_through_neighbors():
    params = parsed(table(534)[:2] + ["|a|" + "b" * 170 + "|"] * 24, 900)
    pieces, _ = migration.prepare_plan(*params, file_format="markdown")
    assert len(pieces) > 3
    for p in pieces[1:]:
        assert all(r["line_no"] > 2 for r in p.context)


def test_single_row_without_density_keeps_baseline_group():
    rows = ["# H", "intro", *table(12)[:3]]
    params = parsed(rows)
    index = build_structural_index(*params[2:4], "markdown")
    assert index.tables and index.density_factor(1, 5) == 1
    assert [s.text for s in planned(params)] == ["\n".join(rows)]


def test_pseudocode_before_table_keeps_baseline_span():
    rows = [
        "# Intro",
        "## Example",
        "```sql",
        "do something " + "z" * 800,
        "end",
        "```",
        *table(300),
    ]
    params = parsed(rows, output=400)
    index = build_structural_index(*params[2:4], "markdown")
    assert not index.sql_blocks and index.tables[0].start_line == 7
    pieces, _ = migration.prepare_plan(*params, file_format="markdown")
    base_pieces, _ = migration.prepare_plan(*params)
    spans = [s for i, p in enumerate(pieces, 1) for s in group_spans(p, i)]
    base_spans = [s for i, p in enumerate(base_pieces, 1) for s in group_spans(p, i)]
    assert [(s.source_id, s.start_line, s.end_line, s.text) for s in spans if s.start_line < 7] == [
        ("p1_s1", 1, 1, rows[0]),
        ("p2_s1", 2, 6, "\n".join(rows[1:6])),
    ]
    assert [
        (s.source_id, s.start_line, s.end_line, s.text) for s in base_spans if s.start_line < 7
    ] == [
        ("p1_s1", 1, 1, rows[0]),
        ("p2_s1", 2, 6, "\n".join(rows[1:6])),
    ]
    assert pieces[0].context == base_pieces[0].context
    assert pieces[1].context == base_pieces[1].context


def test_low_density_sql_and_mixed_pseudocode_isolation():
    # 1. Low-density SQL block (density_score == 1) after long prose stays intact
    low_sql = parsed(["x" * 1982, "```sql", "SELECT a", "FROM t;", "```"], 4096)
    low_index = build_structural_index(*low_sql[2:4], "markdown")
    assert low_index.sql_blocks[0].statement_ranges == ((3, 4),)
    low_spans = planned(low_sql)
    assert any(s.contains(3, 4) for s in low_spans)

    # 2. Runtime subdivision outside structured regions matches baseline cut
    pseudo_then_sql = parsed(
        [
            "```sql",
            "do something",
            *(["pseudo"] * 7),
            "```",
            "```sql",
            "SELECT a,b",
            "FROM t;",
            "```",
        ],
        4096,
    )
    p_index = build_structural_index(*pseudo_then_sql[2:4], "markdown")
    span = planned(pseudo_then_sql)[0]
    base_left, _ = subdivide_spans([span])
    idx_left, _ = subdivide_spans([span], p_index)
    assert idx_left[0].end_line == base_left[0].end_line == 7

    # 3. Table density multiplier does not inflate unrelated pseudocode in mixed span
    for out_budget in (500, 470):
        mixed_dense = parsed(
            [*table(12), "", "```sql", "do something " + "z" * 600, "end " + "z" * 200, "```"],
            2048,
            out_budget,
        )
        mixed_spans = planned(mixed_dense)
        assert [(s.start_line, s.end_line) for s in mixed_spans] == [(1, 9)]

    # 4. Full heading line is never duplicated by overlapping neighbor fragment
    dup_heading = parsed(
        ["# " + "H" * 100, *table(12)[:2], "|a|" + "x" * 443 + "|", "|c|" + "d" * 200 + "|"], 600
    )
    dup_pieces, _ = migration.prepare_plan(*dup_heading, file_format="markdown")
    assert len(dup_pieces) >= 2
    ctx_lines = [r["line_no"] for r in dup_pieces[1].context]
    assert ctx_lines.count(1) <= 1

    # 5. Table header never split from separator when both fit in a fresh piece
    header_keep = parsed(["x" * 900, *table(120)[:2], *(["|a|b|"] * 151)], 1024)
    hk_pieces, _ = migration.prepare_plan(*header_keep, file_format="markdown")
    assert hk_pieces[0].lines[-1]["line_no"] == 1
    assert [r["line_no"] for r in hk_pieces[1].lines[:2]] == [2, 3]
    if len(hk_pieces) > 2:
        assert [r["line_no"] for r in hk_pieces[2].context[:2]] == [2, 3]

    # 6. Header/separator pair (density_factor == 1.0) has consistent plan & runtime weight
    hdr_pair = parsed(table(490), 1024, 400)
    hp_index = build_structural_index(*hdr_pair[2:4], "markdown")
    hp_pieces, _ = migration.prepare_plan(*hdr_pair, file_format="markdown")
    hp_span = group_spans(hp_pieces[0], 1)[0]
    assert (hp_span.start_line, hp_span.end_line) == (1, 4)
    assert hp_index.density_factor(1, 2) == 1.0
    hp_header = replace(
        hp_span,
        end_line=2,
        lines=hp_span.lines[:2],
        text="\n".join(r["text"] for r in hp_span.lines[:2]),
    )
    hp_payload = source_payload(hp_pieces[0], [hp_header])
    assert migration._estimate(
        "extract", hp_payload, 0, [hp_header], hp_index
    ) == migration._estimate("extract", hp_payload, 0, [hp_header])
    assert migration._prediction_fits(
        hdr_pair[1].primary, "extract", [hp_header], hp_payload, hp_index
    )

    # 7. Capacity adjustment re-checks non-monotonic density boundary and retries cleanly
    adj_rows = [
        *table(12)[:2],
        *(["|a|" + "x" * 175 + "|"] * 2),
        "t" * 200,
        *table(420),
    ]
    adj_spans = planned(parsed(adj_rows, 1024, 415))
    assert [(s.start_line, s.end_line) for s in adj_spans] == [(1, 4), (5, 9)]

    # 8. Oversized table already cut cleanly between complete rows keeps baseline spans
    clean_cut = [
        *table(12)[:2],
        *(["|a|" + "x" * 1000 + "|"] * 2),
        "",
        "```sql",
        "do something",
        "end",
        "```",
    ]
    cc_params = parsed(clean_cut, 4096)
    cc_spans = planned(cc_params)
    assert [(s.source_id, s.start_line, s.end_line) for s in cc_spans] == [
        ("p1_s1", 1, 3),
        ("p1_s2", 4, 9),
    ]

    # 9. Clipped oversized tables & SQL comment cuts preserve baseline cuts cleanly
    def r(n):
        return "|a|" + "x" * n + "|"

    clipped1 = planned(parsed(["p" * 1500, *table(12)[:2], r(400), r(400), r(1800)], 4096))
    assert [(s.start_line, s.end_line) for s in clipped1] == [(1, 4), (5, 5), (6, 6)]

    clipped2 = planned(parsed(["p" * 750, *table(12)[:2], r(150), r(800), r(800), r(800)], 1024))
    assert [(s.start_line, s.end_line) for s in clipped2] == [(1, 4), (5, 5), (6, 6), (7, 7)]

    def sql_row(n):
        return "SELECT '" + "x" * n + "';"

    sql_cmt = planned(
        parsed(
            [
                "p" * 300,
                "```sql",
                "SELECT 1;",
                "--" + "x" * 300,
                sql_row(550),
                sql_row(1250),
                "```",
            ],
            1024,
        )
    )
    assert any(s.end_line == 4 for s in sql_cmt)

    # 10. Large 4,000-row table groups linearly without quadratic re-encoding
    big_rows = [*table(12)[:2], *(["|a|" + "x" * 94 + "|"] * 4000)]
    _, _, b_lines, b_secs, *_ = parsed(big_rows, 4096)
    b_index = build_structural_index(b_lines, b_secs, "markdown")
    b_pieces = partition(b_lines, b_secs, 4096, lambda *_: None, b_index)
    assert sum(len(p.lines) for p in b_pieces) == len(b_lines)

    # 11. Fitting SQL block does not move a clean post-comment cut or shift pseudocode IDs
    post_cmt = [
        "# H",
        "p" * 1950,
        "```sql",
        "--hello",
        "SELECT '" + "x" * 50 + "';",
        "```",
        "end",
        "# Other",
        "```sql",
        "do something",
        "```",
    ]
    pc_spans = planned(parsed(post_cmt, 4096))
    assert [(s.source_id, s.start_line, s.end_line) for s in pc_spans] == [
        ("p1_s1", 1, 4),
        ("p1_s2", 5, 7),
        ("p1_s3", 8, 11),
    ]

    # 12. Overlapping chained SQL statements stay bounded (no singleton explosion)
    chain_sql = ["```sql", "SELECT", *(["1; SELECT"] * 199), "1;", "```"]
    ch_pieces, _ = migration.prepare_plan(*parsed(chain_sql, 1024), file_format="markdown")
    assert len(ch_pieces) == 2

    # 13. Clean post-separator cut when first data row cannot fit alongside header stays baseline
    for lim in (1024, 2000, 4096):
        ov_row = [
            "# H",
            "p" * 100,
            *table(12)[:2],
            "|a|" + "x" * (lim - 24) + "|",
            "# Other",
            "```sql",
            "do something",
            "```",
        ]
        ov_spans = planned(parsed(ov_row, lim))
        assert [(s.source_id, s.start_line, s.end_line) for s in ov_spans] == [
            ("p1_s1", 1, 4),
            ("p2_s1", 5, 5),
            ("p3_s1", 6, 9),
        ]

    # 14. Oversized table header+sep or oversized SQL statement never shifts pseudocode IDs
    suffix = ["# Other", "```sql", "do something", "```"]
    ov_tbl_spans = planned(parsed(["# H", *table(1995)[:3], *suffix], 2000))
    assert ov_tbl_spans[-1].source_id == "p2_s2"
    ov_sql_spans = planned(
        parsed(["# H", "```sql", "SELECT '" + "x" * 1000, "y" * 1000 + "';", "```", *suffix], 2000)
    )
    assert ov_sql_spans[-1].source_id == "p2_s2"

    # 15. Units exceeding model output budget never move boundaries or shift pseudocode IDs
    mb_tbl = parsed(
        ["# H", *table(600)[:1], "|---|" + "-" * 900 + "|", "|a|b|", *suffix], 2000, 500
    )
    mb_tbl[1].primary = replace(mb_tbl[1].primary, supports_disable_thinking=True)
    assert planned(mb_tbl)[-1].source_id == "p3_s1"

    mb_sql = parsed(
        ["# H", "```sql", "SELECT '" + "x" * 600, "y" * 920 + "';", "```", *suffix], 2000, 500
    )
    mb_sql[1].primary = replace(mb_sql[1].primary, supports_disable_thinking=True)
    assert planned(mb_sql)[-1].source_id == "p3_s1"

    # 16. Initial grouping also guards model-oversized units preceded by prose
    mb_tbl_prose = parsed(
        ["# H", "p" * 500, *table(600)[:1], "|---|" + "-" * 900 + "|", "|a|b|", *suffix],
        2000,
        600,
    )
    mb_tbl_prose[1].primary = replace(mb_tbl_prose[1].primary, supports_disable_thinking=True)
    assert planned(mb_tbl_prose)[-1].source_id == "p3_s1"

    mb_sql_prose = parsed(
        ["# H", "p" * 500, "```sql", "SELECT '" + "x" * 600, "y" * 920 + "';", "```", *suffix],
        2000,
        600,
    )
    mb_sql_prose[1].primary = replace(mb_sql_prose[1].primary, supports_disable_thinking=True)
    assert planned(mb_sql_prose)[-1].source_id == "p3_s1"


@pytest.mark.parametrize("sql", [False, True])
def test_fragment_context_preserves_distinct_slices(sql):
    text = (
        ["```sql", "SELECT '" + "x" * 3000 + "';", "```"]
        if sql
        else table(12)[:2] + ["|a|" + "x" * 3000 + "|"]
    )
    _, _, lines, sections, *_ = parsed(text)
    index = build_structural_index(lines, sections, "markdown")
    pieces = partition(lines, sections, 800, lambda *_: None, index)
    p = next(p for p in pieces if p.lines[0].get("start_offset") == 800)
    n = p.lines[0]["line_no"]
    context = _context(p.context + p.context, lines, index, n, n)
    assert [(r["start_offset"], r["end_offset"]) for r in context if r["line_no"] == n] == [
        (288, 800),
        (1600, 2112),
    ]


def test_many_small_tables_bound_region_visits():
    _, _, lines, sections, *_ = parsed([row for _ in range(200) for row in [*table(12), ""]])
    index = build_structural_index(lines, sections, "markdown")
    assert len(index.tables) == 200
    visits = 0

    # Count copied regions as well as scans, independently of machine speed.
    class Tables(tuple):
        def __getitem__(self, key):
            nonlocal visits
            result = super().__getitem__(key)
            if isinstance(key, slice):
                visits += len(result)
            return result

        def __iter__(self):
            nonlocal visits
            for item in super().__iter__():
                visits += 1
                yield item

    index = replace(index, tables=Tables(index.tables))
    pieces = partition(lines, sections, 256, lambda *_: None, index)
    for i, p in enumerate(pieces, 1):
        spans = group_spans(p, i)
        migration._estimate("extract", source_payload(p, spans), 0, spans, index)
    assert [r for p in pieces for r in p.lines] == lines
    assert visits < 200 * 50
