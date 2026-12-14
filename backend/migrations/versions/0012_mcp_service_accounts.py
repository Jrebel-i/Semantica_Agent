"""Add project-scoped MCP service accounts table.

Revision ID: 0012_mcp_service_accounts
Revises: 0011_personal_skills_and_env_vars
Create Date: 2026-12-14 17:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012_mcp_service_accounts"
down_revision: str | Sequence[str] | None = "0011_personal_skills_and_env_vars"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "mcp_service_accounts",
        sa.Column("sa_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("iam_users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            sa.String(length=64),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("client_id", sa.String(length=128), nullable=False),
        sa.Column("name_suffix", sa.String(length=32), nullable=False),
        sa.Column("scope", sa.String(length=32), nullable=False),
        sa.Column("required_permissions_json", sa.Text(), nullable=False),
        sa.Column("secret_prefix", sa.String(length=64), nullable=False),
        sa.Column("secret_salt", sa.String(length=64), nullable=False),
        sa.Column("secret_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_reason", sa.String(length=128), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("client_id", name="uq_mcp_service_accounts_client_id"),
    )
    op.create_index("ix_mcp_service_accounts_owner", "mcp_service_accounts", ["owner_user_id"])
    op.create_index("ix_mcp_service_accounts_project", "mcp_service_accounts", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_mcp_service_accounts_project", table_name="mcp_service_accounts")
    op.drop_index("ix_mcp_service_accounts_owner", table_name="mcp_service_accounts")
    op.drop_table("mcp_service_accounts")
