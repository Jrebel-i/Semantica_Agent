"""Adapters for outbox records created by business use cases."""

from pydantic import ValidationError
from sqlalchemy import Engine

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PLATFORM_LLM_SK,
    resolve_credential_secret,
)
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.documents.migrator import (
    DualModelMigrationClient,
    HttpPlatformDualModelClient,
)
from semantica_agent.modules.documents.models import ZoneAMigrationTask
from semantica_agent.modules.documents.usecases import (
    ZoneAMigrationTaskItem,
    execute_zone_a_migration_task,
)
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import ClaimedJob, JobExecutionOutcome, _safe_json_loads
from semantica_agent.modules.operations.models import PlatformModelConfig
from semantica_agent.modules.semantics.usecases import (
    CommitApprovedRevisionInput,
    commit_approved_revision,
)


def ready(engine: Engine, row: BackgroundJob, settings: Settings | None) -> bool:
    """Leave unbound or unconfigured jobs pending without consuming a lease."""
    if settings is None:
        return False
    payload = _safe_json_loads(row.payload_json) or {}
    with create_session_factory(engine)() as session:
        if row.kind == "synthesis":
            from semantica_agent.modules.distillation import synthesis_worker

            return synthesis_worker.ready(session, row, payload)
        if row.kind == "distillation.regenerate":
            from semantica_agent.modules.distillation import regeneration

            return regeneration.ready(session, row, payload)
        if row.kind == "evaluation.case":
            from semantica_agent.modules.evaluation.run_worker import ready as eval_ready

            return eval_ready(session, row, payload)
        if row.kind == "query.execute":
            from semantica_agent.modules.query.execution import Execution

            source = session.get(Execution, payload.get("query_exec_id", ""))
            return bool(
                source
                and source.job_id == row.job_id
                and source.project_id == row.project_id
                and source.user_id == row.user_id
            )
        if row.kind == "feedback.draft":
            from semantica_agent.modules.distillation.feedback import Feedback

            source = session.get(Feedback, payload.get("item_id", ""))
            return bool(
                source and source.job_id == row.job_id and source.project_id == row.project_id
            )
        if row.kind == "s07_build":
            from semantica_agent.modules.builds.models import Build

            build = session.get(Build, row.job_id)
            return bool(build and build.project_id == row.project_id and not build.release_id)
        if row.kind == "zone_c_commit":
            proposal_id = payload.get("proposal_id")
            if not isinstance(proposal_id, str) or type(payload.get("revision")) is not int:
                return False
            proposal = session.get(DistillationProposal, proposal_id)
            return (
                proposal is not None
                and proposal.project_id == row.project_id
                and proposal.commit_job_id == row.job_id
                and proposal.approved_by_user_id == row.user_id
                and proposal.approved_revision == payload.get("revision")
                and proposal.status == "approved"
            )
        task_id = payload.get("task_id")
        if not isinstance(task_id, str):
            return False
        task = session.get(ZoneAMigrationTask, task_id)
        if not task or task.job_id != row.job_id or task.project_id != row.project_id:
            return False
        if task.status in {"synced", "verify_warning", "failed"} or task.stage in {
            "staged_candidate",
            "stale_ignored",
        }:
            return True
        config = session.get(PlatformModelConfig, "default")
        if not config or not config.base_url.strip():
            return False
    try:
        resolve_credential_secret(
            engine,
            settings,
            owner_type="platform",
            owner_id="platform",
            purpose=PURPOSE_PLATFORM_LLM_SK,
        )
    except AppError:
        return False
    return True


def _migration_outcome(task: ZoneAMigrationTask | ZoneAMigrationTaskItem) -> JobExecutionOutcome:
    if task.status not in {"synced", "verify_warning"} and task.stage not in {
        "staged_candidate",
        "stale_ignored",
    }:
        return JobExecutionOutcome(
            status="failed", error_code=task.error_code or "MIGRATION_FAILED"
        )
    return JobExecutionOutcome(
        status="succeeded",
        result={"task_id": task.task_id, "status": task.status},
    )


def execute(
    engine: Engine,
    settings: Settings,
    job: ClaimedJob,
    migration_client: DualModelMigrationClient | None,
) -> JobExecutionOutcome:
    """Use current grants and authoritative business records, never caller-provided identities."""
    if job.kind == "synthesis":
        from semantica_agent.modules.distillation import synthesis_worker

        return synthesis_worker.execute(engine, settings, job)
    if job.kind == "distillation.regenerate":
        from semantica_agent.modules.distillation import regeneration

        return regeneration.execute(engine, settings, job)
    if job.kind == "evaluation.case":
        from semantica_agent.modules.evaluation.run_worker import execute as eval_execute

        return eval_execute(engine, settings, job)
    if job.kind == "query.execute":
        from semantica_agent.modules.query.worker import execute as execute_query

        return execute_query(engine, settings, job)
    if job.kind == "feedback.draft":
        from semantica_agent.modules.distillation.feedback_worker import execute_feedback

        return execute_feedback(engine, settings, job)
    if job.kind == "s07_build":
        from semantica_agent.modules.builds.worker import execute_build

        return execute_build(engine, settings, job)
    try:
        with create_session_factory(engine)() as session:
            actor = resolve_job_actor(
                session, user_id=job.user_id, job_id=job.job_id, project_id=job.project_id
            )
            if job.kind == "zone_a.migrate":
                task = session.get(ZoneAMigrationTask, job.payload["task_id"])
                if not task or task.job_id != job.job_id or task.project_id != job.project_id:
                    return JobExecutionOutcome(status="failed", error_code="MIGRATION_JOB_STALE")
                if task.status in {"synced", "verify_warning", "failed"} or task.stage in {
                    "staged_candidate",
                    "stale_ignored",
                }:
                    return _migration_outcome(task)
        if job.kind == "zone_a.migrate":
            result = execute_zone_a_migration_task(
                engine,
                settings,
                migration_client
                or HttpPlatformDualModelClient(
                    timeout_seconds=settings.zone_a_migration_timeout_seconds
                ),
                job.project_id,
                job.payload["task_id"],
                actor=actor,
                request_id=job.job_id,
            )
            return _migration_outcome(result)
        try:
            revision = CommitApprovedRevisionInput(
                proposal_id=job.payload["proposal_id"],
                revision=job.payload["revision"],
                expected_manifest_sha256=job.payload["manifest_sha256"],
            )
        except (KeyError, ValidationError):
            return JobExecutionOutcome(status="failed", error_code="VALIDATION_ERROR")
        commit = commit_approved_revision(
            engine,
            job.project_id,
            revision,
            actor=actor,
            request_id=job.job_id,
            zone_c_git_root=settings.resolved_zone_c_git_root,
        )
        return JobExecutionOutcome(
            status="succeeded",
            result={
                "commit_sha": commit.commit_sha,
                "build_job_id": commit.build_job_id,
            },
        )
    except AppError as exc:
        return JobExecutionOutcome(
            status="failed",
            error_code=exc.code,
            error_message="Business job execution failed",
            retryable=exc.status_code == 503,
        )
