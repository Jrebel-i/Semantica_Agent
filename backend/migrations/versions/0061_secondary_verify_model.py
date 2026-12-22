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
    if op.get_context().as_sql or not _present():
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(128), nullable=False, server_default=""))


def downgrade():
    if op.get_context().as_sql or _present():
        op.drop_column(_TABLE, _COLUMN)
