"""Extract physical declarations and prepare native SQL variant candidates in memory."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Literal

import sqlglot
from sqlglot import exp

from semantica_agent.modules.documents.statements import (
    _EXPLORATORY_FILTER_HEADERS,
    _normalize_exploratory_cell,
    exploratory_filter_table_row,
)
from semantica_agent.modules.semantics.native import Invalid, check_scalars
from semantica_agent.modules.semantics.topics import parse_topic
from semantica_agent.semantic_audit.contracts import PhysicalEvidenceItem
from semantica_agent.semantic_audit.grounding import validate_public_content

from .evidence_identity import (
    Rule,
    equivalent_formula_surfaces,
    semantic_fingerprint,
    verified_aggregate_expression,
)
from .feedback import digest
from .formula_syntax import looks_like_aggregate, split_top_level_assignment
from .sql_variant_admission import SqlVariantEvidence
from .topic_evidence import SourceSpan

if TYPE_CHECKING:
    from .native_plan import Claim

_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]*"
_BULLET = re.compile(r"^(?:[-*+][ \t]+|\d+[.)][ \t]+)")
_AGG_METHOD = r"(?:SUM|AVG|MIN|MAX|COUNT)"
_ABBREVIATED_AGGREGATE = re.compile(rf"{_AGG_METHOD}\s*\(\s*(?:\.\.\.|…)\s*\)", re.I | re.ASCII)
_SHORTHAND = re.compile(
    rf"(?:- 类型[:：][ \t]*`({_AGG_METHOD})`\n)?- 聚合[:：][ \t]*`({_AGG_METHOD})\((?:\.\.\.|…)\)`",
    re.ASCII | re.I,
)
_CONTEXT = (
    "target",
    "business_domain",
    "object",
    "applicable_scope",
    "effective_from",
    "effective_to",
)
_MEASUREMENTS = ("unit", "precision", "grain")
_EXAMPLE_NOTE = re.compile(
    r"(?:值?仅为?示例|示例|(?:时间|日期)?(?:筛选|过滤|条件)?\((?:值?仅为?示例|示例)\))"
)
_EXPLORATORY_NOTE = re.compile(r"(?:业务筛选\(不固定\)|\(不固定\)|不固定)")
_PREDICATES = {_normalize_exploratory_cell(key) for key, _ in _EXPLORATORY_FILTER_HEADERS} | {
    "过滤条件",
    "谓词",
    "predicate",
    "where",
    "where条件",
}
_NOTES = {_normalize_exploratory_cell(value) for _, value in _EXPLORATORY_FILTER_HEADERS} | {
    "备注",
    "描述",
}
_DEFAULT_SCOPE_LABEL = re.compile(
    r"(?:default\s+scope\s*(?:>=|≥)\s*\d{1,3}%(?:\s*fixed)?|"
    r"(?:业务)?默认(?:范围|筛选)\s*[（(]?(?:>=|≥)\s*\d{1,3}%(?:固定)?[）)]?)",
    re.I,
)
_CALENDAR_DATE = re.compile(r"(?<!\d)\d{4}([/-])(?:0?[1-9]|1[0-2])\1(?:0?[1-9]|[12]\d|3[01])(?!\d)")
_QPART = (
    r"(?:`[^`\r\n]{0,128}(?u:\w)[^`\r\n]{0,128}`"
    r'|"[^"\r\n]{0,128}(?u:\w)[^"\r\n]{0,128}"'
    r"|\[[^\]\r\n]{0,128}(?u:\w)[^\]\r\n]{0,128}\])"
)
_ANYPART = rf"(?:{_QPART}|{_IDENTIFIER})"
_UNARY = r"(?:[+-~][ \t]*)*"
_ARITH_LHS = rf"(?:\b{_IDENTIFIER}|{_QPART}|\d|\))"
_ARITH_RHS = rf"(?:\d+|\.\d+|\b{_IDENTIFIER}|{_QPART}|\()"
_QUALIFIED_SQL_REF = re.compile(
    rf"{_ANYPART}[ \t]*\.[ \t]*{_ANYPART}"
    rf'|{_IDENTIFIER}[`"\]]\.[ \t]*[`"\[]?{_IDENTIFIER}'
    rf'|{_IDENTIFIER}[ \t]*\.[`"\[]{_IDENTIFIER}',
    re.ASCII,
)
_MD_LINK_TARGET = re.compile(r"\]\([^)\r\n]+\)")
_SQL_STRING_LIT = re.compile(r"'(?:''|[^'])*'")
_SQL_MARKERS = re.compile(
    rf"\b(?:LIKE|ILIKE|RLIKE|REGEXP|BETWEEN|IS\s+(?:NOT\s+)?(?:NULL|TRUE|FALSE|UNKNOWN)|ISNULL|NOTNULL|CASE\s+WHEN)\b"
    rf"|\bNOT\s*(?:\(|[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]*\b)"
    rf"|\b{_IDENTIFIER}\s*\("
    rf"|{_ARITH_LHS}[ \t]*[+\-*/^&][ \t]*(?:[+-~][ \t]*{_UNARY}{_ARITH_RHS}|\.\d)"
    rf"|{_ARITH_LHS}[ \t]*(?:&|<<|>>|<=>)[ \t]*{_UNARY}{_ARITH_RHS}"
    rf"|~[ \t]*(?:{_QPART}|\b{_IDENTIFIER}|\d|\()"
    rf"|{_QPART}[ \t]*[+\-*/^&][ \t]*{_UNARY}{_ARITH_RHS}"
    rf"|{_ARITH_LHS}[ \t]*[+\-*/^&][ \t]*{_UNARY}{_QPART}"
    rf"|{_ARITH_LHS}[ \t]*%[ \t]*{_UNARY}{_ARITH_RHS}"
    rf"|{_ARITH_LHS}[ \t]+(?:DIV|MOD)[ \t]+{_UNARY}{_ARITH_RHS}",
    re.I | re.ASCII,
)
_UNICODE_SQL_OPS = str.maketrans({"≥": ">=", "≤": "<=", "≠": "!=", "×": "*", "÷": "/", "−": "-"})
_FILTER_ARITH_SQL = re.compile(
    rf"(?:\b{_IDENTIFIER}|{_QPART}|\))[ \t]*(?:[+*/%^&]|[ \t]+-[ \t]+|-[ \t]*(?:[+-]|\.\d))[ \t]*"
    rf"{_UNARY}{_ARITH_RHS}"
    rf"|{_ARITH_LHS}[ \t]*%[ \t]*{_UNARY}{_ARITH_RHS}"
    rf"|{_ARITH_LHS}[ \t]+(?:DIV|MOD)[ \t]+{_UNARY}{_ARITH_RHS}",
    re.I | re.ASCII,
)
_SQL_CLAUSE_OR_OP = re.compile(
    r"\b(?:select|from|where|join|insert|update|delete|drop|union|alter|create|collate)\b"
    r"|\b(?:sum|count|avg|min|max|agg|round|cast|coalesce)\s*\("
    r"|[a-zA-Z_]\w*\.[a-zA-Z_]\w*|[=<>]",
    re.I | re.ASCII,
)
_NON_CJK_SPAN = re.compile(
    r"(?:`(?:``|[^`\r\n])+`|'(?:\\.|''|[^'\\\r\n])*'|"
    r"[A-Za-z0-9_\"\[\]().+\-*/%^&|~!<>=,:;\s]){3,}"
)
_SPAN_SPLIT = re.compile(r"[,;:|!?]+")
_SCOPE_VERB = (
    r"(?:统计|计入|包含|包括|纳入|计算|保留|含|参与|归入|算入|列入|针对|适用|限(?!文字说明))"
)
_MANDATORY_NOTE_HINT = re.compile(
    rf"(?:必须执行|必需执行|必须|必需|必选|必填|强制|默认筛选|默认范围|固定筛选|固定条件|"
    rf"(?:不得|不能|不可|不应|不允许|不予|不会|不再|不要|不必|不宜|不准|不许|绝不|决不|不|未|勿|"
    rf"禁止|严禁|剔除|排除|过滤掉?|筛除|除去|去掉|删去|删除|摒除){_SCOPE_VERB}|"
    rf"(?:仅|只|仅仅|只能|只限|仅限(?!文字说明)|必须|必需|务必|强制){_SCOPE_VERB}|"
    rf"不得|不能|不可|不应|不允许|禁止|严禁|剔除|排除|过滤掉|筛除|仅限(?!文字说明))"
)
_ABBREV_SLASH = re.compile(r"^[A-Z]/[A-Z]$")
_SQL_STRONG_AST = (
    exp.Is,
    exp.In,
    exp.Like,
    exp.ILike,
    exp.RegexpLike,
    exp.Between,
    exp.Case,
    exp.Exists,
    exp.NullSafeEQ,
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.IntDiv,
    exp.BitwiseNot,
    exp.BitwiseLeftShift,
    exp.BitwiseRightShift,
    exp.Select,
    exp.Subquery,
    exp.Collate,
    exp.Cast,
    exp.TryCast,
    exp.Extract,
    exp.Window,
)
_SQL_LOGIC_AST = (exp.Not, exp.And, exp.Or, exp.Xor)
_SQL_BITWISE_AST = (exp.BitwiseAnd, exp.BitwiseOr, exp.BitwiseXor)
_SQL_ARITH_AST = (exp.Add, exp.Mul, exp.Mod, exp.Pow)
_FIELDS = {"字段", "字段名", "列名", "物理字段", "field", "column"}
_TABLES = {
    "表",
    "表名",
    "所属表",
    "所属表名",
    "来源表",
    "来源表名",
    "物理表",
    "物理表名",
    "table",
    "table_fqn",
}


def contains_abbreviated_aggregate(text: str) -> bool:
    return _ABBREVIATED_AGGREGATE.search(text) is not None


def contains_sql_qualified_ref(text: str, *, allow_md_links: bool = False) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    if allow_md_links:
        normalized = _MD_LINK_TARGET.sub("]()", normalized)
    normalized = _SQL_STRING_LIT.sub(" '' ", normalized)
    return bool(_QUALIFIED_SQL_REF.search(normalized))


def _has_physical_token(tree: exp.Expression) -> bool:
    return any(
        bool(col.table)
        or (isinstance(col.this, exp.Identifier) and col.this.quoted)
        or bool(re.fullmatch(_IDENTIFIER, col.name))
        for col in tree.find_all(exp.Column)
    )


def _parses_as_physical_sql(normalized: str) -> bool:
    stripped = normalized.strip()
    if not stripped or stripped.startswith("|") or stripped.count("|") > 1:
        return False
    try:
        tree = sqlglot.parse_one(stripped, read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return False
    if isinstance(tree, (exp.Identifier, exp.Literal)):
        return False
    if isinstance(tree, exp.Column):
        return bool(tree.table)
    if any(col.table for col in tree.find_all(exp.Column)):
        return True
    if any(isinstance(node, _SQL_STRONG_AST) for node in tree.walk()):
        return True
    physical = _has_physical_token(tree)
    if any(isinstance(node, _SQL_LOGIC_AST) for node in tree.walk()) and physical:
        return True
    if any(isinstance(node, _SQL_BITWISE_AST) for node in tree.walk()) and (
        physical or any(lit.is_number for lit in tree.find_all(exp.Literal))
    ):
        return True
    if any(isinstance(node, _SQL_ARITH_AST) for node in tree.walk()) and physical:
        return True
    if any(isinstance(node, exp.Div) for node in tree.walk()) and physical:
        return not _ABBREV_SLASH.fullmatch(stripped)
    if any(isinstance(node, exp.Sub) for node in tree.walk()) and physical:
        return bool(
            re.search(r"[ \t]-[ \t]", stripped)
            or any(
                isinstance(col.this, exp.Identifier) and col.this.quoted
                for col in tree.find_all(exp.Column)
            )
            or any(lit.is_number for lit in tree.find_all(exp.Literal))
        )
    return False


def _extract_inline_code_spans(text: str) -> list[str]:
    spans = []
    pos = 0
    length = len(text)
    while pos < length:
        if text[pos] != "`":
            pos += 1
            continue
        start = pos
        while pos < length and text[pos] == "`":
            pos += 1
        ticks = pos - start
        close = pos
        found = -1
        while close < length:
            if text[close] == "`":
                cstart = close
                while close < length and text[close] == "`":
                    close += 1
                if close - cstart == ticks:
                    found = cstart
                    break
            else:
                close += 1
        if found != -1:
            content = text[pos:found]
            if len(content) >= 2 and content[0] == " " and content[-1] == " " and content.strip():
                content = content[1:-1]
            spans.append(content)
            pos = found + ticks
    return spans


def _normalize_multi_backtick_spans(text: str) -> str:
    out = []
    pos = 0
    length = len(text)
    while pos < length:
        if text[pos] != "`":
            out.append(text[pos])
            pos += 1
            continue
        start = pos
        while pos < length and text[pos] == "`":
            pos += 1
        ticks = pos - start
        close = pos
        found = -1
        while close < length:
            if text[close] == "`":
                cstart = close
                while close < length and text[close] == "`":
                    close += 1
                if close - cstart == ticks:
                    found = cstart
                    break
            else:
                close += 1
        if found != -1:
            content = text[pos:found]
            if len(content) >= 2 and content[0] == " " and content[-1] == " " and content.strip():
                content = content[1:-1]
            out.append(f"`{content}`" if re.fullmatch(_IDENTIFIER, content) else content)
            pos = found + ticks
        else:
            out.append(text[start:pos])
    return "".join(out)


def _trim_unbalanced_enclosures(text: str) -> str:
    value = text.strip(" ,;:.|!?\t\r\n")
    changed = True
    while changed and value:
        changed = False
        for opener, closer in (("(", ")"), ("[", "]")):
            while value.endswith(opener) and value.count(opener) > value.count(closer):
                value = value[:-1].rstrip(" ,;:.|!?\t\r\n")
                changed = True
            while value.startswith(closer) and value.count(closer) > value.count(opener):
                value = value[1:].lstrip(" ,;:.|!?\t\r\n")
                changed = True
    return value


def _candidate_sql_fragments(normalized: str):
    seen = set()
    whole = normalized.strip()
    sources = list(_NON_CJK_SPAN.findall(normalized))
    sources.extend(_extract_inline_code_spans(normalized))
    for span in sources:
        candidates = [span]
        if any(sep in span for sep in ",;:|!?"):
            candidates.extend(_SPAN_SPLIT.split(span))
        for raw_part in candidates:
            part = _trim_unbalanced_enclosures(raw_part)
            variants = [part]
            if "`" in part:
                unwrapped = _trim_unbalanced_enclosures(_normalize_multi_backtick_spans(part))
                if unwrapped != part:
                    variants.append(unwrapped)
                stripped = _trim_unbalanced_enclosures(part.strip("`"))
                if stripped and stripped != part and "`" not in stripped:
                    variants.append(stripped)
            for item in variants:
                if len(item) >= 3 and item != whole and item not in seen:
                    seen.add(item)
                    yield item


def contains_sql_predicate_or_expression(text: str) -> bool:
    normalized = _CALENDAR_DATE.sub(
        " ", unicodedata.normalize("NFKC", text).translate(_UNICODE_SQL_OPS)
    )
    if (
        bool(_SQL_CLAUSE_OR_OP.search(normalized))
        or bool(_SQL_MARKERS.search(normalized))
        or contains_sql_qualified_ref(text)
        or _parses_as_physical_sql(normalized)
    ):
        return True
    return any(_parses_as_physical_sql(part) for part in _candidate_sql_fragments(normalized))


def contains_sql_arithmetic(text: str) -> bool:
    normalized = _CALENDAR_DATE.sub(
        " ", unicodedata.normalize("NFKC", text).translate(_UNICODE_SQL_OPS)
    )
    return bool(_FILTER_ARITH_SQL.search(normalized))


def unsafe_public_text(text: str) -> bool:
    try:
        check_scalars(text)
    except Invalid:
        return True
    if _DEFAULT_SCOPE_LABEL.fullmatch(unicodedata.normalize("NFKC", text.strip())):
        return False
    return contains_sql_predicate_or_expression(text)


def aggregate_shorthand(rule: Rule) -> str | None:
    if (
        rule.statement_type != "definition"
        or rule.formula is not None
        or rule.object != rule.target
        or rule.conditions
        or rule.exceptions
        or rule.effective_from is not None
        or rule.effective_to is not None
    ):
        return None
    match = _SHORTHAND.fullmatch(rule.assertion)
    if not match or (match[1] and match[1].upper() != match[2].upper()):
        return None
    return match[2].upper()


def _document(claim: Claim):
    origins = {
        tuple(row.anchor.get(k) for k in ("project_id", "doc_id", "version_id"))
        for row in claim.sources
    }
    if len(origins) == 1:
        origin = origins.pop()
        if all(origin):
            return origin
    return None


def _equivalent_formula_groups(claims: list[Claim]) -> list[list[Claim]]:
    groups = []
    by_document = defaultdict(list)
    for claim in claims:
        origin = _document(claim)
        rule = claim.statement
        peers = (
            by_document[origin, rule.target, split_top_level_assignment(rule.formula or "")[1]]
            if origin
            else []
        )
        for group in peers:
            if equivalent_formula_surfaces(group[0].statement, rule):
                group.append(claim)
                break
        else:
            group = [claim]
            groups.append(group)
            peers.append(group)
    for group in groups:
        group.sort(
            key=lambda c: (
                split_top_level_assignment(c.statement.assertion.strip("`"))[0]
                != c.statement.target,
                c.statement.assertion,
            )
        )
    return groups


def _matches_aggregate_shorthand(metadata: Rule, formula: Rule) -> bool:
    method = aggregate_shorthand(metadata)
    if not method or any(getattr(metadata, k) != getattr(formula, k) for k in _CONTEXT):
        return False
    if any(getattr(metadata, k) not in ("不适用", getattr(formula, k)) for k in _MEASUREMENTS):
        return False
    rhs = verified_aggregate_expression(formula)
    return bool(rhs and _aggregate_method(rhs) == method)


@lru_cache(maxsize=512)
def _aggregate_method(rhs: str) -> str | None:
    root = sqlglot.parse_one(rhs, read="doris")
    return root.sql_name() if isinstance(root, exp.AggFunc) else None


def _aggregate_metadata_owner(claim: Claim, candidates: list[Claim]) -> Claim | None:
    origin = _document(claim)
    matches = [
        c
        for c in candidates
        if origin
        and origin == _document(c)
        and _matches_aggregate_shorthand(claim.statement, c.statement)
    ]
    return matches[0] if len(matches) == 1 else None


def source_pairs(claim):
    return {(row.anchor["doc_id"], row.anchor["version_id"]) for row in claim.sources}


def _normalize_section_title(title: str) -> str:
    cleaned = re.sub(r"(?:^|[ \t])#+$", "", title.strip()).strip()
    cleaned = re.sub(r"[*_`~\\]+", "", cleaned)
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", cleaned)).rstrip(":").upper()


def _leading_indent_cols(text: str, start_col: int = 0) -> int:
    cols = start_col
    for ch in text:
        if ch == " ":
            cols += 1
        elif ch == "\t":
            cols += 4 - (cols % 4)
        else:
            break
    return cols - start_col


def _col_width(text: str, start_col: int = 0) -> int:
    cols = start_col
    for ch in text:
        if ch == "\t":
            cols += 4 - (cols % 4)
        else:
            cols += 1
    return cols - start_col


def _deduct_indent(text: str, max_cols: int, start_col: int = 0) -> tuple[int, str, int]:
    cols = 0
    col = start_col
    idx = 0
    while idx < len(text) and cols < max_cols:
        ch = text[idx]
        if ch == " ":
            cols += 1
            col += 1
            idx += 1
        elif ch == "\t":
            step = 4 - (col % 4)
            idx += 1
            if cols + step > max_cols:
                remainder = (cols + step) - max_cols
                return max_cols, (" " * remainder) + text[idx:], start_col + max_cols
            cols += step
            col += step
        else:
            break
    return cols, text[idx:], col


def _consume_blockquote(text: str, start_col: int) -> tuple[str, int] | None:
    if _leading_indent_cols(text, start_col) >= 4:
        return None
    qmatch = re.match(r"^[ ]{0,3}>", text)
    if not qmatch:
        return None
    col = start_col + _col_width(qmatch.group(0), start_col)
    rest = text[qmatch.end() :]
    if rest.startswith((" ", "\t")):
        _, rest, col = _deduct_indent(rest, 1, col)
    return rest, col


def _walk_container_stack(
    raw: str, stack: list[tuple[str, int]]
) -> tuple[list[tuple[str, int]], str, int]:
    rest = raw
    col = 0
    kept: list[tuple[str, int]] = []
    for kind, width in stack:
        if kind == "quote":
            consumed = _consume_blockquote(rest, col)
            if consumed is not None:
                rest, col = consumed
                kept.append((kind, 0))
                continue
            break
        if not rest.strip():
            kept.append((kind, width))
            continue
        if _leading_indent_cols(rest, col) >= width:
            _, rest, col = _deduct_indent(rest, width, col)
            kept.append((kind, width))
            continue
        break
    return kept, rest, col


_KNOWN_TABLE_HEADERS = _PREDICATES | _NOTES | _FIELDS | _TABLES


def _sections(text):
    sections: dict[str, list[tuple[int, str]]] = {}
    current = None
    fence = None
    fence_stack: list[tuple[str, int]] = []
    stack: list[tuple[str, int]] = []
    paragraph: list[tuple[int, str]] = []
    paragraph_stack: list[tuple[str, int]] = []
    for number, raw in enumerate(text.splitlines(), 1):
        stack, rest, col = _walk_container_stack(raw, stack)
        if fence:
            if stack[: len(fence_stack)] != fence_stack:
                fence = None
            else:
                fline = rest.strip()
                if (
                    stack == fence_stack
                    and _leading_indent_cols(rest, col) < 4
                    and re.fullmatch(rf"{fence[0]}{{{len(fence)},}}", fline)
                ):
                    fence = None
                    continue
                if current == "WHERE过滤条件" and fline:
                    sections[current].append((number, fline))
                continue
        if not rest.strip():
            paragraph.clear()
            continue
        section_rest = rest
        has_list = False
        while _leading_indent_cols(rest, col) < 4:
            if (consumed := _consume_blockquote(rest, col)) is not None:
                stack.append(("quote", 0))
                rest, col = consumed
                section_rest = rest
                continue
            if lmatch := re.match(r"^([ ]{0,3}(?:[-*+]|\d{1,9}[.)]))([ \t]+|$)", rest):
                has_list = True
                marker_text, pad_text = lmatch.group(1), lmatch.group(2)
                marker_w = _col_width(marker_text, col)
                pad_w = _col_width(pad_text, col + marker_w)
                if not pad_text or pad_w >= 5:
                    width = marker_w + 1
                    _, rest, col = _deduct_indent(rest[len(marker_text) :], 1, col + marker_w)
                else:
                    width = marker_w + pad_w
                    col += width
                    rest = rest[lmatch.end() :]
                stack.append(("list", width))
                continue
            break
        line = section_rest.strip()
        content_line = rest.strip()
        indented = _leading_indent_cols(rest, col) >= 4
        if has_list:
            paragraph.clear()
        if not indented and (opening := re.match(r"^(?:(`{3,})[^`]*|(~{3,}).*)$", content_line)):
            fence = opening[1] or opening[2]
            fence_stack = list(stack)
            paragraph.clear()
            continue
        if paragraph and not has_list and not indented and re.fullmatch(r"=+|-+", content_line):
            candidate = _normalize_section_title(" ".join(item[1] for item in paragraph))
            same_quotes = [k for k, _ in stack if k == "quote"] == [
                k for k, _ in paragraph_stack if k == "quote"
            ]
            valid_setext = same_quotes and (
                stack == paragraph_stack or candidate in _PHYSICAL_SECTIONS
            )
            if valid_setext:
                if (
                    current == "WHERE过滤条件"
                    and candidate not in _PHYSICAL_SECTIONS
                    and any(contains_sql_predicate_or_expression(item[1]) for item in paragraph)
                ):
                    paragraph.clear()
                    sections[current].append((number, line))
                    continue
                if current and current in sections:
                    para_lines = {n for n, _ in paragraph}
                    sections[current] = [
                        item for item in sections[current] if item[0] not in para_lines
                    ]
                current = candidate or None
                paragraph.clear()
                if current:
                    sections.setdefault(current, [])
                continue
            paragraph.clear()
        if stack != paragraph_stack:
            paragraph.clear()
        if not indented and (heading := re.match(r"^(#{1,6})\s*(.+)", content_line)):
            paragraph.clear()
            current = _normalize_section_title(heading[2]) or None
            if current:
                sections.setdefault(current, [])
            continue
        if "|" in content_line or indented or not content_line:
            paragraph.clear()
        else:
            paragraph_stack = list(stack)
            paragraph.append((number, content_line))
        if current and line:
            sections[current].append((number, line))
    return sections


def _unwrap_cell(cell: str) -> str:
    value = cell.strip()
    if len(value) >= 2 and value[0] == value[-1] == "`" and "`" not in value[1:-1]:
        return value[1:-1].strip()
    return value


def _cells(line):
    if "|" not in line:
        return []
    body = line.strip().removeprefix("|").removesuffix("|")
    return [_unwrap_cell(cell) for cell in body.split("|")]


def _separator(cells):
    return cells and all(re.fullmatch(r":?-+:?", cell) for cell in cells)


def _rows(lines, *, strict_headers=None):
    rows = [(number, _cells(line)) for number, line in lines]
    header = []
    previous = 0
    for i, (number, cells) in enumerate(rows):
        if previous + 1 != number or not cells:
            header = []
        previous = number
        if not cells or _separator(cells):
            continue
        if (
            i + 1 < len(rows)
            and rows[i + 1][0] == number + 1
            and _separator(rows[i + 1][1])
            and (
                (
                    any(cells)
                    and all(_normalize_exploratory_cell(c) in strict_headers for c in cells if c)
                )
                if strict_headers is not None
                else not any(
                    _normalize_exploratory_cell(cell) not in _KNOWN_TABLE_HEADERS
                    and contains_sql_predicate_or_expression(cell)
                    for cell in cells
                )
            )
        ):
            header = [_normalize_exploratory_cell(value) for value in cells]
            continue
        yield number, header, cells


def _column(header, cells, names, default):
    index = next((i for i, name in enumerate(header) if name in names), default)
    return cells[index] if index is not None and index < len(cells) else ""


def _tables(sections, expression):
    sources = []
    for _, line in sections.get("涉及表", ()):
        if _BULLET.match(line):
            value = _BULLET.sub("", line).strip().strip("`")
            sources.append(value or "-")
    for _, header, row in _rows(sections.get("涉及字段", ())):
        table = _column(header, row, _TABLES, 1 if not header else None)
        if table not in ("", "—", "-"):
            sources.append(table)
    try:
        tree = sqlglot.parse_one(expression, read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return sources
    for column in tree.find_all(exp.Column):
        if len(column.parts) >= 3 or (column.table and not sources):
            sources.append(".".join(part.name for part in column.parts[:-1]))
    return sources


def _grain(sections, fallback):
    has_explicit = "物理粒度" in sections or "粒度" in sections
    lines = sections["物理粒度"] if "物理粒度" in sections else sections.get("粒度", [])
    if has_explicit:
        if not lines:
            return [], True
        values = [line for _, line in lines if "|" not in line]
        for _, header, cells in _rows(lines):
            if len(cells) != 1 or len(header) != 1:
                return [], True
            values.append(cells[0])
    else:
        values = [fallback]
    names = []
    for line in values:
        for value in re.split(r"[,，、]", _BULLET.sub("", line.strip())):
            name = value.strip().strip("`")
            if not re.fullmatch(_IDENTIFIER, name):
                return [], has_explicit
            names.append(name)
    return list(dict.fromkeys(names)), False


@dataclass
class VariantRow:
    line: int
    cells: list[str]
    predicate: str = ""
    notes: list[str] = field(default_factory=list)
    dimension: str = ""
    filter_kind: Literal["note_only", "example", "exploratory", "required"] = "note_only"
    unrecoverable: bool = False


def _filter_row(number, header, cells):
    result = VariantRow(number, cells)
    if (
        not cells
        or _separator(cells)
        or (
            not header
            and any(cells)
            and all(_normalize_exploratory_cell(c) in _PREDICATES | _NOTES for c in cells if c)
        )
    ):
        return result
    if header:
        pred_indices = [i for i, h in enumerate(header) if h in _PREDICATES]
        pred_values = [
            cells[i] for i in pred_indices if i < len(cells) and cells[i] not in ("", "—", "-")
        ]
        if (
            len(pred_indices) > 1
            or any(
                h not in _PREDICATES | _NOTES and v not in ("", "—", "-")
                for h, v in zip(header, cells, strict=False)
            )
            or any(v not in ("", "—", "-") for v in cells[len(header) :])
        ):
            result.unrecoverable = True
            return result
        predicate = pred_values[0] if pred_values else ""
        notes = [v for h, v in zip(header, cells, strict=False) if h in _NOTES]
    else:
        if any(v not in ("", "—", "-") for v in cells[2:]):
            result.unrecoverable = True
            return result
        predicate = cells[0]
        notes = cells[1:2]
    result.notes = [note for note in notes if note not in ("", "—", "-")]
    if predicate in ("", "—", "-"):
        if any(
            not _DEFAULT_SCOPE_LABEL.fullmatch(unicodedata.normalize("NFKC", note.strip()))
            and (unsafe_public_text(note) or _MANDATORY_NOTE_HINT.search(note))
            for note in result.notes
        ):
            result.unrecoverable = True
        return result
    result.predicate = predicate
    normalized = [re.sub(r"\s+", "", unicodedata.normalize("NFKC", note)) for note in result.notes]
    approved = (
        exploratory_filter_table_row("|" + "|".join(cells) + "|", "|" + "|".join(header) + "|")
        if len(header) == len(cells) == 2
        else None
    )
    if approved:
        result.filter_kind = {
            "业务筛选(不固定)": "exploratory",
            "时间筛选(值仅示例)": "example",
        }.get(approved[1], "required")
    elif normalized and all(_EXPLORATORY_NOTE.fullmatch(note) for note in normalized):
        result.filter_kind = "exploratory"
    elif normalized and (
        all(_EXAMPLE_NOTE.fullmatch(note) for note in normalized)
        or (
            normalized == ["参考"]
            and re.fullmatch(r"[A-Za-z_]\w*\s*=\s*'<(?:date|time)>'", predicate)
        )
    ):
        result.filter_kind = "example"
    else:
        result.filter_kind = "required"
    return result


def _dimension_row(number, header, cells):
    name = _column(header, cells, _FIELDS | {"维度", "维度名", "dimension"}, 0)
    enabled = _column(header, cells, {"可拆解", "是否可拆解", "可拆解性", "是否支持", "支持"}, 1)
    method = _column(header, cells, {"方式", "拆解方式", "来源", "依据", "方法", "method"}, 2)
    if (
        name not in ("", "—", "(未检测)")
        and "✅" in enabled
        and "❌" not in enabled
        and method.upper() == "GROUP BY"
    ):
        return VariantRow(number, cells, dimension=name)


_PHYSICAL_SECTIONS = frozenset(
    {"涉及表", "涉及字段", "WHERE过滤条件", "维度可拆解性", "物理粒度", "粒度"}
)


def has_physical_context(text: str) -> bool:
    return bool(_sections(text).keys() & _PHYSICAL_SECTIONS)


def mapping_context_matches(text: str, grain: str) -> bool:
    sections = _sections(text)
    if sections.keys() & {"涉及表", "涉及字段", "WHERE过滤条件", "维度可拆解性"}:
        return False
    if "物理粒度" not in sections and "粒度" not in sections:
        return True
    columns, invalid = _grain(sections, grain)
    return not invalid and columns == [grain]


def _document_rows(sections):
    where_lines = sections.get("WHERE过滤条件", ())
    for row in _rows(where_lines, strict_headers=_PREDICATES | _NOTES):
        yield _filter_row(*row)
    for number, line in where_lines:
        if "|" in line:
            continue
        stripped = re.sub(r"^(?:>[ \t]*)+", "", line)
        cleaned = _unwrap_cell(_BULLET.sub("", stripped))
        if (
            cleaned not in ("", "—", "-", "无", "暂无", "(无)", "（无）")
            and not _DEFAULT_SCOPE_LABEL.fullmatch(unicodedata.normalize("NFKC", cleaned))
            and (
                contains_sql_predicate_or_expression(cleaned)
                or _MANDATORY_NOTE_HINT.search(cleaned)
            )
        ):
            yield VariantRow(number, [line], unrecoverable=True)
    for row in _rows(sections.get("维度可拆解性", ())):
        if dimension := _dimension_row(*row):
            yield dimension


@dataclass
class VariantCandidate:
    claim: Claim
    evidence: SqlVariantEvidence
    override: bool
    peers: list[Claim] = field(default_factory=list)
    metadata: list[Claim] = field(default_factory=list)
    corroborating: list[Claim] = field(default_factory=list)
    note_spans: dict[str, list[SourceSpan]] = field(default_factory=lambda: defaultdict(list))
    ambiguous: bool = False
    explicit_grain_invalid: bool = False
    unrecoverable_filter: bool = False

    rows: list[tuple[VariantRow, list[SourceSpan], Claim | None]] = field(default_factory=list)

    @property
    def claims(self) -> list[Claim]:
        return [self.claim, *self.peers, *self.corroborating, *self.metadata]

    def add_row(self, row, spans, peer=None):
        self.rows.append((row, spans, peer))
        if row.unrecoverable:
            self.unrecoverable_filter = True
            return
        if row.filter_kind == "example":
            return
        evidence = self.evidence
        if not self.override:
            if (
                row.predicate
                and row.filter_kind == "required"
                and row.predicate not in evidence.required_filters
            ):
                evidence.required_filters.append(row.predicate)
                evidence.filter_predicates.append(row.predicate)
            if row.dimension and row.dimension not in evidence.dimension_columns:
                evidence.dimension_columns.append(row.dimension)
            for note in row.notes:
                if note not in evidence.explanatory_notes:
                    evidence.explanatory_notes.append(note)
        for note in row.notes:
            if spans and note in evidence.explanatory_notes:
                self.note_spans[note].extend(spans)


def _candidate(claim, sections, overrides):
    rule = claim.statement
    if override := overrides.get(rule.target.casefold()):
        return VariantCandidate(claim, SqlVariantEvidence.model_validate(override), True)
    if not rule.formula:
        return None
    _, expression = split_top_level_assignment(rule.formula)
    if not looks_like_aggregate(expression):
        return None
    sources = _tables(sections, expression)
    if not sources:
        return None
    grain_columns, explicit_grain_invalid = _grain(sections, rule.grain)
    evidence = SqlVariantEvidence(
        domain=rule.business_domain,
        metric_name=rule.target,
        formula=expression,
        source_tables=sources,
        grain_columns=grain_columns,
    )
    return VariantCandidate(claim, evidence, False, explicit_grain_invalid=explicit_grain_invalid)


def _sibling_row(peer, rows):
    kind = peer.statement.statement_type
    if kind not in ("filter", "definition", "boundary"):
        return None
    text = peer.statement.assertion.strip()
    cells = _cells(text)
    if kind == "filter" and not (cells or contains_sql_predicate_or_expression(text)):
        return None
    value = text.strip("`")
    anchors = {s.start_line for s in peer.spans() if s.start_line == s.end_line}
    matches = [
        row
        for row in rows
        if bool(row.dimension) == (kind != "filter")
        and (
            row.filter_kind not in ("exploratory", "example")
            or row.line in anchors
            or row.cells == cells
        )
        and (
            row.cells == cells
            or row.predicate == value
            or (row.line in anchors and value in row.notes)
        )
    ]
    if matches:
        return next((row for row in matches if row.line in anchors), matches[0])
    if kind == "filter":
        return _filter_row(0, [], cells or [text.strip("`")])
    return _dimension_row(0, [], cells)


def variant_siblings(claims, candidates, targets, rows):
    for peer in claims:
        row = _sibling_row(peer, rows)
        if not row:
            continue
        rule = peer.statement
        named = {rule.target.casefold(), rule.object.casefold()} & targets
        owners = [
            c for c in candidates if not named or c.claim.statement.target.casefold() in named
        ]
        if len(named) > 1:
            owners = candidates if len(candidates) > 1 else []
        yield peer, row, owners


def structured_evidence(claim):
    key = semantic_fingerprint(claim.statement)
    links = [
        link
        for row in claim.sources
        for link in getattr(row, "rules", ())
        if link.get("fingerprint") == key and "physical_evidence" in link
    ]
    if not links:
        return None
    return [
        PhysicalEvidenceItem.model_validate(raw)
        for link in links
        for raw in link["physical_evidence"]
    ]


def _structured_variants(formulas):
    candidates = []
    for claim in formulas:
        rule = claim.statement
        items = structured_evidence(claim)
        if not items:
            continue
        item = items[0]
        evidence = SqlVariantEvidence(
            domain=rule.business_domain,
            metric_name=rule.target,
            formula=item.formula,
            source_tables=item.source_tables,
            grain_columns=item.grain_columns,
            dimension_columns=item.dimensions,
        )
        candidate = VariantCandidate(claim, evidence, False)
        candidate.ambiguous = any(
            other.model_dump(exclude={"candidate_id"}) != item.model_dump(exclude={"candidate_id"})
            for other in items[1:]
        )
        spans = list(claim.spans())
        for f in item.filters:
            note = f.kind == "EXPLANATORY"
            row = VariantRow(
                0,
                [f.expression],
                predicate="" if note else f.expression,
                notes=[f.expression] if note else [],
                filter_kind="note_only" if note else f.kind.lower(),
            )
            candidate.add_row(row, spans)
        candidates.append(candidate)
    return candidates


def document_variants(claims, text, lines, overrides, *, all_targets=None, excluded_spans=None):
    formulas = [c for c in claims if c.statement.statement_type == "formula"]
    if not formulas:
        return [], []
    structured = [c for c in formulas if structured_evidence(c) is not None]
    if structured:
        historical = [c for c in claims if structured_evidence(c) is None]
        prior, ambiguous = document_variants(
            historical,
            text,
            lines,
            overrides,
            all_targets=all_targets,
            excluded_spans=excluded_spans,
        )
        return [*_structured_variants(structured), *prior], ambiguous
    sections = _sections(text)
    targets = {c.statement.target.casefold() for c in formulas} | set(all_targets or ())
    groups = _equivalent_formula_groups(formulas)
    candidates = []
    for primary, *others in groups:
        if candidate := _candidate(primary, sections, overrides):
            candidate.corroborating = others
            candidates.append(candidate)
    if not candidates:
        return [], []
    primaries = [group[0] for group in groups]
    by_owner = {id(candidate.claim): candidate for candidate in candidates}
    for claim in claims:
        if not aggregate_shorthand(claim.statement):
            continue
        owner = _aggregate_metadata_owner(claim, primaries)
        if owner is None or id(owner) not in by_owner:
            continue
        candidate = by_owner[id(owner)]
        evidence = candidate.evidence
        if (
            evidence.domain == owner.statement.business_domain
            and evidence.metric_name == owner.statement.target
            and evidence.formula == verified_aggregate_expression(owner.statement)
        ):
            candidate.metadata.append(claim)
    rows = list(_document_rows(sections))
    ambiguous_peers = []
    attributed = set()
    from .synthesis_preview import is_span_excluded

    for peer, row, owners in variant_siblings(claims, candidates, targets, rows):
        attributed.add(row.line)
        if not owners:
            continue
        if len(owners) > 1:
            for owner in owners:
                owner.ambiguous = True
            ambiguous_peers.append(peer)
            continue
        owner = owners[0]
        span = lines[row.line] if row.line and row.line in lines else None
        target_key = owner.claim.statement.target.casefold()
        target_excluded = (excluded_spans or {}).get(target_key, set())
        if (
            row.filter_kind == "note_only"
            and not (row.predicate or row.dimension or row.unrecoverable)
            and (
                (span is not None and is_span_excluded(span, target_excluded))
                or any(is_span_excluded(s, target_excluded) for s in peer.spans())
            )
        ):
            continue
        owner.peers.append(peer)
        spans = [span] if span is not None else []
        owner.add_row(row, spans or list(peer.spans()), peer)
    for row in rows:
        if row.line in attributed or not (
            row.predicate or row.dimension or row.notes or row.unrecoverable
        ):
            continue
        if len(candidates) > 1:
            for candidate in candidates:
                candidate.ambiguous = True
        else:
            span = lines[row.line] if row.line in lines else None
            target_key = candidates[0].claim.statement.target.casefold()
            target_excluded = (excluded_spans or {}).get(target_key, set())
            if (
                span is not None
                and row.filter_kind == "note_only"
                and not (row.predicate or row.dimension or row.unrecoverable)
                and is_span_excluded(span, target_excluded)
            ):
                continue
            candidates[0].add_row(row, [span] if span is not None else [])
    return candidates, ambiguous_peers


def extract_sql_variant_evidence(
    claim: Claim,
    peer_claims: list[Claim],
    document_text: str | None = None,
) -> tuple[SqlVariantEvidence, list[Claim]] | None:
    pairs = source_pairs(claim)
    group = [claim, *(p for p in peer_claims if p is not claim and pairs & source_pairs(p))]
    candidates, _ = document_variants(group, document_text or "", {}, {})
    for candidate in candidates:
        if candidate.claim is claim or any(c is claim for c in candidate.corroborating):
            return candidate.evidence, candidate.peers
    return None


class VariantConflict(ValueError):
    def __init__(self, code, message, location):
        super().__init__(message)
        self.code = code
        self.location = location


def extensions(**data):
    return [dict(vendor_name="SEMANTICA", data=dict(schema_version=1, **data))]


def variant_dataset(docs, before, admitted):
    """Return a detached dataset so a failed proof never leaves a partial change."""
    table = admitted.source_table_fqn
    fields = admitted.logical_fields | admitted.partition_fields
    matches = [
        (path, model, ds)
        for path, model in docs.items()
        if path.startswith("semantic_models/")
        for ds in model["datasets"]
        if ds["source"].casefold() == table
    ]
    if len(matches) > 1:
        raise VariantConflict("DATASET_AMBIGUOUS", "多个数据集引用同一物理表", "source")
    if matches:
        path, model, original = matches[0]
        ext = original.get("nonportable_extensions")
        existing_grain = ext[0]["data"]["grain"] if ext else []
        if admitted.grain_columns and set(existing_grain) != set(admitted.grain_columns):
            raise VariantConflict("GRAIN_CONFLICT", "已有数据集粒度与证据不一致", "grain")
        dataset = dict(
            original,
            source=admitted.raw_table_fqn,
            fields=list(original["fields"]),
            metrics=list(original.get("metrics", [])),
        )
    else:
        key = digest(table)[:20]
        name = "m" + key
        path = f"semantic_models/{name}.semantic_model.yaml"
        if path in docs:
            raise VariantConflict("DATASET_AMBIGUOUS", "模型路径已被占用", "source")
        model = dict(version="0.3.0.dev0", name=name, datasets=[])
        dataset = dict(
            name="d" + key,
            source=admitted.raw_table_fqn,
            fields=[],
            metrics=[],
        )
        if admitted.grain_columns:
            dataset["nonportable_extensions"] = extensions(grain=admitted.grain_columns)
    existing = {f["name"]: f["expression"]["sql"] for f in dataset["fields"]}
    existing_physical = {sql.casefold(): name for name, sql in existing.items()}
    for physical, name in fields.items():
        exact = admitted.physical_column_casing[physical]
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", name):
            raise VariantConflict("FIELD_CONFLICT", "逻辑字段名称无效", "fields")
        if name in existing:
            if existing[name] != exact:
                raise VariantConflict(
                    "FIELD_CONFLICT", f"已有数据集缺少一致的物理列绑定 {name}", "fields"
                )
        elif exact.casefold() in existing_physical:
            raise VariantConflict(
                "FIELD_CONFLICT", f"已有数据集已将物理列绑定至其他逻辑字段 {name}", "fields"
            )
        else:
            dataset["fields"].append(dict(name=name, expression=dict(sql=exact)))
            existing[name] = exact
            existing_physical[exact.casefold()] = name
    return path, model, dataset


def supported_dimensions(assets, model, dataset, fields):
    scope = f"{model}.{dataset}"
    bindings = [a for a in assets.values() if a.kind == "binding" and a.dataset == scope]
    result = []
    for name in fields:
        choices = [a for a in bindings if f"{dataset}.{name}" in a.payload["fields"]]
        if len(choices) != 1 or len(choices[0].payload["fields"]) != 1:
            continue
        binding = choices[0].payload
        ref = binding["concept_ref"]
        concept = assets.get(ref)
        if (
            concept
            and concept.kind == "concept"
            and concept.payload["ontology"] == binding["ontology"]
            and sum(a.payload["concept_ref"] == ref for a in bindings) == 1
        ):
            result.append(ref)
    return result


def _public_text(text):
    if validate_public_content([text]):
        raise VariantConflict("UNSUPPORTED_RESTRICTIONS", "公开说明含未核实的表达式", "description")
    return " ".join(text.split())


def variant_metric(rule, admitted, dimensions, supported_notes):
    ref = admitted.metric_ref
    data = dict(ref=ref)
    if rule.unit != "不适用":
        data["unit"] = rule.unit
    if admitted.required_filters:
        data["required_filters"] = admitted.required_filters
    if dimensions:
        data["supported_dimensions"] = dimensions
    notes = "；".join(filter(None, map(_public_text, admitted.explanatory_notes)))
    topic = None
    grounded = "；".join(filter(None, map(_public_text, supported_notes)))
    if grounded:
        path = f"knowledge/{ref.split(':')[1].split('__')[0]}/t{digest(ref)[:20]}.md"
        doc = parse_topic(path, f"# {rule.target}\n\n{grounded}\n")
        topic = path, doc
        data["knowledge_refs"] = [dict(ref=doc["ref"], purpose="explanation")]
    description = " · ".join(
        filter(None, (_public_text(rule.object), _public_text(rule.applicable_scope), notes))
    )
    return dict(
        name=ref.split("__", 1)[1],
        display_name=rule.target,
        description=description or rule.target,
        expression=dict(sql=admitted.logical_formula),
        nonportable_extensions=extensions(**data),
    ), topic
