"""Request-local Stage 2 identities and pointers over frozen evidence."""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterator, Mapping
from functools import cache
from types import SimpleNamespace
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from sqlglot import exp

from semantica_agent.modules.documents.parser import _MD_HEADING_RE
from semantica_agent.modules.documents.statements import _MD_TABLE_SEP_RE, table_cells
from semantica_agent.modules.documents.structural_index import (
    _MAX_READONLY_CONTEXT_BYTES,
    fits_readonly_context,
    is_table_header,
    is_yaml_parent_line,
    safe_context_line,
)
from semantica_agent.semantic_audit.contracts import Key, Record, Text
from semantica_agent.semantic_audit.grounding import (
    _CJK_HEAD,
    _PROSE_REGION,
    _SQL_CONTEXT,
    _sql_expression,
    validate_public_content,
)
from semantica_agent.semantic_audit.wire import (
    EvidenceIndex,
    EvidencePointer,
    EvidenceRef,
    LinePair,
    PositiveLine,
    canonical_bytes,
    stable_id,
)

from . import semantic_extract as legacy
from .evidence_identity import (
    Narrative,
    Rule,
    _Clause,
    _Date,
    _Label,
    _specific,
    evidence_fingerprint,
    statement_data,
)
from .formula_syntax import split_top_level_assignment

_WireLabel = Annotated[str, Field(max_length=256)]


class WireRule(Record):
    target: _Label
    display_label: _Label | None = None
    business_domain: _Label
    object: _Label
    applicable_scope: _Label
    effective_from: _Date | None = None
    effective_to: _Date | None = None
    statement_type: Literal["definition", "formula", "enum", "filter", "boundary", "exception"]
    assertion: _Clause
    formula: _Clause | None = None
    unit: _WireLabel | None = None
    precision: _WireLabel | None = None
    grain: _WireLabel | None = None
    conditions: list[_Clause] = Field(default_factory=list, max_length=64)
    exceptions: list[_Clause] = Field(default_factory=list, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def missing_context(cls, data):
        # Keep the advertised wire schema intact. Missing values still need grounding.
        if isinstance(data, Mapping):
            data = dict(data)
            for field in _CONTEXT_FIELDS:
                value = data.get(field)
                if value is None or (isinstance(value, str) and not value.strip()):
                    data[field] = "未说明"
        return data


WireStatement = Annotated[Narrative | WireRule, Field(discriminator="statement_type")]


class Stage2WireClaim(Record):
    source_id: Key
    lines: LinePair
    rule: WireStatement
    mention_ids: list[Key] | None = Field(default=None, max_length=128)
    source_evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=32)

    @field_validator(
        "lines",
        mode="before",
        json_schema_input_type=PositiveLine
        | Annotated[list[PositiveLine], Field(min_length=1, max_length=2)],
    )
    @classmethod
    def normalize_lines(cls, value):
        if type(value) is int:
            return [value, value]
        if isinstance(value, list) and len(value) == 1:
            return value * 2
        return value


class Stage2WirePhysicalFilter(Record):
    kind: Literal["REQUIRED", "EXPLORATORY", "EXAMPLE", "EXPLANATORY"]
    expression: Text | None = None
    evidence: EvidenceRef


class Stage2WirePhysical(Record):
    claim_index: int = Field(ge=0)
    formula: Text | None = None
    evidence: EvidenceRef
    source_tables: list[Text] = Field(default_factory=list, max_length=32)
    grain_columns: list[Text] = Field(default_factory=list, max_length=64)
    dimensions: list[Text] = Field(default_factory=list, max_length=128)
    filters: list[Stage2WirePhysicalFilter] = Field(default_factory=list, max_length=128)


class WireUnresolved(Record):
    source_id: Key
    term: Text


class WirePending(Record):
    source_id: Key
    reason: Text


class Stage2ExtractWireV3(Record):
    claims: list[Stage2WireClaim] = Field(max_length=128)
    unresolved_subterms: list[WireUnresolved] = Field(default_factory=list, max_length=128)
    pending: list[WirePending] = Field(default_factory=list, max_length=128)
    physical_evidence: list[Stage2WirePhysical] = Field(default_factory=list, max_length=128)


def _span(source):
    key, anchor, text = source["id"], source["anchor"], source["text"]
    if key != evidence_fingerprint(anchor, text):
        raise ValueError("INVALID_SOURCE")
    first = anchor["start_line"]
    return SimpleNamespace(
        source_id=key,
        section_id=anchor["section_id"],
        start_line=first,
        end_line=anchor["end_line"],
        start_offset=anchor.get("start_offset"),
        end_offset=anchor.get("end_offset"),
        text=text,
        lines=tuple(dict(line_no=n, text=t) for n, t in enumerate(text.split("\n"), first)),
    )


_CONTEXT_FIELDS = ("business_domain", "applicable_scope")


def _line_pair(row) -> bool:
    return (
        isinstance(row, list | tuple)
        and len(row) == 2
        and type(row[0]) is int
        and row[0] >= 1
        and isinstance(row[1], str)
        and bool(row[1].strip())
        and "\n" not in row[1]
        and "\r" not in row[1]
    )


def _context_fragments(source: dict):
    raw = source.get("readonly_context") or {}
    raw = raw if isinstance(raw, Mapping) else {}
    subject = _project_document_context(raw.get("document_context"))
    attribution = [subject["subject"]] if subject else []
    owned = source["text"]
    affirmative = [owned]
    exclusions = []
    if "\n" not in owned and _MD_HEADING_RE.fullmatch(owned) and _unsafe_heading(owned):
        affirmative = [""]
        exclusions.append(owned)
        attribution.append(owned)
    rows = raw.get("heading_path")
    if not isinstance(rows, list | tuple):
        rows = ()
    # Evaluate exclusions per heading, even when a sibling or the combined wire
    # budget prevents publishing the path. Legacy sources may store bare labels.
    for row in rows:
        if not _line_pair(row) or len(row[1]) > _MAX_READONLY_CONTEXT_BYTES:
            continue
        text = row[1]
        if _unsafe_heading(text):
            attribution.append(text)
            exclusions.append(text)
            continue
        if is_yaml_parent_line(text):
            attribution.append(text)
            continue
        heading = _MD_HEADING_RE.fullmatch(text)
        if not heading and ":" in text:
            continue
        if raw.get("document_context") and (not heading or heading[1] == "#"):
            exclusions.append(text)
            attribution.append(text)
        else:
            affirmative.append(text)
    return tuple(affirmative), tuple(exclusions), tuple(attribution)


_DOC_CONTEXT_KINDS = frozenset({"title", "name", "h1"})
_READONLY_CONTEXT_KEYS = ("heading_path", "table_header")
_DOC_CONTEXT_USAGE = (
    "Read-only frontmatter attribution only. Never cite it or derive claims, "
    "obligations or missing values from it. Leave ambiguous ownership unresolved."
)


def _project_document_context(raw) -> dict | None:
    """Allowlist strictly safe attribution fields and drop physical or nested payloads."""
    if not isinstance(raw, Mapping):
        return None
    kind = raw.get("kind")
    line = raw.get("line")
    subject = raw.get("subject")
    if (
        not isinstance(kind, str)
        or kind not in _DOC_CONTEXT_KINDS
        or type(line) is not int
        or line < 1
        or not isinstance(subject, str)
        or raw.get("attribution_only") is not True
    ):
        return None
    cleaned = subject.strip()
    if (
        not cleaned
        or not cleaned.isprintable()
        or len(cleaned.encode()) > 512
        or not safe_context_line(cleaned)
        or validate_public_content([cleaned])
    ):
        return None
    return dict(
        kind=kind,
        line=line,
        subject=cleaned,
        attribution_only=True,
        usage=_DOC_CONTEXT_USAGE,
    )


def _project_readonly_context(raw) -> dict:
    """Project only bounded line-pair context lists; never forward arbitrary nested fields."""
    if not isinstance(raw, Mapping):
        return {}
    projected = {}
    fields = {}
    if subject := _project_document_context(raw.get("document_context")):
        fields["document_context"] = subject
    for key in _READONLY_CONTEXT_KEYS:
        rows = raw.get(key)
        if not isinstance(rows, list | tuple):
            continue
        valid_rows = []
        chars = 0
        for row in rows:
            if not _line_pair(row) or (valid_rows and row[0] <= valid_rows[-1][0]):
                break
            chars += len(row[1]) + 1
            if (
                chars > _MAX_READONLY_CONTEXT_BYTES
                or not safe_context_line(row[1], heading=key == "heading_path")
                or validate_public_content([row[1]])
            ):
                break
            valid_rows.append([row[0], row[1]])
        else:
            if not valid_rows:
                continue
            if key == "table_header":
                if (
                    len(valid_rows) != 2
                    or valid_rows[1][0] != valid_rows[0][0] + 1
                    or not is_table_header(valid_rows[0][1], valid_rows[1][1])
                ):
                    continue
            elif not (
                all(is_yaml_parent_line(t) for _, t in valid_rows)
                or all(_MD_HEADING_RE.fullmatch(t) for _, t in valid_rows)
            ):
                continue
            candidate = {**projected, key: valid_rows}
            if fits_readonly_context({**fields, "readonly_context": candidate}):
                projected = candidate
    return projected


class Stage2EvidenceIndex(EvidenceIndex):
    def __init__(self, sources, *, target: str | None = None):
        self.target = target
        sources = tuple(sources)
        super().__init__(_span(source) for source in sources)
        self.mentions = {
            s["id"]: {f"u{i}": m["mention_id"] for i, m in enumerate(s["mentions"], 1)}
            for s in sources
        }
        self.sources = {s["id"]: s for s in sources}
        self.context_fragments = {}
        self.exclusions = {}
        self.attribution = {}
        self.table_context = {}
        for source in sources:
            key = source["id"]
            raw = source.get("readonly_context")
            self.table_context[key] = isinstance(raw, Mapping) and bool(raw.get("table_header"))
            self.context_fragments[key], self.exclusions[key], self.attribution[key] = (
                _context_fragments(source)
            )
        self.mention_context = {
            (s["id"], m["mention_id"]): {field: m.get(field) for field in _CONTEXT_FIELDS}
            for s in sources
            for m in s["mentions"]
        }

    def source_payload(self, source, *, blind=False):
        key = source["id"]
        data = self.payload(key)
        raw_context = source.get("readonly_context") or {}
        if isinstance(raw_context, Mapping):
            if subject := _project_document_context(raw_context.get("document_context")):
                data["document_context"] = subject
            if context := _project_readonly_context(raw_context):
                data["readonly_context"] = context
        if not blind:
            data["mentions"] = []
            for alias, mention in zip(self.mentions[key], source["mentions"], strict=True):
                projected = {k: v for k, v in mention.items() if v and not k.startswith("_")}
                projected["mention_id"] = alias
                for field in _CONTEXT_FIELDS:
                    if not self.grounds_context(
                        key, projected.get(field), field=field, strict_recovery=True
                    ):
                        projected.pop(field, None)
                data["mentions"].append(projected)
        return data

    def grounds_context(self, source_id, value, *, field=None, strict_recovery: bool = False):
        if not _specific(value):
            return False
        owned, *headings = self.context_fragments[source_id]
        if field == "business_domain":
            # A linked mention alone cannot turn an inherited section into a domain.
            headings = [h for h in headings if not h.startswith("##")]
        if not _grounded_context_value(
            value,
            owned,
            *headings,
            exclusion_only=self.exclusions[source_id],
            source_in_table=self.table_context[source_id],
        ):
            return False
        if not strict_recovery or field != "applicable_scope" or _grounded_context_value(
            value, owned, source_in_table=self.table_context[source_id]
        ):
            return True
        # Legacy fragments can be bare labels. Never project a clipped heading as a scope.
        label = value.strip()
        return _nominal_label(label) and any(
            (match[2] if (match := _MD_HEADING_RE.fullmatch(text)) else text) == label
            for text in headings
        )

    def claim_evidence(self, claim):
        _, first, last, _ = claim["id"].split("_", 3)
        ev = self.resolve(claim["source_id"], EvidencePointer(lines=[int(first), int(last)]))
        if ev.text != claim["quote"]:
            raise ValueError("INVALID_EVIDENCE")
        return ev


UNRESOLVED_CONTEXT_REASON = "业务域或适用范围缺少可核实依据"
_CONTEXT_CLAUSE_SEP = re.compile(r"[\n。；;，,！?？]|!(?!=)|\.(?=\s|$)")
_CONTEXT_PREFIX_NEGATION_RE = re.compile(
    r"(?:并非|不是|不适用|不用于|不包括|不包含|不含|不计入|不涉及|不参与|"
    r"禁止|排除|剔除|去除|去掉|过滤掉|除了|除|[不非未无]|!=|<>|≠|"
    r"(?<![a-z0-9_])(?:not|no|never|without|except\w*|exclud\w*|omit\w*|non)(?![a-z0-9_]))"
)
_CONTEXT_PAREN_EXCLUSION_RE = re.compile(
    r"[(（][^()（）]{0,6}(?:排除|除外|不适用|不计入|不可用|不参与|不纳入|非适用|"
    r"不支持|不包含|不包括|(?<![a-z0-9_])(?:excluded|unsupported|omitted|deprecated|"
    r"not\s+(?:included|applicable|supported|covered)|out\s+of\s+scope)(?![a-z0-9_]))"
)
_CONTEXT_SUFFIX_NEGATION_RE = re.compile(
    r"(?:不适用|不用于|不计入|不参与|除外|以外|之外|排除|剔除|"
    r"不包含|不包括|不含|不支持|(?<![a-z0-9_])(?:exclud(?:e|es|ing|ed)|unsupported|omitted|deprecated|"
    r"(?:(?:is|are|was|were)\s+)?not\s+(?:included|applicable|supported|covered)|"
    r"(?:does|do|did)\s+not\s+(?:include|cover|apply|support))(?![a-z0-9_]))"
)
_CONTEXT_BALANCED_PAREN_RE = re.compile(r"[(（][^()（）]*[)）]")


def _context_units(fragment: str, *, in_table: bool = False) -> list[str]:
    """Split verified Markdown table rows into cells before NFKC normalization."""
    lines = fragment.splitlines()
    if not lines:
        return [fragment]
    table_rows: set[int] = set()
    for idx, line in enumerate(lines):
        if not _MD_TABLE_SEP_RE.match(line):
            continue
        if idx > 0 and "|" in lines[idx - 1] and lines[idx - 1].strip():
            table_rows.add(idx - 1)
        cursor = idx + 1
        while cursor < len(lines) and lines[cursor].strip() and "|" in lines[cursor]:
            table_rows.add(cursor)
            cursor += 1
    units: list[str] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if "|" in stripped:
            if stripped.startswith("|") and stripped.endswith("|"):
                cells = table_cells(stripped, strict=True)
                if len(cells) >= 2:
                    units.extend(cells)
                    continue
            if (idx in table_rows or in_table) and not _MD_TABLE_SEP_RE.match(stripped):
                cells = table_cells(stripped, strict=False)
                if len(cells) >= 2:
                    units.extend(cells)
                    continue
        units.append(line)
    return units


def _is_ascii_ident(ch: str) -> bool:
    return bool(ch) and ch.isascii() and (ch.isalnum() or ch == "_")


def _identifier_neighbor(text: str, index: int, step: int) -> bool:
    if not 0 <= index < len(text):
        return False
    char = text[index]
    if char in ".-":
        # A sentence-ending period or CJK-adjacent hyphen does not join two identifier components.
        adjacent = index + step
        return 0 <= adjacent < len(text) and _is_ascii_ident(text[adjacent])
    return _is_ascii_ident(char)


def _grounded_context_value(
    value, source_text, *headings, source_in_table: bool = False, exclusion_only=()
):
    folded_value = unicodedata.normalize("NFKC", value).casefold().strip()
    if not folded_value:
        return False
    grounded = False
    for idx, fragment in enumerate((source_text, *headings)):
        match = _context_match(folded_value, fragment, in_table=(source_in_table and idx == 0))
        if match is False:
            return False
        if match is True:
            grounded = True
    return grounded and not any(
        _context_match(folded_value, text) is False for text in exclusion_only
    )


def _visible_context_text(fragment: str) -> str:
    """Keep labels of complete inline links without changing frozen evidence."""
    if "](" not in fragment:
        return fragment
    visible = []
    brackets = []
    pos = 0
    while pos < len(fragment):
        char = fragment[pos]
        if char == "\\":
            visible.extend(fragment[pos : pos + 2])
            pos += 2
            continue
        if char == "[":
            brackets.append(len(visible))
        elif char == "]" and brackets:
            opening = brackets.pop()
            if fragment.startswith("](", pos):
                depth = 1
                end = pos + 2
                while depth and end < len(fragment):
                    if fragment[end] == "\\":
                        end += 2
                        continue
                    if fragment[end] == "(":
                        depth += 1
                    elif fragment[end] == ")":
                        depth -= 1
                    end += 1
                if not depth:
                    visible[opening] = ""
                    pos = end
                    continue
        visible.append(char)
        pos += 1
    return "".join(visible)


def _context_match(
    folded_value: str,
    fragment: str,
    *,
    in_table: bool = False,
    strict_compound: bool = True,
) -> bool | None:
    """Return None for no matching token, False for any exclusion, True for support."""
    token_start = _is_ascii_ident(folded_value[0])
    token_end = _is_ascii_ident(folded_value[-1])
    saw_affirmative = None
    for unit in _context_units(fragment, in_table=in_table):
        folded_text = unicodedata.normalize("NFKC", _visible_context_text(unit)).casefold()
        for match in re.finditer(re.escape(folded_value), folded_text):
            if strict_compound:
                if token_start and _identifier_neighbor(folded_text, match.start() - 1, -1):
                    continue
                if token_end and _identifier_neighbor(folded_text, match.end(), 1):
                    continue
            else:
                if (
                    token_start
                    and match.start() > 0
                    and _is_ascii_ident(folded_text[match.start() - 1])
                ):
                    continue
                if (
                    token_end
                    and match.end() < len(folded_text)
                    and _is_ascii_ident(folded_text[match.end()])
                ):
                    continue
            clause_start = 0
            for sep in _CONTEXT_CLAUSE_SEP.finditer(folded_text, 0, match.start()):
                clause_start = sep.end()
            next_sep = _CONTEXT_CLAUSE_SEP.search(folded_text, match.end())
            clause_end = next_sep.start() if next_sep else len(folded_text)
            prefix = folded_text[clause_start : match.start()]
            suffix = folded_text[match.end() : clause_end]
            outer_suffix = _CONTEXT_BALANCED_PAREN_RE.sub("", suffix)
            if (
                _CONTEXT_PREFIX_NEGATION_RE.search(prefix)
                or _CONTEXT_PAREN_EXCLUSION_RE.search(suffix)
                or _CONTEXT_SUFFIX_NEGATION_RE.search(outer_suffix)
            ):
                return False
            saw_affirmative = True
    return saw_affirmative


_HEADING_EXCLUSION = re.compile(
    r"并非|不是|不适用|不用于|不包括|不包含|不计入|不涉及|不参与|不纳入|未纳入|"
    r"不统计|未统计|不支持|排除|除外|以外|之外|剔除|去除|去掉|过滤掉|除了|废弃|禁用|禁止|不得|不作为|"
    r"\b(?:out\s+of\s+scope|not|no|never|without|except\w*|exclud\w*|omit\w*|non|"
    r"deprecated|forbidden|prohibited|none)\b"
)
_NON_NOMINAL = re.compile(
    r"[乘除]|加上|减去|相加|相减|比值|比率|之商|之比|占比|之和|之差|公式|计算|"
    r"(?:满|达|超|低|少|多|限)\d|\d+(?:元|次|天|日|月|年|小时|分钟|%|倍|件|单|个|人|万|千|百)|"
    r"若|如果|当|仅|条件|适用于|限定|满足|达到|超过|低于|大于|小于|等于|至少|至多|时$|"
    r"或|以及|且|与|二选一|任选其一|"
    r"\b(?:divided|multiplied|plus|minus|times|ratio|sum|avg|count|min|max|formula|expression|"
    r"calculation|when|if|unless|while|after|before|until|only|where|provided|given|and|or|nor|"
    r"in|between|like|is|select|from|case|then|else|over|under|above|below|at\s+(?:least|most))\b"
)


def _unsafe_heading(text):
    visible = unicodedata.normalize("NFKC", _visible_context_text(text)).casefold()
    return bool(
        not safe_context_line(text, heading=True)
        or validate_public_content([text])
        or _HEADING_EXCLUSION.search(visible)
        or _CONTEXT_PAREN_EXCLUSION_RE.search(visible)
        or re.search(r"\b[a-z0-9]+(?:-[a-z0-9]+)+-\d+\b", visible)
    )


def _nominal_label(value):
    folded = unicodedata.normalize("NFKC", value).casefold()
    return (
        len(value) <= 256
        and _specific(value)
        and bool(re.fullmatch(r"[^\W\d_][^\W_]*(?: [^\W_]+)*", folded))
        and not _NON_NOMINAL.search(folded)
        and not _HEADING_EXCLUSION.search(folded)
        and not _CONTEXT_PREFIX_NEGATION_RE.search(folded)
        and safe_context_line(value)
    )


def _scope_supported(index, key, value, *, path=None, strict_recovery: bool = True):
    if not index.grounds_context(
        key, value, field="applicable_scope", strict_recovery=strict_recovery
    ):
        return False
    owned = index.context_fragments[key][0]
    if _grounded_context_value(value, owned, source_in_table=index.table_context[key]):
        return True
    # Recovery also requires a complete path, including ancestors omitted from hints.
    if path is None:
        context = _project_readonly_context(index.sources[key].get("readonly_context"))
        path = context.get("heading_path")
    return bool(path) and not any(_unsafe_heading(text) for _, text in path)


def _section_scope(index, key):
    source = index.sources[key]
    path = _project_readonly_context(source.get("readonly_context")).get("heading_path", ())
    if not path or path[-1][0] >= source["anchor"]["start_line"]:
        return None
    # A single section may follow one H1. YAML parents and malformed paths are ineligible.
    if len(path) > 2 or (len(path) == 2 and not re.match(r"^#\s", path[0][1])):
        return None
    text = path[-1][1]
    heading = _MD_HEADING_RE.fullmatch(text)
    if not heading or heading[1] == "#" or text not in index.context_fragments[key][1:]:
        return None
    value = heading[2]
    if _nominal_label(value) and _scope_supported(index, key, value, path=path):
        return value
    return None


def _explicit_context_supported(index, key, field, value):
    folded = unicodedata.normalize("NFKC", value).casefold().strip()
    echoes = [
        hint
        for hint in index.attribution[key]
        if _context_match(folded, hint, strict_compound=False) is not None
    ]
    if not echoes or index.grounds_context(key, value, field=field):
        return True
    # An explicit section name may share a token with a longer document title.
    # Only that overlap is independent of the attribution, never a full subject echo.
    if field != "business_domain":
        return False
    raw = index.sources[key].get("readonly_context")
    if not isinstance(raw, Mapping) or not raw.get("document_context"):
        return False
    if any(is_yaml_parent_line(h) for h in echoes):
        return False
    titles = {unicodedata.normalize("NFKC", h).casefold().lstrip("# \t") for h in echoes}
    return (
        len(titles) == 1
        and folded != next(iter(titles))
        and _scope_supported(index, key, value, strict_recovery=False)
    )


def _resolve_rule_context(data, source_id, mention_ids, index):
    resolved = dict(data)
    for field in _CONTEXT_FIELDS:
        value = resolved.get(field)
        if _specific(value):
            if not _explicit_context_supported(index, source_id, field, value):
                resolved[field] = None
            continue
        values = []
        for mention_id in mention_ids or ():
            value = index.mention_context.get((source_id, mention_id), {}).get(field)
            if index.grounds_context(source_id, value):
                values.append(value.strip())
        unique = {unicodedata.normalize("NFKC", value).casefold(): value for value in values}
        if len(unique) == 1:
            # Check role eligibility after ambiguity so conflicting hints stay unresolved.
            value = next(iter(unique.values()))
            if field == "applicable_scope":
                supported = _scope_supported(index, source_id, value)
            else:
                supported = index.grounds_context(source_id, value, field=field)
            if supported:
                resolved[field] = value
        elif not unique and field == "applicable_scope":
            resolved[field] = _section_scope(index, source_id)
    return resolved


def _materialize_payload(wire, index, entries, pending_context, sources_with_claims):
    groups = {group: [] for group in legacy._GROUPS}
    routes = {kind: group for group, types in legacy._GROUPS.items() for kind in types}
    coverage = {key: dict(source_id=key, rule_ids=[]) for key in index.mentions}
    cid_by_index = {claim_index: cid for claim_index, _, cid, *_ in entries}
    for _claim_index, key, cid, item, ev, rule, mentions, ref_spans, defaulted_fields in entries:
        coverage[key]["rule_ids"].append(cid)
        groups[routes[item.rule.statement_type]].append(
            dict(
                id=cid,
                source_id=key,
                quote=ev.text,
                rule=rule,
                **({"defaulted_fields": defaulted_fields} if defaulted_fields else {}),
                mention_ids=mentions,
                source_evidence_spans=ref_spans,
                source_evidence_refs=[ref.model_dump() for ref in item.source_evidence_refs],
            )
        )
    for key in pending_context:
        coverage[key]["pending_reason"] = UNRESOLVED_CONTEXT_REASON
    for row in wire.pending:
        entry = coverage.get(row.source_id)
        if (
            not entry
            or row.source_id in sources_with_claims
            or entry["rule_ids"]
            or "pending_reason" in entry
        ):
            raise ValueError("INVALID_PENDING")
        entry["pending_reason"] = row.reason

    physical = []
    for item in wire.physical_evidence:
        claim_index = item.claim_index
        if claim_index not in cid_by_index:
            continue
        key = wire.claims[claim_index].source_id
        rule = wire.claims[claim_index].rule
        formula = (
            item.formula
            if item.formula is not None
            else split_top_level_assignment(rule.formula)[1]
        )
        filters = []
        for f in item.filters:
            span = index.resolve(key, f.evidence).text
            filters.append(
                dict(
                    kind=f.kind,
                    expression=f.expression if f.expression is not None else span.strip(),
                    source_span=span,
                )
            )
        physical.append(
            dict(
                item.model_dump(exclude={"claim_index", "evidence", "filters", "formula"}),
                candidate_id=cid_by_index[claim_index],
                formula=formula,
                formula_span=index.resolve(key, item.evidence).text,
                filters=filters,
            )
        )
    return dict(
        groups,
        source_coverage=list(coverage.values()),
        intra_batch_conflicts=[],
        unresolved_subterms=[i.model_dump() for i in wire.unresolved_subterms],
        physical_evidence=physical,
    )


class MentionValidationError(ValueError):
    """Keep the public validation message separate from bounded receipt diagnostics."""

    def __init__(
        self,
        message: str,
        subtype: Literal[
            "empty_mention_list",
            "duplicate_mention_alias",
            "unknown_mention_alias",
            "incomplete_mention_union",
        ],
    ):
        super().__init__(message)
        self.subtype = subtype


_IDENTITY_TITLE = re.compile(r"(?:(?:口径变体|指标变体|指标|主题)[：:][ \t]*)?([^：:]+)")


def _recover_heading_identity(wire, index, *, target: str | None = None):
    """Append an ordinary wire claim only for an unambiguous, complete owned H1."""
    if not wire.pending or len(wire.claims) >= 128:
        return wire
    titles = {}
    for key, source in index.sources.items():
        text = source["text"]
        if not text.startswith("# ") or len(text) > 512 or not text.isprintable():
            continue
        heading = _MD_HEADING_RE.fullmatch(text)
        if heading and (title := _IDENTITY_TITLE.fullmatch(heading[2])):
            titles[key] = (heading[2], title[1])
    if len(titles) != 1:
        return wire
    key, (body, label) = next(iter(titles.items()))
    source = index.sources[key]
    anchor = source["anchor"]
    mentions = source["mentions"]
    if (
        sum(row.source_id == key for row in wire.pending) != 1
        or any(c.source_id == key for c in wire.claims)
        or any(item.source_id == key for item in wire.unresolved_subterms)
        or len(mentions) != 1
        or anchor["start_line"] != anchor["end_line"]
        or anchor.get("start_offset") is not None
        or anchor.get("end_offset") is not None
        or not index.context_fragments[key][0]
        or not _nominal_label(label)
        or not index.grounds_context(key, label)
    ):
        return wire
    # A source-local mention can confirm a target but cannot establish it.
    term = mentions[0].get("normalized_term")
    effective_target = (
        target or index.target or source.get("target")
        or (wire.claims[0].rule.target if wire.claims else None)
    )
    if (
        not effective_target
        or label != effective_target
        or (term is None and not wire.claims)
        or (term and term != effective_target)
        or any(c.rule.target != effective_target for c in wire.claims)
    ):
        return wire
    # The H1 names both the subject and the extent of this identity alone.
    claim = Stage2WireClaim(
        source_id=key,
        lines=[anchor["start_line"], anchor["end_line"]],
        rule=WireRule(
            target=label,
            object=label,
            assertion=body,
            statement_type="definition",
            business_domain=label,
            applicable_scope=label,
        ),
    )
    return wire.model_copy(
        update={
            "claims": [*wire.claims, claim],
            "pending": [row for row in wire.pending if row.source_id != key],
        }
    )


_PREFIX_NEGATOR = re.compile(r"(?:(?<![A-Za-z0-9_])not(?:\s*\()+|(?<![A-Za-z0-9_])not|!)\s*$", re.I)
_PREFIX_ARITH = re.compile(r"[+\-*/%×÷]\s*(?:\(\s*)*$")
_SUFFIX_ARITH = re.compile(r"(?:\s*\))*\s*(?:[+*/%×÷]|-(?=\s*[\w(.]))")
_SUFFIX_TRUTH_TEST = re.compile(r"\s*(?:\)\s*)*is\s+(?:not\s+)?(?:false|true|unknown)\b", re.I)

# Preserve SQL offsets, including doubled delimiters and unterminated
# regions. Only string literals interpret a backslash as an escape.
_SQL_REGIONS = re.compile(
    r"'(?:''|\\.|[^'\\]++)*+(?:'|\\?\Z)"
    r'|"(?:""|\\.|[^"\\]++)*+(?:"|\\?\Z)'
    r"|`(?:``|[^`]++)*+`?"
    r"|--[^\r\n]*|#[^\r\n]*|/\*.*?(?:\*/|\Z)",
    re.S,
)


def _scan_sql(text: str) -> tuple[str, bytearray]:
    """Comments (1) block both endpoints. Literal bodies (2) only block the start."""
    mask = bytearray(len(text))

    def replace(match):
        token = match[0]
        if token[0] in ("'", '"', "`"):
            if token[0] != "`" and len(token) > 2:
                mask[match.start() + 1 : match.end() - 1] = b"\x02" * (len(token) - 2)
            return token
        mask[match.start() : match.end()] = b"\x01" * len(token)
        return " " * len(token)

    return _SQL_REGIONS.sub(replace, text), mask


def _iter_occurrences(
    value: str,
    text: str,
    *,
    semantic_expr: bool = False,
    reject_negation: bool = False,
    scan=_scan_sql,
) -> Iterator[tuple[int, int]]:
    if not value or not text or (index := text.find(value)) < 0:
        return
    if semantic_expr:
        cleaned, mask = scan(text)
    while index >= 0:
        before = text[index - 1] if index else ""
        after_index = index + len(value)
        after = text[after_index] if after_index < len(text) else ""
        before_is_identifier = before.isascii() and (before.isalnum() or before == "_")
        after_is_identifier = after.isascii() and (after.isalnum() or after == "_")
        before_is_decimal = before == "." and value[0].isdigit()
        after_is_decimal = (
            after == "."
            and value[-1].isdigit()
            and after_index + 1 < len(text)
            and text[after_index + 1].isdigit()
        )
        ok = (
            not before_is_identifier
            and not after_is_identifier
            and not before_is_decimal
            and not after_is_decimal
        )
        if ok and semantic_expr and (mask[index] or mask[after_index - 1] == 1):
            ok = False
        if ok and semantic_expr:
            # Prefixes end in whitespace and opening parentheses. The longest
            # preceding operator is NOT. search(pos, endpos) keeps its lookbehind.
            left = index
            while left and (cleaned[left - 1] == "(" or cleaned[left - 1].isspace()):
                left -= 1
            pos = max(0, left - 3)
            if _PREFIX_ARITH.search(cleaned, pos, index) or _SUFFIX_ARITH.match(
                cleaned, after_index
            ):
                ok = False
            elif reject_negation and (
                _PREFIX_NEGATOR.search(cleaned, pos, index)
                or _SUFFIX_TRUTH_TEST.match(cleaned, after_index)
            ):
                ok = False
        if ok:
            yield index, after_index
        index = text.find(value, index + 1)


_OPERATOR = r"(?:[=<>!~+*/%×÷-]|(?a:\b(?:IS|IN|BETWEEN|LIKE|ILIKE|AND|OR|NOT)\b))"
_BEFORE_SQL = re.compile(_OPERATOR + r"[\s(（`]*$", re.I)
_AFTER_SQL = re.compile(r"[\s)）`]*" + _OPERATOR, re.I)
_FUNC_CALL_OPEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\s*$")
_MISSING_ARGUMENT = re.compile(r"\(\s*,|,\s*[,)]")


def _inside_sql_call(cleaned: str, start: int) -> bool:
    depth = 0
    for idx in range(start - 1, -1, -1):
        ch = cleaned[idx]
        if ch == ")":
            depth += 1
        elif ch == "(":
            if depth == 0:
                return bool(_FUNC_CALL_OPEN.search(cleaned, 0, idx))
            depth -= 1
        elif depth == 0 and ch in ";。；\n|":
            return False
    return False


def _verbatim_sql(text: str, assertion: str, *, predicate=False) -> exp.Expression | None:
    scan = cache(_scan_sql)
    if not text or text not in assertion or ";" in text or 1 in scan(text)[1]:
        return None
    # The parser silently drops missing arguments. Ignore commas inside quoted values.
    if _MISSING_ARGUMENT.search(_SQL_REGIONS.sub("?", text)):
        return None
    cleaned, mask = scan(assertion)
    for start, end in _iter_occurrences(
        text, assertion, semantic_expr=True, reject_negation=predicate, scan=scan
    ):
        if mask[start] or mask[end - 1]:
            continue
        if (
            _BEFORE_SQL.search(cleaned, 0, start)
            or _AFTER_SQL.match(cleaned, end)
            or _inside_sql_call(cleaned, start)
        ):
            continue
        return _sql_expression(text)
    return None


_NEGATABLE = (exp.In, exp.Is, exp.Between, exp.Like, exp.ILike)
_PREDICATES = (
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    *_NEGATABLE,
    exp.RegexpLike,
    exp.RegexpILike,
)


def _standalone_predicate(tree: exp.Expression | None) -> bool:
    if tree is None:
        return False
    root = tree.unnest()
    if isinstance(root, exp.Not):
        if not isinstance(root.this, _NEGATABLE):
            return False
        root = root.this
    if not isinstance(root, _PREDICATES):
        return False
    if root.find(exp.AggFunc, exp.Window, exp.Query, exp.Exists, exp.And, exp.Or):
        return False
    return all(node is root for node in root.find_all(exp.Predicate, *_PREDICATES, exp.Not))


def _standalone_aggregate(tree: exp.Expression | None) -> bool:
    if not isinstance(tree, exp.AggFunc) or tree.this is None or tree.expressions:
        return False
    if any(
        node is not tree
        for node in tree.find_all(exp.AggFunc, exp.Window, exp.Query, exp.Placeholder, exp.Lambda)
    ):
        return False
    operand = tree.this
    if isinstance(operand, exp.Star):
        return isinstance(tree, exp.Count)
    if isinstance(operand, exp.Distinct):
        if len(operand.expressions) != 1:
            return False
        operand = operand.expressions[0]
    return not isinstance(operand.unnest(), exp.Tuple) and operand.find(exp.Star) is None


def _predicate_conditions(text: str, rule: WireRule | Rule) -> list[str] | None:
    cells = table_cells(text, strict=True)
    if len(cells) != 2 or not all(cells) or not 0 < len(rule.conditions) < 64:
        return None
    predicate, note = cells
    allowed = {note}
    if match := _PROSE_REGION.fullmatch(note):
        if not _CJK_HEAD.fullmatch(match[1]):
            return None
        allowed.add(match[2])
        content = match[2]
    else:
        content = note
    if _SQL_CONTEXT.search(content) or not re.fullmatch(
        r"[\w \t→←↔]+|(?:[<>]=?|[≥≤])?\d+(?:\.\d+)?%?[\u4e00-\u9fff]*", content
    ):
        return None
    if isinstance(_sql_expression(content), (exp.Predicate, exp.Connector, exp.Not)):
        return None
    conditions = [c.strip() for c in rule.conditions]
    if not all(conditions) or predicate in conditions or not allowed.issuperset(conditions):
        return None
    if not _standalone_predicate(_verbatim_sql(predicate, rule.assertion, predicate=True)):
        return None
    return [predicate, *conditions]


def _normalize_single_claim(rule: WireStatement | Rule, source: dict) -> WireStatement | Rule:
    anchor = source["anchor"]
    if (
        rule.statement_type in ("skip", "formula")
        or anchor["start_line"] != anchor["end_line"]
        or anchor.get("start_offset") is not None
        or anchor.get("end_offset") is not None
        or len(source["text"].splitlines()) != 1
    ):
        return rule
    text = source["text"].strip()
    if isinstance(rule, (WireRule, Rule)):
        if rule.formula is not None or rule.exceptions:
            return rule
        if rule.conditions:
            if rule.statement_type == "filter" and text.startswith("|") and text.endswith("|"):
                if conditions := _predicate_conditions(text, rule):
                    return rule.model_copy(update={"conditions": conditions})
            return rule
    if not text.endswith(")"):
        return rule
    if not _standalone_aggregate(_verbatim_sql(text, rule.assertion)):
        return rule
    if isinstance(rule, Narrative):
        # Narrative has no object field. Never discard independent metric names.
        if rule.metric_names:
            return rule
        return WireRule.model_validate(
            dict(
                rule.model_dump(exclude={"metric_names", "statement_type"}),
                object=rule.target,
                statement_type="formula",
                formula=text,
            )
        )
    return rule.model_copy(update={"statement_type": "formula", "formula": text})


def claims_need_pre_audit_normalization(claims_by_source, indexed_sources) -> bool:
    """Check materialized claims without changing cached identities or evidence."""
    for key, claims in claims_by_source.items():
        if len(claims) == 1:
            rule = claims[0].rule
            if _normalize_single_claim(rule, indexed_sources[key]) is not rule:
                return True
    return False


def normalize_extract_with_validation(
    wire: Stage2ExtractWireV3, index: Stage2EvidenceIndex, *, target: str | None = None
):
    original_count = len(wire.claims)
    wire = _recover_heading_identity(wire, index, target=target)
    # Normalize before routing and hashing, for both extraction and repair.
    per_source = Counter(item.source_id for item in wire.claims)
    wire = wire.model_copy(update={"claims": list(wire.claims)})
    prepared = []
    counts = Counter()
    unresolved = {}
    sources_with_claims = set()
    for claim_index, item in enumerate(wire.claims):
        key = item.source_id
        ev = index.resolve(key, EvidencePointer(lines=item.lines))
        if per_source[key] == 1:
            normalized_rule = _normalize_single_claim(item.rule, index.sources[key])
            if normalized_rule is not item.rule:
                item = item.model_copy(update={"rule": normalized_rule})
                wire.claims[claim_index] = item
        aliases = index.mentions[key]
        if item.mention_ids is not None and not set(item.mention_ids) <= aliases.keys():
            raise MentionValidationError("UNKNOWN_ALIAS", "unknown_mention_alias")
        mentions = None if item.mention_ids is None else [aliases[a] for a in item.mention_ids]
        if mentions is None and len(aliases) == 1:
            mentions = list(aliases.values())
        ref_spans = [index.resolve(key, ref).text for ref in item.source_evidence_refs]
        sources_with_claims.add(key)
        defaulted_fields = []
        if isinstance(item.rule, WireRule):
            data = item.rule.model_dump()
            for name in ("unit", "precision", "grain"):
                value = data.get(name)
                if value is None or not value.strip():
                    data[name] = "不适用"
                    defaulted_fields.append(name)
            data = _resolve_rule_context(data, key, mentions, index)
            missing_domain = not _specific(data.get("business_domain"))
            missing_scope = not _specific(data.get("applicable_scope"))
            if missing_domain or missing_scope:
                sentinel = dict(data)
                if missing_domain:
                    sentinel["business_domain"] = "__unresolved_context__"
                if missing_scope:
                    sentinel["applicable_scope"] = "__unresolved_context__"
                rule = statement_data(Rule.model_validate(sentinel))
                unresolved[claim_index] = key
            else:
                rule = statement_data(Rule.model_validate(data))
        else:
            rule = statement_data(item.rule)
        base = stable_id("claim", key, item.lines, rule, mentions)
        cid = stable_id(f"r_{ev.start_line}_{ev.end_line}", base, counts[base])
        counts[base] += 1
        prepared.append(
            (claim_index, key, cid, item, ev, rule, mentions, ref_spans, defaulted_fields)
        )

    for item in wire.physical_evidence:
        if item.claim_index >= original_count:
            raise ValueError("INVALID_CLAIM_INDEX")
        claim = wire.claims[item.claim_index]
        key = claim.source_id
        index.resolve(key, item.evidence)
        if claim.rule.statement_type != "formula" or not claim.rule.formula:
            raise ValueError("物理证据归属无效")
        if item.formula is None:
            split_top_level_assignment(claim.rule.formula)[1]
        for f in item.filters:
            index.resolve(key, f.evidence)

    pending_context = set(unresolved.values())
    validation_candidate = None
    if unresolved:
        # Validate all claims before dropping sentinels, including their original bindings.
        validation_candidate = _materialize_payload(wire, index, prepared, (), sources_with_claims)
        kept = [entry for entry in prepared if entry[0] not in unresolved]
        # Nonempty sources must still cover every mention. Keep source-level pending
        # atomic when an unresolved formula owns a physical binding.
        uncovered = {key: set(index.mentions[key].values()) for key in pending_context}
        for _, key, _, _, _, _, mentions, *_ in kept:
            if key in uncovered:
                uncovered[key].difference_update(mentions or ())
        atomic = {key for key, missing in uncovered.items() if missing}
        atomic.update(
            unresolved[item.claim_index]
            for item in wire.physical_evidence
            if item.claim_index in unresolved
        )
        prepared = [entry for entry in kept if entry[1] not in atomic]
        surviving = Counter(entry[1] for entry in prepared)
        final_prepared = []
        for entry in prepared:
            claim_index, key, cid, item, ev, rule, mentions, ref_spans, defaulted_fields = entry
            if surviving[key] == 1 and per_source[key] > 1:
                normalized_rule = _normalize_single_claim(item.rule, index.sources[key])
                if normalized_rule is not item.rule:
                    item = item.model_copy(update={"rule": normalized_rule})
                    wire.claims[claim_index] = item
                    defaulted_fields = []
                    if isinstance(item.rule, WireRule):
                        data = item.rule.model_dump()
                        for name in ("unit", "precision", "grain"):
                            value = data.get(name)
                            if value is None or not value.strip():
                                data[name] = "不适用"
                                defaulted_fields.append(name)
                        data = _resolve_rule_context(data, key, mentions, index)
                        if not _specific(data.get("business_domain")) or not _specific(
                            data.get("applicable_scope")
                        ):
                            pending_context.add(key)
                            continue
                        rule = statement_data(Rule.model_validate(data))
                    else:
                        rule = statement_data(item.rule)
                    base = stable_id("claim", key, item.lines, rule, mentions)
                    cid = stable_id(f"r_{ev.start_line}_{ev.end_line}", base, 0)
                    entry = (
                        claim_index,
                        key,
                        cid,
                        item,
                        ev,
                        rule,
                        mentions,
                        ref_spans,
                        defaulted_fields,
                    )
            final_prepared.append(entry)
        prepared = final_prepared
    normalized = _materialize_payload(wire, index, prepared, pending_context, sources_with_claims)
    return normalized, validation_candidate


def normalize_extract(
    wire: Stage2ExtractWireV3, index: Stage2EvidenceIndex, *, target: str | None = None
):
    normalized, _ = normalize_extract_with_validation(wire, index, target=target)
    return normalized


_EXPECTED_FIELDS = {
    "EXCEPTION_OMISSION": "exceptions",
    "CONDITION_OMISSION": "conditions",
    "CLASSIFICATION_LOSS": "statement_type",
    "FORMULA_OR_UNIT_DRIFT": "formula/unit",
    "SCOPE_DRIFT": "applicable_scope",
    "MISSING_OBLIGATION": "claims / obligations",
}


_GENERIC_RULE_REPAIR = (
    "Replace the narrative statement_type with an appropriate structured rule "
    "(definition, formula, enum, filter, boundary, or exception) preserving all "
    "supported qualifications and evidence references."
)
_EXCEPTION_REPAIR = (
    "Preserve exclusions and negations via statement_type='exception' or exceptions."
)
_RULE_REPAIRS = {
    "FORMULA": "Use statement_type='formula' with object and the complete verbatim formula "
    "from this source.",
    "FILTER": "Use statement_type='filter' with the grounded predicate and its qualifications.",
    "CONDITION": "Put supported conditions in the structured rule's conditions field.",
    "EXCEPTION": _EXCEPTION_REPAIR,
    "NEGATION": _EXCEPTION_REPAIR,
    "EXCLUDED": _EXCEPTION_REPAIR,
    "BOUNDARY": "Use statement_type='boundary' or qualify the substantive rule with the limit.",
    "UNIT": "Populate the structured rule's unit, precision and grain as supported.",
    "PERIOD": "Populate the structured rule's effective_from and effective_to as supported.",
}


def _classification_repair(matched):
    required = set()
    for kind, polarity in matched:
        required.add(kind)
        if polarity == "EXCLUDED" and kind not in {"EXCEPTION", "NEGATION"}:
            required.add("EXCLUDED")
    if not required:
        return {"repair_instruction": _GENERIC_RULE_REPAIR}
    kinds = sorted(required)
    instructions = dict.fromkeys(_RULE_REPAIRS[kind] for kind in kinds if kind in _RULE_REPAIRS)
    return {
        "required_obligation_kinds": kinds,
        "repair_instruction": " ".join(instructions) or _GENERIC_RULE_REPAIR,
    }


MENTION_CONSTRAINTS = dict(
    nonempty_per_claim=True,
    unique_within_claim=True,
    reuse_across_supported_claims=True,
    source_local_only=True,
    complete_union=True,
)


def repair_correction(payload, reason, instruction, *, mention_constraints=False):
    correction = dict(
        failure_code=reason,
        instruction=instruction,
        allowed_mention_aliases={
            row["id"]: [mention["mention_id"] for mention in row["mentions"]]
            for row in payload["sources"]
        },
    )
    if mention_constraints and reason in {"invalid_mention_link", "empty_mention_list"}:
        constraints = MENTION_CONSTRAINTS.copy()
        allowed = list(correction["allowed_mention_aliases"].values())
        if allowed and all(len(ids) == 1 and ids == allowed[0] for ids in allowed):
            constraints["singleton_valid_example"] = allowed[0]
        correction["mention_constraints"] = constraints
    return correction


_REPAIR_CONSTRAINTS = dict(
    preserve="Retain all supported claims and COVERED obligations. Change only defective parts, "
    "even on covered obligations. Never replace supported claims with pending.",
    separate_claims="One source may have separate reference and substantive claims. Keep both "
    "when supported, each with its own lines and mention_ids.",
)


def repair_payload(index, group, candidate, decision, *, inventories=None, obligation_map=None):
    rows, aliases, _ = candidate_payload(index, group, candidate, [], None)
    row_by_key = {row["id"]: row for row in rows}
    alias_by_oid = {}
    obligations_by_alias = {}
    dispositions = (obligation_map or {}).get("dispositions", {})
    if inventories:
        for key, row in row_by_key.items():
            claim_aliases = {cid: alias for alias, cid in aliases[key].items()}
            seen = {}
            entries = []
            for role, role_rows in sorted(inventories.items()):
                inv = next((item for item in role_rows if item.source_id == key), None)
                if inv is None:
                    continue
                for obl in inv.obligations:
                    ev = index.obligation_evidence.get((role, key, obl.id))
                    ptr = index.pointer(ev) if ev is not None else None
                    sig = (
                        obl.kind,
                        obl.polarity,
                        obl.value_or_operator,
                        obl.applies_to,
                        canonical_bytes(ptr) if ptr else None,
                    )
                    ref = (role, key, obl.id)
                    if sig not in seen:
                        alias = f"o{len(entries) + 1}"
                        obligations_by_alias[key, alias] = (obl.kind, obl.polarity)
                        item = dict(id=alias, kind=obl.kind, polarity=obl.polarity)
                        if ptr is not None:
                            item["evidence"] = ptr
                        if obl.value_or_operator is not None:
                            item["value_or_operator"] = obl.value_or_operator
                        if obl.applies_to is not None:
                            item["applies_to"] = obl.applies_to
                        entries.append(item)
                        seen[sig] = item
                    item = seen[sig]
                    alias_by_oid[ref] = item["id"]
                    if vote := dispositions.get(ref):
                        item.setdefault("assessments", []).append(
                            dict(
                                role=role,
                                disposition=vote.disposition,
                                claim_ids=[
                                    claim_aliases[cid]
                                    for cid in vote.claim_ids
                                    if cid in claim_aliases
                                ],
                            )
                        )
            if entries:
                row["obligations"] = entries
                row["allowed_obligation_aliases"] = [item["id"] for item in entries]
    by_defect_sig = (obligation_map or {}).get("by_defect_sig", {})
    unmet_by_source = (obligation_map or {}).get("unmet_by_source", {})
    by_defect_index = (obligation_map or {}).get("by_defect_index", {})
    defects = {}
    for key, claims in aliases.items():
        by_id = {cid: alias for alias, cid in claims.items()}
        defects[key] = []
        sig_cursors = {}
        missing_queue = list(
            dict.fromkeys(
                alias_by_oid[ref]
                for ref in unmet_by_source.get(key, {}).get("MISSING", ())
                if ref in alias_by_oid
            )
        )
        distorted_queue = list(
            dict.fromkeys(
                alias_by_oid[ref]
                for ref in unmet_by_source.get(key, {}).get("DISTORTED", ())
                if ref in alias_by_oid
            )
        )
        claimed_missing = set()
        index_refs = by_defect_index.get(key)
        use_index_refs = isinstance(index_refs, list) and len(index_refs) == len(
            decision.defects_by_source[key]
        )
        sig_counts = Counter(
            (key, item.code, item.quote, item.detail) for item in decision.defects_by_source[key]
        )
        for defect_idx, defect in enumerate(decision.defects_by_source[key]):
            data = defect.model_dump(exclude={"claim_id", "quote"}, exclude_none=True)
            if field := _EXPECTED_FIELDS.get(defect.code):
                data["expected_field"] = field
            if defect.claim_id and defect.claim_id in by_id:
                data["claim_id"] = by_id[defect.claim_id]
            data["writable_claim_aliases"] = sorted(by_id.values())
            data["available_obligation_aliases"] = list(
                row_by_key[key].get("allowed_obligation_aliases", ())
            )
            matched_aliases = []
            classification = defect.code == "CLASSIFICATION_LOSS"
            if use_index_refs:
                indexed_ref = index_refs[defect_idx]
                if indexed_ref in alias_by_oid and indexed_ref[1] == key:
                    matched_aliases = [alias_by_oid[indexed_ref]]
                    if defect.code == "MISSING_OBLIGATION":
                        claimed_missing.add(matched_aliases[0])
            if not matched_aliases and not (classification and use_index_refs):
                sig_key = (key, defect.code, defect.quote, defect.detail)
                explicit_aliases = list(
                    dict.fromkeys(
                        alias_by_oid[ref]
                        for ref in by_defect_sig.get(sig_key, ())
                        if ref in alias_by_oid and ref[1] == key
                    )
                )
                cursor = sig_cursors.get(sig_key, 0)
                if classification:
                    # A source-wide distortion or a shared signature cannot identify this defect.
                    if sig_counts[sig_key] == 1 and len(explicit_aliases) == 1:
                        matched_aliases = explicit_aliases
                elif cursor < len(explicit_aliases):
                    matched_aliases = [explicit_aliases[cursor]]
                    sig_cursors[sig_key] = cursor + 1
                    if defect.code == "MISSING_OBLIGATION":
                        claimed_missing.add(matched_aliases[0])
                elif defect.code == "MISSING_OBLIGATION":
                    remaining = [a for a in missing_queue if a not in claimed_missing]
                    if remaining:
                        matched_aliases = [remaining[0]]
                        claimed_missing.add(remaining[0])
                    elif missing_queue:
                        matched_aliases = list(missing_queue)
                elif defect.severity == "SUBSTANTIVE" and distorted_queue:
                    matched_aliases = list(distorted_queue)
            if classification:
                data.update(
                    _classification_repair(obligations_by_alias[key, a] for a in matched_aliases)
                )
            if matched_aliases:
                data["obligation_aliases"] = matched_aliases
                if len(matched_aliases) == 1:
                    data["obligation_id"] = matched_aliases[0]
            if defect.quote:
                matches = index.matching_evidence(key, defect.quote)
                ev = next(matches, None)
                if ev and next(matches, None) is None:
                    data["evidence"] = index.pointer(ev)
            defects[key].append(data)
    return dict(
        sources=rows,
        repair_constraints=_REPAIR_CONSTRAINTS,
        defects=defects,
        repair_hints={key: decision.repair_hints_by_source[key] for key in aliases},
    )


def candidate_payload(index, sources, candidate, inventory, role):
    rows = {s["id"]: index.source_payload(s) for s in sources}
    aliases = {k: {} for k in rows}
    evidence = {}
    physical = {p["candidate_id"]: p for p in candidate.get("physical_evidence", [])}
    for group in legacy._GROUPS:
        for claim in candidate.get(group, []):
            key, cid = claim["source_id"], claim["id"]
            alias = f"r{len(aliases[key]) + 1}"
            aliases[key][alias] = cid
            ev = evidence[key, cid] = index.claim_evidence(claim)
            defaulted_fields = claim.get("defaulted_fields") or ()
            item = dict(
                id=alias,
                lines=[ev.start_line, ev.end_line],
                rule={
                    k: v
                    for k, v in claim["rule"].items()
                    if v not in (None, [], "") and not (k in defaulted_fields and v == "不适用")
                },
                mention_ids=[
                    a for a, mid in index.mentions[key].items() if mid in claim["mention_ids"]
                ],
            )
            if p := physical.get(cid):
                info = {
                    k: v
                    for k, v in p.items()
                    if v and k not in {"candidate_id", "formula_span", "filters"}
                }
                if p["filters"]:
                    info["filters"] = [
                        dict(kind=f["kind"], expression=f["expression"]) for f in p["filters"]
                    ]
                item["physical_evidence"] = info
            rows[key].setdefault("claims", []).append(item)
    for row in candidate.get("source_coverage", []):
        if row.get("pending_reason"):
            rows[row["source_id"]]["pending"] = row["pending_reason"]
    for unresolved in candidate.get("unresolved_subterms", []):
        rows[unresolved["source_id"]].setdefault("unresolved_subterms", []).append(
            unresolved["term"]
        )
    for inv in inventory:
        key = inv.source_id
        rows[key]["own_inventory"] = [
            dict(
                o.model_dump(exclude={"source_span", "id"}, exclude_none=True),
                id=f"o{i}",
                evidence=index.pointer(index.obligation_evidence[role, key, o.id]),
            )
            for i, o in enumerate(inv.obligations, 1)
        ]
    for key, row in rows.items():
        row["allowed_claim_aliases"] = list(aliases[key])
        row["allowed_obligation_aliases"] = [o["id"] for o in row.get("own_inventory", ())]
    return list(rows.values()), aliases, evidence
