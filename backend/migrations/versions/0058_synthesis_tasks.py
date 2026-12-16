"""Bind task creation and its incremental baseline to a project-scoped request."""

import sqlalchemy as sa
from alembic import op

revision = "0058_synthesis_tasks"
down_revision = "0057_synthesis_batches"


def upgrade():
    op.create_table(
        "distillation_synthesis_tasks",
        sa.Column("task_id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("key", sa.String(128), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("frozen", sa.JSON(), nullable=False),
        sa.Column("dependencies", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "user_id", "key"),
    )
    op.create_index(
        "ix_synthesis_created", "distillation_synthesis_tasks", ["project_id", "created_at"]
    )


def downgrade():
    op.drop_table("distillation_synthesis_tasks")
