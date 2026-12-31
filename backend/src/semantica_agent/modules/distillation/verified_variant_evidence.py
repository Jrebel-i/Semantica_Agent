"""Compose SQL variants only from frozen, independently verified claim fragments."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from sqlglot import exp

from .evidence_identity import Rule, evidence_fingerprint, overlaps, semantic_fingerprint
from .filter_facts import make_filter_fact
from .formula_syntax import split_top_level_assignment
from .semantic_verify import (
    _grounded_filter_expression,
    _grounded_formula_expression,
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
    _FIELDS,
    _IDENTIFIER,
    _TABLES,
    VariantCandidate,
    VariantRow,
    _apply_structured_filters,
    _cells,
    _column,
    _dimension_row,
    _document,
    _document_rows,
    _equivalent_formula_groups,
    _filter_row,
    _grain,
    _rows,
    _sections,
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
_TABLE_PREFIX = re.compile(r"(?:表名?|\b(?:from|join|table)\b)\s*(?:[:：为是=]\s*)?`?$", re.I)
_GRAIN = re.compile(r"(?:粒度|主键|\bgrain\b|\bprimary\s+key\b)\s*(?:为|是|[:：=])?\s*(.*)$", re.I)
_GROUP = re.compile(
    rf"(?:\bGROUP\s+BY\s+|可拆解(?:维度|字段|列)?\s*[:：为]\s*)`?({_IDENTIFIER})`?\s*$",
    re.I | re.ASCII,
)
_PIN = re.compile(r"L(\d+)(?:-L\1)?")
_EXCLUSION_CUE = re.compile(
    r"排除|除外|剔除|不计入|不纳入|不算|不含|不包括|不包含|去除|去掉|过滤掉|忽略|"
    r"禁止|禁用|不得|不要|勿|\b(?:except|exclud\w*|without|never|not|omit\w*|drop\w*|ignore\w*)\b",
    re.I | re.ASCII,
)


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
            text = "\n".join(raw_lines[first - 1:last])
            text = text[anchor.get("start_offset"):anchor.get("end_offset")]
            if cached is not None and cached != text:
                return ""
        else:
            text = cached
        if evidence_fingerprint(anchor, text) == fingerprint:
            return text
    except (TypeError, ValueError):
        pass
    return ""


def _contains(text, name):
    return re.search(rf"(?<![\w.]){re.escape(name)}(?![\w.])", text, re.ASCII) is not None


@dataclass(frozen=True)
class _LinkedEvidence:
    tables: set[str]
    blocked: set[str]
    has_blocked: bool
    pairs: set[tuple[str, str]]
    explicit_mapping: bool


def _linked_evidence(source, rule) -> _LinkedEvidence:
    linked, blocked, pairs = set(), set(), set()
    has_blocked = False
    explicit_mapping = False
    key = semantic_fingerprint(rule)
    ids = {
        mid
        for link in getattr(source, "rules", ())
        if link.get("fingerprint") == key
        for mid in link.get("mention_ids", ())
    }
    for mention in getattr(source, "mentions", None) or ():
        if mention.get("mention_id") not in ids:
            continue
        for item in mention.get("physical_candidates", ()):
            is_blocked = bool(item.get("physical_mapping_blocked"))
            has_blocked |= is_blocked
            item_tables = {
                table.casefold()
                for name in ("proposed_table_ref", "verified_b_table_fqn")
                if isinstance(table := item.get(name), str) and table.strip()
            }
            if is_blocked:
                blocked.update(item_tables)
                continue
            linked.update(item_tables)
            item_fields = set()
            for name in ("proposed_column", "verified_b_column_name", "physical_column", "column"):
                value = item.get(name)
                if isinstance(value, str) and value.strip():
                    item_fields.add(value.split(".")[-1].strip().casefold())
            proposed_cols = item.get("proposed_columns")
            if isinstance(proposed_cols, (list, tuple)):
                for value in proposed_cols:
                    if isinstance(value, str) and value.strip():
                        item_fields.add(value.split(".")[-1].strip().casefold())
            for field_name in item_fields:
                for table_name in item_tables:
                    pairs.add((field_name, table_name))
            explicit_mapping |= bool(
                item.get("proposed_column")
                or item.get("verified_b_column_name")
                or (isinstance(proposed_cols, (list, tuple)) and any(proposed_cols))
            )
    allowed_tables = linked - blocked
    allowed_pairs = {(f, t) for f, t in pairs if t in allowed_tables}
    return _LinkedEvidence(allowed_tables, blocked, has_blocked, allowed_pairs, explicit_mapping)


def _linked_tables(source, rule):
    info = _linked_evidence(source, rule)
    return info.tables, info.blocked, info.has_blocked


def _tables(text, statements, linked, blocked, *, section=False, has_blocked=False):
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
            or (section and _unwrap_cell(_BULLET.sub("", text.strip())) == table)
            or (text.strip() == table and any(
                _TABLE_PREFIX.search(s.split(table)[0]) for s in statements if table in s
            ))
        ):
            yield table


_GRAIN_CLAUSE_SPLIT = re.compile(
    r"[。;；]|，\s*(?![`A-Za-z0-9_+\-*/%,，、\s]|(?:和|与|及|以及|加|并|另|或|待)|$)"
)


def _grain_clause(text, cell=False):
    if _NEGATIVE.search(text):
        return None
    if match := _GRAIN.search(text):
        value = _GRAIN_CLAUSE_SPLIT.split(match[1], 1)[0].strip()
        if value.startswith("(") and value.endswith(")"):
            value = value[1:-1]
    elif cell:
        value = _BULLET.sub("", text.strip()).strip("|").strip()
    else:
        return None
    # An empty list means an explicit but incomplete declaration. Never consume a prefix.
    if not re.fullmatch(rf"`?{_IDENTIFIER}`?(?:\s*[,，、]\s*`?{_IDENTIFIER}`?)*", value):
        return []
    return _grain({}, value)[0]


def _dimension(number, text, assertion):
    if _NEGATIVE.search(text) or _NEGATIVE.search(assertion):
        return None
    row = _dimension_row(number, [], _cells(text))
    if row and re.fullmatch(_IDENTIFIER, row.dimension) and _contains(assertion, row.dimension):
        return row
    if (match := _GROUP.search(text)) and _contains(assertion, match[1]):
        return VariantRow(number, [text], dimension=match[1])
    return None


def _plain_predicate(text):
    value = _unwrap_cell(_BULLET.sub("", text.strip()))
    value = re.sub(r"^(?:WHERE|AND|OR)\s+", "", value, flags=re.I)
    return value if _is_required_predicate(value) else ""


def _statement_matches_row(row, value):
    v_cells = _cells(value)
    if len(v_cells) > 1 and len(row.cells) > 1:
        return v_cells == row.cells
    if row.filter_kind == "required" and re.search(r"示例|样例|\bexample\b", value, re.I):
        return False
    return (
        row.predicate == value.strip("`")
        or row.predicate in v_cells
        or (row.predicate in value and _grounded_filter_expression(row.predicate, value))
    )


def _field_table_rows(text):
    """Return only rows in 涉及字段 with one explicit field and one explicit source-table column."""
    result = {}
    for number, header, cells in _rows(_sections(text).get("涉及字段", ())):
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


def _is_field_table_line(number, text, sections, raw_lines):
    if sections.get(number) != "涉及字段":
        return False
    return "|" in text or (1 <= number <= len(raw_lines) and "|" in raw_lines[number - 1])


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
    pair_supported = (field.casefold(), table_key) in linked_info.pairs
    if formula_columns is not None:
        text_supported = field.casefold() in formula_columns
    else:
        text_supported = any(
            _contains(statement, field) and _contains(statement, table)
            for statement in statements
        )
    if not (text_supported or pair_supported):
        return None
    return table


def _filter(number, text, statements, document_row):
    cells = _cells(text)
    if document_row and document_row.predicate:
        row = document_row
        if cells and cells != row.cells:
            return None
        if not cells and (row.notes or _plain_predicate(text) != row.predicate):
            return None
    elif cells:
        if document_row and document_row.unrecoverable:
            return None
        row = _filter_row(number, [], cells)
    else:
        value = _unwrap_cell(_BULLET.sub("", text.strip()))
        if predicate := _plain_predicate(value):
            row = _filter_row(number, [], [predicate])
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
        if statements and len(_cells(statements[0])) > 1 and len(row.cells) > 1:
            if _cells(statements[0]) != row.cells:
                return None
        if any(_statement_matches_row(row, value) for value in statements):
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

    def __bool__(self):
        return bool(self.tables or self.grains or self.rows or self.exclusions)

    def coordinates(self):
        return {span.start_line for _, span in (*self.tables, *self.grains, *self.rows)}

    def attach(self, candidate, peer):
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


def _contribution(claim, raw_lines, rows, dropped, sections, relationship_rows=None):
    rule = claim.statement
    statements = [rule.assertion]
    if isinstance(rule, Rule):
        statements.extend(rule.conditions)
    result = _Contribution()
    relationship_rows = relationship_rows or {}
    expected = _grain({}, getattr(rule, "grain", ""))[0]
    asserted = _grain_clause(rule.assertion)
    linked_by_source = [_linked_evidence(source, rule) for source in claim.sources]
    claim_explicit_mapping = any(info.explicit_mapping for info in linked_by_source)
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
            if number in dropped:
                continue
            span = _line_span(source, number)
            if rule.statement_type in ("filter", "exception", "boundary"):
                row = _filter(number, text, statements, rows.get(number))
                if _exclusion(rule, text, row):
                    if row or text.strip() in rule.assertion or rule.statement_type == "exception":
                        result.exclusions.append(rule.assertion)
                    continue
                if row:
                    result.rows.append((row, span))
                    continue
            if _NEGATIVE.search(rule.assertion):
                continue
            formula = rule.statement_type == "formula"
            in_field_table = _is_field_table_line(number, text, sections, raw_lines)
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
                    else _tables(
                        text,
                        [] if formula else statements,
                        linked,
                        blocked,
                        section=sections.get(number) == "涉及表",
                        has_blocked=has_blocked,
                    )
                )
            result.tables.extend((table, span) for table in tables)
            cell = bool(expected and sections.get(number) in ("物理粒度", "粒度"))
            names = _grain_clause(text, cell)
            if names is not None and (expected or asserted is not None or (
                not formula and names and all(_contains(rule.assertion, n) for n in names)
            )):
                if sliced and 1 <= number <= len(raw_lines):
                    full_names = _grain_clause(raw_lines[number - 1], cell)
                    if full_names is not None and full_names != names:
                        names = []
                if (expected and names != expected) or (asserted is not None and names != asserted):
                    names = []
                result.grains.append((names, span))
            if not formula and (row := _dimension(number, text, rule.assertion)):
                result.rows.append((row, span))
    return result


def verified_filter_lines(claim, text):
    """Only a positive predicate independently confirmed by the claim owns a line."""
    rows, sections = _physical_rows(text)
    part = _contribution(claim, text.splitlines(), rows, set(), sections)
    return {row.line for row, _ in part.rows
            if row.predicate and _is_required_predicate(row.predicate)}


def _compatible(peer, formula):
    rule, owner = peer.statement, formula.statement
    scope = " ".join((rule.applicable_scope or "").split())
    origin = _document(formula)
    return (
        origin is not None and _document(peer) == origin
        and rule.business_domain == owner.business_domain
        and (scope == " ".join(owner.applicable_scope.split()) or scope in ("全部", "不适用"))
        and overlaps(getattr(rule, "effective_from", None), getattr(rule, "effective_to", None),
                     owner.effective_from, owner.effective_to)
    )


def _filter_coordinates(f, excerpt, first):
    source = f.source_span.strip()
    pin = _PIN.fullmatch(source)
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
        if f.expression in _cells(line) or _plain_predicate(line) == f.expression:
            yield number
        elif _grounded_filter_expression(f.expression, line):
            yield number


_SQL_CONT_PREFIX = re.compile(r"^\s*(?:[+\-*/%]|\|\||\b(?:AND|OR)\b)", re.I)
_SQL_CONT_SUFFIX = re.compile(r"(?:[+\-*/%]|\|\||\b(?:AND|OR))\s*$", re.I)


def _formula_grounded(expression, excerpt):
    if _grounded_formula_expression(expression, excerpt):
        return True
    lines = excerpt.splitlines()
    for idx, line in enumerate(lines):
        if "|" in line:
            if any(_grounded_formula_expression(expression, cell) for cell in _cells(line)):
                return True
            continue
        prev = lines[idx - 1] if idx > 0 else ""
        nxt = lines[idx + 1] if idx + 1 < len(lines) else ""
        if _SQL_CONT_SUFFIX.search(prev) or _SQL_CONT_PREFIX.search(nxt):
            continue
        if _grounded_formula_expression(expression, line):
            return True
    return False


def _receipt_part(source, item, excerpt, raw_lines, sections, rule, relationship_rows=None):
    if (
        item.formula_span not in excerpt
        or not _grounded_formula_expression(item.formula, item.formula_span)
        or not _formula_grounded(item.formula, excerpt)
    ):
        return None
    linked_info = _linked_evidence(source, rule)
    linked, blocked, has_blocked = linked_info.tables, linked_info.blocked, linked_info.has_blocked
    sliced = (
        source.anchor.get("start_offset") is not None
        or source.anchor.get("end_offset") is not None
    )
    part = _Contribution()
    relationship_rows = relationship_rows or {}
    parsed_formula = _parse_doris(item.formula)
    formula_cols = (
        {col.name.casefold() for col in parsed_formula.find_all(exp.Column)}
        if parsed_formula is not None
        else set()
    )
    operand_tables = defaultdict(set)
    for number, text in enumerate(excerpt.splitlines(), source.anchor["start_line"]):
        span = _line_span(source, number)
        if _is_field_table_line(number, text, sections, raw_lines):
            relation = relationship_rows.get(number)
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
                if relation_table in item.source_tables:
                    part.tables.append((relation_table, span))
            tables = ()
        else:
            tables = _tables(
                text,
                [text],
                linked,
                blocked,
                section=sections.get(number) == "涉及表",
                has_blocked=has_blocked,
            )
        part.tables.extend((t, span) for t in tables if t in item.source_tables)
        cell = sections.get(number) in ("物理粒度", "粒度")
        names = _grain_clause(text, cell)
        if sliced and names and 1 <= number <= len(raw_lines):
            full_names = _grain_clause(raw_lines[number - 1], cell)
            if full_names is not None and full_names != names:
                names = []
        if names and names == item.grain_columns:
            part.grains.append((names, span))
        row = _dimension(number, text, text)
        if row and row.dimension in item.dimensions:
            part.rows.append((row, span))
    def _same_table(left: str, right: str) -> bool:
        left, right = left.casefold(), right.casefold()
        return left == right or left.endswith("." + right) or right.endswith("." + left)

    for tables in operand_tables.values():
        table_list = list(tables)
        if any(
            not _same_table(a, b)
            for idx, a in enumerate(table_list)
            for b in table_list[idx + 1 :]
        ) or any(
            not any(_same_table(t, decl) for decl in item.source_tables)
            for t in table_list
        ):
            return None
    if (set(item.source_tables) != {t for t, _ in part.tables}
            or (item.grain_columns and not part.grains)
            or set(item.dimensions) != {row.dimension for row, _ in part.rows}):
        return None
    return part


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
        if not values and not _formula_grounded(rhs, excerpt):
            rejected.extend(group)
            return None
        for item in values:
            part = _receipt_part(
                source, item, excerpt, raw_lines, sections, issuer, relationship_rows
            )
            if part is None or (
                is_sql_metric_expression(rhs)
                and not _grounded_formula_expression(rhs, item.formula)
            ):
                rejected.extend(group)
                return None
            parts.append(part)
            for f in item.filters:
                coordinates = list(_filter_coordinates(f, excerpt, source.anchor["start_line"]))
                if not coordinates:
                    rejected.extend(group)
                    return None
                verified.append((f, coordinates))
    physical = SqlVariantEvidence(
        domain=rule.business_domain, metric_name=rule.target, formula=expression
    )
    candidate = VariantCandidate(primary, physical, False, corroborating=others)
    for claim in group:
        signatures = {item.model_dump_json(exclude={"candidate_id"})
                      for _, values in evidence[id(claim)] for item in values}
        candidate.ambiguous |= len(signatures) > 1
    candidate.ambiguous |= any(item.formula != expression for item in items)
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


def _assign_peers(claims, candidates, aliases, reserved, multiple, raw_lines, rows, sections,
                  dropped, excluded, cited, project_targets, relationship_rows=None):
    proposed = []
    ownership = defaultdict(set, {n: set(ids) for n, ids in cited.items()})
    ambiguous, covered = [], set()
    for peer in claims:
        rule = peer.statement
        if rule.statement_type in ("formula", "skip", "reference", "scenario"):
            continue
        part = _contribution(peer, raw_lines, rows, dropped, sections, relationship_rows)
        if not part:
            continue
        target, obj = rule.target.casefold(), getattr(rule, "object", "").casefold()
        possible = [c for c in candidates if _compatible(peer, c.claim)]
        named = {target, obj} & reserved
        if named:
            possible = [c for c in possible if named <= aliases[id(c)]]
        elif target in project_targets:
            continue
        references = {key for n in part.coordinates() for key in cited.get(n, ())}
        if references and not named:
            possible = [c for c in possible if id(c) in references]
        if not possible:
            continue
        if len(possible) > 1 or (multiple and not named and not references):
            for owner in possible:
                owner.ambiguous = True
            ambiguous.append(peer)
            covered.update(row.line for row, _ in part.rows if row.predicate)
            continue
        owner = possible[0]
        ignored = excluded.get(owner.claim.statement.target.casefold(), set())
        kept = []
        for row, span in part.rows:
            if _excluded_note(row, span, ignored):
                covered.add(row.line)
            else:
                kept.append((row, span))
        part.rows = kept
        if part:
            proposed.append((peer, part, owner))
            for n in part.coordinates():
                ownership[n].add(id(owner))
            covered.update(row.line for row, _ in part.rows if row.predicate or row.notes)

    conflicts = {n for n, ids in ownership.items() if len(ids) > 1}
    for candidate in candidates:
        candidate.ambiguous |= any(id(candidate) in ownership[n] for n in conflicts)
        rules = [candidate.claim.statement]
        rules.extend(p.statement for p, _, c in proposed if c is candidate)
        starts = [r.effective_from for r in rules if getattr(r, "effective_from", None)]
        ends = [r.effective_to for r in rules if getattr(r, "effective_to", None)]
        candidate.period_conflict = bool(starts and ends and max(starts) > min(ends))
    for peer, part, owner in proposed:
        if conflicts & part.coordinates():
            ambiguous.append(peer)
        elif owner.period_conflict:
            owner.peers.append(peer)
        else:
            owner.composed_sources |= bool(part.tables)
            part.attach(owner, peer)
    return ambiguous, ownership, covered


def _physical_rows(text):
    sections = _sections(text)
    headings = {n: name for name, entries in sections.items() for n, _ in entries}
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
            if predicate := _plain_predicate(row.cells[0]):
                row = _filter_row(row.line, [], [predicate])
        rows[row.line] = row
    return rows, headings


def compose_structured_variants(
    claims, evidence, text, lines, all_targets, excluded_spans, dropped_lines,
    frozen_formula_targets, owner_aliases, rejected,
):
    """Assign claim-local evidence first, then check document-wide WHERE coverage."""
    raw_lines = text.splitlines()
    dropped = set(dropped_lines or ())
    rows, sections = _physical_rows(text)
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
            part = _contribution(claim, raw_lines, rows, dropped, sections, relationship_rows)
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
    ambiguous, ownership, covered = _assign_peers(
        claims, candidates, aliases, reserved, multiple, raw_lines, rows, sections, dropped,
        excluded_spans or {}, cited, {t.casefold() for t in all_targets or ()}, relationship_rows,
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
        if len(ownership[number]) > 1:
            # All competing owners already carry the ambiguity diagnostic.
            continue
        if not ownership[number] or not row.predicate:
            if number not in covered:
                for candidate in candidates:
                    candidate.filter_mismatch = True
            continue
        key = next(iter(ownership[number]))
        by_owner[key][_canonical_filter_list([row.predicate])].append(row)
    _apply_structured_filters(candidates, filters, lines, by_owner, covered)
    return candidates, ambiguous
