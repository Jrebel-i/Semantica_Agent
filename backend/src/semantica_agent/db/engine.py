"""SQLAlchemy engine and session factory configuration."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, Select, create_engine, event, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool


def normalize_database_url(database_url: str) -> str:
    """Normalize postgresql:// URLs to use psycopg v3 driver."""
    if database_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + database_url[len("postgresql://") :]
    return database_url


def is_sqlite_url(database_url: str) -> bool:
    """Return True when the configured URL targets SQLite."""
    return make_url(normalize_database_url(database_url)).get_backend_name() == "sqlite"


def get_sqlite_file_path(database_url: str) -> Path | None:
    """Return filesystem Path for file-backed SQLite URLs, or None for memory/non-SQLite."""
    url = make_url(normalize_database_url(database_url))
    if url.get_backend_name() != "sqlite":
        return None
    db = url.database
    if not db or db == ":memory:" or "mode=memory" in db:
        return None
    return Path(db)


def create_db_engine(database_url: str) -> Engine:
    """Create a SQLAlchemy engine tuned for SQLite tests or PostgreSQL runtime."""
    normalized = normalize_database_url(database_url)
    if is_sqlite_url(normalized):
        engine = create_engine(
            normalized,
            poolclass=NullPool,
            connect_args={"check_same_thread": False, "timeout": 15},
            future=True,
        )

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=15000")
            cursor.close()

        return engine

    return create_engine(
        normalized,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
        future=True,
    )


_SESSION_OPTIONS = {"autoflush": False, "expire_on_commit": False}


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Build a reusable factory for multi-transaction work and factory-scoped listeners."""
    return sessionmaker(bind=engine, **_SESSION_OPTIONS)


def insert_if_absent(session: Session, model, key: str, values) -> int:
    """Resolve a primary-key race without overwriting the other transaction's winner."""
    if session.get_bind().dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert

    stmt = insert(model).values(values).on_conflict_do_nothing(index_elements=[key])
    # DBAPI rowcount on INSERT may be unknown (-1), including on conflict.
    if session.get_bind().dialect.insert_returning:
        return len(session.scalars(stmt.returning(getattr(model, key))).all())
    return session.execute(stmt).rowcount


def begin_sqlite_write(session: Session) -> bool:
    """Reserve the SQLite writer before a read-modify-write. Leave existing transactions alone."""
    if session.get_bind().dialect.name != "sqlite":
        return False
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    return True


def lock_write_scope(session: Session, namespace: str, key: str) -> None:
    """Order overlapping writers even when the target row has yet to be created."""
    if not begin_sqlite_write(session):
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:namespace), hashtext(:key))"),
            {"namespace": namespace, "key": key},
        )


def begin_read_snapshot(session: Session) -> None:
    """Bind subsequent reads to one snapshot. Call before the first query in a new session."""
    connection = session.connection()
    if connection.dialect.name == "sqlite":
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
    else:
        connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")


def scalar_page[T](
    session: Session, query: Select[tuple[T]], offset: int, limit: int
) -> tuple[int, Sequence[T]]:
    """Count a filtered, ordered selection before binding any potentially oversized offset."""
    total = session.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    if offset >= total:
        return total, []
    return total, session.scalars(query.offset(offset).limit(limit)).all()


@contextmanager
def database_session(engine: Engine, message: str | None = None) -> Iterator[Session]:
    """Open one session. Commit explicitly and opt in to translating database errors."""
    try:
        with Session(engine, **_SESSION_OPTIONS) as session:
            yield session
    except SQLAlchemyError as exc:
        if message is None:
            raise
        from semantica_agent.core.errors import AppError

        raise AppError.unavailable("SERVICE_NOT_READY", message) from exc


@contextmanager
def read_snapshot(engine: Engine, message: str | None = None) -> Iterator[Session]:
    """Keep a multi-query view on the same committed state until its session closes."""
    with database_session(engine, message) as session:
        begin_read_snapshot(session)
        yield session
