"""Add optimistic concurrency version columns to projects and iam_roles.

Revision ID: 0006_rbac_and_member_versions
Revises: 0005_projects_isolation
Create Date: 2026-12-14 04:55:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_rbac_and_member_versions"
down_revision: str | Sequence[str] | None = "0005_projects_isolation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "projects",
        sa.Column("members_version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "iam_roles",
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    )


def downgrade() -> None:
    op.drop_column("iam_roles", "version")
    op.drop_column("projects", "members_version")
