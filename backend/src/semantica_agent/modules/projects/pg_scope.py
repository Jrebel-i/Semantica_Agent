"""Project registration and authorized transactions for the PostgreSQL search backend."""

from contextlib import contextmanager
from typing import Literal

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_job_actor

from .models import Project

_RUNTIME = "semantica_runtime"
_BUILDER = "semantica_builder"

_ROLES = text("""
SELECT r.rolname, current_user AS connection_role,
       has_schema_privilege(r.oid,'semantica_search','USAGE') AS usable,
       NOT (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication
           OR NOT r.rolcanlogin OR current_user <> session_user
           OR has_schema_privilege(r.oid,'semantica_search','CREATE')
           OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid)) AS safe
FROM pg_roles r WHERE r.rolname IN ('semantica_runtime','semantica_builder')
""")
_POLICIES = text("""
SELECT c.relname, p.policyname,p.qual,p.with_check,p.cmd,p.roles,
       c.relrowsecurity AND c.relforcerowsecurity AND c.relkind='r'
       AND c.relowner <> r.oid AND row_security_active(c.oid)
       AND has_table_privilege(r.oid,c.oid,'SELECT')
       AND NOT has_table_privilege(r.oid,c.oid,'DELETE,TRUNCATE,TRIGGER')
       AND NOT has_any_column_privilege(r.oid,c.oid,'UPDATE,REFERENCES')
       AND has_any_column_privilege(r.oid,c.oid,'INSERT') =
           has_table_privilege(r.oid,c.oid,'INSERT')
       AND has_table_privilege(r.oid,c.oid,'INSERT') =
           ((r.rolname='semantica_runtime') = (c.relname='projects')) AS safe
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
JOIN pg_policies p ON p.schemaname=n.nspname AND p.tablename=c.relname
CROSS JOIN pg_roles r
WHERE n.nspname='semantica_search' AND c.relname IN ('projects','releases')
AND r.rolname IN ('semantica_runtime','semantica_builder')
""")


def _failure():
    return AppError(
        status_code=502,
        code="PROJECT_PG_CHECK_FAILED",
        message="PostgreSQL 扩展、角色或项目隔离策略核验失败，请检查配置后重试",
    )


def preflight(session: Session, role: str) -> None:
    if session.get_bind().dialect.name != "postgresql":
        raise _failure()
    extensions = session.scalar(
        text("SELECT count(*) FROM pg_extension WHERE extname IN ('vector','pg_trgm')")
    )
    roles = session.execute(_ROLES).all()
    if (
        extensions != 2
        or len(roles) != 2
        or not all(r.safe and r.usable and r.connection_role == role for r in roles)
    ):
        raise _failure()
    if not session.scalar(
        text("SELECT public.similarity('a','a')=1 AND public.vector_dims('[1]'::public.vector)=1")
    ):
        raise _failure()
    project = (
        "((project_id)::text "
        "= NULLIF(current_setting('semantica.project_id'::text, true), ''::text))"
    )
    release = (
        "((release_id)::text "
        "= NULLIF(current_setting('semantica.release_id'::text, true), ''::text))"
    )
    expected = {"projects": project, "releases": f"({project} AND {release})"}
    rows = session.execute(_POLICIES).all()
    if len(rows) != 4 or {row.relname for row in rows} != expected.keys():
        raise _failure()
    for row in rows:
        if not (
            row.safe
            and row.policyname == "project_scope"
            and row.cmd == "ALL"
            and row.roles == ["public"]
            and row.qual == row.with_check == expected[row.relname]
        ):
            raise _failure()


def _bind(session: Session, pid: str, release: str = ""):
    session.execute(
        text(
            "SELECT set_config('semantica.project_id',:pid,true),"
            "set_config('semantica.release_id',:release,true)"
        ),
        {"pid": pid, "release": release},
    )


def _verify(session: Session, project: Project):
    owner = session.scalar(
        text("SELECT owner_token FROM semantica_search.projects WHERE project_id=:pid"),
        {"pid": project.project_id},
    )
    if not owner or owner != project.owner_token:
        raise AppError(
            status_code=409,
            code="PROJECT_PG_OWNER_CONFLICT",
            message="无法确认 PostgreSQL 项目归属",
        )


def register(session: Session, project: Project, *, restore: bool = False):
    try:
        preflight(session, _RUNTIME)
        _bind(session, project.project_id)
        if not restore:
            session.execute(
                text(
                    "INSERT INTO semantica_search.projects(project_id,owner_token) "
                    "VALUES (:pid,:owner) ON CONFLICT (project_id) DO NOTHING"
                ),
                {"pid": project.project_id, "owner": project.owner_token},
            )
        _verify(session, project)
    except SQLAlchemyError as exc:
        raise _failure() from exc


@contextmanager
def search_transaction(
    engine: Engine,
    *,
    user_id: str,
    project_id: str,
    release_id: str,
    permission: Literal["ask:chat", "retrieval:debug", "builds:manage"],
):
    """Never expose a pooled connection before fresh authorization, version and ownership checks."""
    from semantica_agent.modules.builds.policy import baseline

    if permission not in {"ask:chat", "retrieval:debug", "builds:manage"} or not release_id:
        raise _failure()
    building = permission == "builds:manage"
    with create_session_factory(engine).begin() as session:
        actor = resolve_job_actor(session, user_id=user_id, job_id="pg_search")
        require_permission(actor, permission, project_id=project_id)
        project = session.get(Project, project_id)
        if not project or project.status != "active" or project.storage_backend != "postgresql":
            raise AppError(
                status_code=409, code="PROJECT_NOT_READY", message="项目未开通 PostgreSQL 检索"
            )
        preflight(session, _BUILDER if building else _RUNTIME)
        _bind(session, project_id, release_id)
        _verify(session, project)
        baseline(session, project_id, release_id)
        if not building:
            if not session.scalar(
                text(
                    "SELECT 1 FROM semantica_search.releases "
                    "WHERE project_id=:pid AND release_id=:rid"
                ),
                {"pid": project_id, "rid": release_id},
            ):
                raise AppError(status_code=404, code="RELEASE_NOT_FOUND", message="未找到指定发布")
        yield session
