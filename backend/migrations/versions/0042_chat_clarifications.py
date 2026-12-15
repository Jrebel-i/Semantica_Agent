"""A turn owns at most one clarification and its revision history."""

import sqlalchemy as sa
from alembic import op

revision = "0042_chat_clarifications"
down_revision = "0041_runner_build"


def upgrade():
    op.add_column("chat_runs", sa.Column("clarification", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("chat_runs", "clarification")
