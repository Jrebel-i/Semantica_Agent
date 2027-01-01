"""S04 immutable handoff, verified publications and A evidence freshness."""

import hashlib
import json
from datetime import datetime

from pydantic import BaseModel, Field
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from semantica_agent.core.envelope import page_count
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import read_snapshot as open_read_snapshot
from semantica_agent.db.engine import scalar_page
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.usecases import require_knowledge_project
from semantica_agent.semantic_audit.quarantine import (
    spans_overlap,
    stage1_defect_codes,
    valid_span,
)

from .models import (
    ZoneAConceptMention,
    ZoneADocument,
    ZoneADocumentVersion,
    ZoneAMigrationTask,
    ZoneASnapshotEvent,
)
from .snapshot_store import read_snapshot


class ConfirmSnapshot(BaseModel):
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SnapshotEvent(BaseModel):
    event_id: int
    kind: str
    doc_id: str
    version_id: str
    snapshot_sha256: str
    created_at: datetime
    parser_version: str
    content_sha256: str
    mentions: list[dict]


class SnapshotHistory(BaseModel):
    project_id: str
    snapshot_ref: str
    active_versions: dict[str, str]
    events: list[SnapshotEvent]
    page: int = 1
    page_size: int = 20
    total: int = 0
    total_pages: int = 0


def _invalid():
    return AppError.conflict("A_SNAPSHOT_MISMATCH", "导入清单尚未交付或与当前版本不符")


def _encode(data: dict) -> bytes:
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def semantic_receipt_digest(receipt):
    return hashlib.sha256(_encode(receipt)).hexdigest()


def dual_receipt_models(task, receipt):
    from .checkpoints import STAGE1_PROTOCOL_V3

    models = receipt.get("verifier_models")
    return (
        receipt.get("protocol") == STAGE1_PROTOCOL_V3
        and type(receipt.get("quorum_required")) is int
        and receipt["quorum_required"] == 2
        and receipt.get("primary_model") == task.generate_model
        and isinstance(models, list)
        and len(models) == 2
        and all(isinstance(m, str) and m.strip() for m in [task.generate_model, *models])
        and len({m.strip() for m in [task.generate_model, *models]}) == 3
        and task.verify_model == ",".join(models)[:128]
    )


def _validate_partial(task, audited, mentions, lines, *, verify_batches: bool = True):
    from .checkpoints import STAGE1_PROTOCOL_V3

    if not task.batch_plan_sha256:
        raise _invalid()
    batches = task.batches if verify_batches else ()
    if verify_batches and not batches:
        raise _invalid()
    for batch in batches:
        try:
            execution = json.loads(batch.anchor_json)["_execution"]
        except (ValueError, TypeError, KeyError):
            raise _invalid() from None
        if (
            not isinstance(execution, dict)
            or execution.get("protocol") != STAGE1_PROTOCOL_V3
            or execution.get("partial_quarantine_enabled") is not True
        ):
            raise _invalid()
    sources = audited.get("quarantined_sources")
    diffs = audited.get("verification_diffs")
    pending = audited.get("pending_verification_items")
    receipt = audited.get("semantic_audit", {})
    if (
        not mentions
        or audited.get("business_questions")
        or not isinstance(receipt, dict)
        or receipt.get("protocol") != STAGE1_PROTOCOL_V3
        or not isinstance(receipt.get("mentions_full"), list)
        or not isinstance(sources, list)
        or not sources
        or not isinstance(diffs, list)
        or not diffs
        or not isinstance(pending, list)
    ):
        raise _invalid()

    def anchored(row):
        if not valid_span(row) or row["end_line"] > len(lines):
            return False
        start = lines[row["start_line"] - 1]
        end = lines[row["end_line"] - 1]
        return row["section_id"] == start["section_id"] == end["section_id"] and (
            row.get("end_offset") is None or row["end_offset"] <= len(start["text"])
        )

    codes = {}
    for entry in [*diffs, *pending]:
        local = stage1_defect_codes(entry)
        if not local or entry.get("quarantined") is not True:
            raise _invalid()
        codes.setdefault(entry["source_id"], set()).update(local)
    if codes.keys() != {d["source_id"] for d in diffs}:
        raise _invalid()
    coverage = receipt.get("source_coverage", [])
    if (
        not isinstance(coverage, list)
        or not coverage
        or not all(
            isinstance(row, dict) and isinstance(row.get("source_id"), str) for row in coverage
        )
    ):
        raise _invalid()
    by_id = {row["source_id"]: row for row in coverage}
    quorum = receipt.get("quorum_required")
    votes = receipt.get("verifier_verdicts")
    if (
        len(by_id) != len(coverage)
        or not dual_receipt_models(task, receipt)
        or not isinstance(votes, dict)
        or set(votes) != {f"verifier_{i}" for i in range(1, quorum + 1)}
        or not all(isinstance(rows, dict) for rows in votes.values())
    ):
        raise _invalid()
    vote_key_sets = {frozenset(rows) for rows in votes.values()}
    if len(vote_key_sets) != 1:
        raise _invalid()
    all_vote_keys = set(next(iter(vote_key_sets)))
    if not by_id.keys() <= all_vote_keys:
        raise _invalid()
    cross = all_vote_keys - by_id.keys()
    if verify_batches and len(task.batches) > 1:
        try:
            ledger = json.loads(task.batches[0].verified_json)["_restriction_ledger"]
            calls = [
                stage
                for stage, kind, *_ in ledger.values()
                if kind == "success" and stage.startswith("cross_piece_audit")
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise _invalid() from exc
        waves = len(set(calls))
        expected = (
            {"doc_cross_piece"}
            if waves == 1
            else {f"doc_cross_piece_w{i}" for i in range(1, waves + 1)}
        )
        if not waves or len(calls) != quorum * waves or cross != expected:
            raise _invalid()
    elif verify_batches and cross:
        raise _invalid()
    for rows in votes.values():
        for key, vote in rows.items():
            if key in by_id:
                allowed = (
                    ("PASS", "FAIL_BLOCKING", "FAIL_REPAIRABLE") if key in codes else ("PASS",)
                )
                if (
                    not isinstance(vote, dict)
                    or vote.get("source_id") != key
                    or vote.get("verdict") not in allowed
                ):
                    raise _invalid()
            elif (
                not isinstance(vote, dict)
                or not key.startswith("doc_cross_piece")
                or vote.get("verdict") != "PASS"
            ):
                raise _invalid()
    for source in sources:
        if not anchored(source) or not stage1_defect_codes(source):
            raise _invalid()
        key = source["source_id"]
        if (
            not isinstance(source.get("message"), str)
            or not {"start_offset", "end_offset"} <= source.keys()
            or key not in codes
            or source.get("codes") != sorted(codes.pop(key))
        ):
            raise _invalid()
        if key not in by_id or any(
            field not in by_id[key] or by_id[key][field] != source[field]
            for field in ("start_line", "end_line", "start_offset", "end_offset")
        ):
            raise _invalid()
    if codes:
        raise _invalid()
    for rows in (
        mentions,
        audited["verified_mentions"],
        audited.get("candidates"),
        receipt.get("mentions_full", []),
    ):
        if not isinstance(rows, list):
            raise _invalid()
        for item in rows:
            if (
                not anchored(item)
                or item.get("physical_mapping_blocked")
                or any(spans_overlap(item, source) for source in sources)
            ):
                raise _invalid()


def _validate_staged_receipt(task, receipt, *, verify_batches: bool = True):
    from .checkpoints import STAGE1_PROTOCOL_V3

    try:
        if receipt is not None and not isinstance(receipt, dict):
            raise _invalid()
        is_v3 = receipt is not None and receipt.get("protocol") == STAGE1_PROTOCOL_V3
        if verify_batches:
            protocols = {
                json.loads(batch.anchor_json).get("_execution", {}).get("protocol")
                for batch in task.batches
            }
            if STAGE1_PROTOCOL_V3 not in protocols and not is_v3:
                return  # Frozen pre-v3 output remains readable.
            if protocols != {STAGE1_PROTOCOL_V3}:
                raise _invalid()
        elif not is_v3:
            # Independent importer only holds 3-table SELECT grants; pre-v3 frozen
            # candidates remain readable while v3 receipt stripping/downgrade is
            # blocked by snapshot_store manifest SHA-256 and runtime confirmation.
            return
        if not dual_receipt_models(task, receipt):
            raise _invalid()
        coverage = receipt["source_coverage"]
        keys = {row["source_id"] for row in coverage}
        votes = receipt["verifier_verdicts"]
        if not keys or len(keys) != len(coverage) or set(votes) != {"verifier_1", "verifier_2"}:
            raise _invalid()
        if votes["verifier_1"].keys() != votes["verifier_2"].keys():
            raise _invalid()
        cross = votes["verifier_1"].keys() - keys
        if verify_batches and len(task.batches) > 1:
            # Cross-piece calls use batch zero and are journaled in batch one.
            # The two summaries could otherwise omit the same wave.
            ledger = json.loads(task.batches[0].verified_json)["_restriction_ledger"]
            calls = [
                stage
                for stage, kind, *_ in ledger.values()
                if kind == "success" and stage.startswith("cross_piece_audit")
            ]
            waves = len(set(calls))
            expected = (
                {"doc_cross_piece"}
                if waves == 1
                else {f"doc_cross_piece_w{i}" for i in range(1, waves + 1)}
            )
            if not waves or len(calls) != 2 * waves or cross != expected:
                raise _invalid()
        elif verify_batches and cross:
            raise _invalid()
        for rows in votes.values():
            # Multi-piece plans also carry document-level cross-piece audit votes.
            if not keys <= rows.keys() or any(
                vote["verdict"] != "PASS"
                or (
                    vote["source_id"] != key
                    if key in keys
                    else not key.startswith("doc_cross_piece")
                )
                for key, vote in rows.items()
            ):
                raise _invalid()
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise _invalid() from exc


def _serialize_mention(row: ZoneAConceptMention) -> dict:
    item = {
        c.name: getattr(row, c.name)
        for c in ZoneAConceptMention.__table__.columns
        if c.name != "created_at"
        and not (c.name in {"start_offset", "end_offset"} and getattr(row, c.name) is None)
    }
    item["unresolved_terms"] = json.loads(item.pop("unresolved_terms_json"))
    return item


def candidate_bytes(
    session: Session, project_id: str, task_id: str, *, verify_batches: bool = True
) -> bytes:
    task = session.get(ZoneAMigrationTask, task_id)
    if (
        not task
        or task.project_id != project_id
        or task.stale_ignored
        or task.stage not in {"staged_candidate", "import_confirmed"}
        or not task.verification_payload_json
    ):
        raise _invalid()
    version = session.get(ZoneADocumentVersion, task.version_id)
    if not version or version.project_id != project_id or version.doc_id != task.doc_id:
        raise _invalid()
    audited = json.loads(task.verification_payload_json)
    partial = audited.get("partial_quarantine") is True
    if (
        (
            not partial
            and (audited.get("verification_diffs") or audited.get("pending_verification_items"))
        )
        or not isinstance(audited.get("verified_mentions"), list)
        or audited.get("final_status") != "migrating"
        or not {"generated", "verified"}.issubset(json.loads(task.completed_stages_json))
    ):
        raise _invalid()
    mentions = [
        _serialize_mention(row)
        for row in session.scalars(
            select(ZoneAConceptMention)
            .where(
                ZoneAConceptMention.project_id == project_id,
                ZoneAConceptMention.doc_id == task.doc_id,
                ZoneAConceptMention.version_id == version.version_id,
            )
            .order_by(ZoneAConceptMention.mention_id)
        )
    ]

    if len(mentions) != len(audited["verified_mentions"]):
        raise _invalid()
    lines = json.loads(version.lines_json)
    if partial:
        _validate_partial(task, audited, mentions, lines, verify_batches=verify_batches)
    elif task.stage == "staged_candidate":
        _validate_staged_receipt(task, audited.get("semantic_audit"), verify_batches=verify_batches)
    semantic = {}
    if receipt := audited.get("semantic_audit"):
        semantic = dict(
            semantic_audit_receipt_sha256=semantic_receipt_digest(receipt),
            semantic_mentions=receipt["mentions_full"],
        )
    payload = dict(
        **semantic,
        format_version=1,
        project_id=project_id,
        task_id=task_id,
        doc_id=task.doc_id,
        version_id=version.version_id,
        version_number=version.version_number,
        content_sha256=version.content_sha256,
        parser_version=version.parser_version,
        normalized_text=version.normalized_text,
        sections=json.loads(version.sections_json),
        lines=lines,
        outbound_hints=json.loads(version.outbound_hints_json),
        parser_warnings=json.loads(version.parser_warnings_json),
        candidates=audited["candidates"],
        mentions=mentions,
        generate_model=task.generate_model,
        verify_model=task.verify_model,
    )
    if partial:
        payload["partial_coverage"] = True
        payload["quarantined_sources"] = audited["quarantined_sources"]
    return _encode(payload)


def verified_payload(
    session: Session, project_id: str, doc_id: str, version_id: str, digest: str
) -> dict:
    root = session.get_bind().get_execution_options().get("zone_a_root")
    try:
        if not root:
            raise ValueError
        payload = read_snapshot(root, project_id, digest)
        data = json.loads(payload)
        if (
            not isinstance(data, dict)
            or data.get("project_id") != project_id
            or data.get("doc_id") != doc_id
            or data.get("version_id") != version_id
            or hashlib.sha256(payload).hexdigest() != digest
        ):
            raise ValueError
        return data
    except (OSError, ValueError) as exc:
        raise AppError.not_found("DOC_VERSION_NOT_FOUND", "原始版本证据不可用") from exc


def record_change(
    session: Session, doc: ZoneADocument, version: ZoneADocumentVersion, kind: str, now: datetime
) -> None:
    if (
        not version.snapshot_sha256
        or version.doc_id != doc.doc_id
        or version.project_id != doc.project_id
    ):
        raise _invalid()
    session.add(
        ZoneASnapshotEvent(
            project_id=doc.project_id,
            doc_id=doc.doc_id,
            version_id=version.version_id,
            snapshot_sha256=version.snapshot_sha256,
            kind=kind,
            created_at=now,
        )
    )


def verify_delivery(session: Session, project_id: str, task_id: str, digest: str) -> None:
    """Verify immutable storage before acquiring the project write lock."""
    task = session.get(ZoneAMigrationTask, task_id)
    if not task or task.project_id != project_id:
        raise AppError.not_found("NOT_FOUND", "迁移任务不存在")
    if task.candidate_manifest_sha256 != digest:
        raise _invalid()
    try:
        verified_payload(session, project_id, task.doc_id, task.version_id, digest)
    except AppError as exc:
        raise _invalid() from exc


def confirm_import(
    session: Session, project_id: str, task_id: str, digest: str, now: datetime
) -> ZoneAMigrationTask:
    task = session.get(ZoneAMigrationTask, task_id, with_for_update=True)
    if not task or task.project_id != project_id:
        raise AppError.not_found("NOT_FOUND", "迁移任务不存在")
    doc = session.get(ZoneADocument, task.doc_id, with_for_update=True)
    version = session.get(ZoneADocumentVersion, task.version_id)
    if (
        not doc
        or doc.project_id != project_id
        or doc.is_deprecated
        or not version
        or (
            (doc.latest_version_id != task.version_id or doc.latest_task_id != task_id)
            and not (task.legacy_baseline and doc.published_version_id in (None, task.version_id))
        )
        or task.candidate_manifest_sha256 != digest
    ):
        raise _invalid()
    if hashlib.sha256(candidate_bytes(session, project_id, task_id)).hexdigest() != digest:
        raise _invalid()
    if task.status == "synced":
        return task
    if task.stage != "staged_candidate" or task.status != "migrating":
        raise _invalid()
    version.snapshot_sha256 = digest
    record_change(session, doc, version, "revised" if doc.published_version_id else "added", now)
    doc.published_version_id = version.version_id
    version.migration_status = task.status = "synced"
    if doc.latest_version_id == task.version_id:
        doc.migration_status = "synced"
    task.stage = "import_confirmed"
    doc.updated_at = task.updated_at = now
    return task


def _active(session: Session, project_id: str):
    return session.execute(
        select(
            ZoneADocument.doc_id,
            ZoneADocument.published_version_id,
            ZoneADocumentVersion.snapshot_sha256,
        )
        .join(
            ZoneADocumentVersion,
            (ZoneADocumentVersion.version_id == ZoneADocument.published_version_id)
            & (ZoneADocumentVersion.doc_id == ZoneADocument.doc_id)
            & (ZoneADocumentVersion.project_id == ZoneADocument.project_id),
        )
        .where(
            ZoneADocument.project_id == project_id,
            ZoneADocument.is_deprecated.is_(False),
            ZoneADocumentVersion.snapshot_sha256.is_not(None),
        )
        .order_by(ZoneADocument.doc_id)
    ).all()


def _last_event(session: Session, project_id: str) -> int:
    return (
        session.scalar(
            select(ZoneASnapshotEvent.event_id)
            .where(ZoneASnapshotEvent.project_id == project_id)
            .order_by(ZoneASnapshotEvent.event_id.desc())
            .limit(1)
        )
        or 0
    )


def _snapshot_ref(project_id: str, last: int, active: list) -> str:
    if not last and not active:
        return "a_snap_empty"
    digest = hashlib.sha256(
        _encode(dict(project=project_id, last=last, active=[tuple(row) for row in active]))
    ).hexdigest()
    return f"a_snap_{last}_{digest}"


def current_snapshot_ref(session: Session, project_id: str) -> str:
    return _snapshot_ref(project_id, _last_event(session, project_id), _active(session, project_id))


def _stale():
    return AppError.conflict("A_EVIDENCE_STALE", "文档证据已变更或不可用，请重新取证")


def preload_evidence(session, project_id, doc_ids):
    """Read immutable bytes before locks; transfer only via bind_preloaded_evidence."""
    active = _active(session, project_id) if doc_ids else []
    cache = {}
    try:
        for doc, version, digest in active:
            if doc in doc_ids:
                cache[doc, version, digest] = verified_payload(
                    session, project_id, doc, version, digest
                )
    except AppError as exc:
        raise _stale() from exc
    session.info["review_payloads"] = (session.get_transaction(), project_id, cache)


def capture_preloaded_evidence(session):
    proof = session.info.get("review_payloads")
    if proof is None:
        return None
    return proof[1], dict(proof[2])


def bind_preloaded_evidence(session, preloaded) -> None:
    if preloaded is None:
        return
    project_id, cache = preloaded
    session.info["review_payloads"] = (session.get_transaction(), project_id, dict(cache))


def has_preloaded_evidence(session, project_id: str) -> bool:
    proof = session.info.get("review_payloads")
    return bool(proof and proof[0] is session.get_transaction() and proof[1] == project_id)


def prepared_payload(session, project_id, doc_id, version_id, digest):
    proof = session.info.get("review_payloads")
    if proof and proof[0] is session.get_transaction() and proof[1] == project_id:
        try:
            return proof[2][doc_id, version_id, digest]
        except KeyError:
            # A new delivery or a different citation must be checked outside the locks.
            raise _stale() from None
    return verified_payload(session, project_id, doc_id, version_id, digest)


def require_current_evidence(
    session: Session, project_id: str, snapshot_ref: str | None, doc_ids: set[str]
) -> dict[str, str]:
    """Check only cited documents. A withdrawal followed by restoration still voids a review."""
    if snapshot_ref == "a_snap_empty":
        if _last_event(session, project_id):
            raise _stale()
        return {}
    parts = (snapshot_ref or "").split("_")
    if len(parts) != 4 or parts[:2] != ["a", "snap"] or not parts[2].isdigit():
        raise _stale()
    cutoff = int(parts[2])
    active = [tuple(row) for row in _active(session, project_id) if row.doc_id in doc_ids]
    try:
        for doc_id, version_id, digest in active:
            prepared_payload(session, project_id, doc_id, version_id, digest)
    except AppError as exc:
        raise _stale() from exc
    # Prepared callers already serialize on the project. Avoid a lock upgrade after a run lock.
    proof = session.info.get("review_payloads")
    if not proof or proof[:2] != (session.get_transaction(), project_id):
        session.get(Project, project_id, with_for_update=True)
    changed = session.scalar(
        select(ZoneASnapshotEvent.event_id)
        .where(
            ZoneASnapshotEvent.project_id == project_id,
            ZoneASnapshotEvent.doc_id.in_(doc_ids),
            ZoneASnapshotEvent.event_id > cutoff,
        )
        .limit(1)
    )
    if changed or active != [
        tuple(row) for row in _active(session, project_id) if row.doc_id in doc_ids
    ]:
        raise _stale()
    return {doc: version for doc, version, _ in active}


def history(
    session: Session,
    project_id: str,
    *,
    page: int = 1,
    page_size: int = 20,
    include_events: bool = True,
    include_mentions: bool = True,
) -> SnapshotHistory:
    active = _active(session, project_id)
    if not include_events:
        total, last = session.execute(
            select(
                func.count(ZoneASnapshotEvent.event_id),
                func.coalesce(func.max(ZoneASnapshotEvent.event_id), 0),
            ).where(ZoneASnapshotEvent.project_id == project_id)
        ).one()
        return SnapshotHistory(
            project_id=project_id,
            snapshot_ref=_snapshot_ref(project_id, last, active),
            active_versions={doc: version for doc, version, _ in active},
            events=[],
            page=page,
            page_size=page_size,
            total=total,
            total_pages=page_count(total, page_size),
        )

    last = _last_event(session, project_id)
    events: list[SnapshotEvent] = []
    if last == 0:
        total = 0
    else:
        query = (
            select(ZoneASnapshotEvent)
            .where(
                ZoneASnapshotEvent.project_id == project_id,
                ZoneASnapshotEvent.event_id <= last,
            )
            .order_by(ZoneASnapshotEvent.event_id)
        )
        total, rows = scalar_page(session, query, (page - 1) * page_size, page_size)
        if rows:
            version_ids = {event.version_id for event in rows}
            ver_rows = session.execute(
                select(
                    ZoneADocumentVersion.doc_id,
                    ZoneADocumentVersion.version_id,
                    ZoneADocumentVersion.snapshot_sha256,
                    ZoneADocumentVersion.parser_version,
                    ZoneADocumentVersion.content_sha256,
                ).where(
                    ZoneADocumentVersion.project_id == project_id,
                    ZoneADocumentVersion.version_id.in_(version_ids),
                )
            ).all()
            versions_by_key = {
                (row.doc_id, row.version_id): (
                    row.snapshot_sha256,
                    row.parser_version,
                    row.content_sha256,
                )
                for row in ver_rows
            }
            verified_keys = {
                (event.doc_id, event.version_id)
                for event in rows
                if (meta := versions_by_key.get((event.doc_id, event.version_id))) is not None
                and meta[0] is not None
                and meta[0] == event.snapshot_sha256
            }
            mentions_by_key: dict[tuple[str, str], list[dict]] = {}
            corrupt_mention_keys: set[tuple[str, str]] = set()
            if include_mentions and verified_keys:
                verified_version_ids = {version_id for _, version_id in verified_keys}
                mention_rows = session.scalars(
                    select(ZoneAConceptMention)
                    .where(
                        ZoneAConceptMention.project_id == project_id,
                        ZoneAConceptMention.version_id.in_(verified_version_ids),
                    )
                    .order_by(ZoneAConceptMention.version_id, ZoneAConceptMention.mention_id)
                ).all()
                expected_by_key = {key: versions_by_key[key][1] for key in verified_keys}
                verified_docs_by_version: dict[str, set[str]] = {}
                for doc_id, version_id in verified_keys:
                    verified_docs_by_version.setdefault(version_id, set()).add(doc_id)
                for row in mention_rows:
                    key = (row.doc_id, row.version_id)
                    expected_parser = expected_by_key.get(key)
                    if expected_parser is None:
                        for verified_doc_id in verified_docs_by_version.get(row.version_id, ()):
                            corrupt_mention_keys.add((verified_doc_id, row.version_id))
                        continue
                    if row.parser_version != expected_parser:
                        corrupt_mention_keys.add(key)
                        continue
                    try:
                        serialized = _serialize_mention(row)
                    except (TypeError, ValueError):
                        corrupt_mention_keys.add(key)
                        continue
                    mentions_by_key.setdefault(key, []).append(serialized)

            fallback_cache: dict[tuple[str, str, str], dict] = {}
            for event in rows:
                key = (event.doc_id, event.version_id)
                version_meta = versions_by_key.get(key)
                can_use_db = (
                    version_meta is not None
                    and version_meta[0] is not None
                    and version_meta[0] == event.snapshot_sha256
                    and key in verified_keys
                    and (not include_mentions or key not in corrupt_mention_keys)
                )
                if can_use_db:
                    assert version_meta is not None
                    _, parser_version, content_sha256 = version_meta
                    mentions = mentions_by_key.get(key, []) if include_mentions else []
                else:
                    cache_key = (event.snapshot_sha256, event.doc_id, event.version_id)
                    if cache_key not in fallback_cache:
                        fallback_cache[cache_key] = verified_payload(
                            session,
                            project_id,
                            event.doc_id,
                            event.version_id,
                            event.snapshot_sha256,
                        )
                    data = fallback_cache[cache_key]
                    parser_version = data["parser_version"]
                    content_sha256 = data["content_sha256"]
                    mentions = data["mentions"] if include_mentions else []
                events.append(
                    SnapshotEvent(
                        event_id=event.event_id,
                        kind=event.kind,
                        doc_id=event.doc_id,
                        version_id=event.version_id,
                        snapshot_sha256=event.snapshot_sha256,
                        created_at=event.created_at,
                        parser_version=parser_version,
                        content_sha256=content_sha256,
                        mentions=mentions,
                    )
                )
    return SnapshotHistory(
        project_id=project_id,
        snapshot_ref=_snapshot_ref(project_id, last, active),
        active_versions={doc: version for doc, version, _ in active},
        events=events,
        page=page,
        page_size=page_size,
        total=total,
        total_pages=page_count(total, page_size),
    )


def list_snapshot_history(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    page: int = 1,
    page_size: int = 20,
    include_events: bool = True,
    include_mentions: bool = True,
) -> SnapshotHistory:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with open_read_snapshot(engine) as session:
        require_knowledge_project(session, project_id, require_writable=False)
        return history(
            session,
            project_id,
            page=page,
            page_size=page_size,
            include_events=include_events,
            include_mentions=include_mentions,
        )


def resolve_snapshot_ref(session: Session, project_id: str, snapshot_ref: str | None) -> str:
    """Verify a pinned catalog cutoff without reading original documents."""
    if not snapshot_ref:
        return current_snapshot_ref(session, project_id)
    if snapshot_ref == "a_snap_empty":
        return snapshot_ref
    snapshot_catalog(session, project_id, snapshot_ref)
    return snapshot_ref


def snapshot_catalog(session: Session, project_id: str, snapshot_ref: str):
    """Resolve document versions and content digests at the authenticated event cutoff."""
    parts = snapshot_ref.split("_")
    cutoff = (
        int(parts[2])
        if len(parts) == 4 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18
        else 0
    )
    events = session.scalars(
        select(ZoneASnapshotEvent)
        .where(ZoneASnapshotEvent.project_id == project_id, ZoneASnapshotEvent.event_id <= cutoff)
        .order_by(ZoneASnapshotEvent.event_id)
    )
    active = {}
    last = 0
    for event in events:
        last = event.event_id
        if event.kind == "withdrawn":
            active.pop(event.doc_id, None)
        else:
            active[event.doc_id] = (event.version_id, event.snapshot_sha256)
    actual = _snapshot_ref(project_id, last, [(key, *active[key]) for key in sorted(active)])
    if actual != snapshot_ref:
        raise AppError.not_found("DOC_VERSION_NOT_FOUND", "指定文档快照不可用")
    return active
