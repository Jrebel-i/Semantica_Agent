"""Ephemeral syntax hints over immutable, one-based document coordinates."""

import json
import re
import unicodedata
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from hashlib import sha256
from itertools import pairwise

import yaml
from sqlglot import Dialect, ErrorLevel, exp
from sqlglot.jsonpath import parse as parse_json_path
from sqlglot.tokens import TokenType as T

from semantica_agent.semantic_audit.public_text import contains_sql_qualified_ref

from .parser import _MD_HEADING_RE, ParsedLine, ParsedSection, scan_sensitive_content
from .statements import table_cells

_DENSE_FACTOR = 1.25  # One bounded allowance, even for slices overlapping several regions.
_MAX_READONLY_CONTEXT_BYTES = 4096
_PHYSICAL_TOKEN_RE = re.compile(
    r"`|\$\{|[=<>]"
    r"|(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+(?![A-Za-z0-9_])",
    re.I,
)
_SQL_KEYWORD_RE = re.compile(r"\b(?:select|from|where|group\s+by|order\s+by|case\s+when)\b", re.I)


def is_physical_document_subject(value: str) -> bool:
    """Reject SQL/table/column-shaped strings as attribution-only document subjects."""
    if not isinstance(value, str):
        return True
    normalized = unicodedata.normalize("NFKC", value)
    return bool(_SQL_KEYWORD_RE.search(normalized) or _physical_token(normalized))


def _physical_token(text: str) -> bool:
    return bool(_PHYSICAL_TOKEN_RE.search(text) or contains_sql_qualified_ref(text))


def safe_context_line(text: str, *, heading: bool = False) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    if heading and _MD_HEADING_RE.fullmatch(text):
        # Markdown labels can describe SQL clauses. Only mask relative file extensions.
        visible = re.sub(r"(\]\(\./(?:\S*?/)?[\w-]+)\.md(?=\))", r"\1", normalized)
        physical = _physical_token(visible)
    else:
        physical = is_physical_document_subject(normalized)
    return not physical and not scan_sensitive_content([ParsedLine(1, normalized, "")])


def is_yaml_parent_line(text: str) -> bool:
    return bool(re.fullmatch(r" *[\w-]+: *", text))


def fits_readonly_context(context: dict) -> bool:
    return len(json.dumps(context, ensure_ascii=False).encode()) <= _MAX_READONLY_CONTEXT_BYTES


@dataclass(frozen=True)
class TableRegion:
    header_line: int
    separator_line: int
    start_line: int
    end_line: int
    row_lines: tuple[int, ...]
    column_count: int
    heading_lines: tuple[int, ...]
    density_score: float


@dataclass(frozen=True)
class SqlBlockRegion:
    fence_start_line: int
    fence_end_line: int
    content_start_line: int
    content_end_line: int
    dialect: str
    statement_ranges: tuple[tuple[int, int], ...]
    referenced_identifiers: tuple[str, ...]
    heading_lines: tuple[int, ...]
    density_score: float


@dataclass(frozen=True)
class StructuralIndex:
    tables: tuple[TableRegion, ...] = ()
    sql_blocks: tuple[SqlBlockRegion, ...] = ()
    heading_path_starts: tuple[tuple[int, tuple[int, ...]], ...] = ()
    frontmatter_end: int = 0
    subject_hints: tuple[tuple[int, str, str], ...] = ()
    yaml_paths: tuple[tuple[int, ...], ...] = ()
    metadata_lines: tuple[int, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.tables and not self.sql_blocks

    def preferred_split_after(self, start_line: int, end_line: int, target_line: int) -> int | None:
        """Nearest internal cut to the target, preferring the earlier cut on ties."""

        def nearest(cuts):
            return min(
                (n for n in cuts if start_line <= n < end_line),
                key=lambda n: (abs(n - target_line), n),
                default=None,
            )

        for table in self.tables:
            if table.start_line <= target_line <= table.end_line:
                first = max(start_line, table.separator_line + 1)
                last = min(end_line - 1, table.end_line)
                if first <= last:
                    return min(max(first, target_line), last)
                return nearest((table.start_line - 1, table.end_line))
        for block in self.sql_blocks:
            if block.fence_start_line <= target_line <= block.fence_end_line:
                if target_line == block.fence_end_line and target_line < end_line:
                    return target_line
                cuts = (
                    end for (_, end), (begin, _) in pairwise(block.statement_ranges) if end < begin
                )
                return nearest(cuts) or nearest((block.fence_start_line - 1, block.fence_end_line))
        return None

    def readonly_context(self, lines, start_line: int, end_line: int) -> dict:
        """Return bounded, syntax-only context strictly outside the owned span."""
        if not lines or end_line < start_line:
            return {}
        first = _field(lines[0], "line_no")
        result = {}

        def include(key, numbers):
            if not numbers:
                return
            rows = []
            char_lower_bound = 0
            for number in numbers:
                offset = number - first
                if not 0 <= offset < len(lines) or _field(lines[offset], "line_no") != number:
                    return
                text = _field(lines[offset], "text")
                markdown_heading = key == "heading_path" and not in_yaml
                if len(text) > _MAX_READONLY_CONTEXT_BYTES or not safe_context_line(
                    text, heading=markdown_heading
                ):
                    if markdown_heading:
                        # An unsafe descendant cannot erase a safe ancestor's exclusion.
                        continue
                    return
                char_lower_bound += len(text)
                if char_lower_bound > _MAX_READONLY_CONTEXT_BYTES:
                    return
                rows.append([number, text])
            if rows and fits_readonly_context({**result, key: rows}):
                result[key] = rows

        in_yaml = 1 <= start_line <= self.frontmatter_end
        if first == 1 and self.subject_hints and (
            (in_yaml and end_line <= self.frontmatter_end)
            or (start_line in self.metadata_lines and end_line in self.metadata_lines)
        ):
            for number, kind, value in self.subject_hints:
                if not start_line <= number <= end_line:
                    result["document_context"] = dict(
                        kind=kind, line=number, subject=value, attribution_only=True
                    )
                    break
        if in_yaml:
            # Only the parsed YAML ancestry is eligible. Comments are not headings.
            if (
                first == 1
                and end_line <= self.frontmatter_end
                and start_line < len(self.yaml_paths)
            ):
                include("heading_path", self.yaml_paths[start_line])
            return result

        pos = bisect_right(self.heading_path_starts, start_line, key=lambda entry: entry[0])
        if pos:
            include(
                "heading_path",
                tuple(
                    n for n in self.heading_path_starts[pos - 1][1]
                    if self.frontmatter_end < n < start_line
                ),
            )
        pos = bisect_right(self.tables, start_line, key=lambda table: table.start_line)
        if pos:
            table = self.tables[pos - 1]
            if start_line > table.separator_line and end_line <= table.end_line:
                include("table_header", (table.header_line, table.separator_line))
        return result

    def readonly_context_lines(self, start_line: int, end_line: int) -> list[int]:
        if end_line < start_line:
            return []
        for table in self.tables:
            if table.start_line < start_line <= table.end_line:
                context = (*table.heading_lines, table.header_line, table.separator_line)
                return [n for n in context if n < start_line]
        for block in self.sql_blocks:
            if block.fence_start_line < start_line <= block.fence_end_line:
                return list(block.heading_lines)
        return []

    def density_factor(self, start_line: int, end_line: int) -> float:
        factor = 1.0
        for table in self.tables:
            if max(start_line, table.separator_line + 1) <= min(end_line, table.end_line):
                factor = max(factor, table.density_score)
        for block in self.sql_blocks:
            if max(start_line, block.content_start_line) <= min(end_line, block.content_end_line):
                factor = max(factor, block.density_score)
        return factor

    def fingerprint(self) -> str:
        if self.is_empty:
            return ""
        return sha256(
            json.dumps(
                {"tables": self.tables, "sql_blocks": self.sql_blocks},
                default=asdict,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()


def _separator(cells):
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


_INDENTED_CODE = re.compile(r"^(?: {4}| {0,3}\t)")
_BLOCK_COMMENT_OPEN_RE = re.compile(r"^ {0,3}<!--")
_STRUCTURAL_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})(.*)$")


def _closes_structural_fence(text, marker):
    stripped = text.strip(" \t")
    return (
        not _INDENTED_CODE.match(text)
        and len(stripped) >= len(marker)
        and not stripped.strip(marker[0])
    )


def is_table_header(header: str, separator: str) -> bool:
    if "|" not in separator or _INDENTED_CODE.match(separator) or _INDENTED_CODE.match(header):
        return False
    delimiters = table_cells(separator, strict=True)
    return _separator(delimiters) and _valid_header_cells(header, delimiters)


def _valid_header_cells(header, delimiters):
    cells = table_cells(header, strict=True)
    return (
        len(cells) == len(delimiters)
        and any(cells)
        and not _separator(cells)
        and (len(cells) > 1 or header.strip().startswith("|"))
    )


def _table(rows, pos, headings):
    header = rows[pos]
    sep = rows[pos + 1]
    if "|" not in sep.text or "-" not in sep.text or _INDENTED_CODE.match(sep.text):
        return None, pos + 1
    delimiters = table_cells(sep.text, strict=True)
    if not _separator(delimiters):
        return None, pos + 1
    width = len(delimiters)
    valid = _valid_header_cells(header.text, delimiters)
    cursor = pos + 2
    # Validate the entire run before publishing even its first row.
    while cursor < len(rows):
        row = rows[cursor]
        if (
            "|" not in row.text
            or _INDENTED_CODE.match(row.text)
            or _BLOCK_COMMENT_OPEN_RE.match(row.text)
            or _STRUCTURAL_FENCE_OPEN_RE.match(row.text)
            or _MD_HEADING_RE.match(row.text)
        ):
            break
        values = table_cells(row.text, strict=True)
        if (
            len(values) != width
            or _separator(values)
            or (width == 1 and not row.text.strip().startswith("|"))
        ):
            valid = False
        cursor += 1
    if not valid or cursor == pos + 2:
        return None, cursor
    numbers = tuple(row.line_no for row in rows[pos + 2 : cursor])
    return TableRegion(
        header.line_no,
        sep.line_no,
        header.line_no,
        numbers[-1],
        numbers,
        width,
        headings,
        _DENSE_FACTOR if len(numbers) > 1 else 1.0,
    ), cursor


_SQL_TAGS = frozenset({"sql", "doris", "presto", "trino", "hive", "mysql", "postgres", "duckdb"})
_MAX_SQL_BYTES = 32 * 1024
_MAX_NODES = 1024
_MAX_DEPTH = 32


_NEEDS_VALUE = {
    T.ON,
    T.WHERE,
    T.HAVING,
    T.AND,
    T.OR,
    T.COMMA,
    T.GROUP_BY,
    T.ORDER_BY,
    T.IN,
    T.BETWEEN,
    T.LIKE,
    T.IS,
    T.SET,
}
_JOIN_MODIFIERS = {T.LEFT, T.RIGHT, T.FULL, T.INNER, T.CROSS, T.NATURAL}
_CLAUSE_BOUNDARIES = {
    T.SEMICOLON,
    T.R_PAREN,
    T.COMMA,
    T.FROM,
    T.JOIN,
    T.WHERE,
    T.HAVING,
    T.GROUP_BY,
    T.ORDER_BY,
    T.LIMIT,
    T.RETURNING,
    T.UNION,
    T.EXCEPT,
    T.INTERSECT,
    T.QUALIFY,
    T.FETCH,
    T.INTO,
}


def _statement_ranges(tokens, sql, first_line):
    # Compound keywords can span newlines that SQLGlot misses in its line counter.
    line_starts = [0, *(i + 1 for i, char in enumerate(sql) if char == "\n")]

    def source_line(offset):
        return first_line + bisect_right(line_starts, offset) - 1

    ranges = []
    start = None
    previous = None
    depth = 0
    expect_distinct_on_paren = False
    distinct_on_depths = []
    between_depths = []
    after_distinct_on = False
    for i, token in enumerate(tokens):
        kind = token.token_type
        if after_distinct_on:
            after_distinct_on = False
            if kind == T.COMMA:
                return ()
        if expect_distinct_on_paren:
            expect_distinct_on_paren = False
            if kind == T.L_PAREN:
                distinct_on_depths.append(depth)
        # SQLGlot discards some empty slots and dangling ON clauses in the AST.
        if previous in _NEEDS_VALUE and kind in _CLAUSE_BOUNDARIES:
            return ()
        if kind == T.COMMA and previous in (T.SELECT, T.ALL, T.DISTINCT, T.L_PAREN, T.VALUES):
            return ()
        if previous == T.ON and kind in _JOIN_MODIFIERS and i + 1 < len(tokens):
            if tokens[i + 1].token_type in (T.OUTER, T.JOIN):
                return ()
        if previous == T.DISTINCT and kind == T.ON:
            expect_distinct_on_paren = True
        if kind == T.BETWEEN:
            between_depths.append(depth)
        elif kind == T.AND and between_depths and between_depths[-1] == depth:
            between_depths.pop()
        elif kind in _CLAUSE_BOUNDARIES and between_depths and between_depths[-1] == depth:
            return ()
        if kind == T.L_PAREN:
            depth += 1
        elif kind == T.R_PAREN:
            depth = max(0, depth - 1)
            if distinct_on_depths and distinct_on_depths[-1] == depth:
                distinct_on_depths.pop()
                after_distinct_on = True
        if kind == T.SEMICOLON:
            if start is not None:
                ranges.append((start, source_line(token.end)))
                start = None
        elif start is None:
            start = source_line(token.start)
        previous = kind
    if previous in _NEEDS_VALUE or between_depths:
        return ()
    if start is not None:
        ranges.append((start, source_line(tokens[-1].end)))
    return tuple(ranges)


def _incomplete(node):
    if isinstance(node, (exp.Anonymous, exp.Placeholder, exp.Command)) or node.key == "raw":
        return True
    if isinstance(node, exp.Update):
        return not node.expressions or any(
            not isinstance(item, exp.EQ) or item.this is None or item.expression is None
            for item in node.expressions
        )
    if isinstance(node, exp.In):
        return node.this is None or (not node.expressions and node.args.get("query") is None)
    if isinstance(node, exp.Between):
        return any(node.args.get(key) is None for key in ("this", "low", "high"))
    if isinstance(node, (exp.Like, exp.Is)):
        return node.this is None or node.expression is None
    if isinstance(node, (exp.Select, exp.Group, exp.Order, exp.Values)):
        return not node.expressions or any(item is None for item in node.expressions)
    if isinstance(node, exp.Tuple) and not isinstance(node.parent, (exp.Group, exp.GroupingSets)):
        return not node.expressions
    if isinstance(node, (exp.Where, exp.Having)):
        return node.this is None
    if isinstance(node, exp.Join):
        return (
            node.this is None
            or ("on" in node.args and node.args["on"] is None)
            or ("using" in node.args and not node.args["using"])
        )
    if isinstance(node, exp.Insert):
        return node.expression is None and not node.args.get("default")
    return False


def _parse_sql(sql, tag, first_line):
    dialect = Dialect.get_or_raise("" if tag == "sql" else tag)
    # SQLGlot 30 catches strict path errors and logs the literal. Let the underlying
    # parser raise instead, only on the fresh instance returned for this tag.
    # We only inspect syntax. Skip array index conversion and its INFO diagnostic.
    dialect.INDEX_OFFSET = 0
    dialect.STRICT_JSON_PATH_SYNTAX = True

    def strict_path(path):
        if not isinstance(path, exp.Literal):
            return path
        return parse_json_path(f"[{path.name}]" if path.is_number else path.name, dialect)

    dialect.to_json_path = strict_path
    tokens = dialect.tokenize(sql)
    ranges = _statement_ranges(tokens, sql, first_line)
    if not ranges:
        return None
    parser = dialect.parser(error_level=ErrorLevel.IMMEDIATE, max_nodes=_MAX_NODES)
    # SQLGlot otherwise logs the source before returning a Command. Only this
    # parser instance is private to this scan; never change global log settings.
    parser._warn_unsupported = lambda: None

    def strict_between(this):
        if isinstance(this, (exp.Is, exp.NullSafeEQ, exp.NullSafeNEQ)):
            this = exp.Paren(this=this)
        symmetric = None
        if parser._match_text_seq("SYMMETRIC"):
            symmetric = True
        elif parser._match_text_seq("ASYMMETRIC"):
            symmetric = False
        low = parser._parse_bitwise()
        if not parser._match(T.AND):
            parser.raise_error("Expected AND in BETWEEN")
        high = parser._parse_bitwise()
        return parser.expression(exp.Between(this=this, low=low, high=high, symmetric=symmetric))

    parser._parse_between = strict_between
    parsed = parser.parse(tokens, sql)
    roots = [node for node in parsed if node is not None and not isinstance(node, exp.Semicolon)]
    if len(roots) != len(ranges):
        return None
    identifiers = set()
    count = 0
    expressions = 0
    for root in roots:
        # Bare words and pairs of words also parse as columns and aliases.
        if not isinstance(root, (exp.Query, exp.DML, exp.DDL)):
            return None
        for node in root.walk():
            count += 1
            if count > _MAX_NODES or node.depth > _MAX_DEPTH or _incomplete(node):
                return None
            if isinstance(node, exp.Select):
                expressions += len(node.expressions)
            elif isinstance(node, exp.Predicate):
                expressions += 1
            if isinstance(node, exp.Identifier):
                identifiers.add(node.name)
    dense = len(roots) > 1 or expressions > 1
    return ranges, tuple(sorted(identifiers)), _DENSE_FACTOR if dense else 1.0


def _sql_block(rows, begin, end, tag, headings):
    if tag not in _SQL_TAGS or end <= begin + 1:
        return None
    parts = []
    remaining = _MAX_SQL_BYTES
    for i in range(begin + 1, end):
        text = rows[i].text
        if len(text) > remaining:
            return None
        remaining -= len(text.encode()) + bool(parts)
        if remaining < 0:
            return None
        parts.append(text)
    first = rows[begin + 1].line_no
    try:
        result = _parse_sql("\n".join(parts), tag, first)
    except Exception:
        # Any dialect/tokenizer failure invalidates only this optional hint.
        return None
    if result is None:
        return None
    ranges, identifiers, density = result
    last = rows[end - 1].line_no
    if any(not first <= start <= finish <= last for start, finish in ranges):
        return None
    return SqlBlockRegion(
        rows[begin].line_no,
        rows[end].line_no,
        first,
        last,
        tag,
        ranges,
        identifiers,
        headings,
        density,
    )


def _field(record, key):
    return record[key] if isinstance(record, Mapping) else getattr(record, key)


def _frontmatter_end(rows):
    if not rows or rows[0].line_no != 1 or rows[0].text.rstrip() != "---":
        return 0
    return next((r.line_no for r in rows[1:258] if r.text.rstrip() in {"---", "..."}), 0)


def _frontmatter_mapping(rows, end):
    if not end:
        return None
    body = [row.text for row in rows[1 : end - 1]]
    if sum(map(len, body)) > 32768:
        return None
    try:
        root = yaml.compose("\n".join(body), Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError, ValueError, OverflowError):
        return None
    return root if isinstance(root, yaml.MappingNode) else None


def _yaml_paths(rows, end, root):
    """Index plain block mapping parents once, without expanding aliases or scalar text."""
    if root is None:
        return ()
    paths = [()] * end

    def visit(node, path, parent_column):
        if node.flow_style:
            return
        if isinstance(node, yaml.SequenceNode):
            for item in node.value:
                number = item.start_mark.line + 2
                if path[-1] < number < end:
                    marker = re.match(r"^( +)-(?:$|\s)", rows[number - 1].text)
                    if marker and len(marker[1]) > parent_column:
                        paths[number] = path
            return
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode):
                continue
            number = key.start_mark.line + 2
            column = key.start_mark.column
            if not 2 <= number < end or column <= parent_column or (path and number <= path[-1]):
                continue
            # Nested identity fields remain ambiguous under the document subject contract.
            if path and key.value.casefold() not in {"title", "name"}:
                paths[number] = path
            if (
                isinstance(value, yaml.MappingNode | yaml.SequenceNode)
                and value.start_mark.line > key.start_mark.line
                and is_yaml_parent_line(rows[number - 1].text)
            ):
                visit(value, (*path, number), column)

    visit(root, (), -1)
    return tuple(paths)


def _leading_metadata(rows, end):
    """Only a leading run of key/value lines, optionally following a single H1."""
    if not end:
        return ()
    numbers = []
    for row in rows[end : end + 256]:
        if not row.text.strip():
            if numbers:
                break
            continue
        if not numbers and (heading := _MD_HEADING_RE.match(row.text)) and heading[1] == "#":
            continue
        if not re.match(r"^[\w-]+(?:：|:(?:\s|$))", row.text):
            break
        numbers.append(row.line_no)
    return tuple(numbers)


def _subject_hints(rows, end, h1_lines, root):
    """Accept only agreeing, single-line identities from a bounded YAML mapping and leading H1."""
    if root is None or len(h1_lines) > 1:
        return ()
    hints = []
    seen = set()
    for key, value in root.value:
        if not isinstance(key, yaml.ScalarNode) or key.value == "<<":
            return ()
        field = key.value.casefold()
        if field not in {"title", "name"}:
            continue
        if (
            field in seen
            or key.start_mark.column != 0
            or not isinstance(value, yaml.ScalarNode)
            or value.tag != "tag:yaml.org,2002:str"
            or key.start_mark.line != value.start_mark.line
            or value.start_mark.line != value.end_mark.line
        ):
            return ()
        seen.add(field)
        hints.append((key.start_mark.line + 2, field, value.value.strip()))
    if h1_lines:
        number = h1_lines[0]
        heading = _MD_HEADING_RE.match(rows[number - 1].text)[2]
        if len(heading) > 512:
            return ()
        h1_value = re.sub(r"\s+#+$", "", heading).strip()
        if not h1_value:
            return ()
        # Any body H1 conflicting with frontmatter title/name must fail closed.
        if hints and any(value != h1_value for _, _, value in hints):
            return ()
        if not any(rows[i].text.strip() for i in range(end, number - 1)):
            hints.append((number, "h1", h1_value))
    if len({value for _, _, value in hints}) != 1:
        return ()
    subject = hints[0][2]
    if (
        not subject
        or not subject.isprintable()
        or len(subject.encode()) > 512
        or not safe_context_line(subject)
    ):
        return ()
    return tuple(hints)


def build_structural_index(
    lines: Sequence[Mapping | ParsedLine],
    sections: Sequence[Mapping | ParsedSection],
    file_format: str,
) -> StructuralIndex:
    """Build document-local hints from contiguous normalized source lines."""
    if file_format != "markdown":
        return StructuralIndex()
    rows = [
        ParsedLine(row["line_no"], row["text"], row["section_id"])
        if isinstance(row, Mapping)
        else row
        for row in lines
    ]
    if any(right.line_no != left.line_no + 1 for left, right in pairwise(rows)):
        return StructuralIndex()
    levels = {}
    for s in sections:
        try:
            start = _field(s, "start_line")
            level = _field(s, "level")
        except (KeyError, AttributeError, TypeError):
            continue
        if isinstance(start, int) and isinstance(level, int):
            levels[start] = level
    path: list[tuple[int, int]] = []
    heading_starts: list[tuple[int, tuple[int, ...]]] = []
    tables = []
    blocks = []
    frontmatter_end = _frontmatter_end(rows)
    h1_lines = []
    # Isolate Markdown comment/fence/heading state from YAML frontmatter lines.
    pos = frontmatter_end
    in_comment = False
    while pos < len(rows):
        row = rows[pos]
        if in_comment or _BLOCK_COMMENT_OPEN_RE.match(row.text):
            in_comment = "-->" not in row.text
            pos += 1
            continue
        if _INDENTED_CODE.match(row.text):
            pos += 1
            continue
        if match := _STRUCTURAL_FENCE_OPEN_RE.match(row.text):
            begin = pos
            marker = match[1]
            pos += 1
            while pos < len(rows):
                if _closes_structural_fence(rows[pos].text, marker):
                    info = match[2].strip()
                    tag = info.split(maxsplit=1)[0].lower() if info else ""
                    block = _sql_block(rows, begin, pos, tag, tuple(n for _, n in path))
                    if block:
                        blocks.append(block)
                    break
                pos += 1
            pos += 1
            continue
        if heading := _MD_HEADING_RE.match(row.text):
            if frontmatter_end and row.line_no > frontmatter_end and heading[1] == "#":
                h1_lines.append(row.line_no)
            # The parser also creates synthetic sections without a Markdown heading.
            if level := levels.get(row.line_no):
                while path and path[-1][0] >= level:
                    path.pop()
                path.append((level, row.line_no))
                heading_starts.append((row.line_no, tuple(n for _, n in path)))
        elif "|" in row.text and pos + 1 < len(rows):
            table, pos = _table(rows, pos, tuple(n for _, n in path))
            if table:
                tables.append(table)
            continue
        pos += 1
    root = _frontmatter_mapping(rows, frontmatter_end)
    return StructuralIndex(
        tuple(tables),
        tuple(blocks),
        tuple(heading_starts),
        frontmatter_end,
        _subject_hints(rows, frontmatter_end, h1_lines, root),
        _yaml_paths(rows, frontmatter_end, root),
        _leading_metadata(rows, frontmatter_end),
    )
