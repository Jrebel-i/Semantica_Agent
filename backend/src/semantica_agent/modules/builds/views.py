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

from .indexes import open_reader
from .models import Build
from .usecases import check_scope, current_id, digest


@dataclass(frozen=True)
class ReleaseView:
    project_id: str
    release_id: str
    manifest: dict


def read_release(
    engine: Engine, settings: Settings, pid: str, *, user_id: str, release_id: str | None = None
) -> ReleaseView:
    """Pin once per request. Callers must also enforce their tool and evidence scopes."""
    return _read(engine, settings, pid, user_id, release_id, export=False)


def current_for_export(
    engine: Engine, settings: Settings, pid: str, *, user_id: str, expected: str | None
) -> ReleaseView:
    """An expected release guards a preview, never selects history."""
    return _read(engine, settings, pid, user_id, expected, export=True)


def _read(engine, settings, pid, user_id, release_id, *, export) -> ReleaseView:
    with create_session_factory(engine)() as session:
        actor = resolve_job_actor(session, user_id=user_id, job_id="release_read")
        require_permission(actor, "knowledge:assets" if export else "ask:chat", project_id=pid)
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
        stores = open_reader(settings, engine, project, inputs["index_config"])
        stores.verify(version, inputs["graph"], inputs["chunks"])
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise AppError(
            status_code=503, code="RELEASE_UNAVAILABLE", message="发布索引无法核验"
        ) from exc
    return ReleaseView(pid, version, inputs)
