"""Allow a second independent verification model."""

import sqlalchemy as sa
from alembic import op

revision = "0061_secondary_verify_model"
down_revision = "0060_chat_session_pin"

_TABLE = "platform_model_configs"
_COLUMN = "secondary_verify_model"


def _present():
    return any(c["name"] == _COLUMN for c in sa.inspect(op.get_bind()).get_columns(_TABLE))


def upgrade():
    ctx = op.get_context()
    if ctx.as_sql:
        if ctx.dialect.name == "postgresql":
            op.execute(
                f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} VARCHAR(128) NOT NULL DEFAULT ''"
            )
            return
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(128), nullable=False, server_default=""))
        return
    if not _present():
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(128), nullable=False, server_default=""))


def downgrade():
    ctx = op.get_context()
    if ctx.as_sql:
        if ctx.dialect.name == "postgresql":
            op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
            return
        op.drop_column(_TABLE, _COLUMN)
        return
    if _present():
        op.drop_column(_TABLE, _COLUMN)
