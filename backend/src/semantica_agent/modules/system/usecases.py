"""System foundation use cases: bootstrap state, readiness check, and build version."""

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from semantica_agent.config import Settings
from semantica_agent.core.envelope import utc_now_iso
from semantica_agent.db.engine import create_session_factory, get_sqlite_file_path
from semantica_agent.modules.system.models import SystemState
from semantica_agent.version import BuildIdentity, resolve_build_identity


class ReadinessChecks(BaseModel):
    """Per-dependency readiness states."""

    database: Literal["ok", "unreachable", "error"]
    migrations: Literal["ok", "out_of_sync", "missing", "unknown"]


class ReadinessData(BaseModel):
    """Payload returned by /readyz and /api/v1/system/readiness."""

    status: Literal["ready", "not_ready"]
    ready: bool
    checks: ReadinessChecks
    migration_head: str | None = None
    expected_migration_head: str
    detail: str
    checked_at_utc: str


class HealthData(BaseModel):
    """Payload returned by /healthz liveness probe."""

    status: Literal["alive"]
    app_version: str
    git_sha: str
    build_id: str
    server_time_utc: str


class VersionData(BuildIdentity):
    """Payload returned by /api/v1/system/version."""

    server_time_utc: str


def ensure_bootstrap_state(engine: Engine, settings: Settings) -> SystemState:
    """Idempotently create or update the singleton bootstrap row in system_state."""
    session_factory = create_session_factory(engine)
    now = datetime.now(UTC)
    with session_factory() as session:
        existing = session.scalar(select(SystemState).where(SystemState.key == "bootstrap"))
        if existing is None:
            record = SystemState(
                key="bootstrap",
                app_version=settings.app_version,
                git_sha=settings.git_sha,
                initialized_at=now,
                updated_at=now,
            )
            session.add(record)
            try:
                session.commit()
                return record
            except IntegrityError:
                session.rollback()
                existing = session.scalar(select(SystemState).where(SystemState.key == "bootstrap"))
                if existing is None:
                    raise

        existing.app_version = settings.app_version
        existing.git_sha = settings.git_sha
        existing.updated_at = now
        session.commit()
        return existing


def check_readiness(engine: Engine, expected_head: str, database_url: str) -> ReadinessData:
    """Verify live database connectivity, single migration head, and bootstrap table."""
    checked_at = utc_now_iso()
    sqlite_path = get_sqlite_file_path(database_url)
    if sqlite_path is not None and not sqlite_path.is_file():
        return ReadinessData(
            status="not_ready",
            ready=False,
            checks=ReadinessChecks(database="unreachable", migrations="unknown"),
            migration_head=None,
            expected_migration_head=expected_head,
            detail="Database storage file is unavailable",
            checked_at_utc=checked_at,
        )

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            rows = conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            if len(rows) != 1:
                return ReadinessData(
                    status="not_ready",
                    ready=False,
                    checks=ReadinessChecks(database="ok", migrations="out_of_sync"),
                    migration_head=rows[0] if rows else None,
                    expected_migration_head=expected_head,
                    detail="Database migration version is missing or ambiguous",
                    checked_at_utc=checked_at,
                )
            current_head = str(rows[0])
            if current_head != expected_head:
                return ReadinessData(
                    status="not_ready",
                    ready=False,
                    checks=ReadinessChecks(database="ok", migrations="out_of_sync"),
                    migration_head=current_head,
                    expected_migration_head=expected_head,
                    detail="Database migration head does not match application version",
                    checked_at_utc=checked_at,
                )
            bootstrap_key = conn.execute(
                text("SELECT key FROM system_state WHERE key = 'bootstrap'")
            ).scalar_one_or_none()
            if bootstrap_key != "bootstrap":
                return ReadinessData(
                    status="not_ready",
                    ready=False,
                    checks=ReadinessChecks(database="ok", migrations="missing"),
                    migration_head=current_head,
                    expected_migration_head=expected_head,
                    detail="System bootstrap state record is missing",
                    checked_at_utc=checked_at,
                )
    except SQLAlchemyError:
        return ReadinessData(
            status="not_ready",
            ready=False,
            checks=ReadinessChecks(database="unreachable", migrations="unknown"),
            migration_head=None,
            expected_migration_head=expected_head,
            detail="Database dependency check failed",
            checked_at_utc=checked_at,
        )

    return ReadinessData(
        status="ready",
        ready=True,
        checks=ReadinessChecks(database="ok", migrations="ok"),
        migration_head=current_head,
        expected_migration_head=expected_head,
        detail="All required dependencies are ready",
        checked_at_utc=checked_at,
    )


def get_health_info(settings: Settings) -> HealthData:
    """Return process-level liveness metadata."""
    return HealthData(
        status="alive",
        app_version=settings.app_version,
        git_sha=settings.git_sha,
        build_id=settings.resolved_build_id,
        server_time_utc=utc_now_iso(),
    )


def get_version_info(settings: Settings, expected_head: str) -> VersionData:
    """Return combined backend/frontend/migration version identity."""
    identity = resolve_build_identity(settings, expected_head)
    return VersionData(
        **identity.model_dump(),
        server_time_utc=utc_now_iso(),
    )
