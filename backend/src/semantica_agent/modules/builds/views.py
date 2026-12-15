"""Internal verified read view for retrieval and export adapters."""

import json
from dataclasses import dataclass

from sqlalchemy import Engine, select

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.projects.models import Project

from .indexes import verify_published
from .models import Build
from .policy import comparable, current_disables, digest, restrict
from .usecases import check_scope, current_id


@dataclass(frozen=True)
class ReleaseView:
    project_id: str
    release_id: str
    manifest: dict
    vectors: dict[str, list[float]] | None = None


def read_release(
    engine: Engine, settings: Settings, pid: str, *, user_id: str, release_id: str | None = None
) -> ReleaseView:
    """Pin once per request. Callers must also enforce their tool and evidence scopes."""
    return _read(engine, settings, pid, user_id, release_id, permission="ask:chat")


def current_for_export(
    engine: Engine, settings: Settings, pid: str, *, user_id: str, expected: str | None
) -> ReleaseView:
    """An expected release guards a preview, never selects history."""
    return _read(engine, settings, pid, user_id, expected, permission="knowledge:assets")


def read_for_debug(
    engine: Engine, settings: Settings, pid: str, *, user_id: str, release_id: str | None = None
) -> ReleaseView:
    return _read(engine, settings, pid, user_id, release_id, permission="retrieval:debug")


def _read(engine, settings, pid, user_id, release_id, *, permission) -> ReleaseView:
    export = permission == "knowledge:assets"
    with create_session_factory(engine)() as session:
        actor = resolve_job_actor(session, user_id=user_id, job_id="release_read")
        require_permission(actor, permission, project_id=pid)
        project = session.get(Project, pid)
        version = current_id(session, pid) if export or release_id is None else release_id
        if export:
            if project and project.status != "active":
                raise AppError(status_code=409, code="PROJECT_INACTIVE", message="归档项目暂停导出")
            if project and project.project_type != "warehouse":
                raise AppError(
                    status_code=409,
                    code="WAREHOUSE_REQUIRED",
                    message="纯知识项目不支持物理模型导出",
                )
            if release_id is not None and release_id != version:
                raise AppError(
                    status_code=409, code="RELEASE_CHANGED", message="生效版本已变更，请重新预览"
                )
        build = (
            session.scalar(
                select(Build).where(
                    Build.project_id == pid, Build.release_id == version, Build.stage == "published"
                )
            )
            if version
            else None
        )
        if not project or project.status != "active" or not build:
            raise AppError(status_code=404, code="RELEASE_NOT_FOUND", message="没有可读的发布版本")
        if digest(build.manifest) != build.published_digest:
            raise AppError(status_code=503, code="RELEASE_INVALID", message="发布清单无法核验")
        inputs = json.loads(build.manifest)
        if inputs["b_version"]:
            check_scope(session, settings, pid, inputs)
    try:
        if inputs["index_config"]["backend"] == "postgresql" and permission == "retrieval:debug":
            raise AppError(
                status_code=503,
                code="RETRIEVAL_UNAVAILABLE",
                message="当前发布尚未开放 PostgreSQL 检索调试",
            )
        vectors = verify_published(engine, settings, project, user_id, version, inputs, permission)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise AppError(
            status_code=503, code="RELEASE_UNAVAILABLE", message="发布索引无法核验"
        ) from exc
    if inputs["b_version"]:
        with create_session_factory(engine)() as session:
            check_scope(session, settings, pid, inputs)
            restrict(inputs, _runtime_blocks(session, settings, project, inputs))
    if vectors is not None:
        vectors = {chunk["id"]: vectors[chunk["id"]] for chunk in inputs["chunks"]}
    return ReleaseView(pid, version, inputs, vectors)


def _runtime_blocks(session, settings, project, inputs):
    """Apply negative evidence only. Never add an unpublished asset to a pinned read."""
    from semantica_agent.modules.documents.snapshots import current_snapshot_ref
    from semantica_agent.modules.warehouse.models import DtbPullBatch

    from .diff import compare
    from .sources import compile_sources

    pid = project.project_id
    blocked = {r.ref: json.loads(r.reasons) for r in current_disables(session, pid)}
    latest = session.scalar(
        select(DtbPullBatch.batch_id)
        .where(
            DtbPullBatch.project_id == pid,
            DtbPullBatch.status == "succeeded",
            DtbPullBatch.snapshot_status == "imported",
        )
        .order_by(DtbPullBatch.created_at.desc())
        .limit(1)
    )
    try:
        if (
            latest == inputs["b_version"]
            and current_snapshot_ref(session, pid) == inputs["a_version"]
            and comparable(session, inputs, inputs)
        ):
            return blocked
        candidate = compile_sources(session, settings, session.get(Project, pid), allow_stale=True)
        if not comparable(session, inputs, candidate):
            raise ValueError("Scope baseline required")
        blocked.update(compare(session, project, inputs, candidate)["disabled"])
    except (AppError, ValueError, OSError, KeyError, TypeError):
        for node in inputs["graph"]:
            if node["zone"] == "B" or node.get("sql_eligible"):
                blocked[node["id"]] = ["来源变更尚无法核验"]
    return blocked
