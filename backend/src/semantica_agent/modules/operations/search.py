"""Release-specific infrastructure checks, independent of any pending backend migration."""

import json
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import preflight

from .embedding import REBUILD_KEYS, embedding_config, validate_embedding
from .models import InfraService


class ModelSnapshot(BaseModel):
    model: str | None = None
    model_version: str | None = None
    dim: int | None = None
    preprocessing_version: str | None = None
    dictionary_version: str | None = None
    requires_rebuild: bool = False


class SearchBackend(ModelSnapshot):
    project_id: str
    release_id: str | None
    backend: Literal["legacy", "postgresql", "unknown"]
    required_services: list[str]
    shadow: ModelSnapshot | None = None
    error: str | None = None


def _snapshot(config: dict, desired: dict) -> ModelSnapshot:
    backend = config.get("backend")
    if backend == "postgresql":
        if type(config.get("dim")) is not int or not 1 <= config["dim"] <= 16000:
            raise ValueError
    return ModelSnapshot(
        **{k: config.get(k) for k in REBUILD_KEYS},
        requires_rebuild=backend in ("remote", "postgresql") and config != desired.get(backend),
    )


def _desired(rows: list[InfraService]) -> dict:
    services = {row.service_id: row for row in rows if row.endpoint}
    desired = {}
    if "embedding" in services:
        for pg, keys in [(True, ("embedding",)), (False, ("embedding", "neo4j", "milvus"))]:
            try:
                params = json.loads(services["embedding"].params_json)
                if not isinstance(params, dict):
                    continue
                cfg = embedding_config(params, {k: services[k].version for k in keys}, pg=pg)
                desired[cfg["backend"]] = cfg
            except (ValueError, KeyError):
                continue
    return desired


def search_backends(
    session: Session, services: list[InfraService] | None = None
) -> list[SearchBackend]:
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
            if rid is None:
                backend = configured
                manifest = {}
                config = {}
            else:
                if not raw or digest(raw) != fingerprint:
                    raise ValueError
                manifest = json.loads(raw)
                config = manifest["index_config"]
                if (
                    manifest["project_id"] != pid
                    or not isinstance(config, dict)
                    or config["backend"] not in ("local", "remote", "postgresql")
                    or (config["backend"] == "postgresql") != (backend == "postgresql")
                ):
                    raise ValueError
            required = (
                ["embedding", "postgresql"]
                if backend == "postgresql"
                else ["embedding", "neo4j", "milvus"]
            )
            shadow = None
            if "pg_shadow" in manifest:
                pinned = manifest["pg_shadow"]
                if (
                    backend != "legacy"
                    or not isinstance(pinned, dict)
                    or pinned.get("backend") != "postgresql"
                ):
                    raise ValueError
                shadow = _snapshot(pinned, desired)
            profiles.append(
                SearchBackend(
                    project_id=pid,
                    release_id=rid,
                    backend=backend,
                    required_services=required,
                    shadow=shadow,
                    **_snapshot(config, desired).model_dump(),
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


def embedding_error(
    session: Session, params: dict, shadow_projects: list[str], *, enabled: bool
) -> str | None:
    """Validate before any external call, including version pins used by shadow builds."""
    profiles = search_backends(session) if enabled else []
    if any(row.backend == "unknown" for row in profiles):
        return "生效发布清单无法核验，无法确认向量配置"
    pg = any(
        row.backend == "postgresql" or row.shadow or row.project_id in shadow_projects
        for row in profiles
    )
    try:
        validate_embedding(params, pg=pg)
    except ValueError as exc:
        return str(exc)
    if pg:
        try:
            with session.begin_nested():
                preflight(session, "semantica_runtime", dimensions=(params["dim"],))
        except AppError as exc:
            return exc.message
        except SQLAlchemyError:
            return "PostgreSQL 预检失败"
    return None
