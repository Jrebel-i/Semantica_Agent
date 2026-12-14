"""SQLAlchemy engine and session factory configuration."""

from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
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


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Build a session factory with explicit commit semantics."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)
