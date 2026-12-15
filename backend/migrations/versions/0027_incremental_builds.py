"""Track incremental reuse, frozen comparison reports and automatic source requests."""

import sqlalchemy as sa
from alembic import op

revision = "0027_incremental_builds"
down_revision = "0026_knowledge_builds"


def upgrade():
    op.add_column(
        "knowledge_builds", sa.Column("mode", sa.String(16), nullable=False, server_default="full")
    )
    op.add_column(
        "knowledge_builds",
        sa.Column("reused_chunks", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("knowledge_builds", sa.Column("report_json", sa.Text()))
    op.create_table(
        "knowledge_disables",
        sa.Column(
            "project_id", sa.String(48), sa.ForeignKey("projects.project_id"), primary_key=True
        ),
        sa.Column("ref", sa.Text(), primary_key=True),
        sa.Column("reasons", sa.Text(), nullable=False),
        sa.Column(
            "source_job_id", sa.String(64), sa.ForeignKey("knowledge_builds.job_id"), nullable=False
        ),
    )


def downgrade():
    op.drop_table("knowledge_disables")
    for name in ("report_json", "reused_chunks", "mode"):
        op.drop_column("knowledge_builds", name)
