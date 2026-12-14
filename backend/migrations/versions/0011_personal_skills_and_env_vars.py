"""Add personal skills and encrypted personal environment variables tables.

Revision ID: 0011_personal_skills_and_env_vars
Revises: 0010_zone_c_semantics
Create Date: 2026-12-14 16:30:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_personal_skills_and_env_vars"
down_revision: str | Sequence[str] | None = "0010_zone_c_semantics"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "personal_skills",
        sa.Column("skill_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("iam_users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("skill_md_content", sa.Text(), nullable=False),
        sa.Column("files_json", sa.Text(), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("total_size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source_type", sa.String(length=16), nullable=False, server_default="online"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_user_id", "name", name="uq_personal_skills_owner_name"),
    )
    op.create_index("ix_personal_skills_owner", "personal_skills", ["owner_user_id"])

    op.create_table(
        "personal_env_vars",
        sa.Column("env_var_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("iam_users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("is_secret", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("plain_value", sa.Text(), nullable=True),
        sa.Column("masked_value", sa.String(length=64), nullable=True),
        sa.Column("key_version", sa.String(length=32), nullable=True),
        sa.Column("nonce_b64", sa.String(length=64), nullable=True),
        sa.Column("ciphertext_b64", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_user_id", "key", name="uq_personal_env_vars_owner_key"),
    )
    op.create_index("ix_personal_env_vars_owner", "personal_env_vars", ["owner_user_id"])


def downgrade() -> None:
    op.drop_index("ix_personal_env_vars_owner", table_name="personal_env_vars")
    op.drop_table("personal_env_vars")
    op.drop_index("ix_personal_skills_owner", table_name="personal_skills")
    op.drop_table("personal_skills")
