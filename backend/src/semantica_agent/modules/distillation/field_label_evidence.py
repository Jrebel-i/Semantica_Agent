"""Field labels supported by frozen claims, independent of document layout vocabulary."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import combinations
from typing import Any, Literal

from sqlglot import exp

from semantica_agent.modules.semantics.extensions import (
    _FLAG_PAIR,
    _SQL_LABELS,
    rule_has_expression,
)
from semantica_agent.semantic_audit.grounding import expression_identifiers

from .evidence_identity import evidence_fingerprint, semantic_fingerprint
from .filter_facts import FilterFact
from .public_projection import (
    ARITHMETIC_WORDS,
    _fold,
    _rendered,
    grouping_table_row,
    identifier_tokens,
    project_public_prose,
)
from .topic_evidence import SourceSpan

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_REF = rf"{_NAME}(?:\.{_NAME}){{0,3}}"
_TOKEN = rf"(?:`{_REF}`|{_REF})"
_CELL = re.compile(rf"({_TOKEN})(?:\s*(?:（[^（）`]+）|[,，][^`]+)|\s+\([^()`]+\))?")
_PAIR = re.compile(rf"(.+?)\s*(?:[:：为是]|\bis\b)\s*({_TOKEN})[。.]?", re.I)
_REVERSE = re.compile(rf"({_TOKEN})\s*(?:（([^（）]+)）|\(([^()]+)\))[。.]?")
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


@dataclass(frozen=True)
class FieldLabelEvidence:
    field: str
    label: str
    table: str | None
    spans: tuple[SourceSpan, ...]
    claim_fingerprint: str


def _same_table(left: str, right: str) -> bool:
    left, right = left.casefold(), right.casefold()
    return left == right or left.endswith("." + right) or right.endswith("." + left)


def compatible_tables(tables):
    return all(_same_table(a, b) for a, b in combinations(set(tables), 2))


def candidate_identifiers(evidence, contributions=()):
    names = set(getattr(evidence, "grain_columns", ()))
    names.update(getattr(evidence, "dimension_columns", ()))
    names.update(getattr(evidence, "logical_field_map", {}).values())
    for table in evidence.source_tables:
        names.update(table.split("."))
    for expression in (
        getattr(evidence, "formula", ""),
        *getattr(evidence, "filter_predicates", ()),
        *getattr(evidence, "required_filters", ()),
    ):
        names.update(expression_identifiers(expression))
    for fact in getattr(evidence, "filter_facts", ()):
        names.update(expression_identifiers(fact.predicate))
        names.update(part.strip('"`') for part in fact.field_name.split("."))
    for record in contributions:
        if field := getattr(record, "field", None):
            names.update(part.strip('"`') for part in field.split("."))
        if table := getattr(record, "table", None):
            names.update(part.strip('"`') for part in table.split("."))
    return names


def _original(source, raw_lines):
    anchor = source.anchor
    first, last = anchor.get("start_line"), anchor.get("end_line")
    if type(first) is not int or type(last) is not int or not 1 <= first <= last:
        return ""
    cached = getattr(source, "text", None)
    fingerprint = getattr(source, "fingerprint", None)
    if not raw_lines and not fingerprint:
        return cached or ""
    try:
        if raw_lines:
            if last > len(raw_lines):
                return ""
            text = "\n".join(raw_lines[first - 1 : last])
            text = text[anchor.get("start_offset") : anchor.get("end_offset")]
            if cached is not None and cached != text:
                return ""
        else:
            text = cached
        if evidence_fingerprint(anchor, text) == fingerprint:
            return text
    except (TypeError, ValueError):
        pass
    return ""


def linked_candidates(source, rule):
    key = semantic_fingerprint(rule)
    ids = {
        mid
        for link in getattr(source, "rules", ())
        if link.get("fingerprint") == key
        for mid in link.get("mention_ids", ())
    }
    for mention in getattr(source, "mentions", None) or ():
        if mention.get("mention_id") in ids:
            yield from mention.get("physical_candidates", ())


def _mapping_items(claim):
    yield from getattr(claim, "mapping_evidence", ())
    for source in claim.sources:
        yield from linked_candidates(source, claim.statement)


def _explicit(item):
    return any(
        item.get(k) for k in ("proposed_column", "proposed_columns", "verified_b_column_name")
    )


def has_explicit_mapping(claim) -> bool:
    return any(map(_explicit, _mapping_items(claim)))


def mapping_columns(item):
    columns = item.get("proposed_columns") or ()
    if not isinstance(columns, (list, tuple)) or len(columns) > 1:
        return None
    return (item.get("proposed_column"), *columns, item.get("verified_b_column_name"))


def linked_field_pairs(item):
    columns = mapping_columns(item)
    if columns is None:
        return set()
    tables = {
        table.strip().casefold()
        for key in ("proposed_table_ref", "verified_b_table_fqn")
        if isinstance(table := item.get(key), str) and table.strip()
    }
    pairs = set()
    for value in (*columns, item.get("physical_column"), item.get("column")):
        if isinstance(value, str) and value.strip():
            qualifier, _, column = value.strip().strip("`").rpartition(".")
            field = column.strip().casefold()
            pairs.update((field, table) for table in tables)
            if qualifier:
                pairs.add((field, qualifier.casefold()))
    return pairs


def field_table_origins(pairs, field):
    return {origin for column, origin in pairs if column == field.casefold()}


def resolve_field_table(pairs, field, table):
    # Preserve the most specific catalog-qualified name when metadata confirms a table.
    origins = field_table_origins(pairs, field)
    if not origins:
        return table, False
    if not compatible_tables([table, *origins]):
        return None, False
    best = max((table, *sorted(origins)), key=lambda name: (len(name.split(".")), name == table))
    return best, True


def supports_field_table(pairs, field, table):
    # An abbreviation can match two mutually incompatible catalog names.
    resolved, supported = resolve_field_table(pairs, field, table)
    return supported and resolved is not None


def _single_mapping(items):
    fields, tables = set(), set()
    for item in items:
        columns = mapping_columns(item)
        if columns is None:
            return None
        for value in columns:
            if value is None:
                continue
            if not isinstance(value, str) or not re.fullmatch(_REF, token := value.strip("`")):
                return None
            qualifier, _, field = token.rpartition(".")
            fields.add(field.casefold())
            if qualifier:
                tables.add(qualifier)
        for table in (item.get("proposed_table_ref"), item.get("verified_b_table_fqn")):
            if table:
                if not isinstance(table, str) or not re.fullmatch(_REF, table):
                    return None
                tables.add(table)
    if len(fields) != 1 or not compatible_tables(tables):
        return None
    return fields.pop(), max(tables, key=lambda t: (len(t), t), default=None)


def mapping_matches_reference(claim, reference):
    """Each candidate must independently prove the same column and compatible table."""
    table, column = reference.casefold().rsplit(".", 1)
    tables = {table}
    for item in _mapping_items(claim):
        if not _explicit(item):
            if item.get("proposed_table_ref") or item.get("verified_b_table_fqn"):
                return False
            continue
        mapping = _single_mapping((item,))
        if not mapping or mapping[0] != column or not mapping[1]:
            return False
        origin = mapping[1].casefold()
        for name in (origin, item.get("proposed_table_ref"), item.get("verified_b_table_fqn")):
            if name and name.casefold() != table and not name.casefold().endswith("." + table):
                return False
        tables.add(origin)
    return compatible_tables(tables)


def _verified_lines(claim, raw_lines, document_lines, *, public_only=False, source_only=None):
    key = semantic_fingerprint(claim.statement)
    sources = claim.sources if source_only is None else (source_only,)
    for source in sources:
        if public_only and getattr(source, "status", None) not in (None, "MERGED"):
            continue
        if not getattr(source, "fingerprint", None) or not any(
            link.get("fingerprint") == key
            and (not public_only or link.get("status", "MERGED") == "MERGED")
            for link in getattr(source, "rules", ())
        ):
            continue
        anchor = source.anchor
        original = _original(source, raw_lines)
        if not original:
            continue
        sliced = anchor.get("start_offset") is not None or anchor.get("end_offset") is not None
        for number, line in enumerate(original.splitlines(), anchor["start_line"]):
            if sliced and (not raw_lines or line.strip() != raw_lines[number - 1].strip()):
                continue
            span = SourceSpan(
                doc_id=anchor["doc_id"],
                version_id=anchor["version_id"],
                start_line=number,
                end_line=number,
            )
            if document_lines and document_lines.get(number) != span:
                continue
            if (
                anchor["start_line"] != anchor["end_line"]
                and line.strip() not in claim.statement.assertion
                and source_only is None
            ):
                continue
            yield line.strip(), span


def verified_claim_line(claim, source, lines):
    """Resolve a merged claim's complete line, never a substring of its parent."""
    key = semantic_fingerprint(claim.statement)
    links = [link for link in getattr(source, "rules", ()) if link.get("fingerprint") == key]
    if (not lines or len(links) != 1 or links[0].get("status") != "MERGED"
            or getattr(source, "status", None) != "MERGED" or not _original(source, lines)):
        return None
    link = links[0]
    anchor = source.anchor
    if any(anchor.get(k) is not None for k in ("start_offset", "end_offset")):
        return None
    first, last = anchor["start_line"], anchor["end_line"]
    if link.get("source_fingerprint", source.fingerprint) != source.fingerprint:
        return None
    if any(not anchor.get(k) or link.get(k, anchor[k]) != anchor[k]
           for k in ("project_id", "doc_id", "version_id")):
        return None
    quote = link.get("quote")
    if "source_evidence_spans" in link:
        spans = link["source_evidence_spans"]
        if not isinstance(spans, list) or len(spans) != 1 or ("quote" in link and spans != [quote]):
            return None
        quote = spans[0]
    if "quote" not in link and "source_evidence_spans" not in link:
        if first == last:
            quote = lines[first - 1]
        elif "source_evidence_refs" in link:
            quote = claim.statement.assertion
    if not isinstance(quote, str) or not quote.strip():
        return None
    if claim.statement.assertion.strip() not in (quote.strip(), _BULLET.sub("", quote.strip())):
        return None
    matches = [n for n in range(first, last + 1) if lines[n - 1] == quote]
    if len(matches) != 1:
        return None
    number = matches[0]
    if "source_evidence_refs" in link:
        refs = link["source_evidence_refs"]
        if (not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], dict)
                or set(refs[0]) != {"lines"}):
            return None
        bounds = refs[0]["lines"]
        if type(bounds) is int:
            bounds = [bounds, bounds]
        if bounds != [number, number] or any(type(n) is not int for n in bounds):
            return None
    if _indented_code(quote) or _inside_fence(lines, number):
        return None
    if first != last and not (quote.startswith("|") and quote.endswith("|")):
        # Only structurally separate list items can be isolated from prose.
        # Siblings and lead-ins can govern the whole list, even across blank lines.
        if not _BULLET.match(quote):
            return None
        governing = re.compile(
            r"不|未|无效|废止|撤销|作废|失效|取消|仅|只限|条件|限制|除外|除非|禁止|"
            r"上述|以上|以下|下列|前述|其余|[：:]\s*$"
        )
        preceding = next((s for s in reversed(lines[: first - 1]) if s.strip()), "")
        if preceding and not (
            preceding.lstrip().startswith("#")
            or (_BULLET.match(preceding) and not governing.search(preceding))
        ):
            return None
        for n, line in enumerate(lines[first - 1 : last], first):
            if n == number or not line.strip():
                continue
            if not _BULLET.match(line) or governing.search(line):
                return None
        following = next((s for s in lines[last:] if s.strip()), "")
        if following and not (_BULLET.match(following) or following.startswith("#")):
            return None
    return number


TERM_HEADERS = {("说法", "本场景中的含义"), ("术语", "含义"), ("名称", "说明")}


def term_reference(claim):
    """A meaning cell may name one whole qualified column, never embedded prose."""
    rule = claim.statement
    if (rule.statement_type != "definition" or not rule.assertion.startswith("|")
            or rule.formula or rule.conditions or rule.exceptions or len(claim.sources) != 1
            or rule.effective_from or rule.effective_to or has_explicit_mapping(claim)):
        return None
    match = re.fullmatch(
        rf"\|[ \t]*{re.escape(rule.target)}[ \t]*\|[ \t]*(`?)"
        rf"({_NAME}(?:\.{_NAME}){{2,3}})\1[ \t]*\|", rule.assertion,
    )
    return match[2] if match else None


def _raw_field_declaration(line, confirmed=()):
    """Syntactically parse one complete declaration without affirmative proof."""
    text = _BULLET.sub("", line.strip())
    if "|" in text:
        body = text.removeprefix("|").removesuffix("|")
        cells = [c.strip() for c in body.split("|") if c.strip() not in ("", "—", "-")]
        refs, names = [], []
        marked_field = any(re.fullmatch(rf"`{_NAME}`", cell) for cell in cells)
        # A bare word may be either a label or an identifier. Resolve it only
        # with an independently known column in a table-qualified declaration.
        known = {c.casefold() for c in cells if c.casefold() in confirmed}
        inferred = (
            len(known) == 1
            and len(cells) == 3
            and any("." in c and re.fullmatch(_TOKEN, c) for c in cells)
        )
        for cell in cells:
            if (marked_field or (inferred and cell.casefold() not in known)) and re.fullmatch(
                r"[A-Za-z]+", cell
            ):
                names.append(cell)
            elif match := _CELL.fullmatch(cell):
                explanation = cell[match.end(1) :]
                if re.search(r"[A-Za-z]+_[A-Za-z0-9_]+|[=<>]", explanation):
                    return None
                refs.append(match[1].strip("`"))
            else:
                names.append(cell)
        if len(names) > 1 or len(refs) not in (1, 2):
            return None
        if len(refs) == 2:
            fields = [v for v in refs if "." not in v]
            tables = [v for v in refs if "." in v]
            if len(fields) != 1 or len(tables) != 1:
                return None
            return fields[0].casefold(), tables[0], names[0] if names else None
        token, label = refs[0], names[0] if names else None
    elif match := _PAIR.fullmatch(text):
        label, token = match[1].strip(), match[2].strip("`")
    elif match := _REVERSE.fullmatch(text):
        token, label = match[1].strip("`"), (match[2] or match[3]).strip()
    else:
        return None
    table, _, field = token.rpartition(".")
    return field.casefold(), table or None, label


def _field_declaration(line, confirmed=()):
    """Return (column, table, possible label) only with affirmative field proof."""
    confirmed_folded = {c.casefold() for c in confirmed}
    parsed = _raw_field_declaration(line, confirmed_folded)
    if not parsed:
        return None
    field, table, label = parsed
    if not table and field not in confirmed_folded:
        text = _BULLET.sub("", line.strip())
        if not _standalone_field_label(
            label, field, from_pipe="|" in text
        ) and not _flattened_declaration(text):
            return None
    return field, table, label


_ROLE = r"依赖|来源|关联|涉及|引用|筛选|过滤|条件|分组|输出|输入|维度|物理|分区"
_EN_ROLE = (
    r"dependency|dependencies|dependent|source|related|relation|association|associated|involved|"
    r"reference|referenced|filter|filtering|condition|conditional|group|grouping|output|input|"
    r"dimension|dimensional|physical|partition|partitioning"
)
_STRUCTURAL_ROLE = re.compile(
    rf"(?:(?:{_ROLE})?(?:字段|列)|(?:字段|列)(?:{_ROLE}))(?:名称|名)?"
    rf"|(?:(?:{_EN_ROLE})?(?:field|column)|(?:field|column)(?:{_EN_ROLE}))(?:name)?"
)
_GENERIC_LABEL = re.compile(
    r"该字段|此字段|业务名称|列名|未知|未提供|未定义|暂无|无|不适用|待确认|待补充|示例|占位符"
    r"|unknown|none|null|na|tbd|placeholder|undefined",
    re.I,
)
_SQL_CLAUSE = re.compile(
    r"\b(?:(?:select|from|where|having)\s+\w+|(?:inner|left|right|full|cross)\s+join\s+\w+|"
    r"join\s+\w+\s+(?:on|using)\b|(?:group|order|partition)\s+by|"
    r"case\s+when|union\s+(?:all\s+)?select|insert\s+into|delete\s+from|update\s+\w+\s+set|"
    r"(?:create|drop)\s+(?:table|view|index|schema)|limit\s+\d+|is\s+(?:not\s+)?null|"
    r"\w+\s+(?:not\s+)?(?:between\s+\w+\s+and\s+\w+|like\s+\w+))\b",
    re.ASCII,
)
_SAFE_LABEL_TEXT = re.compile(
    r"[^\W_]+(?: +[^\W_]+)*(?:\([^\W_()]+(?: +[^\W_()]+)*\))?"
)
_ASCII_FUNC_CALL = re.compile(r"[a-z_][a-z0-9_]*\s*\(", re.ASCII)


def _structural_caption(text):
    return _STRUCTURAL_ROLE.fullmatch(re.sub(r"[\s_-]+", "", _fold(text)))


_METADATA_KEY_TAIL = re.compile(
    r"(?:^|[\s:：_-])(?:fingerprint|hash|digest|checksum|version|revision|id|uuid|token|type|"
    r"kind|method|mode|status|format|key|tag|slug)$|"
    r"(?:类型|方式|状态|版本号?|指纹|摘要|编号|编码|标识|聚合方式|聚合类型)$"
)
_AGG_METHOD_VALUE = re.compile(r"sum|avg|count|min|max")
_OPAQUE_METADATA_VALUE = re.compile(
    r"(?:fp|fingerprint|hash|digest|checksum|sha\d*|md5)_[a-z0-9]+|"
    r"(?:id|uuid|job|run|build|task|req|trace|ver|rev|rel)_(?:[0-9][a-z0-9]*|[a-f]{3,})|"
    r"v\d+(?:[_.-]\d+)*|[a-f0-9]{8,}"
)
_METADATA_VALUE = re.compile(
    rf"(?:{_AGG_METHOD_VALUE.pattern})|(?:{_OPAQUE_METADATA_VALUE.pattern})"
)
_NON_COLUMN_VALUES = frozenset({"null", "true", "false", "none", "unknown", "na", "tbd"})


def _is_non_column_value(field: str) -> bool:
    return bool(
        _METADATA_VALUE.fullmatch(field)
        or field in _NON_COLUMN_VALUES
        or field.upper() in exp.DataType.Type.__members__
    )


def _standalone_field_label(label, field, *, from_pipe=False):
    # Structural roles can name real columns even when their names resemble metadata.
    if not label:
        return False
    if _structural_caption(_plain_caption(label)):
        return True
    rendered = re.sub(r"\[([^\[\]\r\n]+)\]\([^()\r\n]+\)", r"\1", _rendered(label)).strip()
    caption = _fold(rendered)
    human_word = bool(
        re.search(r"[\u3400-\u9fff]", caption)
        or re.fullmatch(r"[^\W\d_]+(?: +[^\W\d_]+)+", caption)
        or (from_pipe and re.fullmatch(r"[A-Z][a-z]{2,}", rendered))
    )
    return bool(
        not _is_non_column_value(field)
        and not _METADATA_KEY_TAIL.search(caption)
        and _SAFE_LABEL_TEXT.fullmatch(caption)
        and human_word
        and not _SQL_CLAUSE.search(caption)
    )


def _ambiguous_token(token):
    scripts = {unicodedata.name(c, "").split(" ")[0] for c in token if c.isalpha()}
    return bool(scripts & {"CYRILLIC", "GREEK", "ARMENIAN"}) and (
        "LATIN" in scripts or bool(re.fullmatch(_NAME, _fold(token)))
    )


def _competing_row(line, expected, *, table_row, grouping):
    cells = [c.strip() for c in line.strip("|").split("|")]
    if len(cells) < 2:
        return False
    if table_row:
        subject = expected.strip("|").split("|", 1)[0].strip()
        return (
            cells[0].strip("`").casefold() == subject.strip("`").casefold()
            and line.strip("|").strip() != expected.strip("|").strip()
        )
    return (
        grouping and cells[0].strip("`").casefold() == grouping
        and len(cells) >= 3 and line != expected
    )


_GROUPING_PROSE = re.compile(
    rf"维度(?:可拆解性[:：])?\s*(`?)({_NAME})\1\s*可拆(?:（✅）)?，来源为\s*"
    r"(GROUP BY|字段推断)[；，]限制(?:列|栏)?为\s*—(?:，未列出(?:拆解|具体)限制)?。"
    r"(?:原文：\s*(\|[^\r\n]+\|))?"
)


@dataclass(frozen=True)
class GroupingDeclaration:
    field: str
    row: str
    mode: Literal["table", "prose", "explained"]
    explanation: str = ""
    needs_header: bool = False


def _grouping_prose_row(text):
    structured = re.fullmatch(
        rf"维度可拆解性[:：]\s*维度\s+(`?)({_NAME})\1，可拆\s*✅，来源\s+"
        r"(GROUP BY|字段推断)，限制\s*—。?", text,
    ) or re.fullmatch(
        rf"维度可拆解性[:：]\s*(`?)({_NAME})\1\s*可拆，来源为\s*(GROUP BY|字段推断)；"
        r"限制栏(?:为\s*—，未列明限制|未列出限制|为\s*—，限制栏未列出限制)。?", text,
    )
    if structured:
        _, name, source = structured.groups()
        return GroupingDeclaration(name.casefold(), f"| {name} | ✅ | {source} | — |",
                                   "prose", needs_header=True)
    match = _GROUPING_PROSE.fullmatch(text)
    if not match:
        return None
    _, name, source, quoted = match.groups()
    canonical = f"| {name} | ✅ | {source} | — |"
    if quoted and _canonical_capability_row(quoted) != canonical:
        return None
    return GroupingDeclaration(name.casefold(), quoted or canonical, "prose")


def _canonical_capability_row(line):
    match = re.fullmatch(
        rf"\|\s*(`?)({_NAME})\1\s*\|\s*✅\s*\|\s*(GROUP BY|字段推断)\s*\|\s*—\s*\|", line,
    )
    if match:
        return f"| {match[2]} | ✅ | {match[3]} | — |"


def grouping_declaration(rule):
    """Keep the original statement for provenance, isolate the typed row for proof."""
    if rule.statement_type != "definition" or rule.formula:
        return None
    if match := grouping_table_row(rule.assertion):
        return GroupingDeclaration(match[2].casefold(), match[0], "table")
    if prose := _grouping_prose_row(rule.assertion.strip()):
        return prose
    row, sep, explanation = rule.assertion.strip().rpartition("|")
    if not sep or not explanation.strip() or "\n" in row:
        return None
    row += "|"
    if match := re.fullmatch(
        rf"\|\s*(`?)({_NAME})\1\s*\|\s*[✅❌]\s*\|\s*(?:GROUP BY|字段推断)\s*\|"
        r"\s*[^|\r\n]+\s*\|", row,
    ):
        return GroupingDeclaration(match[2].casefold(), row, "explained", explanation)


_OBSERVATION = re.compile(
    r"\|[ \t]*(`?)(?P<field>[a-z_]\w*)\1[ \t]*\|[ \t]*(`?)(?P=field)[ \t]*=[ \t]*"
    r"(?:'[^'|`\r\n=]+'|-?\d+(?:\.\d+)?)\3[ \t]*\|[ \t]*\d+[ \t]*\|[ \t]*"
    r"(?:100(?:\.0+)?|\d{1,2}(?:\.\d+)?)%[ \t]*\|", re.I | re.ASCII,
)


_DICTIONARY_TOKEN = re.compile(
    rf"(?<![\w.])(`?)({_NAME})\1(?![\w.])(?:\s*[（(]([^()（）|]+)[）)])?", re.ASCII,
)


def dictionary_fields(rule):
    """Discover physical members even when a row cannot be safely delivered."""
    if rule.statement_type != "definition" or rule.formula:
        return {}
    text = rule.assertion.strip()
    if not text.startswith("|") or "✅" in text or "❌" in text or _OBSERVATION.fullmatch(text):
        return {}
    cells = [c.strip() for c in text.strip("|").split("|")]
    if len(cells) < 2 or (len(cells) == 2 and any(
        _structural_caption(_plain_caption(c)) for c in cells
    )):
        return {}
    if len(cells) == 2 and _METADATA_KEY_TAIL.search(_fold(cells[0])) and (
        _is_non_column_value(cells[1].strip("`").casefold())
    ):
        return {}
    if len(cells) == 2 and (reverse := _DICTIONARY_TOKEN.fullmatch(cells[1])) and (
        _standalone_field_label(cells[0], reverse[2].casefold(), from_pipe=True)
    ):
        cells.reverse()

    # Discover members before resolving any labels. A malformed key list must
    # still restrict its bare identifiers. References in prose never grant names.
    fields = {}
    declarations = []
    paired = len(cells) % 2 == 0 and all(
        _DICTIONARY_TOKEN.fullmatch(cell) for cell in cells[::2]
    )
    for index, cell in enumerate(cells):
        tokens = list(_DICTIONARY_TOKEN.finditer(cell))
        key = index == 0 or (index % 2 == 0 and index + 1 < len(cells))
        for token in tokens:
            column = token[2].casefold()
            if key or (not _is_non_column_value(column) and (
                token[1] or "_" in column or token[3] or (index % 2 == 0 and token[0] == cell)
            )):
                fields.setdefault(column, set())
        if key and (index == 0 or paired) and tokens and all(
            _DICTIONARY_TOKEN.fullmatch(part.strip()) for part in re.split(r"[、,，;/；]", cell)
        ):
            declarations.append((tokens, cells[index + 1]))

    # A pair may repeat a key. Check each occurrence before merging names.
    for tokens, caption in declarations:
        for token in tokens:
            column = token[2].casefold()
            if len(tokens) == 1 and (paired or not token[3]) and (
                _standalone_field_label(caption, column, from_pipe=True)
            ):
                fields[column].add(caption)
            elif token[3] and (len(tokens) > 1 or len(cells) > 2):
                fields[column].add(token[3].strip())
    return fields


def dictionary_group(rule):
    """Identify a possible collective row. Only a frozen header can authorize it."""
    if rule.statement_type != "definition" or rule.formula:
        return None
    row = re.fullmatch(r"\|?([^|\r\n]+)\|([^|\r\n]+)\|([^|\r\n]+)\|?", rule.assertion.strip())
    if not row:
        return None
    category, fields, detail = (s.strip() for s in row.groups())
    members = [part.strip() for part in re.split(r"[、,，;/；]", fields)]
    if not all(re.fullmatch(rf"(`?){_NAME}\1", member) for member in members):
        return None
    names = {m.strip("`").casefold() for m in members}
    if len(names) < 2 and rule.assertion.count("|") != 4:
        return None
    return category, names, detail


def _safe_catalog_abbreviations(detail: str, restricted_folded: frozenset[str]) -> bool:
    normalized = unicodedata.normalize("NFKC", detail)
    if re.findall(r"[A-Za-z]+", normalized) != re.findall(r"[A-Za-z]+", detail):
        return False
    for clause in normalized.split("、"):
        flag_pair = _FLAG_PAIR.fullmatch(clause)
        for token in re.findall(r"[A-Za-z]+", clause):
            if token.casefold() in restricted_folded or token.upper() in _SQL_LABELS:
                return False
            if not flag_pair and (not token.isupper() or not 2 <= len(token) <= 6):
                return False
    return True


_CATALOG_ARITHMETIC = re.compile(
    r"计算|公式|合计|分子|分母|"
    r"\s/|/\s|[+*=<>^`0-9a-z_−×÷-]"
)
_TAXONOMY = r"(?:维度|度量|分类|类别|类型|字段|属性|分组)-"
_MEASURE_END = re.compile(r"[值额数率量][A-Z]*$")


def _catalog_category(category):
    match = re.fullmatch(
        rf"{_TAXONOMY}([\u3400-\u9fff]{{1,2}})/([\u3400-\u9fff]{{1,4}}|[A-Z]{{2,6}})",
        category,
    )
    if not match or any(
        re.search(r"[率比]$", item) or re.fullmatch(r"[零〇一二三四五六七八九十百千万亿]+", item)
        for item in match.groups()
    ):
        return None
    left, right = match.groups()
    if _MEASURE_END.search(left) and _MEASURE_END.search(right):
        return None
    if len(right) > 2 and not (right.isascii() or _MEASURE_END.search(right)):
        return None
    return category.replace("/", "、")


def _catalog_enumeration(category, detail, member_count):
    from .migration_topics import has_obligation
    if member_count < 2 or re.search(r"[率比]$", category) or has_obligation(detail):
        return None
    original_category = category
    if "/" in category:
        category = _catalog_category(category)
        if not category:
            return None
    elif not re.fullmatch(rf"{_TAXONOMY}[\u3400-\u9fff]+|标志位|其他", category):
        return None
    if _CATALOG_ARITHMETIC.search(category.replace("-", "") + detail):
        return None
    clauses = detail.split("、")
    for index, clause in enumerate(clauses):
        if "/" not in clause or not rule_has_expression(f"{category}：{clause}"):
            continue
        label = r"[\u3400-\u9fff]{1,8}(?:[A-Z]{2,6})?"
        if not re.fullmatch(rf"{label}(?:/{label})+等?", clause):
            return None
        items = clause.removesuffix("等").split("/")
        if any(not item or re.fullmatch(r"[零〇一二三四五六七八九十百千万亿]+", item)
               for item in items):
            return None
        measures = [bool(_MEASURE_END.search(item)) for item in items]
        shared_count = (
            len(items) >= 3 and not any(measures[:-1]) and items[-1].endswith("数")
            and all(len(item) == len(items[-1]) - 1 for item in items[:-1])
        )
        if (
            (len(items) == 2 and not category.startswith("维度-")
             and category not in ("标志位", "其他"))
            or (len(items) == 2 and (len(items[0]) > 2
                                    or len(re.sub(r"[A-Z]+$", "", items[1])) > 4
                                    or any(re.search(r"[率比]$", s) for s in items)))
            or (len(items) > 6 and not shared_count) or all(measures)
            or (any(measures) and not shared_count
                and (len(items) == 2 or not clause.endswith("等")))
        ):
            return None
        clauses[index] = clause.replace("/", "、")
    body = "、".join(clauses)
    rewritten = f"{category}：{body}"
    # A measure before a comma can make the taxonomy dash look like subtraction.
    # Preserve the verified slash header when the public grammar requires it.
    if original_category != category and rule_has_expression(rewritten):
        rewritten = f"{original_category}：{body}"
    return None if rule_has_expression(rewritten) else rewritten


def _fence_states(lines):
    fence = ""
    for raw in lines:
        stripped = raw.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
        elif marker := re.match(r"`{3,}|~{3,}", stripped):
            fence = marker[0]
        yield stripped, bool(fence)


def _inside_fence(lines, number):
    for index, (_, fenced) in enumerate(_fence_states(lines), 1):
        if index == number:
            return fenced
    return False


def dictionary_row_separators(lines, frozen):
    """Index structural continuity only. Sibling cells never reach projection."""
    result = {}
    separator = None
    for number, (line, fenced) in enumerate(_fence_states(lines), 1):
        if fenced or not re.fullmatch(r"\|(?:[^|]+\|){3}", line) or not frozen(number):
            separator = None
        elif re.fullmatch(r"\|(?:\s*:?-+:?\s*\|){3}", line):
            separator = number
        elif separator is not None:
            result[number] = separator
    return result


def project_dictionary_group(
    rule, group, lines, separator, allowed, *, catalog_verified=False,
    restricted_folded: frozenset[str] = frozenset(),
):
    category, members, detail = group
    if (not category or not detail or rule.conditions or rule.exceptions
            or (rule.assertion.count("|") != 4 and not catalog_verified)
            or re.search(r"[`=<>]|[a-zA-Z]+_\w+", category + detail)
            or not separator or separator < 2
            or not allowed(separator) or not allowed(separator - 1)
            or not re.fullmatch(
                r"\|\s*分类\s*\|\s*代表字段\s*\|\s*说明\s*\|", lines[separator - 2].strip()
            )):
        return None
    if catalog_verified and not (
        _safe_catalog_abbreviations(category, restricted_folded)
        and _safe_catalog_abbreviations(detail, restricted_folded)
    ):
        return None
    assertion = f"{category}：{detail}"
    if ARITHMETIC_WORDS.search(assertion):
        return None
    if "/" not in category and not rule_has_expression(assertion):
        return rule.model_copy(update={"assertion": assertion})
    if not catalog_verified or "/" not in assertion:
        return None
    rewritten = _catalog_enumeration(category, detail, len(members))
    if not rewritten:
        return None
    return rule.model_copy(update={"assertion": rewritten})


def dictionary_context(claim, pair):
    rule = claim.statement
    return (
        pair, claim.sources[0].anchor.get("project_id"), rule.business_domain,
        rule.target.casefold(), rule.object.casefold(), rule.applicable_scope,
        rule.effective_from, rule.effective_to,
    )


def label_identity(label: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", label).casefold().split())


def unique_dictionary_label(labels, column, restricted):
    names = labels.get(column, ())
    if len(names) != 1:
        return None
    name = next(iter(names))
    if any(label_identity(name) == label_identity(other)
           for key, values in labels.items() if key != column for other in values):
        return None
    return _safe_label(name, column, name, restricted)


def project_dictionary(rule, fields, labels, restricted):
    """Substitute only complete field tokens with independently verified labels."""
    if len(rule.assertion.splitlines()) != 1 or not rule.assertion.strip().endswith("|"):
        return None
    resolved = {}
    for column in fields:
        name = unique_dictionary_label(labels, column, restricted)
        if not name:
            return None
        resolved[column] = name

    def replace_token(match):
        field = match[2].casefold()
        if field not in resolved:
            return match[0]
        label = resolved[field]
        return label if not match[3] or match[3].strip() == label else label + f"（{match[3]}）"

    def project(value):
        return _DICTIONARY_TOKEN.sub(replace_token, value)

    raw_cells = [c.strip() for c in rule.assertion.strip()[1:-1].split("|")]
    cells = [project(c) for c in raw_cells]
    if len(cells) == 2:
        for index, cell in enumerate(raw_cells):
            token = _DICTIONARY_TOKEN.fullmatch(cell)
            if token and token[3] and resolved.get(token[2].casefold()) == raw_cells[1 - index]:
                cells = [cells[index]]
                break
    if any(not c for c in cells):
        return None
    updates = {"assertion": "；".join(dict.fromkeys(cells))}
    for key in ("conditions", "exceptions"):
        updates[key] = [project(v) for v in getattr(rule, key)]
    for key in ("object", "applicable_scope", "display_label"):
        value = getattr(rule, key) or rule.target
        if (public := project(value)) != value:
            updates[key] = public
    return rule.model_copy(update=updates)


def _indented_code(line):
    return line.startswith(("    ", "\t", " \t", "  \t", "   \t"))


def capability_header(lines, number, allowed, *, explained=False):
    """Verify the enclosing table even when the authenticated excerpt is row-only."""
    start = number - 1
    while start and lines[start - 1].count("|") >= 2:
        start -= 1
    heading = start - 1
    while heading >= 0 and not lines[heading].strip():
        heading -= 1
    titled = heading >= 0 and lines[heading].strip() == "## 维度可拆解性"
    if not explained and not titled:
        return False
    first = heading if titled else start
    if not all(not _indented_code(lines[i]) and allowed(i + 1) for i in range(first, number)):
        return False
    if start == number - 1:
        # A standalone frozen row needs no synthetic header.
        return explained and (number == len(lines) or lines[number].count("|") < 2)
    return bool(
        re.fullmatch(
            r"\|\s*维度\s*\|\s*可拆\s*\|\s*来源\s*\|\s*限制\s*\|", lines[start].strip(),
        )
        and ((not explained and start + 1 == number - 1)
             or re.fullmatch(r"\|(?:\s*:?-{3,}:?\s*\|){4}", lines[start + 1].strip()))
    )


def _consistent_grouping_table(lines, number, field, expected):
    if _indented_code(lines[number - 1]):
        return False

    def cells(line):
        return [label_identity(c.strip().strip("`")) for c in line.strip().strip("|").split("|")]

    reference = cells(expected)
    for step in (-1, 1):
        index = number - 1 + step
        while 0 <= index < len(lines) and lines[index].count("|") >= 2:
            if _indented_code(lines[index]):
                return False
            row = cells(lines[index])
            if (
                len(row) >= 4
                and not all(re.fullmatch(r":?-{3,}:?", c) for c in row if c)
                and row[0] == field
                and row != reference
            ):
                return False
            index += step
    return True


def _caption_roles(line):
    # Qualifiers belong to the section, not the identity of a dependency caption.
    unqualified = re.sub(
        r"^(?:时间|日期|(?:time|date|temporal)[ _-]+)(?=依赖|depend)", "",
        _BULLET.sub("", line.strip()), flags=re.I,
    )
    for key, _ in _caption_fields(unqualified):
        if re.search(r"依赖|dependenc(?:y|ies)|dependent", key):
            yield "dependency"
        else:
            yield key


def verified_declaration_lines(claim, raw_lines, document_lines, *, table_row=False, grouping=None):
    """Match the complete assertion within one frozen source, never across excerpts."""
    expected = [s.strip() for s in claim.statement.assertion.splitlines() if s.strip()]
    prose_row = None
    if grouping and (declaration := grouping_declaration(claim.statement)):
        if declaration.mode in ("prose", "explained") and len(claim.sources) != 1:
            return
        if declaration.mode == "prose":
            prose_row = declaration.row
        if declaration.mode == "table":
            # A header-inclusive declaration must cover exactly one complete frozen table span.
            if len(claim.sources) != 1:
                return
            source = claim.sources[0]
            rows = list(_verified_lines(
                claim, raw_lines, document_lines, public_only=True, source_only=source,
            ))
            if (raw_lines and len(rows) == len(expected)
                    and all(not _indented_code(raw_lines[span.start_line - 1]) for _, span in rows)
                    and _original(source, raw_lines) == claim.statement.assertion
                    and [line for line, _ in rows] == expected
                    and not _inside_fence(raw_lines, rows[0][1].start_line)):
                before = rows[0][1].start_line - 2
                after = rows[-1][1].start_line
                if any(
                    0 <= index < len(raw_lines) and raw_lines[index].count("|") >= 2
                    for index in (before, after)
                ):
                    return
                yield tuple(span.start_line for _, span in rows)
            return
        expected = [declaration.row]
    if not expected or not raw_lines:
        return

    flattened = None
    if not (table_row or grouping) and len(expected) == 1:
        flattened = _flattened_declaration(_BULLET.sub("", expected[0]))
        if flattened:
            expected = list(flattened)

    def _complete_bullet_item(number):
        for index in range(number, len(raw_lines)):
            raw = raw_lines[index]
            following = raw.strip()
            if following:
                return not raw.startswith((" ", "\t")) or bool(
                    _BULLET.match(following) or re.match(r"#{1,6}\s|\|", following)
                )
        return True

    collective = table_row and dictionary_group(claim.statement)

    def matches(line, asserted, number):
        if collective:
            if not (line.startswith("|") and line.endswith("|") and line.count("|") == 4):
                return False
            # Only trim padding adjacent to an omitted pipe.
            return asserted in (
                line, line[1:].lstrip(" \t"), line[:-1].rstrip(" \t"),
                line[1:-1].strip(" \t"),
            )
        if flattened and asserted == expected[0]:
            # The claim may omit the Markdown level, but the source must be a heading.
            if not asserted.startswith("#"):
                if line == asserted == "时间语义":
                    return True
                return bool(presentation_heading(line, structural=True)) and (
                    line.split(maxsplit=1)[1] == asserted
                )
            return line == asserted
        if line == asserted:
            if not (table_row or grouping) and _BULLET.match(line):
                return _complete_bullet_item(number)
            return True
        if (
            table_row or grouping or _BULLET.match(asserted)
            or _BULLET.sub("", line) != asserted
        ):
            return False
        # A dropped marker must still account for the whole list item in the frozen doc.
        return _complete_bullet_item(number)

    locations = set()
    captions = set()
    if not (table_row or grouping):
        captions = set(_caption_roles(expected[-1]))
    for source in claim.sources:
        verified = _verified_lines(
            claim, raw_lines, document_lines, public_only=True, source_only=source
        )
        matched = []
        for line, span in verified:
            if not line:
                continue
            number = span.start_line
            if prose_row:
                if "原文：" not in claim.statement.assertion:
                    line = _canonical_capability_row(line) or line
            elif grouping and line == claim.statement.assertion.strip():
                line = expected[0]
            if captions and not matches(line, expected[-1], number) and any(
                key in captions for key in _caption_roles(line)
            ):
                return
            if (table_row or grouping) and _competing_row(
                line, expected[0], table_row=table_row, grouping=grouping
            ):
                return
            if matched and number != matched[-1] + 1 and (
                flattened or any(s.strip() for s in raw_lines[matched[-1]:number - 1])
            ):
                matched.clear()
            if table_row and line.startswith("|") and line.endswith("|") and line.count("|") == 3:
                if line[1:-1].strip() == expected[0]:
                    line = expected[0]
            if not matches(line, expected[len(matched)], number):
                matched.clear()
                if not matches(line, expected[0], number):
                    continue
            matched.append(number)
            if len(matched) == len(expected):
                if grouping and (
                    _inside_fence(raw_lines, number)
                    or not _consistent_grouping_table(raw_lines, number, grouping, expected[0])
                ):
                    return
                locations.add(tuple(matched))
                matched.clear()
    if flattened and flattened[0] == "时间语义":
        for location in locations:
            start, end = location[0], location[-1]
            if (len(location) != 2 or _inside_fence(raw_lines, start)
                    or raw_lines[end - 1].strip() != "- " + flattened[1]):
                return
    if "dependency" in captions:
        for location in locations:
            start, end = location[0], location[-1]
            for raw in raw_lines[end:]:
                if re.match(r"#{1,6}\s", raw.strip()):
                    break
                if "dependency" in _caption_roles(raw):
                    return
            for raw in reversed(raw_lines[: start - 1]):
                if re.match(r"#{1,6}\s", raw.strip()):
                    break
                if "dependency" in _caption_roles(raw):
                    return
    yield from locations


_HEADING_QUALIFIER = re.compile(
    r"[()（）,，;；:：?!？！\d=<>]|"
    r"(?:仅|只|排|除|剔|去|滤|筛|条|如|若|当|否|不|未|无|非|勿|莫|限|禁|"
    r"\b(?:only|except|exclude|without|if|when|unless|where|filter|not|no)\b)",
    re.I,
)


def presentation_heading(line, *, structural=False):
    match = re.fullmatch(r"(#{1,6})[ \t]+([^\W_]+(?:[ \t]+[^\W_]+)*)", line.strip())
    if not match:
        return None
    title = match[2]
    folded = _fold(title)
    if (
        _HEADING_QUALIFIER.search(folded)
        or rule_has_expression(title)
        or re.search(
            r"必须|需要|包含|适用|范围|默认|强制|满足|针对|按|大于|小于|等于|"
            r"\b(?:must|required|include[ds]?|excluding|excluded|filters?|filtered|conditions?|"
            r"scope|for|unless|never|select|having|between|and|or|excepting|without|limited)\b",
            folded,
        )
    ):
        return False
    if not structural:
        return True
    # An arbitrary noun phrase may designate a separate business scope. Only
    # structural terms can establish equivalence across different scope titles.
    return all(_SECTION_TERM.fullmatch(word) for word in folded.split())


_SECTION_TERM = re.compile(
    r"(?:时间|日期|字段|维度|分组|依赖|聚合|计算|指标|公式|来源|表|数据|列|语义|"
    r"可拆解性|可用性|能力|说明|定义|方式|信息|元数据|表达式)+|"
    r"time|date|temporal|fields?|columns?|dependencies|dependency|dimensions?|"
    r"grouping|capabilities|capability|semantics|metadata|summary|formula|source|"
    r"tables?|aggregation|calculation|expressions?|description|definitions?|details|support"
)


def _plain_caption(text):
    return re.sub(r"[*_`~]+", "", _rendered(text)).strip()


def _flattened_declaration(line):
    if temporal := re.fullmatch(rf"时间语义(?:的|：)\s*(依赖字段[:：]\s*`{_NAME}`)", line):
        return "时间语义", temporal[1]
    pair = re.fullmatch(
        rf"(.+?)[:：][ \t]*(?:`{_NAME}`|{_NAME})(?:[ \t]*[,，、/][ \t]*(?:`{_NAME}`|{_NAME}))*",
        line,
    )
    if not pair or _structural_caption(pair[1]):
        return None
    # Bound role scanning to the trailing caption window to avoid quadratic work.
    head = pair[1]
    start = max(0, len(head) - 64)
    for separator in re.finditer(r"[ \t]*[:：;；—|\-][ \t]*|[ \t]+|(?=依赖字段$)", head[start:]):
        sep_start = start + separator.start()
        sep_end = start + separator.end()
        role = _BULLET.sub("", head[sep_end:].strip())
        if not _structural_caption(role):
            continue
        heading = line[:sep_start].strip()
        if not heading:
            continue
        marked = heading if heading.startswith("#") else f"# {heading}"
        if presentation_heading(marked, structural=True):
            return heading, _BULLET.sub("", line[sep_end:].strip())
    return None


def _caption_fields(line, *, allow_flattened=True):
    text = _BULLET.sub("", line.strip())
    if allow_flattened and (parts := _flattened_declaration(text)):
        text = parts[1]
    if "|" in text:
        cells = [cell.strip() for cell in text.removeprefix("|").removesuffix("|").split("|")]
        if len(cells) == 2:
            for caption, value in (cells, cells[::-1]):
                if key := _structural_caption(_plain_caption(caption)):
                    yield key[0], value
    if pair := re.fullmatch(r"(.+?)\s*(?:[:：为是]|\bis\b)\s*(.+)", text, re.I):
        if key := _structural_caption(_plain_caption(pair[1])):
            yield key[0], pair[2]
    elif reverse := re.fullmatch(rf"({_TOKEN})\s*(?:（([^（）]+)）|\(([^()]+)\))", text):
        if key := _structural_caption(_plain_caption(reverse[2] or reverse[3])):
            yield key[0], reverse[1]


def declared_identifiers(rule):
    """Discovery is deliberately independent of heading, ownership and proof."""
    if rule.statement_type == "boundary":
        for line in rule.assertion.splitlines():
            if row := re.match(rf"\s*\|\s*`?({_NAME})`?\s*\|\s*[✅❌]", line):
                yield row[1].casefold()
        return
    if rule.statement_type != "definition":
        return
    for line in rule.assertion.splitlines():
        emitted = False
        for _, value in _caption_fields(line):
            for token in re.findall(_REF, _rendered(value)):
                for part in token.casefold().split("."):
                    emitted = True
                    yield part
        if "|" in line:
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) > 2 and any(_structural_caption(_plain_caption(cell)) for cell in cells):
                for cell in cells:
                    if not _structural_caption(_plain_caption(cell)) and re.fullmatch(_TOKEN, cell):
                        for part in cell.strip("`").casefold().split("."):
                            emitted = True
                            yield part
        if row := re.match(rf"\s*\|\s*`?({_NAME})`?\s*\|\s*[✅❌]", line):
            emitted = True
            yield row[1].casefold()
        # Retain broad disclosure discovery for plausible physical identifiers that
        # lack affirmative proof to bind a variant column.
        if not emitted and (parsed := _raw_field_declaration(line)) and not _field_declaration(
            line
        ):
            field, table, _ = parsed
            if table:
                yield from table.casefold().split(".")
                yield field
            elif not _is_non_column_value(field):
                yield field


def structural_field(rule):
    if (
        rule.statement_type != "definition"
        or rule.formula
        or rule.conditions
        or rule.exceptions
        or rule.effective_from
        or rule.effective_to
    ):
        return None
    lines = [line.strip() for line in rule.assertion.splitlines() if line.strip()]
    allow_flattened = len(lines) == 1
    if len(lines) == 2 and presentation_heading(lines[0], structural=True):
        lines = lines[1:]
    if len(lines) != 1:
        return None
    values = [value for _, value in _caption_fields(lines[0], allow_flattened=allow_flattened)]
    if len(values) == 1 and re.fullmatch(rf"`{_NAME}`|{_NAME}", values[0]):
        return values[0].strip("`").casefold()
    return None


_PARTITION_LABEL = "分区字段"


def _safe_label(value, field, source, restricted, *, partition_proven=False):
    if not value:
        return None
    # The general prose SQL detector treats isolated LIKE and BETWEEN as operators.
    # Labels have a narrower grammar below, with contextual checks after folding.
    prose = project_public_prose(
        value, source_text=source, restricted_identifiers=(*restricted, field), strict_sql=False
    )
    if not prose:
        return None
    label = prose.text
    normalized = unicodedata.normalize("NFKC", label)
    folded = _fold(normalized)
    if (
        (_structural_caption(normalized) and not (partition_proven and label == _PARTITION_LABEL))
        or _GENERIC_LABEL.fullmatch("".join(folded.split()))
        or _SQL_CLAUSE.search(folded)
        or _ASCII_FUNC_CALL.search(folded)
        or any(_ambiguous_token(token) for token in normalized.split())
        or not _SAFE_LABEL_TEXT.fullmatch(normalized)
        or not any(c.isalpha() for c in normalized)
        or (re.fullmatch(_NAME, normalized) and not normalized.isalpha())
    ):
        return None
    return label


def _column_comments(metadata):
    for key in ("column_business_comment", "column_comment", "comment"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            yield value.strip()


def claims_partition_label(metadata):
    return any(
        key[0] == _PARTITION_LABEL
        for value in _column_comments(metadata)
        if (key := _structural_caption(_plain_caption(value)))
    )


def pinned_column_label(metadata, field, restricted):
    for value in _column_comments(metadata):
        normalized = unicodedata.normalize("NFKC", value)
        # A single unmarked SQL identifier is insufficient evidence in free-form comments.
        # The pin contains normalized ASCII identifiers. Intersect once per comment
        # instead of scanning the table's entire column list for every column.
        if re.fullmatch(_NAME, _fold(normalized)) or identifier_tokens(value) & restricted:
            continue
        if label := _safe_label(value, field, "", ()):
            return label
    return None


def _claim_labels(claim, raw_lines, document_lines, restricted, confirmed=()):
    rule = claim.statement
    if rule.statement_type not in ("definition", "filter", "boundary"):
        return
    items = list(_mapping_items(claim))
    if any(item.get("physical_mapping_blocked") for item in items):
        return
    lines = list(_verified_lines(claim, raw_lines, document_lines, public_only=True))
    if not lines:
        return
    key = semantic_fingerprint(rule)
    mapping = None
    if any(map(_explicit, items)):
        if not (mapping := _single_mapping(items)):
            return
        field, table = mapping
        source = "\n".join(line for line, _ in lines)
        if "|" not in source:
            for value in (rule.object, rule.display_label, rule.target):
                if label := _safe_label(value, field, source, restricted):
                    yield FieldLabelEvidence(field, label, table, tuple(s for _, s in lines), key)
                    return
            return
        # A row must prove its own label and agree with the explicit mapping.
        confirmed = {field}
    linked_pairs = {pair for item in items for pair in linked_field_pairs(item)}
    confirmed = set(confirmed) | {column for column, _ in linked_pairs}
    asserted = f"{rule.assertion}\n{rule.object or ''}".casefold()
    for line, span in lines:
        if declaration := _field_declaration(line, confirmed):
            field, table, name = declaration
            if mapping:
                mapped_field, mapped_table = mapping
                if field != mapped_field or "|" not in line:
                    continue
                if table and mapped_table and not _same_table(table, mapped_table):
                    continue
                table = mapped_table or table
            if table and linked_pairs and not supports_field_table(linked_pairs, field, table):
                continue
            if not re.search(rf"(?<!\w){re.escape(field)}(?!\w)", asserted, re.ASCII):
                continue
            label = _safe_label(name, field, line, restricted)
            if label and label.casefold() in asserted:
                yield FieldLabelEvidence(field, label, table, (span,), key)


def verified_field_labels(
    claims: Sequence[Any],
    *,
    document_text: str = "",
    document_lines: Mapping[int, SourceSpan] = {},
    restricted_identifiers: Collection[str] = (),
) -> tuple[FieldLabelEvidence, ...]:
    raw_lines = document_text.splitlines()
    return tuple(
        label
        for claim in claims
        for label in _claim_labels(claim, raw_lines, document_lines, restricted_identifiers)
    )


@dataclass
class PublicFieldResolver:
    candidate: Any
    labels: Sequence[FieldLabelEvidence]
    document_names: Mapping[str, str]
    document_lines: Sequence[str]
    restricted: Collection[str]
    catalog: Any
    used: dict[str, str] = field(default_factory=dict)
    standalone: tuple[Any, str] | None = None

    @property
    def _sources(self):
        return (self.standalone[1],) if self.standalone else self.candidate.evidence.source_tables

    def resolve(
        self, reference: str, *, legacy_fallback=False, allow_partition_fallback=True
    ) -> str | None:
        qualifier, _, name = reference.replace('"', "").replace("`", "").casefold().rpartition(".")
        if not name or (qualifier and not compatible_tables([*self._sources, qualifier])):
            return None
        if any(item.field.casefold() == name for item in self.labels):
            item = resolve_public_field(
                reference,
                candidate=self.candidate,
                labels=self.labels,
                restricted_identifiers=self.restricted,
            )
            label = item.label if item else None
        else:
            pinned = self._pinned_column_label(name, qualifier)
            if pinned:
                label = _safe_label(pinned, name, "", self.restricted)
            else:
                label = (
                    _safe_label(
                        self.document_names.get(name), name, self.document_lines, self.restricted
                    )
                    if legacy_fallback and not self._has_pinned_labels()
                    else None
                )
                if (
                    not label
                    and allow_partition_fallback
                    and self._pinned_partition(name, qualifier)
                ):
                    label = _safe_label(
                        _PARTITION_LABEL, name, "", self.restricted, partition_proven=True
                    )
        if not label:
            return None
        key = label_identity(label)
        return label if self.used.setdefault(key, name) == name else None

    def _has_pinned_labels(self) -> bool:
        from .sql_variant_admission import PinnedTableProof

        if not self.catalog:
            return False
        for source in self._sources:
            for table in self.catalog.table_candidates(source):
                if isinstance(table, PinnedTableProof) and table.has_column_labels():
                    return True
        return False

    def _pinned_column_label(self, name, qualifier):
        table = self.pinned_table(qualifier)
        if not table:
            return None
        if (label := table.column_label(name)) and label != _PARTITION_LABEL:
            return label
        return None

    def _pinned_partition(self, name, qualifier):
        table = self.pinned_table(qualifier)
        return bool(
            table
            and name == table.unique_partition_column()
            and not table.has_partition_label_conflict(name)
            and not self._document_partition_conflict(name)
        )

    def _pinned(self, name, qualifier):
        if label := self._pinned_column_label(name, qualifier):
            return label
        return _PARTITION_LABEL if self._pinned_partition(name, qualifier) else None

    def _document_partition_conflict(self, name):
        # Structural declarations can veto a role even though they cannot supply prose.
        for line in self.document_lines:
            for caption, value in _caption_fields(line):
                if caption == _PARTITION_LABEL and re.fullmatch(_TOKEN, value):
                    if value.strip("`").casefold().split(".")[-1] != name:
                        return True
        return False

    def pinned_table(self, qualifier=""):
        from .sql_variant_admission import PinnedTableProof

        sources = self._sources
        claim = self.standalone[0] if self.standalone else self.candidate.claim
        if not self.catalog or not sources or not compatible_tables(sources):
            return None
        tables = [self.catalog.resolve_table(source) for source in sources]
        if not all(isinstance(t, PinnedTableProof) for t in tables):
            return None
        table = tables[0]
        if (
            any(t.table_fqn != table.table_fqn for t in tables)
            or table.snapshot_ref != self.catalog.b_snapshot_ref
            or not table.project_id
            or table.project_id != self.catalog.project_id
            or (qualifier and not _same_table(qualifier, table.table_fqn))
            or any(
                s.anchor.get("project_id") != table.project_id for s in claim.sources
            )
        ):
            return None
        return table


def resolve_public_field(
    fact: FilterFact | str,
    *,
    candidate: Any,
    labels: Sequence[FieldLabelEvidence],
    restricted_identifiers: Collection[str] = (),
) -> FieldLabelEvidence | None:
    reference = fact if isinstance(fact, str) else fact.field_name
    field = reference.split(".")[-1].strip('"`').casefold()
    tables = candidate.evidence.source_tables
    matches = [item for item in labels if item.field.casefold() == field]
    specific = [
        item for item in matches if item.table and any(_same_table(item.table, t) for t in tables)
    ]
    if not compatible_tables([*tables, *(item.table for item in specific)]):
        return None
    matches = specific or [item for item in matches if item.table is None]
    normalized = {label_identity(item.label) for item in matches}
    restricted = candidate_identifiers(
        candidate.evidence, getattr(candidate, "contributions", ())
    ).union(restricted_identifiers)
    if len(normalized) != 1 or not all(
        _safe_label(m.label, field, "", restricted) for m in matches
    ):
        return None
    spans = {tuple(s.model_dump().values()): s for item in matches for s in item.spans}
    return replace(matches[0], spans=tuple(spans.values()))
