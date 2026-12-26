"""Fit existing client ID components and index one owner's ordered account pages."""

import sqlalchemy as sa
from alembic import op

revision = "0063_service_account_pages"
down_revision = "0062_per_request_checkpoints"

_TABLE = "mcp_service_accounts"
_INDEX = "ix_mcp_service_accounts_owner_page"


def upgrade():
    # sa_{project}_{username}_{suffix}, including existing 48-character project IDs.
    # SQLite already stores these strings intact. Do not rebuild a parent of mcp_sessions.
    if op.get_context().dialect.name == "postgresql":
        op.alter_column(_TABLE, "client_id", type_=sa.String(149))
    op.create_index(
        _INDEX,
        _TABLE,
        ["owner_user_id", sa.text("created_at DESC"), sa.text("sa_id DESC")],
        if_not_exists=True,
    )


def downgrade():
    # Let PostgreSQL reject the downgrade if it would truncate an issued client ID.
    if op.get_context().dialect.name == "postgresql":
        op.alter_column(_TABLE, "client_id", type_=sa.String(128))
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
