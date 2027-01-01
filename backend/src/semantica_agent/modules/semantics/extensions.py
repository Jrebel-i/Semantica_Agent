"""Business-only rules, logical filters and explicitly selected grouping roles."""

import re
import unicodedata
from datetime import date

from semantica_agent.semantic_audit.public_text import contains_sql_clause_or_operator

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


def _is_arithmetic(match: re.Match) -> bool:
    left, operator, right = match.groups()
    if operator not in ("-", "/") or not (left.isalpha() and right.isalpha()):
        return True
    if _SQL_ALIAS.match(match.string, match.end(3)):
        return True
    text = match.string
    structured_context = "|" in text or " · " in text
    if not (left.isascii() and right.isascii()):
        if operator == "/" and not structured_context:
            return True
        return False
    return not (
        structured_context and (left, operator, right) in {("Y", "/", "N"), ("T", "/", "F")}
    )


# Mask calendar literals before matching Unicode arithmetic in business prose.
_CALENDAR_DATE = re.compile(r"(?<!\d)\d{4}([/-])(?:0?[1-9]|1[0-2])\1(?:0?[1-9]|[12]\d|3[01])(?!\d)")


_TITLE_SQL = re.compile(
    r"\b(?:AS|SELECT|FROM|WHERE|JOIN|ON|GROUP|ORDER|BY|HAVING|LIMIT|UNION|CASE|WHEN|THEN|"
    r"ELSE|END|AND|OR|NOT|IS|IN|NULL|DISTINCT|OVER|BETWEEN|LIKE)\b",
    re.I | re.ASCII,
)


def mask_title_separators(text: str) -> str:
    """Ignore title separators only in a dated, counted, bordered metadata row."""
    if " - " not in text:
        return text

    def mask(match: re.Match) -> str:
        row = match[0]
        cells = row.split("|")
        title = None
        dated = False
        counted = False
        for index, raw in enumerate(cells):
            cell = raw.strip()
            if cell in ("", "—", "-"):
                continue
            if cell.isdecimal():
                counted = True
                continue
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cell):
                try:
                    date.fromisoformat(cell)
                except ValueError:
                    return row
                dated = True
            elif title is None:
                title = index
            else:
                return row
        if not (dated and counted) or title is None or _TITLE_SQL.search(cells[title]):
            return row
        groups = [segment.split() for segment in cells[title].split(" - ")]
        if len(groups) < 2 or not all(groups) or not any(len(group) >= 2 for group in groups):
            return row
        if any(
            len(word) < 2 or not re.fullmatch(r"[A-Z](?:[a-z]+|[A-Z]*[0-9]*)", word)
            for group in groups
            for word in group
        ):
            return row
        cells[title] = cells[title].replace(" - ", "   ")
        return "|".join(cells)

    return re.sub(r"^[ \t]*\|[^\r\n]*\|[ \t]*(?=\r?$)", mask, text, flags=re.M)


def rule_has_expression(value: str) -> bool:
    text = unicodedata.normalize("NFKC", value).replace("\r\n", "\n").replace("\r", "\n")
    if contains_sql_clause_or_operator(text):
        return True
    text = mask_title_separators(text)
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
