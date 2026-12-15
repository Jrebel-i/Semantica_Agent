"""Preserve legacy project bindings and register PostgreSQL search ownership."""

import sqlalchemy as sa
from alembic import op

from semantica_agent.db.pg_scope_v1 import protect_table

revision = "0030_pg_project_scope"
down_revision = "0029_chat_sessions"


def upgrade():
    op.add_column(
        "projects",
        sa.Column("storage_backend", sa.String(16), nullable=False, server_default="legacy"),
    )
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return
    op.alter_column("projects", "neo4j_db", nullable=True)
    op.alter_column("projects", "milvus_collection", nullable=True)
    op.create_check_constraint(
        "storage_bindings",
        "projects",
        "(storage_backend='legacy' AND neo4j_db IS NOT NULL AND milvus_collection IS NOT NULL) OR "
        "(storage_backend='postgresql' AND neo4j_db IS NULL AND milvus_collection IS NULL)",
    )
    op.create_unique_constraint(
        "uq_build_project_release", "knowledge_builds", ["project_id", "release_id"]
    )
    op.execute("CREATE SCHEMA semantica_search")
    op.execute("REVOKE ALL ON SCHEMA semantica_search FROM PUBLIC")
    op.create_table(
        "projects",
        sa.Column(
            "project_id",
            sa.String(48),
            sa.ForeignKey("public.projects.project_id"),
            primary_key=True,
        ),
        sa.Column("owner_token", sa.String(64), nullable=False),
        schema="semantica_search",
    )
    op.create_table(
        "releases",
        sa.Column(
            "project_id",
            sa.String(48),
            sa.ForeignKey("semantica_search.projects.project_id"),
            primary_key=True,
        ),
        sa.Column("release_id", sa.String(32), primary_key=True),
        sa.ForeignKeyConstraint(
            ["project_id", "release_id"],
            ["public.knowledge_builds.project_id", "public.knowledge_builds.release_id"],
        ),
        schema="semantica_search",
    )
    protect_table(conn, "projects", release_bound=False)
    protect_table(conn, "releases", release_bound=True)


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.alter_column("projects", "neo4j_db", nullable=False)
        op.alter_column("projects", "milvus_collection", nullable=False)
        op.drop_table("releases", schema="semantica_search")
        op.drop_table("projects", schema="semantica_search")
        op.execute("DROP SCHEMA semantica_search")
        op.drop_constraint("uq_build_project_release", "knowledge_builds", type_="unique")
        op.drop_constraint("storage_bindings", "projects", type_="check")
    op.drop_column("projects", "storage_backend")
