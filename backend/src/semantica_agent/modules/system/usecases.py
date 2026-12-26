"""System foundation use cases: bootstrap, readiness, version, and paginated events."""

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, or_, select, text
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.config import Settings
from semantica_agent.core.envelope import (
    PaginatedData,
    format_utc,
    project_row,
    strip_text,
    utc_now_iso,
)
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import (
    begin_read_snapshot,
    create_session_factory,
    database_session,
    get_sqlite_file_path,
    insert_if_absent,
    lock_write_scope,
    scalar_page,
)
from semantica_agent.modules.system.models import SystemEvent, SystemState
from semantica_agent.version import BuildIdentity, resolve_build_identity

EventCategory = Literal["bootstrap", "migration", "healthcheck", "note"]
EventSeverity = Literal["info", "warning", "error"]
BOOTSTRAP_EVENT_ID = "evt_bootstrap_0001"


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


class SystemEventItem(BaseModel):
    """Serialized operational system event record."""

    id: str
    project_id: str
    category: EventCategory
    severity: EventSeverity
    title: str
    detail: str
    request_id: str
    created_at_utc: str


class CreateSystemEventInput(BaseModel):
    """Validated input for recording an operational system event."""

    project_id: str = Field(
        default="platform",
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$",
    )
    category: EventCategory = "note"
    severity: EventSeverity = "info"
    title: str = Field(min_length=3, max_length=160)
    detail: str = Field(min_length=1, max_length=2000)

    _normalize = field_validator("title", "detail", mode="before")(strip_text)


def _to_event_item(row: SystemEvent) -> SystemEventItem:
    return project_row(SystemEventItem, row, created_at_utc=format_utc(row.created_at))


def ensure_bootstrap_state(engine: Engine, settings: Settings) -> SystemState:
    """Idempotently create or update the singleton bootstrap row and initial event."""
    with create_session_factory(engine).begin() as session:
        # Serialize a missing singleton and re-read existing builds after any concurrent update.
        lock_write_scope(session, "system", "bootstrap")
        state = session.get(SystemState, "bootstrap", with_for_update=True)
        now = datetime.now(UTC)
        if state is None:
            state = SystemState(key="bootstrap", initialized_at=now)
            session.add(state)
            build_id = settings.resolved_build_id
            insert_if_absent(
                session,
                SystemEvent,
                "id",
                dict(
                    id=BOOTSTRAP_EVENT_ID,
                    project_id="platform",
                    category="bootstrap",
                    severity="info",
                    title="工作台基础库初始化完成",
                    detail=f"已完成 Alembic 迁移至最新结构并登记构建版本 {build_id}。",
                    request_id="req_bootstrap",
                    created_at=now,
                ),
            )
        state.app_version = settings.app_version
        state.git_sha = settings.git_sha
        state.updated_at = now
        return state


def check_readiness(engine: Engine, expected_head: str, database_url: str) -> ReadinessData:
    """Verify live database connectivity, single migration head, and bootstrap table."""
    checked_at = utc_now_iso()

    def result(database, migrations, detail, head=None):
        ready = database == migrations == "ok"
        return ReadinessData(
            status="ready" if ready else "not_ready",
            ready=ready,
            checks=ReadinessChecks(database=database, migrations=migrations),
            migration_head=head,
            expected_migration_head=expected_head,
            detail=detail,
            checked_at_utc=checked_at,
        )

    sqlite_path = get_sqlite_file_path(database_url)
    if sqlite_path is not None and not sqlite_path.is_file():
        return result("unreachable", "unknown", "Database storage file is unavailable")
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            if len(rows) != 1:
                return result(
                    "ok",
                    "out_of_sync",
                    "Database migration version is missing or ambiguous",
                    rows[0] if rows else None,
                )
            head = str(rows[0])
            if head != expected_head:
                return result(
                    "ok",
                    "out_of_sync",
                    "Database migration head does not match application version",
                    head,
                )
            bootstrap_key = conn.execute(
                text("SELECT key FROM system_state WHERE key = 'bootstrap'")
            ).scalar_one_or_none()
            if bootstrap_key != "bootstrap":
                return result("ok", "missing", "System bootstrap state record is missing", head)
            if conn.dialect.name == "postgresql":
                from sqlalchemy.orm import Session

                from semantica_agent.modules.projects.pg_scope import preflight

                with Session(conn) as session:
                    try:
                        preflight(session, "semantica_runtime")
                    except (AppError, SQLAlchemyError):
                        return result("error", "ok", "PostgreSQL search preflight failed", head)
    except SQLAlchemyError:
        return result("unreachable", "unknown", "Database dependency check failed")
    return result("ok", "ok", "All required dependencies are ready", head)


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


def list_system_events(
    engine: Engine,
    *,
    project_id: str | None = None,
    category: EventCategory | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> PaginatedData[SystemEventItem]:
    """Query paginated system events using parameterized SQLAlchemy queries."""
    filters = []
    if project_id:
        filters.append(SystemEvent.project_id == project_id)
    if category:
        filters.append(SystemEvent.category == category)
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                SystemEvent.title.ilike(pattern),
                SystemEvent.detail.ilike(pattern),
                SystemEvent.id.ilike(pattern),
            )
        )

    with database_session(
        engine, "Database dependency unavailable while querying system events"
    ) as session:
        begin_read_snapshot(session)
        query = (
            select(SystemEvent)
            .where(*filters)
            .order_by(SystemEvent.created_at.desc(), SystemEvent.id.desc())
        )
        total, rows = scalar_page(session, query, (page - 1) * page_size, page_size)

    items = [_to_event_item(row) for row in rows]
    return PaginatedData[SystemEventItem].page_of(items, total, page, page_size)


def get_system_event(
    engine: Engine,
    event_id: str,
    *,
    project_id: str | None = None,
) -> SystemEventItem:
    """Fetch a single system event and enforce optional project boundary."""
    with database_session(
        engine, "Database dependency unavailable while reading system event"
    ) as session:
        row = session.get(SystemEvent, event_id)

    if row is None:
        raise AppError.not_found("NOT_FOUND", f"System event '{event_id}' not found")
    if project_id and row.project_id != project_id:
        raise AppError.forbidden(
            "IAM_PERMISSION_DENIED", "Event does not belong to the requested project scope"
        )
    return _to_event_item(row)


def create_system_event(
    engine: Engine,
    payload: CreateSystemEventInput,
    *,
    request_id: str,
) -> SystemEventItem:
    """Persist a new operational event in a single transaction."""
    now = datetime.now(UTC)
    record = SystemEvent(
        id=f"evt_{uuid4().hex[:12]}",
        project_id=payload.project_id,
        category=payload.category,
        severity=payload.severity,
        title=payload.title,
        detail=payload.detail,
        request_id=request_id,
        created_at=now,
    )
    with database_session(
        engine, "Database dependency unavailable while recording system event"
    ) as session:
        session.add(record)
        session.commit()
    return _to_event_item(record)
