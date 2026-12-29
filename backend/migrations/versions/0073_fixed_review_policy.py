"""Remove the obsolete project-level automatic approval switches."""

import sqlalchemy as sa
from alembic import op

revision = "0073_fixed_review_policy"
down_revision = "0072_interaction_traces"
_TABLE = "project_evolution_policies"
_SCHEMA = "semantica_evolution"
_COLUMNS = ("tier0_auto_enabled", "approval_mode")


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        # PostgreSQL drops the column-local check constraint with approval_mode.
        for name in _COLUMNS:
            op.drop_column(_TABLE, name, schema=_SCHEMA, if_exists=True)
        return
    inspector = sa.inspect(op.get_bind())
    columns = {c["name"] for c in inspector.get_columns(_TABLE)}
    with op.batch_alter_table(_TABLE) as batch:
        for check in inspector.get_check_constraints(_TABLE):
            if "approval_mode" in check["sqltext"]:
                batch.drop_constraint(op.f(check["name"]), type_="check")
        for name in _COLUMNS:
            if name in columns:
                batch.drop_column(name)


def downgrade():
    schema = _SCHEMA if op.get_context().dialect.name == "postgresql" else None
    with op.batch_alter_table(_TABLE, schema=schema) as batch:
        batch.add_column(
            sa.Column("approval_mode", sa.String(24), nullable=False, server_default="manual_all")
        )
        batch.add_column(
            sa.Column("tier0_auto_enabled", sa.Boolean, nullable=False, server_default=sa.false())
        )
        batch.create_check_constraint(
            "approval_mode", "approval_mode IN ('manual_all','tiered_auto')"
        )
