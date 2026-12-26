"""Avoid sorting every matching account to display the first directory pages."""

import sqlalchemy as sa
from alembic import op

revision = "0064_user_directory"
down_revision = "0063_service_account_pages"

_INDEX = "ix_iam_users_directory"


def upgrade():
    op.create_index(
        _INDEX, "iam_users", [sa.text("created_at DESC"), "username"], if_not_exists=True
    )


def downgrade():
    op.drop_index(_INDEX, table_name="iam_users", if_exists=True)
