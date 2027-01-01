"""Bind both stages of migration to their frozen receipts before automatic approval."""

import json
import posixpath
from collections import defaultdict
from itertools import groupby
from operator import attrgetter

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.policy import digest as manifest_digest
from semantica_agent.modules.documents.checkpoints import _decode_node, _ledger_entry
from semantica_agent.modules.documents.models import (
    ZoneADocumentVersion,
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from semantica_agent.modules.documents.parser import validate_filename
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
from . import synthesis_records
from .budget_ledger import _Reservation
from .evidence_identity import Narrative, evidence_fingerprint, semantic_fingerprint
from .evidence_ledger import Evidence
from .semantic_verify import (
    PROTOCOL_V3,
    RULES_V3,
    STAGE2_BEHAVIOR_REVISION,
    BatchSemanticExtractV2,
    _merge_extract_batches,
)
from .synthesis_records import BatchRecord, Operation, _execution_config, digest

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


def _frozen_documents(db, run):
    frozen = run.frozen
    if not frozen.get("release_id") or not frozen.get("manifest_digest"):
        return {}
    raw = db.scalar(
        select(Build.manifest).filter_by(
            project_id=run.project_id,
            release_id=frozen["release_id"],
            stage="published",
            a_version=frozen["a_snapshot_ref"],
            published_digest=frozen["manifest_digest"],
        )
    )
    if not raw or manifest_digest(raw) != frozen["manifest_digest"]:
        return {}
    try:
        return json.loads(raw)["documents"]
    except (ValueError, KeyError, TypeError):
        return {}


def _document_format(documents, doc_id, version_id, checksum):
    try:
        meta = documents[doc_id]
        if (meta["version_id"], meta["snapshot_sha256"]) == (version_id, checksum):
            return validate_filename(posixpath.basename(meta["file_path"]))[1]
    except (AppError, KeyError, TypeError, AttributeError):
        pass
    return None


def _reduction_sources(db, run, source_ids, *, structural=False):
    """Restore the original spans from the pinned snapshot, never from a live document."""
    from semantica_agent.modules.documents.structural_index import build_structural_index

    from .evidence_sources import _original

    catalog = snapshot_catalog(db, run.project_id, run.frozen["a_snapshot_ref"])
    by_document = defaultdict(list)
    for key, anchor in db.execute(
        select(Evidence.fingerprint, Evidence.anchor).filter_by(run_id=run.run_id)
    ):
        if key in source_ids:
            by_document[anchor["doc_id"]].append((key, anchor))
    texts = reducer._ReductionSources() if structural else {}
    documents = _frozen_documents(db, run) if structural else {}
    for doc_id, rows in by_document.items():
        version_id, checksum = catalog[doc_id]
        data = verified_payload(db, run.project_id, doc_id, version_id, checksum)
        file_format = _document_format(documents, doc_id, version_id, checksum)
        table_rows = None
        for key, anchor in rows:
            if (anchor["project_id"], anchor["version_id"]) != (run.project_id, version_id):
                raise ValueError
            _, text = _original(anchor, data, data)
            if evidence_fingerprint(anchor, text) != key:
                raise ValueError
            texts[key] = text
            if file_format != "markdown":
                continue
            line = anchor["start_line"]
            if (
                line == anchor["end_line"]
                and text == data["lines"][line - 1]["text"]
                and reducer._row_cells(text)
            ):
                if table_rows is None:
                    index = build_structural_index(
                        data["lines"], data.get("sections", []), file_format
                    )
                    table_rows = {n: t.header_line for t in index.tables for n in t.row_lines}
                if line in table_rows:
                    texts.tables[key] = (doc_id, version_id, anchor["section_id"], table_rows[line])
    if texts.keys() != source_ids:
        raise ValueError
    return texts


def _matches_payload(config, payload, checksum):
    return digest(payload) == checksum


def _verified_matrix(keys, origin, edges, remaining, checkpoint):
    # Every survivor in a matrix block travels in exactly the same requests, even
    # when some members have no overlap with the other block in a request.
    memberships = defaultdict(set)
    for group, (inputs, _) in remaining.items():
        for key in inputs:
            memberships[key].add(group)
    blocks = []
    for key in keys:
        if not blocks or (
            origin[key] != origin[blocks[-1][-1]] or memberships[key] != memberships[blocks[-1][-1]]
        ):
            blocks.append([])
        blocks[-1].append(key)
    locations = {key: i for i, block in enumerate(blocks) for key in block}
    pending = defaultdict(list)
    for a, b in edges:
        i, j = locations[a], locations[b]
        if i >= j:
            return False
        pending[i, j].append((a, b))
    if len(pending) != len(remaining):
        return False
    for (i, j), comparisons in pending.items():
        inputs = blocks[i] + blocks[j]
        group = checkpoint("cross", [i, j], inputs, comparisons)
        if group not in remaining:
            return False
        actual, votes = remaining[group]
        if actual != inputs or list(votes) != comparisons:
            return False
    return True


def _verified_tiles(revision, dimension, part, pairs, rules, tiles, *, enriched=False):
    if not tiles or len(tiles) > reducer.MAX_REDUCE_TILES:
        return False

    def complete_equivalence():
        all_votes = {}
        for _, votes in tiles.values():
            all_votes.update(votes)
        if enriched and all_votes.keys() != set(pairs):
            return False
        final_review = {}
        reducer._clusters(part, rules, all_votes, final_review)
        return not final_review

    if digest(part) in tiles:
        inputs, votes = tiles[digest(part)]
        return (
            len(tiles) == 1
            and inputs == part
            and list(votes) == pairs
            and complete_equivalence()
        )
    if revision is None:
        return False

    def checkpoint(level, indices, keys, edges):
        return digest([revision, dimension, level, *indices, keys, edges])

    # Edge-free leaves make no call. Their number lies between the smallest
    # contiguous partition without overlaps and the number of individual rules.
    remaining = dict(tiles)
    origin = {}
    survivors = set()
    review = {}
    first_index = last_index = 0
    stop = ""
    for start, key in enumerate(part):
        if key in origin:
            continue
        for group, (inputs, votes) in remaining.items():
            if inputs[0] != key:
                continue
            index = next(
                (
                    i
                    for i in range(first_index, last_index + 1)
                    if group == checkpoint("leaf", [i], inputs, list(votes))
                ),
                None,
            )
            if index is None:
                continue
            if inputs != part[start : start + len(inputs)] or inputs == part:
                return False
            members = set(inputs)
            if list(votes) != sorted((a, b) for a, b in pairs if a in members and b in members):
                return False
            origin.update(dict.fromkeys(inputs, group))
            survivors.update(
                inputs if enriched else reducer._clusters(inputs, rules, votes, review)
            )
            first_index = last_index = index + 1
            stop = ""
            del remaining[group]
            break
        else:
            if not stop or (rules[key].effective_from or "") <= stop:
                first_index += 1
            last_index += 1
            stop = rules[key].effective_to or "9999-12-31"
            origin[key] = None
            survivors.add(key)
    if review or len(survivors) > reducer.MAX_REDUCE_SURVIVORS:
        return False
    keys = [key for key in part if key in survivors]
    # Equal intervals in each verified clique guarantee the same overlap for its minimum.
    edges = [
        (a, b)
        for a, b in pairs
        if a in survivors and b in survivors and (origin[a] is None or origin[a] != origin[b])
    ]
    if not edges:
        return not remaining and complete_equivalence()
    root = checkpoint("root", [], keys, edges)
    if root in remaining:
        inputs, votes = remaining[root]
        return (
            len(remaining) == 1
            and inputs == keys
            and list(votes) == edges
            and edges != pairs
            and complete_equivalence()
        )
    return _verified_matrix(keys, origin, edges, remaining, checkpoint) and complete_equivalence()


def _complete_reductions(
    config, rules, origins, reductions, *, source_texts=None, load_sources=None
):
    """Rebuild comparisons before looking at receipts. Tiles may partition one group."""
    revision = config.get("reducer_revision")
    tiled = revision in reducer.TILED_REVISIONS
    if revision is not None and not tiled:
        return False
    ast_v2 = revision in reducer.AST_V2_REVISIONS
    origins = dict(origins)
    groups = defaultdict(list)
    for key in sorted(rules, key=lambda k: (rules[k].effective_from or "", k)):
        rule = rules[key]
        groups[reducer._DIMENSIONS[rule.statement_type], reducer._context(rule)].append(key)
    expected = {}
    parts = []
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
            if pairs:
                tiles = {}
                parts.append((dimension, part, pairs, tiles))
                for key in part:
                    expected[key] = dimension, tiles

    excerpts = {}
    if revision in reducer.EXCERPT_REVISIONS and reductions:
        participants = {key for _, _, inputs, _ in reductions for key in inputs}
        if not participants <= expected.keys():
            return False
        ids = set().union(*(origins[key] for key in participants))
        restricted = ()
        if load_sources:
            source_texts, restricted = load_sources(ids)
        excerpts = reducer._source_excerpts(source_texts or {}, ids, restricted)

    eligible = set()
    if revision == reducer.REDUCER_REVISION:
        for _, part, _, _ in parts:
            if any(
                reducer._has_structural_input(rules[k], origins[k], source_texts or {})
                for k in part
            ):
                eligible.update(part)
    run_enriched = None
    for (group, checksum, inputs, edges), role_votes in reductions.items():
        if not inputs or not edges or len(edges) > 128 or set(role_votes) != set(_ROLES):
            return False
        # Frozen pre-v2 callers supplied unanimous triples and a role set.
        if isinstance(role_votes, set) and not ast_v2:
            role_votes = dict.fromkeys(role_votes, tuple(kind for _, _, kind in edges))
            edges = tuple((a, b) for a, b, _ in edges)
        if not isinstance(role_votes, dict) or any(
            len(votes) != len(edges) or not set(votes) <= reducer._COMPATIBLE
            for votes in role_votes.values()
        ):
            return False
        if len(set(inputs)) != len(inputs) or len(set(edges)) != len(edges):
            return False
        if inputs[0] not in expected:
            return False
        dimension, tiles = expected[inputs[0]]
        if not isinstance(group, str):
            return False
        enriched = group.startswith(reducer._CONTEXT_V1)
        if inputs[0] in eligible:
            if run_enriched is not None and run_enriched != enriched:
                return False
            run_enriched = enriched
        elif enriched:
            return False
        if enriched:
            try:
                group = reducer._restore_checkpoint(group)
            except ValueError:
                return False
        if group in tiles or any(k not in expected or expected[k][1] is not tiles for k in inputs):
            return False
        if any(a not in inputs or b not in inputs for a, b in edges):
            return False
        payload = reducer._payload(
            dimension,
            inputs,
            list(edges),
            rules,
            origins,
            revision=revision,
            excerpts=excerpts,
            sources=(source_texts or {}) if enriched else None,
        )
        if not _matches_payload(config, payload, checksum):
            return False
        tiles[group] = (
            list(inputs),
            {
                pair: reducer._decision({votes[i] for votes in role_votes.values()})
                for i, pair in enumerate(edges)
            },
        )
    return all(
        _verified_tiles(
            revision,
            dimension,
            part,
            pairs,
            rules,
            tiles,
            enriched=bool(run_enriched and not eligible.isdisjoint(part)),
        )
        for dimension, part, pairs, tiles in parts
    )


def verified_request_ids(db, run, row, model, supplement_id=None):
    """Bind local dispatch evidence to the reducer checkpoint before reading its tag."""
    ids = synthesis_records.verified_request_ids(db, run, row, model)
    if row.stage not in _REDUCTION_ROLES:
        return ids
    # Journal.run_call keys the original wire request, even after a protocol fallback.
    wire_hash = row.attempts[0].get("request_sha256")
    if row.run_id != run.run_id or row.repair_round != 0 or not wire_hash:
        return None
    version = None
    expected = wire_hash
    for attempt in row.attempts:
        if attempt.get("version") != version:
            version = attempt.get("version")
            expected = wire_hash
        if attempt.get("request_sha256") != expected:
            return None
        if attempt.get("outcome") == "protocol_rejected":
            expected = attempt["fallback_sha256"]
    checkpoint = digest(
        [
            run.frozen,
            _execution_config(run.config),
            row.stage,
            row.protocol_version,
            row.role,
            row.repair_round,
            row.group_digest,
            row.candidate_digest,
            wire_hash,
            *([supplement_id] if supplement_id else []),
        ]
    )
    return ids if row.digest == checkpoint else None


def _match_receipts(db, run, rows, verified, models, *, dispatched=None, counts=None):
    if dispatched is None:
        dispatched = set(
            db.execute(
                select(_Reservation.attempt_id, _Reservation.request_id).filter_by(
                    project_id=run.project_id, task_id=run.task_id, concept_id=run.run_id
                )
            )
        )
    supplement_id = None
    if getattr(run, "source", None) == "migration":
        supplement_id = db.scalar(
            select(Operation.id)
            .filter_by(run_id=run.run_id, action="supplement")
            .order_by(Operation.expected_version.desc())
            .limit(1)
        )
    candidates, inventories, votes = {}, {}, {}
    reductions = defaultdict(dict)
    for row in rows:
        if (
            row.protocol_version != PROTOCOL_V3
            or not isinstance(row.inputs, list)
            or not isinstance(row.result, dict)
            or row.checksum != digest(row.result)
            or not row.inputs
        ):
            return False
        request_ids = verified_request_ids(db, run, row, models[row.role], supplement_id)
        if request_ids is None:
            return False
        for key in request_ids:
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
            pairs = tuple((r.left_id, r.right_id) for r in relations)
            roles = reductions[row.group_digest, row.candidate_digest, tuple(row.inputs), pairs]
            if row.role in roles:
                return False
            roles[row.role] = tuple(r.relation for r in relations)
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
    if not complete:
        return False

    def load_sources(ids):
        if any(group.startswith(reducer._CONTEXT_V1) for group, *_ in reductions):
            texts = _reduction_sources(db, run, ids, structural=True)
        else:
            texts = _reduction_sources(db, run, ids)
        return texts, reducer._excerpt_restrictions(db, run)

    return _complete_reductions(
        run.config, originals, origins, reductions, load_sources=load_sources
    )
