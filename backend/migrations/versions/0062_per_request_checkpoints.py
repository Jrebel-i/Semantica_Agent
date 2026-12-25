"""Persist individual migration calls and synthesis continuation progress."""

import sqlalchemy as sa
from alembic import op

revision = "0062_per_request_checkpoints"
down_revision = "0061_secondary_verify_model"

_CALLS = "zone_a_migration_calls"
_INDEX = "ix_zone_a_migration_calls_lookup"
_COLUMNS = {
    "distillation_map_batches": (
        ("group_digest", sa.String(64), ""),
        ("candidate_digest", sa.String(64), ""),
        ("protocol_version", sa.String(32), "legacy"),
        ("role", sa.String(32), ""),
        ("repair_round", sa.Integer(), "0"),
        ("request_ids", sa.JSON(), "[]"),
    ),
    "distillation_synthesis_runs": (("continuation_count", sa.Integer(), "0"),),
}


def _columns(*, adding):
    ctx = op.get_context()
    for table, columns in _COLUMNS.items():
        if not ctx.as_sql:
            present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        for name, kind, default in columns:
            if not ctx.as_sql and (name in present) == adding:
                continue
            column = sa.Column(name, kind, nullable=False, server_default=default)
            if ctx.as_sql and ctx.dialect.name == "postgresql":
                if adding:
                    ddl = sa.schema.CreateColumn(column).compile(dialect=ctx.dialect)
                    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {ddl}")
                else:
                    op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {name}")
            elif adding:
                op.add_column(table, column)
            else:
                op.drop_column(table, name)


def _has_index():
    return any(i["name"] == _INDEX for i in sa.inspect(op.get_bind()).get_indexes(_CALLS))


def upgrade():
    _columns(adding=True)
    offline = op.get_context().as_sql
    if offline or not sa.inspect(op.get_bind()).has_table(_CALLS):
        op.create_table(
            _CALLS,
            sa.Column("call_id", sa.String(64), primary_key=True),
            sa.Column(
                "task_id",
                sa.String(64),
                sa.ForeignKey("zone_a_migration_tasks.task_id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("batch_number", sa.Integer, nullable=False),
            sa.Column("stage", sa.String(32), nullable=False),
            sa.Column("role", sa.String(32), nullable=False, server_default=""),
            sa.Column("model_name", sa.String(128), nullable=False),
            sa.Column("request_sha256", sa.String(64), nullable=False),
            sa.Column("state", sa.String(24), nullable=False),
            sa.Column("response_json", sa.Text),
            sa.Column("error_code", sa.String(64)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            if_not_exists=offline,
        )
    if offline or not _has_index():
        op.create_index(
            _INDEX,
            _CALLS,
            ["task_id", "batch_number", "stage", "role", "request_sha256"],
            if_not_exists=offline,
        )


def downgrade():
    offline = op.get_context().as_sql
    if offline or sa.inspect(op.get_bind()).has_table(_CALLS):
        if offline or _has_index():
            op.drop_index(_INDEX, table_name=_CALLS, if_exists=offline)
        op.drop_table(_CALLS, if_exists=offline)
    _columns(adding=False)
