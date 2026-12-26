"""Real PostgreSQL retention checks using the disposable #100 cluster."""

from datetime import timedelta

import pytest
import test_pg_store as store
from sqlalchemy import text
from sqlalchemy.orm import Session

from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_retention import (
    hold_release,
    pin_release,
    release_hold,
    retire_release,
)
from semantica_agent.modules.builds.pg_store import verify_release, write_candidate
from semantica_agent.modules.projects.pg_scope import authorize_scope

sandbox_pg = store.sandbox_pg
stores = store.stores
pytestmark = store.pytestmark


def _versions(stores, count=11):
    pid, _, reader, builder = stores
    versions = []
    for index in range(count):
        data = store._build(stores, model=f"v{index}")
        write_candidate(builder, *data, lambda _: [[1, 0]])
        store._publish(stores, *data)
        versions.append(data)
    with Session(reader) as s, s.begin():
        s.add(CurrentRelease(project_id=pid, release_id=versions[-1][1]))
    return versions


def test_retention_checks_age_last_ten_and_holders_then_reclaims_only_orphans(stores):
    pid, owner, reader, builder = stores
    versions = _versions(stores)
    _, old, inputs = versions[0]
    args = (builder, owner, pid)
    age = timedelta(microseconds=1)
    assert not retire_release(*args, old, retain_for=None)
    assert not retire_release(*args, old, retain_for=timedelta(days=30))
    assert not retire_release(*args, versions[1][1], retain_for=age)
    assert not retire_release(*args, versions[-1][1], retain_for=age)
    for kind in ("session", "approval", "answer", "build", "rollback", "export"):
        hold = (reader, owner, pid, old, kind, "holder")
        hold_release(*hold)
        assert not retire_release(*args, old, retain_for=age)
        release_hold(*hold)
    with Session(reader) as s, s.begin():
        pin_release(s, owner, pid, old)
        assert not retire_release(*args, old, retain_for=age)
    assert retire_release(*args, old, retain_for=age)
    assert not retire_release(*args, old, retain_for=age)
    with pytest.raises(ValueError):
        verify_release(reader, owner, pid, old, inputs)
    verify_release(reader, owner, pid, versions[1][1], versions[1][2])
    with Session(builder) as s, s.begin():
        authorize_scope(
            s,
            user_id=owner,
            project_id=pid,
            release_id=old,
            permission="builds:manage",
            building=True,
        )
        assert s.scalar(text("SELECT count(*) FROM semantica_search.knowledge_embeddings")) == 10
        assert s.scalar(text("SELECT count(*) FROM semantica_search.knowledge_search_cards")) == 1
        assert s.scalar(text("SELECT count(*) FROM semantica_search.knowledge_release_items")) == 0
        assert s.scalar(
            text("SELECT manifest FROM public.knowledge_builds WHERE release_id=:rid"),
            dict(rid=old),
        )


def test_unversioned_chat_active_build_and_historical_rollback_each_block_retirement(stores):
    from datetime import UTC, datetime
    from uuid import uuid4

    from semantica_agent.modules.builds.models import Build, Rollback
    from semantica_agent.modules.chat.models import ChatSession
    from semantica_agent.modules.jobs.models import BackgroundJob

    pid, owner, reader, builder = stores
    versions = _versions(stores)
    old = versions[0][1]

    def retire():
        return retire_release(builder, owner, pid, old, retain_for=timedelta(microseconds=1))

    now = datetime.now(UTC)
    chat = uuid4().hex
    with Session(reader) as s, s.begin():
        s.add(
            ChatSession(
                session_id=chat,
                project_id=pid,
                owner_user_id=owner,
                title="test",
                agent_runner="test",
                model_id="test",
                thinking_level=None,
                lifecycle="active",
                updated_at=now,
            )
        )
    assert not retire()
    pending = store._build(stores, model="pending")[0]
    with Session(reader) as s, s.begin():
        s.get(ChatSession, chat).lifecycle = "archived"
        s.get(Build, pending.job_id).base_release = old
    assert not retire()
    with Session(reader) as s, s.begin():
        s.get(BackgroundJob, pending.job_id).state = "failed"
        s.get(CurrentRelease, pid).release_id = old
    assert not retire()
    with Session(reader) as s, s.begin():
        s.get(CurrentRelease, pid).release_id = versions[-1][1]
        s.add(
            Rollback(
                rollback_id=uuid4().hex,
                project_id=pid,
                previous=old,
                target=versions[-1][1],
                user_id=owner,
                created_at=now,
            )
        )
    assert not retire()


@pytest.mark.parametrize(
    ("position", "run_status"), [(0, "completed"), (1, "running"), (0, "failed"), (1, "cancelled")]
)
def test_evaluation_keeps_only_the_release_used_for_its_answer(stores, position, run_status):
    from uuid import uuid4

    from semantica_agent.modules.chat.models import ChatRun, ChatSession
    from semantica_agent.modules.iam.usecases import _utc_now

    pid, owner, reader, builder = stores
    versions = _versions(stores, count=12)
    held, unrelated = versions[position][1], versions[1 - position][1]
    now = _utc_now()
    turn = uuid4().hex
    chat = dict(session_id="eval_" + turn, project_id=pid, agent_runner="pi", model_id="test")
    with Session(reader) as s, s.begin():
        s.add(
            ChatSession(
                **chat, owner_user_id=owner, title="评测", lifecycle="evaluation", updated_at=now
            )
        )
        s.flush()
        s.add(
            ChatRun(
                **chat,
                run_id=turn,
                message_id=uuid4().hex,
                is_evaluation=True,
                user_id=owner,
                login_session_id=uuid4().hex,
                client_request_id=turn,
                fingerprint=turn,
                content="订单口径",
                release_id=held,
                backend="postgresql",
                mcp_hash=uuid4().hex,
                model_hash=uuid4().hex,
                status=run_status,
                created_at=now,
                expires_at=now,
            )
        )
    age = timedelta(microseconds=1)
    assert not retire_release(builder, owner, pid, held, retain_for=age)
    assert retire_release(builder, owner, pid, unrelated, retain_for=age)
    verify_release(reader, owner, pid, held, versions[position][2])


def test_holder_permissions_and_cross_project_rejection(stores, sandbox_pg):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.projects.models import ProjectMember

    pid, owner, reader, builder = stores
    member = sandbox_pg[4]
    job, version, inputs = store._build(stores)
    write_candidate(builder, job, version, inputs, lambda _: [[1, 0]])
    store._publish(stores, job, version, inputs)
    with pytest.raises(AppError):
        hold_release(reader, member, pid, version, "session", "chat")
    now = _utc_now()
    with Session(reader) as s, s.begin():
        s.add(
            ProjectMember(
                project_id=pid, user_id=member, role_id="user", created_at=now, updated_at=now
            )
        )
    hold_release(reader, member, pid, version, "session", "chat")
    with pytest.raises(AppError):
        hold_release(reader, member, pid, version, "rollback", "rb")
    with pytest.raises(ValueError):
        hold_release(reader, owner, pid, version, "unsupported", "chat")
    release_hold(reader, owner, pid, version, "session", "chat")
    with Session(reader) as s, s.begin():
        pin_release(s, owner, pid, version)
        assert s.scalar(text("SELECT count(*) FROM semantica_search.release_holders")) == 1
    release_hold(reader, member, pid, version, "session", "chat")


def test_paged_search_cannot_fall_back_to_retired_pg_release(stores, monkeypatch):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation import frozen_sources, paged_tools

    pid, owner, reader, builder = stores
    _, old, _ = _versions(stores)[0]
    assert retire_release(builder, owner, pid, old, retain_for=timedelta(microseconds=1))

    def missing_index(*args, **kwargs):
        assert not kwargs.get("source_only"), "retired snapshot must never be reopened"
        raise AppError(status_code=503, code="RELEASE_UNAVAILABLE", message="retired")

    monkeypatch.setattr(frozen_sources, "_read", missing_index)
    with pytest.raises(AppError) as exc:
        paged_tools.read_page(
            reader,
            None,
            user_id=owner,
            frozen=dict(project_id=pid, release_id=old, backend="postgresql"),
            execution_id="check",
            tool=paged_tools.SEARCH,
            remaining=2000,
            reserved=2000,
        )
    assert exc.value.code == "RELEASE_UNAVAILABLE" and exc.value.status_code == 409
