"""Read S07 event and task state in batches without loading source or release bodies."""

import json
from dataclasses import dataclass

from sqlalchemy import or_, select

from ..builds.models import Build, CurrentRelease
from ..jobs.models import BackgroundJob
from .delivery import latest_delivered_batch


@dataclass(frozen=True)
class BuildStatus:
    build_status: str = "not_triggered"
    build_task_id: str | None = None
    build_release_id: str | None = None
    build_is_current: bool = False
    build_error_code: str | None = None


def _link(event):
    if not event.result_json:
        return None, False
    try:
        result = json.loads(event.result_json)
    except ValueError:
        return None, False
    if isinstance(result, dict):
        for key in ("equivalent_to", "merged_into"):
            if isinstance(result.get(key), str):
                return result[key], key == "equivalent_to"
    return None, False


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


def build_history(session, config, batches):
    """Resolve the page's original events, merged tasks and manual first builds."""
    ids = {b.batch_id: b.build_job_id for b in batches if b and b.build_job_id}
    if not ids:
        return {}
    job = BackgroundJob
    pid = config.project_id
    current_bid = config.current_batch_id
    if current_bid is None and config.scope_epoch == 1:
        legacy = latest_delivered_batch(session, pid)
        current_bid = legacy.batch_id if legacy else None
    events = {
        row.job_id: row
        for row in session.execute(
            select(job.job_id, job.state, job.error_code, job.result_json).where(
                job.project_id == pid, job.kind == "s07_build", job.job_id.in_(ids.values())
            )
        )
    }
    links = {key: _link(row) for key, row in events.items()}
    targets = {target for target, _ in links.values() if target}
    # A manual build can consume a pending import or recover a failed/paused event.
    unresolved = [
        bid for bid, eid in ids.items() if eid in events and events[eid].state != "succeeded"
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
    for bid, eid in ids.items():
        event = events.get(eid)
        target, equivalent = links.get(eid, (None, False))
        task = tasks.get(target or eid)
        if equivalent:
            if (
                not event
                or event.state != "succeeded"
                or not task
                or task.stage != "published"
                or task.state != "succeeded"
            ):
                task = None
        elif task and task.b_version != bid:
            task = None
        elif not target and event and event.state != "succeeded":
            task = by_batch.get(bid, task)
        history[bid] = _status(event, task, equivalent, current_bid != bid)
    return history
