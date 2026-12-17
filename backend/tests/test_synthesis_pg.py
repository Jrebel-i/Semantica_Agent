"""PostgreSQL row locks must reject a stale worker after the first version advance."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import select
from sqlalchemy.orm import Session
from test_evidence_ledger import rule, step
from test_postgres_projects import pg as pg
from test_postgres_projects import pytestmark as pytestmark

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation import evidence_sources


def test_evidence_reader_waits_on_project_before_control_takes_run(pg, monkeypatch):
    """Hold the project in a control request until a real HTTP reader reaches its first lock."""
    from datetime import UTC, datetime
    from threading import Event

    from sqlalchemy import event
    from test_project_pg import BASE

    from semantica_agent.modules.distillation import (
        synthesis_control,
        synthesis_records,
        synthesis_router,
    )
    from semantica_agent.modules.distillation.models import DistillationProposal

    client = pg[0]
    pid = "pg_review"
    response = client.post(BASE, json={"id": pid, "name": "并发审校", "type": "knowledge_only"})
    assert response.is_success, response.text
    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        now = datetime.now(UTC)
        db.add(
            DistillationProposal(
                project_id=pid,
                proposal_id="linked",
                source="gaps",
                title="订单",
                evidence_fingerprint="a" * 64,
                created_by_user_id="u",
                created_by_username="reviewer",
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        run = ledger.create(
            db,
            user_id="u",
            task_id="control",
            target="订单",
            source="gaps",
            frozen={"project_id": pid},
        )
        run.proposal_id = "linked"
        run.revision = 1
        rid = run.run_id
    # Isolate the database wait graph from the external publication and feedback fixtures.
    monkeypatch.setattr(synthesis_router, "reauthorize", lambda *a, **kw: None)
    monkeypatch.setattr(synthesis_control, "reauthorize", lambda *a, **kw: None)
    monkeypatch.setattr(synthesis_records, "verify_run_origin", lambda *a, **kw: None)
    project_locked, reader_started = Event(), Event()
    order = []

    def before(conn, cursor, sql, params, context, many):
        if "FOR SHARE" in sql:
            order.append(sql.split("FROM ")[1].split()[0])
            reader_started.set()

    def after(conn, cursor, sql, params, context, many):
        if (
            "FROM projects " in sql.replace("\n", " ")
            and "FOR UPDATE" in sql
            and not project_locked.is_set()
        ):
            project_locked.set()
            assert reader_started.wait(10)

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    path = f"/api/v1/distillation/{pid}/synthesis-runs/{rid}"
    try:
        with ThreadPoolExecutor(2) as workers:
            write = workers.submit(
                client.post, path + "/cancel", json=dict(expected_version=1, idempotency_key="stop")
            )
            assert project_locked.wait(10)
            read = workers.submit(client.get, path + "/evidence")
            result = write.result(timeout=15)
            assert result.is_success, result.text
            page = read.result(timeout=15)
            assert page.is_success and page.json()["data"]["version"] == 2, page.text
            assert order[:3] == [
                "projects",
                "distillation_proposals",
                "distillation_synthesis_runs",
            ], order
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)


def test_concurrent_review_uses_single_version(pg, monkeypatch):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    monkeypatch.setattr(evidence_sources, "reauthorize", lambda *a, **kw: None)
    with Session(engine) as db, db.begin():
        run = ledger.create(
            db,
            user_id="u",
            task_id="t",
            target="有效订单",
            source="migration",
            frozen={"project_id": "p"},
        )
        key = run.run_id
        db.add(
            ledger.Evidence(
                run_id=key,
                fingerprint="f",
                anchor={},
                mentions=[{}],
                status="PENDING",
                required=True,
                reason="待核实",
                rules=[],
            )
        )
    gate = Barrier(2)

    def advance(_):
        try:
            with Session(engine) as db, db.begin():
                live = db.get(ledger.Run, key)
                gate.wait(timeout=10)
                ledger.change(
                    db, live, {"f": [step(rule(), "EXTRACTED")]}, user_id="u", expected_version=1
                )
            return True
        except AppError as exc:
            assert exc.code == "SYNTHESIS_UNRESOLVED"
            return False

    try:
        with ThreadPoolExecutor(2) as workers:
            assert sorted(workers.map(advance, range(2))) == [False, True]
        with Session(engine) as db:
            assert db.get(ledger.Run, key).version == 2
            assert (
                db.scalars(select(ledger.Decision).where(ledger.Decision.run_id == key))
                .one()
                .version
                == 2
            )
    finally:
        engine.dispose()
