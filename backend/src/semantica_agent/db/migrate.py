"""Alembic configuration, single-head verification, and upgrade runner."""

import py_compile
import sys
from contextlib import contextmanager
from functools import lru_cache
from importlib.util import cache_from_source, source_hash
from pathlib import Path
from tempfile import TemporaryDirectory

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
    root = resolve_migrations_dir(migrations_dir)
    if migrations_dir is None:
        head = _installed_head(root, _sources(root))
        if head is not None:
            return head
    cfg = build_alembic_config(migrations_dir=root)
    with _version_sources(cfg) as script:
        return _unique_head(script)


def _revisions(directories, recursive=False):
    paths = dict.fromkeys(
        path.resolve() if path.is_symlink() else path
        for directory in directories
        for path in sorted(directory.glob("**/*.py" if recursive else "*.py"))
        if not path.name.startswith(("__init__", ".#")) and path.parent.name != "__pycache__"
    )
    return tuple((path, path.read_bytes()) for path in paths)


def _sources(root: Path):
    # Do not rely on directory mtimes: an in-place edit can leave them unchanged.
    ini = root.parent / "alembic.ini"
    return ini.read_bytes() if ini.is_file() else None, _revisions([root / "versions"])


def _prepare_cache(files):
    # Python accepts a same-size timestamp cache even after a same-second edit.
    for path, source in files:
        try:
            with open(cache_from_source(str(path)), "rb") as cache:
                header = cache.read(16)
            if header[4:8] == (3).to_bytes(4, "little") and header[8:] == source_hash(source):
                continue
            if sys.dont_write_bytecode:
                return False
            py_compile.compile(
                str(path),
                invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
                doraise=True,
            )
        except FileNotFoundError:
            continue
        except OSError:
            return False
    return True


@contextmanager
def _version_sources(cfg, script=None, files=None):
    """Isolate Alembic from stale, unwritable bytecode without changing process-wide flags."""
    if script is None:
        script = ScriptDirectory.from_config(cfg)
    if script.sourceless:
        yield script
        return
    if files is None:
        directories = [
            Path(ScriptDirectory(script.dir, version_locations=[loc]).versions)
            for loc in script.version_locations or ()
        ]
        files = _revisions(
            directories or [Path(script.versions)], script.recursive_version_locations
        )
    if _prepare_cache(files):
        yield script
        return
    with TemporaryDirectory() as directory:
        # Separate locations can both define e.g. change.py.
        parents = {}
        for path, source in files:
            target = parents.setdefault(path.parent, Path(directory) / str(len(parents)))
            target.mkdir(exist_ok=True)
            (target / path.name).write_bytes(source)
        cfg.set_main_option("path_separator", "os")
        cfg.set_main_option("recursive_version_locations", "true")
        cfg.set_main_option("version_locations", directory.replace("%", "%%"))
        yield ScriptDirectory.from_config(cfg)


@lru_cache(maxsize=1)
def _installed_head(root: Path, sources):
    """Reuse only an identical, successfully loaded, single-directory migration graph."""
    cfg = build_alembic_config(migrations_dir=root)
    script = ScriptDirectory.from_config(cfg)
    if script.version_locations or script.sourceless or script.recursive_version_locations:
        return None
    with _version_sources(cfg, script, sources[1]) as checked:
        head = _unique_head(checked)
    if _sources(root) != sources:
        raise RuntimeError("Migration files changed during head verification")
    return head


def _unique_head(script: ScriptDirectory) -> str:
    heads = script.get_heads()
    if len(heads) != 1:
        raise RuntimeError(
            f"Expected exactly 1 Alembic migration head, found {len(heads)}: {heads}"
        )
    return heads[0]


def run_migrations(database_url: str, *, migrations_dir: Path | None = None) -> str:
    """Verify unique Alembic head and upgrade database to head."""
    cfg = build_alembic_config(database_url=database_url, migrations_dir=migrations_dir)
    with _version_sources(cfg) as script:
        head = _unique_head(script)
        command.upgrade(cfg, "head")
    return head
