"""S08.2 MCP on the restricted PostgreSQL runtime and private Unix socket."""

from datetime import timedelta

import test_pg_store as store
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_native_knowledge_topics import sources as sources
from test_project_mcp import account, call, initialize

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_retention import retire_release
from semantica_agent.modules.builds.pg_store import write_candidate
from semantica_agent.modules.mcp.models import McpSession

sandbox_pg = store.sandbox_pg
stores = store.stores
pytestmark = store.pytestmark
warehouse = store.pg_warehouse


def test_native_candidate_chapters_and_scenario_members(
    warehouse, sources, monkeypatch, migrated_settings_factory
):
    from native_adp_helpers import build_release, data, prepare
    from test_native_knowledge_topics import BODY, REF, bind, commit, files, propose, shared, topic
    from test_native_scenarios_pending import ADP
    from test_single_asset_topic_read import URL, read, text

    client = warehouse[0]
    prepare(warehouse)
    settings, _ = migrated_settings_factory()
    monkeypatch.setattr(
        client.app.state.settings, "platform_model_budgets", settings.platform_model_budgets
    )
    monkeypatch.setattr(
        client.app.state.settings, "stage1_verification_protocol", "legacy"
    )
    client.app.state.settings.model_fields_set.discard("stage1_verification_protocol")
    span = sources("结算流程")
    paragraph = "逐笔复核异常款项。"
    commit(
        client,
        propose(
            client,
            [*files(shared()), topic(BODY + "\n## 异常处理\n" + paragraph)],
            bind([span]),
            bind([span], paragraph, "p2"),
        ),
    )
    rid = build_release(client)
    for query in ("机票", "利润率"):
        result = data(
            client.post(
                "/api/v1/retrieval/proj_dw/debug-search",
                json=dict(query=query, channels=["exact"], zones=["C"], release_id=rid),
            )
        )
        assert ADP in {hit["ref"] for hit in result["hits"]}
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    token, _ = account(client, project="proj_dw")
    headers = initialize(client, token, URL)
    reply = call(client, headers, url=URL, query="异常处理", zones=["C"], top_k=20)
    assert not reply["isError"], reply
    hits = [h for h in reply["structuredContent"]["c_zone_hits"] if h["entity_ref"] == REF]
    assert {h["anchor"] for h in hits} == {"p1", "p2"}
    assert hits[0]["anchor"] == "p2" and hits[0]["start_line"] == hits[0]["end_line"] == 6
    assert text(read(client, headers, hits[0]["source_path"], anchor="p2")) == paragraph


def test_published_only_and_retained_through_delete(stores, sandbox_pg, monkeypatch, tmp_path):
    pid, owner, reader, builder = stores
    client = sandbox_pg[0]
    monkeypatch.setattr(client.app.state.settings, "zone_c_git_root", tmp_path / "git")
    url = "/mcp/" + pid
    h, sa = account(client, project=pid)
    headers = initialize(client, h, url)
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )

    def query():
        return call(client, headers, url=url, query="订单号")

    from native_adp_helpers import ONTOLOGY, commit_adp, native_files
    from test_build_sources import compile_project

    path = ONTOLOGY
    commit_adp(client, [f for f in native_files() if f["file_path"] == path], project=pid)
    overlay = compile_project(client, pid)
    # Keep the pure-knowledge synonym projection in this synthetic retention candidate.
    overlay["graph"][0]["payload"]["ai_context"] = dict(synonyms=["订单号"])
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
        hit = query()["structuredContent"]["c_zone_hits"][0]
        assert hit["source_path"] == "c_zone/" + path and hit["anchor"] == hit["entity_ref"]
        with Session(reader) as db:
            assert db.scalar(select(McpSession.release_id).where(McpSession.sa_id == sa)) == old
    lookup = call(client, headers, "lookup_dim_values", url=url, keyword="订单号")
    assert not lookup["isError"], lookup
    assert lookup["structuredContent"]["matches"] == [
        dict(
            concept_ref="concept:air__order_code",
            display_label="订单编号",
            synonym="订单号",
            source="c_synonym",
        )
    ]
    assert "physical_value" not in str(lookup)
    for key in ("table_fqn", "column_name"):
        blocked = call(client, headers, "lookup_dim_values", url=url, keyword="安卓端", **{key: ""})
        assert "PROJECT_NO_WAREHOUSE_ZONE" in str(blocked)
    doc = call(
        client,
        headers,
        "read_knowledge_doc",
        url=url,
        zone="C",
        path=hit["source_path"],
        anchor=hit["anchor"],
    )
    assert hit["anchor"] in str(doc) and "concept:air__carrier_code" not in str(doc)
    age = timedelta(microseconds=1)
    assert not retire_release(builder, owner, pid, old, retain_for=age)
    assert client.delete(url, headers=headers).is_success
    assert retire_release(builder, owner, pid, old, retain_for=age)


def test_pg_metadata_reads_one_approved_record_and_loses_source_access(
    stores, sandbox_pg, monkeypatch, tmp_path
):
    import secrets

    from test_dtb_pull import TEST_KEK, FakeDtbGatewayClient
    from test_mcp_metadata import SALES, URL, task
    from test_zone_b_publication import BASE, CONFIG
    from warehouse_build_helpers import _next

    from semantica_agent.db.engine import create_session_factory

    client = sandbox_pg[0]
    settings = client.app.state.settings
    monkeypatch.setattr(settings, "credential_master_keys", TEST_KEK)
    monkeypatch.setattr(settings, "zone_a_snapshot_root", tmp_path / "snapshots")
    monkeypatch.setattr(settings, "zone_c_git_root", tmp_path / "git")
    monkeypatch.setattr(settings, "dtb_approved_dim_index_sources", "enumeration")
    pid = "proj_metadata"
    base = BASE.replace("proj_dw", pid)
    url = URL.replace("proj_dw", pid)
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
        f"/api/v1/projects/{pid}/credentials/dtb-pull-key",
        json=dict(pull_key=secrets.token_urlsafe(30)),
    ).is_success
    config = CONFIG | dict(sync_dim_index=True, dim_index_source="enumeration")
    assert client.put(base + "/config", json=config).is_success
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
    inputs = _next(
        (client, gateway, factory, settings.resolved_zone_a_snapshot_root / "zone_b"), pid
    )
    data = store._build(project, overlay=inputs)
    write_candidate(builder, *data, lambda texts: [[1, 0] for _ in texts])
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    headers = initialize(client, account(client, project=pid)[0], url)

    def ask(tool, **args):
        return call(client, headers, tool, url, **args)

    assert ask("search_knowledge", query=SALES, zones=["B"])["isError"]
    assert "SEARCH_REQUIRED" in str(ask("lookup_dim_values", keyword="华南"))
    store._publish(project, *data)
    with Session(reader) as db, db.begin():
        db.merge(CurrentRelease(project_id=pid, release_id=data[1]))
    assert not ask("search_knowledge", query=SALES, zones=["B"])["isError"]
    assert "tmp_import" in str(ask("trace_lineage", table_fqn=SALES))
    desc = ask("describe_tables", table_fqns=[SALES])["structuredContent"]["tables"][0]
    assert desc["columns"][0]["inline_enum_values"] == first["inline_enum_values"]
    detail = f"/api/v1/knowledge/{pid}/zone-b/tables/" + SALES
    # #49. Change only the approved sources, leaving the SA and its pinned release intact.
    for approved, allowed in [
        ("enumeration", True),
        ("", False),
        ("other, enumeration_extra", False),
        ("other, enumeration", True),
    ]:
        monkeypatch.setattr(settings, "dtb_approved_dim_index_sources", approved)
        response = client.get(detail)
        assert response.status_code == (200 if allowed else 403)
        for code, label in (("01", "华东"), ("02", "华南")):
            result = ask("lookup_dim_values", keyword=label)
            if allowed:
                assert result["structuredContent"]["matches"] == [
                    dict(
                        table_fqn=SALES,
                        column_name="amount",
                        physical_value=code,
                        display_label=label,
                        source="b1_inline_enum",
                        confidence=1.0,
                    )
                ]
                assert label in response.json()["data"]["b1_ossie_yaml"]
            else:
                assert result["isError"] and label not in str(result)
                assert label not in response.text


def test_parallel_clarification_replay_uses_one_revision(stores, sandbox_pg, monkeypatch, tmp_path):

    from native_air import reviewed
    from test_build_sources import compile_project
    from test_cli_clarifications import check_parallel_replay
    from test_zone_c_git_commit import _air_docs

    pid, owner, reader, builder = stores
    client = sandbox_pg[0]
    settings = client.app.state.settings
    monkeypatch.setattr(settings, "zone_c_git_root", tmp_path / "git")
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    path = "ontology/air.ontology.yaml"
    reviewed(client, pid, {path: _air_docs()[path]})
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
