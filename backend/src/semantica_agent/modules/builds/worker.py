"""Write isolated candidates outside transactions and publish once under the job lease."""

import json
import logging
from uuid import uuid4

from sqlalchemy import Engine, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, create_session_factory, database_session
from semantica_agent.modules.documents.snapshots import current_snapshot_ref
from semantica_agent.modules.iam.usecases import _record_audit, _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import (
    ClaimedJob,
    JobExecutionOutcome,
    job_heartbeat,
    live_attempt,
    lock_job,
)
from semantica_agent.modules.projects.pg_scope import (
    authorize_evolution_scope,
    authorize_grain_scope,
)
from semantica_agent.modules.warehouse.delivery import latest_delivered_batch
from semantica_agent.modules.warehouse.grain import active_grain_blocks
from semantica_agent.modules.warehouse.publication import drop_policy, lock_project

from .events import check_approvals, complete_covered, project_group
from .indexes import open_embedder, open_indexes
from .models import Build, CurrentRelease
from .policy import baseline, publication_blocked
from .usecases import check_scope, compile_manifest, current_id, digest, project_for


def _fence(session: Session, job: ClaimedJob, **values) -> None:
    _, now = lock_job(session, job.job_id, _utc_now)
    result = session.execute(
        update(BackgroundJob)
        .where(
            live_attempt(job.job_id, job.lease_token, job.attempt, now),
            BackgroundJob.project_id == job.project_id,
            BackgroundJob.input_version == job.input_version,
        )
        .values(updated_at=now, **values)
    )
    if result.rowcount != 1:
        raise AppError.conflict("BUILD_LEASE_LOST", "构建租约已失效")


def _progress(engine: Engine, job: ClaimedJob, stage: str, reused: int = 0):
    with create_session_factory(engine).begin() as session:
        build = session.get(Build, job.job_id, with_for_update=True, populate_existing=True)
        _fence(session, job)
        build.stage = stage
        build.reused_chunks = reused
        build.graph_count = 0 if stage == "graph" else build.graph_total
        build.chunk_count = build.chunk_total if stage == "verify" else 0


def _build_actor(session, job):
    return resolve_job_actor(
        session, user_id=job.user_id, job_id=job.job_id, project_id=job.project_id
    )


def _publish(engine: Engine, job: ClaimedJob, version: str, inputs: dict, settings: Settings):
    pid = job.project_id
    with create_session_factory(engine).begin() as session:
        lock_project(session, pid)
        actor = _build_actor(session, job)
        project = project_for(session, pid, actor, write=True)
        authorize_evolution_scope(
            session, project_id=pid, actor_user_id=job.user_id, action="build"
        )
        session.info["publishing_project"] = pid
        live = dict(inputs)
        project_group(session, pid, live)
        if live != inputs:
            raise AppError.conflict("BUILD_INPUT_CHANGED", "组审批已变更")
        build = session.get(Build, job.job_id, with_for_update=True, populate_existing=True)
        if (
            build.project_id != pid
            or build.stage != "verify"
            or current_id(session, pid) != build.base_release
            or (project.git_head or "empty_tree") != build.c_commit
            or inputs["c_commit"] != build.c_commit
            or current_snapshot_ref(session, pid) != inputs["a_version"]
            or project.default_dialect != inputs["policy"]["dialect"]
        ):
            raise AppError.conflict("BUILD_BASE_CHANGED", "构建基准已变更")
        if project.project_type == "warehouse" and inputs["b_version"]:
            cfg = check_scope(session, settings, pid, inputs)
            latest = latest_delivered_batch(session, pid)
            if (
                not latest
                or latest.batch_id != build.b_version
                or latest.snapshot_status != "imported"
                or any(inputs["policy"].get(k) != v for k, v in drop_policy(cfg).items())
            ):
                raise AppError.conflict("BUILD_SCOPE_CHANGED", "数仓范围已变更")
            if inputs.get("grain_proofs"):
                if active_grain_blocks(session, pid, inputs):
                    raise AppError.conflict("GRAIN_PROOF_INVALID", "粒度证明已失效，请重新构建")
            from .join_guard import join_blocks

            if join_blocks(
                session,
                project,
                inputs,
                actor_user_id=actor.user.user_id,
                permission="builds:manage",
            ):
                raise AppError.conflict("JOIN_REPORT_INVALID", "关联证明失效，请重新构建")
        check_approvals(session, pid, inputs)
        transition = _transition(session, project, build, job, actor)
        policy = inputs.get("a_policy", {})
        if (build.document_mode, build.online_recall) != (
            policy.get("mode", "bootstrap"),
            policy.get("online_recall", True),
        ):
            raise AppError.conflict("BUILD_INPUT_CHANGED", "文档治理策略已变化")
        from .indexes import lock_versions

        lock_versions(session, inputs["index_config"])
        _fence(
            session,
            job,
            state="succeeded",
            lease_token=None,
            lease_until=None,
            result_json=json.dumps({"release_id": version}),
            error_code=None,
            error_message=None,
        )
        if build.report_json:
            report = json.loads(build.report_json)
            report["disabled"] = {
                ref: r for ref, r in report["disabled"].items() if ref in inputs["quarantine"]
            }
            build.report_json = json.dumps(report, ensure_ascii=False, sort_keys=True)
        build.release_id = version
        build.published_digest = job.input_version
        build.stage = "published"
        session.flush()
        if inputs["index_config"]["backend"] == "postgresql":
            from .pg_store import publish

            publish(session, job, version, inputs)
        # Recovery proofs belong to this immutable release. Never delete historical fences.
        session.merge(CurrentRelease(project_id=pid, release_id=version))
        session.flush()
        if engine.dialect.name != "postgresql":
            from ..distillation.evolution.verification import refresh_project_alignment

            refresh_project_alignment(session, pid)
        complete_covered(session, build)
        _record_audit(
            session,
            action="zone_a_policy_published" if transition else "build_published",
            outcome="success",
            request_id=job.job_id,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            now=_utc_now(),
            project_id=pid,
            release_id=version,
        )


def _transition(session, project, build, job, actor):
    policy = json.loads(build.manifest).get("a_policy", {})
    if not policy.get("expected_release") or policy["expected_release"] != build.base_release:
        return None
    from .document_policy import PolicyChange, authorize, validate

    authorize(actor, project.project_id)
    if policy.pop("actor") != job.user_id:
        raise ValueError("Unexpected policy actor")
    change = PolicyChange.model_validate(policy)
    validate(session, project, change)
    return change


def _check_inputs(session, settings, engine, project, job):
    build = session.get(Build, job.job_id)
    if current_id(session, job.project_id) != build.base_release:
        raise AppError.conflict("BUILD_BASE_CHANGED", "生效基准已变化")
    actor = _build_actor(session, job)
    frozen = json.loads(build.manifest)
    if frozen.get("grain_proofs"):
        authorize_grain_scope(
            session,
            project_id=job.project_id,
            actor_user_id=actor.user.user_id,
            permission="builds:manage",
            write=False,
        )
        if active_grain_blocks(session, job.project_id, frozen):
            raise AppError.conflict("GRAIN_PROOF_INVALID", "构建期间粒度证明已失效")
    transition = _transition(session, project, build, job, actor)
    manifest, delta = compile_manifest(
        session,
        settings,
        engine,
        project,
        build.base_release,
        build.mode,
        transition,
        job.user_id,
    )
    candidate = json.loads(manifest)
    check_approvals(session, job.project_id, candidate)
    saved_report = json.loads(build.report_json) if build.report_json else None
    if isinstance(saved_report, dict):
        saved_report.pop("entries", None)
        saved_report.pop("next_cursor", None)
    if (
        publication_blocked(candidate, delta, settings.build_strict_isolation)
        or digest(manifest) != job.input_version
        or delta != saved_report
    ):
        raise AppError.conflict("BUILD_INPUT_CHANGED", "构建输入已变更")


def execute_build(engine: Engine, settings: Settings, job: ClaimedJob) -> JobExecutionOutcome:
    # A recovered attempt never shares a write namespace with its predecessor.
    version = uuid4().hex
    try:
        with job_heartbeat(engine, job, settings.job_lease_seconds):
            with database_session(engine) as session:
                actor = _build_actor(session, job)
                project = project_for(session, job.project_id, actor, write=True)
                build = session.get(Build, job.job_id)
                if (
                    not build
                    or build.project_id != project.project_id
                    or digest(build.manifest) != job.input_version
                ):
                    raise ValueError("Invalid build input")
                _check_inputs(session, settings, engine, project, job)
                inputs = json.loads(build.manifest)
                previous = (
                    baseline(session, job.project_id, build.base_release)
                    if build.mode == "incremental"
                    else None
                )
            if inputs["index_config"]["backend"] == "postgresql":
                _execute_pg(
                    engine, settings, job, version, project, inputs, previous, build.base_release
                )
                return JobExecutionOutcome(status="succeeded", result={"release_id": version})
            stores = open_indexes(settings, engine, project, inputs["index_config"])
            if previous:
                stores.verify(build.base_release, previous["graph"], previous["chunks"])
            _progress(engine, job, "graph")
            stores.write_graph(version, inputs["graph"])
            _progress(engine, job, "vectors")
            if previous:
                reused = stores.write_incremental(version, inputs["chunks"], build.base_release)
            else:
                stores.write_vectors(version, inputs["chunks"])
                reused = 0
            _progress(engine, job, "verify", reused)
            stores.verify(version, inputs["graph"], inputs["chunks"])
            with database_session(engine) as session:
                project = project_for(session, job.project_id, actor, write=True)
                _check_inputs(session, settings, engine, project, job)
            _publish(engine, job, version, inputs, settings)
        return JobExecutionOutcome(status="succeeded", result={"release_id": version})
    except AppError as exc:
        return JobExecutionOutcome(status="failed", error_code=exc.code)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, SQLAlchemyError):
        return JobExecutionOutcome(status="failed", error_code="BUILD_VERIFICATION_FAILED")


def _execute_pg(engine, settings, job, version, project, inputs, previous, base_release):
    from .pg_store import verify_candidate, verify_release, write_candidate

    if not settings.builder_database_url:
        raise AppError.unavailable("BUILD_ROLE_UNAVAILABLE", "未配置构建身份")
    if previous:
        verify_release(engine, job.user_id, job.project_id, base_release, previous)
    builder = create_db_engine(settings.builder_database_url)
    builder.update_execution_options(zone_a_root=settings.resolved_zone_a_snapshot_root)
    try:
        if (
            builder.url.host,
            builder.url.port,
            builder.url.database,
            builder.url.query.get("host"),
        ) != (
            engine.url.host,
            engine.url.port,
            engine.url.database,
            engine.url.query.get("host"),
        ) or builder.dialect.name != "postgresql":
            raise ValueError("Builder must target the application database")
        _progress(engine, job, "graph")
        embed = open_embedder(settings, engine, project, inputs["index_config"])
        _progress(engine, job, "vectors")
        reused = write_candidate(builder, job, version, inputs, embed)
        _progress(engine, job, "verify", reused)
        verify_candidate(builder, job, version, inputs)
        with database_session(engine) as session:
            actor = _build_actor(session, job)
            live = project_for(session, job.project_id, actor, write=True)
            _check_inputs(session, settings, engine, live, job)
        _publish(builder, job, version, inputs, settings)
        # Only the runtime role may write evolution records. Re-read current inputs
        # under the project lock once the builder has committed its pointer.
        try:
            from ..distillation.evolution.verification import refresh_project_alignment

            with create_session_factory(engine).begin() as session:
                lock_project(session, job.project_id)
                refresh_project_alignment(session, job.project_id)
        except Exception as exc:
            logging.getLogger(__name__).info(
                "Post-publish alignment skipped project=%s code=%s",
                job.project_id,
                type(exc).__name__,
            )
    finally:
        builder.dispose()
