import logging
from dataclasses import asdict

import pytest
from sqlglot import parse_one

from semantica_agent.modules.documents.parser import parse_document_bytes
from semantica_agent.modules.documents.structural_index import build_structural_index


def parse(text):
    return parse_document_bytes(
        filename="sample.md",
        raw_bytes=text.encode(),
        max_upload_bytes=100000,
        max_uncompressed_bytes=100000,
    )


def index(text):
    doc = parse(text)
    return build_structural_index(doc.lines, doc.sections, doc.file_format)


def test_table_continuation_uses_original_heading_path_and_header():
    doc = parse(
        "# A\n## B\n## C\n| 甲 | `a|b` |\n| :--- | ---: |\n| 一 | a\\|b |\n| 二 | `x|y` |\n\nend"
    )
    lines = [asdict(row) for row in doc.lines]
    result = build_structural_index(lines, [asdict(s) for s in doc.sections], "markdown")
    assert not result.is_empty
    (table,) = result.tables
    assert (table.header_line, table.separator_line, table.start_line, table.end_line) == (
        4,
        5,
        4,
        7,
    )
    assert table.heading_lines == (1, 3)
    assert table.row_lines == (6, 7) and table.column_count == 2
    assert result.readonly_context_lines(7, 9) == [1, 3, 4, 5]
    assert result.readonly_context_lines(9, 9) == []
    assert result.preferred_split_after(4, 7, 6) == 6
    assert result.preferred_split_after(4, 7, 4) == 6
    assert result.preferred_split_after(4, 5, 4) is None
    assert result.density_factor(6, 7) == 1.25
    assert result.density_factor(8, 9) == 1
    assert lines == [asdict(row) for row in doc.lines]


def test_sql_statement_ranges_preserve_source_and_ignore_quoted_semicolons():
    doc = parse(
        "# A\n~~~SQL\n-- ;\nSELECT a, ';'\nFROM t; -- ;\n\n"
        "SELECT b\nFROM u\nWHERE b > 1;\n~~~~\nend"
    )
    lines = [asdict(row) for row in doc.lines]
    result = build_structural_index(lines, doc.sections, "markdown")
    (block,) = result.sql_blocks
    assert (block.fence_start_line, block.fence_end_line) == (2, 10)
    assert (block.content_start_line, block.content_end_line) == (3, 9)
    assert block.statement_ranges == ((4, 5), (7, 9))
    assert block.dialect == "sql"
    assert set(block.referenced_identifiers) == {"a", "b", "t", "u"}
    assert block.heading_lines == (1,)
    assert result.readonly_context_lines(7, 9) == [1]
    assert result.preferred_split_after(2, 10, 8) == 5
    assert result.preferred_split_after(2, 11, 10) == 10
    assert result.preferred_split_after(4, 9, 4) == 5
    assert result.preferred_split_after(7, 9, 8) is None
    assert result.density_factor(4, 9) == 1.25
    assert lines == [asdict(row) for row in doc.lines]


@pytest.mark.parametrize(
    "text",
    [
        "A paragraph.",
        "[[link|label]]\n{{a|b}}",
        "# a\n## b",
        "a|b\n|\n|||",
        "a|b\n---|---|---\n1|2",
        "a|b\n1|2",
        "a|b\n---|---\n1|2\n3|4|5",
        "a|b\n---|---\n1|`abc",
        "a|b\n---|---\n1|2\\",
        "|a|b|\n|---|---|\n|1|2",
        "```text\na|b\n---|---\n1|2\n```",
        "~~~~\n~~~\na|b\n---|---\n1|2\n~~~~",
        "```sql\nSELECT 1",
        "```python\nSELECT 1;\n```",
        "```python sql\nSELECT 1;\n```",
        "~~~text\n    ~~~\na|b\n---|---\n1|2\n3|4",
        "```text\n``` extra\na|b\n---|---\n1|2",
        "```text\n~~~\na|b\n---|---\n1|2",
        "    ```sql\n    SELECT a,b FROM t\n    ```",
        "\t~~~sql\n\tSELECT a,b FROM t\n\t~~~",
        "    a|b\n    ---|---\n    1|2\n    3|4",
        "a|b\n    ---|---\n1|2",
        "a|b\n---|---\n\t1|2",
        "<!--\na|b\n---|---\n1|2\n3|4\n-->",
        "   <!--\n```sql\nSELECT 1,2\n```\n-->",
        "Use `<!--` to open.\n\n~~~text\n-->\na|b\n---|---\n1|2\n3|4\n~~~",
        "a|b\n---|---\n1|2\n3|4\n5|6|7 <!-- note -->",
        "<!-- a|b -->\n---|---\n1|2",
        "```\nSELECT 1;\n```",
    ],
)
def test_passthrough(text, caplog):
    result = index(text)
    assert result.is_empty and result.fingerprint() == ""
    assert result.readonly_context_lines(3, 4) == []
    assert result.density_factor(1, 100) == 1.0
    assert result.preferred_split_after(1, 100, 3) is None
    assert not caplog.records


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
def test_non_markdown_is_never_scanned(fmt):
    doc = parse("a|b\n---|---\n1|2\n```sql\nSELECT 1;\n```")
    assert build_structural_index(doc.lines, doc.sections, fmt).is_empty
    assert build_structural_index(None, None, fmt).is_empty


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT FROM",
        "SELECT",
        "SELECT FROM t",
        "SELECT a,,b FROM t",
        "SELECT a, /* gap */ ,b FROM t",
        "SELECT ,a FROM t",
        "SELECT DISTINCT ,a FROM t",
        "SELECT DISTINCT ON (a) ,a,b FROM t",
        "SELECT DISTINCT ON (coalesce(a, 1)) ,a,b FROM t",
        "SELECT DISTINCT ON ((SELECT DISTINCT ON (x) x FROM u)) ,a,b FROM t",
        "SELECT DISTINCT ON () a FROM t",
        "SELECT ALL ,a,b FROM t",
        "SELECT a,b FROM t WHERE x IN",
        "SELECT a,b FROM t WHERE x IN ()",
        "SELECT a,b FROM t WHERE x BETWEEN 1 AND",
        "SELECT a,b FROM t WHERE x BETWEEN 1 2",
        "SELECT a,b FROM t WHERE x BETWEEN 1 2 AND y = 3",
        "SELECT a,b FROM t WHERE x BETWEEN (SELECT 1 FROM u WHERE a = 1 AND b = 2) 3",
        "SELECT a, SUM(b) OVER (ORDER BY a ROWS BETWEEN 1 PRECEDING) FROM t",
        "SELECT a,b FROM t WHERE x LIKE",
        "SELECT a,b FROM t WHERE x IS NOT",
        "SELECT a FROM t JOIN u ON LEFT JOIN v ON true",
        "SELECT 1; UPDATE t SET a",
        "SELECT 1; UPDATE t SET a = 1, RETURNING x",
        "UPDATE t SET a = 1, b",
        "UPDATE t SET a =",
        "UPDATE t SET ,a = 1",
        "INSERT INTO t VALUES",
        "INSERT INTO t VALUES ()",
        "INSERT INTO t VALUES ,(1)",
        "SELECT ()",
        "SELECT a WHERE ()",
        "SELECT a FROM t JOIN u ON ()",
        "SELECT a FROM t JOIN u USING ()",
        "SELECT a, FROM t",
        "SELECT a, b FROM t JOIN u ON",
        "SELECT a FROM t JOIN u ON; SELECT 1",
        "SELECT a FROM t JOIN u ON WHERE a",
        "SELECT a FROM t WHERE",
        "SELECT a FROM t HAVING;",
        "SELECT a FROM t WHERE a AND",
        "SELECT a FROM t WHERE a OR;",
        "SELECT a FROM t GROUP BY",
        "SELECT a FROM t ORDER BY",
        "SELECT unknown_func(a), b FROM t",
        "SELECT a, ? FROM t",
        "UPDATE t SET",
        "INSERT INTO t",
        "x := x + 1; y := y + 1",
        "SELECT 1; x = 1",
        "ABS(1)",
        "SELECT JSON_EXTRACT(x, '$.example[') FROM",
        "SELECT JSON_EXTRACT(x, '$.example[') FROM t",
        "SELECT (",
        "SELECT 'abc",
        "SELECT 1; SELECT (",
        "IF x THEN do something",
        "这是一段中文说明",
        "这段 文字",
        "CALL my_proc(1)",
        "SELECT 1; VACUUM x;",
        "-- SELECT a",
        "SELECT " + "(" * 36 + "x" + ")" * 36,
        "SELECT " + ",".join(["x"] * 600),
        "SELECT 1;\n" * 520,
        "SELECT '" + "文" * 11000 + "'",
    ],
    ids=lambda sql: sql[:24],
)
def test_unproven_sql_silently_ignored(sql, caplog):
    result = index(f"# Heading\n```sql\n{sql}\n```")
    assert len(caplog.records) == 0
    assert result.is_empty and result.fingerprint() == ""
    assert result.density_factor(1, 1000) == 1.0
    assert result.readonly_context_lines(3, 3) == []


@pytest.mark.parametrize("marker", ["```", "~~~"])
def test_fence_info_and_indentation(marker):
    result = index(
        f'   {marker} SQL title="orders"\nSELECT 1, 2\n   {marker}{marker[0]} \t\n'
        "<!-- note -->\n<!-- hidden\n```sql\nSELECT 3\n```\n-->\n"
        "a|b\n---|---\n1|2\n    3|4"
    )
    (block,) = result.sql_blocks
    assert block.dialect == "sql" and block.statement_ranges == ((2, 2),)
    assert result.tables[0].row_lines == (12,)


@pytest.mark.parametrize("prefix", ["before <!--", "<!-- hidden --> <!--"])
def test_inline_comment_does_not_hide_next_fence(prefix):
    result = index(f"{prefix}\n```sql\nSELECT 1,2\n```\n-->")
    assert result.sql_blocks[0].statement_ranges == ((3, 3),)


def test_strict_closing_marker_is_local_to_index():
    doc = parse("# A\n~~~text\nbody\n    ~~~\n## B\n[docs](doc.md)\na|b\n---|---\n1|2\n3|4")
    assert [section.title for section in doc.sections] == ["A", "B"]
    assert len(doc.outbound_hints) == 1
    assert not doc.parser_warnings
    assert build_structural_index(doc.lines, doc.sections, doc.file_format).is_empty


def test_complete_statements_and_joins_without_on_are_accepted():
    result = index(
        "```sql\nCREATE TABLE t (a INT);\nINSERT INTO t VALUES (1);\n"
        "UPDATE t SET a = 2;\nSELECT a FROM t CROSS JOIN u;\nSELECT a FROM t JOIN u USING (a)\n```"
    )
    assert result.sql_blocks[0].statement_ranges == tuple((n, n) for n in range(2, 7))


def test_compound_keywords_preserve_both_statement_endpoints():
    result = index("```sql\nSELECT a FROM t GROUP\nBY a;\nSELECT 2\n```")
    assert result.sql_blocks[0].statement_ranges == ((2, 3), (4, 4))
    assert result.preferred_split_after(1, 5, 2) == 3


@pytest.mark.parametrize(
    "tag", ["sql", "doris", "presto", "trino", "hive", "mysql", "postgres", "duckdb"]
)
def test_invalid_json_path_is_silent_at_info(tag, caplog):
    with caplog.at_level(logging.INFO, logger="sqlglot"):
        assert index(f"```{tag}\nSELECT JSON_EXTRACT(x, '$.example[') FROM\n```").is_empty
        if tag == "postgres":
            assert index("```postgres\nSELECT JSON_EXTRACT(a[1], '$.example[') FROM\n```").is_empty
    assert len(caplog.records) == 0


def test_complete_predicates_and_assignments():
    result = index(
        "```sql\nSELECT ALL a,b FROM t JOIN u ON t.id = u.id WHERE x IN (1,2) "
        "AND y IN (SELECT y FROM v) AND z BETWEEN 1 AND 2 AND a LIKE 'a%' AND b IS NULL;\n"
        "UPDATE t SET a = 1, b = 2;\nINSERT INTO t VALUES (1,2), (3,4)\n```"
    )
    assert result.sql_blocks[0].statement_ranges == ((2, 2), (3, 3), (4, 4))


def test_valid_json_path_and_multiple_dense_regions(caplog):
    result = index("a|b\n---|---\n1|2\n3|4\n```sql\nSELECT JSON_EXTRACT(x, '$.a'), y FROM t\n```")
    assert result.density_factor(3, 4) == 1.25
    assert result.density_factor(6, 6) == 1.25
    assert result.density_factor(4, 6) == 1.25
    assert not caplog.records


@pytest.mark.parametrize("depth", [32, 33])
def test_exact_depth_limit(depth, caplog):
    sql = "SELECT " + "(" * (depth - 1) + "1" + ")" * (depth - 1)
    assert max(node.depth for node in parse_one(sql).walk()) == depth
    assert index(f"```sql\n{sql}\n```").is_empty == (depth > 32)
    assert not caplog.records


@pytest.mark.parametrize("count", [1024, 1025])
def test_exact_node_limit(count, caplog):
    sql = "SELECT " + ",".join(["1"] * (count - 1))
    assert len(list(parse_one(sql).walk())) == count
    assert index(f"```sql\n{sql}\n```").is_empty == (count > 1024)
    assert not caplog.records


def test_parser_recursion_failure_preserves_neighbors(caplog):
    sql = "SELECT " + "(" * 2000 + "1" + ")" * 2000
    with pytest.raises(RecursionError):
        parse_one(sql)
    result = index(f"```sql\nSELECT 1\n```\n```sql\n{sql}\n```\n```sql\nSELECT 2\n```")
    assert [block.statement_ranges for block in result.sql_blocks] == [((2, 2),), ((8, 8),)]
    assert not caplog.records


@pytest.mark.parametrize(
    "tag", ["sql", "doris", "presto", "trino", "hive", "mysql", "postgres", "duckdb"]
)
def test_supported_dialects(tag):
    result = index(f"```{tag}\nSELECT a, b FROM t\n```")
    (block,) = result.sql_blocks
    assert block.dialect == tag and block.statement_ranges == ((2, 2),)
    assert result.density_factor(2, 2) == 1.25
    assert result.readonly_context_lines(2, 2) == []


def test_same_line_statements_cannot_be_separated_at_a_line_boundary():
    result = index("```sql\nSELECT 1; SELECT\n2;\n```")
    assert result.sql_blocks[0].statement_ranges == ((2, 2), (2, 3))
    assert result.preferred_split_after(1, 4, 2) is None


def test_byte_limit_includes_newlines_and_rejects_only_oversized_block():
    sql = "SELECT\n'" + "x" * (32768 - len("SELECT\n''")) + "'"
    result = index(f"```sql\n{sql} \n```\n```sql\n{sql}\n```")
    (block,) = result.sql_blocks
    assert block.statement_ranges == ((6, 7),)
    assert result.density_factor(1, 8) == 1.0


def test_mixed_document_keeps_hints_local_to_valid_regions(caplog):
    result = index(
        "# A\n```sql\nCALL xyz(1)\n```\n"
        "a|b\n---|---\n1|2\n\n"
        "## B\n```mysql\nSELECT `x` FROM `t`\nWHERE x > 1 AND x < 10\n```"
    )
    assert result.tables[0].row_lines == (7,)
    assert result.readonly_context_lines(7, 7) == [1, 5, 6]
    assert result.readonly_context_lines(3, 3) == []
    assert result.density_factor(1, 9) == 1
    assert result.density_factor(11, 12) == 1.25
    assert result.readonly_context_lines(12, 12) == [1, 9]
    assert result.sql_blocks[0].statement_ranges == ((11, 12),)
    assert not caplog.records


def test_missing_physical_line_cannot_form_a_table():
    doc = parse("a|b\nmissing\n---|---\n1|2")
    assert build_structural_index(doc.lines[:1] + doc.lines[2:], doc.sections, "markdown").is_empty


def test_large_table_deterministic_boundaries():
    rows = [f"{i}|" + "字" * 22 for i in range(500)]
    text = "a|b\n---|---\n" + "\n".join(rows)
    assert 30000 <= len(text.encode()) <= 50000
    result = index(text)
    assert result.tables[0].row_lines == tuple(range(3, 503))
    assert result.readonly_context_lines(300, 400) == [1, 2]
    assert result.density_factor(200, 400) == 1.25
    for n in range(3, 502):
        assert result.preferred_split_after(1, 502, n) == n
    assert len(result.fingerprint()) == 64
    assert result.fingerprint() == index(text).fingerprint()
    assert result.fingerprint() != index(text + "\n501|x").fingerprint()
