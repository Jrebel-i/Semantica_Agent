"""Add DingTalk identity columns to iam_users and single-use OAuth states table.

Revision ID: 0007_dingtalk_oauth_and_identities
Revises: 0006_rbac_and_member_versions
Create Date: 2026-12-14 06:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_dingtalk_oauth_and_identities"
down_revision: str | Sequence[str] | None = "0006_rbac_and_member_versions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("iam_users") as batch_op:
        batch_op.add_column(sa.Column("dingtalk_union_id", sa.String(length=128), nullable=True))
        batch_op.add_column(sa.Column("dingtalk_open_id", sa.String(length=128), nullable=True))
        batch_op.add_column(sa.Column("dingtalk_corp_id", sa.String(length=128), nullable=True))
        batch_op.create_index(
            "ix_iam_users_dingtalk_union_id",
            ["dingtalk_union_id"],
            unique=True,
        )

    op.create_table(
        "dingtalk_oauth_states",
        sa.Column("state_hash", sa.String(length=64), primary_key=True),
        sa.Column("browser_bind_hash", sa.String(length=64), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("return_to", sa.String(length=512), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_dingtalk_oauth_states_expires_at",
        "dingtalk_oauth_states",
        ["expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_dingtalk_oauth_states_expires_at", table_name="dingtalk_oauth_states")
    op.drop_table("dingtalk_oauth_states")
    with op.batch_alter_table("iam_users") as batch_op:
        batch_op.drop_index("ix_iam_users_dingtalk_union_id")
        batch_op.drop_column("dingtalk_corp_id")
        batch_op.drop_column("dingtalk_open_id")
        batch_op.drop_column("dingtalk_union_id")
