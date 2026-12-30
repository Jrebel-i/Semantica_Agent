"""Check frozen Stage 2 receipts before a migration can skip human review."""

from collections import defaultdict
from itertools import groupby
from operator import attrgetter

from sqlalchemy import select

from semantica_agent.semantic_audit.contracts import (
    InventoryResponse,
    ReduceRelationResponse,
    SemanticAuditResponse,
)
from semantica_agent.semantic_audit.coverage import index_sources, validate_dispositions

from .evidence_identity import semantic_fingerprint
from .semantic_verify import PROTOCOL_V3, BatchSemanticExtractV2, _merge_extract_batches
from .synthesis_records import BatchRecord, digest

_REDUCTION_ROLES = {"reduce": "primary", "red_audit_1": "verifier_1", "red_audit_2": "verifier_2"}


def _verified_batches(db, run_ids):
    return db.scalars(
        select(BatchRecord)
        .where(
            BatchRecord.run_id.in_(run_ids),
            BatchRecord.stage.in_(
                ("extract", "repair", "inv_1", "inv_2", "audit_1", "audit_2", *_REDUCTION_ROLES)
            ),
            BatchRecord.state == "verified",
        )
        .order_by(BatchRecord.run_id, BatchRecord.ordinal)
        .execution_options(yield_per=128)
    )


def has_dual_verification(db, runs, verified):
    """Bind each verified rule to its primary response and both final audit responses."""
    if not runs or not verified:
        return False
    for run in runs:
        config = run.config
        if not isinstance(config, dict) or config.get("protocol") != PROTOCOL_V3:
            return False
        models = config.get("models")
        if not isinstance(models, list) or len(models) != 3:
            return False
        names = set()
        for entry in models:
            name = entry.get("model") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not name.strip():
                return False
            names.add(name.strip())
        if len(names) != 3:
            return False
    pending = defaultdict(dict)
    for (run_id, key), rules in verified.items():
        pending[run_id][key] = rules
    if set(pending) != {run.run_id for run in runs}:
        return False
    # Bound the restored primary payloads to a single target at a time.
    for run_id, rows in groupby(_verified_batches(db, list(pending)), attrgetter("run_id")):
        if not _check_target(rows, pending.pop(run_id)):
            return False
    return not pending


def _check_target(rows, verified):
    if not verified:
        return False
    try:
        return _match_receipts(rows, verified)
    except (KeyError, ValueError, TypeError):
        # Legacy or damaged receipts cannot establish independent approval.
        return False


def _match_receipts(rows, verified):
    candidates, inventories, votes = {}, {}, {}
    reductions = defaultdict(set)
    for row in rows:
        if (
            row.protocol_version != PROTOCOL_V3
            or not isinstance(row.inputs, list)
            or not isinstance(row.result, dict)
            or row.checksum != digest(row.result)
            or not row.inputs
        ):
            return False
        if row.stage in _REDUCTION_ROLES:
            if not row.group_digest or not row.candidate_digest:
                return False
            if row.role != _REDUCTION_ROLES[row.stage]:
                return False
            relations = ReduceRelationResponse.model_validate(row.result).relations
            if not relations or any(
                r.relation in ("CONTRADICTORY", "INSUFFICIENT_EVIDENCE") for r in relations
            ):
                return False
            pairs = tuple((r.left_id, r.right_id) for r in relations)
            roles = reductions[row.group_digest, row.candidate_digest, tuple(row.inputs), pairs]
            if row.role in roles:
                return False
            roles.add(row.role)
            continue
        if row.group_digest != digest(row.inputs):
            return False
        if row.stage in ("extract", "repair"):
            if row.role != "primary" or row.repair_round != int(row.stage == "repair"):
                return False
            result = BatchSemanticExtractV2.model_validate(row.result)
            for key, claims in result.grouped().items():
                if key not in row.inputs or (key, row.repair_round) in candidates:
                    return False
                candidates[key, row.repair_round] = result, claims
            continue

        if row.role != f"verifier_{row.stage[-1]}" or row.repair_round not in (0, 1):
            return False
        if row.stage.startswith("inv_"):
            response = InventoryResponse.model_validate(row.result)
            for key, inventory in index_sources(response.inventories, row.inputs).items():
                slot = key, row.role
                if row.repair_round or slot in inventories:
                    return False
                inventories[slot] = inventory
            continue

        # The verifier may have a different partition from the generator or its peer.
        parts = {}
        for key in row.inputs:
            candidate, _ = candidates[key, row.repair_round]
            parts[id(candidate)] = candidate
        batch = _merge_extract_batches(list(parts.values()))
        if digest(batch.subset(row.inputs)) != row.candidate_digest:
            return False
        response = SemanticAuditResponse.model_validate(row.result)
        for key, vote in index_sources(response.verdicts, row.inputs).items():
            slot = key, row.role, row.repair_round
            if slot in votes:
                return False
            votes[slot] = vote

    if any(len(roles) != 3 for roles in reductions.values()):
        return False
    for identity, rules in verified.items():
        turn = int((identity, 1) in candidates)
        _, claims = candidates[identity, turn]
        mentions = {}
        for claim in claims:
            mentions.setdefault(semantic_fingerprint(claim.rule), set()).update(
                claim.mention_ids or ()
            )
        if rules != {(key, tuple(sorted(ids))) for key, ids in mentions.items()}:
            return False
        for role in ("verifier_1", "verifier_2"):
            if (identity, role, 0) not in votes:
                return False
            vote = votes[identity, role, turn]
            if vote.verdict != "PASS":
                return False
            validate_dispositions(
                inventories[identity, role], vote, allowed_claim_ids={c.id for c in claims}
            )
    return True
