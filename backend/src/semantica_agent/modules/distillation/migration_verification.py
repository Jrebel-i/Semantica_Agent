"""Bind both stages of migration to their frozen receipts before automatic approval."""

import json
from collections import defaultdict
from itertools import groupby
from operator import attrgetter

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.documents.checkpoints import _decode_node, _ledger_entry
from semantica_agent.modules.documents.models import (
    ZoneADocumentVersion,
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from semantica_agent.modules.documents.snapshots import (
    _validate_staged_receipt,
    dual_receipt_models,
    semantic_receipt_digest,
    snapshot_catalog,
    verified_payload,
)
from semantica_agent.semantic_audit.contracts import (
    InventoryResponse,
    ReduceRelationResponse,
    SemanticAuditResponse,
)
from semantica_agent.semantic_audit.coverage import index_sources, validate_dispositions

from . import semantic_reduce as reducer
from .budget_ledger import _Reservation
from .evidence_identity import Narrative, semantic_fingerprint
from .evidence_ledger import Evidence
from .semantic_verify import (
    PROTOCOL_V3,
    RULES_V3,
    STAGE2_BEHAVIOR_REVISION,
    BatchSemanticExtractV2,
    _merge_extract_batches,
)
from .synthesis_records import BatchRecord, digest, verified_request_ids

_ROLES = ("primary", "verifier_1", "verifier_2")
_REDUCTION_ROLES = dict(zip(("reduce", "red_audit_1", "red_audit_2"), _ROLES, strict=True))
_RANGE = ("start_line", "end_line", "start_offset", "end_offset")


def _span(row):
    return tuple(row.get(field) for field in _RANGE)


def _contains(row, span):
    start, end, left, right = span
    if not row["start_line"] <= start <= end <= row["end_line"]:
        return False
    if row.get("start_offset") is None:
        return row.get("end_offset") is None
    return start == end and row["start_offset"] <= left < right <= row["end_offset"]


def _stage1_calls_verified(db, task, receipt, *, calls=None):
    models = dict(zip(_ROLES, [task.generate_model, *receipt["verifier_models"]], strict=True))
    ledgers = {}
    for number, batch in enumerate(task.batches, 1):
        if batch.number != number or batch.stage != "verified":
            return False
        ledgers[number] = json.loads(batch.verified_json)["_restriction_ledger"]
    stages = defaultdict(set)
    cross = defaultdict(int)
    if calls is None:
        calls = db.scalars(
            select(ZoneAMigrationCall).filter_by(task_id=task.task_id, state="succeeded")
        )
    for call in calls:
        if call.model_name != models[call.role] or call.error_code:
            return False
        marker = _decode_node(
            call, call.response_json, task.attempt_count, strict_restrictions=True
        )
        number = call.batch_number
        if ledgers[number or 1].pop(call.call_id) != _ledger_entry(call, marker):
            return False
        if number == 0:
            if not call.stage.startswith("cross_piece_audit") or call.role == "primary":
                return False
            cross[call.role] += 1
        else:
            family = (
                "audit_repair"
                if call.stage.startswith("audit_repair")
                else call.stage.split("_", 1)[0]
            )
            stages[number].add((family, call.role))
    if any(entry[1] == "success" for ledger in ledgers.values() for entry in ledger.values()):
        return False
    for role in _ROLES[1:]:
        if cross[role] != sum(
            k.startswith("doc_cross_piece") for k in receipt["verifier_verdicts"][role]
        ):
            return False
    required = {
        ("extract", "primary"),
        *((s, r) for s in ("inventory", "audit") for r in _ROLES[1:]),
    }
    repaired = False
    for number in ledgers:
        if not required <= stages[number]:
            return False
        if ("repair", "primary") in stages[number]:
            repaired = True
            if not all(("audit_repair", role) in stages[number] for role in _ROLES[1:]):
                return False
    return repaired == receipt["repair_attempted"]


def _stage1_verified(db, project_id, doc_id, version_id, checksum, references):
    version = db.get(ZoneADocumentVersion, version_id)
    if not version or (version.project_id, version.doc_id, version.snapshot_sha256) != (
        project_id,
        doc_id,
        checksum,
    ):
        return False
    snapshot = verified_payload(db, project_id, doc_id, version_id, checksum)
    task_id = snapshot["task_id"]
    if not isinstance(task_id, str) or not task_id.strip():
        return False
    task = db.get(ZoneAMigrationTask, task_id)
    if (
        not task
        or (task.project_id, task.doc_id, task.version_id) != (project_id, doc_id, version_id)
        or task.stage != "import_confirmed"
        or task.status not in ("migrating", "synced", "completed")
        or task.candidate_manifest_sha256 != checksum
        or not task.batch_plan_sha256
        or task.stale_ignored
        or not task.generated_payload_json
        or task.generate_model != snapshot["generate_model"]
        or task.verify_model != snapshot["verify_model"]
    ):
        return False
    completed = json.loads(task.completed_stages_json)
    if not isinstance(completed, list) or not {"generated", "verified"}.issubset(completed):
        return False
    payload = json.loads(task.verification_payload_json)
    receipt = payload["semantic_audit"]
    if (
        not isinstance(receipt, dict)
        or receipt["batch_plan_sha256"] != task.batch_plan_sha256
        or not dual_receipt_models(task, receipt)
        or semantic_receipt_digest(receipt) != snapshot["semantic_audit_receipt_sha256"]
        or receipt["mentions_full"] != snapshot["semantic_mentions"]
        or payload.get("business_questions")
        or payload.get("verification_diffs")
    ):
        return False
    _validate_staged_receipt(task, receipt)
    if not _stage1_calls_verified(db, task, receipt):
        return False
    return _stage1_references_verified(snapshot, payload, references)


def _stage1_references_verified(snapshot, payload, references):
    receipt = payload["semantic_audit"]
    coverage = receipt["source_coverage"]
    votes = receipt["verifier_verdicts"]
    if (
        not isinstance(coverage, list)
        or not isinstance(votes, dict)
        or set(votes) != set(_ROLES[1:])
    ):
        return False
    # Public snapshot mention IDs differ from the local IDs used in the S04 audit.
    published = {
        (m["mention_id"], m["section_id"], _span(m)): m["normalized_term"]
        for m in snapshot["mentions"]
    }
    required = {(section, span, published[mid, section, span]) for mid, section, span in references}
    local = defaultdict(set)
    for mention in receipt["mentions_full"]:
        identity = mention["section_id"], _span(mention), mention["normalized_term"]
        if identity in required:
            local[mention["mention_id"]].add(identity)
    blocked = {
        item["source_id"]
        for items in (
            payload.get("pending_verification_items", []),
            payload.get("quarantined_sources", []),
            snapshot.get("quarantined_sources", []),
        )
        for item in items
    }
    covered, seen = set(), set()
    for row in coverage:
        key = row["source_id"]
        if not isinstance(key, str) or not key.strip() or key in seen:
            return False
        seen.add(key)
        if not isinstance(row["mention_ids"], list):
            return False
        matches = {
            identity
            for mid in row["mention_ids"]
            for identity in local.get(mid, ())
            if _contains(row, identity[1])
        }
        if not matches:
            continue
        if key in blocked or row["disposition"] != "EXTRACTED":
            return False
        for role in _ROLES[1:]:
            vote = votes[role][key]
            if vote["source_id"] != key or vote["verdict"] != "PASS":
                return False
        covered.update(matches)
    return covered == required


def _stage1_receipts_verified(db, runs, verified):
    catalogs, pinned = {}, {}
    for run in runs:
        frozen = run.frozen
        if frozen["project_id"] != run.project_id or not frozen["manifest_digest"]:
            return False
        key = (
            run.project_id,
            frozen["a_snapshot_ref"],
            frozen["release_id"],
            frozen["manifest_digest"],
        )
        if key not in catalogs:
            if not db.scalar(
                select(Build.release_id).filter_by(
                    project_id=run.project_id,
                    release_id=frozen["release_id"],
                    stage="published",
                    a_version=frozen["a_snapshot_ref"],
                    published_digest=frozen["manifest_digest"],
                )
            ):
                return False
            catalogs[key] = snapshot_catalog(db, run.project_id, frozen["a_snapshot_ref"])
        pinned[run.run_id] = run.project_id, catalogs[key]
    references = defaultdict(set)
    remaining = set(verified)
    for run_id, fingerprint, anchor in db.execute(
        select(Evidence.run_id, Evidence.fingerprint, Evidence.anchor)
        .where(Evidence.run_id.in_(pinned.keys()), Evidence.status == "MERGED")
        .execution_options(yield_per=128)
    ):
        project_id, catalog = pinned[run_id]
        doc_id = anchor["doc_id"]
        version_id, checksum = catalog[doc_id]
        if (project_id, version_id) != (anchor["project_id"], anchor["version_id"]):
            return False
        identity = run_id, fingerprint
        remaining.remove(identity)
        refs = references[project_id, doc_id, version_id, checksum]
        for _, ids in verified[identity]:
            if not ids:
                return False
            refs.update((mid, anchor["section_id"], _span(anchor)) for mid in ids)
    return not remaining and all(
        _stage1_verified(db, *key, refs) for key, refs in references.items()
    )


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
    """Legacy or damaged receipts cannot establish independent approval."""
    if not runs or not verified:
        return False
    try:
        models = {}
        for run in runs:
            config = run.config
            if (
                config["protocol"] != PROTOCOL_V3
                or config["rules"] != RULES_V3
                or config.get("rules_version", RULES_V3) != RULES_V3
                or config["behavior_revision"] != STAGE2_BEHAVIOR_REVISION
                or not isinstance(config["models"], list)
            ):
                return False
            names = [entry["model"] for entry in config["models"]]
            if (
                len(names) != 3
                or not all(isinstance(m, str) and m.strip() for m in names)
                or len({m.strip() for m in names}) != 3
            ):
                return False
            models[run.run_id] = dict(zip(_ROLES, names, strict=True))
        pending = defaultdict(dict)
        for (run_id, key), rules in verified.items():
            pending[run_id][key] = rules
        if set(pending) != set(models):
            return False
        # Bound restored primary payloads to a single target at a time.
        by_id = {r.run_id: r for r in runs}
        for run_id, rows in groupby(_verified_batches(db, list(pending)), attrgetter("run_id")):
            if not _match_receipts(db, by_id[run_id], rows, pending.pop(run_id), models[run_id]):
                return False
        return not pending and _stage1_receipts_verified(db, runs, verified)
    except (AppError, KeyError, ValueError, TypeError, AttributeError, IndexError, RecursionError):
        return False


def _complete_reductions(config, rules, origins, reductions):
    """Rebuild comparisons before looking at receipts. Tiles may partition one group."""
    revision = config.get("reducer_revision")
    tiled = revision in (reducer.LEGACY_TILED_REVISION, reducer.REDUCER_REVISION)
    ast_v2 = revision == reducer.REDUCER_REVISION
    groups = defaultdict(list)
    for key in sorted(rules, key=lambda k: (rules[k].effective_from or "", k)):
        rule = rules[key]
        groups[reducer._DIMENSIONS[rule.statement_type], reducer._context(rule)].append(key)
    expected = {}
    parse = reducer._formula_parser(ast_v2)
    for (dimension, _), group in groups.items():
        if tiled:
            clusters = reducer._pre_clusters(group, rules, parse, ast_v2=ast_v2)
            group = [key for key in group if key in clusters]
            for rep, members in clusters.items():
                origins[rep] = set().union(*(origins[k] for k in members))
        for part in reducer._groups(group, rules):
            if len(part) < 2:
                continue
            conflicts = {}
            pairs = reducer._pending_pairs(part, rules, conflicts, tiled, parse, ast_v2=ast_v2)
            if conflicts:
                return False
            for pair in pairs:
                expected[pair] = dimension, part
    for (group_digest, checksum, inputs, relations), roles in reductions.items():
        if roles != set(_ROLES):
            return False
        pairs = [(a, b) for a, b, _ in relations]
        dimension, part = expected[pairs[0]]
        if (not tiled or tuple(part) == inputs) and group_digest != digest(part):
            return False
        if (
            len(set(inputs)) != len(inputs)
            or not set(inputs) <= set(part)
            or any(expected.pop(pair) != (dimension, part) for pair in pairs)
        ):
            return False
        if checksum != digest(reducer._payload(dimension, inputs, pairs, rules, origins)):
            return False
    return not expected


def _match_receipts(db, run, rows, verified, models, *, dispatched=None, counts=None):
    if dispatched is None:
        dispatched = set(
            db.execute(
                select(_Reservation.attempt_id, _Reservation.request_id).filter_by(
                    project_id=run.project_id, task_id=run.task_id, concept_id=run.run_id
                )
            )
        )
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
        for key in verified_request_ids(db, run, row, models[row.role]):
            dispatched.remove((key, f"{key}/model/1"))
        if row.stage in _REDUCTION_ROLES:
            if not row.group_digest or not row.candidate_digest:
                return False
            if row.role != _REDUCTION_ROLES[row.stage]:
                return False
            relations = ReduceRelationResponse.model_validate(row.result).relations
            if not relations or any(
                r.relation in ("CONTRADICTORY", "INSUFFICIENT_EVIDENCE")
                or r.left_id not in row.inputs
                or r.right_id not in row.inputs
                for r in relations
            ):
                return False
            pairs = tuple((r.left_id, r.right_id, r.relation) for r in relations)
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

    originals, origins = {}, defaultdict(set)
    complete = True
    for identity, rules in verified.items():
        turn = int((identity, 1) in candidates)
        _, claims = candidates[identity, turn]
        mentions = {}
        for claim in claims:
            key = semantic_fingerprint(claim.rule)
            if not isinstance(claim.rule, Narrative):
                originals[key] = claim.rule
                origins[key].add(identity)
            mentions.setdefault(key, set()).update(claim.mention_ids or ())
        if rules != {(key, tuple(sorted(ids))) for key, ids in mentions.items()}:
            return False
        for role in _ROLES[1:]:
            if (identity, role, 0) not in votes or (identity, role, turn) not in votes:
                complete = False
                continue
            vote = votes[identity, role, turn]
            if counts is not None:
                counts[role, "total"] += 1
            if vote.verdict != "PASS":
                complete = False
                continue
            validate_dispositions(
                inventories[identity, role], vote, allowed_claim_ids={c.id for c in claims}
            )
            if counts is not None:
                counts[role, "passed"] += 1
    return complete and _complete_reductions(run.config, originals, origins, reductions)
