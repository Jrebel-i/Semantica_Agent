"""Extract physical declarations and prepare native SQL variant candidates in memory."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

import sqlglot
from sqlglot import exp

from semantica_agent.modules.semantics.extensions import rule_has_expression
from semantica_agent.modules.semantics.native import Invalid, check_scalars
from semantica_agent.modules.semantics.topics import parse_topic

from .feedback import digest
from .formula_syntax import looks_like_aggregate, split_top_level_assignment
from .sql_variant_admission import SqlVariantEvidence
from .topic_evidence import SourceSpan

if TYPE_CHECKING:
    from .native_plan import Claim

_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]*"
_BULLET = re.compile(r"^(?:[-*+] |\d+[.)] )\s*")
_PLACEHOLDER = re.compile(r"<[^<>\s]+>|\bSTR_TO_TIME\b", re.I)
_EXAMPLE_NOTE = re.compile(
    r"^(?:(?:时间|日期)?(?:筛选|过滤|条件)?[（(])?(?:值)?仅(?:为)?示例[）)]?$"
    r"|^[（(]?示例[）)]?$"
)
_EXPLORATORY_NOTE = re.compile(r"(?:业务筛选\(不固定\)|\(不固定\)|不固定)")
_PREDICATES = {"条件", "过滤条件", "筛选条件", "谓词", "predicate", "filter", "where", "where条件"}
_NOTES = {"说明", "备注", "描述", "note", "description"}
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


def source_pairs(claim):
    return {(row.anchor["doc_id"], row.anchor["version_id"]) for row in claim.sources}


def _sections(text):
    sections: dict[str, list[tuple[int, str]]] = {}
    current = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if heading := re.match(r"^(#{1,6})\s*(.+)", line):
            current = (
                re.sub(r"\s+", "", heading[2]).rstrip("：:").upper()
                if len(heading[1]) == 2
                else None
            )
            if current is not None:
                sections.setdefault(current, [])
        elif current and line:
            sections[current].append((number, line))
    return sections


def _cells(line):
    if "|" not in line:
        return []
    body = line.strip().removeprefix("|").removesuffix("|")
    return [cell.strip().strip("`").strip() for cell in body.split("|")]


def _separator(cells):
    return cells and all(re.fullmatch(r":?-+:?", cell) for cell in cells)


def _rows(lines):
    rows = [(number, _cells(line)) for number, line in lines]
    header = []
    previous = 0
    for i, (number, cells) in enumerate(rows):
        if previous + 1 != number or not cells:
            header = []
        previous = number
        if not cells or _separator(cells):
            continue
        if i + 1 < len(rows) and rows[i + 1][0] == number + 1 and _separator(rows[i + 1][1]):
            header = [re.sub(r"\s+", "", value.casefold()) for value in cells]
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


def _filter_row(number, header, cells):
    result = VariantRow(number, cells)
    if (
        not cells
        or _separator(cells)
        or (not header and cells[0].casefold() in _PREDICATES | _NOTES)
    ):
        return result
    predicate = _column(header, cells, _PREDICATES, None if header else 0)
    notes = (
        [v for h, v in zip(header, cells, strict=False) if h in _NOTES] if header else cells[1:2]
    )
    result.notes = [note for note in notes if note not in ("", "—", "-")]
    if predicate in ("", "—", "-"):
        return result
    result.predicate = predicate
    normalized = [re.sub(r"\s+", "", unicodedata.normalize("NFKC", note)) for note in result.notes]
    if normalized and all(_EXPLORATORY_NOTE.fullmatch(note) for note in normalized):
        result.filter_kind = "exploratory"
    elif _PLACEHOLDER.search(predicate) or (
        normalized and all(_EXAMPLE_NOTE.fullmatch(note) for note in normalized)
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


def _document_rows(sections):
    for row in _rows(sections.get("WHERE过滤条件", ())):
        yield _filter_row(*row)
    for row in _rows(sections.get("维度可拆解性", ())):
        if dimension := _dimension_row(*row):
            yield dimension


@dataclass
class VariantCandidate:
    claim: Claim
    evidence: SqlVariantEvidence
    override: bool
    peers: list[Claim] = field(default_factory=list)
    note_spans: dict[str, list[SourceSpan]] = field(default_factory=lambda: defaultdict(list))
    ambiguous: bool = False
    explicit_grain_invalid: bool = False

    rows: list[tuple[VariantRow, list[SourceSpan], Claim | None]] = field(default_factory=list)

    def add_row(self, row, spans, peer=None):
        self.rows.append((row, spans, peer))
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
    if kind == "filter" and not (cells or rule_has_expression(text)):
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


def document_variants(claims, text, lines, overrides, *, all_targets=None):
    formulas = [c for c in claims if c.statement.statement_type == "formula"]
    if not formulas:
        return [], []
    sections = _sections(text)
    targets = {c.statement.target.casefold() for c in formulas} | set(all_targets or ())
    candidates = [v for c in formulas if (v := _candidate(c, sections, overrides))]
    if not candidates:
        return [], []
    rows = list(_document_rows(sections))
    ambiguous_peers = []
    attributed = set()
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
        owner.peers.append(peer)
        spans = [lines[row.line]] if row.line and row.line in lines else []
        owner.add_row(row, spans or list(peer.spans()), peer)
    for row in rows:
        if row.line in attributed or not (row.predicate or row.dimension or row.notes):
            continue
        if len(candidates) > 1:
            for candidate in candidates:
                candidate.ambiguous = True
        else:
            candidates[0].add_row(row, [lines[row.line]] if row.line in lines else [])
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
        if candidate.claim is claim:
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
    words = []
    for word in text.split():
        try:
            check_scalars(word)
        except Invalid:
            continue
        words.append(word)
    return " ".join(words)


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
