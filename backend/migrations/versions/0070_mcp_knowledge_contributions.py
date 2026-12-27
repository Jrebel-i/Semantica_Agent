"""Require separate opt-ins for MCP service accounts and project governance."""

import sqlalchemy as sa
from alembic import op

revision = "0070_mcp_knowledge_contributions"
down_revision = "0069_evolution_governance_ext"


def _flags(pg):
    schema = "semantica_evolution" if pg else None
    public = "public" if pg else None
    return (
        ("mcp_service_accounts", "allow_knowledge_contributions", public),
        ("project_evolution_policies", "allow_mcp_knowledge_contributions", schema),
    )


def _has_column(table, name):
    return any(c["name"] == name for c in sa.inspect(op.get_bind()).get_columns(table))


def upgrade():
    pg = op.get_context().dialect.name == "postgresql"
    for table, name, schema in _flags(pg):
        if pg or not _has_column(table, name):
            op.add_column(
                table,
                sa.Column(name, sa.Boolean, nullable=False, server_default=sa.false()),
                schema=schema,
                if_not_exists=pg,
            )


def downgrade():
    pg = op.get_context().dialect.name == "postgresql"
    for table, name, schema in reversed(_flags(pg)):
        if pg or _has_column(table, name):
            op.drop_column(table, name, schema=schema, if_exists=pg)
