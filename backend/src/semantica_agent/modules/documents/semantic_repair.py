from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from typing import Literal

from semantica_agent.semantic_audit.wire import (
    EvidenceIndex,
    ResolvedEvidence,
    canonical_bytes,
    stable_id,
)

from .semantic_extraction import (
    MAPPING_FIELDS,
    REDACTED_MAPPING,
    Stage1ExtractResponse,
    _anchored,
    _contains,
    _disclosed_by_tokens,
    _fold,
    safe_question,
)
from .semantic_wire import (
    KnowledgeRepairWireV3,
    Stage1ExtractWireV3,
    Stage1RepairWireV3,
    materialize_extract_v3,
    resolve_question_side,
)

_WRITABLE = ("mentions", "candidates", "questions")


class PatchValidationError(ValueError):
    def __init__(self, diagnostic_code):
        self.diagnostic_code = diagnostic_code
        super().__init__(diagnostic_code)


@dataclass(frozen=True)
class ObligationRef:
    role: str
    source_id: str
    obligation_id: str
    kind: str
    polarity: str
    evidence: ResolvedEvidence
    value_or_operator: str | None
    applies_to: str | None


@dataclass(frozen=True)
class RepairTarget:
    target_id: str
    source_id: str
    defect_codes: tuple[str, ...]
    obligations: tuple[ObligationRef, ...]
    affected_mention_ids: tuple[str, ...]
    affected_candidate_ids: tuple[str, ...]
    affected_question_ids: tuple[str, ...]
    evidence: tuple[ResolvedEvidence, ...]
    hints: tuple[str, ...]
    base_digest: str
    unresolved_ids: tuple[str, ...] = ()

    @property
    def records(self):
        return frozenset(
            self.affected_mention_ids
            + self.affected_candidate_ids
            + self.affected_question_ids
            + self.unresolved_ids
        )


@dataclass(frozen=True)
class RepairPlan:
    piece_number: int
    repair_round: Literal[1]
    original_result_digest: str
    frozen_source_ids: frozenset[str]
    writable_source_ids: frozenset[str]
    targets: tuple[RepairTarget, ...]
    dependency_digest: str
    inventory_digest: str
    initial_vote_digest: str
    defect_targets: tuple[tuple[str, int, tuple[str, ...]], ...] = ()

    def __post_init__(self):
        if type(self.repair_round) is not int or self.repair_round != 1:
            raise ValueError("INVALID_REPAIR_ROUND")

    def identity(self):
        return dict(
            repair_round=1,
            original_result_digest=self.original_result_digest,
            target_digest=digest([asdict(t) for t in self.targets]),
            inventory_digest=self.inventory_digest,
            initial_vote_digest=self.initial_vote_digest,
            dependency_digest=self.dependency_digest,
            patch_protocol="obligation-patch-v1",
        )

    def unresolved_defects(self, source_id, defects, unresolved_ids, valid_claim_ids):
        mapping = {idx: set(tids) for key, idx, tids in self.defect_targets if key == source_id}
        result = []
        for idx, defect in enumerate(defects):
            if defect.severity != "SUBSTANTIVE":
                continue
            tids = mapping.get(idx)
            if tids is not None and not (tids & unresolved_ids):
                continue
            result.append(fit_defect(defect, valid_claim_ids))
        return result


@dataclass(frozen=True)
class RepairComponent:
    component_id: str
    targets: tuple[RepairTarget, ...]
    writable_records: frozenset[str]
    readonly_dependencies: tuple[ResolvedEvidence, ...]


@dataclass(frozen=True)
class PatchMergeResult:
    extraction: Stage1ExtractResponse
    touched_source_ids: frozenset[str]
    audit_dependency_closure: frozenset[str]
    unresolved_target_ids: frozenset[str]
    ineffective_targets: frozenset[str]
    blocked_question_sources: frozenset[str] = frozenset()
    question_writers: tuple[tuple[str, str], ...] = ()


def fit_defect(defect, valid_claim_ids):
    if defect.claim_id and defect.claim_id not in valid_claim_ids:
        return defect.model_copy(update={"claim_id": None})
    return defect


def digest(data):
    return sha256(canonical_bytes(data)).hexdigest()


def _bounds(item):
    return (item.start_line, item.start_offset or 0), (
        item.end_line,
        item.end_offset or float("inf"),
    )


def overlap(a, b):
    left, right = _bounds(a)
    other_left, other_right = _bounds(b)
    return left < other_right and other_left < right


def resolved(span, record):
    return ResolvedEvidence(
        span.source_id,
        span.section_id,
        record.start_line,
        record.end_line,
        record.start_offset,
        record.end_offset,
        _anchored(record, span),
    )


def compact_claim(m):
    data = dict(
        term=m.normalized_term,
        type=m.statement_type,
        claim=m.summary_claim,
        lines=[m.start_line, m.end_line],
        domain=m.business_domain,
        scope=m.applicable_scope,
        effective_from=m.effective_from,
        effective_to=m.effective_to,
        conditions=m.conditions,
        exceptions=m.exceptions,
        unresolved=m.unresolved_terms,
        temporal_change=m.triage_category == "DISCUSSION_OR_TEMPORAL",
    )
    return {k: v for k, v in data.items() if v}


def compact_candidate(candidate):
    return dict(
        lines=[candidate.start_line, candidate.end_line],
        **candidate.model_dump(include={"term", "summary", *MAPPING_FIELDS}, exclude_none=True),
    )


def _pop_binding(entries, defect):
    # Prefer matching detail, then claim, then the first entry in receipt order.
    def priority(i):
        _, detail, ids = entries[i]
        return detail != defect.detail, defect.claim_id is not None and defect.claim_id not in ids

    return entries.pop(min(range(len(entries)), key=priority))[0]


def build_repair_plan(
    *, piece_number, spans, extraction, inventories, votes, decision, writable_source_ids, evidence
):
    all_ids = frozenset(s.source_id for s in spans)
    writable = (
        frozenset(writable_source_ids)
        & decision.repairable_source_ids - decision.blocking_source_ids
    )
    targets = {}
    defect_map = []
    unresolved = defaultdict(list)
    for uid, item in extraction.unresolved_index().items():
        unresolved[item.source_id].append((uid, item.reason))
    parts = extraction.by_source([s for s in spans if s.source_id in writable])
    inventory_data = {}
    refs = {}
    for role, rows in inventories.items():
        inventory_data[role] = {}
        for key, row in rows.items():
            inventory_data[role][key] = []
            for o in row.obligations:
                identity = role, key, o.id
                ref = ObligationRef(
                    *identity,
                    o.kind,
                    o.polarity,
                    evidence.obligation_evidence[identity],
                    o.value_or_operator,
                    o.applies_to,
                )
                refs[identity] = ref
                inventory_data[role][key].append(asdict(ref))

    def collect(span):
        key = span.source_id
        part = parts[key]
        claims = {m.mention_id: m for m in part.mentions}
        span_questions = tuple(
            q
            for q in extraction.business_questions
            if any(span.contains(n, n) for n in (q.left_line, q.right_line))
        )
        base = digest(part.model_dump())

        def add(code, mids=(), ev=None, ref=None, detail=None, *, fallback=False, uid=None):
            anchors = [a for a in (ev, ref.evidence if ref else None) if a is not None]
            candidates = qids = ()
            mention_only = code in _MENTION_ONLY_DEFECTS
            if code == "MISSING_OBLIGATION":
                mids = ()
                fallback = False
            elif not fallback and not mids:
                mids = tuple(
                    m.mention_id for m in part.mentions if any(overlap(m, a) for a in anchors)
                )
                if not mention_only:
                    if not mids:
                        candidates = tuple(
                            c.candidate_id
                            for c in part.candidates
                            if any(overlap(c, a) for a in anchors)
                        )
                    if ev is not None and ref is None and code in (None, "UNRESOLVED_REFERENCE"):
                        qids = tuple(
                            q.question_id
                            for q in span_questions
                            if any(
                                span.contains(n, n) and ev.start_line <= n <= ev.end_line
                                for n in (q.left_line, q.right_line)
                            )
                        )
                fallback = (
                    (not mids and bool(claims))
                    if mention_only
                    else (not (mids or candidates or qids) and bool(claims or part.candidates))
                )
            if fallback:
                mids = tuple(claims)
                if not mention_only:
                    candidates = tuple(c.candidate_id for c in part.candidates)
                if code is None and uid is None:
                    qids = tuple(q.question_id for q in span_questions)
            anchors.extend(resolved(span, claims[mid]) for mid in mids)
            if not anchors or fallback:
                anchors.append(resolved(span, span))
            anchors = tuple(
                sorted(
                    set(anchors),
                    key=lambda a: (
                        a.start_line,
                        a.start_offset or 0,
                        a.end_line,
                        a.end_offset or 0,
                    ),
                )
            )
            tid = stable_id(
                "t", key, code, sorted(mids), candidates, qids, [asdict(a) for a in anchors], uid
            )
            prior = targets.get(tid)
            obligations = prior.obligations if prior else ()
            if ref and ref not in obligations:
                obligations += (ref,)
            hints = list(
                dict.fromkeys(prior.hints if prior else decision.repair_hints_by_source[key])
            )
            if detail and detail not in hints:
                hints.append(detail)
            targets[tid] = RepairTarget(
                tid,
                key,
                (code,) if code else (),
                obligations,
                tuple(mids),
                candidates,
                qids,
                anchors,
                tuple(hints),
                base,
                (uid,) if uid else (),
            )
            return tid

        handled = defaultdict(list)
        for role, rows in votes.items():
            vote = rows[key]
            bound = False
            for b in getattr(vote, "bindings", ()):
                if not any(d.severity == "SUBSTANTIVE" and d.code == b.code for d in vote.defects):
                    continue
                ref = refs[role, key, b.obligation_id] if b.obligation_id else None
                tid = add(b.code, b.claim_ids, b.evidence, ref, b.detail)
                handled[b.code, b.evidence.text if b.evidence else None].append(
                    (tid, b.detail, tuple(b.claim_ids))
                )
                bound = True
            for d in vote.dispositions:
                if d.disposition == "COVERED":
                    continue
                ref = refs[role, key, d.obligation_id]
                code = "MISSING_OBLIGATION" if d.disposition == "MISSING" else "CONDITION_OMISSION"
                tid = add(code, d.claim_ids, ref=ref)
                handled[code, ref.evidence.text].append((tid, None, tuple(d.claim_ids)))
                bound = True
            if not bound and vote.verdict == "FAIL_REPAIRABLE":
                add(None, fallback=True)
        # Extraction defects precede verifier defects in quorum order. A verifier
        # binding with no quote must never consume a source or mention marker.
        source_markers = defaultdict(list)
        for uid, reason in unresolved[key]:
            tid = add("UNRESOLVED_REFERENCE", detail=reason, uid=uid, fallback=True)
            source_markers[reason].append(tid)
        marked_mentions = {mid for mid, m in claims.items() if m.unresolved_terms}
        for idx, defect in enumerate(decision.defects_by_source[key]):
            if defect.severity != "SUBSTANTIVE":
                continue
            if defect._binding:
                role, source, oid, mids = defect._binding
                if source != key:
                    raise ValueError("FOREIGN_OBLIGATION")
                tid = add(defect.code, mids, ref=refs[role, source, oid], detail=defect.detail)
            elif (
                defect.code == "UNRESOLVED_REFERENCE"
                and defect.quote is None
                and defect.claim_id is None
                and source_markers[defect.detail]
            ):
                tid = source_markers[defect.detail].pop(0)
            elif defect.code == "UNRESOLVED_REFERENCE" and defect.claim_id in marked_mentions:
                marked_mentions.remove(defect.claim_id)
                tid = add(defect.code, (defect.claim_id,), detail=defect.detail)
            elif entries := handled[defect.code, defect.quote]:
                tid = _pop_binding(entries, defect)
            elif defect.claim_id:
                tid = add(defect.code, (defect.claim_id,), detail=defect.detail)
            else:
                tid = add(defect.code, detail=defect.detail, fallback=True)
            defect_map.append((key, idx, (tid,)))

    for span in spans:
        if span.source_id in writable:
            collect(span)
    return RepairPlan(
        piece_number,
        1,
        digest(extraction.model_dump()),
        all_ids - writable,
        writable,
        tuple(targets.values()),
        digest(
            dict(
                sources=[[s.interval().as_list(), digest(s.text)] for s in spans],
                writes={t.target_id: sorted(t.records) for t in targets.values()},
                questions=[q.model_dump() for q in extraction.business_questions],
            )
        ),
        digest(inventory_data),
        digest(
            {role: {k: v.model_dump() for k, v in rows.items()} for role, rows in votes.items()}
        ),
        tuple(defect_map),
    )


def _index_evidence(intervals, target, ordinal):
    # Each half-open interval is a disjoint union segment. An incoming anchor
    # can overlap only its predecessor and the following starts below its end.
    hits = set()
    for item in target.evidence:
        left, right = _bounds(item)
        if not intervals or intervals[-1][1] <= left:
            intervals.append((left, right, ordinal))
            continue
        start = bisect_left(intervals, (left,))
        if start and intervals[start - 1][1] > left:
            start -= 1
        end = start
        while end < len(intervals) and intervals[end][0] < right:
            a, b, owner = intervals[end]
            left, right = min(left, a), max(right, b)
            hits.add(owner)
            end += 1
        intervals[start:end] = [(left, right, ordinal)]
    hits.discard(ordinal)
    return hits


def _connected_groups(entries, *, include_evidence=False):
    groups, writers, owners = {}, {}, {}
    evidence = defaultdict(list)
    for entry in entries:
        alias, target = entry
        records = target.records
        hits = {owners[writers[r]] for r in records if r in writers}
        if include_evidence:
            prior = _index_evidence(evidence[target.source_id], target, alias)
            hits.update(owners[n] for n in prior)

        # A joined group moves to the tail. Keep its members in the previous
        # groups' order because component IDs and repair aliases depend on it.
        ordered = [k for k in groups if k in hits] if len(hits) > 1 else list(hits)
        key = ordered[0] if ordered else alias
        group = groups.pop(key, [])
        for old in ordered[1:]:
            moved = groups.pop(old)
            group.extend(moved)
            for moved_alias, _ in moved:
                owners[moved_alias] = key
        for record in records:
            writers[record] = alias
        owners[alias] = key
        group.append(entry)
        groups[key] = group
    return groups.values()


def repair_components(plan, original, index):
    if not plan.targets:
        return []
    result = []
    question_ids = {q.question_id for q in original.business_questions}
    entries = enumerate(plan.targets)
    groups = (
        [entries] if len(plan.targets) == 1 else _connected_groups(entries, include_evidence=True)
    )
    for members in groups:
        group = tuple(target for _, target in members)
        records = (
            frozenset(group[0].records)
            if len(group) == 1
            else frozenset().union(*(t.records for t in group))
        )
        deps = ()
        if not question_ids.isdisjoint(records):
            sources = {t.source_id for t in group}
            deps = tuple(
                dict.fromkeys(
                    ev
                    for q in original.business_questions
                    if q.question_id in records
                    for ev in (index.full_line(q.left_line), index.full_line(q.right_line))
                    if ev.source_id not in sources
                )
            )
        result.append(
            RepairComponent(
                stable_id("component", [t.target_id for t in group]), group, records, deps
            )
        )
    return result


@dataclass(frozen=True)
class PatchBatch:
    targets: dict[str, RepairTarget]
    aliases: dict[str, str]
    patches: list
    allowed_lines: frozenset[int]
    component_ids: dict[str, str]
    allowed_resolutions: dict[str, frozenset[str]]
    blocked_candidates: dict[int, tuple[str, ...]]


def mapping_entries(rejected):
    for entry in rejected:
        if not isinstance(entry, list) or len(entry) != 3:
            raise ValueError("INVALID_MAPPING_RECEIPT")
        row, index, names = entry
        if (
            type(index) is not int
            or index < 0
            or not isinstance(names, list)
            or not names
            or not all(isinstance(n, str) and "proposed_" + n in MAPPING_FIELDS for n in names)
            or len(set(names)) != len(names)
        ):
            raise ValueError("INVALID_MAPPING_RECEIPT")
        yield row, index, tuple("proposed_" + n for n in names)


def repair_request(components, original, index, *, parts=None):
    targets = {f"t{i}": t for i, t in enumerate((t for c in components for t in c.targets), 1)}
    keys = dict.fromkeys(t.source_id for t in targets.values())
    if parts is None:
        parts = original.by_source([s for s in index.spans if s.source_id in keys])
    aliases = {}
    current = defaultdict(list)
    surviving_claims = set()
    surviving_candidates = set()
    records = {r for c in components for r in c.writable_records}

    def register(name, identifier, key, data):
        alias = f"{name[0]}{len(current[name]) + 1}"
        aliases[identifier] = alias
        current[name].append(dict(id=alias, source_id=key, **data))

    for span in index.spans:
        key = span.source_id
        if key not in keys:
            continue
        part = parts[key]
        for m in part.mentions:
            if m.mention_id in records:
                register("mentions", m.mention_id, key, compact_claim(m))
            else:
                surviving_claims.add(key)
        for c in part.candidates:
            if c.candidate_id in records:
                register("candidates", c.candidate_id, key, compact_candidate(c))
            else:
                surviving_candidates.add(key)
    for q in original.business_questions:
        if q.question_id in records:
            key = next(
                t.source_id for t in targets.values() if q.question_id in t.affected_question_ids
            )
            register(
                "questions",
                q.question_id,
                key,
                q.model_dump(exclude={"question_id", "left_quote", "right_quote"}),
            )
    roles = {}
    sources = [index.payload(key) for key in keys]
    by_id = {s["id"]: s for s in sources}
    fragments = {s.source_id: (s.start_offset, s.end_offset) for s in index.spans}

    def pointer(ev):
        ref = index.pointer(ev)
        if "ref" in ref or (ev.start_offset, ev.end_offset) == fragments[ev.source_id]:
            return ref
        refs = by_id[ev.source_id].setdefault("refs", [])
        entry = [ev.start_line, ev.start_offset, ev.end_offset]
        for name, *anchor in refs:
            if anchor == entry:
                return dict(ref=name)
        name = f"e{len(refs) + 1}"
        refs.append([name, *entry])
        return dict(ref=name)

    def obligation(o):
        ids = roles.setdefault(o.role, {})
        alias = ids.setdefault(
            (o.source_id, o.obligation_id), f"v{list(roles).index(o.role) + 1}_o{len(ids) + 1}"
        )
        data = dict(
            id=alias,
            kind=o.kind,
            polarity=o.polarity,
            evidence=pointer(o.evidence),
            value_or_operator=o.value_or_operator,
            applies_to=o.applies_to,
        )
        return {k: v for k, v in data.items() if v is not None}

    component_ids = {t.target_id: c.component_id for c in components for t in c.targets}
    rows = [
        dict(
            id=alias,
            component_id=component_ids[t.target_id],
            permitted_operations=["add_mentions", "add_candidates", "add_questions"],
            source_id=t.source_id,
            codes=list(t.defect_codes),
            obligations=[obligation(o) for o in t.obligations],
            writable_mentions=[aliases[k] for k in t.affected_mention_ids],
            writable_candidates=[aliases[k] for k in t.affected_candidate_ids],
            writable_questions=[aliases[k] for k in t.affected_question_ids],
            hints=list(t.hints),
        )
        for alias, t in targets.items()
    ]
    for row, target in zip(rows, targets.values(), strict=True):
        covered = {o.evidence for o in target.obligations}
        standalone = [pointer(ev) for ev in target.evidence if ev not in covered]
        if standalone:
            row["evidence"] = standalone
    seen_readonly = set()
    readonly = []
    for c in components:
        for ev in c.readonly_dependencies:
            if ev.source_id in keys or (ev.source_id, ev.start_line) in seen_readonly:
                continue
            seen_readonly.add((ev.source_id, ev.start_line))
            readonly.append(dict(source_id=ev.source_id, rows=[[ev.start_line, ev.text]]))
    source_records = defaultdict(lambda: defaultdict(set))
    for row in rows:
        for name in _WRITABLE:
            writable = row["writable_" + name]
            if writable:
                row["permitted_operations"].extend(["replace_" + name, "remove_" + name])
            source_records[row["source_id"]][name].update(writable)

    def alias_order(value):
        return (value[0], int(value[1:])) if value[1:].isdigit() else (value, 0)

    write_groups = []
    by_scope = defaultdict(list)
    for alias, t in targets.items():
        by_scope[t.source_id, component_ids[t.target_id]].append((alias, t))
    for (source_id, component_id), members in by_scope.items():
        if len(members) < 2:
            continue
        for group in _connected_groups(members):
            if len(group) < 2:
                continue
            group_targets = sorted((alias for alias, _ in group), key=alias_order)
            item = dict(
                source_id=source_id,
                component_id=component_id,
                target_ids=group_targets,
            )
            for name in _WRITABLE:
                field = "affected_" + name[:-1] + "_ids"
                counts = Counter(rid for _, t in group for rid in getattr(t, field))
                shared = sorted(
                    (aliases[rid] for rid, count in counts.items() if count > 1),
                    key=alias_order,
                )
                if shared:
                    item["shared_" + name] = shared
            write_groups.append(item)
    write_groups.sort(
        key=lambda item: (
            item["source_id"],
            item["component_id"],
            tuple(alias_order(tid) for tid in item["target_ids"]),
        )
    )
    payload = dict(
        round=1,
        sources=sources,
        targets=rows,
        current=dict(current),
        readonly=readonly,
        write_groups=write_groups,
        source_constraints=[
            dict(
                source_id=key,
                allowed_resolutions=(
                    ["KEEP", "EXTRACTED"]
                    if key in surviving_claims
                    else (
                        ["KEEP", "EXTRACTED", "UNRESOLVED"]
                        if key in surviving_candidates
                        else ["KEEP", "EXTRACTED", "SKIPPED_NON_SEMANTIC", "UNRESOLVED"]
                    )
                ),
                writable_mentions=sorted(source_records[key]["mentions"]),
                writable_candidates=sorted(source_records[key]["candidates"]),
                writable_questions=sorted(source_records[key]["questions"]),
            )
            for key in keys
        ],
    )

    allowed_resolutions = {
        row["source_id"]: frozenset(row["allowed_resolutions"])
        for row in payload["source_constraints"]
    }

    def decode(answer, knowledge, rejected=()):
        wire = (KnowledgeRepairWireV3 if knowledge else Stage1RepairWireV3).model_validate(answer)
        if Counter(a for p in wire.patches for a in p.target_ids) != Counter(targets.keys()):
            raise PatchValidationError("patch_target_coverage")
        blocked = {}
        for row_index, i, fields in mapping_entries(rejected):
            if type(row_index) is not int or not 0 <= row_index < len(wire.patches):
                raise ValueError("INVALID_MAPPING_RECEIPT")
            row = wire.patches[row_index]
            candidates = row.add_candidates + [r.value for r in row.replace_candidates]
            if i >= len(candidates):
                raise ValueError("INVALID_MAPPING_RECEIPT")
            candidate = candidates[i]
            if id(candidate) in blocked:
                raise ValueError("INVALID_MAPPING_RECEIPT")
            blocked[id(candidate)] = fields
        return PatchBatch(
            targets,
            {v: k for k, v in aliases.items()},
            wire.patches,
            frozenset(n for row in sources + readonly for n, _ in row["rows"]),
            component_ids,
            allowed_resolutions,
            blocked,
        )

    return payload, decode


def _replacements(patch, name):
    for alias in getattr(patch, "remove_" + name):
        yield alias, None
    for item in getattr(patch, "replace_" + name):
        yield getattr(item, name[:-1] + "_id"), item.value


@dataclass
class Edits:
    replacements: dict
    additions: list

    def collect(self, patch, name, targets, aliases):
        allowed = {key for t in targets for key in getattr(t, "affected_" + name[:-1] + "_ids")}
        for alias, value in _replacements(patch, name):
            key = aliases.get(alias)
            if key not in allowed:
                raise PatchValidationError("patch_unauthorized_write")
            if key in self.replacements:
                raise PatchValidationError("patch_conflicting_write")
            self.replacements[key] = value
        self.additions.extend(getattr(patch, "add_" + name))

    def values(self):
        return [v for v in self.replacements.values() if v is not None] + self.additions

    def apply(self, records, materialized, field, *, accept=None):
        if not self.replacements and not self.additions and not materialized:
            return list(records), {}, {}, []
        items = iter(materialized)
        updated = {
            key: next(items) if value is not None else None
            for key, value in self.replacements.items()
        }
        used, changes, rejected = set(), {}, []
        for record in records:
            key = getattr(record, field)
            if key not in updated:
                used.add(key)
                continue
            new = updated[key]
            before = _signature(record, field)
            if new is not None and accept is not None and not accept(new):
                rejected.append((None, new))
                after = before
            else:
                after = _signature(new, field) if new is not None else None
                if before == after:
                    new = record
            if before == after:
                used.add(key)
            changes[key] = before, after, new

        def unique(item):
            key = getattr(item, field)
            n = 0
            while key in used:
                n += 1
                key = stable_id(field[0], getattr(item, field), n)
            used.add(key)
            return item if key == getattr(item, field) else item.model_copy(update={field: key})

        output = []
        for record in records:
            key = getattr(record, field)
            if key not in changes or changes[key][0] == changes[key][1]:
                output.append(record)
                continue
            before, after, new = changes[key]
            if new is None:
                continue
            if field == "question_id":
                qid = stable_id("q", new.question_id, new.model_dump(exclude={field}))
                new = new.model_copy(update={field: qid})
            new = unique(new)
            changes[key] = before, after, new
            output.append(new)
        additions = {}
        for value, item in zip(self.additions, items, strict=True):
            if accept is not None and not accept(item):
                rejected.append((id(value), item))
                continue
            item = unique(item)
            output.append(item)
            additions[id(value)] = item, _signature(item, field)
        return output, changes, additions, rejected


def _signature(item, field):
    data = item.model_dump(exclude={field})
    if field == "question_id" and data["left_line"] > data["right_line"]:
        data["left_line"], data["right_line"] = data["right_line"], data["left_line"]
        data["left_quote"], data["right_quote"] = data["right_quote"], data["left_quote"]
    return (
        field,
        canonical_bytes(data),
        getattr(item, "_blocked_fields", ()),
    )


def _resolution_state(result, key):
    coverage = next(r for r in result.source_coverage if r.source_id == key)
    unresolved = {uid for uid, u in result.unresolved_index().items() if u.source_id == key}
    return coverage, unresolved


def _changed_resolution(resolution, target, before, after):
    old, previous = before
    new, current = after
    if resolution in ("KEEP", "UNRESOLVED"):
        return False
    if target.unresolved_ids:
        return resolution == "EXTRACTED" and set(target.unresolved_ids) <= previous - current
    if previous or target.defect_codes:
        return False
    if resolution == "EXTRACTED":
        return old.disposition != resolution and new.disposition == resolution
    return new.disposition == resolution and (old.disposition, old.skip_reason) != (
        new.disposition,
        new.skip_reason,
    )


def _attributable(item, evidence):
    if hasattr(item, "question_id"):
        return any(
            ev.start_line <= n <= ev.end_line
            for ev in evidence
            for n in (item.left_line, item.right_line)
        )
    return any(overlap(item, ev) for ev in evidence)


_CLAIM_REPLACE_DEFECTS = frozenset(
    {
        "UNSUPPORTED_CLAIM",
        "NEGATION_INVERSION",
        "FORMULA_OR_UNIT_DRIFT",
        "CLASSIFICATION_LOSS",
        "TEMPORAL_DRIFT",
        "SCOPE_DRIFT",
    }
)
_CLAIM_OMISSION_DEFECTS = frozenset({"CONDITION_OMISSION", "EXCEPTION_OMISSION"})
_MENTION_ONLY_DEFECTS = _CLAIM_REPLACE_DEFECTS | _CLAIM_OMISSION_DEFECTS


def _redacted_question_signature(item, tokens):
    if not tokens:
        return None
    updates = {}
    for field_name in ("question", "impact"):
        val = getattr(item, field_name)
        if isinstance(val, str) and _disclosed_by_tokens(_fold(val), tokens):
            updates[field_name] = REDACTED_MAPPING
    if not updates:
        return None
    return _signature(item.model_copy(update=updates), "question_id")


def _normalize_value(value):
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return [clean for item in value if (clean := _normalize_value(item))]
    if isinstance(value, dict):
        return {k: clean for k, v in value.items() if (clean := _normalize_value(v))}
    return value


def _claim_content(mention):
    # Neither moving an anchor nor dropping the uncertainty flag is a correction.
    data = compact_claim(mention)
    data.pop("unresolved", None)
    data.pop("lines")
    return canonical_bytes(_normalize_value(data))


def _question_content(question):
    data = question.model_dump(mode="json")
    data.pop("question_id", None)
    return canonical_bytes(_normalize_value(data))


def _resolved_targets(
    batch,
    rows,
    changes,
    additions,
    rejected_adds,
    resolutions,
    *,
    original=None,
    tokens=(),
    rejected_items=(),
):
    touched_mentions = defaultdict(set)
    touched_other = defaultdict(set)
    added_mentions = defaultdict(set)
    added_other = defaultdict(set)
    resolved = set()
    marker_patches = {}
    source_groups = []
    by_tid = {t.target_id: t for _, targets in rows for t in targets}
    for patch, targets in rows:
        modified = set()
        for name in _WRITABLE:
            for alias, _ in _replacements(patch, name):
                rid = batch.aliases[alias]
                old, new, item = changes[rid]
                owners = [t for t in targets if rid in t.records]
                if item is not None and not _attributable(
                    item, [ev for t in owners for ev in t.evidence]
                ):
                    raise PatchValidationError("patch_invalid_attribution")
                for target in owners:
                    tid = target.target_id
                    if old != new:
                        (touched_mentions if name == "mentions" else touched_other)[tid].add(rid)
                        modified.add(tid)
        # A source item has an ID but is not itself a writable claim. A joint
        # addition may also satisfy a missing obligation on the same source.
        source_items = [t for t in targets if t.unresolved_ids]
        if len(source_items) > 1 and patch.resolution == "EXTRACTED":
            source_groups.append(source_items)
        source_addition = len(source_items) > 1 or any(
            "MISSING_OBLIGATION" in t.defect_codes for t in targets
        )
        for name in _WRITABLE:
            for value in getattr(patch, "add_" + name):
                vid = id(value)
                if vid in rejected_adds:
                    if not any(_attributable(rejected_adds[vid], t.evidence) for t in targets):
                        raise PatchValidationError("patch_invalid_attribution")
                    continue
                item, _ = additions[vid]
                owners = [t for t in targets if _attributable(item, t.evidence)]
                if not owners:
                    raise PatchValidationError("patch_invalid_attribution")
                for target in owners:
                    if (
                        not target.records
                        or len(targets) == 1
                        or target.target_id in modified
                        or (name == "mentions" and target.unresolved_ids and source_addition)
                    ):
                        (added_mentions if name == "mentions" else added_other)[
                            target.target_id
                        ].add(vid)
        before, after = resolutions[patch.source_id]
        for target in targets:
            if "UNRESOLVED_REFERENCE" in target.defect_codes:
                marker_patches[target.target_id] = patch
            elif _changed_resolution(patch.resolution, target, before, after):
                resolved.add(target.target_id)
    source_removed = Counter(old for old, new, _ in changes.values() if old != new)
    source_added = Counter(
        new for old, new, _ in changes.values() if new is not None and old != new
    )
    source_added.update(sig for _, sig in additions.values())
    rejected_sigs = Counter(
        _signature(item, "question_id") for item in (rejected_items or rejected_adds.values())
    )
    orig_questions = (
        {q.question_id: q for q in original.business_questions} if original is not None else {}
    )
    original_sigs = set()
    if original is not None and additions:
        added_fields = {sig[0] for _, sig in additions.values()}
        for attr, field_name in (
            ("mentions", "mention_id"),
            ("candidates", "candidate_id"),
            ("business_questions", "question_id"),
        ):
            if field_name in added_fields:
                original_sigs.update(_signature(rec, field_name) for rec in getattr(original, attr))
    remaining_removed = source_removed - source_added
    remaining_added = source_added - source_removed
    eliminated = set()
    for rid, (old, new, _) in changes.items():
        if old == new or remaining_removed[old] <= 0:
            continue
        if rejected_sigs[old] > 0:
            rejected_sigs[old] -= 1
            remaining_removed[old] -= 1
            continue
        if rid in orig_questions:
            redacted_old = _redacted_question_signature(orig_questions[rid], tokens)
            if redacted_old is not None and rejected_sigs[redacted_old] > 0:
                rejected_sigs[redacted_old] -= 1
                remaining_removed[old] -= 1
                continue
        remaining_removed[old] -= 1
        eliminated.add(rid)
    effective_adds = set()
    for add_key, (_, sig) in additions.items():
        if sig not in original_sigs and remaining_added[sig] > 0:
            remaining_added[sig] -= 1
            effective_adds.add(add_key)
    original_mentions = (
        {m.mention_id: m for m in original.mentions} if original and marker_patches else {}
    )

    prior_content = {}

    def corrected(key, item):
        if item is None or item.unresolved_terms:
            return False
        if key not in prior_content:
            coverage, _ = resolutions[key][0]
            prior_content[key] = {
                _claim_content(original_mentions[mid]) for mid in coverage.mention_ids
            }
        return _claim_content(item) not in prior_content[key]

    # Source markers share the same source-wide claims. Count distinct net
    # corrections before granting credit without aborting unrelated components.
    bundled_failed = set()
    for group in source_groups:
        tid = group[0].target_id
        key = group[0].source_id
        edits = [changes[mid][2] for mid in touched_mentions[tid] & eliminated]
        edits.extend(additions[vid][0] for vid in added_mentions[tid] & effective_adds)
        if len({_claim_content(item) for item in edits if corrected(key, item)}) < len(group):
            bundled_failed.update(t.target_id for t in group)
    consumed_source_content = defaultdict(set)

    for tid, target in by_tid.items():
        codes = set(target.defect_codes)
        m_touched, o_touched = touched_mentions[tid], touched_other[tid]
        m_added, o_added = added_mentions[tid], added_other[tid]
        if "MISSING_OBLIGATION" in codes:
            changed = m_added & effective_adds
        elif codes & _CLAIM_REPLACE_DEFECTS:
            changed = m_touched & eliminated
        elif codes & _CLAIM_OMISSION_DEFECTS:
            changed = m_touched & eliminated if m_touched else m_added & effective_adds
        elif tid in marker_patches:
            patch = marker_patches[tid]
            key = target.source_id
            before, after = resolutions[key]
            # Source-level unresolved items must explicitly transition to EXTRACTED.
            # Mention/verifier targets on an already-EXTRACTED source may omit
            # resolution (inheriting EXTRACTED), while explicit KEEP/UNRESOLVED fails.
            if target.unresolved_ids:
                if patch.resolution != "EXTRACTED":
                    continue
            elif "resolution" in patch.model_fields_set and patch.resolution != "EXTRACTED":
                continue
            elif before[0].disposition != "EXTRACTED" and patch.resolution != "EXTRACTED":
                continue
            replaced = m_touched & eliminated
            added = any(corrected(key, additions[vid][0]) for vid in m_added & effective_adds)
            if target.unresolved_ids:
                if tid in bundled_failed or not _changed_resolution(
                    patch.resolution, target, before, after
                ):
                    continue
                # A coverage-only target has no authority to rewrite existing claims.
                coverage_only = not target.affected_mention_ids and bool(before[0].mention_ids)
                if coverage_only:
                    changed = True
                else:
                    target_edits = [changes[mid][2] for mid in replaced]
                    target_edits.extend(additions[vid][0] for vid in m_added & effective_adds)
                    new_contents = {
                        _claim_content(item) for item in target_edits if corrected(key, item)
                    } - consumed_source_content[key]
                    if new_contents:
                        consumed_source_content[key].add(next(iter(sorted(new_contents))))
                        changed = True
                    else:
                        changed = False
            else:
                marked = {
                    mid
                    for mid in target.affected_mention_ids
                    if original_mentions[mid].unresolved_terms
                }
                if marked:
                    changed = marked <= replaced and all(
                        corrected(key, changes[mid][2]) or (changes[mid][2] is None and added)
                        for mid in marked
                    )
                else:
                    # Verifier evidence overlapping a question with no writable mentions
                    # may meaningfully replace that question, never delete or re-space it.
                    question_replaced = not target.affected_mention_ids and any(
                        rid in target.affected_question_ids
                        and rid in orig_questions
                        and changes[rid][2] is not None
                        and _question_content(changes[rid][2])
                        != _question_content(orig_questions[rid])
                        for rid in o_touched & eliminated
                    )
                    changed = (
                        added
                        or any(corrected(key, changes[mid][2]) for mid in replaced)
                        or question_replaced
                    )
        else:
            touched = m_touched | o_touched
            changed = touched & eliminated if touched else (m_added | o_added) & effective_adds
        if changed:
            resolved.add(tid)
    return resolved


def _check_unique_questions(questions):
    owners = {(q.category, *sorted((q.left_line, q.right_line))) for q in questions}
    if len(owners) != len(questions):
        raise PatchValidationError("patch_duplicate_question")


def _apply_batch(
    original, batch, spans, version_id, *, tokens=(), dropped_question_sources=(), detached=False
):
    # Edits replaces entire record lists. Only these two lists change in place
    # during coverage rebuild. Each batch must support rollback on rejection.
    if detached:
        result = original.model_copy(
            update={
                "source_coverage": list(original.source_coverage),
                "unresolved_items": list(original.unresolved_items),
            }
        )
    else:
        result = original.model_copy(deep=True)
    index = EvidenceIndex(spans)
    patches = defaultdict(list)
    for patch in batch.patches:
        targets = [batch.targets[a] for a in patch.target_ids]
        if any(t.source_id != patch.source_id for t in targets):
            raise PatchValidationError("patch_invalid_attribution")
        if len({batch.component_ids[t.target_id] for t in targets}) != 1:
            raise PatchValidationError("patch_unauthorized_write")
        if patch.resolution not in batch.allowed_resolutions[patch.source_id]:
            raise PatchValidationError("patch_conflicting_resolution")
        patches[patch.source_id].append((patch, targets))
    written = set()
    all_rows = []
    all_changes = {}
    all_additions = {}
    rejected_adds = {}
    rejected_items = []
    resolutions = {}
    blocked_questions = set()
    question_writers = {}

    def accept_question(item):
        if dropped_question_sources and any(
            s.source_id in dropped_question_sources
            and (
                s.contains(item.left_line, item.left_line)
                or s.contains(item.right_line, item.right_line)
            )
            for s in spans
        ):
            return False
        return safe_question(item.model_dump(), (), tokens=tokens)

    for span in spans:
        key = span.source_id
        if key not in patches:
            continue
        before = _resolution_state(original, key)
        edits = {name: Edits({}, []) for name in _WRITABLE}
        resolved_ids = set()
        resolution = "KEEP"
        reasons = set()
        for patch, targets in patches[key]:
            for name, edit in edits.items():
                edit.collect(patch, name, targets, batch.aliases)
            if patch.resolution != "KEEP":
                if resolution != "KEEP" and resolution != patch.resolution:
                    raise PatchValidationError("patch_conflicting_resolution")
                resolution = patch.resolution
                if resolution != "EXTRACTED" and patch.reason and patch.reason.strip():
                    reasons.add(patch.reason.strip())
                if resolution == "EXTRACTED":
                    resolved_ids.update(uid for t in targets for uid in t.unresolved_ids)
        reason = "；".join(sorted(reasons))[:4096] or None
        for edit in edits.values():
            if written.intersection(edit.replacements):
                raise PatchValidationError("patch_conflicting_write")
            written.update(edit.replacements)
        questions = edits["questions"].values()
        question_owners = set()
        for q in questions:
            try:
                left = resolve_question_side(index, q.left_line, q.left_ref)
                right = resolve_question_side(index, q.right_line, q.right_ref)
            except ValueError as exc:
                raise PatchValidationError("patch_invalid_attribution") from exc
            if left.start_line == right.start_line or (
                {left.start_line, right.start_line} - batch.allowed_lines
            ):
                raise PatchValidationError("patch_invalid_attribution")
            question_owners.add((q.category, *sorted((left.start_line, right.start_line))))
        if len(question_owners) != len(questions):
            raise PatchValidationError("patch_duplicate_question")
        kept = [
            compact_claim(m)
            for m in result.mentions
            if _contains(span, m) and m.mention_id not in edits["mentions"].replacements
        ]
        claims = kept + edits["mentions"].values()
        row = dict(
            source_id=key,
            claims=claims,
            candidates=[v.model_dump(exclude_none=True) for v in edits["candidates"].values()],
        )
        if not claims:
            coverage = next(r for r in result.source_coverage if r.source_id == key)
            if resolution == "SKIPPED_NON_SEMANTIC" or (
                resolution == "KEEP" and coverage.skip_reason
            ):
                row["skip_reason"] = reason if resolution != "KEEP" else coverage.skip_reason
            elif resolution == "UNRESOLVED":
                row["unresolved_reason"] = reason
            elif resolution == "KEEP":
                row["unresolved_reason"] = next(
                    (u.reason for u in result.unresolved_items if u.source_id == key), None
                )
        wire = Stage1ExtractWireV3.model_validate(dict(sources=[row], questions=questions))
        fragment = materialize_extract_v3(
            wire,
            version_id=version_id,
            spans=[span],
            evidence=EvidenceIndex([span]),
            question_evidence=index,
        )
        for value, candidate in zip(edits["candidates"].values(), fragment.candidates, strict=True):
            candidate._blocked_fields = batch.blocked_candidates.get(id(value), ())
        for name, attr, materialized in (
            ("mentions", "mentions", fragment.mentions[len(kept) :]),
            ("candidates", "candidates", fragment.candidates),
            ("questions", "business_questions", fragment.business_questions),
        ):
            output, changed, added, rejected = edits[name].apply(
                getattr(result, attr),
                materialized,
                name[:-1] + "_id",
                accept=accept_question if name == "questions" else None,
            )
            setattr(result, attr, output)
            all_changes.update(changed)
            all_additions.update(added)
            if rejected:
                if any(
                    not safe_question(item.model_dump(), (), tokens=tokens) for _, item in rejected
                ):
                    blocked_questions.add(key)
                for vid, item in rejected:
                    rejected_items.append(item)
                    if vid is not None:
                        rejected_adds[vid] = item
            if name == "questions":
                for qid, (old, new, item) in changed.items():
                    if old != new:
                        question_writers.setdefault(qid, set()).add(key)
                        if item is not None:
                            question_writers.setdefault(item.question_id, set()).add(key)
                for item, _ in added.values():
                    question_writers.setdefault(item.question_id, set()).add(key)
        result.rebuild_coverage(span, resolution, reason, resolved_ids)
        if sum(_contains(span, c) for c in result.candidates) > 128:
            raise ValueError("INVALID_CANDIDATE_COUNT")
        all_rows.extend(patches[key])
        resolutions[key] = before, _resolution_state(result, key)
    resolved_targets = _resolved_targets(
        batch,
        all_rows,
        all_changes,
        all_additions,
        rejected_adds,
        resolutions,
        original=original,
        tokens=tokens,
        rejected_items=rejected_items,
    )
    _check_unique_questions(result.business_questions)
    result.validate_sources(spans)
    return result, resolved_targets, frozenset(blocked_questions), question_writers


def patch_changes(original, result, spans, *, writable=(), question_writers=None):
    before_parts = original.by_source(spans)
    after_parts = result.by_source(spans)
    touched = {
        key
        for key, part in before_parts.items()
        if part.model_dump_json() != after_parts[key].model_dump_json()
    }
    before = {q.question_id: q for q in original.business_questions}
    after = {q.question_id: q for q in result.business_questions}
    closure = set(touched)
    for key in before.keys() | after.keys():
        if before.get(key) == after.get(key):
            continue
        for q in (before.get(key), after.get(key)):
            if q:
                owners = [
                    s.source_id
                    for s in spans
                    if any(s.contains(n, n) for n in (q.left_line, q.right_line))
                ]
                closure.update(owners)
                writers = (question_writers or {}).get(key)
                if writers:
                    touched.update(w for w in writers if w in writable)
                elif not question_writers and (
                    fallback := [owner for owner in owners if owner in writable]
                ):
                    touched.add(fallback[-1])
    return frozenset(touched), frozenset(closure)


def apply_valid_patches(
    *,
    original,
    patches,
    plan,
    spans,
    version_id,
    strict=False,
    tokens=(),
    dropped_question_sources=(),
    skip_target_ids=(),
):
    if digest(original.model_dump()) != plan.original_result_digest:
        raise ValueError("CHANGED_REPAIR_BASE")
    merged = original
    pending = {t.target_id: t for t in plan.targets}
    ineffective_targets = set()
    skip_targets = set(skip_target_ids)
    written = set()
    blocked_questions = set()
    question_writers = {}
    order = {t.target_id: i for i, t in enumerate(plan.targets)}
    for batch in sorted(patches, key=lambda b: min(order[t.target_id] for t in b.targets.values())):
        try:
            if any(
                t.source_id not in plan.writable_source_ids or pending.get(t.target_id) != t
                for t in batch.targets.values()
            ):
                raise PatchValidationError("patch_unauthorized_write")
            records = set().union(*(t.records for t in batch.targets.values()))
            if written & records:
                raise PatchValidationError("patch_conflicting_write")
            while True:
                updated, resolved_targets, bad_q, writers = _apply_batch(
                    merged,
                    batch,
                    spans,
                    version_id,
                    tokens=tokens,
                    dropped_question_sources=dropped_question_sources,
                    detached=merged is not original,
                )
                ineffective_targets.update(
                    t.target_id
                    for t in batch.targets.values()
                    if t.target_id not in resolved_targets
                )
                blocked_questions.update(bad_q)
                if strict:
                    break
                by_cid = defaultdict(set)
                for target in batch.targets.values():
                    by_cid[batch.component_ids[target.target_id]].add(target.target_id)
                good_cids = {
                    cid
                    for cid, tids in by_cid.items()
                    if tids <= resolved_targets and not (tids & skip_targets)
                }
                if good_cids == set(by_cid):
                    break
                if not good_cids:
                    updated = merged
                    resolved_targets = set()
                    writers = {}
                    break
                targets = {
                    a: t
                    for a, t in batch.targets.items()
                    if batch.component_ids[t.target_id] in good_cids
                }
                batch = replace(
                    batch,
                    targets=targets,
                    patches=[p for p in batch.patches if p.target_ids[0] in targets],
                )
        except (ValueError, TypeError, KeyError, IndexError):
            if strict:
                raise
            continue
        written.update(records)
        for qid, ws in writers.items():
            question_writers.setdefault(qid, set()).update(ws)
        for tid in resolved_targets:
            pending.pop(tid)
        merged = updated
    touched, closure = patch_changes(
        original,
        merged,
        spans,
        writable=plan.writable_source_ids,
        question_writers=question_writers,
    )
    return PatchMergeResult(
        merged,
        touched,
        closure,
        frozenset(pending),
        frozenset(ineffective_targets & pending.keys()),
        frozenset(blocked_questions),
        tuple((qid, sorted(ws)[-1]) for qid, ws in sorted(question_writers.items())),
    )
