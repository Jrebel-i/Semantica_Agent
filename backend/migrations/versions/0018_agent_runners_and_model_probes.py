"""Add agent_runners and model_capability_snapshots tables for S13.2.

Revision ID: 0018_agent_runners_and_model_probes
Revises: 0017_zone_a_dual_model_migration
Create Date: 2026-12-14 22:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018_agent_runners_and_model_probes"
down_revision: str | Sequence[str] | None = "0017_zone_a_dual_model_migration"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_runners",
        sa.Column("agent_id", sa.String(length=64), primary_key=True),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("npm_package", sa.String(length=256), nullable=False),
        sa.Column("protocol_family", sa.String(length=32), nullable=False),
        sa.Column("builtin", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("default_models_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("pinned_version", sa.String(length=64), nullable=False),
        sa.Column("active_version", sa.String(length=64), nullable=True),
        sa.Column("active_image_digest", sa.String(length=128), nullable=True),
        sa.Column("handshake_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("protocol_capabilities_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("candidate_version", sa.String(length=64), nullable=True),
        sa.Column("candidate_image_digest", sa.String(length=128), nullable=True),
        sa.Column(
            "candidate_status", sa.String(length=32), nullable=False, server_default="unverified"
        ),
        sa.Column("rollback_version", sa.String(length=64), nullable=True),
        sa.Column("rollback_image_digest", sa.String(length=128), nullable=True),
        sa.Column(
            "readiness_status", sa.String(length=32), nullable=False, server_default="unverified"
        ),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_latency_ms", sa.Integer(), nullable=True),
        sa.Column("last_diagnostic", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by_user_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "model_capability_snapshots",
        sa.Column("snapshot_id", sa.String(length=64), primary_key=True),
        sa.Column("model_id", sa.String(length=160), nullable=False),
        sa.Column("gateway_base_url", sa.String(length=512), nullable=False),
        sa.Column("gateway_config_version", sa.Integer(), nullable=False),
        sa.Column("vision_status", sa.String(length=24), nullable=False),
        sa.Column("thinking_status", sa.String(length=24), nullable=False),
        sa.Column("thinking_levels_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("probe_status", sa.String(length=24), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("probed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("diagnostic", sa.Text(), nullable=True),
        sa.Column("probed_by_user_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "model_id",
            "gateway_base_url",
            name="uq_model_capability_model_gateway",
        ),
    )
    op.create_index(
        "ix_model_capability_snapshots_model_id",
        "model_capability_snapshots",
        ["model_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_model_capability_snapshots_model_id", table_name="model_capability_snapshots")
    op.drop_table("model_capability_snapshots")
    op.drop_table("agent_runners")
