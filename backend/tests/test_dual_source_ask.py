"""B discovery is independent of SQL eligibility and C mapping health."""

import json
from dataclasses import replace

import pytest
from native_query_helpers import GMV, OTHER, ambiguous, chat_path
from sqlalchemy import select
from test_build_sources import prepare_warehouse
from test_chat_choices import SALES, ask
from test_chat_runs import BODY, events
from test_chat_sandbox import REQ
from test_chat_sandbox import pod as pod
from test_chat_sessions import data
from test_join_proofs import release
from test_mcp_metadata import task
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import REFUND, _next


def test_damaged_declaration_still_covers_the_table(warehouse):
    prepare_warehouse(warehouse)
    rows = warehouse[1].tables_rows
    next(r for r in rows if r["column_name"] == "refund_ticket_cnt")["column_name"] = "refund_new"
    view = _next(warehouse)
    ref = "metric:air__net_ticket_cnt"
    assert ref in view["quarantine"]
    table = view["evidence"]["dataset:air.sales"]["table_ref"]
    assert table in view.get("coverage_index", {})
    index = view["coverage_index"][table]
    assert index["declared_coverage"] and "dataset:air.sales" in index["dataset_refs"]
    assert "refund_ticket_cnt" in index["mapped_columns"] and ref in index["metric_refs"]
    assert "binding:air__sales_main" in index["binding_refs"]
    assert index["model_refs"] == ["air"]


@pytest.mark.parametrize("violation", [False, True])
def test_unmodeled_no_grain_table_survives_web_turn_without_sql(warehouse, pod, violation):
    client, gateway, *_ = warehouse
    path = chat_path(client)
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_name="flight_events",
            grain=[],
            column_name="event_id",
            column_comment="事件编码",
        )
    ]
    view = _next(warehouse)
    (table,) = [n["payload"]["table_fqn"] for n in view["graph"] if n["zone"] == "B"]
    release(warehouse)
    runtime, cluster = pod
    text = "<sql>SELECT 1</sql>" if violation else "事件编码字段为 event_id"
    cluster.events[2]["assistantMessageEvent"]["delta"] = text
    client.app.state.chat_sandbox.stream = lambda req: runtime.stream(
        replace(req, runner_build=None)
    )
    response = client.post(
        path + "/messages",
        json=dict(BODY, content="查询 flight_events 有哪些字段", dialect="Doris"),
    )
    assert "sql.validated" not in response.text and "SELECT 1" not in response.text
    if violation:
        assert "run.failed" in response.text and "RUN_INTERRUPTED" in response.text
        assert "run.completed" not in response.text
    else:
        answer = "".join(frame.get("delta", "") for frame in events(response))
        assert "run.completed" in response.text and text in answer
        assert "run.failed" not in response.text
    (payload,) = cluster.inputs
    context = payload["evidence"]
    assert context["answer_mode"] == "metadata_discovery"
    assert not context["can_generate_sql"] and "sql_context" not in context
    assert context["b_zone_tables"][0]["table_fqn"] == table
    assert "事件编码" in str(context["metadata_context"]) and "数仓物理元数据" in context["notice"]
    for question in (f"独立物理核查 {table} event_id", "统计 flight_events 明细"):
        assert not ask(client, question)[0].can_generate_sql


def test_live_damage_only_restricts_the_related_metric(warehouse):
    prepare_warehouse(warehouse)
    release(warehouse)
    rows = warehouse[1].tables_rows
    next(r for r in rows if r["column_name"] == "refund_ticket_cnt")["column_name"] = "refund_new"
    _next(warehouse)
    damaged, result, _ = ask(warehouse[0], "统计净出票量", top_k=8)
    assert damaged.execution_notice and "refund_ticket_cnt" in damaged.execution_notice
    assert "B-C 对齐工作台" in damaged.execution_notice
    assert damaged.answer_mode == "explanation_only" and not damaged.can_generate_sql
    assert not result["b_zone_tables"]
    healthy, _, _ = ask(warehouse[0], "统计机票净销售额")
    assert healthy.can_generate_sql and SALES in healthy.selected_refs
    healthy, _, _ = ask(warehouse[0], "统计 air.sales 的机票净销售额")
    assert healthy.can_generate_sql and healthy.selected_refs == [SALES]
    ratio, _, _ = ask(warehouse[0], "统计当期退票张数率")
    assert ratio.selected_refs == ["metric:air__refund_ticket_ratio"]
    assert not ratio.can_generate_sql and "refund_ticket_cnt" in ratio.execution_notice
    dataset, _, _ = ask(warehouse[0], "air.sales 数据集整体状态如何")
    assert (
        dataset.selected_refs == ["dataset:air.sales"]
        and "refund_ticket_cnt" in dataset.execution_notice
    )


def test_mixed_question_keeps_reviewed_metric_and_only_its_metadata(warehouse):
    client = warehouse[0]
    path = chat_path(client)
    prepare_warehouse(warehouse)
    view = release(warehouse)().manifest
    table = view["evidence"]["dataset:air.sales"]["table_ref"]
    seen = []

    def stream(req):
        yield dict(type="ready")
        seen.append((yield dict(type="search")))
        yield dict(type="text", text="已核对口径与来源")
        yield dict(type="completed")

    client.app.state.chat_sandbox.stream = stream
    response = client.post(
        path + "/messages",
        json=dict(BODY, content="机票净销售额的业务口径和来源字段是什么", dialect="Doris"),
    )
    assert "run.completed" in response.text
    (context,) = seen
    assert context["answer_mode"] == "explanation_only" and "sql_context" not in context
    assert [h["entity_ref"] for h in context["semantic_context"]] == [SALES]
    (row,) = context["metadata_context"]["tables"]
    assert row["table_fqn"] == table and row["declared_coverage"]
    assert {c["name"] for c in row["columns"]} == {"net_sales_amt", "day_num"}
    assert "尚未沉淀" not in context["notice"]
    for question in ("查询机票净销售额的来源字段", "机票净销售额的数据来源是什么"):
        decision, _, _ = ask(client, question)
        assert decision.answer_mode == "explanation_only" and not decision.can_generate_sql
        assert decision.metadata_columns == {table: {"net_sales_amt", "day_num"}}


def test_metadata_question_preserves_metric_ambiguity(warehouse):
    client = warehouse[0]
    path = chat_path(client)
    ambiguous(warehouse)
    question = "GMV 的口径和来源字段是什么"
    decision, result, _ = ask(client, question, top_k=1)
    assert len(decision.options) == 2 and not result["b_zone_tables"]
    assert all(not option["can_generate_sql"] for option in decision.options)
    seen = []

    def stream(req):
        yield dict(type="ready")
        seen.append((yield dict(type="search")))
        yield dict(type="text", text="已核对来源字段")
        yield dict(type="completed")

    client.app.state.chat_sandbox.stream = stream
    card = events(
        client.post(path + "/messages", json=dict(BODY, content=question, dialect="Doris"))
    )[-1]
    url = path + "/clarifications/" + card["clarification_id"]
    events(client.post(url + "/resolve", json=dict(expected_revision=0, selected_option_key=GMV)))
    resumed = client.post(url + "/continue", json=dict(expected_revision=1))
    assert "run.completed" in resumed.text and "sql.validated" not in resumed.text
    (context,) = seen
    assert context["answer_mode"] == "explanation_only" and "sql_context" not in context
    assert [h["entity_ref"] for h in context["semantic_context"]] == [GMV]
    (table,) = context["metadata_context"]["tables"]
    assert table["table_fqn"] == "hive.air_dw.eligible_orders"
    assert {c["name"] for c in table["columns"]} == {"paid_cny", "client_os", "day_num"}
    direct = client.post(
        path + "/messages",
        json=dict(
            BODY,
            content="出票成交额的口径和来源字段是什么",
            dialect="Doris",
            client_request_id="direct",
        ),
    )
    assert "run.completed" in direct.text and len(seen) == 2
    assert seen[1]["metadata_context"] == context["metadata_context"]


def test_field_keywords_preserve_explicit_metric_queries(warehouse):
    client = warehouse[0]
    path = chat_path(client)
    prepare_warehouse(warehouse)
    release(warehouse)
    seen = []

    def stream(req):
        yield dict(type="ready")
        seen.append((yield dict(type="search")))
        yield dict(type="text", text="已核对取数依据")
        yield dict(type="completed")

    client.app.state.chat_sandbox.stream = stream
    for i, question in enumerate(
        (
            "按主飞承运人字段统计上月机票净销售额",
            "按 main_carrier 字段统计上月机票净销售额",
            "解释机票净销售额的来源字段并给出上月数值",
            "给出一月机票净销售额及来源字段",
        )
    ):
        response = client.post(
            path + "/messages",
            json=dict(BODY, content=question, dialect="Doris", client_request_id=str(i)),
        )
        assert "run.completed" in response.text
        context = seen[i]
        assert context["answer_mode"] == "semantic_query" and context["can_generate_sql"]
        assert SALES in context["sql_context"]["metrics"]
    for j, question in enumerate(
        (
            "机票净销售额的来源字段的数据类型是什么，不要生成SQL，不要取数",
            "机票净销售额的来源字段的数据类型是什么，不生成SQL，不取数",
            "机票净销售额的来源字段有多少个，不要取数",
            "机票净销售额的来源字段有多少个，不取数",
            "机票净销售额的来源字段总共有多少个",
            "查一下机票净销售额的来源字段",
            "查一下机票净销售额的来源字段总共有多少个",
            "看下机票净销售额的来源字段总共有多少个",
            "机票净销售额的来源字段有多少个，不需取数",
        )
    ):
        response = client.post(
            path + "/messages",
            json=dict(BODY, content=question, dialect="Doris", client_request_id=f"meta-{j}"),
        )
        assert "run.completed" in response.text
        context = seen[-1]
        assert context["answer_mode"] == "explanation_only" and "sql_context" not in context


def test_damaged_gmv_preserves_healthy_peer(warehouse):
    from types import SimpleNamespace

    from sqlalchemy.orm import Session

    from semantica_agent.modules.mcp import evidence
    from semantica_agent.modules.mcp.clarifications import _options, remember
    from semantica_agent.modules.projects.models import Project

    ambiguous(warehouse)
    rows = warehouse[1].tables_rows
    rows[:] = [
        r for r in rows if (r["table_name"], r["column_name"]) != ("eligible_orders", "paid_cny")
    ]
    _next(warehouse)
    decision, result, _ = ask(warehouse[0], "GMV 的口径和来源字段是什么")
    options = {o["key"]: o for o in decision.options}
    assert set(options) == {GMV, OTHER}
    assert "paid_cny" in options[GMV]["description"] and "隔离" not in options[OTHER]["description"]
    assert not decision.mapping_unavailable and not result["b_zone_tables"]
    query, _, _ = ask(warehouse[0], "统计一月 GMV")
    assert {o["key"]: o["can_generate_sql"] for o in query.options} == {GMV: False, OTHER: True}
    # CLI clarification remember -> _options accepts both healthy and damaged server-issued options
    state = warehouse[0].app.state
    with Session(state.engine) as db:
        project = db.get(Project, "proj_dw")
        ctx = SimpleNamespace(
            project_id="proj_dw",
            user_id=project.created_by,
            release_id=None,
            backend=None,
            evidence={},
            sa_id="test-cli",
            decision=None,
            active_clarification=None,
        )
    search_res, _ = evidence.search(
        state, SimpleNamespace(project_type="warehouse"), ctx, dict(query="统计一月 GMV", top_k=1)
    )
    remember(state, ctx, search_res, "warehouse", "统计一月 GMV")
    submitted = [
        {k: o[k] for k in ("key", "title", "description", "evidence_ref")}
        for o in ctx.decision["options"]
    ]
    accepted = _options(state, ctx, submitted)
    assert {o["key"]: o["can_generate_sql"] for o in accepted} == {GMV: False, OTHER: True}


@pytest.mark.parametrize("damage", ["table", "type"])
def test_physical_damage_preserves_approved_definition(warehouse, damage):
    client = warehouse[0]
    path = chat_path(client)
    prepare_warehouse(warehouse)
    rows = warehouse[1].tables_rows
    column = next(r for r in rows if r["column_name"] == "refund_ticket_cnt")
    if damage == "table":
        from test_zone_b_publication import BASE, CONFIG

        config = warehouse[0].put(
            BASE + "/config",
            json=dict(CONFIG, max_deletions=1, max_table_drop_ratio=1, max_column_drop_ratio=1),
        )
        assert config.is_success
        rows[:] = [r for r in rows if r["table_id"] != column["table_id"]]
    else:
        column["data_type"] = "STRING"
    view = _next(warehouse)
    release(warehouse)
    decision, result, _ = ask(warehouse[0], "当期退票张数的口径是什么")
    assert not decision.reason and decision.selected_refs == [REFUND], view["quarantine"][REFUND]
    assert decision.answer_mode == "explanation_only" and decision.mapping_unavailable
    assert "物理映射已隔离" in decision.execution_notice
    assert (
        result["c_zone_hits"][0]["description"]
        == view["evidence"][REFUND]["payload"]["description"]
    )

    def unsolicited_sql(req):
        yield dict(type="ready")
        yield dict(type="search")
        yield dict(type="sql", sql="SELECT 1")

    client.app.state.chat_sandbox.stream = unsolicited_sql if damage == "table" else _answer
    response = client.post(
        path + "/messages",
        json=dict(BODY, content="当期退票张数的口径是什么", dialect="Doris"),
    )
    assert "event: run.completed" in response.text and "sql.validated" not in response.text
    assert "SELECT 1" not in response.text
    (run,) = data(client.get(path))["runs"]
    for payload in (events(response)[-1], run):
        assert payload["answer_mode"] == "explanation_only"
        assert payload["mapping_unavailable"] is True
        assert payload["execution_restricted"] is True
        assert "物理映射已隔离" in payload["execution_notice"]


@pytest.mark.parametrize("code", ["business_conflict", "missing_exception"])
def test_governance_conflict_cannot_pass_mapping_refusal_eval(warehouse, monkeypatch, code):
    from test_eval_rejection import evaluate

    from semantica_agent.modules.builds.impacts import LABELS
    from semantica_agent.modules.builds.models import Build, RuntimeDisable

    client, _, factory, _ = warehouse
    chat_path(client)
    prepare_warehouse(warehouse)
    view = release(warehouse)()
    with factory.begin() as db:
        job = db.scalar(select(Build.job_id).where(Build.release_id == view.release_id))
        db.add(
            RuntimeDisable(
                project_id="proj_dw",
                ref=SALES,
                reasons=json.dumps([LABELS[code]]),
                source_job_id=job,
            )
        )
    question = "机票净销售额的业务口径是什么"
    item = evaluate(
        (client, factory),
        monkeypatch,
        view,
        question,
        "EVAL_MAPPING_UNAVAILABLE",
        dict(type="text", text="仅解释获准定义"),
    )
    assert item["error_code"] == "EVAL_EXPECTED_REJECTION_MISSING" and not item["answer_ok"]
    decision, _, _ = ask(client, question)
    assert not decision.mapping_unavailable and LABELS[code] in decision.execution_notice


def test_governance_blocks_explanation_even_with_physical_damage(warehouse):
    from semantica_agent.modules.builds.impacts import LABELS
    from semantica_agent.modules.chat.choices import _quarantine

    prepare_warehouse(warehouse)
    rows = warehouse[1].tables_rows
    next(r for r in rows if r["column_name"] == "refund_ticket_cnt")["column_name"] = "refund_new"
    view = _next(warehouse)
    ref = "metric:air__net_ticket_cnt"
    reasons = view["quarantine"][ref]
    damaged = _quarantine(dict(c_zone_hits=[]), view, "统计净出票量")
    assert not damaged.reason and "refund_ticket_cnt" in damaged.execution_notice
    for code in ("source_withdrawn", "evidence_damaged", "deprecated"):
        view["quarantine"][ref] = [*reasons, LABELS[code]]
        result = dict(c_zone_hits=[dict(entity_ref=ref, description="不可公开的定义")])
        decision = _quarantine(result, view, "统计净出票量")
        assert decision.reason and not decision.execution_notice and not decision.can_generate_sql
        assert not result["c_zone_hits"]


def _lineage_view(warehouse, upstream="tmp_raw"):
    gateway = warehouse[1]
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_id=i,
            table_name=name,
            column_name="amount",
            data_type="INT",
        )
        for i, name in enumerate([upstream, "orders", "summary"], 1)
    ]
    gateway.tasks_rows = [task(21, upstream, "orders", True), task(22, "orders", "summary")]
    return _next(warehouse)


def _answer(req):
    yield dict(type="ready")
    yield dict(type="search")
    yield dict(type="text", text="已核对来源。")
    yield dict(type="completed")


def test_metadata_sse_and_history_only_expose_authorized_lineage(warehouse):
    client, _, factory, _ = warehouse
    path = chat_path(client)
    view = _lineage_view(warehouse, upstream="transactions")
    published = release(warehouse)()
    client.app.state.chat_sandbox.stream = _answer
    response = client.post(
        path + "/messages", json=dict(BODY, content="orders 上下游血缘", dialect="Doris")
    )
    completed = events(response)[-1]
    assert "event: run.completed" in response.text and "sql.validated" not in response.text
    history = client.get(path)
    (run,) = data(history)["runs"]
    for raw in (response.text, history.text):
        assert "INSERT OVERWRITE" not in raw and "do-not-display" not in raw
    orders = "hive.air_dw.orders"
    upstream = "hive.air_dw.transactions"
    downstream = "hive.air_dw.summary"
    for payload in (completed, run):
        assert payload["answer_mode"] == "metadata_discovery"
        context = payload["metadata_context"]
        assert context["batch_id"] == view["b_version"]
        (table,) = context["tables"]
        assert table["table_fqn"] == orders and table["columns"][0]["name"] == "amount"
        assert all(isinstance(col, str) for col in table["partition_columns"])
        assert {(e["source_table_fqn"], e["target_table_fqn"]) for e in table["lineage"]} == {
            (upstream, orders),
            (orders, downstream),
        }

    from test_zone_b_publication import BASE, CONFIG

    from semantica_agent.modules.builds.models import Build, RuntimeDisable

    def block(name):
        with factory.begin() as db:
            job = db.scalar(select(Build.job_id).where(Build.release_id == published.release_id))
            db.add(
                RuntimeDisable(
                    project_id="proj_dw",
                    ref=f"table:{name}",
                    reasons=json.dumps(["项目来源已撤回"]),
                    source_job_id=job,
                )
            )

    def replay():
        (current,) = data(client.get(path))["runs"]
        url = f"{path}/runs/{run['run_id']}/events?after={completed['seq'] - 1}"
        (tail,) = events(client.get(url))
        assert tail == current["events"][-1]["data"]
        assert current.get("metadata_context") == tail.get("metadata_context")
        return tail

    block(downstream)
    (visible,) = replay()["metadata_context"]["tables"]
    (edge,) = visible["lineage"]
    assert edge["source_table_fqn"] == upstream and edge["target_table_fqn"] == orders
    block(upstream)
    (visible,) = replay()["metadata_context"]["tables"]
    assert visible["lineage"] == []
    block(orders)
    assert replay()["metadata_context"]["tables"] == []
    assert orders not in client.get(path).text
    narrower = dict(CONFIG, catalog_whitelist=["hive.hotel_dw"], confirm_scope_change=True)
    assert client.put(BASE + "/config", json=narrower).is_success
    assert "metadata_context" not in replay()


def test_lineage_only_endpoint_is_not_a_table_or_sql_grant(warehouse, monkeypatch):
    from semantica_agent.modules.chat.grounding import metadata_context

    client, _, factory, _ = warehouse
    view = _lineage_view(warehouse)
    cards = [c for c in view["chunks"] if c["zone"] == "B"]
    assert not any(c["table_ref"].endswith("tmp_raw") for c in cards)
    assert any(
        "上游 hive.air_dw.tmp_raw" in c["text"] and "下游 hive.air_dw.summary" in c["text"]
        for c in cards
    )
    assert "INSERT OVERWRITE" not in str(cards) and "do-not-display" not in str(cards)
    read = release(warehouse)
    decision, result, _ = ask(client, "orders 上下游血缘", top_k=8)
    assert decision.answer_mode == "metadata_discovery"
    with factory() as db:
        context = metadata_context(
            db, read().manifest, result["b_zone_tables"], "orders 上下游血缘"
        )
        for question, expected in [
            ("orders 上游", "tmp_raw"),
            ("orders 下游", "summary"),
            ("只查 orders 上游，不查下游", "tmp_raw"),
            ("查 orders 血缘，不查下游", "tmp_raw"),
        ]:
            (directional,) = metadata_context(
                db, read().manifest, result["b_zone_tables"], question
            )["tables"]
            assert len(directional["lineage"]) == 1 and expected in str(directional["lineage"])
        monkeypatch.setattr(
            "semantica_agent.modules.warehouse.published_lineage.trace",
            lambda *_: pytest.fail("普通字段解释不应请求血缘"),
        )
        for suffix in (
            "",
            "，不查血缘",
            "，不要血缘",
            "，不含血缘",
            "，无需血缘",
            "，不看血缘",
            "，不用看血缘",
            "，血缘不用查",
            "，不查数据来源",
            "，不查上游血缘",
            "，不看上下游血缘",
            "，不看上下游的血缘",
            "，不查下游的血缘",
            "，不用看表的血缘",
            "，查血缘，不查上游也不查下游",
        ):
            plain = metadata_context(
                db, read().manifest, result["b_zone_tables"], "只看 orders 表结构和字段" + suffix
            )
            assert "tmp_raw" not in str(plain) and plain["tables"][0]["lineage"] is None
    (table,) = context["tables"]
    assert context["batch_id"] == view["b_version"]
    assert len(table["lineage"]) == 2 and "tmp_raw" in str(table["lineage"])
    assert "INSERT OVERWRITE" not in str(context) and "do-not-display" not in str(context)


def test_short_names_return_all_candidates_and_full_name_wins(warehouse):
    client, gateway, *_ = warehouse
    for row in gateway.tables_rows:
        row.update(table_name="orders", column_name="order_code", data_type="STRING")
    _next(warehouse)
    release(warehouse)
    decision, result, _ = ask(client, "orders 表结构", top_k=8)
    assert "短表名" in decision.execution_notice
    assert {h["table_fqn"] for h in result["b_zone_tables"]} == {
        "hive.air_dw.orders",
        "hive.hotel_dw.orders",
    }
    for query in ("hive.hotel_dw.orders有哪些字段", "order_code 是什么意思"):
        decision, result, _ = ask(client, query, top_k=1)
        assert decision.answer_mode == "metadata_discovery"
        if "hotel_dw" in query:
            assert result["b_zone_tables"][0]["table_fqn"] == "hive.hotel_dw.orders"


@pytest.mark.parametrize(
    "grant",
    [
        {},
        {"can_generate_sql": True},
        {"sql_context": {"datasets": {}}},
        {"can_generate_sql": False, "sql_context": {"datasets": {}}},
    ],
)
def test_table_evidence_cannot_authorize_sandbox_sql(pod, grant):
    runtime, cluster = pod
    cluster.events[1:-1] = [
        dict(
            type="message_update",
            assistantMessageEvent=dict(type="text_delta", delta="<sql>SELECT 1</sql>"),
        )
    ]
    stream = runtime.stream(REQ)
    next(stream)
    next(stream)
    with pytest.raises(RuntimeError):
        stream.send(dict(grant, b_zone_tables=[dict(table_fqn="a.b.c")]))


def test_runtime_table_deletion_and_partition_missing_preserve_explanation():
    from semantica_agent.modules.chat.choices import _isolation_causes

    deleted_table_view = {
        "evidence": {
            "metric:m": {"sources": ["dataset:d"], "table_ref": None, "column": None},
            "dataset:d": {"sources": ["table:hive.dw.t"], "table_ref": "hive.dw.t", "column": None},
            "table:hive.dw.t": {"sources": [], "table_ref": "hive.dw.t", "column": None},
        },
        "quarantine": {
            "metric:m": ["B 区待重验 · hive.dw.t · 删除表，原引用悬空"],
            "table:hive.dw.t": ["删除表，原引用悬空"],
        },
    }
    damage, other = _isolation_causes(deleted_table_view, "metric:m")
    assert damage and not other

    partition_missing_view = {
        "evidence": {
            "metric:m": {"sources": ["dataset:d"], "table_ref": None, "column": None},
            "dataset:d": {"sources": [], "table_ref": "hive.dw.t", "column": None},
        },
        "quarantine": {
            "dataset:d": [
                "B1 分区或候选粒度键已变更",
                "数据集缺少经证明的物理粒度",
                "B 区待重验 · hive.dw.t · 粒度变化",
            ],
            "metric:m": ["dataset:d 未通过校验"],
        },
    }
    damage2, other2 = _isolation_causes(partition_missing_view, "metric:m")
    assert damage2 and not other2
