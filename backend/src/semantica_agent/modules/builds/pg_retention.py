"""Explicit PG retention. No background collection and no removal of source evidence."""

from datetime import timedelta
from typing import Literal

from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.projects.pg_scope import SearchPermission, authorize_scope
from semantica_agent.modules.warehouse.publication import lock_project

from .policy import baseline

Holder = Literal["session", "approval", "answer", "build", "rollback", "export"]
_PERMISSIONS: dict[Holder, SearchPermission] = {
    "session": "ask:chat",
    "answer": "ask:chat",
    "export": "knowledge:assets",
    "approval": "knowledge:assets",
    "build": "builds:manage",
    "rollback": "builds:manage",
}
_KEEP_LATEST = 10


def pin_release(
    session: Session,
    user_id: str,
    project_id: str,
    version: str,
    *,
    permission: SearchPermission = "builds:manage",
) -> None:
    """Protect a rollback or holder registration through its transaction's commit."""
    if session.get_bind().dialect.name == "sqlite":
        # The SQLite fixture has no retention worker or candidate partitions.
        return
    authorize_scope(
        session,
        user_id=user_id,
        project_id=project_id,
        release_id=version,
        permission=permission,
        building=False,
    )
    if not session.scalar(
        text("""
        SELECT 1 FROM semantica_search.knowledge_candidates
         WHERE project_id=:pid AND release_id=:rid
    """),
        dict(pid=project_id, rid=version),
    ):
        raise AppError(status_code=409, code="RELEASE_UNAVAILABLE", message="该版本未保留检索内容")


def _holder(engine, user_id, project_id, version, kind, holder_id, statement):
    if kind not in _PERMISSIONS or not isinstance(holder_id, str) or not holder_id.strip():
        raise ValueError("Missing or unknown release holder")
    with Session(engine) as session, session.begin():
        pin_release(session, user_id, project_id, version, permission=_PERMISSIONS[kind])
        session.execute(
            statement, dict(pid=project_id, rid=version, kind=kind, holder=holder_id, owner=user_id)
        )


def hold_release(
    engine: Engine, user_id: str, project_id: str, version: str, kind: Holder, holder_id: str
) -> None:
    """Register before handing a pinned version to a cross-transaction consumer."""
    _holder(
        engine,
        user_id,
        project_id,
        version,
        kind,
        holder_id,
        text("""
        INSERT INTO semantica_search.release_holders
          (project_id,release_id,kind,holder_id,owner_id)
        VALUES (:pid,:rid,:kind,:holder,:owner) ON CONFLICT DO NOTHING
    """),
    )


def release_hold(
    engine: Engine, user_id: str, project_id: str, version: str, kind: Holder, holder_id: str
) -> None:
    """The registering principal may release only its own completed references."""
    _holder(
        engine,
        user_id,
        project_id,
        version,
        kind,
        holder_id,
        text("""
        DELETE FROM semantica_search.release_holders
         WHERE project_id=:pid AND release_id=:rid AND kind=:kind
           AND holder_id=:holder AND owner_id=:owner
    """),
    )


# Unversioned active chat sessions cannot establish absence of a reader.
# Evaluation sessions are single-turn and pin their exact release via chat_runs.
# Require a live current release and ten strictly newer PG publications.
_ELIGIBLE = text("""
    SELECT 1 FROM public.knowledge_builds b
      JOIN semantica_search.knowledge_candidates c
        ON (b.project_id,b.release_id,b.job_id)=(c.project_id,c.release_id,c.job_id)
      JOIN semantica_search.releases r
        ON (b.project_id,b.release_id)=(r.project_id,r.release_id)
      JOIN public.knowledge_current ptr ON ptr.project_id=b.project_id
     WHERE b.project_id=:pid AND b.release_id=:rid AND ptr.release_id<>:rid
       AND b.storage_backend='postgresql' AND b.stage='published'
       AND b.pg_published_at < CURRENT_TIMESTAMP-:age
       AND b.published_digest=c.manifest_sha256
       AND (SELECT count(*) FROM public.knowledge_builds n
             WHERE n.project_id=b.project_id AND n.stage='published'
               AND n.storage_backend='postgresql' AND n.release_id IS NOT NULL
               AND n.published_digest IS NOT NULL AND n.pg_published_at>b.pg_published_at)>=:keep
       AND NOT EXISTS (SELECT FROM semantica_search.release_holders)
       AND NOT EXISTS (SELECT FROM public.knowledge_rollbacks
                        WHERE project_id=:pid AND :rid IN (previous,target))
       AND NOT EXISTS (SELECT FROM public.knowledge_builds d
                        LEFT JOIN public.background_jobs j ON j.job_id=d.job_id
                        WHERE d.project_id=:pid AND d.base_release=:rid
                          AND (j.state IS NULL OR j.state NOT IN ('failed','succeeded')))
       AND NOT EXISTS (SELECT FROM public.mcp_sessions m
                        JOIN public.mcp_service_accounts a ON a.sa_id=m.sa_id
                        WHERE m.project_id=:pid AND m.release_id=:rid
                        AND a.revoked_at IS NULL AND a.expires_at>CURRENT_TIMESTAMP)
       AND NOT EXISTS (SELECT FROM public.feedback_items
                        WHERE project_id=:pid AND release_id=:rid AND status='open')
       AND NOT EXISTS (SELECT FROM public.chat_runs
                        WHERE project_id=:pid AND release_id=:rid AND backend='postgresql')
       AND NOT EXISTS (SELECT FROM public.chat_sessions
                        WHERE project_id=:pid AND lifecycle NOT IN ('archived','evaluation'))
       AND NOT EXISTS (SELECT FROM public.distillation_proposals
                        WHERE project_id=:pid AND build_job_id=b.job_id)
       AND NOT EXISTS (SELECT FROM public.zone_c_commit_runs
                        WHERE project_id=:pid AND build_job_id=b.job_id)
""")


def _delete_orphans(session, statement, project_id, keys):
    # RLS intentionally hides other versions. Only the composite FK can tell
    # whether an otherwise eligible cache entry is still used by another release.
    if not keys:
        return
    try:
        with session.begin_nested():
            session.execute(statement, dict(pid=project_id, keys=keys))
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23503":
            raise
        if len(keys) > 1:
            half = len(keys) // 2
            _delete_orphans(session, statement, project_id, keys[:half])
            _delete_orphans(session, statement, project_id, keys[half:])


def retire_release(
    builder: Engine, user_id: str, project_id: str, version: str, *, retain_for: timedelta | None
) -> bool:
    """Retire only an unheld, expired PG version. Unknown retention never permits deletion."""
    if not isinstance(retain_for, timedelta) or retain_for <= timedelta():
        return False
    scope = dict(pid=project_id, rid=version)
    with Session(builder) as s, s.begin():
        lock_project(s, project_id)
        authorize_scope(
            s,
            user_id=user_id,
            project_id=project_id,
            release_id=version,
            permission="builds:manage",
            building=True,
        )
        if not s.scalar(
            text("""
            SELECT pg_try_advisory_xact_lock(hashtext(:pid),hashtext(:rid))
        """),
            scope,
        ):
            return False
        if not s.scalar(_ELIGIBLE, dict(**scope, age=retain_for, keep=_KEEP_LATEST)):
            return False
        manifest = baseline(s, project_id, version)
        if (
            manifest.get("project_id") != project_id
            or manifest["index_config"]["backend"] != "postgresql"
        ):
            return False
        keys = s.execute(
            text("""
            SELECT array_agg(DISTINCT embedding_hash),array_agg(DISTINCT card_hash)
              FROM semantica_search.knowledge_release_items
             WHERE project_id=:pid AND release_id=:rid AND partition='chunk'
        """),
            scope,
        ).one()
        s.execute(text("SELECT set_config('semantica.retiring',:rid,true)"), scope)
        deleted = s.execute(
            text("""
            DELETE FROM semantica_search.knowledge_candidates
             WHERE project_id=:pid AND release_id=:rid
        """),
            scope,
        )
        if deleted.rowcount != 1:
            return False
        _delete_orphans(
            s,
            text("""
            DELETE FROM semantica_search.knowledge_embeddings
             WHERE project_id=:pid AND embedding_hash=ANY(:keys)
        """),
            project_id,
            keys[0],
        )
        _delete_orphans(
            s,
            text("""
            DELETE FROM semantica_search.knowledge_search_cards
             WHERE project_id=:pid AND card_hash=ANY(:keys)
        """),
            project_id,
            keys[1],
        )
        return True
