"""Promote a checked shadow via S07. The release pointer selects the live backend."""

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.operations.models import InfraService

from .document_policy import authorize
from .policy import baseline


def check(settings, pid, actor, current, expected):
    authorize(actor, pid)
    if (
        not current
        or current != expected
        or pid not in settings.pg_shadow_project_ids
        or settings.app_env != "test"
        or settings.legacy_test_project_id != pid
    ):
        raise AppError(status_code=409, code="SHADOW_CHANGED", message="试点范围或对照版本已变更")


def promoting(session, settings, build, actor):
    if build.storage_backend != "postgresql" or not build.base_release:
        return False
    before = baseline(session, build.project_id, build.base_release)
    if before["index_config"]["backend"] == "postgresql":
        return False
    check(settings, build.project_id, actor, build.base_release, build.base_release)
    if not before.get("pg_shadow") or build.mode != "full":
        raise AppError(status_code=409, code="SHADOW_REQUIRED", message="需先完成同版双轨核对")
    return True


def verify_pair(engine, settings, project, uid, version):
    from .indexes import verify_published
    from .pg_store import verify_release

    pid = project.project_id
    with create_session_factory(engine)() as db:
        inputs = baseline(db, pid, version)
    try:
        verify_published(engine, settings, project, uid, version, inputs)
        verify_release(engine, uid, pid, version, inputs)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise AppError(
            status_code=409, code="SHADOW_UNAVAILABLE", message="无法核验双轨索引，保留当前版本"
        ) from exc


def lock_versions(session, *configs):
    """Keep both sides of the cutover usable until the pointer transaction commits."""
    versions = {}
    for config in configs:
        for service, version in config["services"].items():
            if versions.setdefault(service, version) != version:
                raise AppError(
                    status_code=409, code="BUILD_CONFIG_CHANGED", message="双轨模型版本不一致"
                )
    if versions:
        services = session.scalars(
            select(InfraService)
            .where(InfraService.service_id.in_(versions))
            .order_by(InfraService.service_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if {row.service_id: row.version for row in services} != versions:
            raise AppError(status_code=409, code="BUILD_CONFIG_CHANGED", message="索引配置已变化")
