"""Zone B DTB metadata pull configuration, integrity gating, and resumable execution."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from itertools import batched, product
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import Engine, event, func, insert, or_, select, update
from sqlalchemy.orm import defer, load_only

from semantica_agent.config import Settings
from semantica_agent.core.envelope import project_row, strip_text
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import (
    begin_read_snapshot,
    create_session_factory,
    database_session,
    read_snapshot,
)
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PROJECT_DTB_PULL_KEY,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.models import AuthSession
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _as_utc,
    _format_utc,
    _utc_now,
    lock_grant_actor,
    lock_membership_writes,
    record_actor_audit,
    resolve_job_actor,
)
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse import delivery, publication
from semantica_agent.modules.warehouse.build_history import BuildStatus, build_history
from semantica_agent.modules.warehouse.gateway import (
    DownloadedArtifact,
    DtbGatewayClient,
    DtbGatewayError,
    PollQueryResult,
    build_metadata_tables_sql,
    build_metadata_tasks_sql,
    normalize_scope_entries,
)
from semantica_agent.modules.warehouse.lineage_parser import (
    _mark_visible_cycles,
    build_lineage_graph_view,
    edge_fields,
    parse_zone_b_lineage,
    unique_diagnostics,
)
from semantica_agent.modules.warehouse.models import (
    DtbPullBatch,
    DtbPullConfig,
    ZoneBLineageEdge,
    ZoneBTableSnapshot,
    ZoneBTaskSnapshot,
)
from semantica_agent.modules.warehouse.parser import (
    parse_zone_b_tables,
    row_coordinates,
    row_matches_scope,
)

PullBatchStatus = Literal[
    "submitted",
    "polling",
    "downloading",
    "succeeded",
    "failed",
    "needs_reconcile",
]

_RUNNING_PULL_STATUSES = ("submitted", "polling", "downloading")
_ACTIVE_PULL_STATUSES = (*_RUNNING_PULL_STATUSES, "needs_reconcile")


def _validation_error(message: str) -> AppError:
    return AppError.invalid("VALIDATION_ERROR", message)


def _batch_not_found(message: str = "批次不存在") -> AppError:
    return AppError.not_found("BATCH_NOT_FOUND", message)


@dataclass(frozen=True, slots=True)
class _CronSchedule:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]


def _parse_cron_field(
    raw: str, *, min_val: int, max_val: int, is_dow: bool = False
) -> frozenset[int]:
    """Parse a standard 5-field cron component (`*`, `*/n`, `a`, `a-b`, comma lists)."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Empty cron field")
    allowed: set[int] = set()
    for part in cleaned.split(","):
        step = 1
        base = part.strip()
        if "/" in base:
            base, step_str = base.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError("Cron step must be positive")
        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
        else:
            val = int(base)
            lo, hi = val, val
        if lo < min_val or hi > max_val or lo > hi:
            raise ValueError(f"Cron value out of bounds [{min_val}, {max_val}]")
        for candidate in range(lo, hi + 1, step):
            normalized = 0 if (is_dow and candidate == 7) else candidate
            allowed.add(normalized)
    if not allowed:
        raise ValueError("Empty cron match set")
    return frozenset(allowed)


@lru_cache(maxsize=128)
def parse_cron_expr(expr: str) -> _CronSchedule:
    """Validate and parse a 5-field cron expression."""
    fields = expr.strip().split()
    if len(fields) != 5:
        raise _validation_error("Cron expression must have exactly 5 space-separated fields")
    try:
        return _CronSchedule(
            minutes=_parse_cron_field(fields[0], min_val=0, max_val=59),
            hours=_parse_cron_field(fields[1], min_val=0, max_val=23),
            days=_parse_cron_field(fields[2], min_val=1, max_val=31),
            months=_parse_cron_field(fields[3], min_val=1, max_val=12),
            weekdays=_parse_cron_field(fields[4], min_val=0, max_val=7, is_dow=True),
        )
    except ValueError as exc:
        raise _validation_error(f"Invalid cron expression '{expr}': {exc}") from exc


def validate_timezone(tz_name: str) -> ZoneInfo:
    """Validate an IANA timezone name for schedule display and execution."""
    cleaned = tz_name.strip()
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise _validation_error(f"Unknown timezone '{tz_name}'") from exc


def _scheduled_day(schedule: _CronSchedule, local: datetime) -> bool:
    return (
        local.month in schedule.months
        and local.day in schedule.days
        and (local.weekday() + 1) % 7 in schedule.weekdays
    )


def cron_matches(schedule: _CronSchedule, local: datetime) -> bool:
    return (
        _scheduled_day(schedule, local)
        and local.hour in schedule.hours
        and local.minute in schedule.minutes
    )


def _sparse_slot(schedule: _CronSchedule, tz: ZoneInfo, start: datetime) -> datetime | None:
    """Enumerate scheduled wall minutes and verify the earliest real UTC occurrence."""
    end = best = start + timedelta(days=40)
    # UTC offsets are strictly less than one day. Include both boundary dates.
    for offset in range(-1, 42):
        day = start + timedelta(days=offset)
        if day.date() > best.date() + timedelta(days=1):
            break
        if not _scheduled_day(schedule, day):
            continue
        # Both folds can be real. Historical offsets can include seconds, so map
        # the endpoints of the local minute, rounding inward to UTC minutes.
        for hour, minute, fold, second in product(
            schedule.hours, schedule.minutes, (0, 1), (0, 59)
        ):
            wall = day.replace(hour=hour, minute=minute, second=second, tzinfo=tz, fold=fold)
            slot = wall.astimezone(UTC)
            if not second and slot.second:
                slot += timedelta(minutes=1)
            slot = slot.replace(second=0)
            if start <= slot < best and cron_matches(schedule, slot.astimezone(tz)):
                best = slot
    return best if best < end else None


def compute_next_cron_utc(expr: str, timezone_name: str, *, now: datetime | None = None) -> str:
    """Compute the next scheduled trigger timestamp in UTC ISO-8601 format."""
    schedule = parse_cron_expr(expr)
    tz = validate_timezone(timezone_name)
    base_utc = _utc_now(now).replace(second=0, microsecond=0) + timedelta(minutes=1)
    if len(schedule.hours) * len(schedule.minutes) <= 4 and 1 < base_utc.year < 9999:
        if cron_matches(schedule, base_utc.astimezone(tz)):
            return _format_utc(base_utc)
        if slot := _sparse_slot(schedule, tz, base_utc):
            return _format_utc(slot)
    else:
        # Dense schedules normally hit within minutes.
        for _ in range(40 * 24 * 60):
            if cron_matches(schedule, base_utc.astimezone(tz)):
                return _format_utc(base_utc)
            base_utc += timedelta(minutes=1)
    raise _validation_error(f"Cron expression '{expr}' has no trigger within 40 days")


def compute_scope_hash(
    catalog_whitelist: Sequence[str],
    *,
    settings: Settings,
    include_lineage: bool,
    sync_dim_index: bool,
    dim_index_source: str | None = None,
) -> str:
    """Compute deterministic SHA-256 hash of authorized pull scope & collection toggles."""
    canonical = {
        "source": [
            settings.dtb_gateway_base_url.rstrip("/"),
            settings.dtb_gateway_env,
            settings.dtb_gateway_default_data_source,
        ],
        "catalog_whitelist": sorted(set(catalog_whitelist)),
        "include_lineage": bool(include_lineage),
        "sync_dim_index": bool(sync_dim_index),
    }
    if sync_dim_index and dim_index_source:
        canonical["dim_index_source"] = dim_index_source
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_pagination_contiguous(
    pages_received: list[int] | int | None,
    pages_expected: int | None,
) -> tuple[bool, int]:
    """Verify page sequence has zero gaps or missing trailing pages."""
    if type(pages_expected) is not int or pages_expected < 1:
        return False, 0
    if isinstance(pages_received, list):
        count = len(pages_received)
        return count == pages_expected and all(
            type(page) is int and page == idx for idx, page in enumerate(pages_received, 1)
        ), count
    if type(pages_received) is int:
        return pages_received == pages_expected, pages_received
    return False, 0


def _verified_pages(
    poll: PollQueryResult, artifact: DownloadedArtifact
) -> tuple[bool, int, int | None]:
    expected = [n for n in (poll.pages_expected, artifact.pages_expected) if n is not None]
    reports = [v for v in (poll.pages_received, artifact.pages_received) if v is not None]
    if not expected and not reports:
        # Non-paginated metadata export. The SQL window covers the entire result
        # before the gateway applies limits. Require both independent totals too.
        size = len(artifact.rows)
        if (
            size
            and poll.completed
            and not poll.truncated
            and not artifact.truncated
            and type(poll.total_count) is type(artifact.total_count) is int
            and poll.total_count == artifact.total_count == size
            and all(
                str(row.get("dtb_row_no")) == str(n) and str(row.get("dtb_row_count")) == str(size)
                for n, row in enumerate(artifact.rows, 1)
            )
        ):
            return True, 1, 1
    if not expected or not reports or not _matches_reported_totals(expected[0], *expected):
        return False, 0, None
    total = expected.pop()
    for report in reports:
        ok, count = verify_pagination_contiguous(report, total)
        if not ok:
            return False, count, total
    return True, total, total


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


class CircuitBreakerDetail(BaseModel):
    metric: Literal["tables", "columns", "single_table_columns"]
    baseline_batch_id: str | None = None
    table_fqn: str | None = None
    before: int = Field(ge=0)
    after: int = Field(ge=0)
    max_drop_ratio: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_shape(self) -> CircuitBreakerDetail:
        if self.metric == "tables" and self.before == 0 and self.after == 0:
            if (
                self.baseline_batch_id is not None
                or self.table_fqn is not None
                or self.max_drop_ratio is not None
            ):
                raise ValueError("Empty snapshot circuit breaker must not include baseline fields")
            return self
        if (
            not self.baseline_batch_id
            or not re.fullmatch(r"[\w-]{1,64}", self.baseline_batch_id)
            or self.after >= self.before
            or self.max_drop_ratio is None
        ):
            raise ValueError("Drop circuit breaker requires baseline, decrease and threshold")
        if self.metric == "single_table_columns":
            if not self.table_fqn or not re.fullmatch(
                r"[\w-]+\.[\w-]+\.[\w-]+", self.table_fqn
            ):
                raise ValueError("single_table_columns requires valid three-part table_fqn")
        elif self.table_fqn is not None:
            raise ValueError("table_fqn is only allowed for single_table_columns")
        return self

    def safe_reason(self) -> str:
        if self.metric == "tables" and self.before == 0 and self.after == 0:
            return "tables=0"
        label = self.table_fqn if self.metric == "single_table_columns" else self.metric
        return (
            f"baseline={self.baseline_batch_id} {label}={self.before}->{self.after} "
            f"max_drop={self.max_drop_ratio}"
        )

    @classmethod
    def from_reason(cls, reason: str) -> CircuitBreakerDetail | None:
        if reason == "tables=0":
            return cls(metric="tables", before=0, after=0)
        match = re.fullmatch(
            r"baseline=([\w-]{1,64}) (tables|columns|[\w-]+\.[\w-]+\.[\w-]+)="
            r"([0-9]{1,19})->([0-9]{1,19}) max_drop=([0-9](?:\.[0-9]{1,20})?(?:e-[0-9]{1,3})?)",
            reason,
        )
        if not match:
            return None
        baseline, label, before, after, limit = match.groups()
        try:
            return cls(
                metric="single_table_columns" if "." in label else label,
                baseline_batch_id=baseline,
                table_fqn=label if "." in label else None,
                before=int(before),
                after=int(after),
                max_drop_ratio=float(limit),
            )
        except (ValidationError, ValueError):
            return None


class DtbIntegrityChecks(BaseModel):
    """Per-batch integrity & authorization checks required before staging Zone B snapshot."""

    business_status_ok: bool = False
    attachment_complete: bool = False
    pagination_contiguous: bool = False
    total_count_matched: bool = False
    scope_authorized: bool = False
    circuit_breaker_reason: str | None = None
    circuit_breaker_detail: CircuitBreakerDetail | None = None
    total_columns: int | None = None
    snapshot_immutable_staged: bool = False

    @model_validator(mode="before")
    @classmethod
    def recover_legacy_detail(cls, data):
        if not isinstance(data, dict):
            return data
        detail: CircuitBreakerDetail | None = None
        raw_detail = data.get("circuit_breaker_detail")
        if raw_detail is not None:
            try:
                detail = CircuitBreakerDetail.model_validate(raw_detail)
            except (ValidationError, TypeError, ValueError):
                detail = None
        reason = data.get("circuit_breaker_reason")
        safe_reason: str | None = None
        if isinstance(reason, str):
            if re.fullmatch(r"删除候选 [0-9]+ 张，超过上限 [0-9]+", reason):
                safe_reason = reason
            elif parsed := CircuitBreakerDetail.from_reason(reason):
                if detail is None:
                    detail = parsed
                safe_reason = reason
        if safe_reason is None and detail is not None:
            safe_reason = detail.safe_reason()
        return {
            **data,
            "circuit_breaker_detail": detail,
            "circuit_breaker_reason": safe_reason,
        }


class DeliveryPolicy(BaseModel):
    max_deletions: int = Field(default=0, ge=0)
    max_table_drop_ratio: float = Field(default=0.10, ge=0, le=1, strict=True)
    max_column_drop_ratio: float = Field(default=0.15, ge=0, le=1, strict=True)
    max_single_table_column_drop_ratio: float = Field(default=0.50, ge=0, le=1, strict=True)
    auto_deliver_and_publish: bool = Field(default=True, strict=True)


class DtbPullConfigItem(DeliveryPolicy):
    """Serialized project-level DTB pull configuration & schedule state."""

    project_id: str
    enabled: bool
    cron_expr: str
    timezone: str
    current_batch_id: str | None
    scope_epoch: int
    scope_approval_required: bool = False
    next_trigger_at_utc: str | None = None
    catalog_whitelist: list[str] = Field(default_factory=list)
    include_lineage: bool
    sync_dim_index: bool
    dim_index_source: str | None = None
    approved_dim_index_sources: list[str] = Field(default_factory=list)
    scope_hash: str
    pull_key_bound: bool
    pull_key_masked: str | None = None
    gateway_base_url: str
    updated_at_utc: str


class UpdateDtbPullConfigInput(DeliveryPolicy):
    """Payload for PUT /api/v1/builds/{project_id}/dtb-pull/config."""

    confirm_scope_change: bool = False
    enabled: bool = False
    cron_expr: str = Field(default="0 2 * * *", min_length=9, max_length=64)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    catalog_whitelist: list[str] = Field(min_length=1, max_length=64)
    include_lineage: bool = True
    sync_dim_index: bool = False
    dim_index_source: str | None = Field(default=None, max_length=128)

    _strip_fields = field_validator("cron_expr", "timezone", "dim_index_source", mode="before")(
        strip_text
    )


class TriggerDtbPullInput(BaseModel):
    """Optional overrides when manually triggering a DTB metadata pull."""

    reason: str = Field(default="manual_trigger", max_length=200)


class ResumeDtbPullBatchInput(BaseModel):
    """Payload for POST /api/v1/builds/{project_id}/dtb-pull/batches/{batch_id}/resume."""

    reconcile_action: Literal["continue_poll", "mark_failed_to_retry"] = "continue_poll"


class DtbPullBatchItem(BaseModel):
    """Serialized pull batch including query keys, counts, integrity, and failure stage."""

    batch_id: str
    project_id: str
    trigger_mode: str
    triggered_by_user_id: str
    status: PullBatchStatus
    current_stage: str
    failure_stage: str | None = None
    failure_category: str | None = None
    manual_recovery_allowed: bool = False
    error_code: str | None = None
    error_message: str | None = None
    catalog_whitelist: list[str] = Field(default_factory=list)
    include_lineage: bool = True
    scope_hash: str
    scope_changed: bool
    deletion_inference_allowed: bool
    table_query_key: str | None = None
    task_query_key: str | None = None
    table_row_count: int
    table_expected_total: int | None = None
    table_pages_received: int
    table_pages_expected: int | None = None
    task_row_count: int
    task_expected_total: int | None = None
    task_pages_received: int
    task_pages_expected: int | None = None
    table_artifact_sha256: str | None = None
    table_artifact_bytes: int
    task_artifact_sha256: str | None = None
    task_artifact_bytes: int
    manifest_sha256: str | None = None
    changed_tables: list[str] = Field(default_factory=list)
    deletion_candidates: list[str] = Field(default_factory=list)
    build_job_id: str | None = None
    build_task_id: str | None = None
    build_release_id: str | None = None
    build_is_current: bool = False
    build_error_code: str | None = None
    changed_table_count: int
    table_fqns: list[str] = Field(default_factory=list)
    integrity_checks: DtbIntegrityChecks
    snapshot_status: str
    build_status: Literal[
        "not_triggered",
        "pending_dispatch",
        "queued",
        "running",
        "published",
        "failed",
        "superseded",
        "paused",
        "unchanged",
    ]
    deadline_at_utc: str
    started_at_utc: str
    finished_at_utc: str | None = None


class DtbPullOverviewData(BaseModel):
    """Response payload for GET /api/v1/builds/{project_id}/dtb-pull."""

    project_id: str
    project_name: str
    project_type: str
    config: DtbPullConfigItem
    latest_collection_batch: DtbPullBatchItem | None = None
    items: list[DtbPullBatchItem] = Field(default_factory=list)
    total: int
    page: int
    page_size: int
    total_pages: int = 0
    active_batch_id: str | None = None
    latest_succeeded_batch_id: str | None = None


def _require_warehouse_project(
    session, project_id: str, *, archived_message: str | None = None
) -> Project:
    proj = session.scalar(select(Project).where(Project.project_id == project_id))
    if proj is None:
        raise AppError.not_found("PROJECT_NOT_FOUND", f"Project '{project_id}' was not found")
    if proj.project_type != "warehouse":
        raise AppError.invalid(
            "PROJECT_NO_WAREHOUSE_ZONE",
            f"Project '{project_id}' is knowledge_only and does not support Zone B DTB pulls",
        )
    if archived_message is not None and proj.status != "active":
        raise AppError.conflict("PROJECT_ARCHIVED", archived_message)
    return proj


def _ensure_default_config(
    session,  # type: ignore[no-untyped-def]
    project_id: str,
    *,
    settings: Settings,
    ts: datetime,
) -> DtbPullConfig:
    cfg = session.get(DtbPullConfig, project_id)
    if cfg is not None:
        return cfg
    default_wl = ["hive"]
    cfg = DtbPullConfig(
        project_id=project_id,
        enabled=False,
        cron_expr="0 2 * * *",
        timezone="UTC",
        catalog_whitelist_json=json.dumps(default_wl),
        include_lineage=True,
        sync_dim_index=False,
        dim_index_source=None,
        scope_hash=compute_scope_hash(
            default_wl, settings=settings, include_lineage=True, sync_dim_index=False
        ),
        updated_by_user_id=None,
        created_at=ts,
        updated_at=ts,
    )
    session.add(cfg)
    session.flush()
    return cfg


def _project_pull_key(engine, settings, project_id):
    """Manual and scheduled pulls always use the project credential."""
    return resolve_credential_secret(
        engine,
        settings,
        owner_type="project",
        owner_id=project_id,
        purpose=PURPOSE_PROJECT_DTB_PULL_KEY,
    )


def _pull_key_preview(project_id: str):
    return select(Credential.masked_preview).where(
        Credential.owner_type == "project",
        Credential.owner_id == project_id,
        Credential.purpose == PURPOSE_PROJECT_DTB_PULL_KEY,
    )


def _source_allowed(cfg: DtbPullConfig, settings: Settings) -> bool:
    return (
        not cfg.sync_dim_index
        or cfg.dim_index_source in settings.parsed_dtb_approved_dim_index_sources
    )


def _scope(cfg: DtbPullConfig, settings: Settings) -> tuple[list[str], bool]:
    try:
        if not _source_allowed(cfg, settings):
            return [], False
        raw = json.loads(cfg.catalog_whitelist_json)
        if not isinstance(raw, list) or not raw or not all(isinstance(entry, str) for entry in raw):
            return [], False
        whitelist = normalize_scope_entries(raw)
        expected = compute_scope_hash(
            whitelist,
            settings=settings,
            include_lineage=cfg.include_lineage,
            sync_dim_index=cfg.sync_dim_index,
            dim_index_source=cfg.dim_index_source,
        )
        valid = expected == cfg.scope_hash and cfg.approved_scope_hash in (None, expected)
        return whitelist, bool(whitelist) and valid
    except (ValueError, TypeError, DtbGatewayError):
        return [], False


def _serialize_config(
    session,
    cfg: DtbPullConfig,
    settings: Settings,
    *,
    pull_key_masked: str | None,
    ts: datetime,
    archived: bool = False,
    next_utc: str | None = None,
) -> DtbPullConfigItem:
    wl, valid_scope = _scope(cfg, settings)
    if cfg.enabled and not archived and next_utc is None:
        next_utc = compute_next_cron_utc(cfg.cron_expr, cfg.timezone, now=ts)
    return project_row(
        DtbPullConfigItem,
        cfg,
        current_batch_id=delivery.current_batch_id(session, cfg),
        scope_approval_required=not valid_scope,
        next_trigger_at_utc=next_utc,
        catalog_whitelist=wl,
        approved_dim_index_sources=list(settings.parsed_dtb_approved_dim_index_sources),
        pull_key_bound=pull_key_masked is not None,
        pull_key_masked=pull_key_masked,
        gateway_base_url=settings.dtb_gateway_base_url,
        updated_at_utc=_format_utc(cfg.updated_at),
    )


def _serialize_batch(
    row: DtbPullBatch, *, cfg=None, latest=None, settings=None, build=None, session=None
) -> DtbPullBatchItem:
    if row.build_job_id and build is None:
        cfg = cfg or session.get(DtbPullConfig, row.project_id)
        build = build_history(session, cfg, [row])[row.batch_id]
    scope_obj = _safe_json_loads(row.scope_snapshot_json, {})
    checks_obj = _safe_json_loads(row.integrity_checks_json, {})
    checks = DtbIntegrityChecks(**checks_obj)
    fqns = _safe_json_loads(row.table_fqns_json, [])
    try:
        changes = json.loads(row.changes_json or "{}")
        if row.manifest_sha256 and (
            not isinstance(changes, dict)
            or not all(
                isinstance(changes.get(key), list)
                and all(isinstance(name, str) for name in changes[key])
                for key in ("changed", "removed")
            )
        ):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise AppError.conflict("DTB_DIFF_INVALID", "批次差异记录损坏，请重新核对") from exc
    return project_row(
        DtbPullBatchItem,
        row,
        **asdict(build or BuildStatus()),
        manual_recovery_allowed=bool(
            cfg
            and row.batch_id == latest
            and row.status == "succeeded"
            and row.snapshot_status == "staged_readonly"
            and not row.error_code
            and not row.failure_category
            and row.manifest_sha256
            and fqns
            and not cfg.baseline_pending
            and cfg.approved_scope_hash == cfg.scope_hash == row.scope_hash
            and scope_obj.get("scope_epoch", 1) == cfg.scope_epoch
            and (
                not cfg.auto_deliver_and_publish
                or (
                    settings.resolved_zone_a_snapshot_root / "zone_b" / row.manifest_sha256
                ).is_dir()
            )
        ),
        catalog_whitelist=[str(x) for x in scope_obj.get("catalog_whitelist", [])],
        include_lineage=bool(scope_obj.get("include_lineage", True)),
        changed_tables=changes.get("changed", []),
        deletion_candidates=changes.get("removed", []),
        table_fqns=[str(x) for x in fqns],
        integrity_checks=checks,
        error_message=(
            checks.circuit_breaker_reason
            if row.failure_category == "circuit_breaker"
            or row.error_code == "CIRCUIT_BREAKER_TRIGGERED"
            else row.error_message
        ),
        deadline_at_utc=_format_utc(row.deadline_at),
        started_at_utc=_format_utc(row.started_at),
        finished_at_utc=_format_utc(row.finished_at) if row.finished_at is not None else None,
    )


def _history_page(session, cfg, page, size):
    """Read global counters and a bounded page from one database snapshot."""
    batch = DtbPullBatch
    history = (
        select(batch.batch_id, batch.status, batch.created_at)
        .filter_by(project_id=cfg.project_id, scope_hash=cfg.scope_hash)
        .cte()
    )
    h = history.c
    ids = select(h.batch_id).order_by(h.created_at.desc(), h.batch_id.desc())
    summary = (
        select(
            func.count().label("total"),
            ids.where(h.status.in_(_ACTIVE_PULL_STATUSES))
            .limit(1)
            .scalar_subquery()
            .label("active"),
            ids.where(h.status == "succeeded").limit(1).scalar_subquery().label("latest"),
            _pull_key_preview(cfg.project_id).scalar_subquery().label("preview"),
        )
        .select_from(history)
        .subquery()
    )
    requested = ids.offset(min((page - 1) * size, 2**63 - 1)).limit(size)
    # Later pages also fetch the newest collection first, even beyond the last page.
    selected = batch.batch_id.in_(requested)
    if page > 1:
        selected |= batch.batch_id == ids.limit(1).scalar_subquery()
    return session.execute(
        select(summary, batch)
        .outerjoin_from(summary, batch, selected)
        .options(*publication.BATCH_SUMMARY)
        .order_by(batch.created_at.desc(), batch.batch_id.desc())
    ).all()


def get_dtb_pull_overview(
    engine: Engine,
    settings: Settings,
    project_id: str,
    *,
    actor: SessionData,
    page: int = 1,
    page_size: int = 10,
    now: datetime | None = None,
) -> DtbPullOverviewData:
    """Return project DTB pull schedule config and paginated batch history."""
    require_permission(actor, "builds:manage", project_id=project_id)
    if page < 1 or page > 2_147_483_647:
        raise _validation_error("page must be between 1 and 2147483647")
    if page_size < 1 or page_size > 100:
        raise _validation_error("page_size must be between 1 and 100")
    ts = _utc_now(now)

    with database_session(
        engine, "Database dependency unavailable while loading DTB pull overview"
    ) as session:
        begin_read_snapshot(session)
        proj = _require_warehouse_project(session, project_id)
        cfg = session.get(DtbPullConfig, project_id)
        if cfg is None:
            # Only the first visit needs a write. Recheck after any concurrent initialization.
            session.rollback()
            publication.lock_project(session, project_id)
            proj = _require_warehouse_project(session, project_id)
            cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
        rows = _history_page(session, cfg, page, page_size)
        total, active_batch, latest_ok, pull_masked, _ = rows[0]
        config = _serialize_config(
            session,
            cfg,
            settings,
            pull_key_masked=pull_masked,
            ts=ts,
            archived=proj.status != "active",
        )
        batches = [batch for *_, batch in rows if batch is not None]
        builds = build_history(session, cfg, batches, current_bid=config.current_batch_id)
        session.commit()

    items = [
        _serialize_batch(
            batch, cfg=cfg, latest=latest_ok, settings=settings, build=builds.get(batch.batch_id)
        )
        for batch in batches
    ]
    total_pages = (total + page_size - 1) // page_size if total > 0 else 0
    return DtbPullOverviewData(
        project_id=proj.project_id,
        project_name=proj.name,
        project_type=proj.project_type,
        config=config,
        latest_collection_batch=items[0] if items else None,
        items=items if page == 1 else items[1:],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        active_batch_id=active_batch,
        latest_succeeded_batch_id=latest_ok,
    )


def update_dtb_pull_config(
    engine: Engine,
    settings: Settings,
    project_id: str,
    payload: UpdateDtbPullConfigInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> DtbPullConfigItem:
    """Update DTB pull schedule, scope whitelist, lineage, and dim-index toggles."""
    require_permission(actor, "builds:manage", project_id=project_id)
    try:
        cleaned_whitelist = normalize_scope_entries(payload.catalog_whitelist)
    except DtbGatewayError as exc:
        raise AppError.invalid(exc.code, exc.message) from exc

    if not cleaned_whitelist:
        raise _validation_error(
            "catalog_whitelist must include at least one catalog or catalog.database"
        )
    parse_cron_expr(payload.cron_expr)
    validate_timezone(payload.timezone)

    approved_sources = settings.parsed_dtb_approved_dim_index_sources
    source = (payload.dim_index_source or "").strip()
    if payload.sync_dim_index and (not source or source not in approved_sources):
        raise AppError.invalid(
            "DIM_INDEX_SOURCE_NOT_APPROVED",
            "sync_dim_index can only be enabled with an approved enumeration/dimension "
            "index source configured by platform admin",
        )

    ts = _utc_now(now)
    next_utc = (
        compute_next_cron_utc(payload.cron_expr, payload.timezone, now=ts)
        if payload.enabled
        else None
    )
    new_scope_hash = compute_scope_hash(
        cleaned_whitelist,
        settings=settings,
        include_lineage=payload.include_lineage,
        sync_dim_index=payload.sync_dim_index,
        dim_index_source=source,
    )

    with database_session(
        engine, "Database dependency unavailable while saving DTB pull config"
    ) as session:
        publication.lock_project(session, project_id)
        proj = _require_warehouse_project(
            session,
            project_id,
            archived_message=(
                f"Project '{project_id}' is archived; DTB pull updates are suspended"
            ),
        )
        cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
        old_scope_hash = cfg.scope_hash
        previous = publication.latest_pull(session, project_id, summary=True)
        if new_scope_hash != old_scope_hash and session.scalar(
            select(DtbPullBatch.batch_id).where(
                DtbPullBatch.project_id == project_id, DtbPullBatch.status == "needs_reconcile"
            )
        ):
            raise AppError.conflict("BUILD_QUEUE_LOCKED", "请先核对提交结果未知的批次，再调整范围")
        if (
            (previous or not _scope(cfg, settings)[1])
            and new_scope_hash != old_scope_hash
            and not payload.confirm_scope_change
        ):
            raise AppError.conflict(
                "SCOPE_CONFIRMATION_REQUIRED", "授权范围变更，需要确认后重新建立全量基线"
            )
        if old_scope_hash != new_scope_hash:
            cfg.scope_epoch += 1
            cfg.current_batch_id = None
            proj.b_table_count = 0
            cfg.baseline_pending = previous is not None
            # A worker using superseded scope must lose its right to commit immediately.
            session.execute(
                update(DtbPullBatch)
                .where(
                    DtbPullBatch.project_id == project_id,
                    DtbPullBatch.status.in_(_RUNNING_PULL_STATUSES),
                )
                .values(
                    status="failed",
                    snapshot_status="rejected",
                    failure_stage="verify_integrity",
                    failure_category="scope_changed",
                    error_code="SCOPE_CHANGED",
                    error_message="授权范围已变化",
                    execution_id=None,
                    execution_until=None,
                    finished_at=ts,
                    updated_at=ts,
                )
            )

        cfg.approved_scope_hash = new_scope_hash
        # Older clients omit these settings. Keep the project's saved delivery policy.
        for name in payload.model_fields_set & DeliveryPolicy.model_fields.keys():
            setattr(cfg, name, getattr(payload, name))
        cfg.enabled = payload.enabled
        cfg.cron_expr = payload.cron_expr
        cfg.timezone = payload.timezone
        cfg.catalog_whitelist_json = json.dumps(cleaned_whitelist)
        cfg.include_lineage = payload.include_lineage
        cfg.sync_dim_index = payload.sync_dim_index
        cfg.dim_index_source = source or None
        cfg.scope_hash = new_scope_hash
        cfg.updated_by_user_id = actor.user.user_id
        cfg.updated_at = ts

        action_name = (
            "dtb_pull_scope_changed"
            if old_scope_hash != new_scope_hash
            else "dtb_pull_config_updated"
        )
        record_actor_audit(
            session,
            actor,
            action=action_name,
            outcome="success",
            request_id=request_id,
            now=ts,
            reason_code=f"project={project_id};scope_hash={new_scope_hash[:12]}",
        )
        saved = _serialize_config(
            session,
            cfg,
            settings,
            pull_key_masked=session.scalar(_pull_key_preview(project_id)),
            ts=ts,
            next_utc=next_utc,
        )
        session.commit()
        return saved


def _mark_batch_failed(
    session,  # type: ignore[no-untyped-def]
    batch: DtbPullBatch,
    *,
    stage: str,
    category: str,
    code: str,
    message: str,
    ts: datetime,
    checks: DtbIntegrityChecks | None = None,
) -> None:
    batch.status = "failed"
    batch.current_stage = stage
    batch.failure_stage = stage
    batch.failure_category = category
    batch.error_code = code
    batch.error_message = message
    batch.deletion_inference_allowed = False
    batch.snapshot_status = "rejected"
    if checks is not None:
        batch.integrity_checks_json = json.dumps(checks.model_dump())
    batch.finished_at = ts
    batch.updated_at = ts
    session.commit()


def _reject_changed_scope(session, batch, ts, message):
    _mark_batch_failed(
        session,
        batch,
        stage="verify_integrity",
        category="scope_changed",
        code="SCOPE_CHANGED",
        message=message,
        ts=ts,
    )
    return _serialize_batch(batch)


def _matches_reported_totals(count: int, *totals: int | None) -> bool:
    # Poll and download may each omit the total, but at least one must attest it.
    supplied = [n for n in totals if n is not None]
    return bool(supplied) and all(type(n) is int and n == count for n in supplied)


_snapshot_json = json.JSONEncoder(ensure_ascii=False).encode


@lru_cache(maxsize=8)
def _snapshot_columns(model, record):
    """Only the schema is shared across rows, never parsed data or encoded values."""
    names = (f.name for f in fields(record) if f.name != "field_diffs")
    return tuple(
        (name, name + "_json" if hasattr(model, name + "_json") else name) for name in names
    )


def _snapshot_fields(model, parsed):
    return {
        dst: getattr(parsed, src) if src == dst else _snapshot_json(getattr(parsed, src))
        for src, dst in _snapshot_columns(model, type(parsed))
    }


def _insert_snapshots(session, model, rows):
    statement = insert(model).execution_options(render_nulls=True)
    for group in batched(rows, 512):
        session.execute(statement, list(group))


def _save_lineage(session, snapshot, lineage):
    # Foreign keys require tasks first. Keep both streams in the owning transaction.
    ids = {t.task_identity_key: f"zbtsk_{uuid4().hex[:12]}" for t in lineage.tasks}
    tasks = (
        dict(
            **snapshot,
            snapshot_task_id=ids[t.task_identity_key],
            **_snapshot_fields(ZoneBTaskSnapshot, t),
        )
        for t in lineage.tasks
    )
    _insert_snapshots(session, ZoneBTaskSnapshot, tasks)
    edges = (
        dict(
            **snapshot,
            edge_id=f"zbedg_{uuid4().hex[:12]}",
            snapshot_task_id=ids.get(e.task_identity_key or ""),
            **edge_fields(e),
            proves_join_key_uniqueness=False,
            proves_synonym_field=False,
            proves_online_join=False,
        )
        for e in lineage.edges
    )
    _insert_snapshots(session, ZoneBLineageEdge, edges)


def _advance_dtb_pull_batch(
    engine: Engine,
    settings: Settings,
    gateway_client: DtbGatewayClient,
    *,
    batch_id: str,
    agent_key: str | None,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
    close_expired_only: bool = False,
) -> DtbPullBatchItem:
    # Serialize resumes without keeping a database transaction open across the gateway.
    factory = create_session_factory(engine)
    ts = _utc_now(now)
    with factory.begin() as session:
        execution_id = uuid4().hex
        until = ts + timedelta(seconds=45 + settings.dtb_pull_poll_interval_seconds)
        claimed = session.execute(
            update(DtbPullBatch)
            .where(
                DtbPullBatch.batch_id == batch_id,
                DtbPullBatch.status.in_(_RUNNING_PULL_STATUSES),
                (DtbPullBatch.execution_until.is_(None)) | (DtbPullBatch.execution_until <= ts),
            )
            .values(execution_until=until, execution_id=execution_id)
            .execution_options(synchronize_session=False)
        )
        if not claimed.rowcount:
            batch = session.get(DtbPullBatch, batch_id, options=publication.BATCH_SUMMARY)
            if not batch:
                raise _batch_not_found()
            return _serialize_batch(batch, session=session)
    try:
        return _execute_pull(
            engine,
            settings,
            gateway_client,
            batch_id=batch_id,
            execution_id=execution_id,
            agent_key=agent_key,
            actor=actor,
            request_id=request_id,
            now=now,
            close_expired_only=close_expired_only,
        )
    finally:
        with factory.begin() as session:
            session.execute(
                update(DtbPullBatch)
                .where(DtbPullBatch.batch_id == batch_id, DtbPullBatch.execution_id == execution_id)
                .values(execution_until=None, execution_id=None)
            )


def _execute_pull(
    engine: Engine,
    settings: Settings,
    gateway_client: DtbGatewayClient,
    *,
    execution_id: str,
    batch_id: str,
    agent_key: str | None,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
    close_expired_only: bool = False,
) -> DtbPullBatchItem:
    """Execute submit -> persist key -> poll -> download -> integrity checks cleanly."""
    ts = _utc_now(now)

    with database_session(engine) as session:
        # Load persisted attachments only when resuming a batch that reaches staging.
        batch = session.get(DtbPullBatch, batch_id, options=publication.BATCH_SUMMARY)
        if batch is None:
            raise _batch_not_found("Batch not found")

        def renew_lease():
            renewed = session.execute(
                update(DtbPullBatch)
                .where(DtbPullBatch.batch_id == batch_id, DtbPullBatch.execution_id == execution_id)
                .values(
                    execution_until=_utc_now(now)
                    + timedelta(seconds=45 + settings.dtb_pull_poll_interval_seconds)
                )
                .execution_options(synchronize_session=False)
            )
            if not renewed.rowcount:
                raise AppError.conflict("DTB_LEASE_LOST", "拉取任务已转交或授权范围发生变化")

        # Fence every ORM flush, including failure and snapshot writes after a slow reply.
        @event.listens_for(session, "before_flush")
        def check_owner(_session, _context, _instances):
            renew_lease()

        if batch.execution_id != execution_id:
            raise AppError.conflict("DTB_LEASE_LOST", "拉取任务已转交")
        scope_obj = _safe_json_loads(batch.scope_snapshot_json, {})
        cfg = session.get(DtbPullConfig, batch.project_id)
        whitelist, scope_valid = _scope(cfg, settings) if cfg else ([], False)
        if (
            not cfg
            or cfg.scope_hash != batch.scope_hash
            or not scope_valid
            or scope_obj.get("catalog_whitelist") != whitelist
            or scope_obj.get("include_lineage") != cfg.include_lineage
        ):
            return _reject_changed_scope(session, batch, ts, "拉取范围无法核实")
        include_lineage = bool(scope_obj.get("include_lineage", True))

        checks = DtbIntegrityChecks(**_safe_json_loads(batch.integrity_checks_json, {}))

        if batch.current_stage in {"submit_tables", "submit_tasks"}:
            batch.status = "needs_reconcile"
            batch.error_code = "DTB_SUBMIT_OUTCOME_UNKNOWN"
            batch.failure_stage = batch.current_stage
            batch.failure_category = "submit_unknown"
            session.commit()
            return _serialize_batch(batch)

        def failed(stage, category, code, message, *, timestamp=None):
            _mark_batch_failed(
                session,
                batch,
                stage=stage,
                category=category,
                code=code,
                message=message,
                ts=timestamp or _utc_now(now),
                checks=checks,
            )
            return _serialize_batch(batch)

        deadline = _as_utc(batch.deadline_at)

        def remaining() -> float:
            return (deadline - _utc_now(now)).total_seconds()

        def request_client() -> DtbGatewayClient | None:
            seconds = remaining()
            if seconds <= 0:
                return None
            if hasattr(gateway_client, "with_timeout"):
                return gateway_client.with_timeout(seconds)
            return gateway_client

        def expired(stage: str) -> DtbPullBatchItem:
            return failed(
                stage,
                "deadline_exceeded",
                "DTB_PULL_DEADLINE_EXCEEDED",
                f"DTB pull exceeded batch deadline at {stage}",
            )

        if remaining() <= 0:
            return expired(batch.current_stage)

        if close_expired_only:
            return _serialize_batch(batch)

        if agent_key is None:
            agent_key = _project_pull_key(engine, settings, batch.project_id).secret

        # Both templates use the same persistent submit/poll/download protocol.
        # Tables must pass their additional scope checks before task submission.
        source = settings.dtb_gateway_default_data_source
        for kind, build_sql in (
            ("tables", build_metadata_tables_sql),
            ("tasks", build_metadata_tasks_sql),
        ):
            tables = kind == "tables"
            if tables:
                if batch.table_artifact_sha256 is not None:
                    continue
                key = batch.table_query_key
            else:
                if not include_lineage or batch.task_artifact_sha256 is not None:
                    continue
                key = batch.task_query_key

            if key is None:
                sql = build_sql(whitelist, data_source=source)
                batch.current_stage = f"submit_{kind}"
                batch.updated_at = ts if tables else _utc_now(now)
                session.commit()
                client = request_client()
                if client is None:
                    return expired(batch.current_stage)
                try:
                    submitted = client.submit_async_query(
                        agent_key=agent_key,
                        template_id=f"metadata_{kind}_v1",
                        sql=sql,
                        env_id=settings.dtb_gateway_env,
                        data_source=source,
                        default_limit=0,
                    )
                except DtbGatewayError as exc:
                    stamp = ts if tables else _utc_now(now)
                    if exc.category != "submit_unknown":
                        if remaining() <= 0:
                            return expired(batch.current_stage)
                        return failed(
                            batch.current_stage,
                            exc.category,
                            exc.code,
                            exc.message,
                            timestamp=stamp,
                        )
                    batch.status = "needs_reconcile"
                    batch.failure_stage = batch.current_stage
                    batch.failure_category = exc.category
                    batch.error_code = exc.code
                    batch.error_message = exc.message
                    batch.updated_at = stamp
                    if tables:
                        record_actor_audit(
                            session,
                            actor,
                            action="dtb_pull_submit_unknown",
                            outcome="needs_reconcile",
                            request_id=request_id,
                            now=ts,
                            reason_code=f"batch={batch.batch_id}",
                        )
                    session.commit()
                    return _serialize_batch(batch)

                key = submitted.query_key
                if tables:
                    batch.table_query_key = key
                else:
                    batch.task_query_key = key
                batch.status = "polling"
                batch.current_stage = f"poll_{kind}"
                batch.updated_at = ts if tables else _utc_now(now)
                session.commit()

            poll = None
            for idx in range(settings.dtb_pull_max_sync_polls):
                if idx:
                    renew_lease()
                    session.commit()
                client = request_client()
                if client is None:
                    return expired("poll")
                try:
                    poll = client.poll_query_result(agent_key=agent_key, query_key=key)
                except DtbGatewayError as exc:
                    if remaining() <= 0:
                        return expired("poll")
                    if exc.category != "poll_transient":
                        return failed("poll", exc.category, exc.code, exc.message)
                    batch.error_code = exc.code
                    batch.error_message = exc.message
                    break
                if poll.completed:
                    break
                if (
                    idx + 1 < settings.dtb_pull_max_sync_polls
                    and settings.dtb_pull_poll_interval_seconds > 0
                ):
                    delay = min(settings.dtb_pull_poll_interval_seconds, remaining())
                    if delay <= 0:
                        return expired("poll")
                    time.sleep(delay)

            if remaining() <= 0:
                return expired("poll")
            if poll is None or not poll.completed:
                batch.status = "polling"
                batch.current_stage = f"poll_{kind}"
                batch.updated_at = _utc_now(now)
                session.commit()
                return _serialize_batch(batch)

            batch.status = "downloading"
            batch.current_stage = f"download_{kind}"
            batch.updated_at = _utc_now(now)
            session.commit()
            client = request_client()
            if client is None:
                return expired("download")
            try:
                artifact = client.download_query_artifact(
                    agent_key=agent_key, query_key=key, fmt="json"
                )
            except DtbGatewayError as exc:
                if remaining() <= 0:
                    return expired("download")
                return failed("download", exc.category, exc.code, exc.message)

            if remaining() <= 0:
                return expired("download")
            if not artifact.content_bytes or (
                hashlib.sha256(artifact.content_bytes).hexdigest() != artifact.sha256
            ):
                checks.attachment_complete = False
                return failed(
                    "verify_integrity",
                    "artifact_digest_mismatch",
                    "DTB_INTEGRITY_CHECK_FAILED",
                    "Metadata attachment is empty or its SHA-256 digest does not match",
                )
            rows = artifact.rows
            count = len(rows)
            total = artifact.total_count if artifact.total_count is not None else poll.total_count
            if type(total) is not int:
                total = None
            truncated = bool(artifact.truncated or poll.truncated)
            pages_ok, received, expected = _verified_pages(poll, artifact)
            if tables:
                batch.table_row_count = count
                batch.table_expected_total = total
                batch.table_pages_received = received
                batch.table_pages_expected = expected
                batch.table_artifact_sha256 = artifact.sha256
                batch.table_artifact_bytes = len(artifact.content_bytes)
                batch.raw_tables_json = _snapshot_json(rows)
            else:
                batch.task_row_count = count
                batch.task_expected_total = total
                batch.task_pages_received = received
                batch.task_pages_expected = expected
                batch.task_artifact_sha256 = artifact.sha256
                batch.task_artifact_bytes = len(artifact.content_bytes)
                batch.raw_tasks_json = _snapshot_json(rows)
            batch.updated_at = _utc_now(now)

            if (
                not pages_ok
                or truncated
                or not _matches_reported_totals(count, artifact.total_count, poll.total_count)
            ):
                checks.business_status_ok = True
                checks.attachment_complete = True
                checks.pagination_contiguous = pages_ok
                if not tables or pages_ok:
                    checks.total_count_matched = False
                if not tables:
                    message = "Task metadata completeness or pagination verification failed"
                elif not pages_ok:
                    message = (
                        f"Table metadata pagination incomplete: received={received}, "
                        f"expected={expected}"
                    )
                else:
                    message = (
                        f"Table metadata completeness check failed: rows={count}, "
                        f"expected_total={total}, truncated={truncated}"
                    )
                return failed(
                    "verify_integrity",
                    "truncated_or_count_mismatch" if pages_ok else "incomplete_pagination",
                    "DTB_INTEGRITY_CHECK_FAILED",
                    message,
                )
            if not tables:
                continue

            fqns = set()
            seen_columns = set()
            authorized = frozenset(whitelist)
            for row in rows:
                cat, db, tbl, fqn, _ = row_coordinates(row)
                if not tbl or not row_matches_scope(cat, db, authorized):
                    checks.business_status_ok = True
                    checks.attachment_complete = True
                    checks.pagination_contiguous = True
                    checks.total_count_matched = True
                    checks.scope_authorized = False
                    return failed(
                        "verify_integrity",
                        "scope_violation",
                        "DTB_SCOPE_VIOLATION",
                        f"Received unauthorized or malformed table '{cat}.{db}.{tbl}' "
                        f"outside whitelist {whitelist}",
                    )
                column = (fqn, str(row.get("column_name") or "").strip())
                if column in seen_columns:
                    return failed(
                        "verify_integrity",
                        "duplicate_column",
                        "DTB_INTEGRITY_CHECK_FAILED",
                        "同一表字段重复，请核对完整清单",
                    )
                seen_columns.add(column)
                fqns.add(fqn)
            batch.table_fqns_json = json.dumps(sorted(fqns))
            session.commit()

        # --- Stage 3: Finalize Readonly Staged Snapshot ---
        cur_fqns = set(_safe_json_loads(batch.table_fqns_json, []))
        publication.lock_project(session, batch.project_id)
        cfg = session.get(DtbPullConfig, batch.project_id, populate_existing=True)
        proj_row = session.get(Project, batch.project_id, populate_existing=True)
        if (
            not cfg
            or not proj_row
            or proj_row.status != "active"
            or cfg.scope_hash != batch.scope_hash
            or not _scope(cfg, settings)[1]
        ):
            return _reject_changed_scope(
                session, batch, _utc_now(now), "项目状态或授权范围已变化，请重新拉取"
            )
        if batch.scope_changed:
            prev_succeeded = publication.latest_pull(session, batch.project_id, summary=True)
            if prev_succeeded and (batch.created_at, batch.batch_id) <= (
                prev_succeeded.created_at,
                prev_succeeded.batch_id,
            ):
                return _reject_changed_scope(
                    session, batch, _utc_now(now), "新范围批次未排在旧基线之后，请核对时钟后重拉"
                )

        previous = (
            None
            if batch.scope_changed
            else publication.delivered_snapshot(session, batch.project_id)
        )
        if cfg.current_batch_id and (not previous or not previous.manifest_json):
            return failed(
                "verify_integrity", "manifest_mismatch", "DTB_MANIFEST_INVALID", "已交付基线不可用"
            )
        final_checks = DtbIntegrityChecks(
            business_status_ok=True,
            attachment_complete=True,
            pagination_contiguous=True,
            total_count_matched=True,
            scope_authorized=True,
            snapshot_immutable_staged=True,
        )
        end_ts = _utc_now(now)
        raw_table_rows = _safe_json_loads(batch.raw_tables_json, [])
        parsed_tables = parse_zone_b_tables(
            approved_dim_source=cfg.dim_index_source if cfg.sync_dim_index else None,
            raw_rows=raw_table_rows if isinstance(raw_table_rows, list) else [],
            whitelist=whitelist,
        )
        counts = {table.table_fqn: len(table.columns) for table in parsed_tables}
        final_checks.total_columns = sum(counts.values())
        raw_task_rows = _safe_json_loads(batch.raw_tasks_json, [])
        lineage_result = parse_zone_b_lineage(
            project_id=batch.project_id,
            raw_task_rows=raw_task_rows if isinstance(raw_task_rows, list) else [],
            parsed_tables=parsed_tables,
            include_lineage=include_lineage,
        )

        snapshot = dict(project_id=batch.project_id, batch_id=batch.batch_id, created_at=end_ts)
        tables = []
        for tbl_item in parsed_tables:
            bundle = lineage_result.table_bundles.get(tbl_item.table_fqn)
            tables.append(
                ZoneBTableSnapshot(
                    **snapshot,
                    **_snapshot_fields(ZoneBTableSnapshot, tbl_item),
                    snapshot_table_id=f"zbt_{uuid4().hex[:12]}",
                    previous_batch_id=previous.batch_id if previous else None,
                    lineage_collected=bundle.lineage_collected if bundle else include_lineage,
                    lineage_hash=bundle.lineage_hash if bundle else None,
                    etl_ast_hash=bundle.etl_ast_hash if bundle else None,
                    raw_static_hash=hashlib.sha256(
                        (tbl_item.b1_sha256 + bundle.raw_static_hash).encode()
                    ).hexdigest()
                    if bundle
                    else tbl_item.b1_sha256,
                    b2_lineage_json=bundle.b2_lineage_json if bundle else "{}",
                    b3_etl_sql=bundle.b3_etl_sql if bundle else "",
                    lineage_diagnostics_json=_snapshot_json(bundle.diagnostics if bundle else []),
                )
            )
        try:
            reason, detail = publication.stage(
                batch, tables, previous, cfg, counts, session=session
            )
        except (ValueError, KeyError, TypeError, AppError) as exc:
            deletion = isinstance(exc, AppError)
            return failed(
                "verify_integrity",
                "deletion_limit_exceeded" if deletion else "manifest_mismatch",
                exc.code if deletion else "DTB_MANIFEST_INVALID",
                exc.message if deletion else "批次清单核验失败",
                timestamp=end_ts,
            )
        if remaining() <= 0:
            return expired("stage_snapshot")

        final_checks.circuit_breaker_reason = reason
        if detail:
            final_checks.circuit_breaker_detail = CircuitBreakerDetail(**detail)
        session.add_all(tables)
        if not reason and cfg.approved_scope_hash is None and _scope(cfg, settings)[1]:
            cfg.approved_scope_hash = cfg.scope_hash
        if batch.scope_changed and cfg.approved_scope_hash == cfg.scope_hash:
            cfg.baseline_pending = False

        session.flush()
        _save_lineage(session, snapshot, lineage_result)

        batch.integrity_checks_json = json.dumps(final_checks.model_dump())
        batch.status = "succeeded"
        batch.current_stage = "completed"
        batch.failure_stage = "verify_integrity" if reason else None
        batch.failure_category = "circuit_breaker" if reason else None
        batch.error_code = "CIRCUIT_BREAKER_TRIGGERED" if reason else None
        batch.error_message = reason
        batch.snapshot_status = "staged_readonly"
        batch.finished_at = end_ts
        batch.updated_at = end_ts
        record_actor_audit(
            session,
            actor,
            action="dtb_pull_batch_succeeded",
            outcome="success",
            request_id=request_id,
            now=end_ts,
            reason_code=(
                f"batch={batch.batch_id};tables={len(cur_fqns)};scope_changed={batch.scope_changed}"
            ),
        )
        session.commit()
        if (
            reason
            or cfg.baseline_pending
            or cfg.scope_hash != cfg.approved_scope_hash
            or not cfg.auto_deliver_and_publish
        ):
            return _serialize_batch(batch, cfg=cfg, latest=batch_id, settings=settings)

    try:
        return confirm_import(
            engine,
            settings,
            batch.project_id,
            batch_id,
            actor=actor,
            request_id=request_id,
            automatic=True,
        )
    except AppError as exc:
        if exc.code != "SNAPSHOT_NOT_DELIVERED":
            raise
        return _serialize_batch(batch)


def _check_schedule(cfg: DtbPullConfig, expected_config_at: datetime | None) -> None:
    if expected_config_at is not None and (
        not cfg.enabled or _as_utc(cfg.updated_at) != _as_utc(expected_config_at)
    ):
        raise AppError.conflict("SCHEDULE_SKIPPED", "调度已暂停或配置已变更")


def _check_source(cfg: DtbPullConfig, settings: Settings) -> list[str]:
    if not _source_allowed(cfg, settings):
        raise AppError.invalid("DIM_INDEX_SOURCE_NOT_APPROVED", "维值来源未获批准")
    whitelist, valid_scope = _scope(cfg, settings)
    if not valid_scope:
        raise AppError.conflict("SCOPE_CONFIRMATION_REQUIRED", "范围或来源无法核实，请重新核准")
    return whitelist


def trigger_dtb_pull(
    engine: Engine,
    settings: Settings,
    gateway_client: DtbGatewayClient,
    project_id: str,
    payload: TriggerDtbPullInput,
    *,
    actor: SessionData,
    request_id: str,
    scheduled_for: datetime | None = None,
    expected_config_at: datetime | None = None,
    now: datetime | None = None,
) -> DtbPullBatchItem:
    """Create a durable pull batch using Project Service Pull Key and advance execution."""
    require_permission(actor, "builds:manage", project_id=project_id)
    ts = _utc_now(now)

    batch_id = f"dtb_{uuid4().hex[:12]}"
    with database_session(
        engine, "Database dependency unavailable while triggering DTB pull"
    ) as session:
        publication.lock_project(session, project_id)
        _require_warehouse_project(
            session,
            project_id,
            archived_message=f"Project '{project_id}' is archived; DTB pull is paused",
        )
        cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
        _check_schedule(cfg, expected_config_at)
        whitelist = _check_source(cfg, settings)
        summaries = (
            select(DtbPullBatch)
            .options(*publication.BATCH_SUMMARY)
            .filter_by(project_id=project_id)
        )
        active = session.scalar(summaries.where(DtbPullBatch.status.in_(_ACTIVE_PULL_STATUSES)))
        if active and (active.status == "needs_reconcile" or active.scope_hash != cfg.scope_hash):
            raise AppError.conflict("BUILD_QUEUE_LOCKED", "已有待核对或不同授权范围的拉取批次")
        if scheduled_for is not None:
            slot = _as_utc(scheduled_for)
            if (
                not cfg.enabled
                or not expected_config_at
                or slot > ts
                or (cfg.last_scheduled_at and _as_utc(cfg.last_scheduled_at) >= slot)
            ):
                raise AppError.conflict("SCHEDULE_SKIPPED", "调度已处理或暂停")
            cfg.last_scheduled_at = slot
        if not active and not cfg.baseline_pending:
            # Coalesce overlapping manual and scheduled commands in either order.
            start = _as_utc(scheduled_for) if scheduled_for else ts.replace(second=0, microsecond=0)
            active = session.scalar(
                summaries.where(
                    DtbPullBatch.scope_hash == cfg.scope_hash,
                    DtbPullBatch.trigger_mode == ("manual" if scheduled_for else "scheduled"),
                    DtbPullBatch.created_at >= start,
                    DtbPullBatch.created_at < start + timedelta(minutes=1),
                    DtbPullBatch.status == "succeeded",
                )
            )
        if active:
            session.commit()
            return _serialize_batch(active, session=session)
        resolved_key = _project_pull_key(engine, settings, project_id)

        prev_succeeded = publication.latest_pull(session, project_id, summary=True)
        scope_changed = cfg.baseline_pending or (
            prev_succeeded is not None and prev_succeeded.scope_hash != cfg.scope_hash
        )
        scope_snapshot = {
            "catalog_whitelist": whitelist,
            "include_lineage": cfg.include_lineage,
            "sync_dim_index": cfg.sync_dim_index,
            "reason": payload.reason,
            "scope_epoch": cfg.scope_epoch,
            **{key: getattr(cfg, key) for key in DeliveryPolicy.model_fields},
            "dim_index_source": cfg.dim_index_source if cfg.sync_dim_index else None,
        }
        batch = DtbPullBatch(
            batch_id=batch_id,
            project_id=project_id,
            trigger_mode="scheduled" if scheduled_for else "manual",
            triggered_by_user_id=actor.user.user_id,
            status="submitted",
            current_stage="init",
            scope_snapshot_json=json.dumps(scope_snapshot),
            scope_hash=cfg.scope_hash,
            scope_changed=scope_changed,
            deletion_inference_allowed=False,
            integrity_checks_json=json.dumps(DtbIntegrityChecks().model_dump()),
            deadline_at=ts + timedelta(seconds=settings.dtb_pull_deadline_seconds),
            started_at=ts,
            created_at=ts,
            updated_at=ts,
        )
        session.add(batch)
        record_actor_audit(
            session,
            actor,
            action="dtb_pull_triggered",
            outcome="started",
            request_id=request_id,
            now=ts,
            reason_code=f"project={project_id};batch={batch_id}",
        )
        session.commit()

    return _advance_dtb_pull_batch(
        engine,
        settings,
        gateway_client,
        batch_id=batch_id,
        agent_key=resolved_key.secret,
        actor=actor,
        request_id=request_id,
        now=now,
    )


def resume_dtb_pull_batch(
    engine: Engine,
    settings: Settings,
    gateway_client: DtbGatewayClient,
    project_id: str,
    batch_id: str,
    payload: ResumeDtbPullBatchInput,
    *,
    actor: SessionData,
    request_id: str,
    expected_config_at: datetime | None = None,
    now: datetime | None = None,
    close_expired_only: bool = False,
) -> DtbPullBatchItem:
    """Resume polling using persisted query keys or explicitly reconcile an unknown submit."""
    require_permission(actor, "builds:manage", project_id=project_id)
    ts = _utc_now(now)

    with database_session(engine) as session:
        _require_warehouse_project(
            session,
            project_id,
            archived_message=f"Project '{project_id}' is archived; DTB pull resume is suspended",
        )
        batch = session.scalar(
            select(DtbPullBatch)
            .options(*publication.BATCH_SUMMARY)
            .filter_by(batch_id=batch_id, project_id=project_id)
        )
        if batch is None:
            raise _batch_not_found(f"DTB pull batch '{batch_id}' was not found")
        cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
        _check_schedule(cfg, expected_config_at)
        if batch.status not in ("needs_reconcile", "failed", "succeeded"):
            if batch.scope_hash != cfg.scope_hash:
                return _reject_changed_scope(session, batch, ts, "授权范围已变更")
            _check_source(cfg, settings)
        if batch.scope_hash != cfg.scope_hash and batch.status != "needs_reconcile":
            raise _batch_not_found("当前授权范围内无该批次")
        if batch.status in {"succeeded", "failed"}:
            return _serialize_batch(batch, session=session)

        if batch.status == "needs_reconcile":
            if payload.reconcile_action != "mark_failed_to_retry":
                raise AppError.conflict(
                    "DTB_SUBMIT_OUTCOME_UNKNOWN",
                    "Batch submit outcome is unknown and cannot auto-resubmit blindly; "
                    "reconcile explicitly before starting a new pull",
                )
            _mark_batch_failed(
                session,
                batch,
                stage=batch.failure_stage or "submit_tables",
                category="reconciled_terminated",
                code="DTB_SUBMIT_OUTCOME_RECONCILED",
                message="Operator confirmed unknown-submit reconciliation to unlock retry",
                ts=ts,
            )
            record_actor_audit(
                session,
                actor,
                action="dtb_pull_reconciled",
                outcome="terminated",
                request_id=request_id,
                now=ts,
                reason_code=f"batch={batch_id};project={project_id}",
            )
            session.commit()
            return _serialize_batch(batch)

    return _advance_dtb_pull_batch(
        engine,
        settings,
        gateway_client,
        batch_id=batch_id,
        agent_key=None,
        actor=actor,
        request_id=request_id,
        now=now,
        close_expired_only=close_expired_only,
    )


class ZoneBCoverage(BaseModel):
    declared_coverage: bool | None = None
    live_risk_codes: list[str] | None = None


class ZoneBCatalogTableEntry(ZoneBCoverage):
    """Summary table node inside the Catalog -> Database -> Table browser tree."""

    table_fqn: str
    catalog_name: str
    database_name: str
    table_name: str
    table_layer: str
    table_comment: str
    query_policy: str
    column_count: int
    partition_count: int
    unknown_seq_count: int
    diagnostic_count: int
    b1_sha256: str


class ZoneBCatalogDatabaseNode(BaseModel):
    """Database branch inside a Catalog containing table summaries."""

    database_name: str
    table_count: int
    tables: list[ZoneBCatalogTableEntry] = Field(default_factory=list)


class ZoneBCatalogNode(BaseModel):
    """Top-level Catalog node in Zone B metadata tree."""

    catalog_name: str
    database_count: int
    table_count: int
    databases: list[ZoneBCatalogDatabaseNode] = Field(default_factory=list)


class ZoneBCatalogTreeData(BaseModel):
    """Hierarchical Zone B Catalog -> Database -> Table overview for a warehouse project."""

    project_id: str
    batch_id: str | None = None
    snapshot_at_utc: str | None = None
    total_tables: int
    queryable_count: int
    lineage_only_count: int
    personal_key_required: bool = False
    catalogs: list[ZoneBCatalogNode] = Field(default_factory=list)


class ZoneBColumnDetail(BaseModel):
    """Parsed column definition with sequence, partition state, and comment provenance."""

    column_name: str
    data_type: str
    seq_no: int | None = None
    is_nullable: bool = True
    is_partition: bool = False
    partition_status: Literal["partition", "non_partition", "unknown"]
    comment: str = ""
    comment_source: str = "none"
    column_comment: str = ""
    column_business_comment: str = ""


class ZoneBTableDetailData(ZoneBCoverage):
    """Single-table B1 schema, policy evidence, partitions, diffs, and diagnostics."""

    project_id: str
    batch_id: str
    previous_batch_id: str | None = None
    catalog_name: str
    database_name: str
    table_name: str
    table_fqn: str
    table_layer: str
    table_comment: str
    output_task_id: str | None = None
    query_policy: Literal["queryable", "lineage_only"]
    policy_reason: str
    policy_evidence: list[str] = Field(default_factory=list)
    columns: list[ZoneBColumnDetail] = Field(default_factory=list)
    partition_columns: list[str] = Field(default_factory=list)
    unknown_seq_columns: list[str] = Field(default_factory=list)
    grain_candidates: list[str] = Field(default_factory=list)
    diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    cross_table_candidates: list[dict[str, Any]] = Field(default_factory=list)
    b1_file_path: str
    b1_ossie_yaml: str
    b1_sha256: str
    schema_core_hash: str
    schema_meta_hash: str
    lineage_collected: bool = False
    lineage_hash: str | None = None
    etl_ast_hash: str | None = None
    raw_static_hash: str | None = None
    b2_edge_count: int = 0
    b3_statement_count: int = 0
    lineage_has_cycle: bool = False
    lineage_diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    b2_file_path: str = ""
    b3_file_path: str = ""
    personal_key_required: bool = False
    sampling_requires_personal_key: bool = True
    created_at_utc: str


class ZoneBLineageNode(BaseModel):
    """Graph node inside B2 lineage topology with strict jump-safety verification."""

    node_id: str
    display_name: str
    table_fqn: str | None = None
    raw_ref: str
    column_name: str | None = None
    table_layer: str = ""
    query_policy: str = "unknown"
    hop_distance: int
    jump_status: str
    jump_allowed: bool
    jump_warning: str | None = None


class ZoneBLineageEdgeItem(BaseModel):
    """Directed B2 table/column dependency edge with provenance and non-proof invariants."""

    edge_id: str
    source_node_id: str
    target_node_id: str
    edge_level: str
    evidence_source: str
    source_raw_ref: str
    source_table_fqn: str | None = None
    source_column: str | None = None
    target_raw_ref: str
    target_table_fqn: str | None = None
    target_column: str | None = None
    expression_redacted: str | None = None
    parse_status: str
    resolution_warning: str | None = None
    task_identity_key: str | None = None
    statement_index: int | None = None
    is_cycle_edge: bool = False
    proves_join_key_uniqueness: bool = False
    proves_synonym_field: bool = False
    proves_online_join: bool = False


class ZoneBTaskProjection(BaseModel):
    """Per-task static metadata keyed by source, project, task_id, and version_id."""

    task_identity_key: str
    source_system: str
    source_project_name: str
    task_id: str
    version_id: str
    task_name: str
    task_type: str
    dialect: str
    parse_status: str
    output_table_raw: str | None = None
    output_table_fqn: str | None = None
    upstream_task_ids: list[str] = Field(default_factory=list)
    resolved_variables: dict[str, str] = Field(default_factory=dict)
    unresolved_variables: list[str] = Field(default_factory=list)
    temp_views: dict[str, list[str]] = Field(default_factory=dict)
    raw_static_hash: str
    etl_ast_hash: str | None = None
    modified_time_raw: str | None = None
    schedule_cron: str | None = None
    b3_redacted_sql: str = ""
    diagnostics: list[dict[str, Any]] = Field(default_factory=list)


class ZoneBB3StatementItem(BaseModel):
    """Redacted B3 ETL SQL fragment with source task, version, dialect & line locator."""

    task_identity_key: str
    task_id: str
    version_id: str
    task_name: str
    source_system: str
    source_project_name: str
    statement_index: int
    start_line: int
    end_line: int
    dialect: str
    extractor: str
    parse_status: str
    target_raw_ref: str | None = None
    source_raw_refs: list[str] = Field(default_factory=list)
    macros: list[str] = Field(default_factory=list)
    filter_predicates: list[str] = Field(default_factory=list)
    join_conditions: list[str] = Field(default_factory=list)
    ast_hash: str | None = None
    can_prove_synonym: bool = False
    can_prove_online_join: bool = False
    redacted_sql: str


class ZoneBLineageGraphData(BaseModel):
    """Multi-hop table/column lineage topology paired with redacted B3 SQL statements."""

    project_id: str
    batch_id: str
    root_table_fqn: str
    root_column: str | None = None
    direction: Literal["upstream", "downstream", "both"]
    hops: int
    lineage_collected: bool
    has_cycle: bool
    cycles: list[list[str]] = Field(default_factory=list)
    lineage_hash: str | None = None
    etl_ast_hash: str | None = None
    raw_static_hash: str | None = None
    nodes: list[ZoneBLineageNode] = Field(default_factory=list)
    edges: list[ZoneBLineageEdgeItem] = Field(default_factory=list)
    tasks: list[ZoneBTaskProjection] = Field(default_factory=list)
    b3_statements: list[ZoneBB3StatementItem] = Field(default_factory=list)
    diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    b2_lineage_json: str = ""
    b3_etl_sql: str = ""
    truncated: bool = False
    join_proof_disclaimer: str
    personal_key_required: bool = False


def _resolve_target_succeeded_batch(
    session,  # type: ignore[no-untyped-def]
    project_id: str,
    batch_id: str | None,
) -> DtbPullBatch | None:
    cfg = session.get(DtbPullConfig, project_id)
    model = DtbPullBatch
    query = (
        select(model)
        .options(load_only(model.batch_id, model.created_at, model.finished_at))
        .filter_by(project_id=project_id, status="succeeded", snapshot_status="imported")
    )
    if cfg:
        query = query.where(model.scope_hash == cfg.scope_hash, not cfg.baseline_pending)
    if batch_id is not None:
        batch = session.scalar(query.where(model.batch_id == batch_id))
        if not batch:
            raise _batch_not_found("当前授权范围内无该批次")
        return batch
    return publication.delivered_snapshot(session, project_id, summary=True)


def _alignment_risks(session, project, batch, version, view, epoch, actor_user_id):
    from ..distillation import alignment
    from ..distillation.alignment import Scan, Target
    from ..distillation.usecases import _resolve_frozen_project_context
    from .grain import load_grain_declarations, resolve_grain_proof

    pid = project.project_id
    scan = session.get(Scan, (pid, "c_live"))
    if not scan or not isinstance(scan.inputs, dict):
        return None
    batch_row = session.get(DtbPullBatch, batch.batch_id, options=publication.BATCH_SUMMARY)
    if not batch_row or not batch_row.manifest_sha256:
        return None
    inputs = scan.inputs
    try:
        context = _resolve_frozen_project_context(session, project)
        if (
            scan.status != "completed"
            or not scan.coverage_complete
            or scan.b_version != batch_row.batch_id
            or scan.scope_epoch != epoch
            or inputs.get("rules_version") != alignment.RULES
            or inputs.get("scope_epoch") != epoch
            or inputs.get("scope_hash") != batch_row.scope_hash
            or inputs.get("manifest_sha256") != batch_row.manifest_sha256
            or inputs.get("b_version") != batch_row.batch_id
            or inputs.get("a_version") != context["a_snapshot_ref"]
            or inputs.get("document_mode") != alignment._document_mode(session, pid)
            or inputs.get("release_id") != version
            or inputs.get("c_commit") != view.get("c_commit")
            or inputs.get("evidence_sha256") != view.get("evidence_sha256")
        ):
            return None
        manual_tables = inputs.get("manual_tables") or {}
        declarations = load_grain_declarations(
            session,
            pid,
            batch_row.batch_id,
            batch_row.scope_hash,
            list(manual_tables),
            actor_user_id=actor_user_id,
            permission="knowledge:assets",
        )
        manual = {
            name: resolve_grain_proof(
                session,
                project_id=pid,
                batch_id=batch_row.batch_id,
                table_fqn=name,
                scope_hash=batch_row.scope_hash,
                schema_core_hash=schema,
                raw_grain_candidates=[],
                declarations=declarations,
            )
            for name, schema in manual_tables.items()
        }
        failures = alignment._join_failures(session, pid, batch_row, inputs.get("joins") or {})
        if alignment._proof_digest(manual, failures) != inputs.get("proof_digest"):
            return None
    except (AppError, KeyError, TypeError, ValueError):
        return None

    # The receipt contains only the last page. Field findings carry their table in expected.
    rows = session.execute(
        select(Target.target_ref, Target.expected_json, Target.item, Target.diff_kind).where(
            Target.project_id == pid,
            Target.reconcile_side == "c_live",
            Target.scope_epoch == epoch,
            Target.last_seen_generation == scan.generation,
            Target.state != "resolved",
        )
    )
    risks = {}
    for ref, expected, item, kind in rows:
        expected = expected or {}
        keys = {ref}
        if table := expected.get("table_fqn"):
            keys.add(f"table:{table}")
        keys.update(f"table:{name}" for name in expected.get("tables", ()))
        codes = item.get("reason_codes") or ([kind] if kind else [])
        for key in keys:
            risks.setdefault(key, set()).update(codes)
    return risks


def _live_coverage(session, settings, pid, batch_id, *, actor_user_id=None):
    """Project verified C_live declarations and current risks onto B_latest only."""
    from ..builds.policy import baseline, comparable
    from ..builds.usecases import check_scope, current_id

    version = current_id(session, pid)
    current = publication.latest_delivered_batch(session, pid) if version else None
    if not settings or not current or current.batch_id != batch_id:
        return {}
    try:
        view = baseline(session, pid, version)
        if view.get("scope_hash") != current.scope_hash or not comparable(session, view, view):
            return {}
        cfg = check_scope(session, settings, pid, view)
        project = session.get(Project, pid)
        risks = (
            _alignment_risks(
                session, project, current, version, view, cfg.scope_epoch, actor_user_id
            )
            if project
            else None
        )
        result = {}
        for name, entry in view.get("coverage_index", {}).items():
            refs = {
                f"table:{name}",
                *entry["dataset_refs"],
                *entry["binding_refs"],
                *entry["metric_refs"],
            }
            codes = None
            if risks is not None:
                codes = sorted({code for ref in refs for code in risks.get(ref, ())})
            result[name] = ZoneBCoverage(
                declared_coverage=entry["declared_coverage"], live_risk_codes=codes
            )
        return result
    except (AppError, KeyError, ValueError, TypeError):
        # No verified release means unknown coverage, never a clean bill of health.
        return {}


def get_zone_b_catalog_tree(
    engine: Engine,
    project_id: str,
    *,
    settings: Settings | None = None,
    actor: SessionData,
    q: str | None = None,
    batch_id: str | None = None,
    query_policy: str | None = None,
) -> ZoneBCatalogTreeData:
    """Return hierarchical Catalog -> Database -> Table directory without needing personal key."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    norm_policy = (query_policy or "").strip().lower() or None
    if norm_policy is not None and norm_policy not in {"queryable", "lineage_only"}:
        raise _validation_error("query_policy filter must be 'queryable' or 'lineage_only'")
    raw_search = (q or "").strip()
    search_needle = raw_search.lower()

    with read_snapshot(engine) as session:
        _require_warehouse_project(session, project_id)
        target_batch = _resolve_target_succeeded_batch(session, project_id, batch_id)
        if target_batch is None:
            return ZoneBCatalogTreeData(
                project_id=project_id,
                batch_id=None,
                snapshot_at_utc=None,
                total_tables=0,
                queryable_count=0,
                lineage_only_count=0,
                personal_key_required=False,
                catalogs=[],
            )

        table = ZoneBTableSnapshot
        policy_counts = dict(
            session.execute(
                select(table.query_policy, func.count())
                .filter_by(project_id=project_id, batch_id=target_batch.batch_id)
                .group_by(table.query_policy)
            ).all()
        )
        total_tables = sum(policy_counts.values())
        queryable_total = policy_counts.get("queryable", 0)
        lineage_total = policy_counts.get("lineage_only", 0)
        if total_tables == 0:
            rows = []
        else:
            stmt = select(
                table.table_fqn,
                table.catalog_name,
                table.database_name,
                table.table_name,
                table.table_layer,
                table.table_comment,
                table.query_policy,
                table.b1_sha256,
                table.columns_json,
                table.partition_columns_json,
                table.unknown_seq_columns_json,
                table.diagnostics_json,
            ).filter_by(project_id=project_id, batch_id=target_batch.batch_id)
            if norm_policy is not None:
                stmt = stmt.where(table.query_policy == norm_policy)
            has_non_ascii_cased = any(
                ord(ch) > 127 and ch.lower() != ch.upper() for ch in raw_search
            )
            if search_needle and not has_non_ascii_cased:
                col_needles = list(
                    dict.fromkeys(
                        [
                            search_needle,
                            json.dumps(search_needle, ensure_ascii=False)[1:-1].lower(),
                            json.dumps(search_needle, ensure_ascii=True)[1:-1].lower(),
                        ]
                    )
                )
                search_conds = [
                    func.lower(table.table_fqn).contains(search_needle, autoescape=True),
                    func.lower(table.table_comment).contains(search_needle, autoescape=True),
                    *(
                        func.lower(table.columns_json).contains(needle, autoescape=True)
                        for needle in col_needles
                    ),
                ]
                # Guard the two Unicode codepoints whose .lower() emits ASCII / combining dot:
                # U+212A ('k') and U+0130 ('i\u0307').
                for triggers, uni_ch, uni_esc in (
                    (("k",), "\u212a", "\\u212a"),
                    (("i", "\u0307"), "\u0130", "\\u0130"),
                ):
                    if any(t in search_needle for t in triggers):
                        search_conds.extend(
                            [
                                table.table_fqn.contains(uni_ch, autoescape=True),
                                table.table_comment.contains(uni_ch, autoescape=True),
                                table.columns_json.contains(uni_ch, autoescape=True),
                                func.lower(table.columns_json).contains(uni_esc, autoescape=True),
                            ]
                        )
                stmt = stmt.where(or_(*search_conds))
            rows = session.execute(
                stmt.order_by(table.catalog_name, table.database_name, table.table_name)
            ).all()
        coverage = _live_coverage(
            session, settings, project_id, target_batch.batch_id, actor_user_id=actor.user.user_id
        )

    cat_map: dict[str, dict[str, list[ZoneBCatalogTableEntry]]] = {}
    for row in rows:
        cols = _safe_json_loads(row.columns_json, [])
        if search_needle:
            col_hit = any(
                search_needle in str(c.get("column_name", "")).lower()
                for c in cols
                if isinstance(c, dict)
            )
            if (
                search_needle not in row.table_fqn.lower()
                and search_needle not in row.table_comment.lower()
                and not col_hit
            ):
                continue

        entry = project_row(
            ZoneBCatalogTableEntry,
            row,
            **coverage.get(row.table_fqn, ZoneBCoverage()).model_dump(),
            column_count=len(cols),
            partition_count=_json_len(row.partition_columns_json),
            unknown_seq_count=_json_len(row.unknown_seq_columns_json),
            diagnostic_count=_json_len(row.diagnostics_json),
        )
        cat_map.setdefault(row.catalog_name, {}).setdefault(row.database_name, []).append(entry)

    catalog_nodes: list[ZoneBCatalogNode] = []
    for cat_name, databases in sorted(cat_map.items()):
        db_nodes = [
            ZoneBCatalogDatabaseNode(database_name=name, table_count=len(tables), tables=tables)
            for name, tables in sorted(databases.items())
        ]
        catalog_nodes.append(
            ZoneBCatalogNode(
                catalog_name=cat_name,
                database_count=len(db_nodes),
                table_count=sum(node.table_count for node in db_nodes),
                databases=db_nodes,
            )
        )

    return ZoneBCatalogTreeData(
        project_id=project_id,
        batch_id=target_batch.batch_id,
        snapshot_at_utc=_format_utc(target_batch.finished_at or target_batch.created_at),
        total_tables=total_tables,
        queryable_count=queryable_total,
        lineage_only_count=lineage_total,
        personal_key_required=False,
        catalogs=catalog_nodes,
    )


def _validated_fqn(table_fqn: str) -> str:
    cleaned_fqn = table_fqn.strip()
    fqn_parts = [p for p in cleaned_fqn.split(".") if p]
    if len(fqn_parts) != 3 or "/" in cleaned_fqn or "\\" in cleaned_fqn:
        raise AppError.invalid(
            "ZONE_B_INVALID_FQN",
            "table_fqn must be a valid 3-part 'catalog.database.table' identifier",
        )
    return cleaned_fqn


def _require_snapshot_table(session, project_id, batch_id, fqn, *, defer_raw_bodies: bool = False):
    target = _resolve_target_succeeded_batch(session, project_id, batch_id)
    if target is None:
        raise AppError.not_found(
            "ZONE_B_TABLE_NOT_FOUND",
            f"No succeeded Zone B snapshot exists for project '{project_id}'",
        )
    stmt = select(ZoneBTableSnapshot).filter_by(
        project_id=project_id, batch_id=target.batch_id, table_fqn=fqn
    )
    if defer_raw_bodies:
        stmt = stmt.options(
            defer(ZoneBTableSnapshot.b1_ossie_yaml),
            defer(ZoneBTableSnapshot.b2_lineage_json),
            defer(ZoneBTableSnapshot.b3_etl_sql),
        )
    row = session.scalar(stmt)
    if row is None:
        raise AppError.not_found(
            "ZONE_B_TABLE_NOT_FOUND", f"Table '{fqn}' was not found in snapshot '{target.batch_id}'"
        )
    return row


def _json_len(raw: str | None) -> int:
    if not raw or raw == "[]":
        return 0
    val = _safe_json_loads(raw, [])
    return len(val) if isinstance(val, list) else 0


def _json_objects(raw):
    return [entry for entry in _safe_json_loads(raw, []) if isinstance(entry, dict)]


def _json_strings(raw):
    return [str(entry) for entry in _safe_json_loads(raw, [])]


def get_zone_b_table_detail(
    engine: Engine,
    settings: Settings,
    project_id: str,
    table_fqn: str,
    *,
    actor: SessionData,
    batch_id: str | None = None,
) -> ZoneBTableDetailData:
    """Inspect single-table B1 schema, partition classification, policy and diagnostics."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    cleaned_fqn = _validated_fqn(table_fqn)
    with read_snapshot(engine) as session:
        _require_warehouse_project(session, project_id)
        # The B1 YAML may contain approved values. Recheck their source on every read.
        cfg = session.get(DtbPullConfig, project_id)
        if not cfg or not _scope(cfg, settings)[1]:
            raise AppError.forbidden("ZONE_B_SCOPE_DENIED", "当前来源授权不可用")
        row = _require_snapshot_table(session, project_id, batch_id, cleaned_fqn)
        coverage = _live_coverage(
            session, settings, project_id, row.batch_id, actor_user_id=actor.user.user_id
        )

    path = f"b_zone/{row.catalog_name}/{row.database_name}/{row.table_name}"
    b2_doc = _safe_json_loads(row.b2_lineage_json, {})
    b2_edges = b2_doc.get("edges", []) if isinstance(b2_doc, dict) else []
    b2_tasks = b2_doc.get("tasks", []) if isinstance(b2_doc, dict) else []
    has_self_cycle = any(
        isinstance(ed, dict)
        and ed.get("source_table_fqn") == ed.get("target_table_fqn") == row.table_fqn
        for ed in b2_edges
    )
    stmt_count = 0
    if b2_tasks:
        stmt_count = len([s for s in (row.b3_etl_sql or "").split("\n\n-- [") if s.strip()])
    return project_row(
        ZoneBTableDetailData,
        row,
        policy_evidence=_json_strings(row.policy_evidence_json),
        columns=_json_objects(row.columns_json),
        partition_columns=_json_strings(row.partition_columns_json),
        unknown_seq_columns=_json_strings(row.unknown_seq_columns_json),
        grain_candidates=_json_strings(row.grain_candidates_json),
        **coverage.get(row.table_fqn, ZoneBCoverage()).model_dump(),
        diagnostics=_json_objects(row.diagnostics_json),
        cross_table_candidates=_json_objects(row.cross_table_candidates_json),
        b1_file_path=f"{path}.ossie.yaml",
        b2_edge_count=len(b2_edges) if isinstance(b2_edges, list) else 0,
        b3_statement_count=stmt_count,
        lineage_has_cycle=has_self_cycle,
        lineage_diagnostics=_json_objects(row.lineage_diagnostics_json),
        b2_file_path=f"{path}.lineage.json",
        b3_file_path=f"{path}.etl_task.sql",
        personal_key_required=False,
        sampling_requires_personal_key=True,
        created_at_utc=_format_utc(row.created_at),
    )


def _task_fields(row, *, include_sql: bool = False):
    computed = dict(
        upstream_task_ids=_json_strings(row.upstream_task_ids_json),
        unresolved_variables=_json_strings(row.unresolved_variables_json),
        resolved_variables={
            str(k): str(v) for k, v in _safe_json_loads(row.resolved_variables_json, {}).items()
        },
        temp_views={
            str(k): [str(v) for v in vs]
            for k, vs in _safe_json_loads(row.temp_views_json, {}).items()
            if isinstance(vs, list)
        },
        diagnostics=_json_objects(row.diagnostics_json),
    )
    for name in ZoneBTaskProjection.model_fields:
        if name not in computed:
            computed[name] = (
                "" if (name == "b3_redacted_sql" and not include_sql) else getattr(row, name)
            )
    # The graph collects statements separately from its task summaries.
    computed["b3_statements"] = _json_objects(row.b3_statements_json)
    return computed


def get_zone_b_lineage_graph(
    engine: Engine,
    project_id: str,
    table_fqn: str,
    *,
    actor: SessionData,
    column_name: str | None = None,
    direction: str = "both",
    hops: int = 2,
    batch_id: str | None = None,
    include_details: bool = False,
    max_nodes: int = 200,
) -> ZoneBLineageGraphData:
    """Query 1-5 hop B2 lineage graph and redacted B3 ETL SQL for a table or specific column."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    cleaned_fqn = _validated_fqn(table_fqn)
    norm_dir = direction.strip().lower()
    if norm_dir not in {"upstream", "downstream", "both"}:
        raise _validation_error("direction must be one of 'upstream', 'downstream', or 'both'")
    if hops < 1 or hops > 5:
        raise _validation_error("hops must be between 1 and 5 inclusive")
    if max_nodes < 1 or max_nodes > 500:
        raise _validation_error("max_nodes must be between 1 and 500 inclusive")
    norm_col = (column_name or "").strip() or None

    with database_session(engine) as session:
        _require_warehouse_project(session, project_id)
        root_row = _require_snapshot_table(
            session, project_id, batch_id, cleaned_fqn, defer_raw_bodies=not include_details
        )
        scope = dict(project_id=project_id, batch_id=root_row.batch_id)
        table = ZoneBTableSnapshot
        if norm_col is not None and not any(
            c.get("column_name") and str(c["column_name"]) == norm_col
            for c in _json_objects(root_row.columns_json)
        ):
            raise AppError.not_found(
                "ZONE_B_COLUMN_NOT_FOUND",
                f"Column '{norm_col}' was not found on table '{cleaned_fqn}' "
                f"in snapshot '{root_row.batch_id}'",
            )

        # Only the root supplies B1/B2/B3 bodies. A table walk never uses column
        # edges, while a column walk can still consume unknown table evidence.
        edge, task = ZoneBLineageEdge, ZoneBTaskSnapshot
        edge_query = select(edge).filter_by(**scope)
        task_query = select(task).filter_by(**scope)
        if not include_details:
            task_query = task_query.options(defer(task.b3_redacted_sql))
        metadata = select(table.table_fqn, table.table_layer, table.query_policy).filter_by(**scope)
        if not norm_col:
            edge_query = edge_query.where(edge.edge_level == "table")
        if hops == 1:
            edge_query = edge_query.where(
                (edge.source_table_fqn == cleaned_fqn) | (edge.target_table_fqn == cleaned_fqn)
            )
            adjacent = edge_query.subquery().c
            metadata = metadata.where(
                (table.table_fqn == cleaned_fqn)
                | table.table_fqn.in_(select(adjacent.source_table_fqn))
                | table.table_fqn.in_(select(adjacent.target_table_fqn))
            )
            needed = (task.output_table_fqn == cleaned_fqn) | task.snapshot_task_id.in_(
                select(adjacent.snapshot_task_id)
            )
            if root_row.output_task_id:
                needed |= task.task_id == root_row.output_task_id.strip()
            task_query = task_query.where(needed)
            edge_rows = session.scalars(edge_query).all()
        else:
            edge_rows = session.scalars(edge_query).all()
            referenced_task_ids = {er.snapshot_task_id for er in edge_rows if er.snapshot_task_id}
            needed = task.output_table_fqn == cleaned_fqn
            if referenced_task_ids:
                needed |= task.snapshot_task_id.in_(referenced_task_ids)
            if root_row.output_task_id:
                needed |= task.task_id == root_row.output_task_id.strip()
            task_query = task_query.where(needed)
        tables_meta = {r.table_fqn: r for r in session.execute(metadata).mappings()}
        task_rows = session.scalars(task_query).all()

    task_key_by_snapshot_id = {t.snapshot_task_id: t.task_identity_key for t in task_rows}
    tasks_by_key = {
        t.task_identity_key: _task_fields(t, include_sql=include_details) for t in task_rows
    }
    edge_dicts = [
        dict(
            **edge_fields(er),
            task_identity_key=task_key_by_snapshot_id.get(er.snapshot_task_id or ""),
            edge_id=er.edge_id,
        )
        for er in edge_rows
    ]
    graph = build_lineage_graph_view(
        root_table_fqn=cleaned_fqn,
        root_column=norm_col,
        direction=norm_dir,
        hops=hops,
        edges=edge_dicts,
        tasks_by_key=tasks_by_key,
        tables_by_fqn=tables_meta,
        root_output_task_id=root_row.output_task_id,
    )
    truncated = len(graph["nodes"]) > max_nodes
    dropped_diag_sigs: set[str] = set()
    kept_diag_sigs: set[str] = set()
    if truncated:
        root_node_id = f"{cleaned_fqn}::{norm_col}" if norm_col else cleaned_fqn
        ordered_nodes = sorted(
            graph["nodes"],
            key=lambda n: (
                0 if n["node_id"] == root_node_id else 1,
                n["hop_distance"],
                n["node_id"],
            ),
        )
        kept_nodes = ordered_nodes[:max_nodes]
        kept_ids = {n["node_id"] for n in kept_nodes}
        kept_edges = [
            e
            for e in graph["edges"]
            if e["source_node_id"] in kept_ids and e["target_node_id"] in kept_ids
        ]
        for edge_item in kept_edges:
            edge_item["is_cycle_edge"] = edge_item["source_node_id"] == edge_item["target_node_id"]
        recomputed_cycles = _mark_visible_cycles(kept_edges)
        kept_task_keys = {e["task_identity_key"] for e in kept_edges if e.get("task_identity_key")}
        kept_tasks = [
            t
            for t in graph["tasks"]
            if t["task_identity_key"] in kept_task_keys
            or t.get("output_table_fqn") == cleaned_fqn
            or (root_row.output_task_id and t.get("task_id") == root_row.output_task_id.strip())
        ]
        kept_task_key_set = {t["task_identity_key"] for t in kept_tasks}
        dropped_diag_sigs = {
            json.dumps(d, sort_keys=True, ensure_ascii=False)
            for t in graph["tasks"]
            if t["task_identity_key"] not in kept_task_key_set
            for d in t.get("diagnostics", [])
            if isinstance(d, dict)
        }
        kept_diag_sigs = {
            json.dumps(d, sort_keys=True, ensure_ascii=False)
            for t in kept_tasks
            for d in t.get("diagnostics", [])
            if isinstance(d, dict)
        }
        graph["nodes"] = sorted(kept_nodes, key=lambda n: (n["hop_distance"], n["node_id"]))
        graph["edges"] = kept_edges
        graph["cycles"] = recomputed_cycles
        graph["has_cycle"] = bool(recomputed_cycles)
        graph["tasks"] = kept_tasks
        graph["b3_statements"] = [
            s for t in kept_tasks for s in t.get("b3_statements", []) if isinstance(s, dict)
        ]
        graph["diagnostics"] = unique_diagnostics(
            d for t in kept_tasks for d in t.get("diagnostics", []) if isinstance(d, dict)
        )

    excluded_root_diags = dropped_diag_sigs - kept_diag_sigs
    root_diags = [
        d
        for d in _json_objects(root_row.lineage_diagnostics_json)
        if not truncated
        or json.dumps(d, sort_keys=True, ensure_ascii=False) not in excluded_root_diags
    ]
    graph["diagnostics"] = unique_diagnostics(root_diags + graph["diagnostics"])
    raw_overrides: dict[str, Any] = (
        {} if include_details else {"b2_lineage_json": "", "b3_etl_sql": ""}
    )
    return project_row(
        ZoneBLineageGraphData,
        root_row,
        **graph,
        **raw_overrides,
        truncated=truncated,
        root_table_fqn=cleaned_fqn,
        root_column=norm_col,
        direction=norm_dir,
        hops=hops,
        join_proof_disclaimer=(
            "B2/B3 加工血缘与脱敏 SQL 仅表示离线调度或 ETL 依赖，解析失败字段标为 unknown；"
            "两者均不能充当同义字段判定、主键唯一性或在线 JOIN 证明。"
        ),
        personal_key_required=False,
    )


def reconcile_delivered_batches(engine: Engine, settings: Settings) -> int:
    factory = create_session_factory(engine)
    with factory() as session:
        candidates = session.execute(publication.pending_batches()).all()
    imported = 0
    for pid, bid, uid, _ in candidates:
        request_id = f"dtb_reconcile_{uuid4().hex}"
        try:
            with factory() as session:
                actor = resolve_job_actor(session, user_id=uid, job_id=request_id, project_id=pid)
                require_permission(actor, "builds:manage", project_id=pid)
            result = confirm_import(
                engine, settings, pid, bid, actor=actor, request_id=request_id, automatic=True
            )
            imported += int(result.snapshot_status == "imported")
        except AppError as exc:
            if exc.code != "SNAPSHOT_NOT_DELIVERED":
                logging.getLogger(__name__).warning(
                    "DTB reconciliation skipped batch=%s code=%s", bid, exc.code
                )
    return imported


def confirm_import(
    engine: Engine,
    settings: Settings,
    project_id: str,
    batch_id: str,
    *,
    actor: SessionData,
    request_id: str,
    automatic: bool = False,
) -> DtbPullBatchItem:
    require_permission(actor, "builds:manage", project_id=project_id)
    # Hash the read-only mounted files before acquiring the write lock.
    with database_session(engine) as session:
        _require_warehouse_project(session, project_id, archived_message="归档项目暂停导入")
        cfg = session.get(DtbPullConfig, project_id)
        batch = session.get(DtbPullBatch, batch_id, options=publication.WITHOUT_EXPORTS)
        if not cfg or not batch or batch.project_id != project_id:
            raise _batch_not_found()
        _check_source(cfg, settings)
        publication.require_clean(batch)
        if automatic and not cfg.auto_deliver_and_publish:
            return _serialize_batch(batch, session=session)
        verified = publication.check_delivery(
            session, settings.resolved_zone_a_snapshot_root / "zone_b", cfg, batch
        )
    ts = _utc_now(None)
    with create_session_factory(engine).begin() as session:
        if not automatic and actor.session_id and session.get(AuthSession, actor.session_id):
            actor = lock_grant_actor(session, actor, "builds:manage", project_id=project_id, now=ts)
        else:
            lock_membership_writes(session)
            actor = resolve_job_actor(
                session, user_id=actor.user.user_id, job_id=request_id, project_id=project_id
            )
            require_permission(actor, "builds:manage", project_id=project_id)
        publication.lock_project(session, project_id)
        _require_warehouse_project(session, project_id, archived_message="归档项目暂停导入")
        cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
        _check_source(cfg, settings)
        batch = session.get(DtbPullBatch, batch_id, options=publication.WITHOUT_EXPORTS)
        if not batch or batch.project_id != project_id:
            raise _batch_not_found()
        publication.require_clean(batch)
        if automatic and not cfg.auto_deliver_and_publish:
            return _serialize_batch(batch, session=session)
        replay = bool(batch.build_job_id)
        try:
            publication.enqueue_verified(session, cfg, batch, verified, actor.user.user_id, ts)
        except AppError as exc:
            if exc.code == "CIRCUIT_BREAKER_TRIGGERED" and batch.error_code == exc.code:
                # Persist the locked recheck before propagating the conflict to the caller.
                session.commit()
            raise
        if not replay:
            record_actor_audit(
                session,
                actor,
                action="dtb_snapshot_imported",
                outcome="success",
                request_id=request_id,
                now=ts,
                reason_code=f"project={project_id};batch={batch_id};automatic={automatic}",
            )
        return _serialize_batch(batch, session=session)


def migration_columns(session, settings, project_id, tables, words):
    """Return schema existence only, scoped like the project table detail reader."""
    if not tables:
        return
    cfg = session.get(DtbPullConfig, project_id)
    if not cfg or not _scope(cfg, settings)[1]:
        return
    batch = _resolve_target_succeeded_batch(session, project_id, None)
    if not batch:
        return
    model = ZoneBTableSnapshot
    requested = {}
    for table in tables:
        requested.setdefault(table.rpartition(".")[2], set()).add(table)
    query = (
        select(model.table_fqn, model.columns_json)
        .where(
            model.project_id == project_id,
            model.batch_id == batch.batch_id,
            model.table_name.in_(set(requested)),
        )
        .order_by(model.table_fqn)
    )
    # A second matching catalog makes a short name ambiguous for the whole snapshot.
    unique = {}
    for fqn, raw in session.execute(query):
        for name in requested.get(fqn.rpartition(".")[2], ()):
            if name == fqn or fqn.endswith("." + name):
                unique[name] = None if name in unique else raw
    for table in sorted(tables):
        for col in _safe_json_loads(unique.get(table), []) or []:
            if (
                isinstance(col, dict)
                and isinstance(col.get("column_name"), str)
                and col["column_name"] in words
            ):
                yield table, col["column_name"], batch.batch_id


def migration_lineage(session, settings, project_id, facts):
    """Expose only resolved, current-scope column dependencies. Never include SQL."""
    columns = [f for f in facts if f["reason"] == "column_exists"]
    if not columns:
        return []
    cfg = session.get(DtbPullConfig, project_id)
    if not cfg or not cfg.include_lineage or not _scope(cfg, settings)[1]:
        return []
    batch = _resolve_target_succeeded_batch(session, project_id, None)
    if not batch or any(f["batch"] != batch.batch_id for f in columns):
        return []
    edge = ZoneBLineageEdge
    stmt = (
        select(edge.target_table_fqn, edge.target_column, edge.source_table_fqn, edge.source_column)
        .where(
            edge.project_id == project_id,
            edge.batch_id == batch.batch_id,
            edge.edge_level == "column",
            edge.parse_status == "parsed",
            edge.source_resolution_status == "resolved",
            edge.target_resolution_status == "resolved",
            edge.resolution_warning.is_(None),
            edge.target_column.in_({f["column"] for f in columns}),
            edge.source_column.is_not(None),
            edge.source_table_fqn.is_not(None),
            edge.target_table_fqn.is_not(None),
        )
        .distinct()
        .order_by(
            edge.target_table_fqn, edge.target_column, edge.source_table_fqn, edge.source_column
        )
    )
    results = []
    for target, column, source, upstream in session.execute(stmt):
        for fact in columns:
            if column == fact["column"] and (
                target == fact["table"] or target.endswith("." + fact["table"])
            ):
                results.append(
                    dict(
                        line=fact["line"],
                        target=f"{target}.{column}",
                        source=f"{source}.{upstream}",
                    )
                )
                break
        if len(results) >= 12:
            break
    return results
