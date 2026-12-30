"""Prove terminal source defects against the frozen Stage 2 journal."""

from collections import defaultdict

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.semantic_audit.contracts import InventoryResponse, SemanticAuditResponse
from semantica_agent.semantic_audit.coverage import inventory_defects
from semantica_agent.semantic_audit.quarantine import (
    SUBSTANTIVE_DEFECT_CODES,
    stage2_reason_quarantinable,
)

from . import evidence_ledger as ledger
from . import synthesis_records as records
from .semantic_verify import (
    PROTOCOL_V3,
    BatchSemanticExtractV2,
    substantive_unresolved_subterms,
)
from .semantic_wire import UNRESOLVED_CONTEXT_REASON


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
    raise ValueError


def _receipts(db, run, pending):
    batch = records.BatchRecord
    ancestors = records.eligible_ancestor_run_ids(db, run)
    index = defaultdict(dict)
    for row in db.scalars(select(batch).filter_by(run_id=run.run_id)):
        if row.stage not in ("extract", "repair") and not row.stage.startswith(("inv_", "audit_")):
            continue
        keys = pending.intersection(row.inputs)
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


def _proof(item, receipts, roles):
    key = item.fingerprint
    inventories = {}
    for number, role in roles:
        inventory = receipts[f"inv_{number}", role, 0]
        rows = InventoryResponse.model_validate(inventory.result).inventories
        (inventories[role],) = [i for i in rows if i.source_id == key]
    candidate = None
    for turn, stage in enumerate(("extract", "repair")):
        primary = receipts[stage, "primary", turn]
        if candidate is not None and primary.candidate_digest != records.digest(
            candidate.subset(primary.inputs)
        ):
            raise ValueError
        if primary.state != "verified":
            raise ValueError
        candidate = BatchSemanticExtractV2.model_validate(primary.result)
        if key not in candidate.grouped():
            raise ValueError
        (coverage,) = [c for c in candidate.source_coverage if c.source_id == key]
        codes = set()
        if coverage.pending_reason or coverage.exclusion_basis or not coverage.rule_ids:
            codes.add("MISSING_OBLIGATION")
        if any(term.source_id == key for term in substantive_unresolved_subterms(candidate)):
            codes.add("UNRESOLVED_REFERENCE")
        verdicts = set()
        for number, role in roles:
            audit = receipts[f"audit_{number}", role, turn]
            if audit.candidate_digest != records.digest(candidate.subset(audit.inputs)):
                raise ValueError
            votes = SemanticAuditResponse.model_validate(audit.result).verdicts
            (vote,) = [v for v in votes if v.source_id == key]
            verdicts.add(vote.verdict)
            codes.update(d.code for d in vote.defects if d.severity == "SUBSTANTIVE")
            codes.update(d.code for d in inventory_defects(inventories[role], vote))
        if "INCOMPLETE" in verdicts or not codes <= SUBSTANTIVE_DEFECT_CODES:
            raise ValueError
        if not turn and "FAIL_BLOCKING" not in verdicts:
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
        [
            [r.run_id, r.stage, r.digest, r.checksum, r.request_ids]
            for _, r in sorted(receipts.items())
        ]
    )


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
        receipts = _receipts(db, run, set(pending))
        proofs = {k: _proof(r, receipts[k], roles) for k, r in pending.items()}
    except (AppError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return
    run.version += 1
    for key, row in pending.items():
        row.status, row.rules = "QUARANTINED", []
        ledger._record(db, run, row, user_id, attempt_digest=proofs[key])
