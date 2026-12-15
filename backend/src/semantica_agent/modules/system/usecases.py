"""System foundation use cases: bootstrap, readiness, version, and paginated events."""

from datetime import UTC, datetime
from math import ceil
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, func, or_, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from semantica_agent.config import Settings
from semantica_agent.core.envelope import PaginatedData, utc_now_iso
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory, get_sqlite_file_path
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

    @field_validator("title", "detail", mode="before")
    @classmethod
    def _strip_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


def _to_event_item(row: SystemEvent) -> SystemEventItem:
    created = row.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return SystemEventItem(
        id=row.id,
        project_id=row.project_id,
        category=row.category,  # type: ignore[arg-type]
        severity=row.severity,  # type: ignore[arg-type]
        title=row.title,
        detail=row.detail,
        request_id=row.request_id,
        created_at_utc=created.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def ensure_bootstrap_state(engine: Engine, settings: Settings) -> SystemState:
    """Idempotently create or update the singleton bootstrap row and initial event."""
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
            if (
                session.scalar(select(SystemEvent.id).where(SystemEvent.id == BOOTSTRAP_EVENT_ID))
                is None
            ):
                session.add(
                    SystemEvent(
                        id=BOOTSTRAP_EVENT_ID,
                        project_id="platform",
                        category="bootstrap",
                        severity="info",
                        title="工作台基础库初始化完成",
                        detail=(
                            f"已完成 Alembic 迁移至最新结构并登记构建版本 "
                            f"{settings.resolved_build_id}。"
                        ),
                        request_id="req_bootstrap",
                        created_at=now,
                    )
                )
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
            if conn.dialect.name == "postgresql":
                from sqlalchemy.orm import Session

                from semantica_agent.modules.projects.pg_scope import preflight

                with Session(conn) as session:
                    if session.scalar(
                        text("""
                        SELECT 1 FROM knowledge_current k JOIN knowledge_builds b
                          ON (b.project_id,b.release_id)=(k.project_id,k.release_id)
                         JOIN projects p ON p.project_id=k.project_id
                        WHERE p.status='active' AND b.storage_backend='postgresql' LIMIT 1
                    """)
                    ):
                        try:
                            preflight(session, "semantica_runtime")
                        except (AppError, SQLAlchemyError):
                            return ReadinessData(
                                status="not_ready",
                                ready=False,
                                checks=ReadinessChecks(database="error", migrations="ok"),
                                migration_head=current_head,
                                expected_migration_head=expected_head,
                                detail="PostgreSQL search preflight failed",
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

    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            count_stmt = select(func.count()).select_from(SystemEvent)
            if filters:
                count_stmt = count_stmt.where(*filters)
            total = int(session.scalar(count_stmt) or 0)

            rows_stmt = select(SystemEvent)
            if filters:
                rows_stmt = rows_stmt.where(*filters)
            rows_stmt = (
                rows_stmt.order_by(SystemEvent.created_at.desc(), SystemEvent.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
            rows = session.scalars(rows_stmt).all()
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while querying system events",
        ) from exc

    total_pages = ceil(total / page_size) if total > 0 else 0
    return PaginatedData(
        items=[_to_event_item(row) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
    )


def get_system_event(
    engine: Engine,
    event_id: str,
    *,
    project_id: str | None = None,
) -> SystemEventItem:
    """Fetch a single system event and enforce optional project boundary."""
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            row = session.scalar(select(SystemEvent).where(SystemEvent.id == event_id))
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while reading system event",
        ) from exc

    if row is None:
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message=f"System event '{event_id}' not found",
        )
    if project_id and row.project_id != project_id:
        raise AppError(
            status_code=403,
            code="IAM_PERMISSION_DENIED",
            message="Event does not belong to the requested project scope",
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
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            session.add(record)
            session.commit()
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while recording system event",
        ) from exc
    return _to_event_item(record)
