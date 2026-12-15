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
    lookup = call(client, headers, "lookup_dim_values", url=url, keyword="安卓端")
    assert not lookup["isError"], lookup
    assert lookup["structuredContent"]["matches"] == [
        dict(
            concept_ref="concept:channel__android_native_client",
            display_label="安卓原生客户端",
            synonym="安卓端",
            source="c_synonym",
        )
    ]
    assert "physical_value" not in str(lookup)
    for key in ("table_fqn", "column_name"):
        blocked = call(client, headers, "lookup_dim_values", url=url, keyword="安卓端", **{key: ""})
        assert "PROJECT_NO_WAREHOUSE_ZONE" in str(blocked)
    doc = call(client, headers, "read_knowledge_doc", url=url, zone="C", path="c_zone/" + path)
    assert "concept:air__carrier_code" in str(doc)
    age = timedelta(microseconds=1)
    assert not retire_release(builder, owner, pid, old, retain_for=age)
    assert client.delete(url, headers=headers).is_success
    assert retire_release(builder, owner, pid, old, retain_for=age)


def test_pg_metadata_reads_one_approved_record_and_loses_source_access(
    stores, sandbox_pg, monkeypatch, tmp_path
):
    import secrets

    from test_build_diff import _next
    from test_dtb_pull import TEST_KEK, FakeDtbGatewayClient
    from test_mcp_metadata import SALES, URL, task
    from test_zone_b_publication import BASE, CONFIG

    from semantica_agent.db.engine import create_session_factory

    client = sandbox_pg[0]
    settings = client.app.state.settings
    monkeypatch.setattr(settings, "credential_master_keys", TEST_KEK)
    monkeypatch.setattr(settings, "zone_a_snapshot_root", tmp_path / "snapshots")
    monkeypatch.setattr(settings, "zone_c_git_root", tmp_path / "git")
    monkeypatch.setattr(settings, "dtb_approved_dim_index_sources", "enumeration")
    pid = "proj_dw"
    _, owner, reader, builder = stores
    project = (pid, owner, reader, builder)
    response = client.post(
        "/api/v1/projects",
        json=dict(
            id=pid,
            name="数仓项目",
            type="warehouse",
            storage_backend="postgresql",
            default_dialect="Doris",
            initial_members=[],
        ),
    )
    assert response.is_success, response.text
    assert client.put(
        "/api/v1/projects/proj_dw/credentials/dtb-pull-key",
        json=dict(pull_key=secrets.token_urlsafe(30)),
    ).is_success
    config = CONFIG | dict(sync_dim_index=True, dim_index_source="enumeration")
    assert client.put(BASE + "/config", json=config).is_success
    gateway = FakeDtbGatewayClient()
    monkeypatch.setattr(client.app.state, "dtb_gateway_client", gateway, raising=False)
    first = gateway.tables_rows[0]
    first.update(
        column_name="amount",
        data_type="STRING",
        dim_index_source="enumeration",
        inline_enum_values=[
            dict(physical_value="01", display_label="华东"),
            dict(physical_value="02", display_label="华南"),
        ],
    )
    gateway.tables_rows[1] = dict(first, table_name="tmp_import", table_id=102)
    gateway.tasks_rows = [task(31, "tmp_import", first["table_name"])]
    factory = create_session_factory(client.app.state.engine)
    inputs = _next((client, gateway, factory, settings.resolved_zone_a_snapshot_root / "zone_b"))
    data = store._build(project, overlay=inputs)
    write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    headers = initialize(client, account(client, project=pid)[0], URL)

    def ask(tool, **args):
        return call(client, headers, tool, URL, **args)

    assert ask("search_knowledge", query=SALES, zones=["B"])["isError"]
    assert "SEARCH_REQUIRED" in str(ask("lookup_dim_values", keyword="华南"))
    store._publish(project, *data)
    with Session(reader) as db, db.begin():
        db.merge(CurrentRelease(project_id=pid, release_id=data[1]))
    assert not ask("search_knowledge", query=SALES, zones=["B"])["isError"]
    matches = ask("lookup_dim_values", keyword="华南")["structuredContent"]["matches"]
    assert matches == [
        dict(
            table_fqn=SALES,
            column_name="amount",
            physical_value="02",
            display_label="华南",
            source="b1_inline_enum",
            confidence=1.0,
        )
    ]
    assert "tmp_import" in str(ask("trace_lineage", table_fqn=SALES))
    desc = ask("describe_tables", table_fqns=[SALES])["structuredContent"]["tables"][0]
    assert desc["columns"][0]["inline_enum_values"] == first["inline_enum_values"]
    detail = "/api/v1/knowledge/proj_dw/zone-b/tables/" + SALES
    assert "华南" in client.get(detail).json()["data"]["b1_ossie_yaml"]
    monkeypatch.setattr(settings, "dtb_approved_dim_index_sources", "")
    denied = ask("lookup_dim_values", keyword="华南")
    assert denied["isError"] and "华南" not in str(denied)
    denied_detail = client.get(detail)
    assert denied_detail.status_code == 403 and "华南" not in denied_detail.text


def test_parallel_clarification_replay_uses_one_revision(stores, sandbox_pg, monkeypatch, tmp_path):

    from test_build_sources import compile_project
    from test_cli_clarifications import check_parallel_replay
    from test_zone_c_git_commit import _air_docs

    from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

    pid, owner, reader, builder = stores
    client = sandbox_pg[0]
    settings = client.app.state.settings
    monkeypatch.setattr(settings, "zone_c_git_root", tmp_path / "git")
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    path = "ontology/air.yaml"
    commit_zone_c_file_baseline(
        reader,
        pid,
        file_path=path,
        yaml_content=_air_docs()[path],
        actor_user_id=owner,
        zone_c_git_root=settings.resolved_zone_c_git_root,
    )
    data = store._build(stores, overlay=compile_project(client, pid))
    write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
    store._publish(stores, *data)
    with Session(reader) as db, db.begin():
        db.merge(CurrentRelease(project_id=pid, release_id=data[1]))

    url = "/mcp/" + pid
    h = initialize(client, account(client, project=pid)[0], url)
    hit = call(client, h, url=url, query="承运人")["structuredContent"]
    options = [
        dict(
            key=c["entity_ref"],
            title=c["display_name"],
            description="定义",
            evidence_ref=c["entity_ref"],
        )
        for c in hit["ambiguity_candidates"][0]["candidates"]
    ]
    check_parallel_replay(client, pid, h, options)
