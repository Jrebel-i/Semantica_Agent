"""Write isolated candidates outside transactions and publish once under the job lease."""

import json
import logging
from collections import Counter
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
from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope
from semantica_agent.modules.warehouse.delivery import latest_delivered_batch
from semantica_agent.modules.warehouse.publication import lock_project

from .delivery_identity import same_delivery
from .events import check_approvals, complete_covered, project_group
from .index_http import TransientIndexError
from .indexes import open_embedder, open_indexes
from .models import Build, CurrentRelease
from .policy import baseline, digest
from .usecases import check_scope, compile_manifest, current_id, project_for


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


def _publication_summary(inputs, version):
    zones = {node["id"]: node["zone"] for node in inputs["graph"]}
    graph = Counter(zones.values())
    chunks = Counter(zones[item["source"]] for item in inputs["chunks"])
    return json.dumps(
        {
            "release_id": version,
            "index_zones": [
                {"zone": zone, "graph_count": graph[zone], "chunk_count": chunks[zone]}
                for zone in sorted(graph.keys() | chunks.keys())
            ],
        }
    )


def _publish(
    engine: Engine, job: ClaimedJob, version: str, inputs: dict, settings: Settings, verified_batch
):
    pid = job.project_id
    summary = _publication_summary(inputs, version)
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
            check_scope(session, settings, pid, inputs)
            latest = latest_delivered_batch(session, pid)
            if (
                not latest
                or build.b_version != inputs["b_version"]
                or (latest.batch_id, latest.manifest_sha256) != verified_batch
                or latest.snapshot_status != "imported"
            ):
                raise AppError.conflict("BUILD_SCOPE_CHANGED", "数仓范围已变更")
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
            result_json=summary,
            error_code=None,
            error_message=None,
        )
        build.release_id = version
        build.published_digest = job.input_version
        build.stage = "published"
        session.flush()
        if inputs["index_config"]["backend"] == "postgresql":
            from .pg_store import publish

            publish(session, job, version, inputs)
        session.merge(CurrentRelease(project_id=pid, release_id=version))
        session.flush()
        complete_covered(session, build)
        if engine.dialect.name != "postgresql":
            from ..distillation.evolution.verification import refresh_project_alignment
            from ..distillation.feedback_receipts import snapshot_published_adoptions

            refresh_project_alignment(session, pid)
            snapshot_published_adoptions(session, project_id=pid, release_id=version)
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


def _check_inputs(session, settings, engine, project, job, *, previous=None):
    build = session.get(Build, job.job_id)
    if current_id(session, job.project_id) != build.base_release:
        raise AppError.conflict("BUILD_BASE_CHANGED", "生效基准已变化")
    actor = _build_actor(session, job)
    transition = _transition(session, project, build, job, actor)
    manifest = compile_manifest(
        session,
        settings,
        engine,
        project,
        build.base_release,
        build.mode,
        transition,
        job.user_id,
        previous=previous,
    )
    candidate = json.loads(manifest)
    check_approvals(session, job.project_id, candidate)
    if digest(manifest) != job.input_version and not same_delivery(
        json.loads(build.manifest), candidate
    ):
        raise AppError.conflict("BUILD_INPUT_CHANGED", "构建输入已变更")
    return candidate["b_version"], candidate["manifest_sha256"]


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
                previous = (
                    baseline(session, job.project_id, build.base_release)
                    if build.mode == "incremental"
                    else None
                )
                _check_inputs(session, settings, engine, project, job, previous=previous)
                inputs = json.loads(build.manifest)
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
                verified = _check_inputs(session, settings, engine, project, job)
            _publish(engine, job, version, inputs, settings, verified)
        return JobExecutionOutcome(status="succeeded", result={"release_id": version})
    except TransientIndexError:
        return JobExecutionOutcome(
            status="failed", error_code="BUILD_EMBEDDING_UNAVAILABLE", retryable=True
        )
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
            verified = _check_inputs(session, settings, engine, live, job)
        _publish(builder, job, version, inputs, settings, verified)
        # Only the runtime role may write evolution records. Re-read current inputs
        # under the project lock once the builder has committed its pointer.
        try:
            from ..distillation.evolution.verification import refresh_project_alignment
            from ..distillation.feedback_receipts import snapshot_published_adoptions

            with create_session_factory(engine).begin() as session:
                lock_project(session, job.project_id)
                refresh_project_alignment(session, job.project_id)
                snapshot_published_adoptions(session, project_id=job.project_id, release_id=version)
        except Exception as exc:
            logging.getLogger(__name__).info(
                "Post-publish synchronization skipped project=%s code=%s",
                job.project_id,
                type(exc).__name__,
            )
    finally:
        builder.dispose()
