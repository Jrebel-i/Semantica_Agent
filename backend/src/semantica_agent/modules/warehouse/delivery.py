"""Read the most recent completed delivery independently of staged pulls."""

from sqlalchemy import select

from .models import DtbPullBatch


def latest_delivered_batch(session, project_id):
    batch = DtbPullBatch
    return session.execute(
        select(
            batch.batch_id,
            batch.snapshot_status,
            batch.scope_hash,
            batch.manifest_sha256,
            batch.scope_snapshot_json,
            batch.build_job_id,
        )
        .where(
            batch.project_id == project_id,
            batch.status == "succeeded",
            batch.snapshot_status == "imported",
        )
        .order_by(batch.created_at.desc(), batch.batch_id.desc())
        .limit(1)
    ).one_or_none()
