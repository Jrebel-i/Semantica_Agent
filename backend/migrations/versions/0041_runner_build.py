"""Freeze the selected runner artifact on each new turn."""

import sqlalchemy as sa
from alembic import op

revision = "0041_runner_build"
down_revision = "0040_success_tickets"


def upgrade():
    op.add_column("chat_runs", sa.Column("runner_build", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("chat_runs", "runner_build")
