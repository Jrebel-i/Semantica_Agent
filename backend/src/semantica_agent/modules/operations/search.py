"""PostgreSQL and embedding checks for active projects and their published releases."""

import json
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.local_fixture import fixture_config
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import preflight

from .embedding import REBUILD_KEYS, embedding_config, validate_embedding
from .models import InfraService


class SearchBackend(BaseModel):
    project_id: str
    release_id: str | None
    backend: Literal["postgresql", "unknown"]
    required_services: list[str]
    error: str | None = None
    model: str | None = None
    model_version: str | None = None
    dim: int | None = None
    preprocessing_version: str | None = None
    dictionary_version: str | None = None
    requires_rebuild: bool = False


def _desired(rows: list[InfraService]) -> dict | None:
    service = next((row for row in rows if row.service_id == "embedding"), None)
    if service and service.endpoint:
        try:
            params = json.loads(service.params_json)
            if isinstance(params, dict):
                return embedding_config(params, {"embedding": service.version})
        except ValueError:
            pass
    return None


def search_backends(
    session: Session, services: list[InfraService] | None = None
) -> list[SearchBackend]:
    sqlite = session.get_bind().dialect.name == "sqlite"
    desired = _desired(services or [])
    profiles = []
    rows = session.execute(
        select(
            Project.project_id,
            Project.storage_backend,
            CurrentRelease.release_id,
            Build.storage_backend,
            Build.manifest,
            Build.published_digest,
        )
        .outerjoin(CurrentRelease, CurrentRelease.project_id == Project.project_id)
        .outerjoin(
            Build,
            (Build.project_id == Project.project_id)
            & (Build.release_id == CurrentRelease.release_id)
            & (Build.stage == "published"),
        )
        .where(Project.status == "active")
        .order_by(Project.project_id)
        .execution_options(yield_per=8)
    )
    for pid, configured, rid, backend, raw, fingerprint in rows:
        try:
            if configured != "postgresql":
                raise ValueError
            config = {}
            fixture = False
            if rid is not None:
                if backend != "postgresql" or not raw or digest(raw) != fingerprint:
                    raise ValueError
                manifest = json.loads(raw)
                config = manifest["index_config"]
                fixture = sqlite and config == fixture_config()
                if (
                    manifest["project_id"] != pid
                    or not isinstance(config, dict)
                    or (not fixture and config["backend"] != "postgresql")
                    or type(config.get("dim")) is not int
                    or not 1 <= config["dim"] <= 16000
                ):
                    raise ValueError
            profiles.append(
                SearchBackend(
                    project_id=pid,
                    release_id=rid,
                    backend="postgresql",
                    required_services=[] if fixture else ["embedding", "postgresql"],
                    requires_rebuild=rid is not None and not fixture and config != desired,
                    **{key: config.get(key) for key in REBUILD_KEYS},
                )
            )
        except (KeyError, TypeError, ValueError):
            profiles.append(
                SearchBackend(
                    project_id=pid,
                    release_id=rid,
                    backend="unknown",
                    required_services=[],
                    error="生效发布清单无法核验",
                )
            )
    return profiles


def embedding_error(session: Session, params: dict, *, enabled: bool) -> str | None:
    """Verify configuration and PostgreSQL support before any external call."""
    if enabled and any(row.error for row in search_backends(session)):
        return "生效发布清单无法核验，无法确认向量配置"
    try:
        validate_embedding(params, enabled=enabled)
    except ValueError as exc:
        return str(exc)
    if enabled and session.get_bind().dialect.name == "postgresql":
        try:
            with session.begin_nested():
                preflight(session, "semantica_runtime", dimensions=(params["dim"],))
        except AppError as exc:
            return exc.message
        except SQLAlchemyError:
            return "PostgreSQL 预检失败"
    return None
