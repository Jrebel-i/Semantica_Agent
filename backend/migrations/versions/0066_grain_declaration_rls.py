"""Separate runtime grain reads and writes from general evolution privileges."""

from alembic import op

revision = "0066_grain_declaration_rls"
down_revision = "0065_evolution_foundation"

_TABLE = "semantica_evolution.zone_b_grain_declarations"
_PROJECT = "project_id = NULLIF(current_setting('semantica.project_id', true), '')"
_EVOLUTION = "current_setting('semantica.evolution_scope', true) = 'authorized'"
_RUNTIME = "current_user = 'semantica_runtime'"
_GRAIN = "current_setting('semantica.grain_scope', true)"


def _drop_runtime():
    for policy in ("grain_runtime_read", "grain_runtime_insert", "grain_runtime_update"):
        op.execute(f"DROP POLICY IF EXISTS {policy} ON {_TABLE}")


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"DROP POLICY IF EXISTS evolution_project_scope ON {_TABLE}")
    _drop_runtime()
    read = f"{_PROJECT} AND ({_GRAIN} IN ('read', 'write') OR {_EVOLUTION}) AND {_RUNTIME}"
    write = f"{_PROJECT} AND ({_GRAIN} = 'write' OR {_EVOLUTION}) AND {_RUNTIME}"
    op.execute(f"CREATE POLICY grain_runtime_read ON {_TABLE} FOR SELECT USING ({read})")
    op.execute(f"CREATE POLICY grain_runtime_insert ON {_TABLE} FOR INSERT WITH CHECK ({write})")
    op.execute(
        f"CREATE POLICY grain_runtime_update ON {_TABLE} FOR UPDATE "
        f"USING ({write}) WITH CHECK ({write})"
    )


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    _drop_runtime()
    original = f"{_PROJECT} AND {_EVOLUTION} AND {_RUNTIME}"
    op.execute(
        f"CREATE POLICY evolution_project_scope ON {_TABLE} "
        f"USING ({original}) WITH CHECK ({original})"
    )
