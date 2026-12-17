"""Read-only S07 progress for a single S11 revision. Never expose build payloads."""

import json

from pydantic import BaseModel
from sqlalchemy import select

from semantica_agent.modules.jobs.models import BackgroundJob

from .models import Build, CurrentRelease, RuntimeDisable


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


def revision_delivery(session, pid, event_id, commit, *, b_version, affected):
    current = session.scalar(
        select(Build)
        .join(CurrentRelease, CurrentRelease.release_id == Build.release_id)
        .where(CurrentRelease.project_id == pid, Build.project_id == pid)
    )
    result = RevisionDelivery(
        current_release=current.release_id if current else None,
        current_commit=current.c_commit if current else None,
    )
    if not event_id or not commit:
        return result
    event = session.get(BackgroundJob, event_id)
    if not event or event.project_id != pid or event.kind != "s07_build":
        return result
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
        return result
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
            and not session.scalar(
                select(RuntimeDisable.ref)
                .where(RuntimeDisable.project_id == pid, RuntimeDisable.ref.in_(affected))
                .limit(1)
            )
        )
        result.stage = build.stage
        result.build_commit = build.c_commit
    result.job_id = event.job_id
    result.state = event.state
    result.failure = event.error_code if event.state == "failed" else None
    return result
