"""Concurrent mentions in two CLI sessions must not race a publication or a replay."""

from concurrent.futures import ThreadPoolExecutor

import test_pg_store as store
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_build_sources import compile_project
from test_project_mcp import account, call, initialize

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_store import write_candidate
from semantica_agent.modules.distillation.feedback import Feedback, Mention
from semantica_agent.modules.jobs.models import BackgroundJob

sandbox_pg = store.sandbox_pg
stores = store.stores
pytestmark = store.pytestmark


def test_concurrent_gap_reports(stores, sandbox_pg, monkeypatch, tmp_path):
    pid, _, reader, builder = stores
    client = sandbox_pg[0]
    monkeypatch.setattr(client.app.state.settings, "zone_c_git_root", tmp_path / "git")
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    url = "/mcp/" + pid
    data = store._build(stores, overlay=compile_project(client, pid))
    write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
    store._publish(stores, *data)
    with Session(reader) as db, db.begin():
        db.merge(CurrentRelease(project_id=pid, release_id=data[1]))
    auth = account(client, project=pid)[0]
    headers = [initialize(client, auth, url) for _ in range(2)]
    for h in headers:
        assert not call(client, h, url=url, query="渠道")["isError"]

    def report(n):
        return call(
            client,
            headers[n],
            "report_knowledge_gap",
            url,
            user_question="渠道统计",
            missing_concepts=["渠道"],
            searched_scope=["业务文档", "语义资产"][n],
        )["structuredContent"]["gap_id"]

    with ThreadPoolExecutor(2) as pool:
        first, second, replay = pool.map(report, [0, 1, 0])
    assert first == second == replay == report(0)
    with Session(reader) as db:
        row = db.get(Feedback, first)
        assert row.trigger_count == 2 and set(row.details["searched_scope"]) == {
            "业务文档",
            "语义资产",
        }
        assert len(list(db.scalars(select(Mention).where(Mention.item_id == first)))) == 2
        assert list(
            db.scalars(select(BackgroundJob.job_id).where(BackgroundJob.dedupe_key == first))
        ) == [row.job_id]
