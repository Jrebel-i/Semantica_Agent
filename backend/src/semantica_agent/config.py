"""Application configuration with strict validation."""

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ALLOWED_DATABASE_SCHEMES = frozenset(
    {"postgresql", "postgresql+psycopg", "sqlite", "sqlite+pysqlite"}
)
DEV_DEFAULT_DATABASE_URL = "sqlite:///./semantica_dev.sqlite3"


class Settings(BaseSettings):
    """Runtime settings loaded from SEMANTICA_* environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="SEMANTICA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["development", "test", "staging", "production"] = "development"
    app_version: str = Field(default="0.1.0", min_length=1, max_length=64)
    git_sha: str = Field(default="dev", min_length=1, max_length=64)
    build_id: str | None = Field(default=None, max_length=128)
    database_url: str = DEV_DEFAULT_DATABASE_URL
    static_dir: Path | None = None
    migrations_dir: Path | None = None
    require_static_dir: bool = False
    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8000, ge=1, le=65535)

    @field_validator("app_version", "git_sha", mode="before")
    @classmethod
    def _strip_required_strings(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("must not be empty")
            return stripped
        return value

    @field_validator("build_id", mode="before")
    @classmethod
    def _normalize_optional_build_id(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("static_dir", "migrations_dir", mode="before")
    @classmethod
    def _normalize_optional_path(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return Path(stripped) if stripped else None
        return value

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("database_url must not be empty")
        parsed = urlparse(cleaned)
        if parsed.scheme not in ALLOWED_DATABASE_SCHEMES:
            allowed = ", ".join(sorted(ALLOWED_DATABASE_SCHEMES))
            raise ValueError(f"Unsupported database scheme '{parsed.scheme}'. Allowed: {allowed}")
        return cleaned

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> "Settings":
        if self.build_id is None:
            self.build_id = f"{self.app_version}+{self.git_sha}"
        if (
            self.app_env in {"staging", "production"}
            and self.database_url == DEV_DEFAULT_DATABASE_URL
        ):
            raise ValueError(
                "SEMANTICA_DATABASE_URL must be explicitly set outside development/test"
            )
        if self.require_static_dir and (self.static_dir is None or not self.static_dir.is_dir()):
            raise ValueError("static_dir must point to an existing directory when required")
        return self

    @property
    def resolved_build_id(self) -> str:
        """Return canonical build identifier."""
        return self.build_id or f"{self.app_version}+{self.git_sha}"

    @property
    def database_scheme(self) -> str:
        """Return database scheme without credentials for safe diagnostics."""
        return urlparse(self.database_url).scheme


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings instance."""
    return Settings()
