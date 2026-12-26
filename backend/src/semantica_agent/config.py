"""Application configuration with strict validation."""

import json
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from semantica_agent.request_budget import ModelBudget

DTB_DATA_SOURCES = {"presto": "presto-emr", "doris": "doris_ai"}
ALLOWED_DATABASE_SCHEMES = frozenset(
    {"postgresql", "postgresql+psycopg", "sqlite", "sqlite+pysqlite"}
)
ALLOWED_REDIS_SCHEMES = frozenset({"redis", "rediss"})
DEV_DEFAULT_DATABASE_URL = "sqlite:///./semantica_dev.sqlite3"
DEV_DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"
DEV_DEFAULT_AUTH_SECRET = "dev-only-change-before-staging-or-prod-32bytes"
ZONE_A_ACTIVE_CALL_GRACE_SECONDS = 60


def zone_a_active_horizon_seconds(timeout_seconds: int) -> int:
    return timeout_seconds + ZONE_A_ACTIVE_CALL_GRACE_SECONDS


def synthesis_lease_seconds(timeout_seconds: int) -> int:
    return max(120, zone_a_active_horizon_seconds(timeout_seconds))


class RunnerImage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    agent_id: str
    npm_package: str
    pinned_version: str
    protocol_family: Literal["pi_rpc", "anthropic_claude", "openai_codex"]
    image: str = Field(pattern=r"^[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}$")

    def build(self):
        return dict(
            npm_package=self.npm_package,
            pinned_version=self.pinned_version,
            protocol_family=self.protocol_family,
            image_digest=self.image.partition("@")[2],
        )


class ChatSandboxSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    context: str
    namespace: str
    app_namespace: str
    image: str = Field(pattern=r"^[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}$")
    runner_images: tuple[RunnerImage, ...] = ()

    @model_validator(mode="after")
    def distinct_images(self):
        images = (self.image, *(i.image for i in self.runner_images))
        if len({i.partition("@")[2] for i in images}) != len(images):
            raise ValueError("Runner image digests must be unique")
        return self

    def images(self) -> tuple[RunnerImage, ...]:
        default = RunnerImage(
            agent_id="pi",
            npm_package="@mariozechner/pi-coding-agent",
            pinned_version="0.52.3",
            protocol_family="pi_rpc",
            image=self.image,
        )
        return (default, *self.runner_images)

    def resolve(self, agent_id, build):
        for entry in self.images():
            if entry.agent_id == agent_id and entry.build() == build:
                return entry.image
        return None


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
    builder_database_url: str | None = Field(default=None, repr=False, exclude=True)
    redis_url: str = DEV_DEFAULT_REDIS_URL
    job_lease_seconds: int = Field(default=30, ge=5, le=3600)
    job_default_max_attempts: int = Field(default=3, ge=1, le=10)
    build_strict_isolation: bool = False
    distillation_require_manual_approval: bool = False
    zone_a_partial_quarantine_enabled: bool = False
    stage2_partial_quarantine_enabled: bool = False
    auth_secret_key: str = Field(default=DEV_DEFAULT_AUTH_SECRET, min_length=32)
    session_ttl_seconds: int = Field(default=28800, ge=60, le=604800)
    static_dir: Path | None = None
    migrations_dir: Path | None = None
    require_static_dir: bool = False
    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8000, ge=1, le=65535)
    dingtalk_client_id: str | None = None
    dingtalk_client_secret: str | None = None
    dingtalk_redirect_uri: str | None = None
    dingtalk_allowed_redirect_uris: str = ""
    dingtalk_allowed_corp_ids: str = ""
    dingtalk_state_ttl_seconds: int = Field(default=600, ge=30, le=1800)
    dingtalk_oauth_authorize_url: str = Field(
        default="https://login.dingtalk.com/oauth2/auth", min_length=1
    )
    dingtalk_api_base_url: str = Field(default="https://api.dingtalk.com", min_length=1)
    credential_master_keys: str = ""
    credential_active_key_version: str = Field(default="v1", min_length=1, max_length=32)
    default_litellm_base_url: str = Field(
        default="https://litellm-gateway.internal.corp/v1", min_length=1
    )
    approved_litellm_base_urls: str = "https://litellm-gateway.internal.corp/v1"
    synthesis_map_batches_per_job: int = Field(default=6, ge=1, le=64)
    synthesis_auto_continue: bool = False
    synthesis_max_continuations: int = Field(default=16, ge=0, le=64)
    stage1_verification_protocol: Literal["legacy", "semantic_v2"] = "legacy"
    stage1_max_model_calls_per_task: int = Field(default=1024, ge=1, le=100_000)
    stage1_max_reserved_input_tokens: int = Field(default=16_000_000, ge=1024)
    stage1_max_reserved_output_tokens: int = Field(default=4_000_000, ge=256)
    stage1_max_model_calls_per_piece: int = Field(default=128, ge=1, le=10_000)
    stage1_max_repair_calls_per_piece: int = Field(default=24, ge=1, le=1000)
    stage2_verification_protocol: Literal["legacy", "semantic_v2"] = "legacy"
    platform_model_budgets: dict[str, ModelBudget] = Field(default_factory=dict)
    zone_a_model_budgets: dict[str, ModelBudget] = Field(default_factory=dict)
    zone_a_retry_low_effort_models: set[str] = Field(default_factory=set)
    zone_a_navigation_context: bool = False
    zone_a_migration_timeout_seconds: int = Field(default=180, ge=30, le=900)
    zone_a_disable_thinking_models: set[str] = Field(default_factory=set)
    llm_escalation_model: str | None = Field(default=None, min_length=1)
    llm_escalation_protocol: (
        Literal["openai_chat", "openai_responses", "anthropic_messages"] | None
    ) = None
    llm_escalation_reasoning_effort: Literal["low", "medium", "high"] | None = None
    llm_escalation_base_url: str | None = Field(default=None, min_length=1)
    llm_escalation_auth_mode: Literal["bearer", "x_api_key"] | None = None
    llm_escalation_anthropic_version: str | None = Field(default=None, min_length=1)
    llm_escalation_thinking_mode: Literal["adaptive", "disabled"] | None = None
    llm_escalation_stage1_task_cap: int = Field(default=0, ge=0, le=64)
    llm_escalation_stage2_run_cap: int = Field(default=0, ge=0, le=64)
    zone_a_max_batch_bytes: int | None = Field(default=None, ge=1024)
    zone_a_max_upload_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    zone_a_max_uncompressed_bytes: int = Field(
        default=30 * 1024 * 1024, ge=4096, le=200 * 1024 * 1024
    )
    skill_max_upload_bytes: int = Field(default=5 * 1024 * 1024, ge=4096, le=50 * 1024 * 1024)
    skill_max_uncompressed_bytes: int = Field(
        default=15 * 1024 * 1024, ge=8192, le=100 * 1024 * 1024
    )
    skill_max_files: int = Field(default=100, ge=1, le=500)
    skill_max_file_bytes: int = Field(default=1 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)
    dtb_gateway_base_url: str = Field(
        default="https://ai-gov-dtb.internal.invalid/api/v1/gateway/call/ai-dtb",
        min_length=1,
    )
    dtb_gateway_env: int = Field(default=2, ge=1, le=99)
    dtb_gateway_default_data_source: str = Field(
        default=DTB_DATA_SOURCES["presto"], min_length=1, max_length=32
    )
    dtb_pull_deadline_seconds: int = Field(default=300, ge=5, le=7200)
    dtb_pull_poll_interval_seconds: float = Field(default=0.5, ge=0.0, le=60.0)
    dtb_pull_max_sync_polls: int = Field(default=5, ge=1, le=200)
    dtb_approved_dim_index_sources: str = ""
    infra_allowed_host_patterns: str = ""
    infra_health_stale_seconds: int = Field(default=600, ge=10, le=86400)
    model_capability_stale_seconds: int = Field(default=3600, ge=10, le=604800)
    evaluation_user_id: str | None = Field(default=None, min_length=1, max_length=64)
    evaluation_gateway_env: int | None = Field(default=None, ge=1, le=99)
    evaluation_gateway_url: str | None = Field(default=None, min_length=1, max_length=512)
    evaluation_data_version: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$"
    )
    chat_model_timeout_seconds: int = Field(default=120, ge=1, le=300)
    chat_sandbox: ChatSandboxSettings | None = None
    runner_verifier_url: str | None = Field(default=None, max_length=512)
    zone_a_snapshot_root: Path | None = None
    query_result_root: Path | None = None
    query_result_ttl_seconds: int = Field(default=86400, ge=60, le=2592000)
    zone_c_git_root: Path | None = None

    @field_validator(
        "llm_escalation_model",
        "llm_escalation_base_url",
        "llm_escalation_anthropic_version",
        mode="before",
    )
    @classmethod
    def _normalize_escalation_optional_strings(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @model_validator(mode="after")
    def _validate_escalation_config(self) -> "Settings":
        if self.llm_escalation_base_url is not None:
            parsed = urlparse(self.llm_escalation_base_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("SEMANTICA_LLM_ESCALATION_BASE_URL must be a clean HTTP URL")
        caps_enabled = bool(
            self.llm_escalation_stage1_task_cap or self.llm_escalation_stage2_run_cap
        )
        option_enabled = any(
            value is not None
            for value in (
                self.llm_escalation_protocol,
                self.llm_escalation_reasoning_effort,
                self.llm_escalation_base_url,
                self.llm_escalation_auth_mode,
                self.llm_escalation_anthropic_version,
                self.llm_escalation_thinking_mode,
            )
        )
        if self.llm_escalation_model is None:
            if caps_enabled or option_enabled:
                raise ValueError("LLM escalation options require a model")
            return self
        if self.llm_escalation_protocol is None:
            raise ValueError("LLM escalation model and protocol are required when enabled")
        if self.llm_escalation_protocol == "anthropic_messages":
            if not self.llm_escalation_anthropic_version or self.llm_escalation_auth_mode is None:
                raise ValueError("Anthropic escalation requires anthropic version and auth mode")
            if self.llm_escalation_reasoning_effort is not None and (
                self.llm_escalation_thinking_mode != "adaptive"
            ):
                raise ValueError("Anthropic reasoning effort requires adaptive thinking")
        return self

    @property
    def escalation_enabled(self) -> bool:
        return bool(
            self.llm_escalation_model
            and self.llm_escalation_protocol
            and (self.llm_escalation_stage1_task_cap > 0 or self.llm_escalation_stage2_run_cap > 0)
        )

    @field_validator(
        "credential_master_keys",
        "approved_litellm_base_urls",
        "dtb_approved_dim_index_sources",
        "infra_allowed_host_patterns",
        mode="before",
    )
    @classmethod
    def _normalize_credential_csv_strings(cls, value: object) -> object:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator(
        "credential_active_key_version",
        "default_litellm_base_url",
        "dtb_gateway_base_url",
        "dtb_gateway_default_data_source",
        mode="before",
    )
    @classmethod
    def _strip_credential_required(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("must not be empty")
            return stripped
        return value

    @field_validator("dtb_gateway_default_data_source")
    @classmethod
    def _normalize_dtb_source(cls, value: str) -> str:
        return DTB_DATA_SOURCES.get(value.lower(), value)

    @field_validator(
        "dingtalk_client_id",
        "dingtalk_client_secret",
        "dingtalk_redirect_uri",
        "runner_verifier_url",
        mode="before",
    )
    @classmethod
    def _normalize_optional_dingtalk_strings(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator(
        "dingtalk_allowed_redirect_uris",
        "dingtalk_allowed_corp_ids",
        mode="before",
    )
    @classmethod
    def _normalize_dingtalk_csv_strings(cls, value: object) -> object:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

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

    @field_validator("redis_url")
    @classmethod
    def _validate_redis_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("redis_url must not be empty")
        parsed = urlparse(cleaned)
        if parsed.scheme not in ALLOWED_REDIS_SCHEMES:
            allowed = ", ".join(sorted(ALLOWED_REDIS_SCHEMES))
            raise ValueError(f"Unsupported redis scheme '{parsed.scheme}'. Allowed: {allowed}")
        return cleaned

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> "Settings":
        if self.build_id is None:
            self.build_id = f"{self.app_version}+{self.git_sha}"
        if self.app_env in {"staging", "production"} and self.database_scheme not in {
            "postgresql",
            "postgresql+psycopg",
        }:
            raise ValueError("SEMANTICA_DATABASE_URL must use PostgreSQL outside development/test")
        if (
            self.app_env in {"staging", "production"}
            and self.auth_secret_key == DEV_DEFAULT_AUTH_SECRET
        ):
            raise ValueError(
                "SEMANTICA_AUTH_SECRET_KEY must be explicitly set outside development/test"
            )
        if self.require_static_dir and (self.static_dir is None or not self.static_dir.is_dir()):
            raise ValueError("static_dir must point to an existing directory when required")
        if self.app_env in {"staging", "production"} and not self.credential_master_keys.strip():
            raise ValueError(
                "SEMANTICA_CREDENTIAL_MASTER_KEYS must be explicitly set outside development/test"
            )
        parsed_keks = self.parsed_credential_master_key_materials
        if self.credential_active_key_version not in parsed_keks:
            raise ValueError(
                f"Active credential key version '{self.credential_active_key_version}' "
                "is missing from SEMANTICA_CREDENTIAL_MASTER_KEYS"
            )
        return self

    @property
    def resolved_build_id(self) -> str:
        """Return canonical build identifier."""
        return self.build_id or f"{self.app_version}+{self.git_sha}"

    @property
    def database_scheme(self) -> str:
        """Return database scheme without credentials for safe diagnostics."""
        return urlparse(self.database_url).scheme

    @property
    def dingtalk_enabled(self) -> bool:
        """Return True when DingTalk OAuth client credentials and redirect URI are set."""
        return bool(
            self.dingtalk_client_id and self.dingtalk_client_secret and self.dingtalk_redirect_uri
        )

    @property
    def parsed_dingtalk_allowed_corp_ids(self) -> tuple[str, ...]:
        """Return normalized DingTalk enterprise corpId allowlist entries."""
        seen: list[str] = []
        for item in self.dingtalk_allowed_corp_ids.split(","):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
        return tuple(seen)

    @property
    def parsed_dingtalk_allowed_redirect_uris(self) -> tuple[str, ...]:
        """Return ordered unique registered callback URIs for DingTalk OAuth."""
        seen: list[str] = []
        candidates = (
            [self.dingtalk_redirect_uri] if self.dingtalk_redirect_uri else []
        ) + self.dingtalk_allowed_redirect_uris.split(",")
        for item in candidates:
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
        return tuple(seen)

    @property
    def parsed_credential_master_key_materials(self) -> dict[str, str]:
        """Parse versioned master key materials from JSON object or `v1:secret,v2:secret`."""
        raw = self.credential_master_keys.strip()
        result: dict[str, str] = {}
        if raw.startswith("{"):
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("SEMANTICA_CREDENTIAL_MASTER_KEYS JSON must be a version map")
            for ver, material in parsed.items():
                v = str(ver).strip()
                m = str(material).strip()
                if v and m:
                    result[v] = m
        elif raw:
            for item in raw.split(","):
                piece = item.strip()
                if not piece:
                    continue
                if ":" not in piece:
                    raise ValueError(
                        "SEMANTICA_CREDENTIAL_MASTER_KEYS entries must follow 'version:material'"
                    )
                ver, material = piece.split(":", 1)
                v = ver.strip()
                m = material.strip()
                if v and m:
                    result[v] = m
        if not result and self.app_env in {"development", "test"}:
            result["v1"] = f"dev-only-kek::{self.auth_secret_key}"
        return result

    @property
    def parsed_approved_litellm_base_urls(self) -> tuple[str, ...]:
        """Return normalized unique approved LiteLLM gateway base URLs."""
        seen: list[str] = []
        candidates = [self.default_litellm_base_url, *self.approved_litellm_base_urls.split(",")]
        for raw in candidates:
            cleaned = raw.strip().rstrip("/")
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
        return tuple(seen)

    @property
    def parsed_dtb_approved_dim_index_sources(self) -> tuple[str, ...]:
        """Return approved dimension index sources permitted for `sync_dim_index`."""
        seen: list[str] = []
        for raw in self.dtb_approved_dim_index_sources.split(","):
            cleaned = raw.strip()
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
        return tuple(seen)

    @property
    def resolved_zone_a_snapshot_root(self) -> Path:
        if self.zone_a_snapshot_root is not None:
            return self.zone_a_snapshot_root.expanduser()
        return self.resolved_zone_c_git_root.parent / ".zone_a_snapshots"

    @property
    def resolved_zone_c_git_root(self) -> Path:
        """Return base directory hosting per-project isolated Zone C Git repositories."""
        if self.zone_c_git_root is not None:
            return self.zone_c_git_root.expanduser()
        db_url = self.database_url.strip()
        if db_url.startswith("sqlite:///") and not db_url.startswith("sqlite:///:memory:"):
            raw_path = db_url.removeprefix("sqlite:///").split("?", 1)[0]
            if raw_path and raw_path != ":memory:":
                return Path(raw_path).resolve().parent / ".zone_c_git"
        return Path.cwd() / ".zone_c_git"

    @property
    def parsed_infra_allowed_host_patterns(self) -> tuple[str, ...]:
        """Return normalized host/suffix allowlist patterns for infra service endpoints."""
        seen: list[str] = []
        for raw in self.infra_allowed_host_patterns.split(","):
            cleaned = raw.strip().lower()
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
        return tuple(seen)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings instance."""
    return Settings()
