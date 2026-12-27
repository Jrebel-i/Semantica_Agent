"""Transaction boundaries and routing of best-effort outbox wakeups."""

import pytest

from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.builds import dispatch as periodic
from semantica_agent.modules.jobs import business
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import (
    SubmitJobInput,
    scan_and_recover_jobs,
    submit_job_in_session,
)


@pytest.fixture
def store(migrated_settings_factory, monkeypatch):
    monkeypatch.setattr(business, "ready", lambda *_: True)
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        yield settings, engine, create_session_factory(engine)
    finally:
        engine.dispose()


def add(db, key, kind="feedback.draft"):
    return submit_job_in_session(
        db, SubmitJobInput(project_id="air", kind=kind, dedupe_key=key)
    ).job_id


def test_transaction_tree(store):
    _, _, factory = store
    sent = []
    with factory(info={"outbox_dispatcher": sent.append}) as db:
        with db.begin():
            root = add(db, "root")
            with db.begin_nested():
                child = add(db, "child")
                with db.begin_nested() as nested:
                    dropped = add(db, "dropped")
                    nested.rollback()
            assert not sent
        assert sent == [root, child]
        with db.begin():
            add(db, "aborted")
            with db.begin_nested():
                add(db, "aborted-child")
            db.rollback()
        db.commit()
        assert sent == [root, child]
        assert db.get(BackgroundJob, dropped) is None


def test_source_wakes_project_and_broker_failure_is_nonfatal(store, monkeypatch):
    from semantica_agent.modules.jobs import dispatch

    _, _, factory = store
    projects, sent = [], []
    monkeypatch.setattr(
        dispatch, "drain_project", lambda engine, settings, pid: projects.append(pid)
    )

    def unavailable(jid):
        sent.append(jid)
        raise ConnectionError("offline")

    before = dispatch.counts["dispatch_error"]
    with factory.begin() as db:
        db.info["outbox_dispatcher"] = unavailable
        add(db, "source-1", "s07_build")
        add(db, "source-2", "s07_build")
        job = add(db, "task")
    assert projects == ["air"] and sent == [job]
    assert dispatch.counts["dispatch_error"] == before + 1
    with factory() as db:
        assert db.get(BackgroundJob, job).state == "pending_dispatch"


def test_first_savepoint_is_inside_real_root(store):
    settings, engine, factory = store
    sent = []
    with factory(info={"outbox_dispatcher": sent.append}) as db:
        with db.begin():
            with db.begin_nested():
                jid = add(db, "first")
            db.rollback()
    with factory() as db:
        assert db.get(BackgroundJob, jid) is None
    assert scan_and_recover_jobs(engine, sent.append, settings=settings).dispatched_pending == 0
    assert sent == []


def test_parent_rollback_and_session_close(store):
    _, _, factory = store
    sent = []
    with factory(info={"outbox_dispatcher": sent.append}) as first:
        with first.begin_nested() as parent:
            with first.begin_nested():
                dropped = add(first, "nested")
            parent.rollback()
        first.commit()
        assert not sent
        abandoned = add(first, "abandoned")
        first.close()
        committed = add(first, "committed")
        first.commit()
        assert sent == [committed]
        assert first.get(BackgroundJob, dropped) is None
        assert first.get(BackgroundJob, abandoned) is None


def test_periodic_migration_after_drain(store, monkeypatch):
    settings, engine, factory = store
    with factory.begin() as db:
        job = add(db, "migration", "zone_a.migrate")
    calls = []
    monkeypatch.setattr(periodic, "drain", lambda *_: calls.append("drain"))
    monkeypatch.setattr(periodic, "dispatch_job_via_celery", lambda _, jid: calls.append(jid))
    periodic.dispatch(engine, settings)
    assert calls == ["drain", job]
