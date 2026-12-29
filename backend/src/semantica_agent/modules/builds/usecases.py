"""Project builds pin the exact verified inputs before competing for the project slot."""

import json

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, defer

from semantica_agent.config import Settings
from semantica_agent.core.envelope import project_row
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory, read_snapshot
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.policy import assess, baseline, digest
from semantica_agent.modules.builds.schemas import BuildInput, BuildItem, BuildPage
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData, _format_utc, _record_audit, _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.delivery import latest_delivered_batch
from semantica_agent.modules.warehouse.models import DtbPullConfig
from semantica_agent.modules.warehouse.publication import lock_project


def project_for(session: Session, pid: str, actor: SessionData, *, write=False) -> Project:
    require_permission(actor, "builds:manage", project_id=pid)
    project = session.get(Project, pid)
    if not project:
        raise AppError.not_found("PROJECT_NOT_FOUND", "项目不存在")
    if write and project.status != "active":
        raise AppError.conflict("PROJECT_INACTIVE", "项目未启用，无法构建")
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
        raise AppError.conflict("BUILD_SCOPE_CHANGED", "数仓授权范围已变更")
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
    published = build.stage == "published" and job.state == "succeeded"
    result = json.loads(job.result_json or "{}") if published else {}
    return project_row(
        BuildItem,
        build,
        published_at=_format_utc(job.updated_at) if published else None,
        index_zones=result.get("index_zones")
        if result.get("release_id") == build.release_id
        else None,
        retry_pending=job.state == "pending_dispatch"
        and job.error_code == "BUILD_EMBEDDING_UNAVAILABLE",
        integrity="failed" if failed else "verified" if build.stage == "published" else "pending",
        status=job.state,
        stage="failed" if job.state == "failed" else build.stage,
        created_at=_format_utc(job.created_at),
        failure=job.error_code if job.state == "failed" else None,
    )


def _history(pid: str):
    return (
        select(Build, BackgroundJob)
        .join(BackgroundJob)
        .options(defer(BackgroundJob.payload_json))
        .where(Build.project_id == pid)
    )


def list_builds(engine: Engine, pid: str, actor: SessionData, page: int, size: int) -> BuildPage:
    with read_snapshot(engine) as session:
        project = project_for(session, pid, actor)
        batch = (
            latest_delivered_batch(session, pid) if project.project_type == "warehouse" else None
        )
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
        offset = (page - 1) * size
        query = _history(pid).order_by(BackgroundJob.created_at.desc(), Build.job_id.desc())
        rows = session.execute(query.offset(offset).limit(size)).all() if offset < total else []
        equivalent = False
        if current and batch and current[0].b_version != batch.batch_id:
            receipt = session.scalar(
                select(BackgroundJob.result_json).filter_by(
                    project_id=pid, job_id=batch.build_job_id, kind="s07_build", state="succeeded"
                )
            )
            equivalent = json.loads(receipt or "{}").get("equivalent_to") == current[0].job_id
        return BuildPage.page_of(
            latest_b_version=batch.batch_id if batch else None,
            b_index_equivalent=equivalent,
            latest_c_commit=project.git_head or "empty_tree",
            items=[_item(*row) for row in rows],
            page=page,
            page_size=size,
            total=total,
            active_job_id=active_job(session, pid),
            current=_item(*current) if current else None,
        )


def _available(session: Session, pid: str) -> None:
    if job_id := active_job(session, pid):
        raise AppError.conflict("BUILD_QUEUE_LOCKED", "已有构建作业", data={"job_id": job_id})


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
    previous=None,
) -> str:
    from .indexes import index_config
    from .sources import compile_sources

    try:
        if base and previous is None:
            previous = baseline(session, project.project_id, base)
        inputs = compile_sources(
            session,
            settings,
            project,
            allow_stale=bool(previous),
            include_document_chunks=(
                change.online_recall
                if change
                else (previous or {}).get("a_policy", {}).get("online_recall", True)
            ),
            actor_user_id=actor_id,
            grain_permission="builds:manage",
        )
        inputs["index_config"] = index_config(settings, engine, project)
        inputs["project_id"] = project.project_id
        if inputs["index_config"]["backend"] == "postgresql":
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
        assess(session, project, previous, inputs, mode)
        if change and not change.online_recall:
            check_coverage(previous, inputs)
        return json.dumps(
            inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise AppError.conflict(
            "BUILD_INPUT_INVALID", "无法核验构建来源或索引配置，请检查快照与平台设置"
        ) from exc


def _missing_history(engine, settings, project, version, inputs, user_id):
    from .indexes import MissingIndex, verify_published

    try:
        verify_published(engine, settings, project, user_id, version, inputs)
    except MissingIndex:
        return True
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise AppError.conflict("RELEASE_UNAVAILABLE", "无法核验历史发布") from exc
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
    coldstart: bool = False,
    change=None,
) -> BuildItem:
    factory = create_session_factory(engine)
    with factory() as session:
        project = project_for(session, pid, actor, write=True)
        _available(session, pid)
        base = current_id(session, pid)
        if coldstart and (base or project.project_type != "warehouse" or payload.mode != "full"):
            raise AppError.conflict("COLDSTART_NOT_READY", "仅限尚未发布的数仓项目首次全量构建")
        if payload.mode == "incremental" and not base:
            raise AppError.conflict("FULL_BUILD_REQUIRED", "首次请执行全量构建")
        if change:
            from .document_policy import authorize, validate

            authorize(actor, pid)
            validate(session, project, change)
        previous = baseline(session, pid, base) if base else None
        manifest = compile_manifest(
            session,
            settings,
            engine,
            project,
            base,
            payload.mode,
            change,
            actor.user.user_id,
            previous=previous,
        )
        fingerprint = digest(manifest)
        inputs = json.loads(manifest)
        equivalent = None
        if base and event_ids and len(event_ids) == 1 and inputs.get("b_content_sha256"):
            from .delivery_identity import equivalent_release

            batch = latest_delivered_batch(session, pid)
            if batch and batch.build_job_id == event_ids[0]:
                equivalent = equivalent_release(session, base, previous, inputs)
        del previous
        prior = (
            session.scalar(
                select(Build.release_id).where(
                    Build.project_id == pid, Build.published_digest == fingerprint
                )
            )
            if base and payload.mode == "full"
            else None
        )
    rebuild = (
        prior
        and prior != base
        and _missing_history(engine, settings, project, prior, inputs, actor.user.user_id)
    )
    with factory.begin() as session:
        lock_project(session, pid)
        if change or coldstart:
            from semantica_agent.modules.iam.usecases import resolve_job_actor

            actor = resolve_job_actor(
                session, user_id=actor.user.user_id, job_id=request_id, project_id=pid
            )
        live = project_for(session, pid, actor, write=True)
        if change:
            authorize(actor, pid)
            validate(session, live, change)
        _available(session, pid)
        existing = session.execute(
            _history(pid).where(Build.published_digest == fingerprint)
        ).one_or_none()
        if current_id(session, pid) != base:
            raise AppError.conflict("BUILD_BASE_CHANGED", "生效版本已变更，请重试")
        now = _utc_now()
        if existing and rebuild and existing[0].release_id == prior:
            # Preserve history and never overwrite either store of a previous version.
            existing[0].stage = "missing_index"
            existing[0].published_digest = None
            existing = None
        if existing and existing[0].release_id != base:
            raise AppError.conflict(
                "RELEASE_ALREADY_BUILT",
                f"来源已有完整版本，请对比并回滚至 {existing[0].release_id}",
            )
        from .events import check_approvals

        if coldstart:
            from .events import require_coldstart_event

            # B_latest excludes unauthorized batches. Preserve the scope error on revocation.
            check_scope(session, settings, pid, inputs)
            require_coldstart_event(session, live, inputs)
        check_approvals(session, pid, inputs)
        job = None
        if event_ids:
            from .events import bind

            job = bind(
                session,
                pid,
                event_ids,
                actor,
                existing[0] if existing else None,
                fingerprint,
                inputs,
            )
        if existing:
            return _item(*existing)
        if equivalent and job is not None:
            # bind() authorized the one latest B event against its own exact batch.
            # Keep that receipt separate from a publication of the pinned batch.
            current = session.execute(
                _history(pid).where(Build.release_id == base, Build.stage == "published")
            ).one()
            if equivalent == base:
                job.state = "succeeded"
                job.result_json = json.dumps({"equivalent_to": current[0].job_id})
            else:
                job.state = "needs_reconcile"
                job.error_code = "ROLLBACK_PAUSED"
            return _item(*current)
        if job is None:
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
        for approval in inputs.get("evidence_approvals", []):
            if approval["proposal_id"] in inputs["evidence_coverage"]:
                event = session.get(BackgroundJob, approval["build_job_id"])
                if event.state == "pending_dispatch":
                    event.result_json = json.dumps({"attempt_job_id": job.job_id})
                    event.updated_at = now
        build = Build(
            document_mode=inputs.get("a_policy", {}).get("mode", "bootstrap"),
            online_recall=inputs.get("a_policy", {}).get("online_recall", True),
            storage_backend="postgresql",
            job_id=job.job_id,
            project_id=pid,
            trigger_reason=payload.trigger_reason,
            base_release=base,
            mode=payload.mode,
            reused_chunks=0,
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
