"""Record the previous and target releases atomically with every restore."""

import sqlalchemy as sa
from alembic import op

revision = "0028_release_rollbacks"
down_revision = "0027_incremental_builds"


def upgrade():
    op.create_table(
        "knowledge_rollbacks",
        sa.Column("rollback_id", sa.String(32), primary_key=True),
        sa.Column(
            "project_id", sa.String(48), sa.ForeignKey("projects.project_id"), nullable=False
        ),
        sa.Column(
            "previous", sa.String(32), sa.ForeignKey("knowledge_builds.release_id"), nullable=False
        ),
        sa.Column(
            "target", sa.String(32), sa.ForeignKey("knowledge_builds.release_id"), nullable=False
        ),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("knowledge_rollbacks")
