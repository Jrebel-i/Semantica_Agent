"""Project grounded Markdown links in business prose without rewriting qualifications."""

import html
import re
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from urllib.parse import unquote

from semantica_agent.modules.semantics.extensions import mask_title_separators, rule_has_expression
from semantica_agent.semantic_audit.grounding import validate_public_content
from semantica_agent.semantic_audit.public_text import unsafe_public_text


@dataclass(frozen=True)
class PublicProse:
    text: str
    removed_destinations: tuple[str, ...]


def _closing(text: str, start: int, left: str, right: str) -> int | None:
    depth = 1
    escaped = False
    for index in range(start + 1, len(text)):
        char = text[index]
        if char in "\r\n":
            return None
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == left:
            depth += 1
        elif char == right:
            depth -= 1
            if not depth:
                return index
    return None


# Fold compatibility forms and common cross-script lookalikes before token matching.
_LOOKALIKES = str.maketrans(
    {
        **dict(zip("авсԁеіјкӏмнорѕтху", "abcdeijklmhopstxy", strict=True)),
        **dict(zip("αβεικμνορτυχ", "abeikmvoptyx", strict=True)),
        "ո": "n",
    }
)
_INLINE_MARKS = str.maketrans("", "", "*`")


def _fold(text):
    normalized = unicodedata.normalize("NFKC", text).casefold().translate(_LOOKALIKES)
    return "".join(c for c in normalized if unicodedata.category(c) != "Cf")


def identifier_tokens(text):
    return set(re.findall(r"[a-z0-9_]+", _fold(text)))


def _restricted(text: str, identifiers: Collection[str]) -> bool:
    if not identifiers:
        return False
    raw = _fold(text)
    forms = {raw}
    if any(mark in raw for mark in "&*`_"):
        decoded = _fold(html.unescape(text)) if "&" in raw else raw
        visible = decoded.translate(_INLINE_MARKS)
        # Preserve literal underscores as well as the visible emphasized words.
        unwrapped = re.sub(r"[a-z0-9_]+", lambda match: match[0].strip("_"), visible)
        forms.update((decoded, visible, unwrapped))
    tokens = {token for form in forms for token in re.findall(r"[a-z0-9_]+", form)}
    for identifier in identifiers:
        if not identifier:
            continue
        name = identifier.casefold() if identifier.isascii() else _fold(identifier)
        if name in tokens:
            return True
        if not re.fullmatch(r"[a-z0-9_]+", name) and any(
            re.search(rf"(?<!\w){re.escape(name)}(?!\w)", form, re.ASCII) for form in forms
        ):
            return True
    return False


_DESTINATION = re.compile(r"(?:https?://|[./#?]|[\w~-]+[./#?])[\w~:/?#@!$&'*+,=%().-]+")


_GROUPING = re.compile(
    r"\|[ \t]*(`?)([A-Za-z_][A-Za-z0-9_]*)\1[ \t]*\|[ \t]*✅[ \t]*\|[ \t]*"
    r"GROUP[ \t]+BY[ \t]*\|([ \t]*[—-]?[ \t]*\|)?",
    re.I | re.ASCII,
)


def grouping_field(rule):
    if rule.statement_type == "definition" and (row := _GROUPING.fullmatch(rule.assertion.strip())):
        # A three-cell capability row without field-specific ownership is physical dimension
        # evidence. Field-specific assertions and explicit four-cell declarations carry prose.
        if (
            row[3] is None
            and (rule.object or "").strip().strip("`").casefold() != row[2].casefold()
        ):
            return None
        return row[2].casefold()
    return None


def project_grouping(rule, field, label):
    updates = {"assertion": f"可按{label}分组。"}
    for key in ("object", "applicable_scope", "display_label"):
        if (getattr(rule, key) or "").strip().strip("`").casefold() == field:
            updates[key] = label
    if not rule.display_label and rule.target.strip("`").casefold() == field:
        updates["display_label"] = label
    return rule.model_copy(update=updates)


def _technical_position(path):
    """Only schema-defined scalar bindings and references may contain physical names."""
    if not path:
        return False
    if path in (("name",), ("version",), ("ref",), ("content_sha256",)):
        return True
    parent, key = path[:-1], path[-1]
    if parent == ("sections",):
        return key in {"content_sha256", "section_anchor"}
    if parent == ("datasets",):
        return key in {"name", "source"}
    if parent == ("relationships",):
        return key in {"name", "from", "to", "from_columns", "to_columns", "cardinality"}
    if parent == ("ontology",):
        return key in {"concept", "extends", "type", "identify_by"}
    if parent == ("ontology", "relationships", "roles"):
        return key in {"name", "concept"}
    if parent == ("ontology", "relationships"):
        return key in {"name", "multiplicity"}
    if path[:2] == ("annotations", "semantica"):
        if parent[2:] in (("scenarios",), ("rules",), ("pending_metrics",)):
            return key in {"ref", "concept_refs", "depends_on_metrics", "overview_metrics"}
        if parent[2:] == ("scenarios", "metric_groups"):
            return key == "metrics"
    if parent == ("ontology", "annotations", "semantica") and key == "ref":
        return True
    if parent[-1:] == ("knowledge_refs",) and key in {"ref", "purpose"}:
        return parent[:-1] in {
            ("ontology", "annotations", "semantica"),
            ("annotations", "semantica", "pending_metrics"),
            ("annotations", "semantica", "scenarios"),
            ("metrics", "nonportable_extensions", "data"),
            ("datasets", "metrics", "nonportable_extensions", "data"),
        }
    relative = path[1:] if path[0] == "datasets" else path
    if relative and relative[0] in {"metrics", "fields"}:
        relative = relative[1:]
        if relative in (("name",), ("expression", "sql")):
            return True
        if relative[:-1] == ("expression", "nonportable_dialects"):
            return key in {"dialect", "expression"}
    if relative[:1] == ("relationships",):
        relative = relative[1:]
    if relative == ("nonportable_extensions", "vendor_name"):
        return True
    if relative[:2] != ("nonportable_extensions", "data"):
        return False
    binding = relative[2:]
    if len(binding) == 1:
        return key in {
            "ref", "grain", "required_filters", "supported_dimensions", "unsupported_dimensions",
            "depends_on_metrics", "approval_policy", "quality_report_sha256",
        }
    return (
        binding in (("metric_variants", "sql"), ("deprecated", "replacement_ref"))
        or len(binding) == 2 and binding[0] in {"dimension_roles", "partition_alignment"}
    )


def exposes_identifier(doc, restricted, *, executable_lines=None):
    """Inspect public prose, including nested annotations, independently of SQL bindings."""

    def unsafe(value, path=(), owner=None):
        if isinstance(value, dict):
            if path in (("metrics",), ("datasets", "metrics")):
                extensions = value.get("nonportable_extensions") or [{}]
                owner = extensions[0].get("data", {}).get("ref")
            return any(unsafe(item, (*path, key), owner) for key, item in value.items())
        if isinstance(value, (list, tuple)):
            return any(unsafe(item, path, owner) for item in value)
        if not isinstance(value, str) or _technical_position(path):
            return False
        if path == ("markdown",):
            owner = doc.get("ref")
        elif path not in (("metrics", "description"), ("datasets", "metrics", "description")):
            owner = None
        for line in value.splitlines():
            # Executable facts can use an admitted logical alias. Only its exact
            # rendered field position is authorized, never values or notes.
            if executable_lines and owner:
                line = line.removeprefix(executable_lines.get((owner, value, line), ""))
            if _restricted(line, restricted):
                return True
        return False

    return unsafe(doc)


def project_public_prose(
    text: str,
    *,
    source_text: str | Sequence[str],
    restricted_identifiers: Collection[str] = (),
    allow_expression: bool = False,
    strict_sql: bool = True,
) -> PublicProse | None:
    parts, removed = [], []
    offset = 0
    while (start := text.find("[", offset)) != -1:
        end = _closing(text, start, "[", "]")
        if end is None:
            return None
        parts.append(text[offset:start])
        label = text[start + 1 : end]
        if not text.startswith("(", end + 1):
            parts.append(text[start : end + 1])
            offset = end + 1
            continue
        close = _closing(text, end + 1, "(", ")")
        if (
            close is None
            or (start and text[start - 1] in "!\\")
            or not any(ch.isalnum() for ch in label)
            or "](" in label
        ):
            return None
        destination = text[end + 2 : close]
        if not _DESTINATION.fullmatch(destination):
            return None
        parts.append(label)
        removed.append(destination)
        offset = close + 1
    projected = ("".join(parts) + text[offset:]).strip()
    normalized = unicodedata.normalize("NFKC", projected)
    excerpts = (source_text,) if isinstance(source_text, str) else source_text
    disallowed = (
        r"`|~~~|\]\s*[\[(]|\[\s*\]|\.md(?![a-z0-9_])"
        if strict_sql
        else r"~~~|\]\s*[\[(]|\[\s*\]|\.md(?![a-z0-9_])"
    )
    if (
        not any(ch.isalnum() for ch in projected)
        or (removed and not any(text.strip() in excerpt for excerpt in excerpts))
        or re.search(disallowed, unquote(normalized), re.I | re.ASCII)
        or (removed and projected.count("(") != projected.count(")"))
        or _restricted(normalized, restricted_identifiers)
        or validate_public_content(projected, restricted_identifiers=restricted_identifiers)
        or (strict_sql and unsafe_public_text(mask_title_separators(normalized)))
        or (not allow_expression and rule_has_expression(projected))
    ):
        return None
    return PublicProse(projected, tuple(removed))
