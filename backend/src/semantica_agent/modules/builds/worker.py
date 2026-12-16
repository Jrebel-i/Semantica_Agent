"""Write isolated candidates outside transactions and publish once under the job lease."""

import json
from contextlib import contextmanager
from threading import Event, Thread
from uuid import uuid4

from sqlalchemy import Engine, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.documents.snapshots import current_snapshot_ref
from semantica_agent.modules.iam.usecases import _record_audit, _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import ClaimedJob, JobExecutionOutcome, renew_job_lease
from semantica_agent.modules.warehouse.publication import latest_success, lock_project

from .events import complete_covered
from .indexes import open_embedder, open_indexes
from .models import Build, CurrentRelease
from .policy import baseline, clear_repaired
from .usecases import check_scope, compile_manifest, current_id, digest, project_for


@contextmanager
def _heartbeat(engine: Engine, job: ClaimedJob, seconds: int):
    stop = Event()

    def renew():
        while not stop.wait(seconds / 3):
            try:
                if not renew_job_lease(
                    engine,
                    job.job_id,
                    lease_token=job.lease_token,
                    attempt=job.attempt,
                    lease_seconds=seconds,
                ):
                    return
            except SQLAlchemyError:
                # The next conditional write still requires a live lease.
                return

    thread = Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def _fence(session: Session, job: ClaimedJob, **values) -> None:
    now = _utc_now()
    result = session.execute(
        update(BackgroundJob)
        .where(
            BackgroundJob.job_id == job.job_id,
            BackgroundJob.project_id == job.project_id,
            BackgroundJob.state == "running",
            BackgroundJob.lease_token == job.lease_token,
            BackgroundJob.attempt == job.attempt,
            BackgroundJob.lease_until > now,
            BackgroundJob.input_version == job.input_version,
        )
        .values(updated_at=now, **values)
    )
    if result.rowcount != 1:
        raise AppError(status_code=409, code="BUILD_LEASE_LOST", message="构建租约已失效")


def _progress(engine: Engine, job: ClaimedJob, stage: str, reused: int = 0):
    with create_session_factory(engine).begin() as session:
        _fence(session, job)
        build = session.get(Build, job.job_id)
        build.stage = stage
        build.reused_chunks = reused
        build.graph_count = 0 if stage == "graph" else build.graph_total
        build.chunk_count = build.chunk_total if stage == "verify" else 0


def _publish(engine: Engine, job: ClaimedJob, version: str, inputs: dict, settings: Settings):
    pid = job.project_id
    with create_session_factory(engine).begin() as session:
        lock_project(session, pid)
        actor = resolve_job_actor(session, user_id=job.user_id, job_id=job.job_id)
        project = project_for(session, pid, actor, write=True)
        build = session.get(Build, job.job_id)
        if (
            build.project_id != pid
            or build.stage != "verify"
            or current_id(session, pid) != build.base_release
            or (project.git_head or "empty_tree") != build.c_commit
            or current_snapshot_ref(session, pid) != inputs["a_version"]
            or project.default_dialect != inputs["policy"]["dialect"]
        ):
            raise AppError(status_code=409, code="BUILD_BASE_CHANGED", message="构建基准已变更")
        if project.project_type == "warehouse":
            cfg = check_scope(session, settings, pid, inputs)
            latest = latest_success(session, pid)
            if (
                not latest
                or latest.batch_id != build.b_version
                or latest.snapshot_status != "imported"
                or cfg.max_deletions != inputs["policy"]["max_deletions"]
            ):
                raise AppError(
                    status_code=409, code="BUILD_SCOPE_CHANGED", message="数仓范围已变更"
                )
            from .join_guard import join_blocks

            if join_blocks(session, project, inputs):
                raise AppError(
                    status_code=409, code="JOIN_REPORT_INVALID", message="关联证明失效，请重新构建"
                )
        from .cutover import promoting

        switching = promoting(session, settings, build, actor)
        transition = _transition(session, project, build, job, actor)
        policy = inputs.get("a_policy", {})
        if (build.document_mode, build.online_recall) != (
            policy.get("mode", "bootstrap"),
            policy.get("online_recall", True),
        ):
            raise AppError(
                status_code=409, code="BUILD_INPUT_CHANGED", message="文档治理策略已变化"
            )
        from .cutover import lock_versions

        configs = [inputs["index_config"]]
        if switching:
            configs.append(baseline(session, pid, build.base_release)["index_config"])
        lock_versions(session, *configs)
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
        if inputs["index_config"]["backend"] == "postgresql" or "pg_shadow" in inputs:
            from .pg_store import publish

            publish(session, job, version, inputs)
        clear_repaired(session, build, inputs)
        session.merge(CurrentRelease(project_id=pid, release_id=version))
        session.flush()
        complete_covered(session, build)
        _record_audit(
            session,
            action="backend_promoted"
            if switching
            else ("zone_a_policy_published" if transition else "build_published"),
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
        raise AppError(status_code=409, code="BUILD_BASE_CHANGED", message="生效基准已变化")
    actor = resolve_job_actor(session, user_id=job.user_id, job_id=job.job_id)
    transition = _transition(session, project, build, job, actor)
    from .cutover import promoting

    switching = promoting(session, settings, build, actor)
    manifest, delta = compile_manifest(
        session,
        settings,
        engine,
        project,
        build.base_release,
        build.mode,
        transition,
        job.user_id,
        promote=switching,
    )
    if (
        (delta and delta["gate"] == "blocked")
        or digest(manifest) != job.input_version
        or delta != (json.loads(build.report_json) if build.report_json else None)
        or (settings.build_strict_isolation and json.loads(manifest)["quarantine"])
    ):
        raise AppError(status_code=409, code="BUILD_INPUT_CHANGED", message="构建输入已变更")
    return switching


def execute_build(engine: Engine, settings: Settings, job: ClaimedJob) -> JobExecutionOutcome:
    # A recovered attempt never shares a write namespace with its predecessor.
    version = uuid4().hex
    try:
        with _heartbeat(engine, job, settings.job_lease_seconds):
            with create_session_factory(engine)() as session:
                actor = resolve_job_actor(session, user_id=job.user_id, job_id=job.job_id)
                project = project_for(session, job.project_id, actor, write=True)
                build = session.get(Build, job.job_id)
                if (
                    not build
                    or build.project_id != project.project_id
                    or digest(build.manifest) != job.input_version
                ):
                    raise ValueError("Invalid build input")
                switching = _check_inputs(session, settings, engine, project, job)
                inputs = json.loads(build.manifest)
                previous = (
                    baseline(session, job.project_id, build.base_release)
                    if build.mode == "incremental"
                    else None
                )
            if switching:
                from .cutover import verify_pair

                verify_pair(engine, settings, project, job.user_id, build.base_release)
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
            if "pg_shadow" in inputs:
                _execute_pg(
                    engine, settings, job, version, project, inputs, previous, build.base_release
                )
                return JobExecutionOutcome(status="succeeded", result={"release_id": version})
            with create_session_factory(engine)() as session:
                project = project_for(session, job.project_id, actor, write=True)
                switching = _check_inputs(session, settings, engine, project, job)
            _publish(engine, job, version, inputs, settings)
        return JobExecutionOutcome(status="succeeded", result={"release_id": version})
    except AppError as exc:
        return JobExecutionOutcome(status="failed", error_code=exc.code)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, SQLAlchemyError):
        return JobExecutionOutcome(status="failed", error_code="BUILD_VERIFICATION_FAILED")


def _execute_pg(engine, settings, job, version, project, inputs, previous, base_release):
    from .pg_store import verify_candidate, verify_release, write_candidate

    if not settings.builder_database_url:
        raise AppError(status_code=503, code="BUILD_ROLE_UNAVAILABLE", message="未配置构建身份")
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
        embed = open_embedder(
            settings, engine, project, inputs.get("pg_shadow", inputs["index_config"])
        )
        _progress(engine, job, "vectors")
        reused = write_candidate(builder, job, version, inputs, embed)
        _progress(engine, job, "verify", reused)
        verify_candidate(builder, job, version, inputs)
        with create_session_factory(engine)() as session:
            actor = resolve_job_actor(session, user_id=job.user_id, job_id=job.job_id)
            live = project_for(session, job.project_id, actor, write=True)
            _check_inputs(session, settings, engine, live, job)
        _publish(builder, job, version, inputs, settings)
    finally:
        builder.dispose()
