"""Read S07 event and task state in batches without loading source or release bodies."""

import json
from dataclasses import dataclass

from sqlalchemy import or_, select

from ..builds.models import Build, CurrentRelease
from ..jobs.models import BackgroundJob
from .delivery import current_batch_id


@dataclass(frozen=True)
class BuildStatus:
    build_status: str = "not_triggered"
    build_task_id: str | None = None
    build_release_id: str | None = None
    build_is_current: bool = False
    build_error_code: str | None = None


def _strict_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Duplicate JSON key")
        obj[key] = value
    return obj


def _json_object(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_strict_pairs) if raw else None
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _safe_job_id(value) -> str | None:
    if isinstance(value, str) and value and len(value) <= 128 and value.isascii():
        return value
    return None


def _link(result):
    equivalent = "equivalent_to" in result
    target = _safe_job_id(result.get("equivalent_to" if equivalent else "merged_into"))
    return target, equivalent


def _status(event, task, equivalent, superseded):
    if not event:
        return BuildStatus("failed", build_error_code="BUILD_EVENT_MISSING")
    if task:
        if task.state == "succeeded" and task.stage == "published" and task.release_id:
            return BuildStatus(
                "unchanged" if equivalent else "published",
                task.job_id,
                task.release_id,
                task.release_id == task.current_release,
            )
        if task.state in ("queued", "pending_dispatch", "running"):
            return BuildStatus("running" if task.state == "running" else "queued", task.job_id)
        return BuildStatus(
            "paused" if task.state == "needs_reconcile" else "failed",
            task.job_id,
            build_error_code=task.error_code or "BUILD_RELEASE_UNAVAILABLE",
        )
    if event.state == "needs_reconcile":
        return BuildStatus("paused", build_error_code=event.error_code)
    if event.state == "failed":
        return BuildStatus("failed", build_error_code=event.error_code)
    if event.state == "succeeded":
        return BuildStatus("failed", build_error_code="BUILD_RELEASE_UNAVAILABLE")
    return BuildStatus("superseded" if superseded else "pending_dispatch")


_UNRESOLVED = object()


def build_history(session, config, batches, *, current_bid=_UNRESOLVED):
    """Resolve the page's original events, merged tasks and manual first builds."""
    by_id = {b.batch_id: b for b in batches if b and b.build_job_id}
    if not by_id:
        return {}
    job = BackgroundJob
    pid = config.project_id
    if current_bid is _UNRESOLVED:
        current_bid = current_batch_id(session, config)
    event_ids = {b.build_job_id for b in by_id.values()}
    events = {
        row.job_id: row
        for row in session.execute(
            select(job.job_id, job.state, job.error_code, job.result_json, job.payload_json).where(
                job.project_id == pid, job.kind == "s07_build", job.job_id.in_(event_ids)
            )
        )
    }
    results = {key: _json_object(row.result_json) for key, row in events.items()}
    links = {key: _link(result) for key, result in results.items()}
    targets = {target for target, _ in links.values() if target}
    # A manual build can consume a pending import or recover a failed/paused event.
    unresolved = [
        bid
        for bid, batch in by_id.items()
        if (event := events.get(batch.build_job_id)) and event.state != "succeeded"
    ]
    tasks = {}
    by_batch = {}
    for row in session.execute(
        select(
            job.job_id,
            job.state,
            job.error_code,
            Build.b_version,
            Build.stage,
            Build.release_id,
            CurrentRelease.release_id.label("current_release"),
        )
        .join(Build, Build.job_id == job.job_id)
        .outerjoin(CurrentRelease, CurrentRelease.project_id == Build.project_id)
        .where(
            job.project_id == pid,
            job.kind == "s07_build",
            Build.project_id == pid,
            or_(Build.b_version.in_(unresolved), Build.job_id.in_(targets | events.keys())),
        )
        .order_by(job.created_at.desc(), job.job_id.desc())
    ):
        tasks[row.job_id] = row
        by_batch.setdefault(row.b_version, row)
    history = {}
    for bid, batch in by_id.items():
        eid = batch.build_job_id
        event = events.get(eid)
        target, equivalent = links.get(eid, (None, False))
        task = tasks.get(target or eid)
        if equivalent:
            expected_payload = {
                "project_id": pid,
                "batch_id": bid,
                "manifest_sha256": batch.manifest_sha256,
                "scope_hash": batch.scope_hash,
            }
            if (
                not event
                or event.state != "succeeded"
                or not task
                or task.stage != "published"
                or task.state != "succeeded"
                or not task.b_version
                or task.b_version == bid
                or results[eid] != {"equivalent_to": task.job_id}
                or not batch.manifest_sha256
                or not batch.scope_hash
                or _json_object(event.payload_json) != expected_payload
            ):
                history[bid] = BuildStatus("failed", build_error_code="BUILD_RELEASE_UNAVAILABLE")
                continue
        elif task and task.b_version != bid:
            task = None
        elif not target and event and event.state != "succeeded":
            task = by_batch.get(bid, task)
        history[bid] = _status(event, task, equivalent, current_bid != bid)
    return history
