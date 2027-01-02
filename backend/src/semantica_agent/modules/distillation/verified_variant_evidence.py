"""Compose SQL variants only from frozen, independently verified claim fragments."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from enum import StrEnum

from sqlglot import exp

from .evidence_identity import Rule, overlaps, semantic_fingerprint
from .field_label_evidence import (
    _TOKEN,
    FieldLabelEvidence,
    _claim_labels,
    _field_declaration,
    _original,
    _safe_label,
    _same_table,
    _verified_lines,
    candidate_identifiers,
    compatible_tables,
    field_table_origins,
    has_explicit_mapping,
    linked_candidates,
    linked_field_pairs,
    resolve_field_table,
    supports_field_table,
)
from .filter_facts import conflicting_filter_labels, is_filter_role_label, make_filter_fact
from .formula_syntax import split_top_level_assignment
from .public_projection import project_public_prose
from .semantic_verify import (
    _formula_grounding,
    _FormulaGrounding,
    _grounded_filter_expression,
    _grounded_formula_expression,
    _has_continuation_after,
    _is_required_predicate,
    _parse_doris,
)
from .sql_variant_admission import (
    SqlVariantEvidence,
    _canonical_filter_list,
    is_sql_metric_expression,
)
from .sql_variant_plan import (
    _BULLET,
    _EXCLUSION_CUE,
    _FIELDS,
    _IDENTIFIER,
    _TABLES,
    VariantCandidate,
    VariantRow,
    _apply_structured_filters,
    _cells,
    _column,
    _composite_heading_path,
    _dimension_row,
    _document,
    _document_rows,
    _equivalent_formula_groups,
    _filter_row,
    _grain,
    _normalize_exploratory_cell,
    _presentation_peer,
    _requires_heading_proof,
    _sections,
    _separator,
    _unsettled,
    _unwrap_cell,
)
from .topic_evidence import SourceSpan

_QUALIFIED = re.compile(rf"(?<![\w.]){_IDENTIFIER}(?:\.{_IDENTIFIER}){{1,2}}(?![\w.])", re.ASCII)
_NEGATIVE = re.compile(
    r"不|禁|勿|非|未|无|排除|除外|剔除|去除|去掉|过滤掉|忽略|❌|\b(?:not|except|exclud\w*|forbid\w*|"
    r"prohibit\w*|disallow\w*|disabl\w*|deny|denied|never|don['’]t|cannot|can['’]t|without|"
    r"instead\s+of|rather\s+than|unlike|avoid|omit\w*|drop\w*|ignore\w*|no)\b",
    re.I | re.ASCII,
)
_TABLE_HEAD = r"(?:表名?|\b(?:from|join|table)\b)\s*(?:[:：为是=]\s*)?"
_TABLE_PREFIX = re.compile(_TABLE_HEAD + r"`?$", re.I)
_STANDALONE_TABLE = re.compile(_TABLE_HEAD + rf"(`?)({_QUALIFIED.pattern})\1", re.I | re.ASCII)
_GRAIN = re.compile(r"(?:粒度|主键|\bgrain\b|\bprimary\s+key\b)\s*(?:为|是|[:：=])?\s*(.*)$", re.I)
_GROUP = re.compile(
    rf"(?:\bGROUP\s+BY\s+|可拆解(?:维度|字段|列)?\s*[:：为]\s*)`?({_IDENTIFIER})`?\s*$",
    re.I | re.ASCII,
)
_ROLE_CUE = re.compile(r"时间|日期|分区|\b(?:time|date|timestamp|partition)\b", re.I)
_QUALIFICATION = re.compile(
    r"仅|限|必须|除外|才可|前提|若|否则|当且仅当|条件|过滤|只计|只含|只取|只看|只统计|"
    r"只适用|满足|大于|小于|等于|至少|至多|排除|[=<>≤≥≠]|"
    r"\b(?:only|if|unless|must|except|when|required|restricted|limited|where|filter)\b",
    re.I | re.ASCII,
)
_DECL_ASSIGN = re.compile(
    r"((?:粒度|主键|表名?|\b(?:grain|primary\s+key|from|join|table)\b)\s*)=(?!=)",
    re.I,
)
_RESTRICTION_FIELD_TAG = re.compile(rf"(.+?)\s*[:：]\s*({_TOKEN})[。.]?")


def _has_qualification(text: str) -> bool:
    return bool(_QUALIFICATION.search(_DECL_ASSIGN.sub(r"\1：", text)))


def _is_dated_field_declaration(text: str) -> bool:
    text = _declaration_text(text)
    declaration = _field_declaration(text)
    if not declaration:
        return False
    _, table, _ = declaration
    return not (
        table and (table + ".") in text and _TABLE_PREFIX.search(text.split(table + ".")[0])
    )


_PIN = re.compile(r"L(\d+)(?:-L\1)?")


class ContributionKind(StrEnum):
    SOURCE_TABLE = "source_table"
    SOURCE_COLUMN = "source_column"
    FIELD_LABEL = "field_label"
    TIME_ROLE = "time_role"
    GRAIN = "grain"
    FILTER = "filter"
    DIMENSION = "dimension"
    EXCEPTION = "exception"
    DESCRIPTIVE = "descriptive"


class DeliveryKind(StrEnum):
    STRUCTURED_ASSET = "structured_asset"
    TOPIC_PARAGRAPH = "topic_paragraph"
    PRIVATE_BINDING_EVIDENCE = "private_binding_evidence"
    EXECUTION_OBLIGATION = "execution_obligation"


@dataclass(frozen=True)
class VerifiedContribution:
    kind: ContributionKind
    delivery: DeliveryKind
    claim_fingerprint: str
    spans: tuple[SourceSpan, ...]
    field: str | None = None
    table: str | None = None
    public_text: str | None = None


def _contains(text, name):
    return re.search(rf"(?<![\w.]){re.escape(name)}(?![\w.])", text, re.ASCII) is not None


@dataclass(frozen=True)
class _LinkedEvidence:
    tables: set[str]
    blocked: set[str]
    has_blocked: bool
    pairs: set[tuple[str, str]]


def _linked_evidence(source, rule) -> _LinkedEvidence:
    linked, blocked, pairs = set(), set(), set()
    has_blocked = False
    for item in linked_candidates(source, rule):
        item_tables = {
            table.casefold()
            for name in ("proposed_table_ref", "verified_b_table_fqn")
            if isinstance(table := item.get(name), str) and table.strip()
        }
        if item.get("physical_mapping_blocked"):
            has_blocked = True
            blocked.update(item_tables)
            continue
        linked.update(item_tables)
        pairs.update(linked_field_pairs(item))
    allowed_tables = linked - blocked
    allowed_pairs = {(f, t) for f, t in pairs if t not in blocked}
    return _LinkedEvidence(allowed_tables, blocked, has_blocked, allowed_pairs)


def _linked_tables(source, rule):
    info = _linked_evidence(source, rule)
    return info.tables, info.blocked, info.has_blocked


def _declaration_text(text):
    """Normalize only complete two-cell declarations, never a field mapping row."""
    cells = _cells(text)
    if len(cells) == 2:
        key, value = cells
        grain = _GRAIN.fullmatch(key)
        if _TABLE_PREFIX.fullmatch(key) or _GRAIN_KEY.fullmatch(key) or (grain and not grain[1]):
            return f"{key}: {value}"
    return text


def _terminal_punctuation(text, *, table=False):
    return re.sub(r"[.。;；,，]$" if table else r"[.。;；]$", "", text.strip())


def _source_tables(text, full_line, *args, **kwargs):
    tables = _tables(text, *args, **kwargs)
    if text == full_line:
        yield from tables
        return
    complete = set(_tables(full_line, *args, **kwargs, original=True))
    yield from (table for table in tables if table in complete)


def _tables(text, statements, linked, blocked, *, section=False, has_blocked=False,
            original=False):
    text = _terminal_punctuation(_declaration_text(text), table=True)
    statements = [_terminal_punctuation(_declaration_text(s), table=True) for s in statements]
    if _NEGATIVE.search(text) or any(_NEGATIVE.search(s) for s in statements):
        return
    for match in _QUALIFIED.finditer(text):
        table = match.group()
        if table.casefold() in blocked or f"'{table}'" in text or f'"{table}"' in text:
            continue
        if table.casefold() in linked:
            yield table
        elif not has_blocked and any(_contains(s, table) for s in statements) and (
            _TABLE_PREFIX.search(text[:match.start()])
            or (
                (section or _BULLET.match(text.strip()))
                and _unwrap_cell(_BULLET.sub("", text.strip())) == table
            )
            or ((text == table or (original and text.startswith(f"`{table}` "))) and any(
                _TABLE_PREFIX.search(s.split(table)[0]) for s in statements if table in s
            ))
        ):
            yield table


_GRAIN_CLAUSE_SPLIT = re.compile(
    r"[。;；]|，\s*(?![`A-Za-z0-9_+\-*/%,，、\s]|(?:和|与|及|以及|加|并|另|或|待)|$)"
)


_GRAIN_KEY = re.compile(
    r"(?:业务|数据|明细|统计|主键|主|物理)?粒度(?:字段)?|(?:primary\s+)?grain", re.I
)
_GRAIN_DECLARATION = re.compile(rf"(?:{_GRAIN_KEY.pattern})\s*[:：]\s*(.*)", re.I)
_GRAIN_NOTE = r"(?:不保证(?:物理)?唯一(?:性)?|需检查重复)"
_GRAIN_SUFFIX = re.compile(
    rf"(?:\s*(?:[,，;；]\s*{_GRAIN_NOTE}|（{_GRAIN_NOTE}）|\({_GRAIN_NOTE}\)))+$"
)
_GRAIN_NAME = rf"(?:`{_IDENTIFIER}`|{_IDENTIFIER})"
_GRAIN_NAMES = re.compile(rf"{_GRAIN_NAME}(?:\s*[,，、]\s*{_GRAIN_NAME})*")
_GRAIN_COMPOSITE = re.compile(rf"按\s*\(({_GRAIN_NAMES.pattern})\)\s*唯一[。.]?")
_GRAIN_DESCRIPTION = re.compile(
    r"(?:(?:每行|一行)(?:代表|表示|对应)|(?:每行|一行)(?:代表|表示|对应)?(?:单条|一条|一个|单个)|"
    r"(?:单条|一条|一个|单个)?(?:记录|明细项?|数据项|实体|对象))"
    r"(?:(?:单条|一条|一个|单个)?(?:记录|明细项?|数据项|实体|对象))?"
    r"\s*(?:（([^（）]+)）|\(([^()]+)\)|(`[^`]+`))"
)


def _grain_clause(text, cell=False):
    text = _declaration_text(text)
    clause = _BULLET.sub("", text.strip())
    if re.search(r"分区\s*(?:字段|粒度)", clause) and not _GRAIN_DECLARATION.fullmatch(clause):
        return None
    declaration = _GRAIN_DECLARATION.fullmatch(clause)
    if composite := _GRAIN_COMPOSITE.fullmatch(clause):
        value = composite[1]
    elif declaration and not (
        re.search(r"[；;]", declaration[1])
        and not re.search(
            rf"[；;]\s*(?:(?:来源表|数据表)\s*[:：]?\s*`?\w+\.|{_GRAIN_NOTE})",
            declaration[1],
        )
    ):
        # Only a separate source declaration or uniqueness note can follow a complete inline key.
        value = re.split(
            r"[；;]\s*(?=(?:来源表|数据表)\s*[:：]?\s*`?\w+\.)", declaration[1], maxsplit=1
        )[0]
        value = _GRAIN_SUFFIX.sub("", _terminal_punctuation(value)).strip()
        if _NEGATIVE.search(value):
            return None
        if description := _GRAIN_DESCRIPTION.fullmatch(value):
            value = next(part.strip() for part in description.groups() if part)
            if not re.fullmatch(_GRAIN_NAME, value):
                return []
        elif value.startswith("(") and value.endswith(")"):
            value = value[1:-1].strip()
        elif re.fullmatch(rf"{_GRAIN_NAME}(?:\s*\+\s*{_GRAIN_NAME})+", value):
            value = value.replace("+", ",")
    elif _NEGATIVE.search(text):
        return None
    elif match := _GRAIN.search(text):
        value = _GRAIN_CLAUSE_SPLIT.split(match[1], 1)[0].strip()
        # A dangling list separator in prose is still an incomplete composite.
        if value.endswith((",", "，")):
            return []
        value = _terminal_punctuation(value)
        if value.startswith("(") and value.endswith(")"):
            value = value[1:-1]
    elif cell:
        value = _BULLET.sub("", text.strip()).strip("|").strip()
    else:
        return None
    # An empty list means an explicit but incomplete declaration. Never consume a prefix.
    if not _GRAIN_NAMES.fullmatch(value):
        return []
    return _grain({}, value)[0]


def _source_grain(text, cell, full_line):
    names = _grain_clause(text, cell)
    if names and text != full_line and _grain_clause(full_line, cell) != names:
        return []
    return names


def _dimension(number, text, assertion, *, placeholder=False):
    if _NEGATIVE.search(text) or _NEGATIVE.search(assertion):
        return None
    cells = _cells(text)
    row = _dimension_row(number, [], cells)
    if placeholder and cells[1:3] == ["✅", "字段推断"]:
        row = VariantRow(number, cells, dimension=cells[0])
    if row and re.fullmatch(_IDENTIFIER, row.dimension) and _contains(assertion, row.dimension):
        return row
    if (match := _GROUP.search(text)) and _contains(assertion, match[1]):
        return VariantRow(number, [text], dimension=match[1])
    return None


def _plain_predicate(text):
    value = _unwrap_cell(_BULLET.sub("", text.strip()))
    value = re.sub(r"^(?:WHERE|AND|OR)\s+", "", value, flags=re.I)
    return value if _is_required_predicate(value) else ""


def _annotated_example(number, text):
    """Split only a terminal role annotation after a complete SQL predicate."""
    match = re.fullmatch(r"(.+?)\s*(?:\(([^()]*)\)|（([^（）]*)）)", text.strip())
    if not match:
        return None
    note = (match[2] or match[3] or "").strip()
    if not is_filter_role_label(note):
        return None
    predicate = _plain_predicate(match[1].strip())
    if not predicate:
        return None
    row = _filter_row(number, [], [predicate, note])
    if row.filter_kind != "example":
        return None
    # One trailing annotation cannot establish the role of an entire conjunction.
    if isinstance(_parse_doris(predicate), (exp.And, exp.Or)):
        return None
    row.cells = [text.strip()]
    return row


def _consistent_filter(row, statements):
    """Require the assertion itself to prove the predicate and check every condition."""
    assertion, *conditions = statements
    cells = _cells(assertion)
    exact = cells == row.cells if cells else [assertion.strip()] == row.cells
    if not exact:
        predicate = cells[0] if len(cells) == 1 else _plain_predicate(assertion)
        if len(cells) > 1 or predicate != row.predicate:
            return False
    labels = [s for s in statements if is_filter_role_label(s)]
    if conflicting_filter_labels([*row.notes, *labels]):
        return False
    annotations = row.annotations
    values = {_unwrap_cell(value) for value in conditions}
    if values - {row.predicate} - annotations:
        return False
    return exact or row.filter_kind != "example" or bool(values & annotations)


def _field_table_rows(text):
    """Index headed rows, retaining invalid rows to prevent headerless fallback."""
    result = {}
    rows = [_cells(line) for line in text.splitlines()]
    header = None
    for number, cells in enumerate(rows, 1):
        if not cells:
            header = None
            continue
        if number < len(rows) and _separator(rows[number]):
            header = [_normalize_exploratory_cell(c) for c in cells]
            if len(header) != len(rows[number]):
                header = []
        if header is None:
            continue
        result[number] = None
        if len(header) != len(cells):
            continue
        field_indices = [i for i, name in enumerate(header) if name in _FIELDS]
        table_indices = [i for i, name in enumerate(header) if name in _TABLES]
        if len(field_indices) != 1 or len(table_indices) != 1:
            continue
        field = _column(header, cells, _FIELDS, None)
        table = _column(header, cells, _TABLES, None)
        if (
            re.fullmatch(_IDENTIFIER, field or "")
            and re.fullmatch(rf"{_IDENTIFIER}(?:\.{_IDENTIFIER}){{1,2}}", table or "")
        ):
            result[number] = (field, table)
    return result


def _is_field_table_line(number, text, raw_lines):
    if "|" not in text and not (1 <= number <= len(raw_lines) and "|" in raw_lines[number - 1]):
        return False
    return _declaration_text(text) == text or (
        1 <= number <= len(raw_lines) and _cells(text) != _cells(raw_lines[number - 1])
    )


def _relationship_row(
    number,
    text,
    relation,
    raw_lines,
    sliced,
    statements,
    linked_info: _LinkedEvidence,
    *,
    formula_columns: set[str] | None = None,
):
    if relation is None or _NEGATIVE.search(text):
        return None
    if formula_columns is None and any(_NEGATIVE.search(s) for s in statements):
        return None
    if sliced and (
        not 1 <= number <= len(raw_lines) or _cells(raw_lines[number - 1]) != _cells(text)
    ):
        return None
    field, table = relation
    table_key = table.casefold()
    if (
        table_key in linked_info.blocked
        or f"'{table}'" in text
        or f'"{table}"' in text
        or (linked_info.has_blocked and table_key not in linked_info.tables)
    ):
        return None
    resolved_table, pair_supported = resolve_field_table(linked_info.pairs, field, table)
    if resolved_table is None:
        return None
    if formula_columns is not None:
        text_supported = field.casefold() in formula_columns
    else:
        text_supported = any(
            _contains(statement, field) and _contains(statement, table)
            for statement in statements
        )
    if not (text_supported or pair_supported):
        return None
    return resolved_table


def _filter(number, text, statements, document_row):
    cells = _cells(text)
    if document_row and document_row.predicate:
        row = document_row
        if cells:
            if cells != row.cells:
                return None
        elif row.notes:
            if [text.strip()] != row.cells:
                return None
        elif _plain_predicate(text) != row.predicate:
            return None
    elif cells:
        if document_row and document_row.unrecoverable:
            return None
        row = _filter_row(number, [], cells)
    else:
        value = _unwrap_cell(_BULLET.sub("", text.strip()))
        if predicate := _plain_predicate(value):
            row = _filter_row(number, [], [predicate])
        elif annotated := _annotated_example(number, text):
            row = annotated
        elif (
            value
            and any(value == _unwrap_cell(_BULLET.sub("", s.strip())) for s in statements)
            and not (document_row and document_row.unrecoverable)
        ):
            return VariantRow(number, [value], notes=[value])
        else:
            return None
    if row.predicate:
        if row.filter_kind == "required" and any(
            re.search(r"示例|样例|不固定|可选|\b(?:example|exploratory)\b", s, re.I)
            for s in statements
        ):
            return None
        if _consistent_filter(row, statements):
            return row
    elif row.notes and all(any(n in value for value in statements) for n in row.notes):
        return row
    return None


def _explicit_exclusion(predicate):
    tree = _parse_doris(predicate)
    if tree is None:
        return False
    node = tree.unnest()
    return isinstance(node, (exp.NEQ, exp.Not)) or (
        isinstance(node, exp.EQ) and isinstance(node.this, exp.Column)
        and node.expression in (exp.Literal.number(0), exp.false())
    )


def _exclusion(rule, text, row):
    predicate = row.predicate if row else ""
    if predicate and predicate in rule.assertion and _explicit_exclusion(predicate):
        if not any(_EXCLUSION_CUE.search(v.replace(predicate, "")) for v in (text, rule.assertion)):
            return False
    if rule.statement_type == "exception":
        return True
    if row and row.filter_kind in ("example", "exploratory"):
        return False
    return any(_EXCLUSION_CUE.search(v) for v in (text, rule.assertion))


@dataclass
class _Contribution:
    tables: list[tuple[str, SourceSpan]] = field(default_factory=list)
    grains: list[tuple[list[str], SourceSpan]] = field(default_factory=list)
    rows: list[tuple[VariantRow, SourceSpan]] = field(default_factory=list)
    exclusions: list[str] = field(default_factory=list)

    records: list[VerifiedContribution] = field(default_factory=list)
    labels: list[FieldLabelEvidence] = field(default_factory=list)

    def __bool__(self):
        return bool(self.tables or self.grains or self.rows or self.exclusions or self.records)

    def coordinates(self):
        return {span.start_line for _, span in (*self.tables, *self.grains, *self.rows)} | {
            span.start_line for record in self.records for span in record.spans
        }

    def attach(self, candidate, peer):
        candidate.contributions += tuple(self.records)
        candidate.field_labels += tuple(self.labels)
        evidence = candidate.evidence
        for table, _ in self.tables:
            if table not in evidence.source_tables:
                evidence.source_tables.append(table)
        if evidence.source_tables:
            evidence.source_table = evidence.source_tables[0]
        for names, _ in self.grains:
            if not names:
                candidate.explicit_grain_invalid = True
            elif not evidence.grain_columns:
                evidence.grain_columns = names.copy()
            elif set(map(str.casefold, names)) != set(map(str.casefold, evidence.grain_columns)):
                candidate.explicit_grain_invalid = candidate.grain_conflict = True
        if peer is not None:
            candidate.peers.append(peer)
        candidate.unresolved_exclusions.extend(self.exclusions)
        for row, span in self.rows:
            candidate.add_row(row, [span], peer)


def _line_span(source, number):
    return SourceSpan(doc_id=source.anchor["doc_id"], version_id=source.anchor["version_id"],
                      start_line=number, end_line=number)


def _placeholder_row(claim, verified, raw_lines):
    """Validate a copied placeholder row and consume only its empty-cell explanation."""
    assertion = claim.statement.assertion
    if not assertion.lstrip().startswith("|") and assertion.count("|") < 2:
        return assertion
    if not claim.sources:
        return None
    if any(assertion == text for text, _ in verified):
        return assertion
    for source in claim.sources:
        anchor = source.anchor
        s_line, e_line = anchor.get("start_line"), anchor.get("end_line")
        if type(s_line) is int and type(e_line) is int and 1 <= s_line <= e_line <= len(raw_lines):
            span_lines = raw_lines[s_line - 1 : e_line]
            if assertion in span_lines or assertion == "\n".join(span_lines):
                return assertion
    anchor = claim.sources[0].anchor
    start = anchor.get("start_line")
    if type(start) is not int or not 1 <= start <= len(raw_lines):
        return None
    raw_line = raw_lines[start - 1]
    if len(claim.sources) != 1 or len(verified) != 1 or start != anchor.get("end_line"):
        return None
    row, _ = verified[0]
    if raw_line != row or not assertion.startswith(raw_line) or not raw_line.startswith("|"):
        return None
    dash = re.search(r"\|\s*([—-])\s*\|$", raw_line)
    if not dash:
        return None
    cells = _cells(raw_line)
    if not cells or not re.fullmatch(_IDENTIFIER, cells[0]):
        return None
    column = re.escape(cells[0])
    if len(cells) == 3 and _QUALIFIED.fullmatch(cells[1]):
        restatement = rf"{column}\s*的来源表为\s*{re.escape(cells[1])}"
        note = "用途未注明"
    elif len(cells) == 4 and cells[1] == "✅" and cells[2] in ("GROUP BY", "字段推断"):
        restatement = rf"可按\s*{column}\s*维度拆解\s*[，,]\s*来源为\s*{re.escape(cells[2])}"
        note = rf"(?:限制栏(?:为\s*{dash[1]}\s*[，,]?\s*)?未(?:列出|列明|注明)限制|无限制说明)"
    else:
        return None
    suffix = assertion[len(raw_line) :]
    if re.fullmatch(rf"\s*[；;]\s*(?:{restatement}\s*[，,]\s*)?{note}[。.]?\s*", suffix):
        return row
    return None


def _grounded_annotation(rule, text):
    """Match complete declarations or cells, never a substring of a restriction."""
    line = _unwrap_cell(_BULLET.sub("", text.strip()))
    values = {line, *_cells(line)}
    if _unwrap_cell(_BULLET.sub("", rule.assertion.strip())) not in values:
        return False
    if "|" not in line:
        # A labelled annotation may repeat its entire value as a condition.
        parts = re.split(r"[:：]", line, maxsplit=1)
        if len(parts) == 2 and parts[0].strip():
            values.add(_unwrap_cell(parts[1]))
    values.discard("")
    return all(
        _unwrap_cell(_BULLET.sub("", clause.strip())) in values
        for clause in (*rule.conditions, *rule.exceptions)
    )


def _contribution(
    claim,
    raw_lines,
    rows,
    dropped,
    sections,
    relationship_rows=None,
    *,
    verified=None,
    document_lines=None,
    declaration=None,
):
    rule = claim.statement
    assertion = declaration or rule.assertion
    statements = [assertion]
    if isinstance(rule, Rule):
        statements.extend(rule.conditions)
    composite_filter = (
        verified is not None
        and rule.statement_type in ("filter", "exception", "boundary")
        and _composite_heading_path(rule.applicable_scope)
    )
    result = _Contribution()
    relationship_rows = relationship_rows or {}
    expected = _grain({}, getattr(rule, "grain", ""))[0]
    asserted = _grain_clause(rule.assertion)
    linked_by_source = [_linked_evidence(source, rule) for source in claim.sources]
    claim_explicit_mapping = has_explicit_mapping(claim)
    for source, linked_info in zip(claim.sources, linked_by_source, strict=True):
        original = _original(source, raw_lines)
        linked = linked_info.tables
        blocked = linked_info.blocked
        has_blocked = linked_info.has_blocked
        sliced = (
            source.anchor.get("start_offset") is not None
            or source.anchor.get("end_offset") is not None
        )
        for number, text in enumerate(original.splitlines(), source.anchor["start_line"]):
            if number in dropped or (sliced and not 1 <= number <= len(raw_lines)):
                continue
            full_line = raw_lines[number - 1] if sliced else text
            span = _line_span(source, number)
            if composite_filter and (
                (text.strip(), span) not in verified or not _grounded_annotation(rule, text)
            ):
                continue
            if rule.statement_type in ("filter", "exception", "boundary"):
                row = _filter(number, text, statements, rows.get(number))
                if _exclusion(rule, text, row):
                    if row or text.strip() in rule.assertion or rule.statement_type == "exception":
                        result.exclusions.append(rule.assertion)
                    continue
                if row:
                    result.rows.append((row, span))
                    continue
            formula = rule.statement_type == "formula"
            negative = _NEGATIVE.search(assertion)
            if not negative or asserted:
                cell = bool(expected and sections.get(number) in ("物理粒度", "粒度"))
                names = _source_grain(text, cell, full_line)
                # Retain invalid slices as blockers, never as positive grain evidence.
                if names and (
                    (document_lines and document_lines.get(number) != span)
                    or (
                        not sliced
                        and verified is not None
                        and (text.strip(), span) not in verified
                    )
                ):
                    names = None
                if names is not None and (expected or asserted is not None or (
                    not formula and names and all(_contains(rule.assertion, n) for n in names)
                )):
                    if (expected and names != expected) or (
                        asserted is not None and names != asserted
                    ):
                        names = []
                    result.grains.append((names, span))
            if negative:
                continue
            in_field_table = _is_field_table_line(number, text, raw_lines)
            if in_field_table:
                relation_table = (
                    None
                    if (formula or claim_explicit_mapping)
                    else _relationship_row(
                        number,
                        text,
                        relationship_rows.get(number),
                        raw_lines,
                        sliced,
                        statements,
                        linked_info,
                    )
                )
                if relation_table:
                    result.tables.append((relation_table, span))
                tables = ()
            else:
                tables = (
                    ()
                    if (not formula and claim_explicit_mapping)
                    else _source_tables(
                        text,
                        full_line,
                        [] if formula else statements,
                        linked,
                        blocked,
                        section=sections.get(number) == "涉及表",
                        has_blocked=has_blocked,
                    )
                )
            result.tables.extend((table, span) for table in tables)
            if not formula and (
                row := _dimension(number, text, assertion, placeholder=assertion != rule.assertion)
            ):
                result.rows.append((row, span))
    return result


def _typed_part(
    claim, raw_lines, rows, dropped, sections, relationships, lines, restricted=(), confirmed=()
):
    """Augment existing physical proofs only with claim-local, complete declarations."""
    rule = claim.statement
    part = _Contribution()
    if rule.statement_type in ("formula", "skip", "reference", "scenario"):
        return part
    if has_explicit_mapping(claim):
        return part
    verified = [
        (text, span)
        for text, span in _verified_lines(claim, raw_lines, lines)
        if span.start_line not in dropped
    ]
    key = semantic_fingerprint(rule)
    if not all(
        getattr(source, "fingerprint", None)
        and any(link.get("fingerprint") == key for link in getattr(source, "rules", ()))
        for source in claim.sources
    ):
        return part
    private = DeliveryKind.PRIVATE_BINDING_EVIDENCE
    assertion = rule.assertion
    if rule.statement_type == "definition":
        assertion = _placeholder_row(claim, verified, raw_lines)
        if (
            not assertion
            or rule.conditions
            or rule.exceptions
            or any(
                _has_qualification(value) or (_NEGATIVE.search(value) and not _grain_clause(value))
                for value in (assertion, *(text for text, _ in verified))
            )
        ):
            return _Contribution()
    part = _contribution(
        claim,
        raw_lines,
        rows,
        dropped,
        sections,
        relationships,
        verified=verified,
        document_lines=lines,
        declaration=assertion,
    )
    if rule.statement_type != "definition":
        # Keep the complete row as evidence and the visible restriction as a note.
        part.tables.clear()
        part.grains.clear()
        if lines:
            part.rows = [
                (row, span)
                for row, span in part.rows
                if (
                    lines[row.line] == span
                    if row.line in lines
                    else row.filter_kind == "example"
                )
            ]
        verified_spans = [span for _, span in verified]
        restricted_folded = {r.casefold() for r in restricted if r}
        for row, span in part.rows:
            if row.predicate or row.notes != [rule.assertion] or span not in verified_spans:
                continue
            if project_public_prose(
                rule.assertion, source_text=rule.assertion, restricted_identifiers=restricted
            ):
                continue
            if match := _RESTRICTION_FIELD_TAG.fullmatch(rule.assertion.strip()):
                name, raw_token = match[1].strip(), match[2]
                token = raw_token.strip("`")
                column = token.rpartition(".")[2].casefold()
                if (
                    name
                    and "|" not in rule.assertion
                    and _QUALIFICATION.search(name)
                    and (
                        "`" in raw_token
                        or "." in token
                        or "_" in token
                        or column in restricted_folded
                    )
                ):
                    prose = project_public_prose(
                        name, source_text=rule.assertion,
                        restricted_identifiers=(*restricted, column),
                    )
                    if prose:
                        row.notes = [prose.text]
        _record_roles(part, verified, key, restricted)
        return part
    if rule.effective_from or rule.effective_to:
        # Dated source/grain declarations participate in the owner's interval check.
        # Never turn a dated field declaration into private binding evidence.
        if not part.grains and any(_is_dated_field_declaration(text) for text, _ in verified):
            return _Contribution()
        _record_roles(part, verified, key, restricted, table_delivery=DeliveryKind.STRUCTURED_ASSET)
        return part
    links = [_linked_evidence(s, rule) for s in claim.sources]
    confirmed = set(confirmed) | {column for info in links for column, _ in info.pairs}
    labels = list(_claim_labels(claim, raw_lines, lines, restricted, confirmed))
    for text, span in verified:
        n = span.start_line
        declaration = _field_declaration(text, confirmed)
        if (
            any(info.has_blocked for info in links) or n in rows
            or _declaration_text(text) != text or any(s == span for _, s in part.grains)
        ):
            continue
        if not declaration:
            # A bullet or a fully qualified three-part name can stand alone.
            value = _unwrap_cell(_BULLET.sub("", text))
            if (
                re.fullmatch(_IDENTIFIER, value)
                and "`" in text
                and _contains(rule.assertion, value)
                and not part.grains
                and not part.rows
            ):
                part.records.append(
                    VerifiedContribution(
                        ContributionKind.SOURCE_COLUMN, private, key, (span,), value.casefold()
                    )
                )
            if (
                value.count(".") == 2
                and _QUALIFIED.fullmatch(value)
                and _contains(rule.assertion, value)
                and (value, span) not in part.tables
            ):
                part.tables.append((value, span))
            continue
        column, table, name = declaration
        if table and _TABLE_PREFIX.search(text.split(table + ".")[0]):
            continue
        if table and n in relationships:
            relation = relationships[n]
            if not relation or (relation[0].casefold(), relation[1]) != (column, table):
                continue
        if table and n not in relationships and any(i.tables and not i.pairs for i in links):
            # A linked table without a column cannot disambiguate a headerless row.
            continue
        if not any(label.spans == (span,) for label in labels) and not (
            (table and not name)
            or (name and _ROLE_CUE.fullmatch(name))
            or (name and "|" not in text and "`" in text and re.fullmatch(_IDENTIFIER, name))
        ):
            continue
        if table:
            # A linked table token alone cannot prove a field/table association.
            part.tables = [(t, s) for t, s in part.tables if s != span]
            pairs = {pair for info in links for pair in info.pairs}
            resolved_table, supported = resolve_field_table(pairs, column, table)
            if resolved_table is None:
                continue
            if not _QUALIFIED.fullmatch(table) or not (
                text in rule.assertion
                or (
                    _contains(rule.assertion.casefold(), column)
                    and _contains(rule.assertion, table)
                )
                or supported
            ):
                continue
            table = resolved_table
            if (table, span) not in part.tables:
                part.tables.append((table, span))
        part.records.append(
            VerifiedContribution(
                ContributionKind.SOURCE_COLUMN, private, key, (span,), column, table
            )
        )
        if name and _ROLE_CUE.search(name):
            part.records.append(
                VerifiedContribution(
                    ContributionKind.TIME_ROLE, private, key, (span,), column, table
                )
            )
        for label in labels:
            if label.spans != (span,):
                continue
            part.labels.append(label)
            part.records.append(
                VerifiedContribution(
                    ContributionKind.FIELD_LABEL, private, key, (span,), column, table, label.label
                )
            )
    _record_roles(part, verified, key, restricted)
    return part


def _record_roles(
    part, verified, key, restricted, *, table_delivery=DeliveryKind.PRIVATE_BINDING_EVIDENCE
):
    obligation = DeliveryKind.EXECUTION_OBLIGATION
    for table, span in part.tables:
        part.records.append(
            VerifiedContribution(
                ContributionKind.SOURCE_TABLE, table_delivery, key, (span,), table=table
            )
        )
    for names, span in part.grains:
        for name in names:
            part.records.append(
                VerifiedContribution(
                    ContributionKind.GRAIN,
                    DeliveryKind.STRUCTURED_ASSET,
                    key,
                    (span,),
                    name.casefold(),
                )
            )
    for row, span in part.rows:
        if row.dimension:
            part.records.append(
                VerifiedContribution(
                    ContributionKind.DIMENSION,
                    DeliveryKind.STRUCTURED_ASSET,
                    key,
                    (span,),
                    row.dimension.casefold(),
                )
            )
        else:
            fact = make_filter_fact(row.predicate, kind=row.filter_kind, notes=row.notes)
            delivery = obligation if fact.executable else DeliveryKind.TOPIC_PARAGRAPH
            public = None
            if not row.predicate and row.notes:
                prose = project_public_prose(
                    "；".join(row.notes),
                    source_text=next((text for text, s in verified if s == span), ""),
                    restricted_identifiers=restricted,
                )
                public = prose.text if prose else None
            part.records.append(
                VerifiedContribution(
                    ContributionKind.FILTER,
                    delivery,
                    key,
                    (span,),
                    fact.field_name or None,
                    public_text=public,
                )
            )
    spans = tuple(span for _, span in verified)
    if part.exclusions:
        part.records.append(
            VerifiedContribution(ContributionKind.EXCEPTION, obligation, key, spans)
        )


def verified_contributions(
    claim, *, document_text, document_lines, restricted_identifiers=()
) -> tuple[VerifiedContribution, ...]:
    rows, sections = _physical_rows(document_text)
    part = _typed_part(
        claim,
        document_text.splitlines(),
        rows,
        set(),
        sections,
        _field_table_rows(document_text),
        document_lines,
        restricted_identifiers,
    )
    if (
        not part
        and not has_explicit_mapping(claim)
        and claim.statement.statement_type == "definition"
    ):
        for text, span in _verified_lines(claim, document_text.splitlines(), document_lines):
            if (
                text != claim.statement.assertion
                or "|" in text
                or _field_declaration(text)
                or claim.statement.conditions
                or claim.statement.exceptions
            ):
                continue
            prose = project_public_prose(
                text, source_text=text, restricted_identifiers=restricted_identifiers
            )
            if prose:
                return (
                    VerifiedContribution(
                        ContributionKind.DESCRIPTIVE,
                        DeliveryKind.TOPIC_PARAGRAPH,
                        semantic_fingerprint(claim.statement),
                        (span,),
                        public_text=prose.text,
                    ),
                )
    return tuple(part.records)


def contribution_owners(
    contribution, claim, candidates, *, raw_lines=(), headings=None, aliases=None,
    dropped=(), excluded=None,
) -> tuple[VariantCandidate, ...]:
    """Only a unique compatible owner may consume the contribution."""
    if has_explicit_mapping(claim) or contribution.claim_fingerprint != semantic_fingerprint(
        claim.statement
    ):
        return ()
    wanted = {claim.statement.target.casefold(), getattr(claim.statement, "object", "").casefold()}
    names = aliases or {
        id(c): {
            name.casefold()
            for name in (c.claim.statement.target, c.claim.statement.display_label)
            if name
        }
        for c in candidates
    }
    named = wanted & set().union(*names.values())
    possible = [
        c for c in candidates if named <= names[id(c)]
        and _compatible(
            claim, c, raw_lines, headings, aliases=names[id(c)], dropped=dropped,
            excluded=excluded, multiple=len(candidates) > 1,
        )
    ]
    if len(possible) != 1 or possible[0].ambiguous or possible[0].period_conflict:
        return ()
    owner = possible[0]
    if contribution.table and not compatible_tables(
        [*owner.evidence.source_tables, contribution.table]
    ):
        return ()
    return (owner,)


def verified_filter_lines(claim, text):
    """Only a positive predicate independently confirmed by the claim owns a line."""
    rows, sections = _physical_rows(text)
    part = _contribution(claim, text.splitlines(), rows, set(), sections)
    return {row.line for row, _ in part.rows
            if row.predicate and _is_required_predicate(row.predicate)}


def _compatible(
    peer, candidate, raw_lines=(), headings=None, *, aliases=(), dropped=(), excluded=None,
    multiple=False,
):
    formula = candidate.claim
    rule, owner = peer.statement, formula.statement
    scope = " ".join((rule.applicable_scope or "").split())
    origin = _document(formula)
    if not (
        origin is not None and _document(peer) == origin
        and rule.business_domain == owner.business_domain
        and overlaps(getattr(rule, "effective_from", None), getattr(rule, "effective_to", None),
                     owner.effective_from, owner.effective_to)
    ):
        return False
    if headings is None and raw_lines:
        headings = {}
        _sections("\n".join(raw_lines), headings=headings)
    ignored = (excluded or {}).get(owner.target.casefold(), ())
    formulas = [formula, *candidate.corroborating]
    if _requires_heading_proof(headings, owner.applicable_scope, claims=[peer, *formulas]):
        return _presentation_peer(
            peer, formulas, raw_lines, headings, aliases=aliases, dropped=dropped,
            excluded=ignored, multiple=multiple,
        )
    return scope == " ".join(owner.applicable_scope.split()) or scope in ("全部", "不适用")


def _filter_coordinates(f, excerpt, first, *, proof=None):
    if proof and (offsets := proof.predicate_offsets(f.expression, f.source_span)):
        start = excerpt.index(proof.span)
        block_first = first + excerpt.count("\n", 0, start)
        for offset in offsets:
            yield block_first + offset
        return
    source = f.source_span.strip()
    pin = _PIN.fullmatch(source)
    if proof and proof.qualifications and not pin and (
        f.kind != "EXPLANATORY" or _is_required_predicate(f.expression)
    ) and not _grounded_filter_expression(f.expression, source):
        return
    for number, line in enumerate(excerpt.splitlines(), first):
        if pin and number != int(pin[1]):
            continue
        if not pin and source not in line:
            continue
        if f.kind == "EXPLANATORY":
            if f.expression in (line if pin else source):
                yield number
            continue
        if f.expression not in line or not _is_required_predicate(f.expression):
            continue
        if f.kind == "REQUIRED" and _EXCLUSION_CUE.search(line.replace(f.expression, "")):
            continue
        annotated = _annotated_example(number, line)
        if annotated:
            if f.kind != "REQUIRED" and f.expression == annotated.predicate:
                yield number
            continue
        if f.expression in _cells(line) or _plain_predicate(line) == f.expression:
            yield number
        elif _grounded_filter_expression(f.expression, line):
            yield number


_SQL_CONT_PREFIX = re.compile(r"^\s*(?:[+\-*/%]|\|\||\b(?:AND|OR)\b)", re.I)
_SQL_CONT_SUFFIX = re.compile(r"(?:[+\-*/%]|\|\||\b(?:AND|OR))\s*$", re.I)


_EQUATION_CLAUSE = re.compile(
    r"(?:[-*]\s+)?(?P<kind>适用范围|范围|区间|时间区间|条件|过滤条件|筛选条件|scope|interval|filter)"
    r"\s*[:：]\s*(?P<value>.+)", re.I,
)
_FILTER_CLAUSE_KINDS = frozenset({"条件", "过滤条件", "筛选条件", "filter"})


def _positive_qualifications(rule, filters=()):
    # Every supported equation clause is affirmative. Exceptions and examples
    # cannot establish a required restriction; filter/condition clauses cannot
    # be discharged solely by applicable_scope.
    strict = {
        *rule.conditions,
        *(f.expression for f in filters if f.kind == "REQUIRED"),
    }
    scoped = strict | {rule.applicable_scope}
    return strict, scoped


def _complete_clause(value):
    if (
        not value or _SQL_CONT_PREFIX.search(value) or _SQL_CONT_SUFFIX.search(value)
        or re.search(r";|--|/\*|\*/", value)
    ):
        return False
    if re.search(r"\b(?:AND|OR)\b|[=<>]", value, re.I):
        return _is_required_predicate(value)
    return (
        not re.search(r"[+*/%]|\s-\s|\|\|", value)
        and value.count("(") == value.count(")") and value.count("（") == value.count("）")
    )


def _equation_grounded(expression, excerpt, qualifications):
    # Parse the entire RHS, never just a matching subtree. A typed clause must
    # also have a verified destination when composing a frozen claim.
    expected = _parse_doris(expression)
    if expected is None or not any(expected.find_all(exp.AggFunc)):
        return False
    strict_quals, scoped_quals = (
        qualifications if isinstance(qualifications, tuple) else (qualifications, qualifications)
    )
    # Slice one contiguous body so indentation, blank lines and quoted bytes
    # survive unchanged. A clause cannot interrupt an incomplete expression.
    lines = excerpt.splitlines(keepends=True)
    first = last = None
    after_body = False
    for index, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        clause = _EQUATION_CLAUSE.fullmatch(line)
        if not clause:
            if after_body:
                return False
            if first is None:
                first = index
            last = index
            continue
        after_body = first is not None
        kind = clause["kind"].casefold()
        value = clause["value"].strip()
        allowed = strict_quals if kind in _FILTER_CLAUSE_KINDS else scoped_quals
        if not _complete_clause(value) or (
            allowed is not None and not {line, value}.intersection(allowed)
        ):
            return False
    if first is None or last is None:
        return False
    sql = "".join(lines[first:last + 1]).strip()
    sql = re.sub(r"^[\w ]+\s*[=＝]\s*", "", sql, count=1)
    if re.search(r";|--|/\*|\*/", sql) or _SQL_CONT_SUFFIX.search(sql):
        return False
    actual = _parse_doris(sql)
    return actual == expected and actual.sql(dialect="doris") == expected.sql(dialect="doris")


def _formula_grounded(expression, excerpt, *, qualifications=None):
    lines = [line.strip() for line in excerpt.splitlines() if line.strip()]
    has_clauses = len(lines) > 1 and any(_EQUATION_CLAUSE.fullmatch(line) for line in lines)
    if has_clauses:
        return _equation_grounded(expression, excerpt, qualifications)
    if any(line.startswith("+") for line in lines[1:]):
        strict = qualifications[0] if isinstance(qualifications, tuple) else qualifications
        proof = _formula_grounding(expression, excerpt, qualifications=strict)
        if proof and proof.qualifications:
            return True
    if len(lines) > 1 and _equation_grounded(expression, excerpt, qualifications):
        return True
    if len(lines) <= 1 and _grounded_formula_expression(expression, excerpt):
        return True
    for idx, line in enumerate(lines):
        prev = lines[idx - 1] if idx > 0 else ""
        nxt = lines[idx + 1] if idx + 1 < len(lines) else ""
        if (
            _SQL_CONT_SUFFIX.search(prev) or _SQL_CONT_PREFIX.search(nxt)
            or prev.endswith("(") or nxt.startswith(("(", ")"))
        ):
            continue
        candidates = _cells(line) if "|" in line else (line,)
        if any(_grounded_formula_expression(expression, cell) for cell in candidates):
            return True
    return False


def _expression_columns(expression):
    tree = _parse_doris(expression)
    return {col.name.casefold() for col in tree.find_all(exp.Column)} if tree is not None else set()


def _receipt_grounding(item, excerpt, rule):
    if item.formula_span not in excerpt or _has_continuation_after(item.formula_span, excerpt):
        return None
    qualifications = _positive_qualifications(rule, item.filters)
    proof = _formula_grounding(
        item.formula, item.formula_span, source_text=excerpt, qualifications=rule.conditions,
        required_filters=(f.expression for f in item.filters if f.kind == "REQUIRED"),
    )
    if proof is None:
        if "\n" not in item.formula_span or not _equation_grounded(
            item.formula, item.formula_span, qualifications,
        ):
            return None
        proof = _FormulaGrounding(item.formula_span)
    if proof.qualifications:
        return proof
    if not _formula_grounded(item.formula, excerpt, qualifications=qualifications):
        return None
    return proof


def _receipt_part(source, item, excerpt, raw_lines, sections, rule, relationship_rows=None,
                  *, alternatives=()):
    linked_info = _linked_evidence(source, rule)
    linked, blocked, has_blocked = linked_info.tables, linked_info.blocked, linked_info.has_blocked
    sliced = (
        source.anchor.get("start_offset") is not None
        or source.anchor.get("end_offset") is not None
    )
    part = _Contribution()
    relationship_rows = relationship_rows or {}
    formula_cols = _expression_columns(item.formula)
    operand_tables = defaultdict(set)
    for number, text in enumerate(excerpt.splitlines(), source.anchor["start_line"]):
        if sliced and not 1 <= number <= len(raw_lines):
            return None
        full_line = raw_lines[number - 1] if sliced else text
        span = _line_span(source, number)
        table_row = _is_field_table_line(number, text, raw_lines)
        relation = relationship_rows.get(number)
        if number not in relationship_rows and "|" in text and (
            decl := _field_declaration(text, formula_cols)
        ):
            column, table, _ = decl
            if table and _QUALIFIED.fullmatch(table):
                relation = (column, table)
        if table_row:
            if (
                relation
                and relation[0].casefold() in formula_cols
                and field_table_origins(linked_info.pairs, relation[0])
                and not supports_field_table(linked_info.pairs, *relation)
            ):
                return None
            relation_table = _relationship_row(
                number,
                text,
                relation,
                raw_lines,
                sliced,
                (),
                linked_info,
                formula_columns=formula_cols,
            )
            if relation_table and relation is not None:
                operand_tables[relation[0].casefold()].add(relation_table.casefold())
                if relation_table in item.source_tables or (
                    item.source_tables
                    and compatible_tables([relation_table, *item.source_tables])
                    and len(relation_table.split("."))
                    > max(len(t.split(".")) for t in item.source_tables)
                ):
                    part.tables.append((relation_table, span))
            tables = ()
        else:
            tables = _source_tables(
                text,
                full_line,
                [text],
                linked,
                blocked,
                section=sections.get(number) == "涉及表",
                has_blocked=has_blocked,
            )
        part.tables.extend((t, span) for t in tables if t in item.source_tables)
        cell = sections.get(number) in ("物理粒度", "粒度")
        names = _source_grain(text, cell, full_line)
        if names and names == item.grain_columns:
            part.grains.append((names, span))
        row = _dimension(number, text, text)
        if row and row.dimension in item.dimensions:
            part.rows.append((row, span))
    incompatible = False
    for tables in operand_tables.values():
        if not compatible_tables(tables):
            return None
        for table in tables:
            if any(_same_table(table, decl) for decl in item.source_tables):
                continue
            # Preserve the ambiguous candidate for review only if another receipt
            # from this very source accounts for the operand. Never merge its rival.
            if not any(_same_table(table, decl) for decl in alternatives):
                return None
            incompatible = True
    found_tables = {t for t, _ in part.tables}
    tables_covered = all(
        any(_same_table(decl, found) for found in found_tables) for decl in item.source_tables
    ) and all(
        any(_same_table(found, decl) for decl in item.source_tables) for found in found_tables
    )
    if (
        not tables_covered
        or (item.grain_columns and not part.grains)
        or set(item.dimensions) != {row.dimension for row, _ in part.rows}
    ):
        return None
    return _Contribution() if incompatible else part


def _physical_claim(item):
    # Spans and candidate IDs identify receipts. Each is still verified independently.
    return (
        item.formula,
        frozenset(item.source_tables),
        frozenset(item.grain_columns),
        frozenset(item.dimensions),
        frozenset((f.kind, f.expression) for f in item.filters),
    )


def _candidate(
    group, evidence, filters, raw_lines, sections, cited, rejected, relationship_rows=None
):
    primary, *others = group
    rule = primary.statement
    rhs = split_top_level_assignment(rule.formula or "")[1]
    receipts = [(c.statement, source, values) for c in group for source, values in evidence[id(c)]]
    items = [item for _, _, values in receipts for item in values]
    if not items and not is_sql_metric_expression(rhs):
        return None
    expression = items[0].formula if items else rhs
    parts, verified = [], []
    for issuer, source, values in receipts:
        excerpt = _original(source, raw_lines)
        if not values and not _formula_grounded(
            rhs, excerpt, qualifications=_positive_qualifications(issuer),
        ):
            rejected.extend(group)
            return None
        for item in values:
            alternatives = {
                table for other_rule, other_source, siblings in receipts
                if other_source is source and other_rule is issuer
                for sibling in siblings if sibling.formula == item.formula
                for table in sibling.source_tables
            }
            proof = _receipt_grounding(item, excerpt, issuer)
            if proof is None:
                rejected.extend(group)
                return None
            part = _receipt_part(
                source, item, excerpt, raw_lines, sections, issuer, relationship_rows,
                alternatives=alternatives,
            )
            if part is None or (
                is_sql_metric_expression(rhs)
                and not _grounded_formula_expression(rhs, item.formula)
            ):
                rejected.extend(group)
                return None
            parts.append(part)
            for f in item.filters:
                coordinates = list(_filter_coordinates(
                    f, excerpt, source.anchor["start_line"], proof=proof,
                ))
                if not coordinates:
                    rejected.extend(group)
                    return None
                verified.append((f, coordinates))
    physical = SqlVariantEvidence(
        domain=rule.business_domain, metric_name=rule.target, formula=expression
    )
    candidate = VariantCandidate(primary, physical, False, corroborating=others)
    # All receipts may omit facts, but cannot assert rival values.
    signatures = [_physical_claim(item) for item in items]
    candidate.ambiguous |= any(
        len({value for value in values if value}) > 1 for values in zip(*signatures, strict=True)
    )
    for part in parts:
        for number in part.coordinates():
            cited[number].add(id(candidate))
        part.attach(candidate, None)
    candidate.composed_sources = sum(bool(p.tables) for p in parts) > 1
    filters[id(candidate)] = verified
    return candidate


def _excluded_note(row, span, ignored):
    from .synthesis_preview import is_span_excluded

    if not ignored or row.predicate or row.dimension or row.unrecoverable:
        return False
    line = (span.doc_id, span.version_id, row.line, row.line)
    return is_span_excluded(span, ignored) or is_span_excluded(line, ignored)


def _shared_declaration(text, owners, sources, grains):
    """Only a standalone declaration with the same proven physical context can be shared."""
    text = _declaration_text(_BULLET.sub("", text.strip()))
    if "|" in text or _NEGATIVE.search(text) or _has_qualification(text):
        return False
    tables = set().union(*(sources[key] for key in owners))
    keys = set().union(*(grains[key] for key in owners))
    if (not all(sources[key] and grains[key] for key in owners)
            or not compatible_tables(tables) or len(keys) != 1 or not all(keys)):
        return False
    value = _terminal_punctuation(text)
    if grain := _GRAIN.fullmatch(value):
        if _GRAIN_CLAUSE_SPLIT.search(grain[1]):
            return False
        names = _grain_clause(value)
        return bool(names and frozenset(map(str.casefold, names)) in keys)
    match = _STANDALONE_TABLE.fullmatch(value)
    return bool(match and match[2] in tables)


def _assign_peers(claims, candidates, aliases, reserved, multiple, raw_lines, rows, sections,
                  dropped, excluded, cited, project_targets, relationship_rows, lines,
                  restricted_identifiers, filters=None, headings=None):
    # A retry can reserve another target or name the very same frozen formula
    # twice. Only an explicitly named document-wide peer can use that occurrence.
    occurrences = {
        (c.statement.formula, getattr(source, "fingerprint", None))
        for c in claims if c.statement.statement_type == "formula" for source in c.sources
    } if multiple else set()
    shared_occurrence = len(occurrences) == 1 and bool(next(iter(occurrences))[1])
    proposed = []
    ownership = defaultdict(set, {n: set(ids) for n, ids in cited.items()})
    filter_claims = defaultdict(set)
    ambiguous, covered = [], set()
    operands = {}
    exclusive = set(rows)
    for candidate in candidates:
        columns = _expression_columns(candidate.evidence.formula)
        columns.update(name.casefold() for name in candidate.evidence.grain_columns)
        columns.update(name.casefold() for name in candidate.evidence.dimension_columns)
        for predicate, coordinates in (filters or {}).get(id(candidate), ()):
            exclusive.update(coordinates)
            for number in coordinates:
                filter_claims[number].add(id(candidate))
            if predicate.kind != "EXPLANATORY":
                columns.update(_expression_columns(predicate.expression))
        operands[id(candidate)] = columns
    for peer in claims:
        rule = peer.statement
        if rule.statement_type in ("formula", "skip", "reference", "scenario"):
            continue
        target, obj = rule.target.casefold(), getattr(rule, "object", "").casefold()
        possible = [
            c for c in candidates if _compatible(
                peer, c, raw_lines, headings, aliases=aliases[id(c)],
                dropped=dropped, excluded=excluded,
                multiple=multiple and not (
                    shared_occurrence and target == c.claim.statement.target.casefold()
                    and rule.applicable_scope == c.claim.statement.applicable_scope == "全部"
                ),
            )
        ]
        named = {target, obj} & reserved
        if named:
            possible = [c for c in possible if named <= aliases[id(c)]]
        elif target in project_targets:
            continue
        confirmed = operands[id(possible[0])] if len(possible) == 1 else ()
        part = _typed_part(peer, raw_lines, rows, dropped, sections, relationship_rows, lines,
                           restricted_identifiers, confirmed)
        if not part:
            continue
        references = {key for n in part.coordinates() for key in cited.get(n, ())}
        if references and not named:
            possible = [c for c in possible if id(c) in references]
        if not possible:
            continue
        if _unsettled(peer):
            # Preserve the execution block even when the peer is the only restriction.
            for candidate in possible:
                candidate.filter_mismatch = True
            continue
        # A generic peer may corroborate a declaration each formula already cited.
        # Never use the peer to fill a missing table or grain for multiple owners.
        if (
            len(possible) > 1 and references and not named and part.records
            and not rule.effective_from and not rule.effective_to
            and all(r.kind in (ContributionKind.SOURCE_TABLE, ContributionKind.GRAIN)
                    for r in part.records)
            and all(
                not c.ambiguous and c.evidence.source_tables and c.evidence.grain_columns
                and all(id(c) in cited[n] for n in part.coordinates())
                and all(t in c.evidence.source_tables for t, _ in part.tables)
                and all(g == c.evidence.grain_columns for g, _ in part.grains)
                for c in possible
            )
        ):
            # NativePlan routes a claim once. Other owners already proved these
            # facts independently and retain only the corroborating provenance.
            proposed.append((peer, part, possible[0]))
            for other in possible[1:]:
                other.contributions += tuple(part.records)
            continue
        if len(possible) > 1 or (multiple and not named and not references):
            for owner in possible:
                owner.ambiguous = True
            ambiguous.append(peer)
            covered.update(row.line for row, _ in part.rows if row.predicate)
            continue
        owner = possible[0]
        if any(
            not contribution_owners(
                record, peer, [owner], raw_lines=raw_lines, headings=headings,
                aliases=aliases, dropped=dropped, excluded=excluded,
            )
            for record in part.records if record.table
        ):
            continue
        ignored = excluded.get(owner.claim.statement.target.casefold(), set())
        kept = []
        for row, span in part.rows:
            if _excluded_note(row, span, ignored):
                covered.add(row.line)
                part.records = [r for r in part.records if r.spans != (span,)]
            else:
                kept.append((row, span))
        part.rows = kept
        if part:
            proposed.append((peer, part, owner))
            for n in part.coordinates():
                ownership[n].add(id(owner))
            covered.update(row.line for row, _ in part.rows if row.predicate or row.notes)

    # Establish independent source declarations before evaluating column/table pairs.
    # Keep competing table declarations visible to admission for its multi-source diagnostic.
    declared = {id(c): list(c.evidence.source_tables) for c in candidates}
    for _, part, owner in proposed:
        if not any(r.kind == ContributionKind.SOURCE_COLUMN for r in part.records):
            declared[id(owner)].extend(t for t, _ in part.tables)
    sources = {key: set(tables) for key, tables in declared.items()}
    for _, part, owner in proposed:
        sources[id(owner)].update(t for t, _ in part.tables)
    incompatible = {key for key, tables in sources.items() if not compatible_tables(tables)}
    compatible = []
    for peer, part, owner in proposed:
        has_column = any(r.kind == ContributionKind.SOURCE_COLUMN for r in part.records)
        if has_column and id(owner) in incompatible:
            if not declared[id(owner)]:
                owner.ambiguous = True
                ambiguous.append(peer)
            continue
        compatible.append((peer, part, owner))
    proposed = compatible
    grains = defaultdict(set)
    for candidate in candidates:
        if names := candidate.evidence.grain_columns:
            grains[id(candidate)].add(frozenset(map(str.casefold, names)))
        if candidate.explicit_grain_invalid or candidate.ambiguous:
            grains[id(candidate)].add(frozenset())
        exclusive.update(row.line for row, _, _ in candidate.rows)
    for _, part, owner in proposed:
        for names, _ in part.grains:
            grains[id(owner)].add(frozenset(map(str.casefold, names)))
        exclusive.update(
            span.start_line for record in part.records
            if record.kind not in (ContributionKind.SOURCE_TABLE, ContributionKind.GRAIN)
            for span in record.spans
        )
    contested = {
        n: ownership[n] | filter_claims[n] for n in ownership.keys() | filter_claims.keys()
    }
    conflicts = {
        n for n, ids in contested.items() if len(ids) > 1 and (
            n in exclusive or not 1 <= n <= len(raw_lines)
            or not _shared_declaration(raw_lines[n - 1], ids, sources, grains)
        )
    }
    for candidate in candidates:
        candidate.ambiguous |= any(id(candidate) in contested[n] for n in conflicts)
        rules = [candidate.claim.statement]
        rules.extend(p.statement for p, _, c in proposed if c is candidate)
        starts = [r.effective_from for r in rules if getattr(r, "effective_from", None)]
        ends = [r.effective_to for r in rules if getattr(r, "effective_to", None)]
        candidate.period_conflict = bool(starts and ends and max(starts) > min(ends))
    for peer, part, owner in proposed:
        if conflicts & part.coordinates() or (owner.ambiguous and part.records):
            ambiguous.append(peer)
        elif owner.period_conflict:
            owner.peers.append(peer)
        else:
            owner.composed_sources |= bool(part.tables)
            part.attach(owner, peer)
    return ambiguous, ownership, covered, conflicts


def attach_verified_metadata(claims, candidates, text, lines, dropped, targets,
                             frozen_targets, owner_aliases, excluded, restricted_identifiers=()):
    """Route verified declarations alongside legacy formulas without reusing legacy rows."""
    peers = [c for c in claims if c.statement.statement_type == "definition"
             and any(getattr(s, "fingerprint", None) for s in c.sources)]
    if not peers:
        return []
    aliases = {
        id(c): {name.casefold() for name in (c.claim.statement.target,
                 c.claim.statement.display_label, *owner_aliases.get(id(c.claim), ())) if name}
        for c in candidates
    }
    active = set().union(*aliases.values())
    reserved = active | {name.casefold() for name in frozen_targets}
    headings = {}
    rows, sections = _physical_rows(text, headings=headings)
    ambiguous, _, _, _ = _assign_peers(
        peers, candidates, aliases, reserved, len(candidates) > 1 or bool(reserved - active),
        text.splitlines(), rows, sections, dropped, excluded, {}, targets,
        _field_table_rows(text), lines, restricted_identifiers, headings=headings,
    )
    _check_candidate_labels(candidates, restricted_identifiers)
    return ambiguous


def _check_candidate_labels(candidates, restricted_identifiers):
    # Check after all peers and receipts have contributed their physical identifiers.
    for candidate in candidates:
        if not candidate.field_labels and not any(
            record.kind == ContributionKind.FIELD_LABEL for record in candidate.contributions
        ):
            continue
        restricted = candidate_identifiers(
            candidate.evidence, candidate.contributions
        ).union(restricted_identifiers)
        candidate.field_labels = tuple(
            item for item in candidate.field_labels
            if _safe_label(item.label, item.field, "", restricted)
        )
        candidate.contributions = tuple(
            record for record in candidate.contributions
            if record.kind != ContributionKind.FIELD_LABEL
            or _safe_label(record.public_text, record.field, "", restricted)
        )


def _physical_rows(text, *, headings=None):
    sections = _sections(text, headings=headings)
    section_names = {n: name for name, entries in sections.items() for n, _ in entries}
    where = dict(sections.get("WHERE过滤条件", ()))
    for name in ("WHERE", "WHERE条件", "过滤条件"):
        where.update(sections.get(name, ()))
    generic = False
    in_where = False
    for n, line in enumerate(text.splitlines(), 1):
        stripped = _BULLET.sub("", line.strip())
        if re.fullmatch(r"(?:WHERE(?:\s*过滤)?(?:\s*条件)?|过滤条件)[:：]?", stripped, re.I):
            generic = True
            in_where = False
        elif not stripped or stripped.startswith("#"):
            generic = False
            in_where = False
        elif generic or re.match(r"^WHERE\s+", stripped, re.I):
            where[n] = line.strip()
            in_where = True
        elif in_where and re.match(r"^(?:AND|OR)\s+", stripped, re.I):
            where[n] = line.strip()
        else:
            in_where = False
    sections["WHERE过滤条件"] = sorted(where.items())
    rows = {}
    for row in _document_rows(sections):
        if row.unrecoverable and len(row.cells) == 1 and "|" not in row.cells[0]:
            if annotated := _annotated_example(row.line, row.cells[0]):
                row = annotated
            elif predicate := _plain_predicate(row.cells[0]):
                row = _filter_row(row.line, [], [predicate])
        rows[row.line] = row
    return rows, section_names


def compose_structured_variants(
    claims, evidence, text, lines, all_targets, excluded_spans, dropped_lines,
    frozen_formula_targets, owner_aliases, rejected, restricted_identifiers=(),
):
    """Assign claim-local evidence first, then check document-wide WHERE coverage."""
    raw_lines = text.splitlines()
    dropped = set(dropped_lines or ())
    headings = {}
    rows, sections = _physical_rows(text, headings=headings)
    relationship_rows = _field_table_rows(text)
    for number in dropped:
        rows.pop(number, None)
    formulas = [c for c in claims if id(c) in evidence]
    reserved = {t.casefold() for t in frozen_formula_targets}
    active = {c.statement.target.casefold() for c in formulas}
    multiple = len(_equivalent_formula_groups(formulas)) > 1 or bool(reserved - active)
    reserved.update(active)
    filters, aliases = {}, {}
    candidates = []
    cited = defaultdict(set)
    rejected = rejected if rejected is not None else []
    for group in _equivalent_formula_groups([c for c in formulas if evidence[id(c)] is not None]):
        candidate = _candidate(
            group, evidence, filters, raw_lines, sections, cited, rejected, relationship_rows
        )
        if not candidate:
            continue
        candidates.append(candidate)
        names = {
            name.casefold() for c in group
            for name in (c.statement.target, c.statement.display_label) if name
        }
        names.update(name for c in group for name in owner_aliases.get(id(c), ()))
        aliases[id(candidate)] = names
        reserved.update(names)
        for claim in group:
            part = _contribution(
                claim, raw_lines, rows, dropped, sections, relationship_rows, document_lines=lines
            )
            for number in part.coordinates():
                cited[number].add(id(candidate))
            candidate.composed_sources |= any(
                t not in candidate.evidence.source_tables for t, _ in part.tables
            )
            part.attach(candidate, None)
        for f, coordinates in filters[id(candidate)]:
            if dropped.intersection(coordinates):
                candidate.filter_mismatch = True
            if f.source_span.strip() != f.expression and f.kind != "EXPLANATORY":
                for n in coordinates:
                    cited[n].add(id(candidate))
    ambiguous, ownership, covered, conflicts = _assign_peers(
        claims, candidates, aliases, reserved, multiple, raw_lines, rows, sections, dropped,
        excluded_spans or {}, cited, {t.casefold() for t in all_targets or ()},
        relationship_rows, lines, restricted_identifiers, filters, headings,
    )
    by_owner = defaultdict(lambda: defaultdict(list))
    for number, row in rows.items():
        if not row.predicate and not row.unrecoverable and not (
            row.notes and make_filter_fact(notes=row.notes).missing_condition_label
        ):
            continue
        if number in covered and not ownership[number]:
            continue
        if not multiple and candidates:
            target = candidates[0].claim.statement.target.casefold()
            ignored = (excluded_spans or {}).get(target, set())
            if number in lines and _excluded_note(row, lines[number], ignored):
                continue
            ownership[number].add(id(candidates[0]))
        if number in conflicts or len(ownership[number]) > 1:
            # All competing owners already carry the ambiguity diagnostic.
            continue
        if not ownership[number] or not row.predicate:
            if number not in covered:
                for candidate in candidates:
                    candidate.filter_mismatch = True
            continue
        key = next(iter(ownership[number]))
        by_owner[key][_canonical_filter_list([row.predicate])].append(row)
    _apply_structured_filters(candidates, filters, lines, by_owner, covered, conflicts)
    _check_candidate_labels(candidates, restricted_identifiers)
    return candidates, ambiguous
