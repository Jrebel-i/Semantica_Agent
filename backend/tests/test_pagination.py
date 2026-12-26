"""Contract §1.4. Out-of-range pages are empty even beyond database integer limits."""

from test_document_snapshots import ZONE, kb, stage  # noqa: F401


def _fetch(client, path, size, page):
    feedback = path.endswith("/items")
    params = (
        dict(offset=(page - 1) * size, limit=size) if feedback else dict(page=page, page_size=size)
    )
    response = client.get(path, params=params)
    assert response.status_code == 200, (path, response.text)
    return response.json()["data"]


def test_pages_past_the_end_preserve_the_filtered_totals_and_metadata(kb):  # noqa: F811
    client, _ = kb
    stage(client)
    for path in (
        "/api/v1/system/events",
        "/api/v1/system/jobs",
        "/api/v1/iam/users",
        ZONE + "/migration-tasks",
        "/api/v1/builds/proj_kb/jobs",
        "/api/v1/distillation/proj_kb/synthesis-tasks",
        "/api/v1/distillation/proj_kb/correction/items",
    ):
        for size in (1, 17):
            first = _fetch(client, path, size, 1)
            assert first["total_pages"] == -(-first["total"] // size)
            for page in (first["total_pages"] + 1, 2**63 + 1, 10**25):
                assert _fetch(client, path, size, page) == dict(first, page=page, items=[]), path


def test_synthesis_task_pages_count_only_their_own_runs_in_one_batch(kb):  # noqa: F811
    from datetime import UTC, datetime
    from itertools import product

    from sqlalchemy import event, insert

    from semantica_agent.modules.distillation.evidence_ledger import Run
    from semantica_agent.modules.distillation.synthesis_tasks import Task

    client, _ = kb
    engine = client.app.state.engine
    path = "/api/v1/distillation/proj_kb/synthesis-tasks"
    stamp = datetime(2026, 1, 2, tzinfo=UTC)
    cases = {f"task_{i:02d}": counts for i, counts in enumerate(product(range(3), repeat=3))}
    with engine.begin() as db:
        db.execute(
            insert(Task),
            [
                dict(
                    project_id="proj_kb",
                    task_id=tid,
                    key=tid,
                    user_id="author",
                    mode="full",
                    request_digest=tid,
                    frozen={"release_id": tid},
                    dependencies={},
                    created_at=stamp,
                )
                for tid in cases
            ],
        )
        db.execute(
            insert(Run),
            [
                dict(
                    project_id=pid,
                    task_id=tid,
                    run_id=f"{tid}-{pid}-{phase}-{i}",
                    phase=phase,
                    user_id="author",
                    source="migration",
                    target="target",
                    frozen={},
                )
                for tid, counts in cases.items()
                for pid, phases in (("proj_kb", counts), ("other", (1, 0, 0)))
                for phase, n in zip(("merged", "blocked", "discovered"), phases, strict=True)
                for i in range(n)
            ],
        )

    queries = []

    def trace(conn, cursor, sql, params, context, many):
        if Run.__tablename__ in sql:
            queries.append(sql)

    event.listen(engine, "before_cursor_execute", trace)
    try:
        for size in (1, 8, 100):
            observed = []
            for page in range(1, -(-len(cases) // size) + 2):
                queries.clear()
                data = _fetch(client, path, size, page)
                assert data["total"] == len(cases)
                assert len(queries) <= 1
                for row in data["items"]:
                    tid = row["task_id"]
                    observed.append(tid)
                    assert row["release_id"] == tid
                    assert (row["merged"], row["blocked"], row["total"]) == (
                        *cases[tid][:2],
                        sum(cases[tid]),
                    )
            assert observed == list(cases)
    finally:
        event.remove(engine, "before_cursor_execute", trace)
