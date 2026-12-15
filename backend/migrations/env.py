"""Alembic migration environment for Semantica DataAgent."""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool

from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_db_engine, normalize_database_url
from semantica_agent.modules.builds import models as _build_models  # noqa: F401
from semantica_agent.modules.iam import models as _iam_models  # noqa: F401
from semantica_agent.modules.jobs import models as _jobs_models  # noqa: F401
from semantica_agent.modules.projects import models as _projects_models  # noqa: F401
from semantica_agent.modules.system import models as _system_models  # noqa: F401

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _get_url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return normalize_database_url(url)
    from semantica_agent.config import get_settings

    return normalize_database_url(get_settings().database_url)


def run_migrations_offline() -> None:
    """Run migrations in offline mode without a live DBAPI connection."""
    url = _get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against an active database engine."""
    connectable = create_db_engine(_get_url())
    if pool.NullPool is not None:
        pass
    with connectable.connect() as connection:
        if connection.dialect.name == "postgresql":
            # Historical revisions already exceed Alembic's default VARCHAR(32).
            with connection.begin():
                connection.exec_driver_sql(
                    "CREATE TABLE IF NOT EXISTS alembic_version "
                    "(version_num varchar(128) PRIMARY KEY)"
                )
                if connection.exec_driver_sql(
                    "SELECT atttypmod FROM pg_attribute WHERE attrelid = "
                    "'alembic_version'::regclass AND attname = 'version_num'"
                ).scalar_one() in range(5, 132):
                    connection.exec_driver_sql(
                        "ALTER TABLE alembic_version ALTER COLUMN version_num TYPE varchar(128)"
                    )
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
