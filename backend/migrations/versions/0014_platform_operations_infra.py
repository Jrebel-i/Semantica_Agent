"""Add platform model config and independent infra service health tables.

Revision ID: 0014_platform_operations_infra
Revises: 0013_zone_b_dtb_pulls
Create Date: 2026-12-14 18:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_platform_operations_infra"
down_revision: str | Sequence[str] | None = "0013_zone_b_dtb_pulls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "platform_model_configs",
        sa.Column("config_id", sa.String(length=32), primary_key=True),
        sa.Column("base_url", sa.String(length=512), nullable=False),
        sa.Column(
            "default_distill_model", sa.String(length=128), nullable=False, server_default=""
        ),
        sa.Column("default_verify_model", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by_user_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "infra_services",
        sa.Column("service_id", sa.String(length=32), primary_key=True),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("component", sa.String(length=128), nullable=False),
        sa.Column("endpoint", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("params_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "requires_rebuild",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "health_status",
            sa.String(length=24),
            nullable=False,
            server_default="unconfigured",
        ),
        sa.Column("last_latency_ms", sa.Integer(), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_probe_resource", sa.String(length=128), nullable=True),
        sa.Column(
            "last_probe_cleaned",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("updated_by_user_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("infra_services")
    op.drop_table("platform_model_configs")
