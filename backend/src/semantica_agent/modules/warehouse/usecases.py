"""Zone B DTB metadata pull configuration, integrity gating, and resumable execution."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, event, select, update
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PROJECT_DTB_PULL_KEY,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _as_utc,
    _format_utc,
    _record_audit,
    _utc_now,
)
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse import publication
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
    build_lineage_graph_view,
    parse_zone_b_lineage,
)
from semantica_agent.modules.warehouse.models import (
    DtbPullBatch,
    DtbPullConfig,
    ZoneBLineageEdge,
    ZoneBTableSnapshot,
    ZoneBTaskSnapshot,
)
from semantica_agent.modules.warehouse.parser import (
    normalize_table_coordinates,
    parse_zone_b_tables,
)

PullBatchStatus = Literal[
    "submitted",
    "polling",
    "downloading",
    "succeeded",
    "failed",
    "needs_reconcile",
]

_ACTIVE_PULL_STATUSES = ("submitted", "polling", "downloading", "needs_reconcile")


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


def parse_cron_expr(expr: str) -> _CronSchedule:
    """Validate and parse a 5-field cron expression."""
    fields = expr.strip().split()
    if len(fields) != 5:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Cron expression must have exactly 5 space-separated fields",
        )
    try:
        return _CronSchedule(
            minutes=_parse_cron_field(fields[0], min_val=0, max_val=59),
            hours=_parse_cron_field(fields[1], min_val=0, max_val=23),
            days=_parse_cron_field(fields[2], min_val=1, max_val=31),
            months=_parse_cron_field(fields[3], min_val=1, max_val=12),
            weekdays=_parse_cron_field(fields[4], min_val=0, max_val=7, is_dow=True),
        )
    except ValueError as exc:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message=f"Invalid cron expression '{expr}': {exc}",
        ) from exc


def validate_timezone(tz_name: str) -> ZoneInfo:
    """Validate an IANA timezone name for schedule display and execution."""
    cleaned = tz_name.strip()
    try:
        return ZoneInfo(cleaned)
    except ZoneInfoNotFoundError as exc:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message=f"Unknown timezone '{tz_name}'",
        ) from exc


def cron_matches(schedule: _CronSchedule, local: datetime) -> bool:
    return (
        local.month in schedule.months
        and local.day in schedule.days
        and (local.weekday() + 1) % 7 in schedule.weekdays
        and local.hour in schedule.hours
        and local.minute in schedule.minutes
    )


def compute_next_cron_utc(expr: str, timezone_name: str, *, now: datetime | None = None) -> str:
    """Compute the next scheduled trigger timestamp in UTC ISO-8601 format."""
    schedule = parse_cron_expr(expr)
    tz = validate_timezone(timezone_name)
    base_utc = _utc_now(now).replace(second=0, microsecond=0) + timedelta(minutes=1)
    # Iterate real instants, skipping nonexistent local minutes on DST transitions.
    for _ in range(40 * 24 * 60):
        if cron_matches(schedule, base_utc.astimezone(tz)):
            return _format_utc(base_utc)
        base_utc += timedelta(minutes=1)
    raise AppError(
        status_code=422,
        code="VALIDATION_ERROR",
        message=f"Cron expression '{expr}' has no trigger within 40 days",
    )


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


def row_matches_scope(catalog_name: str, database_name: str, whitelist: Sequence[str]) -> bool:
    """Return True strictly when `(catalog_name, database_name)` falls inside whitelist."""
    cat = catalog_name.strip()
    db = database_name.strip()
    if not cat or not db:
        return False
    fq_db = f"{cat}.{db}"
    return cat in whitelist or fq_db in whitelist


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
            page == idx for idx, page in enumerate(pages_received, 1)
        ), count
    if type(pages_received) is int:
        return pages_received == pages_expected, pages_received
    return False, 0


def _verified_pages(
    poll: PollQueryResult, artifact: DownloadedArtifact
) -> tuple[bool, int, int | None]:
    expected = {n for n in (poll.pages_expected, artifact.pages_expected) if n is not None}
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
            and poll.total_count == artifact.total_count == size
            and all(
                str(row.get("dtb_row_no")) == str(n) and str(row.get("dtb_row_count")) == str(size)
                for n, row in enumerate(artifact.rows, 1)
            )
        ):
            return True, 1, 1
    if len(expected) != 1 or not reports:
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


class DtbIntegrityChecks(BaseModel):
    """Per-batch integrity & authorization checks required before staging Zone B snapshot."""

    business_status_ok: bool = False
    attachment_complete: bool = False
    pagination_contiguous: bool = False
    total_count_matched: bool = False
    scope_authorized: bool = False
    snapshot_immutable_staged: bool = False


class DtbPullConfigItem(BaseModel):
    """Serialized project-level DTB pull configuration & schedule state."""

    project_id: str
    enabled: bool
    cron_expr: str
    timezone: str
    max_deletions: int = 0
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


class UpdateDtbPullConfigInput(BaseModel):
    """Payload for PUT /api/v1/builds/{project_id}/dtb-pull/config."""

    max_deletions: int = Field(default=0, ge=0)
    confirm_scope_change: bool = False
    enabled: bool = False
    cron_expr: str = Field(default="0 2 * * *", min_length=9, max_length=64)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    catalog_whitelist: list[str] = Field(min_length=1, max_length=64)
    include_lineage: bool = True
    sync_dim_index: bool = False
    dim_index_source: str | None = Field(default=None, max_length=128)

    @field_validator("cron_expr", "timezone", "dim_index_source", mode="before")
    @classmethod
    def _strip_fields(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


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
    changed_table_count: int
    table_fqns: list[str] = Field(default_factory=list)
    integrity_checks: DtbIntegrityChecks
    snapshot_status: str
    build_status: str
    deadline_at_utc: str
    started_at_utc: str
    finished_at_utc: str | None = None


class DtbPullOverviewData(BaseModel):
    """Response payload for GET /api/v1/builds/{project_id}/dtb-pull."""

    project_id: str
    project_name: str
    project_type: str
    config: DtbPullConfigItem
    items: list[DtbPullBatchItem] = Field(default_factory=list)
    total: int
    page: int
    page_size: int
    active_batch_id: str | None = None
    latest_succeeded_batch_id: str | None = None


def _require_warehouse_project(session, project_id: str) -> Project:  # type: ignore[no-untyped-def]
    proj = session.scalar(select(Project).where(Project.project_id == project_id))
    if proj is None:
        raise AppError(
            status_code=404,
            code="PROJECT_NOT_FOUND",
            message=f"Project '{project_id}' was not found",
        )
    if proj.project_type != "warehouse":
        raise AppError(
            status_code=422,
            code="PROJECT_NO_WAREHOUSE_ZONE",
            message=(
                f"Project '{project_id}' is knowledge_only and does not support Zone B DTB pulls"
            ),
        )
    return proj


def _ensure_default_config(
    session,  # type: ignore[no-untyped-def]
    project_id: str,
    *,
    settings: Settings,
    ts: datetime,
) -> DtbPullConfig:
    cfg = session.scalar(select(DtbPullConfig).where(DtbPullConfig.project_id == project_id))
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


def _get_pull_key_status(session, project_id: str) -> tuple[bool, str | None]:  # type: ignore[no-untyped-def]
    cred = session.scalar(
        select(Credential).where(
            Credential.owner_type == "project",
            Credential.owner_id == project_id,
            Credential.purpose == PURPOSE_PROJECT_DTB_PULL_KEY,
        )
    )
    if cred is None:
        return False, None
    return True, cred.masked_preview


def _scope(cfg: DtbPullConfig, settings: Settings) -> tuple[list[str], bool]:
    try:
        if (
            cfg.sync_dim_index
            and cfg.dim_index_source not in settings.parsed_dtb_approved_dim_index_sources
        ):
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
    cfg: DtbPullConfig,
    settings: Settings,
    *,
    pull_key_bound: bool,
    pull_key_masked: str | None,
    ts: datetime,
    archived: bool = False,
) -> DtbPullConfigItem:
    wl, valid_scope = _scope(cfg, settings)
    next_utc = (
        compute_next_cron_utc(cfg.cron_expr, cfg.timezone, now=ts)
        if cfg.enabled and not archived
        else None
    )
    return DtbPullConfigItem(
        project_id=cfg.project_id,
        enabled=cfg.enabled,
        max_deletions=cfg.max_deletions,
        scope_approval_required=not valid_scope,
        cron_expr=cfg.cron_expr,
        timezone=cfg.timezone,
        next_trigger_at_utc=next_utc,
        catalog_whitelist=[str(item) for item in wl],
        include_lineage=cfg.include_lineage,
        sync_dim_index=cfg.sync_dim_index,
        dim_index_source=cfg.dim_index_source,
        approved_dim_index_sources=list(settings.parsed_dtb_approved_dim_index_sources),
        scope_hash=cfg.scope_hash,
        pull_key_bound=pull_key_bound,
        pull_key_masked=pull_key_masked,
        gateway_base_url=settings.dtb_gateway_base_url,
        updated_at_utc=_format_utc(cfg.updated_at),
    )


def _serialize_batch(row: DtbPullBatch) -> DtbPullBatchItem:
    scope_obj = _safe_json_loads(row.scope_snapshot_json, {})
    checks_obj = _safe_json_loads(row.integrity_checks_json, {})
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
        raise AppError(
            status_code=409, code="DTB_DIFF_INVALID", message="批次差异记录损坏，请重新核对"
        ) from exc
    return DtbPullBatchItem(
        batch_id=row.batch_id,
        project_id=row.project_id,
        trigger_mode=row.trigger_mode,
        triggered_by_user_id=row.triggered_by_user_id,
        status=row.status,  # type: ignore[arg-type]
        current_stage=row.current_stage,
        failure_stage=row.failure_stage,
        failure_category=row.failure_category,
        error_code=row.error_code,
        error_message=row.error_message,
        catalog_whitelist=[str(x) for x in scope_obj.get("catalog_whitelist", [])],
        include_lineage=bool(scope_obj.get("include_lineage", True)),
        scope_hash=row.scope_hash,
        scope_changed=row.scope_changed,
        deletion_inference_allowed=row.deletion_inference_allowed,
        table_query_key=row.table_query_key,
        task_query_key=row.task_query_key,
        table_row_count=row.table_row_count,
        table_expected_total=row.table_expected_total,
        table_pages_received=row.table_pages_received,
        table_pages_expected=row.table_pages_expected,
        task_row_count=row.task_row_count,
        task_expected_total=row.task_expected_total,
        task_pages_received=row.task_pages_received,
        task_pages_expected=row.task_pages_expected,
        table_artifact_sha256=row.table_artifact_sha256,
        table_artifact_bytes=row.table_artifact_bytes,
        task_artifact_sha256=row.task_artifact_sha256,
        task_artifact_bytes=row.task_artifact_bytes,
        changed_table_count=row.changed_table_count,
        changed_tables=changes.get("changed", []),
        deletion_candidates=changes.get("removed", []),
        manifest_sha256=row.manifest_sha256,
        build_job_id=row.build_job_id,
        table_fqns=[str(x) for x in fqns],
        integrity_checks=DtbIntegrityChecks(**checks_obj),
        snapshot_status=row.snapshot_status,
        build_status=row.build_status,
        deadline_at_utc=_format_utc(row.deadline_at),
        started_at_utc=_format_utc(row.started_at),
        finished_at_utc=_format_utc(row.finished_at) if row.finished_at is not None else None,
    )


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
    ts = _utc_now(now)
    norm_page = max(1, page)
    norm_size = min(max(1, page_size), 100)

    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            proj = _require_warehouse_project(session, project_id)
            cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
            pull_bound, pull_masked = _get_pull_key_status(session, project_id)
            rows = list(
                session.scalars(
                    select(DtbPullBatch)
                    .where(
                        DtbPullBatch.project_id == project_id,
                        DtbPullBatch.scope_hash == cfg.scope_hash,
                    )
                    .order_by(DtbPullBatch.created_at.desc(), DtbPullBatch.batch_id.desc())
                ).all()
            )
            session.commit()
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while loading DTB pull overview",
        ) from exc

    active_batch = next((r.batch_id for r in rows if r.status in _ACTIVE_PULL_STATUSES), None)
    latest_ok = next((r.batch_id for r in rows if r.status == "succeeded"), None)
    total = len(rows)
    start = (norm_page - 1) * norm_size
    sliced = [_serialize_batch(r) for r in rows[start : start + norm_size]]
    return DtbPullOverviewData(
        project_id=proj.project_id,
        project_name=proj.name,
        project_type=proj.project_type,
        config=_serialize_config(
            cfg,
            settings,
            pull_key_bound=pull_bound,
            pull_key_masked=pull_masked,
            ts=ts,
            archived=proj.status != "active",
        ),
        items=sliced,
        total=total,
        page=norm_page,
        page_size=norm_size,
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
        raise AppError(status_code=422, code=exc.code, message=exc.message) from exc

    if not cleaned_whitelist:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="catalog_whitelist must include at least one catalog or catalog.database",
        )
    parse_cron_expr(payload.cron_expr)
    validate_timezone(payload.timezone)

    approved_sources = settings.parsed_dtb_approved_dim_index_sources
    if payload.sync_dim_index:
        source = (payload.dim_index_source or "").strip()
        if not source or source not in approved_sources:
            raise AppError(
                status_code=422,
                code="DIM_INDEX_SOURCE_NOT_APPROVED",
                message=(
                    "sync_dim_index can only be enabled with an approved enumeration/dimension "
                    "index source configured by platform admin"
                ),
            )

    ts = _utc_now(now)
    if payload.enabled:
        compute_next_cron_utc(payload.cron_expr, payload.timezone, now=ts)
    new_scope_hash = compute_scope_hash(
        cleaned_whitelist,
        settings=settings,
        include_lineage=payload.include_lineage,
        sync_dim_index=payload.sync_dim_index,
        dim_index_source=(payload.dim_index_source or "").strip(),
    )

    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            publication.lock_project(session, project_id)
            proj = _require_warehouse_project(session, project_id)
            if proj.status != "active":
                raise AppError(
                    status_code=409,
                    code="PROJECT_ARCHIVED",
                    message=f"Project '{project_id}' is archived; DTB pull updates are suspended",
                )
            cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
            old_scope_hash = cfg.scope_hash
            previous = publication.latest_success(session, project_id)
            if new_scope_hash != old_scope_hash and session.scalar(
                select(DtbPullBatch.batch_id).where(
                    DtbPullBatch.project_id == project_id, DtbPullBatch.status == "needs_reconcile"
                )
            ):
                raise AppError(
                    status_code=409,
                    code="BUILD_QUEUE_LOCKED",
                    message="请先核对提交结果未知的批次，再调整范围",
                )
            if (
                (previous or not _scope(cfg, settings)[1])
                and new_scope_hash != old_scope_hash
                and not payload.confirm_scope_change
            ):
                raise AppError(
                    status_code=409,
                    code="SCOPE_CONFIRMATION_REQUIRED",
                    message="授权范围变更，需要确认后重新建立全量基线",
                )
            if old_scope_hash != new_scope_hash:
                proj.b_table_count = 0
                cfg.baseline_pending = previous is not None
                # A worker using superseded scope must lose its right to commit immediately.
                session.execute(
                    update(DtbPullBatch)
                    .where(
                        DtbPullBatch.project_id == project_id,
                        DtbPullBatch.status.in_(("submitted", "polling", "downloading")),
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
            cfg.max_deletions = payload.max_deletions
            cfg.enabled = payload.enabled
            cfg.cron_expr = payload.cron_expr
            cfg.timezone = payload.timezone
            cfg.catalog_whitelist_json = json.dumps(cleaned_whitelist)
            cfg.include_lineage = payload.include_lineage
            cfg.sync_dim_index = payload.sync_dim_index
            cfg.dim_index_source = (payload.dim_index_source or "").strip() or None
            cfg.scope_hash = new_scope_hash
            cfg.updated_by_user_id = actor.user.user_id
            cfg.updated_at = ts

            action_name = (
                "dtb_pull_scope_changed"
                if old_scope_hash != new_scope_hash
                else "dtb_pull_config_updated"
            )
            _record_audit(
                session,
                action=action_name,
                outcome="success",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"project={project_id};scope_hash={new_scope_hash[:12]}",
            )
            session.commit()
            pull_bound, pull_masked = _get_pull_key_status(session, project_id)
            return _serialize_config(
                cfg,
                settings,
                pull_key_bound=pull_bound,
                pull_key_masked=pull_masked,
                ts=ts,
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while saving DTB pull config",
        ) from exc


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


def _verify_attachment_digest(
    session: Any,
    batch: DtbPullBatch,
    artifact: DownloadedArtifact,
    checks: DtbIntegrityChecks,
    now: datetime | None,
) -> bool:
    if (
        artifact.content_bytes
        and hashlib.sha256(artifact.content_bytes).hexdigest() == artifact.sha256
    ):
        return True
    checks.attachment_complete = False
    _mark_batch_failed(
        session,
        batch,
        stage="verify_integrity",
        category="artifact_digest_mismatch",
        code="DTB_INTEGRITY_CHECK_FAILED",
        message="Metadata attachment is empty or its SHA-256 digest does not match",
        ts=_utc_now(now),
        checks=checks,
    )
    return False


def _matches_reported_totals(count: int, *totals: int | None) -> bool:
    # Poll and download may each omit the total, but at least one must attest it.
    return {total for total in totals if total is not None} == {count}


def _advance_dtb_pull_batch(
    engine: Engine,
    settings: Settings,
    gateway_client: DtbGatewayClient,
    *,
    batch_id: str,
    agent_key: str,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> DtbPullBatchItem:
    # Serialize resumes without keeping a database transaction open across the gateway.
    factory = create_session_factory(engine)
    ts = _utc_now(now)
    with factory.begin() as session:
        batch = session.get(DtbPullBatch, batch_id)
        if not batch:
            raise AppError(status_code=404, code="BATCH_NOT_FOUND", message="批次不存在")
        execution_id = uuid4().hex
        until = ts + timedelta(seconds=45 + settings.dtb_pull_poll_interval_seconds)
        claimed = session.execute(
            update(DtbPullBatch)
            .where(
                DtbPullBatch.batch_id == batch_id,
                DtbPullBatch.status.in_(("submitted", "polling", "downloading")),
                (DtbPullBatch.execution_until.is_(None)) | (DtbPullBatch.execution_until <= ts),
            )
            .values(execution_until=until, execution_id=execution_id)
            .execution_options(synchronize_session=False)
        )
        if not claimed.rowcount:
            session.refresh(batch)
            return _serialize_batch(batch)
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
    agent_key: str,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> DtbPullBatchItem:
    """Execute submit -> persist key -> poll -> download -> integrity checks cleanly."""
    session_factory = create_session_factory(engine)
    ts = _utc_now(now)

    with session_factory() as session:
        batch = session.scalar(select(DtbPullBatch).where(DtbPullBatch.batch_id == batch_id))
        if batch is None:
            raise AppError(status_code=404, code="BATCH_NOT_FOUND", message="Batch not found")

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
                raise AppError(
                    status_code=409,
                    code="DTB_LEASE_LOST",
                    message="拉取任务已转交或授权范围发生变化",
                )

        # Fence every ORM flush, including failure and snapshot writes after a slow reply.
        @event.listens_for(session, "before_flush")
        def check_owner(_session, _context, _instances):
            renew_lease()

        if batch.execution_id != execution_id:
            raise AppError(status_code=409, code="DTB_LEASE_LOST", message="拉取任务已转交")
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
            _mark_batch_failed(
                session,
                batch,
                stage="verify_integrity",
                category="scope_changed",
                code="SCOPE_CHANGED",
                message="拉取范围无法核实",
                ts=ts,
            )
            return _serialize_batch(batch)
        _check_source(cfg, settings)
        include_lineage = bool(scope_obj.get("include_lineage", True))

        prev_succeeded = session.scalar(
            select(DtbPullBatch)
            .where(
                DtbPullBatch.project_id == batch.project_id,
                DtbPullBatch.status == "succeeded",
                DtbPullBatch.batch_id != batch.batch_id,
            )
            .order_by(DtbPullBatch.created_at.desc(), DtbPullBatch.batch_id.desc())
        )
        checks = DtbIntegrityChecks(**_safe_json_loads(batch.integrity_checks_json, {}))

        if batch.current_stage in {"submit_tables", "submit_tasks"}:
            batch.status = "needs_reconcile"
            batch.error_code = "DTB_SUBMIT_OUTCOME_UNKNOWN"
            batch.failure_stage = batch.current_stage
            batch.failure_category = "submit_unknown"
            session.commit()
            return _serialize_batch(batch)

        # --- Stage 1: Metadata Tables Query ---
        if batch.table_artifact_sha256 is None:
            if batch.table_query_key is None:
                batch.current_stage = "submit_tables"
                batch.updated_at = ts
                session.commit()
                try:
                    sub_tables = gateway_client.submit_async_query(
                        agent_key=agent_key,
                        template_id="metadata_tables_v1",
                        sql=build_metadata_tables_sql(
                            whitelist, data_source=settings.dtb_gateway_default_data_source
                        ),
                        env_id=settings.dtb_gateway_env,
                        data_source=settings.dtb_gateway_default_data_source,
                        default_limit=0,
                    )
                except DtbGatewayError as exc:
                    if exc.category == "submit_unknown":
                        batch.status = "needs_reconcile"
                        batch.current_stage = "submit_tables"
                        batch.failure_stage = "submit_tables"
                        batch.failure_category = "submit_unknown"
                        batch.error_code = exc.code
                        batch.error_message = exc.message
                        batch.updated_at = ts
                        _record_audit(
                            session,
                            action="dtb_pull_submit_unknown",
                            outcome="needs_reconcile",
                            request_id=request_id,
                            now=ts,
                            actor_user_id=actor.user.user_id,
                            actor_username=actor.user.username,
                            session_id=actor.session_id,
                            reason_code=f"batch={batch.batch_id}",
                        )
                        session.commit()
                        return _serialize_batch(batch)
                    _mark_batch_failed(
                        session,
                        batch,
                        stage="submit_tables",
                        category=exc.category,
                        code=exc.code,
                        message=exc.message,
                        ts=ts,
                        checks=checks,
                    )
                    return _serialize_batch(batch)

                batch.table_query_key = sub_tables.query_key
                batch.status = "polling"
                batch.current_stage = "poll_tables"
                batch.updated_at = ts
                session.commit()

            # Poll tables using persisted query_key (never re-submits on restart/resume)
            poll_tables_res = None
            for idx in range(settings.dtb_pull_max_sync_polls):
                if idx:
                    renew_lease()
                    session.commit()
                if _utc_now(now) > _as_utc(batch.deadline_at):
                    _mark_batch_failed(
                        session,
                        batch,
                        stage="poll",
                        category="deadline_exceeded",
                        code="DTB_PULL_DEADLINE_EXCEEDED",
                        message="DTB pull exceeded batch deadline while polling tables",
                        ts=_utc_now(now),
                        checks=checks,
                    )
                    return _serialize_batch(batch)
                try:
                    poll_tables_res = gateway_client.poll_query_result(
                        agent_key=agent_key,
                        query_key=batch.table_query_key,
                    )
                except DtbGatewayError as exc:
                    if exc.category == "poll_transient":
                        batch.status = "polling"
                        batch.current_stage = "poll_tables"
                        batch.error_code = exc.code
                        batch.error_message = exc.message
                        batch.updated_at = _utc_now(now)
                        session.commit()
                        return _serialize_batch(batch)
                    _mark_batch_failed(
                        session,
                        batch,
                        stage="poll",
                        category=exc.category,
                        code=exc.code,
                        message=exc.message,
                        ts=_utc_now(now),
                        checks=checks,
                    )
                    return _serialize_batch(batch)

                if poll_tables_res.completed:
                    break
                if (
                    idx + 1 < settings.dtb_pull_max_sync_polls
                    and settings.dtb_pull_poll_interval_seconds > 0
                ):
                    time.sleep(settings.dtb_pull_poll_interval_seconds)

            if poll_tables_res is None or not poll_tables_res.completed:
                batch.status = "polling"
                batch.current_stage = "poll_tables"
                batch.updated_at = _utc_now(now)
                session.commit()
                return _serialize_batch(batch)

            batch.status = "downloading"
            batch.current_stage = "download_tables"
            batch.updated_at = _utc_now(now)
            session.commit()

            try:
                dl_tables = gateway_client.download_query_artifact(
                    agent_key=agent_key,
                    query_key=batch.table_query_key,
                    fmt="json",
                )
            except DtbGatewayError as exc:
                _mark_batch_failed(
                    session,
                    batch,
                    stage="download",
                    category=exc.category,
                    code=exc.code,
                    message=exc.message,
                    ts=_utc_now(now),
                    checks=checks,
                )
                return _serialize_batch(batch)

            if not _verify_attachment_digest(session, batch, dl_tables, checks, now):
                return _serialize_batch(batch)
            t_rows = dl_tables.rows
            t_expected_total = (
                dl_tables.total_count
                if dl_tables.total_count is not None
                else poll_tables_res.total_count
            )
            t_truncated = bool(dl_tables.truncated or poll_tables_res.truncated)
            pages_ok, pages_cnt, t_pages_expected = _verified_pages(poll_tables_res, dl_tables)
            batch.table_row_count = len(t_rows)
            batch.table_expected_total = t_expected_total
            batch.table_pages_received = pages_cnt
            batch.table_pages_expected = t_pages_expected
            batch.table_artifact_sha256 = dl_tables.sha256
            batch.table_artifact_bytes = len(dl_tables.content_bytes)
            batch.raw_tables_json = json.dumps(t_rows, ensure_ascii=False)
            batch.updated_at = _utc_now(now)

            # Verify table pagination, truncation, and expected total before proceeding
            if not pages_ok:
                checks.business_status_ok = True
                checks.attachment_complete = True
                checks.pagination_contiguous = False
                _mark_batch_failed(
                    session,
                    batch,
                    stage="verify_integrity",
                    category="incomplete_pagination",
                    code="DTB_INTEGRITY_CHECK_FAILED",
                    message=(
                        f"Table metadata pagination incomplete: received={pages_cnt}, "
                        f"expected={t_pages_expected}"
                    ),
                    ts=_utc_now(now),
                    checks=checks,
                )
                return _serialize_batch(batch)

            total_ok = not t_truncated and _matches_reported_totals(
                len(t_rows), dl_tables.total_count, poll_tables_res.total_count
            )
            if not total_ok:
                checks.business_status_ok = True
                checks.attachment_complete = True
                checks.pagination_contiguous = True
                checks.total_count_matched = False
                _mark_batch_failed(
                    session,
                    batch,
                    stage="verify_integrity",
                    category="truncated_or_count_mismatch",
                    code="DTB_INTEGRITY_CHECK_FAILED",
                    message=(
                        f"Table metadata completeness check failed: rows={len(t_rows)}, "
                        f"expected_total={t_expected_total}, truncated={t_truncated}"
                    ),
                    ts=_utc_now(now),
                    checks=checks,
                )
                return _serialize_batch(batch)

            fqns: list[str] = []
            seen_fqns: set[str] = set()
            seen_columns: set[tuple[str, str]] = set()
            for row in t_rows:
                cat, db, tbl, fqn, _qualified = normalize_table_coordinates(
                    str(row.get("catalog_name") or ""),
                    str(row.get("database_name") or ""),
                    str(row.get("table_fqn") or row.get("table_name") or ""),
                )
                if not cat or not db or not tbl or not row_matches_scope(cat, db, whitelist):
                    checks.business_status_ok = True
                    checks.attachment_complete = True
                    checks.pagination_contiguous = True
                    checks.total_count_matched = True
                    checks.scope_authorized = False
                    _mark_batch_failed(
                        session,
                        batch,
                        stage="verify_integrity",
                        category="scope_violation",
                        code="DTB_SCOPE_VIOLATION",
                        message=(
                            f"Received unauthorized or malformed table '{cat}.{db}.{tbl}' "
                            f"outside whitelist {whitelist}"
                        ),
                        ts=_utc_now(now),
                        checks=checks,
                    )
                    return _serialize_batch(batch)
                column = (fqn, str(row.get("column_name") or "").strip())
                if column in seen_columns:
                    _mark_batch_failed(
                        session,
                        batch,
                        stage="verify_integrity",
                        category="duplicate_column",
                        code="DTB_INTEGRITY_CHECK_FAILED",
                        message="同一表字段重复，请核对完整清单",
                        ts=_utc_now(now),
                        checks=checks,
                    )
                    return _serialize_batch(batch)
                seen_columns.add(column)
                if fqn not in seen_fqns:
                    seen_fqns.add(fqn)
                    fqns.append(fqn)

            batch.table_fqns_json = json.dumps(sorted(fqns))
            session.commit()

        # --- Stage 2: Metadata Tasks Query (optional when include_lineage=True) ---
        if include_lineage and batch.task_artifact_sha256 is None:
            if batch.task_query_key is None:
                batch.current_stage = "submit_tasks"
                batch.updated_at = _utc_now(now)
                session.commit()
                try:
                    sub_tasks = gateway_client.submit_async_query(
                        agent_key=agent_key,
                        template_id="metadata_tasks_v1",
                        sql=build_metadata_tasks_sql(
                            whitelist, data_source=settings.dtb_gateway_default_data_source
                        ),
                        env_id=settings.dtb_gateway_env,
                        data_source=settings.dtb_gateway_default_data_source,
                        default_limit=0,
                    )
                except DtbGatewayError as exc:
                    if exc.category == "submit_unknown":
                        batch.status = "needs_reconcile"
                        batch.current_stage = "submit_tasks"
                        batch.failure_stage = "submit_tasks"
                        batch.failure_category = "submit_unknown"
                        batch.error_code = exc.code
                        batch.error_message = exc.message
                        batch.updated_at = _utc_now(now)
                        session.commit()
                        return _serialize_batch(batch)
                    _mark_batch_failed(
                        session,
                        batch,
                        stage="submit_tasks",
                        category=exc.category,
                        code=exc.code,
                        message=exc.message,
                        ts=_utc_now(now),
                        checks=checks,
                    )
                    return _serialize_batch(batch)

                batch.task_query_key = sub_tasks.query_key
                batch.status = "polling"
                batch.current_stage = "poll_tasks"
                batch.updated_at = _utc_now(now)
                session.commit()

            poll_tasks_res = None
            for idx in range(settings.dtb_pull_max_sync_polls):
                if idx:
                    renew_lease()
                    session.commit()
                if _utc_now(now) > _as_utc(batch.deadline_at):
                    _mark_batch_failed(
                        session,
                        batch,
                        stage="poll",
                        category="deadline_exceeded",
                        code="DTB_PULL_DEADLINE_EXCEEDED",
                        message="DTB pull exceeded batch deadline while polling tasks",
                        ts=_utc_now(now),
                        checks=checks,
                    )
                    return _serialize_batch(batch)
                try:
                    poll_tasks_res = gateway_client.poll_query_result(
                        agent_key=agent_key,
                        query_key=batch.task_query_key,
                    )
                except DtbGatewayError as exc:
                    if exc.category == "poll_transient":
                        batch.status = "polling"
                        batch.current_stage = "poll_tasks"
                        batch.error_code = exc.code
                        batch.error_message = exc.message
                        batch.updated_at = _utc_now(now)
                        session.commit()
                        return _serialize_batch(batch)
                    _mark_batch_failed(
                        session,
                        batch,
                        stage="poll",
                        category=exc.category,
                        code=exc.code,
                        message=exc.message,
                        ts=_utc_now(now),
                        checks=checks,
                    )
                    return _serialize_batch(batch)

                if poll_tasks_res.completed:
                    break
                if (
                    idx + 1 < settings.dtb_pull_max_sync_polls
                    and settings.dtb_pull_poll_interval_seconds > 0
                ):
                    time.sleep(settings.dtb_pull_poll_interval_seconds)

            if poll_tasks_res is None or not poll_tasks_res.completed:
                batch.status = "polling"
                batch.current_stage = "poll_tasks"
                batch.updated_at = _utc_now(now)
                session.commit()
                return _serialize_batch(batch)

            batch.status = "downloading"
            batch.current_stage = "download_tasks"
            batch.updated_at = _utc_now(now)
            session.commit()

            try:
                dl_tasks = gateway_client.download_query_artifact(
                    agent_key=agent_key,
                    query_key=batch.task_query_key,
                    fmt="json",
                )
            except DtbGatewayError as exc:
                _mark_batch_failed(
                    session,
                    batch,
                    stage="download",
                    category=exc.category,
                    code=exc.code,
                    message=exc.message,
                    ts=_utc_now(now),
                    checks=checks,
                )
                return _serialize_batch(batch)

            if not _verify_attachment_digest(session, batch, dl_tasks, checks, now):
                return _serialize_batch(batch)
            k_rows = dl_tasks.rows
            k_expected_total = (
                dl_tasks.total_count
                if dl_tasks.total_count is not None
                else poll_tasks_res.total_count
            )
            k_truncated = bool(dl_tasks.truncated or poll_tasks_res.truncated)
            k_pages_ok, k_pages_cnt, k_pages_expected = _verified_pages(poll_tasks_res, dl_tasks)
            batch.task_row_count = len(k_rows)
            batch.task_expected_total = k_expected_total
            batch.task_pages_received = k_pages_cnt
            batch.task_pages_expected = k_pages_expected
            batch.task_artifact_sha256 = dl_tasks.sha256
            batch.task_artifact_bytes = len(dl_tasks.content_bytes)
            batch.raw_tasks_json = json.dumps(k_rows, ensure_ascii=False)
            batch.updated_at = _utc_now(now)

            if (
                not k_pages_ok
                or k_truncated
                or not _matches_reported_totals(
                    len(k_rows), dl_tasks.total_count, poll_tasks_res.total_count
                )
            ):
                checks.business_status_ok = True
                checks.attachment_complete = True
                checks.pagination_contiguous = k_pages_ok
                checks.total_count_matched = False
                _mark_batch_failed(
                    session,
                    batch,
                    stage="verify_integrity",
                    category="incomplete_pagination"
                    if not k_pages_ok
                    else "truncated_or_count_mismatch",
                    code="DTB_INTEGRITY_CHECK_FAILED",
                    message="Task metadata completeness or pagination verification failed",
                    ts=_utc_now(now),
                    checks=checks,
                )
                return _serialize_batch(batch)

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
            _mark_batch_failed(
                session,
                batch,
                stage="verify_integrity",
                category="scope_changed",
                code="SCOPE_CHANGED",
                message="项目状态或授权范围已变化，请重新拉取",
                ts=_utc_now(now),
            )
            return _serialize_batch(batch)
        if batch.scope_changed:
            prev_succeeded = None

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
        prev_tables_by_fqn: dict[str, dict[str, Any]] = {}
        prev_batch_id: str | None = None
        if prev_succeeded is not None:
            prev_batch_id = prev_succeeded.batch_id
            prev_rows = session.scalars(
                select(ZoneBTableSnapshot).where(
                    ZoneBTableSnapshot.project_id == batch.project_id,
                    ZoneBTableSnapshot.batch_id == prev_batch_id,
                )
            ).all()
            prev_tables_by_fqn = {
                r.table_fqn: {"columns": _safe_json_loads(r.columns_json, [])} for r in prev_rows
            }

        parsed_tables = parse_zone_b_tables(
            approved_dim_source=cfg.dim_index_source if cfg.sync_dim_index else None,
            raw_rows=raw_table_rows if isinstance(raw_table_rows, list) else [],
            whitelist=whitelist,
            previous_tables_by_fqn=prev_tables_by_fqn,
        )
        raw_task_rows = _safe_json_loads(batch.raw_tasks_json, [])
        lineage_result = parse_zone_b_lineage(
            project_id=batch.project_id,
            raw_task_rows=raw_task_rows if isinstance(raw_task_rows, list) else [],
            parsed_tables=parsed_tables,
            include_lineage=include_lineage,
        )

        tables: list[ZoneBTableSnapshot] = []
        for tbl_item in parsed_tables:
            bundle = lineage_result.table_bundles.get(tbl_item.table_fqn)
            tables.append(
                ZoneBTableSnapshot(
                    snapshot_table_id=f"zbt_{uuid4().hex[:12]}",
                    project_id=batch.project_id,
                    batch_id=batch.batch_id,
                    previous_batch_id=prev_batch_id,
                    catalog_name=tbl_item.catalog_name,
                    database_name=tbl_item.database_name,
                    table_name=tbl_item.table_name,
                    table_fqn=tbl_item.table_fqn,
                    table_layer=tbl_item.table_layer,
                    table_comment=tbl_item.table_comment,
                    output_task_id=tbl_item.output_task_id,
                    query_policy=tbl_item.query_policy,
                    policy_reason=tbl_item.policy_reason,
                    policy_evidence_json=json.dumps(tbl_item.policy_evidence, ensure_ascii=False),
                    columns_json=json.dumps(tbl_item.columns, ensure_ascii=False),
                    partition_columns_json=json.dumps(
                        tbl_item.partition_columns, ensure_ascii=False
                    ),
                    unknown_seq_columns_json=json.dumps(
                        tbl_item.unknown_seq_columns, ensure_ascii=False
                    ),
                    grain_candidates_json=json.dumps(tbl_item.grain_candidates, ensure_ascii=False),
                    field_diffs_json=json.dumps(tbl_item.field_diffs, ensure_ascii=False),
                    diagnostics_json=json.dumps(tbl_item.diagnostics, ensure_ascii=False),
                    b1_ossie_yaml=tbl_item.b1_ossie_yaml,
                    b1_sha256=tbl_item.b1_sha256,
                    schema_core_hash=tbl_item.schema_core_hash,
                    schema_meta_hash=tbl_item.schema_meta_hash,
                    cross_table_candidates_json=json.dumps(
                        tbl_item.cross_table_candidates, ensure_ascii=False
                    ),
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
                    lineage_diagnostics_json=json.dumps(
                        bundle.diagnostics if bundle else [], ensure_ascii=False
                    ),
                    created_at=end_ts,
                )
            )
        try:
            publication.stage(
                batch,
                tables,
                prev_succeeded,
                min(cfg.max_deletions, scope_obj.get("max_deletions", 0)),
                session=session,
            )
        except (ValueError, KeyError, TypeError, AppError) as exc:
            deletion = isinstance(exc, AppError)
            _mark_batch_failed(
                session,
                batch,
                stage="verify_integrity",
                category="deletion_limit_exceeded" if deletion else "manifest_mismatch",
                code=exc.code if deletion else "DTB_MANIFEST_INVALID",
                message=exc.message if deletion else "批次清单核验失败",
                ts=end_ts,
                checks=checks,
            )
            return _serialize_batch(batch)
        session.add_all(tables)
        cfg.baseline_pending = False
        cfg.approved_scope_hash = cfg.scope_hash

        snapshot_task_id_by_key: dict[str, str] = {}
        for task_item in lineage_result.tasks:
            st_id = f"zbtsk_{uuid4().hex[:12]}"
            snapshot_task_id_by_key[task_item.task_identity_key] = st_id
            session.add(
                ZoneBTaskSnapshot(
                    snapshot_task_id=st_id,
                    project_id=batch.project_id,
                    batch_id=batch.batch_id,
                    source_system=task_item.source_system,
                    source_project_name=task_item.source_project_name,
                    task_id=task_item.task_id,
                    version_id=task_item.version_id,
                    task_identity_key=task_item.task_identity_key,
                    task_name=task_item.task_name,
                    task_type=task_item.task_type,
                    dialect=task_item.dialect,
                    parse_status=task_item.parse_status,
                    output_table_raw=task_item.output_table_raw,
                    output_table_fqn=task_item.output_table_fqn,
                    upstream_task_ids_json=json.dumps(
                        task_item.upstream_task_ids, ensure_ascii=False
                    ),
                    resolved_variables_json=json.dumps(
                        task_item.resolved_variables, ensure_ascii=False
                    ),
                    unresolved_variables_json=json.dumps(
                        task_item.unresolved_variables, ensure_ascii=False
                    ),
                    temp_views_json=json.dumps(task_item.temp_views, ensure_ascii=False),
                    b3_statements_json=json.dumps(task_item.b3_statements, ensure_ascii=False),
                    b3_redacted_sql=task_item.b3_redacted_sql,
                    diagnostics_json=json.dumps(task_item.diagnostics, ensure_ascii=False),
                    raw_static_hash=task_item.raw_static_hash,
                    etl_ast_hash=task_item.etl_ast_hash,
                    modified_time_raw=task_item.modified_time_raw,
                    schedule_cron=task_item.schedule_cron,
                    created_at=end_ts,
                )
            )
        session.flush()

        for edge_item in lineage_result.edges:
            session.add(
                ZoneBLineageEdge(
                    edge_id=f"zbedg_{uuid4().hex[:12]}",
                    project_id=batch.project_id,
                    batch_id=batch.batch_id,
                    snapshot_task_id=snapshot_task_id_by_key.get(edge_item.task_identity_key or ""),
                    edge_level=edge_item.edge_level,
                    evidence_source=edge_item.evidence_source,
                    source_raw_ref=edge_item.source_raw_ref,
                    source_table_fqn=edge_item.source_table_fqn,
                    source_column=edge_item.source_column,
                    target_raw_ref=edge_item.target_raw_ref,
                    target_table_fqn=edge_item.target_table_fqn,
                    target_column=edge_item.target_column,
                    expression_redacted=edge_item.expression_redacted,
                    parse_status=edge_item.parse_status,
                    source_resolution_status=edge_item.source_resolution_status,
                    target_resolution_status=edge_item.target_resolution_status,
                    resolution_warning=edge_item.resolution_warning,
                    statement_index=edge_item.statement_index,
                    proves_join_key_uniqueness=False,
                    proves_synonym_field=False,
                    proves_online_join=False,
                    created_at=end_ts,
                )
            )

        proj_row = session.get(Project, batch.project_id)
        if proj_row is not None:
            proj_row.b_table_count = len(parsed_tables)

        batch.integrity_checks_json = json.dumps(final_checks.model_dump())
        batch.status = "succeeded"
        batch.current_stage = "completed"
        batch.failure_stage = None
        batch.failure_category = None
        batch.error_code = None
        batch.error_message = None
        batch.snapshot_status = "staged_readonly"
        batch.finished_at = end_ts
        batch.updated_at = end_ts
        _record_audit(
            session,
            action="dtb_pull_batch_succeeded",
            outcome="success",
            request_id=request_id,
            now=end_ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=(
                f"batch={batch.batch_id};tables={len(cur_fqns)};scope_changed={batch.scope_changed}"
            ),
        )
        session.commit()
        return _serialize_batch(batch)


def _check_schedule(cfg: DtbPullConfig, expected_config_at: datetime | None) -> None:
    if expected_config_at is not None and (
        not cfg.enabled or _as_utc(cfg.updated_at) != _as_utc(expected_config_at)
    ):
        raise AppError(status_code=409, code="SCHEDULE_SKIPPED", message="调度已暂停或配置已变更")


def _check_source(cfg: DtbPullConfig, settings: Settings) -> list[str]:
    if (
        cfg.sync_dim_index
        and cfg.dim_index_source not in settings.parsed_dtb_approved_dim_index_sources
    ):
        raise AppError(
            status_code=422, code="DIM_INDEX_SOURCE_NOT_APPROVED", message="维值来源未获批准"
        )
    whitelist, valid_scope = _scope(cfg, settings)
    if not valid_scope:
        raise AppError(
            status_code=409,
            code="SCOPE_CONFIRMATION_REQUIRED",
            message="范围或来源无法核实，请重新核准",
        )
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

    session_factory = create_session_factory(engine)
    batch_id = f"dtb_{uuid4().hex[:12]}"
    try:
        with session_factory() as session:
            publication.lock_project(session, project_id)
            proj = _require_warehouse_project(session, project_id)
            if proj.status != "active":
                raise AppError(
                    status_code=409,
                    code="PROJECT_ARCHIVED",
                    message=f"Project '{project_id}' is archived; DTB pull is paused",
                )
            cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
            _check_schedule(cfg, expected_config_at)
            whitelist = _check_source(cfg, settings)
            active = session.scalar(
                select(DtbPullBatch).where(
                    DtbPullBatch.project_id == project_id,
                    DtbPullBatch.status.in_(_ACTIVE_PULL_STATUSES),
                )
            )
            if active and (
                active.status == "needs_reconcile" or active.scope_hash != cfg.scope_hash
            ):
                raise AppError(
                    status_code=409,
                    code="BUILD_QUEUE_LOCKED",
                    message="已有待核对或不同授权范围的拉取批次",
                )
            if scheduled_for is not None:
                slot = _as_utc(scheduled_for)
                if (
                    not cfg.enabled
                    or not expected_config_at
                    or slot > ts
                    or (cfg.last_scheduled_at and _as_utc(cfg.last_scheduled_at) >= slot)
                ):
                    raise AppError(
                        status_code=409, code="SCHEDULE_SKIPPED", message="调度已处理或暂停"
                    )
                cfg.last_scheduled_at = slot
            if not active and not cfg.baseline_pending:
                # Coalesce overlapping manual and scheduled commands in either order.
                start = (
                    _as_utc(scheduled_for) if scheduled_for else ts.replace(second=0, microsecond=0)
                )
                active = session.scalar(
                    select(DtbPullBatch).where(
                        DtbPullBatch.project_id == project_id,
                        DtbPullBatch.scope_hash == cfg.scope_hash,
                        DtbPullBatch.trigger_mode == ("manual" if scheduled_for else "scheduled"),
                        DtbPullBatch.created_at >= start,
                        DtbPullBatch.created_at < start + timedelta(minutes=1),
                        DtbPullBatch.status == "succeeded",
                    )
                )
            if active:
                session.commit()
                return _serialize_batch(active)
            # Strictly resolve Project Service Pull Key (zero fallback to user DTB Dev Key).
            resolved_key = resolve_credential_secret(
                engine,
                settings,
                owner_type="project",
                owner_id=project_id,
                purpose=PURPOSE_PROJECT_DTB_PULL_KEY,
            )

            prev_succeeded = session.scalar(
                select(DtbPullBatch)
                .where(
                    DtbPullBatch.project_id == project_id,
                    DtbPullBatch.status == "succeeded",
                )
                .order_by(DtbPullBatch.created_at.desc(), DtbPullBatch.batch_id.desc())
            )
            scope_changed = cfg.baseline_pending or (
                prev_succeeded is not None and prev_succeeded.scope_hash != cfg.scope_hash
            )
            scope_snapshot = {
                "catalog_whitelist": whitelist,
                "include_lineage": cfg.include_lineage,
                "sync_dim_index": cfg.sync_dim_index,
                "reason": payload.reason,
                "max_deletions": cfg.max_deletions,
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
            _record_audit(
                session,
                action="dtb_pull_triggered",
                outcome="started",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"project={project_id};batch={batch_id}",
            )
            session.commit()
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while triggering DTB pull",
        ) from exc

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
) -> DtbPullBatchItem:
    """Resume polling using persisted query keys or explicitly reconcile an unknown submit."""
    require_permission(actor, "builds:manage", project_id=project_id)
    ts = _utc_now(now)

    session_factory = create_session_factory(engine)
    with session_factory() as session:
        proj = _require_warehouse_project(session, project_id)
        if proj.status != "active":
            raise AppError(
                status_code=409,
                code="PROJECT_ARCHIVED",
                message=f"Project '{project_id}' is archived; DTB pull resume is suspended",
            )
        batch = session.scalar(
            select(DtbPullBatch).where(
                DtbPullBatch.batch_id == batch_id,
                DtbPullBatch.project_id == project_id,
            )
        )
        if batch is None:
            raise AppError(
                status_code=404,
                code="BATCH_NOT_FOUND",
                message=f"DTB pull batch '{batch_id}' was not found",
            )
        cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
        _check_schedule(cfg, expected_config_at)
        if batch.status not in ("needs_reconcile", "failed", "succeeded"):
            if batch.scope_hash != cfg.scope_hash:
                _mark_batch_failed(
                    session,
                    batch,
                    stage="verify_integrity",
                    category="scope_changed",
                    code="SCOPE_CHANGED",
                    message="授权范围已变更",
                    ts=ts,
                )
                return _serialize_batch(batch)
            _check_source(cfg, settings)
        if batch.scope_hash != cfg.scope_hash and batch.status != "needs_reconcile":
            raise AppError(
                status_code=404, code="BATCH_NOT_FOUND", message="当前授权范围内无该批次"
            )
        if batch.status in {"succeeded", "failed"}:
            return _serialize_batch(batch)

        if batch.status == "needs_reconcile":
            if payload.reconcile_action != "mark_failed_to_retry":
                raise AppError(
                    status_code=409,
                    code="DTB_SUBMIT_OUTCOME_UNKNOWN",
                    message=(
                        "Batch submit outcome is unknown and cannot auto-resubmit blindly; "
                        "reconcile explicitly before starting a new pull"
                    ),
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
            _record_audit(
                session,
                action="dtb_pull_reconciled",
                outcome="terminated",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"batch={batch_id};project={project_id}",
            )
            session.commit()
            return _serialize_batch(batch)

    resolved_key = resolve_credential_secret(
        engine,
        settings,
        owner_type="project",
        owner_id=project_id,
        purpose=PURPOSE_PROJECT_DTB_PULL_KEY,
    )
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


class ZoneBCatalogTableEntry(BaseModel):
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
    diff_count: int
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


class ZoneBTableDetailData(BaseModel):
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
    field_diffs: list[dict[str, Any]] = Field(default_factory=list)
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
    b2_lineage_json: str
    b3_etl_sql: str
    join_proof_disclaimer: str
    personal_key_required: bool = False


def _resolve_target_succeeded_batch(
    session,  # type: ignore[no-untyped-def]
    project_id: str,
    batch_id: str | None,
) -> DtbPullBatch | None:
    cfg = session.get(DtbPullConfig, project_id)
    query = select(DtbPullBatch).where(
        DtbPullBatch.project_id == project_id, DtbPullBatch.status == "succeeded"
    )
    if cfg:
        query = query.where(DtbPullBatch.scope_hash == cfg.scope_hash, not cfg.baseline_pending)
    if batch_id is not None:
        batch = session.scalar(query.where(DtbPullBatch.batch_id == batch_id))
        if not batch:
            raise AppError(
                status_code=404, code="BATCH_NOT_FOUND", message="当前授权范围内无该批次"
            )
        return batch
    return session.scalar(
        query.order_by(DtbPullBatch.created_at.desc(), DtbPullBatch.batch_id.desc()).limit(1)
    )


def get_zone_b_catalog_tree(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    q: str | None = None,
    batch_id: str | None = None,
    query_policy: str | None = None,
) -> ZoneBCatalogTreeData:
    """Return hierarchical Catalog -> Database -> Table directory without needing personal key."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    norm_policy = query_policy.strip().lower() if query_policy and query_policy.strip() else None
    if norm_policy is not None and norm_policy not in {"queryable", "lineage_only"}:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="query_policy filter must be 'queryable' or 'lineage_only'",
        )
    search_needle = q.strip().lower() if q and q.strip() else ""

    session_factory = create_session_factory(engine)
    with session_factory() as session:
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

        rows = list(
            session.scalars(
                select(ZoneBTableSnapshot)
                .where(
                    ZoneBTableSnapshot.project_id == project_id,
                    ZoneBTableSnapshot.batch_id == target_batch.batch_id,
                )
                .order_by(
                    ZoneBTableSnapshot.catalog_name.asc(),
                    ZoneBTableSnapshot.database_name.asc(),
                    ZoneBTableSnapshot.table_name.asc(),
                )
            ).all()
        )

    queryable_total = sum(1 for r in rows if r.query_policy == "queryable")
    lineage_total = sum(1 for r in rows if r.query_policy == "lineage_only")

    cat_map: dict[str, dict[str, list[ZoneBCatalogTableEntry]]] = {}
    for row in rows:
        if norm_policy is not None and row.query_policy != norm_policy:
            continue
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

        parts = _safe_json_loads(row.partition_columns_json, [])
        unknowns = _safe_json_loads(row.unknown_seq_columns_json, [])
        diffs = _safe_json_loads(row.field_diffs_json, [])
        diags = _safe_json_loads(row.diagnostics_json, [])
        entry = ZoneBCatalogTableEntry(
            table_fqn=row.table_fqn,
            catalog_name=row.catalog_name,
            database_name=row.database_name,
            table_name=row.table_name,
            table_layer=row.table_layer,
            table_comment=row.table_comment,
            query_policy=row.query_policy,
            column_count=len(cols),
            partition_count=len(parts),
            unknown_seq_count=len(unknowns),
            diff_count=len(diffs),
            diagnostic_count=len(diags),
            b1_sha256=row.b1_sha256,
        )
        cat_map.setdefault(row.catalog_name, {}).setdefault(row.database_name, []).append(entry)

    catalog_nodes: list[ZoneBCatalogNode] = []
    for cat_name in sorted(cat_map):
        db_nodes: list[ZoneBCatalogDatabaseNode] = []
        cat_tbl_count = 0
        for db_name in sorted(cat_map[cat_name]):
            tbls = cat_map[cat_name][db_name]
            cat_tbl_count += len(tbls)
            db_nodes.append(
                ZoneBCatalogDatabaseNode(
                    database_name=db_name,
                    table_count=len(tbls),
                    tables=tbls,
                )
            )
        catalog_nodes.append(
            ZoneBCatalogNode(
                catalog_name=cat_name,
                database_count=len(db_nodes),
                table_count=cat_tbl_count,
                databases=db_nodes,
            )
        )

    return ZoneBCatalogTreeData(
        project_id=project_id,
        batch_id=target_batch.batch_id,
        snapshot_at_utc=_format_utc(target_batch.finished_at or target_batch.created_at),
        total_tables=len(rows),
        queryable_count=queryable_total,
        lineage_only_count=lineage_total,
        personal_key_required=False,
        catalogs=catalog_nodes,
    )


def get_zone_b_table_detail(
    engine: Engine,
    settings: Settings,
    project_id: str,
    table_fqn: str,
    *,
    actor: SessionData,
    batch_id: str | None = None,
) -> ZoneBTableDetailData:
    """Inspect single-table B1 schema, partition classification, policy, diffs, and diagnostics."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    cleaned_fqn = table_fqn.strip()
    fqn_parts = [p for p in cleaned_fqn.split(".") if p]
    if len(fqn_parts) != 3 or "/" in cleaned_fqn or "\\" in cleaned_fqn:
        raise AppError(
            status_code=422,
            code="ZONE_B_INVALID_FQN",
            message="table_fqn must be a valid 3-part 'catalog.database.table' identifier",
        )

    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _require_warehouse_project(session, project_id)
        # The B1 YAML may contain approved values. Recheck their source on every read.
        cfg = session.get(DtbPullConfig, project_id)
        if not cfg or not _scope(cfg, settings)[1]:
            raise AppError(
                status_code=403, code="ZONE_B_SCOPE_DENIED", message="当前来源授权不可用"
            )
        target_batch = _resolve_target_succeeded_batch(session, project_id, batch_id)
        if target_batch is None:
            raise AppError(
                status_code=404,
                code="ZONE_B_TABLE_NOT_FOUND",
                message=f"No succeeded Zone B snapshot exists for project '{project_id}'",
            )
        row = session.scalar(
            select(ZoneBTableSnapshot).where(
                ZoneBTableSnapshot.project_id == project_id,
                ZoneBTableSnapshot.batch_id == target_batch.batch_id,
                ZoneBTableSnapshot.table_fqn == cleaned_fqn,
            )
        )
        if row is None:
            raise AppError(
                status_code=404,
                code="ZONE_B_TABLE_NOT_FOUND",
                message=(
                    f"Table '{cleaned_fqn}' was not found in snapshot '{target_batch.batch_id}'"
                ),
            )

    raw_cols = _safe_json_loads(row.columns_json, [])
    b2_doc = _safe_json_loads(row.b2_lineage_json, {})
    b2_edges = b2_doc.get("edges", []) if isinstance(b2_doc, dict) else []
    b2_tasks = b2_doc.get("tasks", []) if isinstance(b2_doc, dict) else []
    lineage_diags = [
        x for x in _safe_json_loads(row.lineage_diagnostics_json, []) if isinstance(x, dict)
    ]
    has_self_cycle = any(
        isinstance(ed, dict)
        and ed.get("source_table_fqn") == ed.get("target_table_fqn") == row.table_fqn
        for ed in b2_edges
    )
    stmt_count = 0
    if b2_tasks:
        stmt_count = len([s for s in (row.b3_etl_sql or "").split("\n\n-- [") if s.strip()])
    return ZoneBTableDetailData(
        project_id=row.project_id,
        batch_id=row.batch_id,
        previous_batch_id=row.previous_batch_id,
        catalog_name=row.catalog_name,
        database_name=row.database_name,
        table_name=row.table_name,
        table_fqn=row.table_fqn,
        table_layer=row.table_layer,
        table_comment=row.table_comment,
        output_task_id=row.output_task_id,
        query_policy=row.query_policy,  # type: ignore[arg-type]
        policy_reason=row.policy_reason,
        policy_evidence=[str(x) for x in _safe_json_loads(row.policy_evidence_json, [])],
        columns=[ZoneBColumnDetail(**c) for c in raw_cols if isinstance(c, dict)],
        partition_columns=[str(x) for x in _safe_json_loads(row.partition_columns_json, [])],
        unknown_seq_columns=[str(x) for x in _safe_json_loads(row.unknown_seq_columns_json, [])],
        grain_candidates=[str(x) for x in _safe_json_loads(row.grain_candidates_json, [])],
        field_diffs=[x for x in _safe_json_loads(row.field_diffs_json, []) if isinstance(x, dict)],
        diagnostics=[x for x in _safe_json_loads(row.diagnostics_json, []) if isinstance(x, dict)],
        cross_table_candidates=[
            x for x in _safe_json_loads(row.cross_table_candidates_json, []) if isinstance(x, dict)
        ],
        b1_file_path=f"b_zone/{row.catalog_name}/{row.database_name}/{row.table_name}.ossie.yaml",
        b1_ossie_yaml=row.b1_ossie_yaml,
        b1_sha256=row.b1_sha256,
        schema_core_hash=row.schema_core_hash,
        schema_meta_hash=row.schema_meta_hash,
        lineage_collected=row.lineage_collected,
        lineage_hash=row.lineage_hash,
        etl_ast_hash=row.etl_ast_hash,
        raw_static_hash=row.raw_static_hash,
        b2_edge_count=len(b2_edges) if isinstance(b2_edges, list) else 0,
        b3_statement_count=stmt_count,
        lineage_has_cycle=has_self_cycle,
        lineage_diagnostics=lineage_diags,
        b2_file_path=f"b_zone/{row.catalog_name}/{row.database_name}/{row.table_name}.lineage.json",
        b3_file_path=f"b_zone/{row.catalog_name}/{row.database_name}/{row.table_name}.etl_task.sql",
        personal_key_required=False,
        sampling_requires_personal_key=True,
        created_at_utc=_format_utc(row.created_at),
    )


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
) -> ZoneBLineageGraphData:
    """Query 1-5 hop B2 lineage graph and redacted B3 ETL SQL for a table or specific column."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    cleaned_fqn = table_fqn.strip()
    fqn_parts = [p for p in cleaned_fqn.split(".") if p]
    if len(fqn_parts) != 3 or "/" in cleaned_fqn or "\\" in cleaned_fqn:
        raise AppError(
            status_code=422,
            code="ZONE_B_INVALID_FQN",
            message="table_fqn must be a valid 3-part 'catalog.database.table' identifier",
        )
    norm_dir = direction.strip().lower()
    if norm_dir not in {"upstream", "downstream", "both"}:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="direction must be one of 'upstream', 'downstream', or 'both'",
        )
    if hops < 1 or hops > 5:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="hops must be between 1 and 5 inclusive",
        )
    norm_col = column_name.strip() if column_name and column_name.strip() else None

    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _require_warehouse_project(session, project_id)
        target_batch = _resolve_target_succeeded_batch(session, project_id, batch_id)
        if target_batch is None:
            raise AppError(
                status_code=404,
                code="ZONE_B_TABLE_NOT_FOUND",
                message=f"No succeeded Zone B snapshot exists for project '{project_id}'",
            )
        all_tables = list(
            session.scalars(
                select(ZoneBTableSnapshot).where(
                    ZoneBTableSnapshot.project_id == project_id,
                    ZoneBTableSnapshot.batch_id == target_batch.batch_id,
                )
            ).all()
        )
        tables_by_fqn = {t.table_fqn: t for t in all_tables}
        root_row = tables_by_fqn.get(cleaned_fqn)
        if root_row is None:
            raise AppError(
                status_code=404,
                code="ZONE_B_TABLE_NOT_FOUND",
                message=(
                    f"Table '{cleaned_fqn}' was not found in snapshot '{target_batch.batch_id}'"
                ),
            )
        if norm_col is not None:
            raw_cols = _safe_json_loads(root_row.columns_json, [])
            col_names = {
                str(c.get("column_name"))
                for c in raw_cols
                if isinstance(c, dict) and c.get("column_name")
            }
            if norm_col not in col_names:
                raise AppError(
                    status_code=404,
                    code="ZONE_B_COLUMN_NOT_FOUND",
                    message=(
                        f"Column '{norm_col}' was not found on table '{cleaned_fqn}' "
                        f"in snapshot '{target_batch.batch_id}'"
                    ),
                )

        task_rows = list(
            session.scalars(
                select(ZoneBTaskSnapshot).where(
                    ZoneBTaskSnapshot.project_id == project_id,
                    ZoneBTaskSnapshot.batch_id == target_batch.batch_id,
                )
            ).all()
        )
        edge_rows = list(
            session.scalars(
                select(ZoneBLineageEdge).where(
                    ZoneBLineageEdge.project_id == project_id,
                    ZoneBLineageEdge.batch_id == target_batch.batch_id,
                )
            ).all()
        )

    task_key_by_snapshot_id: dict[str, str] = {}
    tasks_by_key: dict[str, dict[str, Any]] = {}
    for tr in task_rows:
        task_key_by_snapshot_id[tr.snapshot_task_id] = tr.task_identity_key
        tasks_by_key[tr.task_identity_key] = {
            "task_identity_key": tr.task_identity_key,
            "source_system": tr.source_system,
            "source_project_name": tr.source_project_name,
            "task_id": tr.task_id,
            "version_id": tr.version_id,
            "task_name": tr.task_name,
            "task_type": tr.task_type,
            "dialect": tr.dialect,
            "parse_status": tr.parse_status,
            "output_table_raw": tr.output_table_raw,
            "output_table_fqn": tr.output_table_fqn,
            "upstream_task_ids": [str(x) for x in _safe_json_loads(tr.upstream_task_ids_json, [])],
            "resolved_variables": {
                str(k): str(v) for k, v in _safe_json_loads(tr.resolved_variables_json, {}).items()
            },
            "unresolved_variables": [
                str(x) for x in _safe_json_loads(tr.unresolved_variables_json, [])
            ],
            "temp_views": {
                str(k): [str(v) for v in vs]
                for k, vs in _safe_json_loads(tr.temp_views_json, {}).items()
                if isinstance(vs, list)
            },
            "raw_static_hash": tr.raw_static_hash,
            "etl_ast_hash": tr.etl_ast_hash,
            "modified_time_raw": tr.modified_time_raw,
            "schedule_cron": tr.schedule_cron,
            "b3_redacted_sql": tr.b3_redacted_sql,
            "b3_statements": [
                x for x in _safe_json_loads(tr.b3_statements_json, []) if isinstance(x, dict)
            ],
            "diagnostics": [
                x for x in _safe_json_loads(tr.diagnostics_json, []) if isinstance(x, dict)
            ],
        }

    edge_dicts = [
        {
            "edge_id": er.edge_id,
            "task_identity_key": task_key_by_snapshot_id.get(er.snapshot_task_id or ""),
            "edge_level": er.edge_level,
            "evidence_source": er.evidence_source,
            "source_raw_ref": er.source_raw_ref,
            "source_table_fqn": er.source_table_fqn,
            "source_column": er.source_column,
            "target_raw_ref": er.target_raw_ref,
            "target_table_fqn": er.target_table_fqn,
            "target_column": er.target_column,
            "expression_redacted": er.expression_redacted,
            "parse_status": er.parse_status,
            "source_resolution_status": er.source_resolution_status,
            "target_resolution_status": er.target_resolution_status,
            "resolution_warning": er.resolution_warning,
            "statement_index": er.statement_index,
        }
        for er in edge_rows
    ]
    tables_meta = {
        fqn: {"table_layer": row.table_layer, "query_policy": row.query_policy}
        for fqn, row in tables_by_fqn.items()
    }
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

    root_diags = [
        x for x in _safe_json_loads(root_row.lineage_diagnostics_json, []) if isinstance(x, dict)
    ]
    merged_diags: list[dict[str, Any]] = []
    seen_dk: set[str] = set()
    for d in root_diags + graph["diagnostics"]:
        dk = json.dumps(d, sort_keys=True, ensure_ascii=False)
        if dk not in seen_dk:
            seen_dk.add(dk)
            merged_diags.append(d)

    task_items = [
        ZoneBTaskProjection(
            task_identity_key=t["task_identity_key"],
            source_system=t["source_system"],
            source_project_name=t["source_project_name"],
            task_id=t["task_id"],
            version_id=t["version_id"],
            task_name=t["task_name"],
            task_type=t["task_type"],
            dialect=t["dialect"],
            parse_status=t["parse_status"],
            output_table_raw=t["output_table_raw"],
            output_table_fqn=t["output_table_fqn"],
            upstream_task_ids=t["upstream_task_ids"],
            resolved_variables=t["resolved_variables"],
            unresolved_variables=t["unresolved_variables"],
            temp_views=t["temp_views"],
            raw_static_hash=t["raw_static_hash"],
            etl_ast_hash=t["etl_ast_hash"],
            modified_time_raw=t["modified_time_raw"],
            schedule_cron=t["schedule_cron"],
            b3_redacted_sql=t["b3_redacted_sql"],
            diagnostics=t["diagnostics"],
        )
        for t in graph["tasks"]
    ]
    stmt_items = [ZoneBB3StatementItem(**s) for s in graph["b3_statements"]]

    return ZoneBLineageGraphData(
        project_id=project_id,
        batch_id=target_batch.batch_id,
        root_table_fqn=cleaned_fqn,
        root_column=norm_col,
        direction=norm_dir,  # type: ignore[arg-type]
        hops=hops,
        lineage_collected=root_row.lineage_collected,
        has_cycle=graph["has_cycle"],
        cycles=graph["cycles"],
        lineage_hash=root_row.lineage_hash,
        etl_ast_hash=root_row.etl_ast_hash,
        raw_static_hash=root_row.raw_static_hash,
        nodes=[ZoneBLineageNode(**n) for n in graph["nodes"]],
        edges=[ZoneBLineageEdgeItem(**e) for e in graph["edges"]],
        tasks=task_items,
        b3_statements=stmt_items,
        diagnostics=merged_diags,
        b2_lineage_json=root_row.b2_lineage_json,
        b3_etl_sql=root_row.b3_etl_sql,
        join_proof_disclaimer=(
            "B2/B3 加工血缘与脱敏 SQL 仅表示离线调度或 ETL 依赖，解析失败字段标为 unknown；"
            "两者均不能充当同义字段判定、主键唯一性或在线 JOIN 证明。"
        ),
        personal_key_required=False,
    )


def confirm_import(
    engine: Engine,
    settings: Settings,
    project_id: str,
    batch_id: str,
    *,
    actor: SessionData,
    request_id: str,
) -> DtbPullBatchItem:
    require_permission(actor, "builds:manage", project_id=project_id)
    # Read and hash the mounted files before acquiring the write lock.
    with create_session_factory(engine)() as session:
        _require_warehouse_project(session, project_id)
        cfg = session.get(DtbPullConfig, project_id)
        batch = session.get(DtbPullBatch, batch_id)
        if not cfg or not batch or batch.project_id != project_id:
            raise AppError(status_code=404, code="BATCH_NOT_FOUND", message="批次不存在")
        _check_source(cfg, settings)
        verified = publication.check_delivery(
            session, settings.resolved_zone_a_snapshot_root / "zone_b", cfg, batch
        )
    ts = _utc_now(None)
    with create_session_factory(engine).begin() as session:
        publication.lock_project(session, project_id)
        project = _require_warehouse_project(session, project_id)
        if project.status != "active":
            raise AppError(status_code=409, code="PROJECT_ARCHIVED", message="归档项目暂停导入")
        cfg = _ensure_default_config(session, project_id, settings=settings, ts=ts)
        _check_source(cfg, settings)
        batch = session.get(DtbPullBatch, batch_id)
        if not batch or batch.project_id != project_id:
            raise AppError(status_code=404, code="BATCH_NOT_FOUND", message="批次不存在")
        replay = bool(batch.build_job_id)
        publication.enqueue_verified(
            session,
            cfg,
            batch,
            verified,
            actor.user.user_id,
            ts,
        )
        if not replay:
            _record_audit(
                session,
                action="dtb_snapshot_imported",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"project={project_id};batch={batch_id}",
            )
        return _serialize_batch(batch)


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
    rows = session.execute(
        select(model.table_fqn, model.columns_json)
        .where(
            model.project_id == project_id,
            model.batch_id == batch.batch_id,
            model.table_name.in_({t.split(".")[-1] for t in tables}),
        )
        .order_by(model.table_fqn)
    ).all()
    for table in sorted(tables):
        matches = [r for r in rows if r.table_fqn == table or r.table_fqn.endswith("." + table)]
        if len(matches) != 1:
            continue
        columns = _safe_json_loads(matches[0].columns_json, [])
        for col in columns or []:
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
