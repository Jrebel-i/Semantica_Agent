"""Persist pinned inputs, full build progress and current releases."""

import sqlalchemy as sa
from alembic import op

revision = "0026_knowledge_builds"
down_revision = "0025_zone_b_publication"


def upgrade():
    op.create_table(
        "knowledge_builds",
        sa.Column(
            "job_id", sa.String(64), sa.ForeignKey("background_jobs.job_id"), primary_key=True
        ),
        sa.Column(
            "project_id",
            sa.String(48),
            sa.ForeignKey("projects.project_id"),
            nullable=False,
            index=True,
        ),
        sa.Column("trigger_reason", sa.String(200), nullable=False),
        sa.Column("base_release", sa.String(32)),
        sa.Column("a_version", sa.Text()),
        sa.Column("b_version", sa.Text()),
        sa.Column("c_commit", sa.Text()),
        sa.Column("manifest", sa.Text(), nullable=False),
        sa.Column("stage", sa.String(20), nullable=False),
        sa.Column("graph_total", sa.Integer(), nullable=False),
        sa.Column("chunk_total", sa.Integer(), nullable=False),
        sa.Column("graph_count", sa.Integer(), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False),
        sa.Column("release_id", sa.String(32), unique=True),
        sa.Column("published_digest", sa.String(64)),
        sa.UniqueConstraint("project_id", "published_digest"),
    )
    op.create_table(
        "knowledge_current",
        sa.Column(
            "project_id", sa.String(48), sa.ForeignKey("projects.project_id"), primary_key=True
        ),
        sa.Column(
            "release_id",
            sa.String(32),
            sa.ForeignKey("knowledge_builds.release_id"),
            nullable=False,
        ),
    )


def downgrade():
    op.drop_table("knowledge_current")
    op.drop_table("knowledge_builds")
