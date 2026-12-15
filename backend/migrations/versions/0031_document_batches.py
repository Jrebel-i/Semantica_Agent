"""Checkpoint Zone A per physical window without rewriting historical snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "0031_document_batches"
down_revision = "0030_pg_project_scope"


def upgrade():
    op.add_column("zone_a_migration_tasks", sa.Column("batch_plan_sha256", sa.String(64)))
    op.add_column("zone_a_migration_tasks", sa.Column("outstanding_call_id", sa.String(64)))
    # Pre-upgrade, in-flight requests had no gateway correlation id. Use the task
    # id for explicit manual reconciliation before allowing another call.
    tasks = sa.table(
        "zone_a_migration_tasks",
        sa.column("task_id"),
        sa.column("outstanding_call_id"),
        sa.column("stage"),
    )
    op.execute(
        tasks.update()
        .where(tasks.c.stage.in_(["generating", "verifying"]))
        .values(outstanding_call_id=tasks.c.task_id)
    )
    for field in ("start_offset", "end_offset"):
        op.add_column("zone_a_concept_mentions", sa.Column(field, sa.Integer()))
    op.create_table(
        "zone_a_migration_batches",
        sa.Column(
            "task_id",
            sa.String(64),
            sa.ForeignKey("zone_a_migration_tasks.task_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("number", sa.Integer(), primary_key=True),
        sa.Column("anchor_json", sa.Text(), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("generated_json", sa.Text()),
        sa.Column("verified_json", sa.Text()),
    )


def downgrade():
    for field in ("start_offset", "end_offset"):
        op.drop_column("zone_a_concept_mentions", field)
    op.drop_table("zone_a_migration_batches")
    op.drop_column("zone_a_migration_tasks", "outstanding_call_id")
    op.drop_column("zone_a_migration_tasks", "batch_plan_sha256")
