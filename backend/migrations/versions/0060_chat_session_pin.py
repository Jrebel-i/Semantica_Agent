"""Persist each owner's session pin without changing activity timestamps."""

import sqlalchemy as sa
from alembic import op

revision = "0060_chat_session_pin"
down_revision = "0059_pg_only"

_TABLE = "chat_sessions"
_INDEX = "ix_chat_sessions_history"
_SCOPE = ["owner_user_id", "project_id", "lifecycle"]
_ORDER = ["updated_at", "session_id"]
_UP_COLS = [*_SCOPE, "pinned", *_ORDER]
_DOWN_COLS = [*_SCOPE, *_ORDER]


def _offline():
    return bool(op.get_context().as_sql)


def _state():
    inspector = sa.inspect(op.get_bind())
    columns = {col["name"] for col in inspector.get_columns(_TABLE)}
    indexes = {idx["name"]: list(idx["column_names"]) for idx in inspector.get_indexes(_TABLE)}
    return columns, indexes


def upgrade():
    if _offline():
        op.drop_index(_INDEX, table_name=_TABLE)
        op.add_column(
            _TABLE,
            sa.Column("pinned", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
        op.create_index(_INDEX, _TABLE, _UP_COLS)
        return
    # Native DDL avoids SQLite table recreation (which cascades child deletes) and
    # inspects live schema state so interrupted multi-step runs recover cleanly on retry.
    columns, indexes = _state()
    if _INDEX in indexes and indexes[_INDEX] != _UP_COLS:
        op.drop_index(_INDEX, table_name=_TABLE)
        indexes.pop(_INDEX, None)
    if "pinned" not in columns:
        op.add_column(
            _TABLE,
            sa.Column("pinned", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    if _INDEX not in indexes:
        op.create_index(_INDEX, _TABLE, _UP_COLS)


def downgrade():
    if _offline():
        op.drop_index(_INDEX, table_name=_TABLE)
        op.drop_column(_TABLE, "pinned")
        op.create_index(_INDEX, _TABLE, _DOWN_COLS)
        return
    columns, indexes = _state()
    if _INDEX in indexes and indexes[_INDEX] != _DOWN_COLS:
        op.drop_index(_INDEX, table_name=_TABLE)
        indexes.pop(_INDEX, None)
    if "pinned" in columns:
        op.drop_column(_TABLE, "pinned")
    if _INDEX not in indexes:
        op.create_index(_INDEX, _TABLE, _DOWN_COLS)
