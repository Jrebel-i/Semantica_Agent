"""Business-only rules, logical filters and explicitly selected grouping roles."""

import re
import unicodedata

from semantica_agent.semantic_audit.public_text import contains_sql_clause_or_operator

_RULE_CODE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Z]{2,}(?:-[A-Z0-9]{2,})+-\d{2,}|(?:UTF|ISO)-\d+)(?![A-Za-z0-9_])",
    re.ASCII,
)

# An embedded hyphen between words is punctuation, unlike a standalone subtraction
# or a SQL alias expression such as `gross-net AS margin`.
_PROSE_HYPHEN = re.compile(r"\b[a-z]{2,}-[a-z]{2,}\b(?!\s+as\s+[a-z_]\w*\b)", re.I)
_RULE_SQL = re.compile(
    r"[a-zA-Z_]\w*\.[a-zA-Z_]\w*|[=<>]|[\w)]\s*[-−+*/×÷^]\s*[\w(]",
    re.I,
)


# Mask calendar literals before matching Unicode arithmetic in business prose.
_CALENDAR_DATE = re.compile(r"(?<!\d)\d{4}([/-])(?:0?[1-9]|1[0-2])\1(?:0?[1-9]|[12]\d|3[01])(?!\d)")


def rule_has_expression(value: str) -> bool:
    text = unicodedata.normalize("NFKC", value)
    if contains_sql_clause_or_operator(text):
        return True
    text = _CALENDAR_DATE.sub(" ", _RULE_CODE.sub("CODE", text))
    if len(text.split()) > 1:
        text = _PROSE_HYPHEN.sub("WORD", text)
    return bool(_RULE_SQL.search(text))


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
