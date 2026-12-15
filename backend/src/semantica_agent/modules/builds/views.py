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
    with create_session_factory(engine)() as session:
        actor = resolve_job_actor(session, user_id=user_id, job_id="release_read")
        require_permission(actor, "ask:chat", project_id=pid)
        project = session.get(Project, pid)
        version = current_id(session, pid) if release_id is None else release_id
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
