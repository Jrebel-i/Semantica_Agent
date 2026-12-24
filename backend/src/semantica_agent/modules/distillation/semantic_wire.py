"""Request-local Stage 2 identities and pointers over frozen evidence."""

from collections import Counter
from types import SimpleNamespace
from typing import Annotated, Literal

from pydantic import Field

from semantica_agent.semantic_audit.contracts import Key, Record, Text
from semantica_agent.semantic_audit.wire import (
    EvidenceIndex,
    EvidencePointer,
    EvidenceRef,
    LinePair,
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
)

_WireLabel = Annotated[str, Field(max_length=256)]


class WireRule(Record):
    target: _Label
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


class Stage2WirePhysicalFilter(Record):
    kind: Literal["REQUIRED", "EXPLORATORY", "EXAMPLE", "EXPLANATORY"]
    expression: Text
    evidence: EvidenceRef


class Stage2WirePhysical(Record):
    claim_index: int = Field(ge=0)
    formula: Text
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
            rule = Rule.model_validate(data).model_dump()
        else:
            rule = item.rule.model_dump()
        base = stable_id("claim", key, item.lines, rule, mentions)
        cid = stable_id(f"r_{ev.start_line}_{ev.end_line}", base, counts[base])
        counts[base] += 1
        coverage[key]["rule_ids"].append(cid)
        ordered.append((key, cid))
        groups[routes[item.rule.statement_type]].append(
            dict(id=cid, source_id=key, quote=ev.text, rule=rule, mention_ids=mentions)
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
        physical.append(
            dict(
                item.model_dump(exclude={"claim_index", "evidence", "filters"}),
                candidate_id=cid,
                formula_span=index.resolve(key, item.evidence).text,
                filters=[
                    dict(
                        kind=f.kind,
                        expression=f.expression,
                        source_span=index.resolve(key, f.evidence).text,
                    )
                    for f in item.filters
                ],
            )
        )
    return dict(
        groups,
        source_coverage=list(coverage.values()),
        intra_batch_conflicts=[],
        unresolved_subterms=[i.model_dump() for i in wire.unresolved_subterms],
        physical_evidence=physical,
    )


def repair_payload(index, group, candidate, decision):
    rows, aliases, _ = candidate_payload(index, group, candidate, [], None)
    defects = {}
    for key, claims in aliases.items():
        by_id = {cid: alias for alias, cid in claims.items()}
        defects[key] = []
        for defect in decision.defects_by_source[key]:
            data = defect.model_dump(exclude={"claim_id", "quote"}, exclude_none=True)
            if defect.claim_id:
                data["claim_id"] = by_id[defect.claim_id]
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
    return list(rows.values()), aliases, evidence
