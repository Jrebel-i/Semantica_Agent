"""Request-local Stage 2 identities and pointers over frozen evidence."""

from collections import Counter
from types import SimpleNamespace
from typing import Annotated, Literal

from pydantic import Field, field_validator

from semantica_agent.semantic_audit.contracts import Key, Record, Text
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


class Stage2EvidenceIndex(EvidenceIndex):
    def __init__(self, sources):
        sources = tuple(sources)
        super().__init__(_span(source) for source in sources)
        self.mentions = {
            s["id"]: {f"u{i}": m["mention_id"] for i, m in enumerate(s["mentions"], 1)}
            for s in sources
        }

    def source_payload(self, source, *, blind=False):
        key = source["id"]
        data = self.payload(key)
        if not blind:
            data["mentions"] = [
                dict({k: v for k, v in m.items() if v and not k.startswith("_")}, mention_id=alias)
                for alias, m in zip(self.mentions[key], source["mentions"], strict=True)
            ]
        return data

    def claim_evidence(self, claim):
        _, first, last, _ = claim["id"].split("_", 3)
        ev = self.resolve(claim["source_id"], EvidencePointer(lines=[int(first), int(last)]))
        if ev.text != claim["quote"]:
            raise ValueError("INVALID_EVIDENCE")
        return ev


def normalize_extract(wire: Stage2ExtractWireV3, index: Stage2EvidenceIndex):
    groups = {group: [] for group in legacy._GROUPS}
    routes = {kind: group for group, types in legacy._GROUPS.items() for kind in types}
    coverage = {key: dict(source_id=key, rule_ids=[]) for key in index.mentions}
    ordered = []
    counts = Counter()
    for item in wire.claims:
        key = item.source_id
        ev = index.resolve(key, EvidencePointer(lines=item.lines))
        aliases = index.mentions[key]
        if item.mention_ids is not None and not set(item.mention_ids) <= aliases.keys():
            raise ValueError("UNKNOWN_ALIAS")
        mentions = None if item.mention_ids is None else [aliases[a] for a in item.mention_ids]
        if mentions is None and len(aliases) == 1:
            mentions = list(aliases.values())
        if isinstance(item.rule, WireRule):
            data = item.rule.model_dump()
            for name in ("unit", "precision", "grain"):
                value = data.get(name)
                if value is None or not value.strip():
                    data[name] = "不适用"
            rule = statement_data(Rule.model_validate(data))
        else:
            rule = statement_data(item.rule)
        base = stable_id("claim", key, item.lines, rule, mentions)
        cid = stable_id(f"r_{ev.start_line}_{ev.end_line}", base, counts[base])
        counts[base] += 1
        coverage[key]["rule_ids"].append(cid)
        ordered.append((key, cid))
        groups[routes[item.rule.statement_type]].append(
            dict(
                id=cid,
                source_id=key,
                quote=ev.text,
                rule=rule,
                mention_ids=mentions,
                source_evidence_spans=[
                    index.resolve(key, ref).text for ref in item.source_evidence_refs
                ],
                source_evidence_refs=[ref.model_dump() for ref in item.source_evidence_refs],
            )
        )
    for row in wire.pending:
        entry = coverage.get(row.source_id)
        if not entry or entry["rule_ids"] or "pending_reason" in entry:
            raise ValueError("INVALID_PENDING")
        entry["pending_reason"] = row.reason
    physical = []
    for item in wire.physical_evidence:
        if item.claim_index >= len(ordered):
            raise ValueError("INVALID_CLAIM_INDEX")
        key, cid = ordered[item.claim_index]
        rule = wire.claims[item.claim_index].rule
        if rule.statement_type != "formula" or not rule.formula:
            raise ValueError("物理证据归属无效")
        formula = (
            item.formula
            if item.formula is not None
            else split_top_level_assignment(rule.formula)[1]
        )
        filters = []
        for f in item.filters:
            span = index.resolve(key, f.evidence).text
            expression = f.expression if f.expression is not None else span.strip()
            filters.append(dict(kind=f.kind, expression=expression, source_span=span))
        physical.append(
            dict(
                item.model_dump(exclude={"claim_index", "evidence", "filters", "formula"}),
                candidate_id=cid,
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


_EXPECTED_FIELDS = {
    "EXCEPTION_OMISSION": "exceptions",
    "CONDITION_OMISSION": "conditions",
    "CLASSIFICATION_LOSS": "statement_type",
    "FORMULA_OR_UNIT_DRIFT": "formula/unit",
    "SCOPE_DRIFT": "applicable_scope",
    "MISSING_OBLIGATION": "claims / obligations",
}


def repair_payload(index, group, candidate, decision, *, inventories=None, obligation_map=None):
    rows, aliases, _ = candidate_payload(index, group, candidate, [], None)
    row_by_key = {row["id"]: row for row in rows}
    alias_by_oid = {}
    if inventories:
        for key, row in row_by_key.items():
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
                    if sig in seen:
                        alias_by_oid[(role, key, obl.id)] = seen[sig]
                        continue
                    alias = f"o{len(entries) + 1}"
                    seen[sig] = alias
                    alias_by_oid[(role, key, obl.id)] = alias
                    item = dict(
                        id=alias,
                        kind=obl.kind,
                        polarity=obl.polarity,
                    )
                    if ptr is not None:
                        item["evidence"] = ptr
                    if obl.value_or_operator is not None:
                        item["value_or_operator"] = obl.value_or_operator
                    if obl.applies_to is not None:
                        item["applies_to"] = obl.applies_to
                    entries.append(item)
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
            if use_index_refs:
                indexed_ref = index_refs[defect_idx]
                if indexed_ref in alias_by_oid:
                    matched_aliases = [alias_by_oid[indexed_ref]]
                    if defect.code == "MISSING_OBLIGATION":
                        claimed_missing.add(matched_aliases[0])
            if not matched_aliases:
                sig_key = (key, defect.code, defect.quote, defect.detail)
                explicit_aliases = list(
                    dict.fromkeys(
                        alias_by_oid[ref]
                        for ref in by_defect_sig.get(sig_key, ())
                        if ref in alias_by_oid
                    )
                )
                cursor = sig_cursors.get(sig_key, 0)
                if cursor < len(explicit_aliases):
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
            item = dict(
                id=alias,
                lines=[ev.start_line, ev.end_line],
                rule={k: v for k, v in claim["rule"].items() if v not in (None, [], "")},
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
