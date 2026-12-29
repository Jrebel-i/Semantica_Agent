"""Cross-batch grain evidence and declarative B/C reconciliation."""

import sqlalchemy as sa
from alembic import op

revision = "0071_zone_bc_reconcile_schema"
down_revision = "0070_mcp_knowledge_contributions"

_GRAIN = "zone_b_grain_declarations"
_LIVE = "uq_live_grain_declaration"
_KEY = ["project_id", "reconcile_side", "scope_epoch", "target_ref", "diff_fingerprint"]


def _side():
    return _required("reconcile_side", sa.String(16), "c_head")


def _scan_key(pg, *, legacy=False):
    keys = ["project_id"] if legacy else ["project_id", "reconcile_side"]
    name = "pk_alignment_scans"
    if pg:
        # Support both the project's naming convention and PostgreSQL's implicit name.
        for existing in (name, "alignment_scans_pkey"):
            op.drop_constraint(existing, "alignment_scans", type_="primary", if_exists=True)
        op.create_primary_key(name, "alignment_scans", keys)
        return
    pk = sa.inspect(op.get_bind()).get_pk_constraint("alignment_scans")
    if pk["constrained_columns"] != keys:
        with op.batch_alter_table("alignment_scans", naming_convention={"pk": name}) as batch:
            batch.drop_constraint(pk["name"] or name, type_="primary")
            batch.create_primary_key(name, keys)


def _required(name, kind, default):
    return sa.Column(name, kind, nullable=False, server_default=default)


def _epoch():
    return _required("scope_epoch", sa.Integer, "1")


def _columns():
    return {
        _GRAIN: (sa.Column("grain_contract_hash", sa.String(64)), _epoch()),
        "dtb_pull_configs": (
            _required("max_table_drop_ratio", sa.Double, "0.10"),
            _required("max_column_drop_ratio", sa.Double, "0.15"),
            _required("max_single_table_column_drop_ratio", sa.Double, "0.50"),
            _required("auto_deliver_and_publish", sa.Boolean, sa.true()),
            sa.Column("current_batch_id", sa.String(64)),
            _epoch(),
        ),
        "alignment_targets": (
            _side(),
            sa.Column("target_ref", sa.Text),
            sa.Column("diff_fingerprint", sa.String(64)),
            _epoch(),
            sa.Column("diff_kind", sa.String(48)),
            sa.Column("severity", sa.String(16)),
            _required("state", sa.String(24), "open"),
            sa.Column("expected_json", sa.JSON),
            sa.Column("observed_json", sa.JSON),
            sa.Column("first_seen_at", sa.DateTime(timezone=True)),
            _required("last_seen_generation", sa.Integer, "0"),
            sa.Column("resolved_at", sa.DateTime(timezone=True)),
            sa.Column("resolution_reason", sa.String(64)),
            _required("occurrence_count", sa.Integer, "1"),
            _required("row_version", sa.Integer, "1"),
        ),
        "alignment_scans": (
            _side(),
            _required("generation", sa.Integer, "0"),
            sa.Column("b_version", sa.String(64)),
            sa.Column("b_manifest_sha256", sa.String(64)),
            sa.Column("c_commit", sa.String(64)),
            sa.Column("c_evidence_sha256", sa.String(64)),
            _epoch(),
            sa.Column("rules_version", sa.String(32)),
            _required("status", sa.String(24), "completed"),
            _required("coverage_complete", sa.Boolean, sa.false()),
            sa.Column("started_at", sa.DateTime(timezone=True)),
            sa.Column("completed_at", sa.DateTime(timezone=True)),
        ),
    }


def _grain_index(schema, *, legacy=False):
    keys = ["project_id", "table_fqn"]
    if legacy:
        keys = ["project_id", "batch_id", "table_fqn", "scope_hash", "schema_core_hash"]
    live = sa.text("state = 'CONFIRMED'")
    op.drop_index(_LIVE, table_name=_GRAIN, schema=schema, if_exists=True)
    op.create_index(
        _LIVE, _GRAIN, keys, schema=schema, unique=True, postgresql_where=live, sqlite_where=live
    )


def upgrade():
    pg = op.get_context().dialect.name == "postgresql"
    schema = "semantica_evolution" if pg else None
    for table, columns in _columns().items():
        existing = (
            set() if pg else {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        )
        for column in columns:
            if column.name not in existing:
                op.add_column(
                    table, column, schema=schema if table == _GRAIN else None, if_not_exists=pg
                )

    _scan_key(pg)
    # Rank all states so a more recent revocation cannot expose an older confirmation.
    # The owner retains the exclusive DDL lock through restoration of FORCE and commit.
    grain = "semantica_evolution.zone_b_grain_declarations" if pg else _GRAIN
    if pg:
        op.execute(f"ALTER TABLE {grain} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        UPDATE {grain} SET state = 'SUPERSEDED'
        WHERE state = 'CONFIRMED' AND declaration_id IN (
            SELECT declaration_id FROM (
                SELECT declaration_id, row_number() OVER (
                    PARTITION BY project_id, table_fqn
                    ORDER BY confirmed_at DESC, version DESC, declaration_id DESC
                ) AS position_in_history FROM {grain}
            ) history WHERE position_in_history > 1
        )
    """)
    # 0070 has no epoch. Returning to the same hash must not revive earlier evidence.
    op.execute(f"""
        UPDATE {grain} AS d SET state = 'SUPERSEDED'
        WHERE d.state = 'CONFIRMED' AND (
            EXISTS (
                SELECT 1 FROM dtb_pull_batches b1
                JOIN dtb_pull_batches b2 ON b2.project_id = b1.project_id
                    AND b2.created_at >= b1.created_at AND b2.batch_id <> b1.batch_id
                WHERE b1.project_id = d.project_id AND b1.batch_id = d.batch_id
                    AND b2.status = 'succeeded' AND b2.scope_changed = TRUE
            ) OR EXISTS (
                SELECT 1 FROM dtb_pull_configs c WHERE c.project_id = d.project_id
                    AND (c.baseline_pending = TRUE OR c.approved_scope_hash IS NULL
                         OR c.approved_scope_hash <> d.scope_hash)
            )
        )
    """)
    if pg:
        op.execute(f"ALTER TABLE {grain} FORCE ROW LEVEL SECURITY")
    _grain_index(schema)
    op.create_index(
        "uq_alignment_target_diff", "alignment_targets", _KEY, unique=True, if_not_exists=True
    )
    op.create_table(
        "alignment_ignores",
        sa.Column("ignore_id", sa.String(40), primary_key=True),
        _side(),
        sa.Column("project_id", sa.String(64), nullable=False),
        _epoch(),
        sa.Column("target_ref", sa.Text, nullable=False),
        sa.Column("diff_fingerprint", sa.String(64), nullable=False),
        sa.Column("ignored_by", sa.String(64), nullable=False),
        sa.Column("ignored_at", sa.DateTime(timezone=True), nullable=False),
        _required("reason", sa.Text, ""),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_by", sa.String(64)),
        if_not_exists=True,
    )
    op.create_index(
        "uq_alignment_ignore_diff", "alignment_ignores", _KEY, unique=True, if_not_exists=True
    )
    if pg:
        op.execute("""DO $$ BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'semantica_runtime') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON public.alignment_ignores
                    TO semantica_runtime;
            END IF;
        END $$""")


def downgrade():
    schema = "semantica_evolution" if op.get_context().dialect.name == "postgresql" else None
    # 0070 cannot represent multiple authorization epochs or live-side records.
    grain = "semantica_evolution.zone_b_grain_declarations" if schema else _GRAIN
    unsafe = f"""
        EXISTS (SELECT 1 FROM dtb_pull_configs WHERE scope_epoch <> 1)
        OR EXISTS (SELECT 1 FROM {grain} WHERE scope_epoch <> 1)
        OR EXISTS (SELECT 1 FROM alignment_scans WHERE reconcile_side <> 'c_head')
        OR EXISTS (SELECT 1 FROM alignment_targets WHERE reconcile_side <> 'c_head')
        OR EXISTS (SELECT 1 FROM alignment_ignores WHERE reconcile_side <> 'c_head')
    """
    if schema:
        op.execute(f"ALTER TABLE {grain} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"""DO $$ BEGIN IF {unsafe} THEN
            RAISE EXCEPTION '0070 cannot preserve scope_epoch or reconcile_side';
        END IF; END $$""")
        op.execute(f"ALTER TABLE {grain} FORCE ROW LEVEL SECURITY")
    elif op.get_bind().scalar(sa.text(f"SELECT {unsafe}")):
        raise RuntimeError("0070 cannot preserve scope_epoch or reconcile_side")
    _scan_key(bool(schema), legacy=True)
    op.drop_table("alignment_ignores")
    op.drop_index("uq_alignment_target_diff", table_name="alignment_targets")
    _grain_index(schema, legacy=True)
    for table, columns in _columns().items():
        for column in reversed(columns):
            op.drop_column(table, column.name, schema=schema if table == _GRAIN else None)
