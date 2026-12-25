"""Shared test fixtures for Semantica DataAgent backend tests."""

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine
from semantica_agent.db.migrate import run_migrations
from semantica_agent.modules.iam.usecases import ensure_builtin_roles
from semantica_agent.modules.system.usecases import ensure_bootstrap_state


@pytest.fixture
def migrated_settings_factory(tmp_path: Path, monkeypatch) -> Callable[..., tuple[Settings, Path]]:
    """Return a factory creating a migrated SQLite database and Settings."""

    # Tests that configure a runner catalog must never reach kubectl.
    from semantica_agent.modules.chat.sandbox import PodSandbox

    def no_cluster(*args, **kwargs):
        raise AssertionError("Use a simulated cluster")

    monkeypatch.setattr(PodSandbox, "_call", no_cluster)
    monkeypatch.setattr(PodSandbox, "reap", lambda self: None)

    def _factory(
        *,
        db_name: str = "test_app.sqlite3",
        static_dir: Path | None = None,
        app_version: str = "0.1.0",
        git_sha: str = "abc1234",
        subdir: str | None = None,
        distillation_require_manual_approval: bool = True,
    ) -> tuple[Settings, Path]:
        base = tmp_path / subdir if subdir else tmp_path
        base.mkdir(parents=True, exist_ok=True)
        db_path = base / db_name
        database_url = f"sqlite:///{db_path}"
        settings = Settings(
            app_env="test",
            platform_model_budgets={
                name: dict(window=32000, output=4096, margin=1024)
                for name in ("qwen-plus", "qwen-max")
            },
            app_version=app_version,
            git_sha=git_sha,
            database_url=database_url,
            static_dir=static_dir,
            distillation_require_manual_approval=distillation_require_manual_approval,
        )
        run_migrations(settings.database_url, migrations_dir=settings.migrations_dir)
        engine = create_db_engine(settings.database_url)
        try:
            ensure_bootstrap_state(engine, settings)
            ensure_builtin_roles(engine)
        finally:
            engine.dispose()
        return settings, db_path

    return _factory


@pytest.fixture
def static_dist_factory(tmp_path: Path) -> Callable[..., Path]:
    """Return a factory creating a built Vite static directory with build-meta.json."""

    def _factory(
        *,
        subdir: str = "dist",
        app_version: str = "0.1.0",
        git_sha: str = "abc1234",
        bundle_hash: str = "deadbeef1234",
        corrupt_manifest: bool = False,
    ) -> Path:
        dist_dir = tmp_path / subdir
        assets_dir = dist_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        (assets_dir / "index-1234.js").write_text("console.log('semantica');", encoding="utf-8")
        (dist_dir / "index.html").write_text(
            "<!doctype html><html><head><title>Semantica</title></head>"
            "<body><div id='root'></div></body></html>",
            encoding="utf-8",
        )
        manifest_path = dist_dir / "build-meta.json"
        if corrupt_manifest:
            manifest_path.write_text("{not-valid-json", encoding="utf-8")
        else:
            manifest_path.write_text(
                json.dumps(
                    {
                        "app_version": app_version,
                        "git_sha": git_sha,
                        "build_id": f"{app_version}+{git_sha}",
                        "bundle_hash": bundle_hash,
                        "built_at": "2026-12-14T00:00:00Z",
                        "entry_files": ["assets/index-1234.js"],
                    }
                ),
                encoding="utf-8",
            )
        return dist_dir

    return _factory
