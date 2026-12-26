"""Best-effort wakeups. The persistent outbox remains authoritative."""

import logging
from collections import Counter
from threading import BoundedSemaphore, Thread

from sqlalchemy import Engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from semantica_agent.config import Settings, get_settings
from semantica_agent.db.engine import create_session_factory, normalize_database_url

logger = logging.getLogger(__name__)
counts = Counter()
_slots = BoundedSemaphore(4)
_TREE = "semantica_outbox"


@event.listens_for(Engine, "savepoint")
def _sqlite_root(connection, name):
    # sqlite3 legacy mode otherwise commits the first RELEASE independently
    # of the Session's root transaction, even if that root later rolls back.
    if (
        connection.dialect.name == "sqlite"
        and not connection.connection.driver_connection.in_transaction
    ):
        connection.exec_driver_sql("BEGIN")


def register(session: Session, job_id: str, project_id: str, kind: str) -> None:
    """Allocate buckets lazily. Ignore the internal subtransactions used by flush."""
    tx = session.get_nested_transaction() or session.get_transaction()
    assert tx is not None
    tree = session.info.setdefault(_TREE, {})
    tree.setdefault(tx, {})[job_id] = (project_id, kind)


@event.listens_for(Session, "after_commit")
def _committed(session):
    tree = session.info.get(_TREE)
    if not tree:
        return
    tx = session.get_nested_transaction() or session.get_transaction()
    items = tree.pop(tx, {})
    if tx.nested:
        tree.setdefault(tx.parent, {}).update(items)
    elif items:
        # Connection release happens after after_commit. Wait for transaction_end.
        tree[None] = tuple(items.items())


@event.listens_for(Session, "after_transaction_end")
def _ended(session, tx):
    tree = session.info.get(_TREE)
    if tree is None:
        return
    tree.pop(tx, None)  # Unmerged savepoint or rollback, including Session.close().
    if tx.parent is not None:
        return
    session.info.pop(_TREE)
    if not (items := tree.get(None)):
        return
    try:
        engine = session.get_bind()
        if not isinstance(engine, Engine) or engine.get_execution_options().get("outbox_draining"):
            return
        settings = session.info.get("outbox_settings") or get_settings()
        if dispatcher := session.info.get("outbox_dispatcher"):
            _deliver(engine, settings, items, dispatcher)
        elif (
            settings.app_env != "test"
            and settings.redis_url
            and engine.url == make_url(normalize_database_url(settings.database_url))
        ):
            _schedule(engine, settings, items)
    except Exception:
        counts["schedule_error"] += 1
        logger.warning("outbox wakeup unavailable")


def _schedule(engine, settings, items):
    # No unbounded executor queue, no broker or compilation wait on the request thread.
    if not _slots.acquire(blocking=False):
        counts["deferred"] += len(items)
        return

    def run():
        try:
            _deliver(engine, settings, items[:64])
        finally:
            _slots.release()

    try:
        Thread(target=run, daemon=True, name="outbox").start()
    except Exception:
        _slots.release()
        raise


def _deliver(engine, settings, items, dispatcher=None):
    from semantica_agent.modules.builds.models import Build

    drained = set()
    for jid, (pid, kind) in items:
        try:
            if kind == "s07_build":
                with create_session_factory(engine)() as db:
                    build = db.get(Build, jid)
                if build is None:
                    if pid in drained:
                        continue
                    drained.add(pid)
                    jid = drain_project(engine, settings, pid)
                    if not jid:
                        continue
                elif build.project_id != pid:
                    continue
            try_dispatch_pending_job(settings, jid, engine=engine, dispatcher=dispatcher)
        except Exception as exc:
            counts["dispatch_error"] += 1
            logger.warning("outbox dispatch failed for %s (%s)", jid, type(exc).__name__)


def try_dispatch_pending_job(settings: Settings, job_id: str, *, engine: Engine, dispatcher=None):
    from .celery_app import create_celery_app
    from .usecases import dispatch_pending_job

    def publish(jid):
        app = create_celery_app(settings)
        app.conf.update(
            broker_connection_timeout=1,
            broker_transport_options={
                "socket_connect_timeout": 1,
                "socket_timeout": 1,
                "max_retries": 0,
            },
        )
        app.send_task("semantica.execute_job", args=[jid], retry=False)

    return dispatch_pending_job(engine, job_id, dispatcher or publish, settings=settings)


def drain_project(engine: Engine, settings: Settings, pid: str) -> str | None:
    """Use the same actionable set and locked bind as the periodic S07 drain."""
    from semantica_agent.modules.builds.events import actionable
    from semantica_agent.modules.builds.schemas import BuildInput
    from semantica_agent.modules.builds.usecases import active_job, submit_build
    from semantica_agent.modules.iam.authz import require_permission
    from semantica_agent.modules.iam.usecases import resolve_job_actor

    engine = engine.execution_options(
        zone_a_root=settings.resolved_zone_a_snapshot_root, outbox_draining=True
    )
    with create_session_factory(engine)() as db:
        if active_job(db, pid) or not (events := actionable(db, pid)):
            return None
        trigger = events[0]
        actor = resolve_job_actor(
            db, user_id=trigger.user_id, job_id=trigger.job_id, project_id=pid
        )
        require_permission(actor, "builds:manage", project_id=pid)
    build = submit_build(
        engine,
        settings,
        pid,
        actor,
        BuildInput(mode="incremental", trigger_reason=f"来源更新 · 合并 {len(events)} 项请求"),
        trigger.job_id,
        event_ids=[row.job_id for row in events],
    )
    return build.job_id
