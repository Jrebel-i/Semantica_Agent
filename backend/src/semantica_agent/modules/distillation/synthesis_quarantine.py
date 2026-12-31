"""Prove terminal source defects against the frozen Stage 2 journal."""

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import object_session

from semantica_agent.core.errors import AppError
from semantica_agent.semantic_audit.contracts import InventoryResponse, SemanticAuditResponse
from semantica_agent.semantic_audit.coverage import index_sources, validate_coverage
from semantica_agent.semantic_audit.quarantine import (
    SUBSTANTIVE_DEFECT_CODES,
    stage2_reason_quarantinable,
)
from semantica_agent.semantic_audit.wire import (
    EvidenceIndex,
    ResolvedEvidence,
    restore_inventory_evidence,
)

from . import evidence_ledger as ledger
from . import synthesis_records as records
from .semantic_decision import evaluate_sources
from .semantic_verify import (
    PROTOCOL_V3,
    BatchSemanticExtractV2,
    _merge_extract_batches,
    _validate_audit_vote,
    substantive_unresolved_subterms,
    validate_primary_v2,
)
from .semantic_wire import UNRESOLVED_CONTEXT_REASON, Stage2EvidenceIndex


class _MissingReceipt(KeyError):
    pass


class _ReceiptSlots(dict):
    def __missing__(self, slot):
        raise _MissingReceipt(slot)


def _attempt(db, run, row, ancestors):
    for rid in ancestors:
        owner = db.get(ledger.Run, rid)
        if not records._same_execution_config(owner.config, run.config):
            break
        receipt = db.get(records.BatchRecord, (rid, row.stage, row.digest))
        if not receipt:
            continue
        if (
            any(
                getattr(receipt, field) != getattr(row, field)
                for field in (
                    "inputs",
                    "state",
                    "checksum",
                    "protocol_version",
                    "role",
                    "repair_round",
                    "group_digest",
                    "candidate_digest",
                )
            )
            or records.digest(receipt.result) != row.checksum
        ):
            raise ValueError
        records._validate_record_receipts(
            db, owner, row.stage, row.digest, receipt.state, receipt.request_ids, receipt.attempts
        )
        if receipt.request_ids:
            last = receipt.attempts[-1]
            if (
                last.get("fenced_dispatch") is not True
                or last.get("budget_error")
                or last.get("reconciled")
            ):
                raise ValueError
            return receipt
    raise _MissingReceipt


def _receipts(db, run, pending):
    batch = records.BatchRecord
    ancestors = records.eligible_ancestor_run_ids(db, run)
    index = defaultdict(_ReceiptSlots)
    rows = list(db.scalars(select(batch).filter_by(run_id=run.run_id)))
    # Follow audit -> primary -> prior primary edges, including non-pending peers.
    needed = {"extract": set(pending), "repair": set(pending)}
    for row in rows:
        if (
            row.stage.startswith("audit_")
            and row.state == "verified"
            and pending.intersection(row.inputs)
        ):
            needed["repair" if row.repair_round else "extract"].update(row.inputs)
    for row in rows:
        if (
            row.stage == "repair"
            and row.state == "verified"
            and needed["repair"].intersection(row.inputs)
        ):
            needed["extract"].update(row.inputs)
    for row in rows:
        if row.stage not in ("extract", "repair") and not row.stage.startswith(("inv_", "audit_")):
            continue
        keys = needed.get(row.stage, pending).intersection(row.inputs)
        if not keys:
            continue
        if row.state == "rejected" and row.attempts and row.attempts[-1].get("outcome") == "split":
            continue
        if row.protocol_version != PROTOCOL_V3 or row.group_digest != records.digest(row.inputs):
            raise ValueError
        receipt = _attempt(db, run, row, ancestors)
        if receipt.state != "verified":
            raise ValueError
        for key in keys:
            slot = (row.stage, row.role, row.repair_round)
            if slot in index[key]:
                raise ValueError
            index[key][slot] = receipt
    return index


def _candidate(inputs, turn, receipts, used):
    stage = "repair" if turn else "extract"
    parts = {}
    for key in inputs:
        primary = receipts[key][stage, "primary", turn]
        if primary.digest in parts:
            continue
        if primary.state != "verified" or key not in primary.inputs:
            raise ValueError
        if turn:
            prior = _candidate(primary.inputs, 0, receipts, used)
            if primary.candidate_digest != records.digest(prior.subset(primary.inputs)):
                raise ValueError
        part = BatchSemanticExtractV2.model_validate(primary.result)
        index_sources(part.source_coverage, primary.inputs)
        parts[primary.digest] = part
        used[stage, primary.digest] = primary
    return _merge_extract_batches(list(parts.values()))


def _proof(item, receipts, roles, source=None):
    key = item.fingerprint
    if source is None and key not in receipts:
        # A flat legacy receipt can cover several inputs of the same primary batch.
        receipts_by_key = defaultdict(dict)
        for slot, receipt in receipts.items():
            for member in receipt.inputs:
                receipts_by_key[member][slot] = receipt
    else:
        receipts_by_key = receipts
    receipts = receipts_by_key[key]
    used = {(r.stage, r.digest): r for r in receipts.values()}
    if source is None and isinstance(item, ledger.Evidence):
        from .migration_verification import _reduction_sources

        db = object_session(item)
        if db is None:
            raise ValueError("MISSING_EVIDENCE")
        run = db.get(ledger.Run, item.run_id)
        text = _reduction_sources(db, run, {key})[key]
        source = dict(
            id=key, text=text, anchor=item.anchor, mentions=item.mentions, target=run.target
        )
    if source is None:
        # Legacy in-memory callers have only materialized quotes, no snapshot anchor.
        primary = receipts["extract", "primary", 0]
        claims = BatchSemanticExtractV2.model_validate(primary.result).grouped()[key]
        source = dict(
            id=key,
            text="\n".join(c.quote for c in claims),
            mentions=[dict(mention_id=m) for c in claims for m in c.mention_ids or ()],
        )
        index = EvidenceIndex(())
    else:
        index = Stage2EvidenceIndex([source])
    inventories = {}
    for number, role in roles:
        inventory = receipts[f"inv_{number}", role, 0]
        rows = InventoryResponse.model_validate(inventory.result).inventories
        inventories[role] = [index_sources(rows, inventory.inputs)[key]]
        if "anchor" not in source:
            for obligation in inventories[role][0].obligations:
                span = obligation.source_span
                if span not in source["text"]:
                    raise ValueError("MISSING_EVIDENCE")
                index.obligation_evidence[role, key, obligation.id] = ResolvedEvidence(
                    key, "", 1, 1 + span.count("\n"), None, None, span
                )
            continue
        restore_inventory_evidence(
            InventoryResponse(inventories=inventories[role]),
            role=role,
            sources=index,
            expected_source_ids=[key],
        )
    for turn, stage in enumerate(("extract", "repair")):
        votes = {}
        candidate = None
        for number, role in roles:
            audit = receipts[f"audit_{number}", role, turn]
            merged = _candidate(audit.inputs, turn, receipts_by_key, used)
            merged_claim_ids = {
                c.id for group_claims in merged.grouped().values() for c in group_claims
            }
            if any(pe.candidate_id not in merged_claim_ids for pe in merged.physical_evidence):
                raise ValueError
            if audit.candidate_digest != records.digest(merged.subset(audit.inputs)):
                raise ValueError
            local = BatchSemanticExtractV2.model_validate(merged.subset([key]))
            if candidate is not None and candidate != local:
                raise ValueError
            candidate = local
            rows = SemanticAuditResponse.model_validate(audit.result).verdicts
            vote = index_sources(rows, audit.inputs)[key]
            if vote.verdict == "INCOMPLETE":
                raise ValueError
            _validate_audit_vote(
                source, inventories[role][0], vote, {c.id for c in local.grouped()[key]}
            )
            votes[role] = [vote]
        if "anchor" in source:
            claims = candidate.grouped()[key]
            target = source.get("target") or (claims[0].rule.target if claims else None)
            validate_primary_v2(target, [source], candidate.model_dump(), validate_public=False)
        else:
            validate_coverage({key: source}, candidate.grouped(), candidate.source_coverage)
        (coverage,) = candidate.source_coverage
        decision, _ = evaluate_sources(
            [source],
            candidate,
            inventories,
            votes,
            list(inventories),
            index,
            substantive_unresolved_subterms(candidate),
        )
        codes = {d.code for d in decision.defects_by_source[key] if d.severity == "SUBSTANTIVE"}
        if key in decision.accepted_source_ids or not codes <= SUBSTANTIVE_DEFECT_CODES:
            raise ValueError
        if not turn and key in decision.repairable_source_ids:
            continue
        if not turn and any(stage == "repair" or round_no for stage, _, round_no in receipts):
            raise ValueError
        if coverage.pending_reason == UNRESOLVED_CONTEXT_REASON:
            raise ValueError
        reported = {code.strip() for code in item.reason.split(" · ")[1].split(",")}
        if item.reason.startswith("修复") or not codes or codes != reported:
            raise ValueError
        break
    return records.digest(
        [[r.run_id, r.stage, r.digest, r.checksum, r.request_ids] for _, r in sorted(used.items())]
    )


def _pending_proofs(db, run, pending, roles):
    from .migration_verification import _reduction_sources

    texts = _reduction_sources(db, run, set(pending))
    receipts = _receipts(db, run, set(pending))
    return {
        k: _proof(
            r,
            receipts,
            roles,
            dict(id=k, anchor=r.anchor, mentions=r.mentions, text=texts[k], target=run.target),
        )
        for k, r in pending.items()
    }


def inspect_pending_quarantine_readiness(db, run, issues):
    """Report local proof status only. A ready source grants no run transition."""
    models = run.config.get("models", [])
    supported = run.config.get("protocol") == PROTOCOL_V3 and len(models) in (2, 3)
    roles = [(i, f"verifier_{i}") for i in range(1, len(models))]
    statuses = {}
    rows = db.scalars(
        select(ledger.Evidence).filter_by(run_id=run.run_id, required=True, status="PENDING")
    )
    for row in rows:
        key = row.fingerprint
        if (
            not supported
            or issues.get(key) != row.reason
            or not stage2_reason_quarantinable(row.reason)
        ):
            statuses[key] = "ineligible"
            continue
        try:
            # Follow the full dependency chain for this source, isolating unrelated failures.
            _pending_proofs(db, run, {key: row}, roles)
        except _MissingReceipt:
            statuses[key] = "missing_receipt"
        except (AppError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            statuses[key] = "invalid_proof"
        else:
            statuses[key] = "ready"
    return statuses


def quarantine_pending(db, run, user_id, issues):
    models = run.config.get("models", [])
    if run.config.get("protocol") != PROTOCOL_V3 or len(models) not in (2, 3):
        return
    roles = [(i, f"verifier_{i}") for i in range(1, len(models))]
    rows = list(db.scalars(select(ledger.Evidence).filter_by(run_id=run.run_id)))
    pending = {r.fingerprint: r for r in rows if r.required and r.status == "PENDING"}
    if not pending or any(
        r.status != ("MERGED" if r.required else "EXCLUDED") and r.fingerprint not in pending
        for r in rows
    ):
        return
    if any(
        issues.get(k) != r.reason or not stage2_reason_quarantinable(r.reason)
        for k, r in pending.items()
    ):
        return
    if not any(
        link["rule"].get("statement_type") not in (None, "skip")
        for r in rows
        if r.required and r.status == "MERGED"
        for link in r.rules
    ):
        return
    try:
        proofs = _pending_proofs(db, run, pending, roles)
    except (AppError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return
    run.version += 1
    for key, row in pending.items():
        row.status, row.rules = "QUARANTINED", []
        ledger._record(db, run, row, user_id, attempt_digest=proofs[key])
