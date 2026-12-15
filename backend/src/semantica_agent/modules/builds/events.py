"""Consume only S05/S06-owned outbox rows. Busy projects retain pending inputs."""

import json

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.semantics.models import ZoneCCommitRun
from semantica_agent.modules.warehouse.models import DtbPullBatch

from .models import Build, CurrentRelease
from .schemas import BuildInput


def _owned(session: Session, row: BackgroundJob) -> bool:
    try:
        data = json.loads(row.payload_json)
    except ValueError:
        return False
    if not isinstance(data, dict) or data.get("project_id") != row.project_id:
        return False
    if isinstance(data.get("batch_id"), str):
        batch = session.get(DtbPullBatch, data["batch_id"])
        return bool(
            batch
            and batch.project_id == row.project_id
            and batch.build_job_id == row.job_id
            and batch.status == "succeeded"
            and batch.snapshot_status == "imported"
            and batch.scope_hash == data.get("scope_hash")
            and batch.manifest_sha256 == data.get("manifest_sha256")
        )
    if not isinstance(data.get("commit_sha"), str):
        return False
    run = session.scalar(
        select(ZoneCCommitRun).where(
            ZoneCCommitRun.build_job_id == row.job_id,
            ZoneCCommitRun.project_id == row.project_id,
            ZoneCCommitRun.status == "committed",
        )
    )
    return bool(
        run
        and run.commit_sha == data["commit_sha"]
        and run.proposal_id == data.get("proposal_id")
        and run.revision == data.get("revision")
        and run.manifest_sha256 == data.get("manifest_sha256")
        and run.committed_by_user_id == row.user_id
    )


def _pending():
    return select(BackgroundJob).where(
        BackgroundJob.state == "pending_dispatch",
        BackgroundJob.kind == "s07_build",
        BackgroundJob.job_id.not_in(select(Build.job_id)),
        BackgroundJob.project_id.in_(select(CurrentRelease.project_id)),
    )


def pending(session: Session, pid: str) -> list[BackgroundJob]:
    rows = session.scalars(
        _pending()
        .where(BackgroundJob.project_id == pid)
        .order_by(BackgroundJob.created_at.desc(), BackgroundJob.job_id.desc())
    )
    return [row for row in rows if _owned(session, row)]


def bind(
    session: Session, pid: str, ids: list[str], actor, existing: Build | None, fingerprint: str
):
    """Under the project lock, bind exactly the set observed before compilation."""
    events = pending(session, pid)
    if ids != [e.job_id for e in events] or actor.user.user_id != events[0].user_id:
        raise AppError(status_code=409, code="BUILD_INPUT_CHANGED", message="待构建来源已变化")
    leader = events[0]
    target = existing.job_id if existing else leader.job_id
    for event in events:
        if event.job_id == target:
            event.input_version = fingerprint
        else:
            event.state = "succeeded" if existing else "queued"
            event.result_json = json.dumps({"merged_into": target})
        event.updated_at = _utc_now()
    return leader


def complete_covered(session: Session, build: Build):
    """Under publication lock, acknowledge pre-baseline events already included in the release."""
    submitted = session.get(BackgroundJob, build.job_id)
    for event in pending(session, build.project_id):
        data = json.loads(event.payload_json)
        if (
            event.created_at <= submitted.created_at
            or data.get("batch_id") == build.b_version
            and build.b_version
            or data.get("commit_sha") == build.c_commit
        ):
            event.state = "succeeded"
            event.result_json = json.dumps({"merged_into": build.job_id})
            event.updated_at = _utc_now()


def _reconcile(session: Session):
    merged = session.scalars(
        select(BackgroundJob).where(
            BackgroundJob.state == "queued",
            BackgroundJob.kind == "s07_build",
            BackgroundJob.result_json.is_not(None),
            BackgroundJob.job_id.not_in(select(Build.job_id)),
        )
    )
    for row in merged:
        target = json.loads(row.result_json).get("merged_into")
        if not target:
            continue
        job = session.get(BackgroundJob, target)
        if job and job.project_id == row.project_id and job.state in ("failed", "succeeded"):
            row.state = job.state
            row.error_code = job.error_code
            row.updated_at = _utc_now()


def drain(engine: Engine, settings: Settings) -> None:
    """Each tick recompiles latest sources once per idle project, never on an old payload."""
    from .usecases import active_job, submit_build

    engine = engine.execution_options(zone_a_root=settings.resolved_zone_a_snapshot_root)
    factory = create_session_factory(engine)
    with factory.begin() as session:
        _reconcile(session)
        projects = list(
            session.scalars(_pending().with_only_columns(BackgroundJob.project_id).distinct())
        )
    for pid in projects:
        try:
            with factory() as session:
                if active_job(session, pid):
                    continue
                events = pending(session, pid)
                if not events:
                    continue
                trigger = events[0]
                actor = resolve_job_actor(session, user_id=trigger.user_id, job_id=trigger.job_id)
                require_permission(actor, "builds:manage", project_id=pid)
            submit_build(
                engine,
                settings,
                pid,
                actor,
                BuildInput(
                    mode="incremental", trigger_reason=f"来源更新 · 合并 {len(events)} 项请求"
                ),
                trigger.job_id,
                event_ids=[row.job_id for row in events],
            )
        except AppError as exc:
            if exc.code in {
                "BUILD_QUEUE_LOCKED",
                "BUILD_INPUT_CHANGED",
                "BUILD_BASE_CHANGED",
                "BUILD_INPUT_INVALID",
                "SNAPSHOT_STALE",
                "SNAPSHOT_NOT_DELIVERED",
                "FULL_BUILD_REQUIRED",
            }:
                continue
            with factory.begin() as session:
                failed = session.scalar(
                    _pending().where(BackgroundJob.job_id == trigger.job_id).with_for_update()
                )
                if failed:
                    failed.state = "failed"
                    failed.error_code = exc.code
                    failed.updated_at = _utc_now()
