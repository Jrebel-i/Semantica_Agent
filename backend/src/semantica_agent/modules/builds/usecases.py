"""Project builds pin the exact verified inputs before competing for the project slot."""

import json
from math import ceil

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.policy import (
    assess,
    baseline,
    digest,
    record_disables,
    report_for,
)
from semantica_agent.modules.builds.schemas import BuildInput, BuildItem, BuildPage
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData, _format_utc, _record_audit, _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullConfig
from semantica_agent.modules.warehouse.publication import lock_project


def project_for(session: Session, pid: str, actor: SessionData, *, write=False) -> Project:
    require_permission(actor, "builds:manage", project_id=pid)
    project = session.get(Project, pid)
    if not project:
        raise AppError(status_code=404, code="PROJECT_NOT_FOUND", message="项目不存在")
    if write and project.status != "active":
        raise AppError(status_code=409, code="PROJECT_INACTIVE", message="项目未启用，无法构建")
    return project


def check_scope(session: Session, settings: Settings, pid: str, inputs: dict) -> DtbPullConfig:
    from semantica_agent.modules.warehouse.usecases import _scope

    cfg = session.get(DtbPullConfig, pid)
    if (
        not cfg
        or cfg.baseline_pending
        or cfg.scope_hash != inputs["scope_hash"]
        or cfg.approved_scope_hash != cfg.scope_hash
        or _scope(cfg, settings) != (inputs["scope"], True)
    ):
        raise AppError(status_code=409, code="BUILD_SCOPE_CHANGED", message="数仓授权范围已变更")
    return cfg


def current_id(session: Session, pid: str) -> str | None:
    return session.scalar(select(CurrentRelease.release_id).where(CurrentRelease.project_id == pid))


def active_job(session: Session, pid: str) -> str | None:
    return session.scalar(
        select(Build.job_id)
        .join(BackgroundJob)
        .where(Build.project_id == pid, BackgroundJob.state.not_in(["succeeded", "failed"]))
    )


def _item(build: Build, job: BackgroundJob) -> BuildItem:
    failed = job.state == "failed" or build.stage == "missing_index"
    return BuildItem(
        storage_backend=build.storage_backend,
        document_mode=build.document_mode,
        online_recall=build.online_recall,
        integrity="failed" if failed else "verified" if build.stage == "published" else "pending",
        job_id=build.job_id,
        mode=build.mode,
        reused_chunks=build.reused_chunks,
        trigger_reason=build.trigger_reason,
        status=job.state,
        stage="failed" if job.state == "failed" else build.stage,
        created_at=_format_utc(job.created_at),
        graph_count=build.graph_count,
        graph_total=build.graph_total,
        chunk_count=build.chunk_count,
        chunk_total=build.chunk_total,
        a_version=build.a_version,
        b_version=build.b_version,
        c_commit=build.c_commit,
        release_id=build.release_id,
        failure=job.error_code if job.state == "failed" else None,
    )


def _history(pid: str):
    return select(Build, BackgroundJob).join(BackgroundJob).where(Build.project_id == pid)


def list_builds(
    engine: Engine,
    pid: str,
    actor: SessionData,
    page: int,
    size: int,
    *,
    job_id: str | None = None,
    risk: str | None = None,
    cursor: int = 0,
) -> BuildPage:
    with create_session_factory(engine)() as session:
        project_for(session, pid, actor)
        current = session.execute(
            _history(pid).join(
                CurrentRelease,
                (CurrentRelease.project_id == pid)
                & (Build.release_id == CurrentRelease.release_id),
            )
        ).one_or_none()
        total = (
            session.scalar(select(func.count()).select_from(Build).where(Build.project_id == pid))
            or 0
        )
        rows = session.execute(
            _history(pid)
            .order_by(BackgroundJob.created_at.desc(), Build.job_id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
        query = _history(pid)
        if job_id:
            query = query.where(Build.job_id == job_id)
        target = session.execute(
            query.order_by(BackgroundJob.created_at.desc(), Build.job_id.desc()).limit(1)
        ).first()
        if job_id and not target:
            raise AppError(status_code=404, code="BUILD_NOT_FOUND", message="未找到指定构建")
        return BuildPage(
            report=report_for(target, current_id(session, pid), risk, cursor),
            items=[_item(*row) for row in rows],
            page=page,
            page_size=size,
            total=total,
            total_pages=ceil(total / size),
            active_job_id=active_job(session, pid),
            current=_item(*current) if current else None,
        )


def _available(session: Session, pid: str) -> None:
    if job_id := active_job(session, pid):
        raise AppError(
            status_code=409,
            code="BUILD_QUEUE_LOCKED",
            message="已有构建作业",
            data={"job_id": job_id},
        )


def compile_manifest(
    session: Session,
    settings: Settings,
    engine: Engine,
    project: Project,
    base: str | None,
    mode: str,
    change=None,
    actor_id=None,
    *,
    promote=False,
) -> tuple[str, dict | None]:
    from .indexes import index_config, pg_config
    from .sources import compile_sources

    try:
        previous = baseline(session, project.project_id, base) if base else None
        inputs = compile_sources(session, settings, project, allow_stale=bool(previous))
        using_pg = previous and previous["index_config"]["backend"] == "postgresql"
        inputs["index_config"] = (
            pg_config(settings, engine, project)
            if using_pg
            else index_config(settings, engine, project)
        )
        inputs["project_id"] = project.project_id
        if (
            not using_pg
            and project.storage_backend == "legacy"
            and project.project_id in settings.pg_shadow_project_ids
        ):
            inputs["pg_shadow"] = pg_config(settings, engine, project)
        if inputs["index_config"]["backend"] == "postgresql" or "pg_shadow" in inputs:
            inputs["a_policy"] = {"mode": "bootstrap", "online_recall": True}
            inputs["dictionary"] = sorted(
                {
                    term.strip()
                    for node in inputs["graph"]
                    if node["kind"] == "concept"
                    for term in [
                        node["name"],
                        *node["payload"].get("ai_context", {}).get("synonyms", []),
                    ]
                    if isinstance(term, str) and term.strip()
                }
            )
        from .document_policy import apply_policy, check_coverage

        apply_policy(inputs, previous, change, actor_id)
        delta = assess(session, project, previous, inputs, mode, settings.build_strict_isolation)
        if promote:
            # Only the index adapter may change. No document policy or source
            # edits can ride along with a cutover.
            if inputs != previous or not inputs.get("pg_shadow") or mode != "full" or change:
                raise ValueError("Shadow no longer matches")
            inputs["index_config"] = inputs.pop("pg_shadow")
        if change and not change.online_recall:
            check_coverage(previous, inputs)
        return json.dumps(
            inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ), delta
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise AppError(
            status_code=409,
            code="BUILD_INPUT_INVALID",
            message="无法核验构建来源或索引配置，请检查快照与平台设置",
        ) from exc


def _missing_history(engine, settings, project, version, inputs, user_id):
    from .indexes import MissingIndex, verify_published

    try:
        verify_published(engine, settings, project, user_id, version, inputs)
    except MissingIndex:
        return True
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise AppError(
            status_code=409, code="RELEASE_UNAVAILABLE", message="无法核验历史发布"
        ) from exc
    return False


def submit_build(
    engine: Engine,
    settings: Settings,
    pid: str,
    actor: SessionData,
    payload: BuildInput,
    request_id: str,
    *,
    event_ids: list[str] | None = None,
    change=None,
) -> BuildItem:
    factory = create_session_factory(engine)
    with factory() as session:
        project = project_for(session, pid, actor, write=True)
        _available(session, pid)
        base = current_id(session, pid)
        promotion = payload.promote_shadow_release
        if promotion:
            from .cutover import check

            check(settings, pid, actor, base, promotion)
        if payload.mode == "incremental" and not base:
            raise AppError(
                status_code=409, code="FULL_BUILD_REQUIRED", message="首次请执行全量构建"
            )
        if change:
            from .document_policy import authorize, validate

            authorize(actor, pid)
            validate(session, project, change)
        manifest, delta = compile_manifest(
            session,
            settings,
            engine,
            project,
            base,
            payload.mode,
            change,
            actor.user.user_id,
            promote=bool(promotion),
        )
        fingerprint = digest(manifest)
        prior = (
            session.scalar(
                select(Build.release_id).where(
                    Build.project_id == pid, Build.published_digest == fingerprint
                )
            )
            if base and payload.mode == "full"
            else None
        )
    if promotion:
        from .cutover import verify_pair

        verify_pair(engine, settings, project, actor.user.user_id, promotion)
    inputs = json.loads(manifest)
    rebuild = (
        prior
        and prior != base
        and _missing_history(engine, settings, project, prior, inputs, actor.user.user_id)
    )
    with factory.begin() as session:
        lock_project(session, pid)
        live = project_for(session, pid, actor, write=True)
        if change:
            from semantica_agent.modules.iam.usecases import resolve_job_actor

            authorize(
                resolve_job_actor(session, user_id=actor.user.user_id, job_id=request_id), pid
            )
            validate(session, live, change)
        if promotion:
            from semantica_agent.modules.iam.usecases import resolve_job_actor

            check(
                settings,
                pid,
                resolve_job_actor(session, user_id=actor.user.user_id, job_id=request_id),
                current_id(session, pid),
                promotion,
            )
        if "pg_shadow" in inputs:
            from semantica_agent.modules.projects.pg_scope import register

            register(session, live)
        _available(session, pid)
        existing = session.execute(
            _history(pid).where(Build.published_digest == fingerprint)
        ).one_or_none()
        if current_id(session, pid) != base:
            raise AppError(
                status_code=409, code="BUILD_BASE_CHANGED", message="生效版本已变更，请重试"
            )
        now = _utc_now()
        blocked = (delta and delta["gate"] == "blocked") or (
            settings.build_strict_isolation and inputs["quarantine"]
        )
        if blocked:
            existing = None
        if existing and rebuild and existing[0].release_id == prior:
            # Preserve history and never overwrite either store of a previous version.
            existing[0].stage = "missing_index"
            existing[0].published_digest = None
            existing = None
        if existing and existing[0].release_id != base:
            raise AppError(
                status_code=409,
                code="RELEASE_ALREADY_BUILT",
                message=f"来源已有完整版本，请对比并回滚至 {existing[0].release_id}",
            )
        if event_ids:
            from .events import bind

            job = bind(
                session, pid, event_ids, actor, existing[0] if existing else None, fingerprint
            )
        if existing:
            return _item(*existing)
        if not event_ids:
            job = submit_job_in_session(
                session,
                SubmitJobInput(
                    project_id=pid,
                    kind="s07_build",
                    dedupe_key=f"{payload.mode}:{fingerprint}",
                    input_version=fingerprint,
                ),
                user_id=actor.user.user_id,
                now=now,
            )
        build = Build(
            document_mode=inputs.get("a_policy", {}).get("mode", "bootstrap"),
            online_recall=inputs.get("a_policy", {}).get("online_recall", True),
            storage_backend="postgresql"
            if inputs["index_config"]["backend"] == "postgresql"
            else "legacy",
            job_id=job.job_id,
            project_id=pid,
            trigger_reason=payload.trigger_reason,
            base_release=base,
            mode=payload.mode,
            reused_chunks=0,
            report_json=json.dumps(delta, ensure_ascii=False, sort_keys=True) if delta else None,
            a_version=inputs["a_version"],
            b_version=inputs["b_version"],
            c_commit=inputs["c_commit"],
            manifest=manifest,
            stage="queued",
            graph_total=len(inputs["graph"]),
            chunk_total=len(inputs["chunks"]),
            graph_count=0,
            chunk_count=0,
        )
        session.add(build)
        session.flush()
        if delta:
            record_disables(session, build, delta)
        if blocked:
            row = session.get(BackgroundJob, job.job_id)
            row.state = "failed"
            row.error_code = "BUILD_POLICY_BLOCKED"
            build.stage = "failed"
            session.flush()
        _record_audit(
            session,
            action="zone_a_policy_requested" if change else "build_submitted",
            outcome="success",
            request_id=request_id,
            now=now,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"job={job.job_id}",
        )
        return _item(build, session.get(BackgroundJob, job.job_id))
