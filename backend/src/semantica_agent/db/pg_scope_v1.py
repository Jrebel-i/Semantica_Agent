"""Immutable policy template shared by PostgreSQL retrieval migrations."""

from sqlalchemy import DDL, MetaData, Table
from sqlalchemy.engine import Connection

_PROJECT = DDL("""
CREATE POLICY project_scope ON %(fullname)s
  USING (project_id::text = NULLIF(current_setting('semantica.project_id', true), ''))
  WITH CHECK (project_id::text = NULLIF(current_setting('semantica.project_id', true), ''))
""")
_RELEASE = DDL("""
CREATE POLICY project_scope ON %(fullname)s
  USING (project_id::text = NULLIF(current_setting('semantica.project_id', true), '')
     AND release_id::text = NULLIF(current_setting('semantica.release_id', true), ''))
  WITH CHECK (project_id::text = NULLIF(current_setting('semantica.project_id', true), '')
     AND release_id::text = NULLIF(current_setting('semantica.release_id', true), ''))
""")


def protect_table(connection: Connection, table: str, *, release_bound: bool) -> None:
    """Apply a policy to a migration-owned table with dialect-quoted identifiers."""
    target = Table(table, MetaData(), schema="semantica_search")
    for statement in (
        DDL("ALTER TABLE %(fullname)s ENABLE ROW LEVEL SECURITY"),
        DDL("ALTER TABLE %(fullname)s FORCE ROW LEVEL SECURITY"),
        _RELEASE if release_bound else _PROJECT,
    ):
        connection.execute(statement.against(target))
