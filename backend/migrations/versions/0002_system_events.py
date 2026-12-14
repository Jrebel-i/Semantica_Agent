"""Add system_events table for paginated operational status and auditability.

Revision ID: 0002_system_events
Revises: 0001_foundation_bootstrap
Create Date: 2026-12-14 03:10:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_system_events"
down_revision: str | Sequence[str] | None = "0001_foundation_bootstrap"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "system_events",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_system_events")),
    )
    op.create_index(
        op.f("ix_system_events_project_id"), "system_events", ["project_id"], unique=False
    )
    op.create_index(
        op.f("ix_system_events_created_at"), "system_events", ["created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_system_events_created_at"), table_name="system_events")
    op.drop_index(op.f("ix_system_events_project_id"), table_name="system_events")
    op.drop_table("system_events")
