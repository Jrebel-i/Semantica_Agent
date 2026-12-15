"""Persist personal model discovery independently from per-runner choices."""

import sqlalchemy as sa
from alembic import op

revision = "0024_personal_model_pool"
down_revision = "0023_zone_a_snapshots"


def upgrade():
    op.create_table(
        "personal_model_catalogs",
        sa.Column(
            "credential_id",
            sa.String(64),
            sa.ForeignKey("credentials.credential_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("binding_ref", sa.String(64), nullable=False),
        sa.Column("sync_id", sa.String(32), nullable=False),
        sa.Column("models_json", sa.Text(), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True)),
        sa.Column("sync_failed", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "personal_model_bindings",
        sa.Column(
            "user_id",
            sa.String(64),
            sa.ForeignKey("iam_users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "agent_id",
            sa.String(64),
            sa.ForeignKey("agent_runners.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("model_ids_json", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("personal_model_bindings")
    op.drop_table("personal_model_catalogs")
