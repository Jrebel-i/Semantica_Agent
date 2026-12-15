"""Keep reviewer records separate from the live, scoped search projection."""

import sqlalchemy as sa
from alembic import op

revision = "0040_success_tickets"
down_revision = "0039_feedback"


def common():
    return [
        sa.Column("ticket_id", sa.String(40), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False, index=True),
        sa.Column("release_id", sa.String(32), nullable=False),
        sa.Column("backend", sa.String(16), nullable=False),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("clarification", sa.Text, nullable=False),
        sa.Column("references", sa.JSON, nullable=False),
        sa.Column("verified_sql", sa.Text),
        sa.Column("verified_dialect", sa.String(32)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade():
    op.add_column(
        "chat_runs",
        sa.Column("is_evaluation", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column("chat_runs", sa.Column("resolved_clarification", sa.Text))
    op.create_table(
        "success_tickets",
        *common(),
        sa.Column("message_id", sa.String(32), nullable=False),
        sa.Column("voter_id", sa.String(64), nullable=False),
        sa.Column("voter", sa.String(128), nullable=False),
        sa.Column("tables", sa.JSON, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reviewer_id", sa.String(64)),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("removed_by", sa.String(64)),
        sa.Column("removed_at", sa.DateTime(timezone=True)),
        sa.Column("case_id", sa.String(40)),
        sa.Column("evolution_id", sa.String(40)),
        sa.UniqueConstraint("project_id", "message_id"),
    )
    op.create_table(
        "ticket_transfers",
        sa.Column("transfer_id", sa.String(40), primary_key=True),
        sa.Column(
            "ticket_id", sa.String(40), sa.ForeignKey("success_tickets.ticket_id"), nullable=False
        ),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("ticket_id", "kind"),
    )
    op.create_table(
        "ticket_recall",
        *common(),
        sa.Column("variant_key", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["ticket_id"], ["success_tickets.ticket_id"], ondelete="CASCADE"),
    )
    op.create_index(
        "ix_ticket_recall_scope", "ticket_recall", ["project_id", "release_id", "backend"]
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE public.ticket_recall ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE public.ticket_recall FORCE ROW LEVEL SECURITY")
        scope = """project_id=nullif(current_setting('semantica.project_id',true),'')
            AND release_id=nullif(current_setting('semantica.release_id',true),'')
            AND backend=nullif(current_setting('semantica.ticket_backend',true),'')"""
        op.execute(
            "CREATE POLICY ticket_scope ON public.ticket_recall "
            f"USING ({scope}) WITH CHECK ({scope})"
        )


def downgrade():
    op.drop_table("ticket_recall")
    op.drop_table("ticket_transfers")
    op.drop_table("success_tickets")
    op.drop_column("chat_runs", "resolved_clarification")
    op.drop_column("chat_runs", "is_evaluation")
