"""Add projects, project_members, and isolated store tracking tables.

Revision ID: 0005_projects_isolation
Revises: 0004_identity_and_sessions
Create Date: 2026-12-14 04:30:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_projects_isolation"
down_revision: str | Sequence[str] | None = "0004_identity_and_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("project_id", sa.String(length=48), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("project_type", sa.String(length=32), nullable=False),
        sa.Column("default_dialect", sa.String(length=32), nullable=True),
        sa.Column("git_repo_url", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("dtb_pull_configured", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("neo4j_db", sa.String(length=64), nullable=False),
        sa.Column("milvus_collection", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("provision_state_json", sa.Text(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("owner_token", sa.String(length=64), nullable=False),
        sa.Column("git_head", sa.String(length=64), nullable=True),
        sa.Column("b_table_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("project_id", name=op.f("pk_projects")),
        sa.UniqueConstraint("milvus_collection", name=op.f("uq_projects_milvus_collection")),
        sa.UniqueConstraint("neo4j_db", name=op.f("uq_projects_neo4j_db")),
    )
    op.create_index(op.f("ix_projects_status"), "projects", ["status"], unique=False)
    op.create_index(op.f("ix_projects_project_type"), "projects", ["project_type"], unique=False)

    op.create_table(
        "project_members",
        sa.Column("project_id", sa.String(length=48), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("role_id", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.project_id"],
            name=op.f("fk_project_members_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["iam_roles.role_id"],
            name=op.f("fk_project_members_role_id_iam_roles"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["iam_users.user_id"],
            name=op.f("fk_project_members_user_id_iam_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("project_id", "user_id", name=op.f("pk_project_members")),
    )
    op.create_index(
        op.f("ix_project_members_user_id"), "project_members", ["user_id"], unique=False
    )

    op.create_table(
        "project_isolated_stores",
        sa.Column("store_kind", sa.String(length=32), nullable=False),
        sa.Column("resource_name", sa.String(length=80), nullable=False),
        sa.Column("owner_project_id", sa.String(length=48), nullable=False),
        sa.Column("owner_token", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "store_kind", "resource_name", name=op.f("pk_project_isolated_stores")
        ),
    )

    op.create_table(
        "project_store_records",
        sa.Column("store_kind", sa.String(length=32), nullable=False),
        sa.Column("resource_name", sa.String(length=80), nullable=False),
        sa.Column("record_key", sa.String(length=128), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "store_kind", "resource_name", "record_key", name=op.f("pk_project_store_records")
        ),
    )


def downgrade() -> None:
    op.drop_table("project_store_records")
    op.drop_table("project_isolated_stores")
    op.drop_index(op.f("ix_project_members_user_id"), table_name="project_members")
    op.drop_table("project_members")
    op.drop_index(op.f("ix_projects_project_type"), table_name="projects")
    op.drop_index(op.f("ix_projects_status"), table_name="projects")
    op.drop_table("projects")
