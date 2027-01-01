"""Business-only rules, logical filters and explicitly selected grouping roles."""

import re
import unicodedata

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
    r"[a-zA-Z_]\w*\.[a-zA-Z_]\w*|[=<>]"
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
_MEASURE_SUFFIX = re.compile(r"[值额数率量]$")
_LABEL = r"[\u3400-\u9fff]{1,8}[A-Za-z]?"
_LABEL_PAIR = re.compile(rf"({_LABEL}|[A-Z]{{2,6}})\s*/\s*({_LABEL}|[A-Z]{{2,6}})")
_PROSE_SLASH_CONTEXT = re.compile(
    rf"(?:按|根据|仅按)?(?P<left>{_LABEL})/(?P<right>{_LABEL})"
    r"(?:范围(?:统计|内)?|条件|类字段(?:说明)?|字段说明|类别说明)[。,:;，；]?"
)
_SQL_LABELS = frozenset(
    token
    for key in (Doris.Tokenizer.KEYWORDS.keys() | Doris.Parser.FUNCTIONS.keys())
    for token in re.findall(r"[A-Za-z_]+", key.upper())
)


def _segment_for_match(text: str, pos: int) -> tuple[str, bool]:
    """Return the enclosing structured segment and whether it is a table cell or scope label."""
    line_start = text.rfind("\n", 0, pos) + 1
    line_end = text.find("\n", pos)
    line = text[line_start : len(text) if line_end == -1 else line_end].strip()
    if _CALC_HINT.search(line):
        return line, False
    is_table_row = line.startswith("|") and line.endswith("|") and line.count("|") >= 2
    is_scope_chain = " · " in line
    if not (is_table_row or is_scope_chain):
        # Check each slash in its own clause. Keep calculation framing visible
        # even when separated from the operands by punctuation.
        start = max(text.rfind(sep, line_start, pos) for sep in "。；，;,:：") + 1
        end = len(text) if line_end == -1 else line_end
        return re.split(r"[。；，;,:：]", text[max(start, line_start) : end], maxsplit=1)[
            0
        ].strip(), False
    start = line_start
    for sep in (("|",) if is_table_row else ()) + ((" · ",) if is_scope_chain else ()):
        idx = text.rfind(sep, line_start, pos)
        if idx != -1:
            start = max(start, idx + len(sep))
    end = len(text) if line_end == -1 else line_end
    for sep in (("|",) if is_table_row else ()) + ((" · ",) if is_scope_chain else ()):
        idx = text.find(sep, pos, end)
        if idx != -1:
            end = min(end, idx)
    return text[start:end].strip(), True


def _is_prose_slash_label(segment: str, structured: bool) -> bool:
    if _CALC_HINT.search(segment):
        return False
    compact = re.sub(r"[ \t]*/[ \t]*", "/", segment)
    if _PROSE_SLASH_HEADING.fullmatch(compact) or _PROSE_SLASH_TITLE.fullmatch(compact):
        return True
    if ctx := _PROSE_SLASH_CONTEXT.fullmatch(compact):
        return not (
            _MEASURE_SUFFIX.search(ctx["left"]) or _MEASURE_SUFFIX.search(ctx["right"])
        )
    # Flattened labels need structural evidence even without table delimiters.
    if structured:
        compact = re.sub(rf"^{_LABEL}-", "", compact)
    pair = _LABEL_PAIR.fullmatch(compact)
    if not pair or any(word.upper() in _SQL_LABELS for word in pair.groups()):
        return False
    left, right = pair.groups()
    if _MEASURE_SUFFIX.search(left) or _MEASURE_SUFFIX.search(right):
        return False
    has_label_hint = bool(
        re.search(r"类别|分类|类型|维度|分组|字段|说明|标识|属性|标题", compact)
        or left.endswith("类")
        or right.endswith("类")
    )
    return (
        (left.startswith(("分类", "类别", "类型")) and right.startswith(left[:2]))
        or (left.isascii() != right.isascii() and (structured or has_label_hint))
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
    text = match.string
    segment, structured_context = _segment_for_match(text, match.start())
    if not (left.isascii() and right.isascii()):
        if operator == "/":
            return not _is_prose_slash_label(segment, structured_context)
        return False
    return not (
        structured_context and (left, operator, right) in {("Y", "/", "N"), ("T", "/", "F")}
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
