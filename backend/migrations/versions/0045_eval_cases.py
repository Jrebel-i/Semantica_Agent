"""Append-only evaluated gold snapshots, including existing ticket transfers."""

import sqlalchemy as sa
from alembic import op

revision = "0045_eval_cases"
down_revision = "0044_source_scans"


def upgrade():
    cases = op.create_table(
        "eval_case_revisions",
        sa.Column("case_id", sa.String(40), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("ticket_id", sa.String(40)),
        sa.Column("gold", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewer_id", sa.String(64)),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_eval_project_revision", "eval_case_revisions", ["project_id", "case_id", "revision"]
    )
    conn = op.get_bind()
    transfers = sa.text("""
        SELECT t.case_id,t.project_id,t.ticket_id,t.question,t.clarification,
            t."references" AS refs,t.tables,
            x.created_at,x.created_by FROM success_tickets t JOIN ticket_transfers x
            ON x.ticket_id=t.ticket_id AND x.project_id=t.project_id AND x.transfer_id=t.case_id
            WHERE x.kind='evaluation'
    """).columns(refs=sa.JSON(), tables=sa.JSON(), created_at=sa.DateTime(timezone=True))
    for row in conn.execute(transfers).mappings():
        # An older ticket can exceed the new import limits. Leave its evidence
        # for explicit review on the ticket instead of silently picking a subset.
        refs = sorted(set(row["refs"] + row["tables"]))
        if len(refs) > 32 or any(not 0 < len(ref.strip()) <= 200 for ref in refs):
            refs = []
        conn.execute(
            cases.insert().values(
                case_id=row["case_id"],
                project_id=row["project_id"],
                ticket_id=row["ticket_id"],
                revision=1,
                status="pending_review",
                actor_id=row["created_by"],
                created_at=row["created_at"],
                updated_at=row["created_at"],
                gold=dict(
                    question=row["question"],
                    references=refs,
                    expected_answer="",
                    clarifications=[row["clarification"]] if row["clarification"] else [],
                    dialect=None,
                    gold_sql=None,
                    comparison=None,
                ),
            )
        )


def downgrade():
    op.drop_table("eval_case_revisions")
