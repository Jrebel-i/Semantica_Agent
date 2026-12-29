"""One B_latest selector for all projections, independent of staged pulls."""

from sqlalchemy import exists, select
from sqlalchemy.orm import aliased

from .models import DtbPullBatch, DtbPullConfig


def delivered_query(project_id, *columns):
    batch, config = DtbPullBatch, DtbPullConfig
    reset = aliased(DtbPullBatch)
    no_later_reset = ~exists(
        select(1).where(
            reset.project_id == batch.project_id,
            reset.status == "succeeded",
            reset.scope_changed.is_(True),
            reset.created_at >= batch.created_at,
            reset.batch_id != batch.batch_id,
        )
    )
    return (
        select(*columns)
        .select_from(batch)
        .join(config, config.project_id == batch.project_id)
        .where(
            batch.project_id == project_id,
            batch.status == "succeeded",
            batch.snapshot_status == "imported",
            config.baseline_pending.is_(False),
            config.scope_hash == batch.scope_hash,
            config.approved_scope_hash == batch.scope_hash,
            # 0071 did not backfill legacy deliveries. Never revive them after a scope reset.
            (config.current_batch_id == batch.batch_id)
            | (config.current_batch_id.is_(None) & (config.scope_epoch == 1) & no_later_reset),
        )
        .order_by(
            batch.finished_at.desc().nullslast(), batch.created_at.desc(), batch.batch_id.desc()
        )
        .limit(1)
    )


def current_batch_id(session, config):
    if config.current_batch_id is None and config.scope_epoch == 1:
        legacy = latest_delivered_batch(session, config.project_id)
        return legacy.batch_id if legacy else None
    return config.current_batch_id


def latest_delivered_batch(session, project_id):
    batch = DtbPullBatch
    return session.execute(
        delivered_query(
            project_id,
            batch.batch_id,
            batch.snapshot_status,
            batch.scope_hash,
            batch.manifest_sha256,
            batch.scope_snapshot_json,
            batch.build_job_id,
        )
    ).one_or_none()
