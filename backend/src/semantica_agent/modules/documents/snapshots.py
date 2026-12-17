"""S04 immutable handoff, verified publications and A evidence freshness."""

import hashlib
import json
from datetime import datetime

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.projects.models import Project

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


def _invalid():
    return AppError(
        status_code=409, code="A_SNAPSHOT_MISMATCH", message="导入清单尚未交付或与当前版本不符"
    )


def _encode(data: dict) -> bytes:
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def candidate_bytes(session: Session, project_id: str, task_id: str) -> bytes:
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
    if (
        audited.get("verification_diffs")
        or audited.get("pending_verification_items")
        or audited.get("final_status") != "migrating"
        or not {"generated", "verified"}.issubset(json.loads(task.completed_stages_json))
    ):
        raise _invalid()
    mentions = []
    for row in session.scalars(
        select(ZoneAConceptMention)
        .where(
            ZoneAConceptMention.project_id == project_id,
            ZoneAConceptMention.doc_id == task.doc_id,
            ZoneAConceptMention.version_id == version.version_id,
        )
        .order_by(ZoneAConceptMention.mention_id)
    ):
        item = {
            c.name: getattr(row, c.name)
            for c in ZoneAConceptMention.__table__.columns
            if c.name != "created_at"
            and not (c.name in {"start_offset", "end_offset"} and getattr(row, c.name) is None)
        }
        item["unresolved_terms"] = json.loads(item.pop("unresolved_terms_json"))
        mentions.append(item)
    if len(mentions) != len(audited["verified_mentions"]):
        raise _invalid()
    return _encode(
        dict(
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
            lines=json.loads(version.lines_json),
            outbound_hints=json.loads(version.outbound_hints_json),
            parser_warnings=json.loads(version.parser_warnings_json),
            candidates=audited["candidates"],
            mentions=mentions,
            generate_model=task.generate_model,
            verify_model=task.verify_model,
        )
    )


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
        raise AppError(
            status_code=404, code="DOC_VERSION_NOT_FOUND", message="原始版本证据不可用"
        ) from exc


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
        raise AppError(status_code=404, code="NOT_FOUND", message="迁移任务不存在")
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
        raise AppError(status_code=404, code="NOT_FOUND", message="迁移任务不存在")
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
    return AppError(
        status_code=409, code="A_EVIDENCE_STALE", message="文档证据已变更或不可用，请重新取证"
    )


def preload_evidence(session, project_id, doc_ids):
    """Read immutable bytes before acquiring any row locks. Never reuse across transactions."""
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


def history(session: Session, project_id: str) -> SnapshotHistory:
    events = []
    query = (
        select(ZoneASnapshotEvent)
        .where(ZoneASnapshotEvent.project_id == project_id)
        .order_by(ZoneASnapshotEvent.event_id)
    )
    rows = list(session.scalars(query))
    active = _active(session, project_id)
    last = rows[-1].event_id if rows else 0
    if last != _last_event(session, project_id):
        raise _stale()
    for event in rows:
        data = verified_payload(
            session, project_id, event.doc_id, event.version_id, event.snapshot_sha256
        )
        events.append(
            SnapshotEvent(
                event_id=event.event_id,
                kind=event.kind,
                doc_id=event.doc_id,
                version_id=event.version_id,
                snapshot_sha256=event.snapshot_sha256,
                created_at=event.created_at,
                parser_version=data["parser_version"],
                content_sha256=data["content_sha256"],
                mentions=data["mentions"],
            )
        )
    return SnapshotHistory(
        project_id=project_id,
        snapshot_ref=_snapshot_ref(project_id, last, active),
        active_versions={doc: version for doc, version, _ in active},
        events=events,
    )


def readable_versions(
    session: Session,
    project_id: str,
    snapshot_ref: str | None,
    ids: set[str],
    *,
    doc_id: str | None,
    version_id: str | None,
) -> tuple[str, dict[str, tuple[str, str]]]:
    """Replay confirmed events at the exact S04 cutoff, then enforce current visibility."""
    if snapshot_ref == "a_snap_empty":
        return snapshot_ref, {}
    if snapshot_ref:
        parts = snapshot_ref.split("_")
        cutoff = (
            int(parts[2])
            if len(parts) == 4 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18
            else 0
        )
    elif version_id:
        # Reverse navigation from an old S04 version pins its confirmation event.
        if not doc_id or doc_id not in ids:
            return "a_snap_empty", {}
        cutoff = (
            session.scalar(
                select(ZoneASnapshotEvent.event_id)
                .where(
                    ZoneASnapshotEvent.project_id == project_id,
                    ZoneASnapshotEvent.doc_id == doc_id,
                    ZoneASnapshotEvent.version_id == version_id,
                    ZoneASnapshotEvent.kind.in_(("added", "revised", "restored")),
                )
                .order_by(ZoneASnapshotEvent.event_id.desc())
                .limit(1)
            )
            or 0
        )
    else:
        cutoff = _last_event(session, project_id)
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
    if snapshot_ref and actual != snapshot_ref:
        raise AppError(status_code=404, code="DOC_VERSION_NOT_FOUND", message="指定文档快照不可用")
    if doc_id and version_id and active.get(doc_id, (None,))[0] != version_id:
        return actual, {}
    visible = {
        doc.doc_id: doc
        for doc in session.scalars(
            select(ZoneADocument).where(
                ZoneADocument.project_id == project_id,
                ZoneADocument.doc_id.in_(ids & active.keys()),
                ZoneADocument.is_deprecated.is_(False),
                ZoneADocument.published_version_id.is_not(None),
            )
        )
    }
    if doc_id and doc_id not in visible:
        return ("a_snap_empty" if version_id and not snapshot_ref else actual), {}
    # Prove the reverse target before reading any other material on its page.
    result = {}
    for key in sorted(visible, key=lambda item: item != doc_id):
        doc = visible[key]
        version, digest = active[doc.doc_id]
        try:
            verified_payload(session, project_id, doc.doc_id, version, digest)
        except AppError as exc:
            if doc.doc_id == doc_id:
                raise AppError(
                    status_code=409,
                    code="SCENARIO_SOURCE_UNAVAILABLE",
                    message="指定版本的原文暂时不可用",
                ) from exc
            continue
        result[doc.doc_id] = (doc.filename, version)
    return actual, result
