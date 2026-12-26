"""Run from backend/: PYTHONPATH=src:tests python -m pytest -s -q ../scripts/bench_mcp.py.

Use SEMANTICA_TEST_PG_BIN to create a private socket-only PostgreSQL cluster.
Local TestClient, real SQL, published fixtures and a deterministic embedding provider.
"""

from datetime import UTC, datetime, timedelta

from bench_common import measure
from semantica_agent.modules.builds import indexes
from semantica_agent.modules.iam.usecases import SessionData
from semantica_agent.modules.mcp.evidence import matching_bindings
from semantica_agent.modules.mcp.metadata import _lookup
from semantica_agent.modules.workspace.models import McpServiceAccount, PersonalSkill
from semantica_agent.modules.workspace.service_accounts import list_service_accounts
from semantica_agent.modules.workspace.usecases import upload_personal_skill_package
from test_build_sources import prepare_warehouse
from test_join_proofs import HEALTHY, approved, release
from test_mcp_metadata import SALES, TICKETS, URL
from test_pg_store import pg_warehouse as pg_warehouse
from test_pg_store import sandbox_pg as sandbox_pg
from test_project_mcp import ACCOUNTS, account, call, initialize, rpc
from test_project_pg import BASE, PAYLOAD


def test_roles():
    # Stress a concept spanning many physical mappings with several selected metrics.
    matched = ("airport", "gmv", "orders", "seats")
    for count in (12, 1000, 3000):
        names = [f"binding:air__{i}" for i in range(count)]
        nodes = {"airport": dict(kind="concept")}
        for name in names:
            nodes[name] = dict(
                id=name, kind="binding", sql_eligible=True, payload=dict(concept_ref="airport")
            )
        for metric in ("gmv", "orders", "seats"):
            nodes[metric] = dict(kind="metric", sources=list(reversed(names)))

        def roles(nodes=nodes):
            candidates = matching_bindings("机场", nodes, {}, matched)
            return [b["id"] for b in candidates["airport"]]

        assert roles() == names
        measure(f"mcp_binding_intersection_{count}", roles, batch=100 if count == 12 else 1)


def test_dimension_lookup():
    # Many physical columns may independently use the same display label.
    enum = [dict(display_label="安卓端", physical_value="android")]
    for count in (5, 1000):
        tables = {
            f"hive.app.client_{i}": dict(columns=[dict(name="os", inline_enum_values=enum)])
            for i in range(count)
        }
        for scoped in (True, False):
            args = dict(keyword="安卓端", top_k=1)
            if scoped:
                args["table_fqn"] = "hive.app.client_0"

            def lookup(args=args, tables=tables):
                return _lookup({"graph": []}, tables, args, False)

            matches, notice = lookup()
            assert len(matches["matches"]) == int(scoped) and ("澄清" in notice) != scoped
            key = "scoped" if scoped else "ambiguous"
            measure(f"mcp_dimension_{key}_{count}", lookup, batch=100)


def test_workspace(sandbox_pg):
    client, owner, *_ = sandbox_pg
    assert client.post(BASE, json=PAYLOAD).status_code == 201
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
    state = client.app.state
    now = datetime(2026, 12, 1, tzinfo=UTC)
    common = dict(owner_user_id=actor.user.user_id, created_at=now, updated_at=now)
    account_info = dict(
        common,
        project_id=PAYLOAD["id"],
        scope="knowledge_read",
        required_permissions_json='["ask:chat"]',
        secret_prefix="masked",
        secret_hash="unused",
        secret_salt="unused",
        expires_at=now + timedelta(days=365),
    )
    skill_info = dict(
        common,
        description="测试",
        skill_md_content="账单",
        files_json="[]",
        content_sha256="unused",
    )

    def page(search=None):
        result = list_service_accounts(
            state.engine, actor=actor, page=2, page_size=10, search=search
        )
        return result.total, [item.sa_id for item in result.items]

    def http():
        result = client.get(ACCOUNTS, params=dict(page=2, page_size=10)).json()["data"]
        return result["total"], [item["sa_id"] for item in result["items"]]

    def preview():
        return upload_personal_skill_package(
            state.engine,
            state.settings,
            actor=actor,
            uploaded_items=[("SKILL.md", b"# bill")],
            conflict_strategy="error",
            custom_name="bill",
            preview_only=True,
            enabled=True,
            request_id="preview",
        ).model_dump()

    before = 0
    for count in (30, 1000, 30_000):
        with owner.begin() as db:
            for start in range(before, count, 1000):
                ids = [f"item_{i:06}" for i in range(start, min(start + 1000, count))]
                db.execute(
                    McpServiceAccount.__table__.insert(),
                    [dict(account_info, sa_id=key, name_suffix=key, client_id=key) for key in ids],
                )
                db.execute(
                    PersonalSkill.__table__.insert(),
                    [dict(skill_info, skill_id=key, name=key) for key in ids],
                )
        before = count
        expected = count, [f"item_{i:06}" for i in range(count - 11, count - 21, -1)]
        assert page() == http() == expected
        assert preview()["preview"]["suggested_rename"] == "bill-v2"
        search = "ITEM_000"
        selected = min(1000, count)
        assert page(search) == (
            selected,
            [f"item_{i:06}" for i in range(selected - 11, selected - 21, -1)],
        )
        measure(f"account_page_{count}", page)
        measure(f"account_search_{count}", lambda search=search: page(search))
        measure(f"account_page_http_{count}", http)
        measure(f"skill_preview_{count}", preview)


def test_mcp(pg_warehouse, monkeypatch):
    client, gateway, *_ = pg_warehouse
    gateway.tasks_rows[0]["task_src"] = (
        f"INSERT OVERWRITE TABLE {SALES} SELECT t.day_num AS day_num FROM {TICKETS} t;"
    )
    prepare_warehouse(pg_warehouse)
    approved(client)
    release(pg_warehouse)
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    token, _ = account(client, project="proj_dw")
    h = initialize(client, token, URL)

    def request(method):
        response = rpc(client, h, method, url=URL).json()
        assert "result" in response
        return response

    measure("mcp_ping", lambda: request("ping"))
    measure("mcp_list", lambda: request("tools/list"))
    for name, args in (
        ("search_knowledge", dict(query=SALES, zones=["B", "C"])),
        ("describe_tables", dict(table_fqns=[SALES])),
        ("lookup_dim_values", dict(keyword="安卓端", top_k=1)),
        ("trace_lineage", dict(table_fqn=SALES, depth=1)),
    ):

        def invoke(name=name, args=args):
            result = call(client, h, name, URL, **args)
            assert not result["isError"], result
            data = result["structuredContent"]
            if name == "trace_lineage":
                assert data["tasks"] and any(
                    e["source_table_fqn"] == TICKETS for e in data["edges"]
                )
            return data

        measure("mcp_" + name, invoke)

    found = call(client, h, url=URL, query=HEALTHY, zones=["C"], top_k=1)
    (hit,) = found["structuredContent"]["c_zone_hits"]
    assert hit["entity_ref"] == HEALTHY

    def read():
        result = call(
            client,
            h,
            "read_knowledge_doc",
            URL,
            zone="C",
            path=hit["source_path"],
            anchor=hit["anchor"],
        )
        text = result["content"][0]["text"]
        assert not result["isError"] and HEALTHY in text
        return text

    measure("mcp_read_knowledge_doc", read)
