"""S08.2 MCP on the restricted PostgreSQL runtime and private Unix socket."""

from datetime import timedelta

import test_pg_store as store
from sqlalchemy.orm import Session
from test_project_mcp import account, call, initialize

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_retention import retire_release
from semantica_agent.modules.builds.pg_store import write_candidate

sandbox_pg = store.sandbox_pg
stores = store.stores
pytestmark = store.pytestmark


def test_published_only_and_retained_through_delete(stores, sandbox_pg, monkeypatch, tmp_path):
    pid, owner, reader, builder = stores
    client = sandbox_pg[0]
    monkeypatch.setattr(client.app.state.settings, "zone_c_git_root", tmp_path / "git")
    url = "/mcp/" + pid
    h, _ = account(client, project=pid)
    headers = initialize(client, h, url)
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )

    def query():
        return call(client, headers, url=url, query="安卓端")

    from test_build_sources import compile_project
    from test_zone_c_git_commit import _air_docs

    from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

    path = "ontology/air.yaml"
    commit_zone_c_file_baseline(
        reader,
        pid,
        file_path=path,
        yaml_content=_air_docs()[path],
        actor_user_id=owner,
        zone_c_git_root=client.app.state.settings.resolved_zone_c_git_root,
    )
    overlay = compile_project(client, pid)
    for i in range(11):
        data = store._build(stores, model=f"v{i}", overlay=overlay)
        write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
        if i == 0:
            assert query()["isError"]
        store._publish(stores, *data)
        with Session(reader) as db, db.begin():
            db.merge(CurrentRelease(project_id=pid, release_id=data[1]))
        if i == 0:
            old = data[1]
            assert query()["structuredContent"]["c_zone_hits"][0]["yaml_file"] == "c_zone/" + path
    doc = call(client, headers, "read_knowledge_doc", url=url, zone="C", path="c_zone/" + path)
    assert "concept:air__carrier_code" in str(doc)
    age = timedelta(microseconds=1)
    assert not retire_release(builder, owner, pid, old, retain_for=age)
    assert client.delete(url, headers=headers).is_success
    assert retire_release(builder, owner, pid, old, retain_for=age)
