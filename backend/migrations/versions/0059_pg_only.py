"""Restrict projects and builds to PostgreSQL without relabeling historical data."""

import sqlalchemy as sa
from alembic import op

revision = "0059_pg_only"
down_revision = "0058_synthesis_tasks"


def _prepare(conn):
    if conn.dialect.name == "sqlite":
        # SQLite must recreate both parent tables. This connection is local to Alembic.
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
    else:
        # Keep old writers out between the inventory check and the schema change.
        op.execute("""
            LOCK TABLE projects, knowledge_builds, project_store_records,
                project_isolated_stores IN ACCESS EXCLUSIVE MODE
        """)


def _verify_sqlite(conn):
    if conn.exec_driver_sql("PRAGMA foreign_key_check").first():
        raise RuntimeError("Foreign key check failed after rebuilding project tables")


def upgrade():
    conn = op.get_bind()
    _prepare(conn)
    if conn.scalar(
        sa.text("""
        SELECT EXISTS (SELECT 1 FROM projects WHERE storage_backend <> 'postgresql'
                         OR neo4j_db IS NOT NULL OR milvus_collection IS NOT NULL)
            OR EXISTS (SELECT 1 FROM knowledge_builds WHERE storage_backend <> 'postgresql')
            OR EXISTS (SELECT 1 FROM project_store_records)
            OR EXISTS (SELECT 1 FROM project_isolated_stores)
    """)
    ):
        raise RuntimeError("PostgreSQL-only upgrade blocked by existing non-PostgreSQL data")

    sqlite = conn.dialect.name == "sqlite"
    if not sqlite:
        op.drop_constraint("storage_bindings", "projects", type_="check")
        op.execute("""
            UPDATE projects SET provision_state_json =
                (provision_state_json::jsonb - 'graph_db' - 'vector_collection')::text
        """)
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("neo4j_db")
        batch.drop_column("milvus_collection")
        batch.alter_column("storage_backend", server_default="postgresql")
        batch.create_check_constraint("storage_backend", "storage_backend = 'postgresql'")
    with op.batch_alter_table("knowledge_builds") as batch:
        batch.alter_column("storage_backend", server_default="postgresql")
        batch.create_check_constraint("storage_backend", "storage_backend = 'postgresql'")
    op.drop_table("project_store_records")
    op.drop_table("project_isolated_stores")
    if sqlite:
        op.create_table(
            "fixture_indexes",
            sa.Column("project_id", sa.Text(), primary_key=True),
            sa.Column("version", sa.Text(), primary_key=True),
            sa.Column("kind", sa.Text(), primary_key=True),
            sa.Column("payload", sa.Text(), nullable=False),
        )
        _verify_sqlite(conn)


def downgrade():
    conn = op.get_bind()
    sqlite = conn.dialect.name == "sqlite"
    if sqlite:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        op.drop_table("fixture_indexes")
    with op.batch_alter_table("knowledge_builds") as batch:
        batch.drop_constraint(op.f("ck_knowledge_builds_storage_backend"), type_="check")
        batch.alter_column("storage_backend", server_default="legacy")
    with op.batch_alter_table("projects") as batch:
        batch.drop_constraint(op.f("ck_projects_storage_backend"), type_="check")
        batch.alter_column("storage_backend", server_default="legacy")
        batch.add_column(sa.Column("neo4j_db", sa.String(64)))
        batch.add_column(sa.Column("milvus_collection", sa.String(80)))
        batch.create_unique_constraint("uq_projects_neo4j_db", ["neo4j_db"])
        batch.create_unique_constraint("uq_projects_milvus_collection", ["milvus_collection"])
        if not sqlite:
            batch.create_check_constraint(
                "storage_bindings",
                "(storage_backend='legacy' AND neo4j_db IS NOT NULL "
                "AND milvus_collection IS NOT NULL) OR "
                "(storage_backend='postgresql' AND neo4j_db IS NULL AND milvus_collection IS NULL)",
            )
    op.create_table(
        "project_isolated_stores",
        sa.Column("store_kind", sa.String(32), primary_key=True),
        sa.Column("resource_name", sa.String(80), primary_key=True),
        sa.Column("owner_project_id", sa.String(48), nullable=False),
        sa.Column("owner_token", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "project_store_records",
        sa.Column("store_kind", sa.String(32), primary_key=True),
        sa.Column("resource_name", sa.String(80), primary_key=True),
        sa.Column("record_key", sa.String(128), primary_key=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    if sqlite:
        _verify_sqlite(conn)
