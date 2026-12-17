"""Same approved publication, end user and SQL through both MCP credentials."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import test_pg_store as store
from sqlalchemy import select
from test_agent_runners_and_probes import DIGEST_PI_V1, FakeRunnerVerifier, runner_catalog
from test_chat_sessions import API, KB, data
from test_cli_execution import ARGS
from test_join_proofs import PID, approved, release, report
from test_mcp_metadata import SALES, URL
from test_personal_model_pool import RUNNERS, SYNC, PersonalGateway, bind
from test_project_mcp import ACCOUNTS, call, initialize, rpc
from test_query_grain import LEFT, RIGHT, SQL
from test_query_plans import CHECKS
from test_query_sample import KEY, setup
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.chat.grants import issue
from semantica_agent.modules.chat.models import ChatRun
from semantica_agent.modules.iam.usecases import resolve_authenticated_session
from semantica_agent.modules.query.execution import Execution

QUESTION = "按安卓端统计 metric:air__ticket_count"
sandbox_pg = store.sandbox_pg
pg_warehouse = store.pg_warehouse


def web_grant(client, factory, view, question=QUESTION):
    state = client.app.state
    state.settings.chat_sandbox = runner_catalog()
    state.agent_runner_verifier = FakeRunnerVerifier()
    state.personal_model_gateway = PersonalGateway()
    data(client.get(RUNNERS))
    data(client.post(RUNNERS + "/pi/verify", json={"candidate_image_digest": DIGEST_PI_V1}))
    bind(client)
    data(client.post(SYNC))
    config = dict(KB, project_id=PID, dialect=ARGS["dialect"])
    sid = data(client.post(API, json=config))["session_id"]
    actor = resolve_authenticated_session(
        state.engine, state.settings, client.headers["Authorization"].split()[1]
    )
    now = datetime.now(UTC)
    run_id = uuid4().hex
    with factory.begin() as db:
        run = ChatRun(
            **config,
            run_id=run_id,
            session_id=sid,
            active_slot=sid,
            login_session_id=actor.session_id,
            user_id=actor.user.user_id,
            message_id=uuid4().hex,
            client_request_id="parity",
            fingerprint="parity",
            content=question,
            release_id=view.release_id,
            backend=view.storage_backend,
            status="running",
            created_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        grant = issue(run, "mcp")
        issue(run, "model")
        db.add(run)
    return {"Authorization": "Bearer " + grant, "X-Semantica-Run-Id": run_id}


def test_native_binding_read_does_not_enable_sql(warehouse):
    from native_search_helpers import ANDROID, prepare_search
    from test_project_mcp import account

    prepare_search(warehouse)
    client = warehouse[0]
    view = release(warehouse)()
    auth, _ = account(client, project=PID)
    before = len(warehouse[1].submit_calls)
    results = []
    for token in (auth, web_grant(client, warehouse[2], view, ANDROID)):
        h = initialize(client, token, URL)

        def invoke(name, headers=h, **args):
            return call(client, headers, name, URL, **args)

        reply = invoke("search_knowledge", query=ANDROID, zones=["C"], top_k=1)
        hit = reply["structuredContent"]["c_zone_hits"][0]
        assert hit["anchor"] == ANDROID and hit["start_line"] is hit["end_line"] is None
        results.append(read_binding(invoke, hit))
        assert invoke("validate_sql", **ARGS)["isError"]
    assert results[0] == results[1] and "filter_predicate" in str(results[0])
    assert len(warehouse[1].submit_calls) == before


def read_binding(invoke, binding):
    doc = invoke(
        "read_knowledge_doc", zone="C", path=binding["source_path"], anchor=binding["anchor"]
    )
    assert not doc["isError"] and binding["entity_ref"] in doc["content"][0]["text"]
    return doc


def check_evidence(invoke):
    search = invoke("search_knowledge", query=QUESTION, zones=["B", "C"], top_k=20)
    assert not search["isError"], search
    hits = search["structuredContent"]["c_zone_hits"]
    binding = next(hit for hit in hits if hit["entity_ref"] == "binding:air__terminal_android")
    doc = read_binding(invoke, binding)
    tables = invoke("describe_tables", table_fqns=[LEFT, RIGHT])["structuredContent"]
    assert tables["tables"][1]["table_fqn"] == RIGHT
    lookup = invoke("lookup_dim_values", keyword="安卓端", table_fqn=SALES)["structuredContent"]
    assert lookup["matches"][0]["physical_value"] == "android"
    lineage = invoke("trace_lineage", table_fqn=LEFT, depth=1)["structuredContent"]
    for tool, args in [
        ("request_clarification", dict(question="选择哪个口径", options=[])),
        (
            "report_knowledge_gap",
            dict(user_question=QUESTION, missing_concepts=[], searched_scope="C"),
        ),
    ]:
        error = invoke(tool, **args)
        assert error["isError"] and error["content"][0]["text"] == "INVALID_TOOL_ARGUMENTS"
    return search["structuredContent"], doc, tables, lookup, lineage


def check_sql(client, headers):
    def invoke(name, **args):
        return call(client, headers, name, URL, **args)

    tools = rpc(client, headers, "tools/list", url=URL).json()["result"]["tools"]
    assert len(tools) == 10
    evidence = check_evidence(invoke)
    valid = ARGS["sql"]
    cases = [
        (SQL, "缺少同一数据集的必选筛选"),
        (valid.replace(f"{LEFT} t JOIN {RIGHT} d", f"{RIGHT} d JOIN {LEFT} t"), "方向一致"),
        (valid.replace("COUNT(t.ticket_no)", "COUNT(d.terminal_id)"), "右侧度量可能重复"),
        (valid, None),
    ]
    outcomes = []
    for sql, reason in cases:
        result = invoke("validate_sql", sql=sql, dialect=ARGS["dialect"])
        assert not result["isError"], result
        row = result["structuredContent"]
        checks = row["checks"]
        assert set(checks) == CHECKS
        assert checks["syntax_readonly"]["passed"] and checks["partition_filter"]["passed"]
        assert row["valid"] is (reason is None), row
        assert checks["catalog_schema"]["passed"] is row["valid"]
        if reason:
            assert reason in str(row["errors"]), row
            assert row["errors"] == checks["catalog_schema"]["missing_objects"]
            assert row["normalized_sql"] is None
        else:
            assert row["normalized_sql"] and not row["errors"]
            if "X-Semantica-Run-Id" in headers:
                summary = row["plan_summary"]
                assert summary["version"] and summary["expires_at"]
            else:
                assert "plan_summary" not in row and row["request_type"] == "unknown"
        outcomes.append({k: row[k] for k in ("valid", "checks", "errors", "normalized_sql")})
    refused = invoke("execute_query", **ARGS)
    expected_error = (
        "QUERY_CONFIRMATION_REQUIRED" if "X-Semantica-Run-Id" in headers else "CLI_QUERY_NOT_FOUND"
    )
    assert refused["isError"] and expected_error in str(refused), refused
    return tools, evidence, outcomes


def compare_clients(warehouse):
    client, _, factory, _ = warehouse
    _, key, submissions, sample = setup(warehouse)
    approved(client)
    view = release(warehouse)()
    data(client.put(KEY, json=dict(dev_key=key)))
    sa = data(
        client.post(
            ACCOUNTS,
            json=dict(
                project_id=PID, name_suffix="parity", scope="knowledge_and_query", expires_days=30
            ),
        )
    )
    cli = initialize(client, {"Authorization": "Bearer " + sa["client_secret"]}, URL)
    expected = check_sql(client, cli)
    assert not submissions
    web = initialize(client, web_grant(client, factory, view), URL)
    assert check_sql(client, web) == expected
    assert (
        client.get(
            "/api/v1/chat/queries/unknown/workspace?project_id=proj_dw&format=csv",
            headers={**web, "Mcp-Session-Id": cli["Mcp-Session-Id"]},
        ).status_code
        == 403
    )
    assert not submissions
    with factory() as db:
        assert db.scalar(select(Execution)) is None
    results = []
    for headers in (cli, web):
        reply = call(
            client, headers, "sample_table_data", URL, table_fqn=SALES, columns=sample["columns"]
        )
        assert not reply["isError"], reply
        result = reply["structuredContent"]
        assert result.pop("sampled_at")
        assert result["release_id"] == view.release_id and result["batch_id"] == sample["batch_id"]
        assert result["rows"] == [["sample-only-value"]]
        results.append(result)
    assert results[0] == results[1]
    assert len(submissions) == 4 and submissions[:2] == submissions[2:]
    # The session remains pinned, but its live JOIN evidence can lapse.
    now = datetime.now(UTC)
    report(
        client,
        verified_at=(now - timedelta(days=2)).isoformat(),
        expires_at=(now - timedelta(days=1)).isoformat(),
    )
    expired = []
    for headers in (cli, web):
        row = call(client, headers, "validate_sql", URL, **ARGS)["structuredContent"]
        assert (
            not row["valid"]
            and "join:air__ticket_terminal" in str(row["errors"])
            and "质量报告" in str(row["errors"])
        )
        expired.append(row)
    for key in ("valid", "checks", "errors", "normalized_sql"):
        assert expired[0][key] == expired[1][key]
    assert len(submissions) == 4
    return [(row["checks"], row["errors"]) for row in [*expected[2], expired[0]]]


def test_run_grant_and_personal_sa_enforce_the_same_checks(warehouse):
    compare_clients(warehouse)


@store.pytestmark
def test_pg_and_sqlite_return_the_same_sql_diagnostics(warehouse, pg_warehouse, monkeypatch):
    fixture = compare_clients(warehouse)
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    assert compare_clients(pg_warehouse) == fixture


def test_online_clarification_only_uses_registered_turn_choices(warehouse):
    from test_build_sources import prepare_warehouse

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    view = release(warehouse)()
    headers = web_grant(client, factory, view, question="承运人")
    web = initialize(client, headers, URL)

    def ask(query):
        result = call(client, web, url=URL, query=query, zones=["C"], top_k=1)["structuredContent"]
        return [
            dict(
                key=o["column"],
                title="untrusted",
                description="untrusted",
                evidence_ref=o["entity_ref"],
            )
            for o in result["ambiguity_candidates"][0]["candidates"]
        ]

    def pause(options):
        return call(client, web, "request_clarification", URL, question="用户问题", options=options)

    assert pause(ask("承运人如何区分"))["isError"]
    assert not call(client, web, url=URL, query=QUESTION, zones=["B", "C"])["isError"]
    assert call(client, web, "validate_sql", URL, **ARGS)["isError"]
    options = ask("承运人")
    assert pause(options[:1] * 2)["isError"]
    card = pause(options)["structuredContent"]
    assert "untrusted" not in str(card) and "selected_refs" not in str(card)
    assert card["clarification_id"] == headers["X-Semantica-Run-Id"]
    with factory() as db:
        assert db.get(ChatRun, card["clarification_id"]).status == "clarifying"
    assert rpc(client, web, "ping", url=URL).status_code == 401
