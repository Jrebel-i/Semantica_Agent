"""Pure Stage 2 decisions for live audits and frozen receipt reconstruction."""

import re
from collections import defaultdict

from semantica_agent.semantic_audit.binding import (
    SemanticClaimView,
    claim_intervals,
    validate_semantic_binding,
)
from semantica_agent.semantic_audit.contracts import AuditDefect, SemanticAuditResponse
from semantica_agent.semantic_audit.grounding import (
    _INTERVAL,
    extract_calendar_dates,
    structured_defects,
)
from semantica_agent.semantic_audit.policy import evaluate_quorum

_SENTENCE_BREAK = re.compile(r"[。！？!?\n]+|\.(?=\s|$)")
_AMBIGUOUS_PERIOD_SUBJECTS = frozenset(
    "it this that each both all everything everyone either rule period scope definition "
    "target policy validity exception condition restriction agreement contract".split()
)
_PEER_PERIOD = re.compile(
    r"(?P<subject>[a-z][\w-]*)\s+(?:applies|runs|is valid|is effective)\s+from\s*",
    re.I,
)


def _only_peer_intervals(source, claims, views, inv_maps):
    """Require positive attribution to a separate subject before ignoring source drift."""
    key = source["id"]
    pairs = _INTERVAL.findall(source["text"])
    if not pairs or not views or not inv_maps or any(key not in m for m in inv_maps.values()):
        return False
    bounds = {date for pair in pairs for date in pair}
    for inventories in inv_maps.values():
        for obligation in inventories[key].obligations:
            fields = (
                (obligation.value_or_operator, obligation.applies_to)
                if obligation.source_span == source["text"]
                else (obligation.source_span, obligation.value_or_operator, obligation.applies_to)
            )
            if obligation.kind == "PERIOD" or any(
                date in field for field in fields if field for date in bounds
            ):
                return False
    # View text includes the structured effective_from and effective_to fields.
    # Any candidate date (source-grounded or fabricated) disables the peer-interval exemption.
    candidate = "\n".join(v.text for v in views).casefold()
    if (
        any(
            getattr(c.rule, "effective_from", None) or getattr(c.rule, "effective_to", None)
            for c in claims
        )
        or extract_calendar_dates(candidate)
        or any(date in candidate for date in bounds)
    ):
        return False
    sentences = [s.strip().casefold() for s in _SENTENCE_BREAK.split(source["text"]) if s.strip()]
    other_sentences = [s for s in sentences if not _INTERVAL.search(s)]
    other_text = "\n".join(other_sentences)
    if any(date in other_text for date in bounds):
        return False
    assertions = [v.assertion.strip(" .。!?！？").casefold() for v in views]
    if not all(a and any(a in s for s in other_sentences) for a in assertions):
        return False
    other_subjects = set(re.findall(r"[\w-]+", other_text))
    claimed = set(re.findall(r"\w+", candidate))
    for claim in claims:
        claimed.update(re.findall(r"\w+", claim.rule.target.casefold()))
    found = 0
    for sentence in sentences:
        for interval in _INTERVAL.finditer(sentence):
            # Bare dates, pronouns, shared subjects and trailing qualifiers are ambiguous.
            peer = _PEER_PERIOD.fullmatch(sentence[: interval.start()])
            if not peer or sentence[interval.end() :].strip():
                return False
            if claimed.intersection(re.findall(r"\w+", sentence)):
                return False
            if peer["subject"] in other_subjects or peer["subject"] in _AMBIGUOUS_PERIOD_SUBJECTS:
                return False
            found += 1
    return found == len(pairs)


def evaluate_sources(sources, batch, inventories, votes, required_roles, index, unresolved):
    """Return the quorum decision and repair attribution without mutating inputs."""
    claims = batch.grouped()
    physical = {item.candidate_id: item for item in batch.physical_evidence}
    defects = defaultdict(list)
    det_refs = defaultdict(list)
    by_defect_sig = defaultdict(list)
    unmet_by_source = defaultdict(lambda: defaultdict(list))
    for binding in index.bindings:
        if binding.obligation_id:
            sig = (
                binding.source_id,
                binding.code,
                binding.evidence.text if binding.evidence else None,
                binding.detail,
            )
            by_defect_sig[sig].append((binding.role, binding.source_id, binding.obligation_id))
    inv_maps = {
        role: {r.source_id: r for r in inventories.get(role, ())} for role in required_roles
    }
    source_by_id = {source["id"]: source for source in sources}
    for role, rows in votes.items():
        inv_by_source = {r.source_id: r for r in inventories[role]}
        obligations = {
            key: {o.id: o for o in inv.obligations} for key, inv in inv_by_source.items()
        }
        for row in rows:
            key = row.source_id
            views = {
                c.id: SemanticClaimView.from_rule(
                    c.rule, physical.get(c.id), defaulted_fields=c.defaulted_fields
                )
                for c in claims[key]
            }
            peer_only = None
            related = defaultdict(dict)
            disp_by_oid = {}
            for d in row.dispositions:
                disp_by_oid[d.obligation_id] = d.disposition
                if d.disposition == "COVERED":
                    anchor = index.obligation_evidence[role, key, d.obligation_id]
                    related[obligations[key][d.obligation_id].kind == "FORMULA", anchor].update(
                        {cid: views[cid] for cid in d.claim_ids}
                    )
            for obl in inv_by_source[key].obligations if key in inv_by_source else ():
                disp = disp_by_oid.get(obl.id)
                if disp != "COVERED":
                    unmet_by_source[key][disp or "MISSING"].append((role, key, obl.id))
            for disposition in row.dispositions:
                if disposition.disposition == "COVERED":
                    oid = disposition.obligation_id
                    anchor = index.obligation_evidence[role, key, oid]
                    obl = obligations[key][oid]
                    bound = validate_semantic_binding(
                        obl,
                        [views[c] for c in disposition.claim_ids],
                        anchor,
                        related_claims=tuple(related[obl.kind == "FORMULA", anchor].values()),
                    )
                    if any(item.code == "TEMPORAL_DRIFT" for item in bound):
                        if peer_only is None:
                            peer_only = _only_peer_intervals(
                                source_by_id[key], claims[key], list(views.values()), inv_maps
                            )
                        if peer_only:
                            bound = [item for item in bound if item.code != "TEMPORAL_DRIFT"]
                    solo_claim = (
                        disposition.claim_ids[0] if len(disposition.claim_ids) == 1 else None
                    )
                    for item in bound:
                        if item.claim_id is None and solo_claim is not None:
                            item = item.model_copy(update={"claim_id": solo_claim})
                        defects[key].append(item)
                        det_refs[key].append((role, key, oid))
                        by_defect_sig[(key, item.code, item.quote, item.detail)].append(
                            (role, key, oid)
                        )
    for source in sources:
        key = source["id"]
        if len(required_roles) < 2:
            for claim in claims[key]:
                label = claim.rule.display_label
                if label and label.strip() != claim.rule.target.strip():
                    defects[key].append(
                        AuditDefect(
                            code="UNSUPPORTED_CLAIM", severity="SUBSTANTIVE", claim_id=claim.id
                        )
                    )
                    det_refs[key].append(None)
        views = [
            SemanticClaimView.from_rule(
                c.rule, physical.get(c.id), defaulted_fields=c.defaulted_fields
            )
            for c in claims[key]
        ]
        structured = structured_defects(
            source["text"],
            "\n".join(v.text for v in views),
            intervals=claim_intervals(views),
            allow_subset=True,
        )
        if any(d.code == "TEMPORAL_DRIFT" for d in structured) and _only_peer_intervals(
            source, claims[key], views, inv_maps
        ):
            structured = [d for d in structured if d.code != "TEMPORAL_DRIFT"]
        defects[key].extend(structured)
        det_refs[key].extend([None] * len(structured))
    for row in batch.source_coverage:
        if row.pending_reason or row.exclusion_basis or not row.rule_ids:
            defects[row.source_id].append(
                AuditDefect(code="MISSING_OBLIGATION", severity="SUBSTANTIVE")
            )
            det_refs[row.source_id].append(None)
    for row in unresolved:
        defects[row.source_id].append(
            AuditDefect(code="UNRESOLVED_REFERENCE", severity="SUBSTANTIVE")
        )
        det_refs[row.source_id].append(None)
    high_risk = set().union(*(m.keys() for m in inv_maps.values()))
    bindings_by_role_source = defaultdict(list)
    for binding in index.bindings:
        bindings_by_role_source[binding.role, binding.source_id].append(binding)
    by_defect_index = {key: list(det_refs[key]) for key in claims}
    for role in required_roles:
        vote_map = {r.source_id: r for r in votes.get(role, ())}
        for key in claims:
            vote = vote_map.get(key)
            inv = inv_maps[role].get(key)
            if not vote or (key in high_risk and not inv):
                continue
            role_bindings = bindings_by_role_source.get((role, key), ())
            recent = (
                role_bindings[-len(vote.defects) :]
                if vote.defects and len(role_bindings) >= len(vote.defects)
                else ()
            )
            use_recent = len(recent) == len(vote.defects) and all(
                b.code == d.code
                and (b.evidence.text if b.evidence else None) == d.quote
                and b.detail == d.detail
                for b, d in zip(recent, vote.defects, strict=True)
            )
            for idx, d in enumerate(vote.defects):
                if use_recent and recent[idx].obligation_id:
                    by_defect_index[key].append((role, key, recent[idx].obligation_id))
                elif inv and d.quote:
                    span_hits = [o for o in inv.obligations if o.source_span == d.quote]
                    if len(span_hits) > 1 and d.detail and d.code != "CLASSIFICATION_LOSS":
                        narrowed = [
                            o
                            for o in span_hits
                            if o.value_or_operator and o.value_or_operator in d.detail
                        ]
                        if len(narrowed) == 1:
                            span_hits = narrowed
                    by_defect_index[key].append(
                        (role, key, span_hits[0].id) if len(span_hits) == 1 else None
                    )
                else:
                    by_defect_index[key].append(None)
            actual_disp = {d.obligation_id: d.disposition for d in vote.dispositions}
            for obl in inv.obligations if inv else ():
                if actual_disp.get(obl.id) != "COVERED":
                    by_defect_index[key].append((role, key, obl.id))
    decision = evaluate_quorum(
        claims,
        {role: SemanticAuditResponse(verdicts=rows) for role, rows in votes.items()},
        required_verifiers=required_roles,
        inventories_by_verifier=inventories,
        deterministic_defects_by_source=defects,
    )
    return decision, dict(
        by_defect_sig=dict(by_defect_sig),
        unmet_by_source=dict(unmet_by_source),
        by_defect_index=by_defect_index,
    )
