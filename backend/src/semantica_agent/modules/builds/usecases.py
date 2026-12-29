"""Project builds pin the exact verified inputs before competing for the project slot."""

import json

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, defer, undefer

from semantica_agent.config import Settings
from semantica_agent.core.envelope import project_row
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.diff import B_HISTORICAL_CAUSES
from semantica_agent.modules.builds.impacts import LABELS, impact_snapshot
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.policy import (
    assess,
    baseline,
    digest,
    publication_blocked,
    record_disables,
    report_for,
)
from semantica_agent.modules.builds.schemas import (
    BuildInput,
    BuildItem,
    BuildPage,
    RootCauseImpactGroup,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData, _format_utc, _record_audit, _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullConfig
from semantica_agent.modules.warehouse.publication import lock_project


def root_cause_groups(impacts):
    """Group active findings before projecting cause codes for older clients."""
    groups = {}
    for ref, causes in sorted(impacts.items()):
        for item in causes:
            if item.get("recovery_basis"):
                continue
            code = item["cause_code"]
            root = item.get("root_ref", item["ref"])
            identity = item["id"]
            if code in B_HISTORICAL_CAUSES or code == "physical":
                table = item.get("table_fqn") or root.removeprefix("table:")
                root = "table:" + table.strip().casefold()
                identity = item.get("column") or ""
            elif code == "grain_proof" and item.get("table_fqn"):
                root = "table:" + item["table_fqn"]
                identity = item["trigger_evidence"].removesuffix("/" + item["ref"])
            if code == "source_withdrawn" and item["reason"].startswith("A 区已审依据失效 · "):
                root = item["reason"].partition(" · ")[2]
            summary, refs = groups.setdefault((code, root, identity), (item["reason"], set()))
            refs.add(ref)
    result = []
    for (code, root, _), (summary, refs) in sorted(groups.items()):
        category = "governance"
        if code in B_HISTORICAL_CAUSES or code == "physical":
            category = "physical"
        elif code in {"grain_proof", "join_proof"}:
            category = "proof"
        result.append(
            RootCauseImpactGroup(
                cause_code=code,
                label=LABELS.get(code, code),
                severity="error",
                category=category,
                root_ref=root,
                summary=summary,
                affected_count=len(refs),
                affected_refs=sorted(refs),
            )
        )
    return result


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
    return project_row(
        BuildItem,
        build,
        integrity="failed" if failed else "verified" if build.stage == "published" else "pending",
        status=job.state,
        stage="failed" if job.state == "failed" else build.stage,
        created_at=_format_utc(job.created_at),
        failure=job.error_code if job.state == "failed" else None,
    )


def _history(pid: str, *, include_manifest: bool = False, include_report: bool = False):
    stmt = (
        select(Build, BackgroundJob)
        .join(BackgroundJob)
        .options(defer(BackgroundJob.payload_json), defer(BackgroundJob.result_json))
        .where(Build.project_id == pid)
    )
    if include_manifest:
        stmt = stmt.options(undefer(Build.manifest))
    if include_report:
        stmt = stmt.options(undefer(Build.report_json))
    return stmt


def list_builds(
    engine: Engine,
    pid: str,
    actor: SessionData,
    page: int,
    size: int,
    *,
    settings: Settings,
    job_id: str | None = None,
    risk: str | None = None,
    cursor: int = 0,
    cause_version: int = 2,
    include_details: bool = True,
) -> BuildPage:
    with impact_snapshot(engine) as session:
        project = project_for(session, pid, actor)
        current = session.execute(
            _history(pid, include_manifest=include_details).join(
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
        target = None
        if include_details:
            if job_id:
                target = session.execute(
                    _history(pid, include_report=True).where(Build.job_id == job_id)
                ).first()
            elif total:
                target = session.execute(
                    _history(pid, include_report=True)
                    .order_by(BackgroundJob.created_at.desc(), Build.job_id.desc())
                    .limit(1)
                ).first()
            if job_id and not target:
                raise AppError.not_found("BUILD_NOT_FOUND", "未找到指定构建")
        elif job_id:
            exists = session.scalar(
                select(Build.job_id).where(Build.project_id == pid, Build.job_id == job_id)
            )
            if not exists:
                raise AppError.not_found("BUILD_NOT_FOUND", "未找到指定构建")
        from .schemas import AssetImpact
        from .views import runtime_impacts
        from .visibility import effective_recall

        affected = []
        groups = []
        version = current[0].release_id if current else None
        verified = (not current) or (
            include_details and current[0].published_digest == digest(current[0].manifest)
        )
        if include_details and current and verified:
            view = json.loads(current[0].manifest)
            pinned = version if current[0].stage == "published" else None
            impacts = runtime_impacts(
                session,
                settings,
                project,
                view,
                online_recall=effective_recall(session, view, pinned),
                actor_user_id=actor.user.user_id,
                permission="builds:manage",
            )
            groups = root_cause_groups(impacts)
            for ref, causes in sorted(impacts.items()):
                status = "hidden" if ref in view.get("topics", {}) else "quarantine"
                if all(c["recovery_basis"] for c in causes) and ref not in view["quarantine"]:
                    status = "recovered"
                if cause_version == 1:
                    causes = [
                        dict(c, cause_code="physical")
                        if c["cause_code"] in B_HISTORICAL_CAUSES
                        else c
                        for c in causes
                    ]
                affected.append(AssetImpact(ref=ref, status=status, causes=causes))
        return BuildPage.page_of(
            impacts_verified=verified,
            impacts=affected,
            root_cause_count=len(groups),
            root_cause_groups=groups,
            report=report_for(target, version, risk, cursor) if include_details else None,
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
) -> tuple[str, dict | None]:
    from .indexes import index_config
    from .sources import compile_sources

    try:
        previous = baseline(session, project.project_id, base) if base else None
        inputs = compile_sources(
            session,
            settings,
            project,
            allow_stale=bool(previous),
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
        delta = assess(session, project, previous, inputs, mode, settings.build_strict_isolation)
        if change and not change.online_recall:
            check_coverage(previous, inputs)
        return json.dumps(
            inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ), delta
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
        manifest, delta = compile_manifest(
            session,
            settings,
            engine,
            project,
            base,
            payload.mode,
            change,
            actor.user.user_id,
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
    inputs = json.loads(manifest)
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
        blocked = publication_blocked(inputs, delta, settings.build_strict_isolation)
        if blocked:
            existing = None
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

            require_coldstart_event(session, live, inputs)
            check_scope(session, settings, pid, inputs)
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
