"""Alembic configuration, single-head verification, and upgrade runner."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from semantica_agent.db.engine import normalize_database_url


def resolve_migrations_dir(migrations_dir: Path | None = None) -> Path:
    """Locate the backend/migrations directory."""
    if migrations_dir is not None:
        return migrations_dir
    package_root = Path(__file__).resolve().parents[3]
    candidate = package_root / "migrations"
    if candidate.is_dir():
        return candidate
    cwd_candidate = Path.cwd() / "migrations"
    if cwd_candidate.is_dir():
        return cwd_candidate
    raise FileNotFoundError("Could not locate Alembic migrations directory")


def build_alembic_config(
    database_url: str | None = None,
    *,
    migrations_dir: Path | None = None,
) -> Config:
    """Construct an Alembic Config bound to the resolved migrations directory."""
    resolved_dir = resolve_migrations_dir(migrations_dir)
    ini_path = resolved_dir.parent / "alembic.ini"
    cfg = Config(str(ini_path)) if ini_path.is_file() else Config()
    cfg.set_main_option("script_location", str(resolved_dir))
    if database_url is not None:
        cfg.set_main_option("sqlalchemy.url", normalize_database_url(database_url))
    return cfg


def get_expected_migration_head(migrations_dir: Path | None = None) -> str:
    """Return the unique Alembic head revision, raising if multiple or zero heads exist."""
    cfg = build_alembic_config(migrations_dir=migrations_dir)
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    if len(heads) != 1:
        raise RuntimeError(
            f"Expected exactly 1 Alembic migration head, found {len(heads)}: {heads}"
        )
    return heads[0]


def run_migrations(database_url: str, *, migrations_dir: Path | None = None) -> str:
    """Verify unique Alembic head and upgrade database to head."""
    head = get_expected_migration_head(migrations_dir=migrations_dir)
    cfg = build_alembic_config(database_url=database_url, migrations_dir=migrations_dir)
    command.upgrade(cfg, "head")
    return head
