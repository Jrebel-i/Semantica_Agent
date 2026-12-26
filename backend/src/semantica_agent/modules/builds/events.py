"""Consume S05, S06 and S11 outbox rows only when covered by verified inputs."""

import json

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.approved_evidence import approvals
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.semantics.models import ZoneCCommitRun
from semantica_agent.modules.warehouse.models import DtbPullBatch

from .models import Build, CurrentRelease
from .schemas import BuildInput


def _has_revision(record):
    # Python would otherwise match true and 1.0 with revision 1.
    return isinstance(record, dict) and type(record.get("revision")) is int


def _owned(session: Session, row: BackgroundJob, approved=None) -> bool:
    try:
        data = json.loads(row.payload_json)
    except ValueError:
        return False
    if not isinstance(data, dict) or data.get("project_id") != row.project_id:
        return False
    if "base_commit_sha" in data:
        if approved is None:
            approved = approvals(session, row.project_id)
        return any(matches_approval(row, data, a) for a in approved)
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
    if not isinstance(data.get("commit_sha"), str) or not _has_revision(data):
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
        and run.evidence_sha256 == data.get("evidence_sha256")
        and run.committed_by_user_id == row.user_id
    )


def matches_approval(row, data, a):
    return (
        row.job_id == a["build_job_id"]
        and row.user_id == a["user_id"]
        and _has_revision(data)
        and _has_revision(a)
        and data
        == dict(
            project_id=row.project_id,
            proposal_id=a["proposal_id"],
            revision=a["revision"],
            base_commit_sha=a["base_c_commit"],
            evidence_sha256=a["evidence_sha256"],
            manifest_sha256=a["manifest_sha256"],
        )
    )


def covered(data, inputs):
    if "base_commit_sha" in data:
        record = inputs.get("evidence_coverage", {}).get(data["proposal_id"])
        keys = ("revision", "base_commit_sha", "evidence_sha256", "manifest_sha256")
    elif "batch_id" in data:
        return (
            data["batch_id"] == inputs["b_version"]
            and data["manifest_sha256"] == inputs["manifest_sha256"]
            and data["scope_hash"] == inputs["scope_hash"]
        )
    else:
        if data["commit_sha"] != inputs["c_commit"]:
            return False
        record = inputs.get("commit_review")
        keys = ("proposal_id", "revision", "manifest_sha256", "evidence_sha256")
    return _has_revision(data) and _has_revision(record) and record == {k: data[k] for k in keys}


def check_approvals(session, pid, inputs):
    if "evidence_approvals" not in inputs:
        return
    live = approvals(session, pid)
    frozen = inputs["evidence_approvals"]
    if live != frozen or not all(map(_has_revision, frozen)):
        raise AppError.conflict("BUILD_INPUT_CHANGED", "获批证据已变更")
    active = {item["proposal_id"] for item in inputs["evidence_manifest"]}
    for a in live:
        if a["proposal_id"] not in active:
            continue
        row = session.get(BackgroundJob, a["build_job_id"])
        if (
            not row
            or row.project_id != pid
            or row.kind != "s07_build"
            or not matches_approval(row, json.loads(row.payload_json), a)
        ):
            raise AppError.conflict("BUILD_INPUT_INVALID", "证据事件与审批不符")
        if row.state != "succeeded":
            actor = resolve_job_actor(
                session, user_id=row.user_id, job_id=row.job_id, project_id=pid
            )
            for permission in ("distill:manage", "knowledge:assets", "builds:manage"):
                require_permission(actor, permission, project_id=pid)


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
    approved = approvals(session, pid)
    return [row for row in rows if _owned(session, row, approved)]


def actionable(session, pid):
    """Keep superseded events auditable without rebuilding their replacements every tick."""
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.warehouse.publication import latest_success

    from .policy import baseline
    from .usecases import current_id

    events = pending(session, pid)
    if not events:
        return []
    head = session.get(Project, pid).git_head
    batch = latest_success(session, pid)
    current = baseline(session, pid, current_id(session, pid))
    known = {a["build_job_id"] for a in current.get("evidence_approvals", [])}
    result = []
    for event in events:
        data = json.loads(event.payload_json)
        if "batch_id" in data and (not batch or batch.batch_id != data["batch_id"]):
            continue
        if "commit_sha" in data and data["commit_sha"] != head:
            continue
        if event.job_id in known and not covered(data, current):
            continue
        result.append(event)
    return result


def bind(
    session: Session,
    pid: str,
    ids: list[str],
    actor,
    existing: Build | None,
    fingerprint: str,
    inputs: dict,
):
    """Under the project lock, bind exactly the set observed before compilation."""
    events = actionable(session, pid)
    if not events or ids != [e.job_id for e in events] or actor.user.user_id != events[0].user_id:
        raise AppError.conflict("BUILD_INPUT_CHANGED", "待构建来源已变化")
    covered_events = [e for e in events if covered(json.loads(e.payload_json), inputs)]
    if not covered_events:
        raise AppError.conflict("BUILD_INPUT_CHANGED", "当前清单未覆盖待构建来源")
    if existing:
        complete_covered(session, existing)
        return None
    leader = covered_events[0]
    # The evidence outbox survives a failed or fenced attempt. Only the switch consumes it.
    if "base_commit_sha" in json.loads(leader.payload_json):
        return None
    leader.input_version = fingerprint
    leader.updated_at = _utc_now()
    return leader


def complete_covered(session: Session, build: Build):
    """Under publication lock, acknowledge pre-baseline events already included in the release."""
    inputs = json.loads(build.manifest)
    for event in pending(session, build.project_id):
        data = json.loads(event.payload_json)
        if covered(data, inputs):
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
            build = session.get(Build, target)
            if (
                job.state == "succeeded"
                and build
                and build.project_id == row.project_id
                and build.stage == "published"
                and _owned(session, row)
                and covered(json.loads(row.payload_json), json.loads(build.manifest))
            ):
                row.state = "succeeded"
            else:
                row.state = "pending_dispatch"
                row.result_json = None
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
        trigger = None
        try:
            with factory() as session:
                if active_job(session, pid):
                    continue
                events = actionable(session, pid)
                if not events:
                    continue
                trigger = events[0]
                actor = resolve_job_actor(
                    session, user_id=trigger.user_id, job_id=trigger.job_id, project_id=pid
                )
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
            if (
                trigger is None
                or exc.status_code in (401, 403)
                or "base_commit_sha" in json.loads(trigger.payload_json)
                or exc.code
                in {
                    "BUILD_QUEUE_LOCKED",
                    "BUILD_INPUT_CHANGED",
                    "BUILD_BASE_CHANGED",
                    "BUILD_INPUT_INVALID",
                    "SNAPSHOT_STALE",
                    "SNAPSHOT_NOT_DELIVERED",
                    "FULL_BUILD_REQUIRED",
                }
            ):
                continue
            with factory.begin() as session:
                failed = session.scalar(
                    _pending().where(BackgroundJob.job_id == trigger.job_id).with_for_update()
                )
                if failed:
                    failed.state = "failed"
                    failed.error_code = exc.code
                    failed.updated_at = _utc_now()
