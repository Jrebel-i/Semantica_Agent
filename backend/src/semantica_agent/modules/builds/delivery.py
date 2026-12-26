"""Read-only S07 progress for a single S11 revision. Never expose build payloads."""

import json

from pydantic import BaseModel, Field
from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.iam.authz import get_project_effective_permissions, require_permission
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.models import ZoneCCommitRun

from .impacts import active_blocks
from .models import Build, CurrentRelease, Rollback


class RevisionDelivery(BaseModel):
    effective: bool = False
    current_release: str | None = None
    current_commit: str | None = None
    job_id: str | None = None
    state: str | None = None
    stage: str | None = None
    failure: str | None = None
    build_commit: str | None = None
    published_release: str | None = None
    waiting_reason: str | None = None
    available_actions: list[str] = Field(default_factory=list)

    def waiting(self, reason, *actions):
        self.waiting_reason = reason
        self.available_actions = list(actions)
        return self


def _commit_progress(session, pid, result, job):
    if job and job.kind == "zone_c_commit":
        if job.state == "needs_reconcile":
            return result.waiting("commit_reconcile_required", "reconcile_commit")
        if job.state == "failed":
            return result.waiting("commit_failed", "review_commit")
        if job.state == "pending_dispatch":
            return result.waiting("dispatch_pending", "refresh")
        if job.state in ("queued", "running"):
            return result.waiting("commit_queued", "refresh")
        return result.waiting("recovery_incomplete", "refresh")
    # An unreconciled HEAD blocks the whole project. Never attribute another
    # revision's ordinary queue or failure to a proposal without a job ID.
    if session.scalar(
        select(ZoneCCommitRun.commit_run_id)
        .filter_by(project_id=pid, status="needs_reconcile")
        .limit(1)
    ):
        return result.waiting("commit_reconcile_required")
    return result


def _progress(session, pid, result, source, payload, build):
    from .usecases import active_job

    if result.effective:
        return result
    if result.state == "failed":
        return result.waiting("build_failed", "view_build")
    if result.state == "needs_reconcile":
        return result.waiting("recovery_incomplete", "view_build")
    if (
        build
        and build.release_id
        and session.scalar(
            select(Rollback.rollback_id)
            .filter_by(project_id=pid, previous=build.release_id, target=result.current_release)
            .limit(1)
        )
    ):
        return result.waiting("release_rolled_back", "view_release")
    if (
        build
        and build.stage == "published"
        and result.state == "succeeded"
        and build.release_id
        and result.current_release
        and build.release_id != result.current_release
    ):
        return result.waiting("release_superseded", "view_release")
    if result.state == "running":
        return result.waiting("build_running", "view_build")
    if result.state == "queued":
        return result.waiting("build_queued", "view_build")
    if result.state != "pending_dispatch":
        return result.waiting("recovery_incomplete", "refresh")
    if build is None:
        from .events import actionable

        if "commit_sha" in payload and payload["commit_sha"] != session.get(Project, pid).git_head:
            return result.waiting("event_superseded")
        if not result.current_release:
            return result.waiting("initial_full_build_required", "start_full_build")
        try:
            candidates = actionable(session, pid)
        except AppError:
            return result.waiting("recovery_incomplete", "refresh")
        if not any(row.job_id == source.job_id for row in candidates):
            return result.waiting("recovery_incomplete", "refresh")
        if active_job(session, pid):
            return result.waiting("build_queue_locked", "view_build")
        permissions = ["builds:manage"]
        if "base_commit_sha" in payload:
            permissions.extend(("distill:manage", "knowledge:assets"))
        try:
            actor = resolve_job_actor(
                session, user_id=source.user_id, job_id=source.job_id, project_id=pid
            )
            for permission in permissions:
                require_permission(actor, permission, project_id=pid)
        except AppError as exc:
            if exc.status_code in (401, 403):
                return result.waiting("build_permission_missing", "request_build_permission")
            raise
    return result.waiting("dispatch_pending", "refresh")


_ACTION_PERMISSION = {
    "start_full_build": "builds:manage",
    "view_build": "builds:manage",
    "view_release": "builds:manage",
    "reconcile_commit": "knowledge:assets",
    "review_commit": "distill:manage",
    "request_build_permission": "distill:manage",
    "refresh": "distill:manage",
}


def revision_delivery(session, pid, event_id, commit, *, b_version, affected, viewer=None):
    result = _delivery(session, pid, event_id, commit, b_version=b_version, affected=affected)
    permissions = get_project_effective_permissions(viewer, pid) if viewer else []
    if "admin:platform" not in permissions:
        result.available_actions = [
            action
            for action in result.available_actions
            if _ACTION_PERMISSION[action] in permissions
        ]
    return result


def _delivery(session, pid, event_id, commit, *, b_version, affected):
    current = session.scalar(
        select(Build)
        .join(CurrentRelease, CurrentRelease.release_id == Build.release_id)
        .where(CurrentRelease.project_id == pid, Build.project_id == pid)
    )
    result = RevisionDelivery(
        current_release=current.release_id if current else None,
        current_commit=current.c_commit if current else None,
    )
    event = session.get(BackgroundJob, event_id) if event_id else None
    if event_id and (not event or event.project_id != pid):
        return result.waiting("recovery_incomplete", "refresh")
    if not event or event.kind == "zone_c_commit":
        return _commit_progress(session, pid, result, event)
    if not commit or event.kind != "s07_build":
        return result.waiting("recovery_incomplete", "refresh")
    source = event
    build = None
    payload = json.loads(event.payload_json)
    merged = json.loads(event.result_json or "{}").get("merged_into")
    if "base_commit_sha" in payload:
        from .events import covered

        target = merged or json.loads(event.result_json or "{}").get("attempt_job_id")
        result.job_id = event_id
        result.state = event.state
        result.failure = event.error_code
        if (
            target
            and (build := session.get(Build, target))
            and build.project_id == pid
            and covered(payload, json.loads(build.manifest))
        ):
            attempt = session.get(BackgroundJob, target)
            if not attempt or attempt.project_id != pid or attempt.kind != "s07_build":
                return result.waiting("recovery_incomplete", "refresh")
            result.job_id = target
            result.state = attempt.state
            result.failure = attempt.error_code
            result.stage = build.stage
            result.build_commit = build.c_commit
            result.published_release = build.release_id
        result.effective = bool(
            current
            and event.state == "succeeded"
            and covered(payload, json.loads(current.manifest))
        )
        if target and result.job_id != target:
            return result.waiting("recovery_incomplete", "refresh")
        return _progress(session, pid, result, source, payload, build)
    # A coalesced build can include later revisions. Its retries use the actual Git head.
    target = merged or event_id
    built_commit = session.scalar(
        select(Build.c_commit).where(Build.project_id == pid, Build.job_id == target)
    )
    latest = session.execute(
        select(Build, BackgroundJob)
        .join(BackgroundJob)
        .where(
            Build.project_id == pid,
            BackgroundJob.project_id == pid,
            (Build.c_commit == (built_commit or commit)) | (Build.job_id == target),
        )
        .order_by(BackgroundJob.created_at.desc(), Build.job_id.desc())
        .limit(1)
    ).first()
    if latest:
        build, event = latest
        result.effective = bool(
            current
            and current.release_id
            and current.release_id == build.release_id
            and event.state == "succeeded"
            and build.c_commit == (built_commit or commit)
            and (not b_version or build.b_version == b_version)
            and not (set(affected) & active_blocks(session, json.loads(current.manifest)).keys())
        )
        result.stage = build.stage
        result.build_commit = build.c_commit
    result.job_id = event.job_id
    result.state = event.state
    result.failure = event.error_code if event.state == "failed" else None
    return _progress(session, pid, result, source, payload, build)
