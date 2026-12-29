"""Read the most recent completed delivery independently of staged pulls."""

from sqlalchemy import select

from .models import DtbPullBatch, DtbPullConfig


def latest_delivered_batch(session, project_id):
    batch, config = DtbPullBatch, DtbPullConfig
    return session.execute(
        select(
            batch.batch_id,
            batch.snapshot_status,
            batch.scope_hash,
            batch.manifest_sha256,
            batch.scope_snapshot_json,
            batch.build_job_id,
        )
        .outerjoin(config, config.project_id == batch.project_id)
        .where(
            batch.project_id == project_id,
            batch.status == "succeeded",
            batch.snapshot_status == "imported",
            config.current_batch_id.is_(None) | (config.current_batch_id == batch.batch_id),
        )
        .order_by(
            batch.finished_at.desc().nullslast(),
            batch.created_at.desc(),
            batch.batch_id.desc(),
        )
        .limit(1)
    ).one_or_none()
