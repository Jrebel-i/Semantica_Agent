"""Regression tests for BC5 chat reliability fixes (B1-B4, P2-11, Wave A N1)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from test_chat_choices import MAIN, PLATING
from test_chat_choices_regressions import TABLE, decide
from test_chat_choices_regressions import snapshot as snapshot
from test_chat_sessions import API, KB, data
from test_chat_sessions import chat as chat
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.chat.choices import assess
from semantica_agent.modules.chat.models import ChatEvent, ChatRun
from semantica_agent.modules.mcp import evidence


def _seed_runs(engine, *, session_id: str, project_id: str, user_id: str, runs_spec):
    base = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    with create_session_factory(engine).begin() as db:
        for idx, (run_id, visible_events, extra_uncommitted, is_eval, status) in enumerate(
            runs_spec
        ):
            created = base + timedelta(minutes=idx)
            db.add(
                ChatRun(
                    run_id=run_id,
                    session_id=session_id,
                    login_session_id="login_sess",
                    active_slot=None,
                    message_id=f"msg_{run_id}",
                    client_request_id=f"req_{run_id}",
                    fingerprint=f"fp_{run_id}",
                    content=f"question {idx}",
                    user_id=user_id,
                    project_id=project_id,
                    release_id="rel_1",
                    backend="native",
                    agent_runner="pi",
                    model_id="deepseek-v4.1-flash",
                    thinking_level=None,
                    dialect=None,
                    mcp_hash="m" * 64,
                    model_hash="h" * 64,
                    search_done=True,
                    status=status,
                    seq=visible_events,
                    is_evaluation=is_eval,
                    created_at=created,
                    expires_at=created + timedelta(minutes=15),
                )
            )
            db.flush()
            for seq in range(1, visible_events + extra_uncommitted + 1):
                event_name = (
                    "run.completed"
                    if status == "completed" and seq == visible_events
                    else "message.delta"
                )
                db.add(
                    ChatEvent(
                        run_id=run_id,
                        seq=seq,
                        event=event_name,
                        payload={
                            "session_id": session_id,
                            "run_id": run_id,
                            "message_id": f"msg_{run_id}",
                            "seq": seq,
                            "delta": f"chunk-{seq}",
                        },
                    )
                )


def test_get_chat_session_bounds_whole_runs_and_events_in_chronological_order(chat):
    client, _ = chat
    session = data(client.post(API, json=KB))
    sid = session["session_id"]
    engine = client.app.state.engine

    with engine.begin() as conn:
        user_id = conn.exec_driver_sql(
            "SELECT owner_user_id FROM chat_sessions WHERE session_id = ?", (sid,)
        ).scalar_one()

    _seed_runs(
        engine,
        session_id=sid,
        project_id=KB["project_id"],
        user_id=user_id,
        runs_spec=[
            ("run_0", 3, 1, False, "completed"),
            ("run_1", 3, 0, False, "completed"),
            ("run_2", 3, 0, False, "completed"),
            ("run_3", 3, 0, False, "completed"),
            ("run_4", 3, 0, False, "completed"),
            ("run_eval", 2, 0, True, "completed"),
        ],
    )

    executed_sql = []

    def capture_sql(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement)

    event.listen(engine, "before_cursor_execute", capture_sql)
    try:
        full_resp = client.get(f"{API}/{sid}")
        assert full_resp.status_code == 200
        assert full_resp.headers["x-chat-runs-truncated"] == "false"
        assert full_resp.headers["x-chat-events-truncated"] == "false"
        full_runs = full_resp.json()["data"]["runs"]
        assert [r["run_id"] for r in full_runs] == ["run_0", "run_1", "run_2", "run_3", "run_4"]
        assert all([e["data"]["seq"] for e in r["events"]] == [1, 2, 3] for r in full_runs)

        # Verify SQL-level LIMIT on both chat_runs and chat_events history queries,
        # and verify chat_events query uses pinned bounds without joining live chat_runs.
        run_queries = [
            s
            for s in executed_sql
            if "FROM chat_runs" in s and "FROM chat_events" not in s and "active_slot" not in s
        ]
        event_queries = [s for s in executed_sql if "FROM chat_events" in s]
        assert run_queries and all("LIMIT" in s.upper() for s in run_queries)
        assert event_queries and all(
            "LIMIT" in s.upper() and "JOIN chat_runs" not in s for s in event_queries
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture_sql)

    run_capped = client.get(f"{API}/{sid}", params={"run_limit": 2})
    assert run_capped.status_code == 200
    assert run_capped.headers["x-chat-runs-truncated"] == "true"
    assert run_capped.headers["x-chat-events-truncated"] == "false"
    assert [r["run_id"] for r in run_capped.json()["data"]["runs"]] == ["run_3", "run_4"]

    # Budget=7 fits run_4 (3) + run_3 (3) = 6, stops before run_2 (6+3>7); never returns half-runs.
    event_capped = client.get(f"{API}/{sid}", params={"run_limit": 5, "event_limit": 7})
    assert event_capped.status_code == 200
    assert event_capped.headers["x-chat-runs-truncated"] == "true"
    assert event_capped.headers["x-chat-events-truncated"] == "true"
    capped_runs = event_capped.json()["data"]["runs"]
    assert [r["run_id"] for r in capped_runs] == ["run_3", "run_4"]
    assert all([e["data"]["seq"] for e in r["events"]] == [1, 2, 3] for r in capped_runs)
    assert all(r["events"][-1]["event"] == "run.completed" for r in capped_runs)

    # Validation bounds
    assert client.get(f"{API}/{sid}", params={"run_limit": 0}).status_code == 422
    assert client.get(f"{API}/{sid}", params={"run_limit": 201}).status_code == 422
    assert client.get(f"{API}/{sid}", params={"event_limit": 0}).status_code == 422
    assert client.get(f"{API}/{sid}", params={"event_limit": 2001}).status_code == 422


def test_get_chat_session_caps_pathological_event_session_with_defaults(chat):
    client, _ = chat
    engine = client.app.state.engine

    # Multi-run pathological session (600 events across 3 runs): keeps newest complete runs <= 500.
    s1 = data(client.post(API, json=KB))["session_id"]
    with engine.begin() as conn:
        user_id = conn.exec_driver_sql(
            "SELECT owner_user_id FROM chat_sessions WHERE session_id = ?", (s1,)
        ).scalar_one()

    _seed_runs(
        engine,
        session_id=s1,
        project_id=KB["project_id"],
        user_id=user_id,
        runs_spec=[
            ("r_old", 200, 0, False, "completed"),
            ("r_mid", 200, 0, False, "completed"),
            ("r_new", 200, 0, False, "completed"),
        ],
    )
    resp = client.get(f"{API}/{s1}")
    assert resp.status_code == 200
    assert resp.headers["x-chat-runs-truncated"] == "true"
    assert resp.headers["x-chat-events-truncated"] == "true"
    runs = resp.json()["data"]["runs"]
    assert [r["run_id"] for r in runs] == ["r_mid", "r_new"]
    assert all([e["data"]["seq"] for e in r["events"]] == list(range(1, 201)) for r in runs)

    # Single run exceeding default event_limit (501 > 500): recovers that 1 newest run completely.
    s2 = data(client.post(API, json=KB))["session_id"]
    _seed_runs(
        engine,
        session_id=s2,
        project_id=KB["project_id"],
        user_id=user_id,
        runs_spec=[
            ("r_older", 10, 0, False, "completed"),
            ("r_active_501", 501, 0, False, "running"),
        ],
    )
    active_resp = client.get(f"{API}/{s2}")
    assert active_resp.status_code == 200
    assert active_resp.headers["x-chat-runs-truncated"] == "true"
    assert active_resp.headers["x-chat-events-truncated"] == "true"
    active_runs = active_resp.json()["data"]["runs"]
    assert [r["run_id"] for r in active_runs] == ["r_active_501"]
    assert active_runs[0]["status"] == "running"
    assert [e["data"]["seq"] for e in active_runs[0]["events"]] == list(range(1, 502))

    # Alone 501-frame running run with no earlier runs: recovers with no truncation flags.
    s3 = data(client.post(API, json=KB))["session_id"]
    _seed_runs(
        engine,
        session_id=s3,
        project_id=KB["project_id"],
        user_id=user_id,
        runs_spec=[("r_solo_501", 501, 0, False, "running")],
    )
    solo_resp = client.get(f"{API}/{s3}")
    assert solo_resp.status_code == 200
    assert solo_resp.headers["x-chat-runs-truncated"] == "false"
    assert solo_resp.headers["x-chat-events-truncated"] == "false"
    solo_runs = solo_resp.json()["data"]["runs"]
    assert len(solo_runs) == 1 and len(solo_runs[0]["events"]) == 501

    # Single run exceeding MAX_SINGLE_RUN_EVENTS (2001 > 2000): refuses with 409.
    s4 = data(client.post(API, json=KB))["session_id"]
    _seed_runs(
        engine,
        session_id=s4,
        project_id=KB["project_id"],
        user_id=user_id,
        runs_spec=[("r_too_big", 2001, 0, False, "running")],
    )
    too_big_resp = client.get(f"{API}/{s4}")
    assert too_big_resp.status_code == 409
    assert too_big_resp.json()["code"] == "CHAT_HISTORY_TOO_LARGE"


@pytest.mark.parametrize(
    ("status", "visible_events", "tail_event"),
    [
        ("completed", 0, None),
        ("completed", 2, "message.delta"),
        ("failed", 2, "run.completed"),
        ("cancelled", 2, "run.completed"),
    ],
)
def test_terminal_runs_require_consistent_tail_event(chat, status, visible_events, tail_event):
    client, _ = chat
    sid = data(client.post(API, json=KB))["session_id"]
    engine = client.app.state.engine

    with engine.begin() as conn:
        user_id = conn.exec_driver_sql(
            "SELECT owner_user_id FROM chat_sessions WHERE session_id = ?", (sid,)
        ).scalar_one()

    _seed_runs(
        engine,
        session_id=sid,
        project_id=KB["project_id"],
        user_id=user_id,
        runs_spec=[("run_bad_tail", visible_events, 0, False, "running")],
    )
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE chat_runs SET status = ? WHERE run_id = 'run_bad_tail'", (status,)
        )
        if tail_event is not None:
            conn.exec_driver_sql(
                "UPDATE chat_events SET event = ? WHERE run_id = 'run_bad_tail' AND seq = ?",
                (tail_event, visible_events),
            )

    resp = client.get(f"{API}/{sid}")
    assert resp.status_code == 409
    assert resp.json()["code"] == "CHAT_HISTORY_INCOMPLETE"


def test_get_chat_session_pins_captured_seq_across_concurrent_commit(chat):
    client, _ = chat
    sid = data(client.post(API, json=KB))["session_id"]
    engine = client.app.state.engine

    with engine.begin() as conn:
        user_id = conn.exec_driver_sql(
            "SELECT owner_user_id FROM chat_sessions WHERE session_id = ?", (sid,)
        ).scalar_one()

    _seed_runs(
        engine,
        session_id=sid,
        project_id=KB["project_id"],
        user_id=user_id,
        runs_spec=[("run_live", 2, 0, False, "running")],
    )

    from semantica_agent.modules.chat import journal

    class _ResultProxy:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    injected = False
    with create_session_factory(engine)() as db:
        orig_execute = db.execute

        def execute_with_concurrent_commit(stmt, *args, **kwargs):
            nonlocal injected
            res = orig_execute(stmt, *args, **kwargs)
            sql_text = str(stmt)
            if (
                not injected
                and "FROM chat_runs" in sql_text
                and "FROM chat_events" not in sql_text
                and "active_slot" not in sql_text
            ):
                injected = True
                rows = res.all()
                db.commit()
                with engine.begin() as writer:
                    writer.exec_driver_sql(
                        "UPDATE chat_runs SET seq = 3, status = 'completed' "
                        "WHERE run_id = 'run_live'"
                    )
                    writer.exec_driver_sql(
                        "INSERT INTO chat_events (run_id, seq, event, payload) VALUES (?, ?, ?, ?)",
                        (
                            "run_live",
                            3,
                            "run.completed",
                            '{"session_id": "'
                            + sid
                            + '", "run_id": "run_live", "message_id": "msg_run_live", "seq": 3}',
                        ),
                    )
                return _ResultProxy(rows)
            return res

        db.execute = execute_with_concurrent_commit
        runs, _, _ = journal.history_bounded(db, sid, settings=client.app.state.settings)
        db.commit()

    assert injected
    assert len(runs) == 1
    assert runs[0].status == "running"
    assert [e.data["seq"] for e in runs[0].events] == [1, 2]


def test_disputed_metrics_reject_unbound_grouping_and_clear_b_zone_tables(snapshot):
    current, nodes = snapshot
    ambig_metrics = ("metric:air__raw_issue_ticket_cnt", "metric:air__refund_ticket_cnt")
    for ref in ambig_metrics:
        for row in (nodes[ref], current.manifest["evidence"][ref]):
            ai_ctx = dict(row["payload"].get("ai_context") or {})
            ai_ctx["synonyms"] = [*ai_ctx.get("synonyms", []), "业务张数", "机票净销售额"]
            row["payload"]["ai_context"] = ai_ctx

    for question in (
        "按旅客星座分析业务张数",
        "按航线类型、旅客星座分析业务张数",
        "按旅客星座分析机票净销售额",
        "按，，分析业务张数",
    ):
        ctx = SimpleNamespace(
            project_id=current.project_id,
            release_id=None,
            evidence={},
            _choice_search=(current, "ABC", question),
        )
        groups = evidence.ambiguities(question, nodes, current.manifest["evidence"], True)
        result = dict(
            a_zone_chunks=[{}],
            b_zone_tables=[
                dict(
                    table_fqn="other.hit.table",
                    layer="dws",
                    grain="",
                    partition_columns=[],
                    score=1.0,
                )
            ],
            c_zone_hits=[],
            ambiguity_candidates=groups,
        )
        decision = assess(None, ctx, result, "warehouse", question)
        assert not decision.can_generate_sql
        assert decision.reason == "缺少可验证的分组维度。"
        assert decision.options == []
        assert result["b_zone_tables"] == []

    both_valid, tables = decide(snapshot, "按航线类型分析业务张数", with_ambiguities=True)
    assert not both_valid.can_generate_sql
    assert not both_valid.reason
    assert len(both_valid.options) == 2
    assert all(opt["can_generate_sql"] for opt in both_valid.options)
    assert {frozenset(opt["selected_refs"]) for opt in both_valid.options} == {
        frozenset({MAIN, ambig_metrics[0]}),
        frozenset({MAIN, ambig_metrics[1]}),
    }
    assert [t["table_fqn"] for t in tables] == [TABLE]


def test_disputed_metrics_resolve_concept_and_physical_tables_per_candidate(snapshot):
    current, nodes = snapshot
    ambig_metrics = ("metric:air__raw_issue_ticket_cnt", "metric:air__refund_ticket_cnt")
    for ref in ambig_metrics:
        for row in (nodes[ref], current.manifest["evidence"][ref]):
            ai_ctx = dict(row["payload"].get("ai_context") or {})
            ai_ctx["synonyms"] = [*ai_ctx.get("synonyms", []), "业务张数"]
            row["payload"]["ai_context"] = ai_ctx

    # Create a distinct physical table + dataset for the second competing metric to verify
    # partial bindability strips both pre-populated irrelevant and unsupported candidate tables.
    second_table_fqn = "hive.air_dw.dws_air_refund_1d"
    second_ds_name = "air.refund"
    second_ds_ref = "dataset:" + second_ds_name
    second_table_node = {
        **nodes["table:" + TABLE],
        "id": "table:" + second_table_fqn,
        "name": second_table_fqn,
        "payload": {
            **nodes["table:" + TABLE]["payload"],
            "table_fqn": second_table_fqn,
        },
    }
    second_ds_node = {
        **nodes["dataset:air.sales"],
        "id": second_ds_ref,
        "name": second_ds_name,
        "table_ref": second_table_fqn,
        "payload": {
            **nodes["dataset:air.sales"]["payload"],
            "name": second_ds_name,
            "table_fqn": second_table_fqn,
        },
    }
    orig_field_ref = next(s for s in nodes[ambig_metrics[1]]["sources"] if s.startswith("field:"))
    second_field_name = orig_field_ref.split(".")[-1]
    second_field_ref = f"field:{second_ds_name}.{second_field_name}"
    second_field_node = {
        **nodes[orig_field_ref],
        "id": second_field_ref,
        "table_ref": second_table_fqn,
        "sources": [second_ds_ref],
        "payload": {
            **nodes[orig_field_ref]["payload"],
            "dataset": second_ds_name,
        },
    }
    current.manifest["graph"].append(second_table_node)
    nodes[second_table_node["id"]] = second_table_node
    for graph_node, ev_item in (
        (
            second_ds_node,
            {
                **current.manifest["evidence"]["dataset:air.sales"],
                "id": second_ds_ref,
                "name": second_ds_name,
                "table_ref": second_table_fqn,
                "payload": second_ds_node["payload"],
            },
        ),
        (
            second_field_node,
            {
                **current.manifest["evidence"][orig_field_ref],
                "id": second_field_ref,
                "table_ref": second_table_fqn,
                "sources": [second_ds_ref],
                "payload": second_field_node["payload"],
            },
        ),
    ):
        current.manifest["graph"].append(graph_node)
        current.manifest["evidence"][graph_node["id"]] = ev_item
        nodes[graph_node["id"]] = graph_node

    concept = nodes[MAIN]["payload"]["concept_ref"]
    for row in (nodes[ambig_metrics[1]], current.manifest["evidence"][ambig_metrics[1]]):
        row["table_ref"] = second_table_fqn
        row["sources"] = [second_ds_ref, second_field_ref]
        row["payload"]["dataset"] = second_ds_name
        row["payload"]["supported_dimensions"] = [
            c for c in row["payload"].get("supported_dimensions", []) if c != concept
        ]
        row["payload"]["unsupported_dimensions"] = [concept]

    # Verify both concept-name grouping ("按主飞承运人...") and column/comment grouping.
    for question in ("按主飞承运人分析业务张数", "按航线类型分析业务张数"):
        ctx = SimpleNamespace(
            project_id=current.project_id,
            release_id=None,
            evidence={},
            _choice_search=(current, "ABC", question),
        )
        groups = evidence.ambiguities(question, nodes, current.manifest["evidence"], True)
        result = dict(
            a_zone_chunks=[{}],
            b_zone_tables=[
                dict(
                    table_fqn="other.hit.table",
                    layer="dws",
                    grain="",
                    partition_columns=[],
                    score=1.0,
                ),
                dict(
                    table_fqn=second_table_fqn,
                    layer="dws",
                    grain="",
                    partition_columns=[],
                    score=1.0,
                ),
            ],
            c_zone_hits=[],
            ambiguity_candidates=groups,
        )
        decision = assess(None, ctx, result, "warehouse", question)
        assert not decision.can_generate_sql
        assert not decision.reason
        by_key = {opt["key"]: opt for opt in decision.options}
        assert len(by_key) == 2
        assert by_key[ambig_metrics[0]]["can_generate_sql"] is True
        assert set(by_key[ambig_metrics[0]]["selected_refs"]) == {MAIN, ambig_metrics[0]}
        assert by_key[ambig_metrics[1]]["can_generate_sql"] is False
        assert by_key[ambig_metrics[1]]["selected_refs"] == []
        # Only the executable candidate's physical table survives.
        assert [t["table_fqn"] for t in result["b_zone_tables"]] == [TABLE]


def test_mixed_metric_and_concept_ambiguity_candidates_resolve_independently(snapshot):
    current, nodes = snapshot
    ambig_metrics = ("metric:air__raw_issue_ticket_cnt", "metric:air__refund_ticket_cnt")
    concept_ref = "concept:air__plating_carrier"
    for row in (nodes[concept_ref],):
        ai_ctx = dict(row["payload"].get("ai_context") or {})
        ai_ctx["synonyms"] = [*ai_ctx.get("synonyms", []), "业务指标"]
        row["payload"]["ai_context"] = ai_ctx
    for ref in ambig_metrics:
        for row in (nodes[ref], current.manifest["evidence"][ref]):
            ai_ctx = dict(row["payload"].get("ai_context") or {})
            ai_ctx["synonyms"] = [*ai_ctx.get("synonyms", []), "业务指标"]
            row["payload"]["ai_context"] = ai_ctx

    mixed_candidates = [
        {
            "entity_ref": ambig_metrics[0],
            "entity_kind": "metric",
            "display_name": nodes[ambig_metrics[0]]["payload"]["display_name"],
        },
        {
            "entity_ref": ambig_metrics[1],
            "entity_kind": "metric",
            "display_name": nodes[ambig_metrics[1]]["payload"]["display_name"],
        },
        {
            "entity_ref": concept_ref,
            "entity_kind": "concept",
            "display_name": nodes[concept_ref]["payload"]["display_name"],
            "column": "plating_carrier",
        },
    ]

    def run_mixed(candidates, question="业务指标"):
        ctx = SimpleNamespace(
            project_id=current.project_id,
            release_id=None,
            evidence={},
            _choice_search=(current, "ABC", question),
        )
        result = dict(
            a_zone_chunks=[{}],
            b_zone_tables=[
                dict(
                    table_fqn="old.hit.table",
                    layer="dws",
                    grain="",
                    partition_columns=[],
                    score=1.0,
                )
            ],
            c_zone_hits=[],
            ambiguity_candidates=[{"term": "业务指标", "candidates": candidates}],
        )
        return assess(None, ctx, result, "warehouse", question), result["b_zone_tables"]

    # 1) Mixed candidates (2 metrics + 1 metric-less concept): metrics stay executable,
    # while metric-less concept option stays non-executable (matching grounding.py contract).
    decision, tables = run_mixed(mixed_candidates)
    assert not decision.reason and not decision.can_generate_sql
    by_key = {o["key"]: o for o in decision.options}
    assert len(by_key) == 3
    assert by_key[ambig_metrics[0]]["can_generate_sql"] is True
    assert by_key[ambig_metrics[0]]["selected_refs"] == [ambig_metrics[0]]
    assert by_key[ambig_metrics[1]]["can_generate_sql"] is True
    assert by_key[ambig_metrics[1]]["selected_refs"] == [ambig_metrics[1]]
    assert by_key[concept_ref]["can_generate_sql"] is False
    assert by_key[concept_ref]["selected_refs"] == []
    assert [t["table_fqn"] for t in tables] == [TABLE]

    # 1b) Mixed candidate with column=None + a non-disputed metric resolves its unique binding,
    # and a single candidate with metric_variants degrades ONLY itself without rejecting the group.
    no_col_candidates = [
        {**mixed_candidates[0]},
        {**mixed_candidates[1]},
        {
            "entity_ref": concept_ref,
            "entity_kind": "concept",
            "display_name": nodes[concept_ref]["payload"]["display_name"],
        },
    ]
    nodes[ambig_metrics[1]]["payload"]["metric_variants"] = ["v1", "v2"]
    try:
        var_decision, var_tables = run_mixed(no_col_candidates, question="业务指标 机票净销售额")
        assert not var_decision.reason and len(var_decision.options) == 3
        v_by_key = {o["key"]: o for o in var_decision.options}
        assert v_by_key[ambig_metrics[0]]["can_generate_sql"] is True
        assert v_by_key[ambig_metrics[1]]["can_generate_sql"] is False
        assert v_by_key[ambig_metrics[1]]["selected_refs"] == []
        assert v_by_key[concept_ref]["can_generate_sql"] is True
        assert PLATING in v_by_key[concept_ref]["selected_refs"]
        assert [t["table_fqn"] for t in var_tables] == [TABLE]
    finally:
        nodes[ambig_metrics[1]]["payload"].pop("metric_variants", None)

    # 1c) pending_metric early exit clears pre-populated unrelated b_zone_tables (B4).
    pending_node = {
        "id": "pending_metric:air__future_kpi",
        "zone": "C",
        "kind": "pending_metric",
        "file_path": nodes[concept_ref]["file_path"],
        "payload": {"display_name": "未来待绑定指标", "ai_context": {}},
        "sources": [],
    }
    current.manifest["graph"].append(pending_node)
    try:
        pend_dec, pend_tables = run_mixed(mixed_candidates, question="未来待绑定指标")
        assert not pend_dec.can_generate_sql
        assert pend_tables == []
    finally:
        current.manifest["graph"].pop()

    # 2) Unbindable concept candidate only degrades itself; valid metrics remain executable.
    bad_concept = [
        {**mixed_candidates[0]},
        {**mixed_candidates[1]},
        {**mixed_candidates[2], "column": "missing_col"},
    ]
    partial, partial_tables = run_mixed(bad_concept)
    assert not partial.reason and len(partial.options) == 3
    partial_by_key = {o["key"]: o for o in partial.options}
    assert partial_by_key[ambig_metrics[0]]["can_generate_sql"] is True
    assert partial_by_key[ambig_metrics[1]]["can_generate_sql"] is True
    assert partial_by_key[concept_ref]["can_generate_sql"] is False
    assert partial_by_key[concept_ref]["selected_refs"] == []
    assert [t["table_fqn"] for t in partial_tables] == [TABLE]

    # 3) When all mixed candidates fail binding, refusal clears pre-populated old.hit.table.
    for row in (nodes[ambig_metrics[0]], current.manifest["evidence"][ambig_metrics[0]]):
        row["sql_eligible"] = False
    for row in (nodes[ambig_metrics[1]], current.manifest["evidence"][ambig_metrics[1]]):
        row["sql_eligible"] = False
    # Legacy proof flags alone do not erase a committed mapping.
    projected, _ = run_mixed(bad_concept)
    assert {o["key"] for o in projected.options if o["can_generate_sql"]} == set(ambig_metrics)
    for ref in ambig_metrics:
        del current.manifest["evidence"][ref]
    all_bad, empty_tables = run_mixed(bad_concept)
    assert not all_bad.can_generate_sql and all_bad.reason
    assert empty_tables == []


def test_multi_group_and_over_five_ambiguities_clear_b_zone_tables(snapshot):
    current, nodes = snapshot
    ambig_metrics = ("metric:air__raw_issue_ticket_cnt", "metric:air__refund_ticket_cnt")
    for groups in (
        [
            {
                "term": "A",
                "candidates": [{"entity_ref": ambig_metrics[0]}, {"entity_ref": ambig_metrics[1]}],
            },
            {
                "term": "B",
                "candidates": [
                    {"entity_ref": "concept:air__plating_carrier"},
                    {"entity_ref": "concept:air__main_carrier"},
                ],
            },
        ],
        [
            {
                "term": "过多",
                "candidates": [{"entity_ref": ambig_metrics[0]} for _ in range(6)],
            }
        ],
    ):
        for question in ("业务指标", "业务口径"):
            ctx = SimpleNamespace(
                project_id=current.project_id,
                release_id=None,
                evidence={},
                _choice_search=(current, "ABC", question),
            )
            result = dict(
                a_zone_chunks=[{}],
                b_zone_tables=[
                    dict(
                        table_fqn="old.hit.table",
                        layer="dws",
                        grain="",
                        partition_columns=[],
                        score=1.0,
                    )
                ],
                c_zone_hits=[],
                ambiguity_candidates=groups,
            )
            decision = assess(None, ctx, result, "warehouse", question)
            assert not decision.can_generate_sql and decision.reason
            assert result["b_zone_tables"] == []
