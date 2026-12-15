"""Separate verified staging from imported A snapshots and their change events."""

import sqlalchemy as sa
from alembic import op

revision = "0023_zone_a_snapshots"
down_revision = "0022_scrub_b3_previews"


def upgrade():
    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("legacy_baseline", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute("""UPDATE zone_a_migration_tasks SET legacy_baseline=TRUE
        WHERE status='synced' AND version_id IN
        (SELECT published_version_id FROM zone_a_documents
         WHERE published_version_id IS NOT NULL)""")
    op.create_table(
        "zone_a_snapshot_events",
        sa.Column("event_id", sa.Integer(), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("doc_id", sa.String(64), nullable=False),
        sa.Column("version_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_zone_a_events_project", "zone_a_snapshot_events", ["project_id", "event_id"]
    )
    # Pre-0023 'synced' only proved model verification. Preserve the checkpoints,
    # and require a fresh manifest and external import before exposing them.
    op.execute("UPDATE zone_a_documents SET published_version_id=NULL")
    for table in ("zone_a_documents", "zone_a_document_versions"):
        op.execute(
            f"UPDATE {table} SET migration_status='migrating' WHERE migration_status='synced'"
        )
    op.execute("""UPDATE zone_a_migration_tasks SET status='migrating',
        stage=CASE WHEN stale_ignored THEN 'stale_ignored' ELSE 'awaiting_restage' END,
        candidate_manifest_sha256=NULL WHERE status='synced'""")

    # Older pods may finish during rollout. Refuse their unverified sync writes
    # in the same transaction that would advance the document pointer.
    op.add_column(
        "zone_a_document_versions",
        sa.Column(
            "snapshot_sha256",
            sa.String(64),
            sa.CheckConstraint(
                "migration_status <> 'synced' OR snapshot_sha256 IS NOT NULL",
                name="synced_snapshot",
            ),
        ),
    )


def downgrade():
    op.drop_column("zone_a_migration_tasks", "legacy_baseline")
    op.drop_table("zone_a_snapshot_events")
    op.drop_column("zone_a_document_versions", "snapshot_sha256")
