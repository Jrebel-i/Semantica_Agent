"""Run one periodic DTB scan, reusing the manual pull and recovery paths."""

import argparse
import logging
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import Engine, and_, select

from semantica_agent.config import Settings, get_settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.gateway import DtbGatewayClient, HttpDtbGatewayClient
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig
from semantica_agent.modules.warehouse.usecases import (
    ResumeDtbPullBatchInput,
    TriggerDtbPullInput,
    cron_matches,
    parse_cron_expr,
    resume_dtb_pull_batch,
    trigger_dtb_pull,
    validate_timezone,
)

logger = logging.getLogger(__name__)


def latest_due_slot(config: DtbPullConfig, now: datetime) -> datetime | None:
    """Coalesce missed minutes into one slot, never backdating a new configuration."""
    schedule = parse_cron_expr(config.cron_expr)
    zone = validate_timezone(config.timezone)
    minute = _as_utc(now).replace(second=0, microsecond=0)
    for offset in range(6):
        slot = minute - timedelta(minutes=offset)
        if slot < _as_utc(config.updated_at):
            break
        if config.last_scheduled_at and slot <= _as_utc(config.last_scheduled_at):
            break
        if cron_matches(schedule, slot.astimezone(zone)):
            return slot
    return None


def run_due_pulls(
    engine: Engine, settings: Settings, gateway: DtbGatewayClient, *, now: datetime | None = None
) -> int:
    """Run at most one new pull per project and return the number of failed projects."""
    sessions = create_session_factory(engine)
    with sessions() as session:
        # Fetch only the batch identifiers needed for recovery, never raw exports.
        configs = session.execute(
            select(
                DtbPullConfig,
                DtbPullBatch.batch_id,
                DtbPullBatch.triggered_by_user_id,
                DtbPullBatch.deadline_at,
            )
            .join(Project, Project.project_id == DtbPullConfig.project_id)
            .outerjoin(
                DtbPullBatch,
                and_(
                    DtbPullBatch.project_id == DtbPullConfig.project_id,
                    DtbPullBatch.trigger_mode.in_(("manual", "scheduled")),
                    DtbPullBatch.scope_hash == DtbPullConfig.scope_hash,
                    # Submission markers without a persisted key are reconciled, never re-submitted.
                    DtbPullBatch.status.in_(("submitted", "polling", "downloading")),
                ),
            )
            .where(
                DtbPullConfig.enabled.is_(True),
                Project.status == "active",
                Project.project_type == "warehouse",
            )
            .order_by(DtbPullBatch.deadline_at.asc().nulls_last(), DtbPullConfig.project_id)
        ).all()

    failures = 0
    for cfg, pending_id, initiator, deadline in configs:
        project_id = cfg.project_id
        request_id = f"dtb_schedule_{uuid4().hex}"
        try:
            scan_time = _utc_now(now)
            # Leave the due slot unclaimed until the expired batch has been closed.
            expired = deadline is not None and _as_utc(deadline) <= scan_time
            slot = None if expired else latest_due_slot(cfg, scan_time)
            if pending_id is None and slot is None:
                continue
            with sessions() as session:
                actor = resolve_job_actor(
                    session,
                    user_id=cfg.updated_by_user_id or "",
                    job_id=request_id,
                    project_id=project_id,
                )
                require_permission(actor, "builds:manage", project_id=project_id)
                if pending_id and expired:
                    # Closing an expired batch makes zero external calls; use the authorized
                    # scheduler identity so a revoked manual initiator cannot wedge the schedule.
                    resume_actor = actor
                elif initiator and initiator != cfg.updated_by_user_id:
                    resume_actor = resolve_job_actor(
                        session, user_id=initiator, job_id=request_id, project_id=project_id
                    )
                else:
                    resume_actor = actor

            if slot:
                batch = trigger_dtb_pull(
                    engine,
                    settings,
                    gateway,
                    project_id,
                    TriggerDtbPullInput(reason="scheduled"),
                    actor=actor,
                    request_id=request_id,
                    now=now,
                    scheduled_for=slot,
                    expected_config_at=cfg.updated_at,
                )
            if pending_id:
                batch = resume_dtb_pull_batch(
                    engine,
                    settings,
                    gateway,
                    project_id,
                    pending_id,
                    ResumeDtbPullBatchInput(),
                    actor=resume_actor,
                    request_id=request_id,
                    now=now,
                    expected_config_at=cfg.updated_at,
                    close_expired_only=expired,
                )
            if (
                batch.snapshot_status == "staged_readonly"
                and batch.error_code == "CIRCUIT_BREAKER_TRIGGERED"
            ):
                logger.error(
                    "DTB project=%s batch=%s scope=%s status=%s code=%s %s",
                    project_id,
                    batch.batch_id,
                    batch.scope_hash,
                    batch.snapshot_status,
                    batch.error_code,
                    batch.error_message,
                )
                failures += 1
            elif batch.status in {"failed", "needs_reconcile"}:
                logger.error(
                    "DTB project=%s batch=%s status=%s", project_id, batch.batch_id, batch.status
                )
                failures += 1
        except AppError as exc:
            if exc.code != "SCHEDULE_SKIPPED":
                logger.error("DTB project=%s request=%s code=%s", project_id, request_id, exc.code)
                failures += 1
        except Exception as exc:
            # Isolate projects without leaking gateway payloads or SQL parameters into logs.
            logger.error(
                "DTB project=%s request=%s error=%s", project_id, request_id, type(exc).__name__
            )
            failures += 1
    return failures


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    settings = get_settings()
    engine = create_db_engine(settings.database_url)
    try:
        return int(run_due_pulls(engine, settings, HttpDtbGatewayClient(settings)) > 0)
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
