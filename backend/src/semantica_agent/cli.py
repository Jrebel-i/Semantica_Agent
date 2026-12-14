"""CLI entry points for database migration and API server startup."""

import logging

import uvicorn

from semantica_agent.app import create_app
from semantica_agent.config import get_settings
from semantica_agent.db.engine import create_db_engine
from semantica_agent.db.migrate import run_migrations
from semantica_agent.modules.system.usecases import ensure_bootstrap_state

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


def migrate_main() -> None:
    """Run Alembic migrations to the unique head and ensure singleton bootstrap state."""
    settings = get_settings()
    head = run_migrations(settings.database_url, migrations_dir=settings.migrations_dir)
    engine = create_db_engine(settings.database_url)
    try:
        ensure_bootstrap_state(engine, settings)
    finally:
        engine.dispose()
    print(f"Migrated database ({settings.database_scheme}) to head {head}")


def serve_main() -> None:
    """Start the FastAPI server using validated Settings."""
    settings = get_settings()
    app = create_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port)


def worker_main() -> None:
    """Start the Celery worker process using the shared codebase and Redis broker."""
    from semantica_agent.modules.jobs.celery_app import create_celery_app

    settings = get_settings()
    celery_app = create_celery_app(settings)
    celery_app.worker_main(argv=["worker", "--loglevel=INFO"])
