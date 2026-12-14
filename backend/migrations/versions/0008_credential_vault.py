"""Add encrypted multi-purpose credentials vault and resumable KEK rotation runs.

Revision ID: 0008_credential_vault
Revises: 0007_dingtalk_oauth_and_identities
Create Date: 2026-12-14 07:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_credential_vault"
down_revision: str | Sequence[str] | None = "0007_dingtalk_oauth_and_identities"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "credentials",
        sa.Column("credential_id", sa.String(length=64), primary_key=True),
        sa.Column("owner_type", sa.String(length=16), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("key_version", sa.String(length=32), nullable=False),
        sa.Column("nonce_b64", sa.String(length=32), nullable=False),
        sa.Column("ciphertext_b64", sa.Text(), nullable=False),
        sa.Column("masked_preview", sa.String(length=64), nullable=False),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "owner_type", "owner_id", "purpose", name="uq_credentials_owner_purpose"
        ),
    )
    op.create_index("ix_credentials_key_version", "credentials", ["key_version"], unique=False)

    op.create_table(
        "credential_rotation_runs",
        sa.Column("run_id", sa.String(length=64), primary_key=True),
        sa.Column("target_key_version", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("total_count", sa.Integer(), nullable=False),
        sa.Column("rotated_count", sa.Integer(), nullable=False),
        sa.Column("verified_count", sa.Integer(), nullable=False),
        sa.Column("last_credential_id", sa.String(length=64), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("initiated_by_user_id", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("credential_rotation_runs")
    op.drop_index("ix_credentials_key_version", table_name="credentials")
    op.drop_table("credentials")
