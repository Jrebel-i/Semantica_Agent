"""Keep generated alternatives separate from immutable human revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0048_regeneration"
down_revision = "0047_alignment"


def upgrade():
    op.create_table(
        "distillation_regenerations",
        sa.Column("sequence", sa.Integer(), primary_key=True),
        sa.Column("preview_id", sa.String(32), unique=True, nullable=False),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column(
            "proposal_id",
            sa.String(40),
            sa.ForeignKey("distillation_proposals.proposal_id"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column(
            "job_id",
            sa.String(64),
            sa.ForeignKey("background_jobs.job_id"),
            unique=True,
            nullable=False,
        ),
        sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("expert_hint", sa.String(400), nullable=False),
        sa.Column("draft", sa.JSON()),
        sa.Column("draft_digest", sa.String(64)),
        sa.Column("error_code", sa.String(64)),
    )
    op.create_index(
        "ix_regen_proposal", "distillation_regenerations", ["project_id", "proposal_id", "sequence"]
    )


def downgrade():
    op.drop_table("distillation_regenerations")
