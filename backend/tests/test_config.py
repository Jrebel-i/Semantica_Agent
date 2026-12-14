"""Tests for strict configuration validation."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from semantica_agent.config import Settings


def test_valid_settings_computes_build_id() -> None:
    settings = Settings(
        app_env="test",
        app_version="0.2.0",
        git_sha="deadbeef",
        database_url="sqlite:///./local_test.sqlite3",
    )
    assert settings.resolved_build_id == "0.2.0+deadbeef"
    assert settings.database_scheme == "sqlite"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"app_env": "unknown_env", "database_url": "sqlite:///./a.db"},
        {"app_env": "test", "database_url": ""},
        {"app_env": "test", "database_url": "   "},
        {"app_env": "test", "database_url": "mysql://user:pass@localhost/db"},
        {"app_env": "test", "database_url": "sqlite:///./a.db", "port": 0},
        {"app_env": "test", "database_url": "sqlite:///./a.db", "port": 70000},
        {"app_env": "production"},
        {
            "app_env": "production",
            "database_url": "postgresql+psycopg://u:p@localhost:5432/db",
        },
        {"app_env": "test", "database_url": "sqlite:///./a.db", "app_version": "   "},
    ],
)
def test_invalid_settings_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(**kwargs)  # type: ignore[arg-type]


def test_require_static_dir_rejects_missing_directory(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    with pytest.raises(ValidationError):
        Settings(
            app_env="test",
            database_url="sqlite:///./a.db",
            static_dir=missing,
            require_static_dir=True,
        )
