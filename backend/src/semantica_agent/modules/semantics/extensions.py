"""Business-only rules, logical filters and explicitly selected grouping roles."""

import re
import unicodedata
from typing import NamedTuple

from sqlglot.dialects.doris import Doris

from semantica_agent.semantic_audit.public_text import (
    _QUOTED_SUBTRACTION,
    _normalize_subtraction,
    contains_sql_clause_or_operator,
    mask_metadata_title_dashes,
)

_RULE_CODE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Z]{2,}(?:-[A-Z0-9]{2,})+-\d{2,}|(?:UTF|ISO)-\d+)(?![A-Za-z0-9_])",
    re.ASCII,
)

# An embedded hyphen between words is punctuation, unlike a standalone subtraction
# or a SQL alias expression such as `gross-net AS margin`.
_PROSE_HYPHEN = re.compile(r"\b[a-z]{2,}-[a-z]{2,}\b(?!\s+as\s+\S)", re.I)
_MD_BULLET = re.compile(r"(?m)^[ \t]*[-*+][ \t]+")
_RULE_SQL = re.compile(
    r"[a-zA-Z_]\w*\.[a-zA-Z_]\w*|[=<>]|\$\{|`[^`\n]+`"
    r"|\bselect\b[^\r\n]*\bfrom\b|\b(?:group|order)\s+by\b|\bcase\s+when\b",
    re.I,
)
# Leave the right operand available for the next operator in a chain.
_RULE_BINARY = re.compile(r"(\b\w+|\))(\s*[-−+*/×÷^]\s*)(?=(\w+|\())")
_SQL_ALIAS = re.compile(r"[ \t]+as[ \t]+[^\s,;|()]+", re.I)
# Require a compact pair of structural labels (no calculation/formula phrasing).
_PROSE_SLASH_HEADING = re.compile(
    r"#{1,6}[ \t]+[\u3400-\u9fff]{1,6}[A-Za-z]?/[\u3400-\u9fff]{1,6}[A-Za-z]?"
    r"(?:维度|分组|分类|类别|标题|说明){1,2}[：:]?"
)
_PROSE_SLASH_TITLE = re.compile(
    r"[\u3400-\u9fff]{1,6}[A-Za-z]?/[\u3400-\u9fff]{1,6}[A-Za-z]?"
    r"(?:维度|分组|分类|类别|标题)(?:说明)?[：:]?"
)

_CALC_HINT = re.compile(r"(?:计算|公式|除以|比值|比率|相除)")
_MEASURE_SUFFIX = re.compile(r"(?:[值额数率量]|分子|分母)$")
_LABEL = r"[\u3400-\u9fff]{1,8}[A-Za-z]?"
_TAXONOMY_PREFIX = re.compile(r"^(?:维度|度量|分类|类别|类型|字段|属性|分组|标志|指标)-")
_FLAG_PAIR = re.compile(r"[\u3400-\u9fff]*(?:Y/N|T/F|是/否)[\u3400-\u9fff]*")
_LABEL_ITEM = re.compile(rf"{_LABEL}[\u3400-\u9fff]{{0,4}}|[A-Z]{{2,6}}")
_PROSE_SLASH_CONTEXT = re.compile(
    rf"(?:按|根据|仅按)?(?P<left>{_LABEL})/(?P<right>{_LABEL})"
    r"(?:范围(?:统计|内)?|条件|类字段(?:说明)?|字段说明|类别说明)[。,:;，；]?"
)
_SQL_LABELS = frozenset(
    token
    for key in (Doris.Tokenizer.KEYWORDS.keys() | Doris.Parser.FUNCTIONS.keys())
    for token in re.findall(r"[A-Za-z_]+", key.upper())
)


class _SlashContext(NamedTuple):
    segment: str
    structured: bool
    category_header: bool


def _segment_for_match(text: str, pos: int) -> _SlashContext:
    """Isolate the enclosing slash clause along with table/scope/header context."""
    line_start = text.rfind("\n", 0, pos) + 1
    line_end = text.find("\n", pos)
    line = text[line_start : len(text) if line_end == -1 else line_end].strip()
    if _CALC_HINT.search(line):
        return _SlashContext(line, False, False)
    is_table_row = line.startswith("|") and line.endswith("|") and line.count("|") >= 2
    is_scope_chain = " · " in line
    start = line_start
    end = len(text) if line_end == -1 else line_end
    separators = [*"。；，;,:："]
    if is_table_row:
        separators.append("|")
    if is_scope_chain:
        separators.append(" · ")
    for sep in separators:
        idx = text.rfind(sep, start, pos)
        if idx != -1:
            start = idx + len(sep)
        idx = text.find(sep, pos, end)
        if idx != -1:
            end = idx
    items = text[start:end]
    before = items.rfind("、", 0, pos - start) + 1
    segment = items[before:].partition("、")[0].strip()
    is_category_header = (
        start == line_start
        and end < len(text)
        and text[end] in ":："
        and _TAXONOMY_PREFIX.match(segment) is not None
    )
    return _SlashContext(segment, is_table_row or is_scope_chain, is_category_header)


def _is_prose_slash_label(ctx: _SlashContext) -> bool:
    segment, structured, category_header = ctx
    if _CALC_HINT.search(segment):
        return False
    compact = re.sub(r"[ \t]*/[ \t]*", "/", segment)
    if _PROSE_SLASH_HEADING.fullmatch(compact) or _PROSE_SLASH_TITLE.fullmatch(compact):
        return True
    if prose_ctx := _PROSE_SLASH_CONTEXT.fullmatch(compact):
        return not (
            _MEASURE_SUFFIX.search(prose_ctx["left"]) or _MEASURE_SUFFIX.search(prose_ctx["right"])
        )
    if _FLAG_PAIR.fullmatch(compact):
        return True
    # Only strip an explicit structural taxonomy prefix on a verified header or structured cell.
    if structured or category_header:
        labels, prefixed = _TAXONOMY_PREFIX.subn("", compact)
    else:
        labels, prefixed = compact, 0
    parts = labels.split("/")
    if len(parts) not in (2, 3) or any(
        not _LABEL_ITEM.fullmatch(word) or word.upper() in _SQL_LABELS for word in parts
    ):
        return False
    if len(parts) == 3:
        # Three-way slash enumerations require unspaced text and explicit structural/label framing.
        if compact != segment or any(_MEASURE_SUFFIX.search(word) for word in parts[:2]):
            return False
        if _MEASURE_SUFFIX.search(parts[2]):
            return bool(
                structured
                and all(not word.isascii() for word in parts)
                and parts[2].endswith("数")
                and len(parts[2]) >= 2
                and parts[0][-1] == parts[1][-1] == parts[2][-2]
            )
        return all(not word.isascii() for word in parts) and (
            structured
            or category_header
            or all(word.endswith("类") for word in parts)
            or all(word.startswith(("分类", "类别", "类型")) for word in parts)
        )
    left, right = parts
    if _MEASURE_SUFFIX.search(right):
        return False
    if _MEASURE_SUFFIX.search(left):
        return bool(
            (structured or category_header)
            and prefixed
            and compact == segment
            and not right.isascii()
        )
    if prefixed and compact == segment and not (left.isascii() and right.isascii()):
        return True
    has_label_hint = bool(
        re.search(r"类别|分类|类型|维度|分组|字段|说明|标识|属性|标题|编码|名称", compact)
        or left.endswith("类")
        or right.endswith("类")
    )
    return (
        (left.startswith(("分类", "类别", "类型")) and right.startswith(left[:2]))
        or (left.endswith("类") and right.endswith("类"))
        or (compact == segment and not (left.isascii() or right.isascii()) and has_label_hint)
        or (left.isascii() != right.isascii() and (structured or prefixed or has_label_hint))
        or (structured and (len(left) == len(right) == 1 or has_label_hint))
    )


def _is_arithmetic(match: re.Match) -> bool:
    left, operator, right = match.groups()
    operator = operator.strip()
    if operator == "-" and match[2] != operator:
        return True
    if operator not in ("-", "/") or not (left.isalpha() and right.isalpha()):
        return True
    if _SQL_ALIAS.match(match.string, match.end(3)):
        return True
    if operator == "/":
        return not _is_prose_slash_label(_segment_for_match(match.string, match.start()))
    return (left.isascii() and right.isascii()) or bool(
        _MEASURE_SUFFIX.search(left)
        and _MEASURE_SUFFIX.search(right)
        and not match.string.startswith(("/", ":"), match.end(3))
    )


# Mask calendar literals before matching Unicode arithmetic in business prose.
_CALENDAR_DATE = re.compile(r"(?<!\d)\d{4}([/-])(?:0?[1-9]|1[0-2])\1(?:0?[1-9]|[12]\d|3[01])(?!\d)")


def mask_title_separators(text: str) -> str:
    return mask_metadata_title_dashes(text)


def rule_has_expression(value: str) -> bool:
    text = _normalize_subtraction(unicodedata.normalize("NFKC", mask_title_separators(value)))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if contains_sql_clause_or_operator(text) or (
        "'" in text and "-" in text and _QUOTED_SUBTRACTION.search(text)
    ):
        return True
    if "(" in text and any(
        name.upper() in Doris.Parser.FUNCTIONS
        for name in re.findall(r"([A-Za-z_][A-Za-z_0-9]*)\s*\(", text)
    ):
        return True
    text = _MD_BULLET.sub(" ", text)
    text = _CALENDAR_DATE.sub(" ", _RULE_CODE.sub("CODE", text))
    if len(text.split()) > 1:
        text = _PROSE_HYPHEN.sub("WORD", text)
    return bool(_RULE_SQL.search(text)) or any(map(_is_arithmetic, _RULE_BINARY.finditer(text)))


class DimensionPaths:
    """Resolve local bindings first, then one directed default hop, before proof filtering."""

    def __init__(self, bindings, joins):
        self.local = {}
        self.edges = {}
        for binding in bindings:
            if not all(isinstance(binding.get(k), str) for k in ("dataset", "concept_ref")):
                continue
            key = (binding["dataset"], binding["concept_ref"])
            if "deprecated" in binding:
                continue
            alias = str(binding.get("role_alias", "default"))
            self.local.setdefault(key, []).append((alias, (binding["ref"],)))
        for join in joins:
            if (
                join.get("is_default_join") is True
                and "deprecated" not in join
                and all(isinstance(join.get(k), str) for k in ("from", "to"))
            ):
                self.edges.setdefault(join["from"], []).append((join["ref"], join["to"]))

    def choices(self, dataset, dimension, role):
        if not isinstance(dataset, str):
            return []
        paths = self.local.get((dataset, dimension)) or [
            (alias, (edge, *refs))
            for edge, target in self.edges.get(dataset, ())
            for alias, refs in self.local.get((target, dimension), ())
        ]
        return [(alias, refs) for alias, refs in paths if role is None or alias == role]
