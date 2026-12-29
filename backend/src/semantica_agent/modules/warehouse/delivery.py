"""One B_latest selector for all projections, independent of staged pulls."""

from sqlalchemy import select

from .models import DtbPullBatch, DtbPullConfig


def delivered_query(project_id, *columns):
    batch, config = DtbPullBatch, DtbPullConfig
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
            | (config.current_batch_id.is_(None) & (config.scope_epoch == 1)),
        )
        .order_by(
            batch.finished_at.desc().nullslast(), batch.created_at.desc(), batch.batch_id.desc()
        )
        .limit(1)
    )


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
