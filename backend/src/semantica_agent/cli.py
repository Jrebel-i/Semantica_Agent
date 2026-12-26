"""CLI entry points for database migration, admin initialization, worker, and API server."""

import argparse
import os
import sys


def _settings():
    import logging

    from semantica_agent.config import get_settings

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return get_settings()


def create_app(settings=None):
    """Keep the server factory replaceable without importing web routes for other commands."""
    from semantica_agent.app import create_app as factory

    return factory(settings)


def migrate_main() -> None:
    """Run Alembic migrations to the unique head and seed built-in roles without default users."""
    from semantica_agent.db.engine import create_db_engine
    from semantica_agent.db.migrate import run_migrations
    from semantica_agent.modules.iam.usecases import ensure_builtin_roles
    from semantica_agent.modules.system.usecases import ensure_bootstrap_state

    settings = _settings()
    head = run_migrations(settings.database_url, migrations_dir=settings.migrations_dir)
    engine = create_db_engine(settings.database_url)
    try:
        ensure_bootstrap_state(engine, settings)
        ensure_builtin_roles(engine)
    finally:
        engine.dispose()
    print(f"Migrated database ({settings.database_scheme}) to head {head}")


def init_admin_main() -> None:
    """Initialize the platform administrator account with an operator-supplied passphrase."""
    parser = argparse.ArgumentParser(description="Initialize Semantica administrator account")
    parser.add_argument("--username", required=True, help="Administrator login username")
    parser.add_argument("--display-name", default="Platform Admin", help="Display name")
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from stdin instead of SEMANTICA_BOOTSTRAP_ADMIN_PASSWORD",
    )
    parser.add_argument(
        "--reset-password",
        action="store_true",
        help="Rotate password for existing admin and revoke active sessions",
    )
    args = parser.parse_args()

    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = os.environ.get("SEMANTICA_BOOTSTRAP_ADMIN_PASSWORD", "")

    if not password:
        print(
            "Error: supply administrator password via --password-stdin or "
            "SEMANTICA_BOOTSTRAP_ADMIN_PASSWORD (no default password exists).",
            file=sys.stderr,
        )
        sys.exit(2)

    from semantica_agent.db.engine import create_db_engine
    from semantica_agent.modules.iam.usecases import bootstrap_admin_user

    engine = create_db_engine(_settings().database_url)
    try:
        result = bootstrap_admin_user(
            engine,
            username=args.username,
            password=password,
            display_name=args.display_name,
            reset_password=args.reset_password,
        )
    finally:
        engine.dispose()
    print(f"Administrator {result.username} ({result.user_id}) {result.action}")


def serve_main() -> None:
    """Start the FastAPI server using validated Settings."""
    import uvicorn

    settings = _settings()
    app = create_app(settings)

    async def serve(scope, receive, send):
        try:
            await app(scope, receive, send)
        except Exception:
            if scope["type"] != "http":
                raise
            # Starlette re-raises after sending the sanitized response. Never
            # forward DB parameters or arbitrary exception text to uvicorn.error.
            raise RuntimeError("HTTP request failed") from None

    uvicorn.run(serve, host=settings.host, port=settings.port, access_log=False)


def worker_main() -> None:
    """Start the Celery worker process using the shared codebase and Redis broker."""
    from semantica_agent.modules.jobs.celery_app import create_celery_app

    create_celery_app(_settings()).worker_main(argv=["worker", "--loglevel=INFO"])
