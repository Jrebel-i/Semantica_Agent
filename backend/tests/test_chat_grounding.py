"""Published evidence and the final evidence boundary of a Web turn."""

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event, local

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import select
from test_build_sources import prepare_warehouse
from test_chat_choices import ANDROID, MAIN, SALES, ask
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_join_proofs import METRIC, approved, release
from test_native_knowledge_topics import sources as sources
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.mcp import evidence


@pytest.mark.parametrize(
    ("name", "query"), [("机票销售额", "酒店销售额"), ("GMV", "GMV2"), ("GMV", "net_GMV")]
)
def test_single_partial_name_is_not_a_target(name, query):
    node = dict(zone="C", kind="metric", payload=dict(display_name=name))
    assert not evidence.matched_entities(query, {"metric:x": node})


def test_inherited_binding_and_explicit_role(warehouse):
    prepare_warehouse(warehouse)
    view = release(warehouse)().manifest
    ratio = "metric:air__refund_ticket_ratio"
    decision, _, _ = ask(warehouse[0], "按主飞承运人统计当期退票张数率")
    assert decision.selected_refs == [MAIN, ratio]
    from semantica_agent.modules.chat import grounding

    context = grounding.sql_context(view, decision.selected_refs, "主飞承运人")
    assert set(context["metrics"]) == {
        ratio,
        "metric:air__raw_issue_ticket_cnt",
        "metric:air__refund_ticket_cnt",
    }
    assert list(context["datasets"]) == ["air.sales"]
    options, result, _ = ask(warehouse[0], "按承运人统计当期退票张数率")
    assert result["ambiguity_candidates"][0]["term"] == "承运人"
    assert {o["key"] for o in options.options} == {"plating_carrier", "main_carrier"}
    assert all(ratio in o["selected_refs"] for o in options.options)
    shared = grounding.sql_context(view, [SALES, ratio, MAIN], "按主飞承运人统计")
    assert set(shared["bindings"]) == {MAIN}
    assert grounding.sql_context(view, [SALES, ratio, ANDROID], "按安卓端统计") is None
    nodes = {n["id"]: n for n in view["graph"]}
    concept = nodes[MAIN]["payload"]["concept_ref"]
    derived = "metric:air__ratio"
    nodes[derived] = dict(
        kind="metric",
        sources=[SALES],
        payload=dict(
            model=nodes[SALES]["payload"]["model"],
            expression_dependencies=[SALES],
            supported_dimensions=[concept],
        ),
    )

    def bound():
        return evidence.matching_bindings(
            "主飞承运人", nodes, view["evidence"], [derived, concept]
        )[concept]

    assert bound() == [nodes[MAIN]]
    nodes[derived]["payload"]["unsupported_dimensions"] = [concept]
    assert not bound()
    nodes[derived]["payload"].update(unsupported_dimensions=[], expression_dependencies=[derived])
    assert not bound()
    view["evidence"][MAIN]["batch_id"] = "obsolete"
    assert grounding.sql_context(view, decision.selected_refs, "主飞承运人") == context


def test_short_fragments_are_coalesced_before_completion(chat, monkeypatch):
    from semantica_agent.modules.chat import producer

    client, pi, path = setup(chat)
    original = producer._answer_frames
    original_wait = producer.wait
    monkeypatch.setattr(
        producer,
        "_answer_frames",
        lambda *args, **kwargs: original(*args, clock=lambda: 0.0, **kwargs),
    )
    monkeypatch.setattr(
        producer,
        "wait",
        lambda futures, timeout: original_wait(futures, timeout=5),
    )
    text = "首" + "逐字输出" * 48 + "句末。下一段safe_identifier"

    def stream(req):
        yield dict(type="ready")
        yield dict(type="search")
        for ch in text:
            yield dict(type="text", text=ch)
        yield dict(type="completed")

    pi.stream = stream
    response = client.post(path + "/messages", json=BODY)
    assert "run.completed" in response.text and "run.failed" not in response.text
    frames = events(response)
    deltas = [f["delta"] for f in frames if "delta" in f]
    assert "".join(deltas) == text and len(deltas) < 15
    assert deltas[0] == "首" and max(map(len, deltas)) == 64
    assert any(part.endswith("。") for part in deltas)
    assert frames[-1]["seq"] == len(frames)
    assert "delta" not in frames[-1]


def test_declared_join_and_selected_tables_without_proofs(warehouse, monkeypatch):
    from types import SimpleNamespace

    from semantica_agent.modules.chat import choices, grounding

    prepare_warehouse(warehouse)
    approved(warehouse[0])
    current = release(warehouse)()
    view = current.manifest
    refs = [METRIC, "binding:air__terminal_android"]

    def build():
        return grounding.sql_context(view, refs, "安卓端 android", "Presto")

    context = build()
    assert context and "air.sales" not in str(context)
    assert context["bindings"][refs[1]]["filter_predicate"]
    # A compound predicate remains intact. Only a direct equality is an indexed value.
    assert not context["dimension_values"]
    direct = grounding.sql_context(view, [SALES, ANDROID], "android")
    assert direct["dimension_values"][ANDROID]["code"] == "android"
    assert not grounding.sql_context(view, [SALES, ANDROID], "android2")["dimension_values"]
    terminal = context["datasets"]["air.terminals"]
    assert terminal["fields"]["os"] == "os_platform_code"
    assert terminal["grain"] == ["day_num", "terminal_id"]
    assert terminal["partition_columns"] == ["day_num"]
    assert all({"name", "data_type", "comment"} <= c.keys() for c in terminal["columns"])
    (proof,) = context["join_proofs"]
    assert proof["keys"] == [["terminal_id", "terminal_id"]]
    assert proof["alignment"] == ["day_num", "day_num"]
    assert set(direct["datasets"]["air.sales"]["fields"]) == {
        "main_carrier",
        "plating_carrier",
        "os_type",
        "day_num",
        "net_amount",
    }
    assert "refund_ticket_cnt" not in str(direct)

    def size(value):
        if isinstance(value, dict):
            return len(value) + sum(map(size, value.values()))
        if isinstance(value, list):
            return len(value) + sum(map(size, value))
        return 0

    for limit, exact in (
        ("MAX_CHARS", len(json.dumps(context, ensure_ascii=False))),
        ("MAX_ITEMS", size(context)),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(grounding, limit, exact)
            assert build() == context
            patch.setattr(grounding, limit, exact - 1)
            assert build() is None
    view.pop("join_proofs", None)
    view.pop("grain_proofs", None)
    nodes = evidence.visible_nodes(view)
    for name, dataset in context["datasets"].items():
        ref = "dataset:" + name
        for row in (view["evidence"][ref], nodes[ref]):
            row["payload"].pop("grain", None)
        nodes["table:" + dataset["table_fqn"]]["payload"]["grain_candidates"] = []
    question = f"统计安卓端 {METRIC}"
    ctx = SimpleNamespace(
        project_id=current.project_id,
        release_id=None,
        evidence={},
        _choice_search=(current, "BC", question),
    )
    result = dict(
        a_zone_chunks=[],
        b_zone_tables=[],
        c_zone_hits=[dict(entity_ref=METRIC)],
        ambiguity_candidates=[],
    )
    decision = choices.assess(None, ctx, result, "warehouse", question)
    assert decision.can_generate_sql and set(decision.selected_refs) == set(refs)
    assert all(not hit["grain"] for hit in result["b_zone_tables"])
    unproven = build()
    assert unproven and unproven["join_proofs"] == [proof]
    assert all(ds["grain"] == [] for ds in unproven["datasets"].values())
    join = view["evidence"][proof["ref"]]
    node = nodes[proof["ref"]]
    for key, value in (("join_keys", []), ("partition_alignment", None)):
        with monkeypatch.context() as patch:
            for row in (join, node):
                patch.setitem(row["payload"], key, value)
            assert build() is None
    view["evidence"]["join:duplicate"] = deepcopy(join)
    view["graph"].append(dict(node, id="join:duplicate"))
    assert build() is None


def test_explanation_and_history_do_not_grant_sql(warehouse, monkeypatch):
    from native_query_helpers import chat_path

    client = warehouse[0]
    path = chat_path(client)
    prepare_warehouse(warehouse)
    release(warehouse)
    seen = []

    def stream(req):
        yield dict(type="ready")
        context = yield dict(type="search")
        seen.append(context)
        yield dict(type="text", text="仅展示定义。私有文本")
        yield dict(type="completed")

    client.app.state.chat_sandbox.stream = stream
    questions = [
        "请解释承运人的业务定义",
        "请解释机票净销售额的统计口径",
        "机票净销售额是怎么计算的",
        "机票净销售额计算方法",
        "如何计算机票净销售额",
        "机票净销售额怎么算",
        "请解释机票净销售额的计算过程",
        "查询机票净销售额的定义？",
        "解释主飞承运人",
        "解释出票承运人",
        "请解释安卓端定义",
        "请解释承运人的业务定义",
    ]
    for i, question in enumerate(questions):
        response = client.post(
            path + "/messages",
            json=dict(BODY, content=question, client_request_id=str(i), dialect="Doris"),
        )
        assert "run.completed" in response.text and "gap.reported" not in response.text
        assert not seen[-1]["can_generate_sql"] and not seen[-1]["b_zone_tables"]
        assert "sql_context" not in seen[-1] and "仅解释" in seen[-1]["notice"]
        assert "sql.validated" not in response.text and len(seen) == i + 1
        if i == 0:
            assert {h["display_name"] for h in seen[-1]["c_zone_hits"]} == {
                "出票承运人",
                "主飞承运人",
            }
        elif i < 8:
            assert [h["entity_ref"] for h in seen[-1]["c_zone_hits"]] == [SALES]
    history = seen[-1]["conversation_summary"]
    assert len(history) == 3 and "私有文本" not in str(history)
    assert [item["question"] for item in history] == [
        f"本轮关于{term}的口径和限制是什么？" for term in ("主飞承运人", "出票承运人", "安卓端")
    ]
    for i, question in enumerate(
        [
            "统计上月机票净销售额",
            "解释机票净销售额并给出明细",
            "解释计算方法并统计上月机票净销售额",
            "解释机票净销售额并给出上月数值",
        ]
    ):
        response = client.post(
            path + "/messages",
            json=dict(BODY, content=question, client_request_id=f"data{i}", dialect="Doris"),
        )
        assert "run.completed" in response.text and seen[-1]["sql_context"]["selected_refs"] == [
            SALES
        ]
    from semantica_agent.modules.distillation.feedback import Feedback

    response = client.post(
        path + "/messages",
        json=dict(BODY, content="按未知渠道统计净票款", client_request_id="gap", dialect="Doris"),
    )
    assert response.text.count("event: gap.reported") == 1
    with warehouse[2]() as db:
        assert db.scalars(select(Feedback)).one().details["missing_concepts"] == ["未知渠道"]
    from semantica_agent.modules.chat import grounding

    monkeypatch.setattr(grounding, "MAX_ITEMS", 1)
    response = client.post(
        path + "/messages",
        json=dict(BODY, content=SALES, client_request_id="budget", dialect="Doris"),
    )
    assert "run.completed" in response.text and "gap.reported" not in response.text
    restricted = seen[-1]
    assert "超出预算" in restricted["notice"] and "sql_context" not in restricted
    assert not restricted["b_zone_tables"] and not restricted["can_generate_sql"]


def test_choice_history_isolated_and_sql_flush_order(warehouse):
    from native_query_helpers import GMV, QUESTION, ambiguous, chat_path, sql
    from test_chat_sessions import data

    from semantica_agent.modules.chat.models import ChatRun

    client = warehouse[0]
    path = chat_path(client)
    ambiguous(warehouse)
    seen = []

    def stream(req):
        yield dict(type="ready")
        context = yield dict(type="search")
        seen.append(context)
        yield dict(type="text", text="已选择")
        yield dict(type="text", text="口径")
        yield dict(type="text", text="说明legal_word")
        if context.get("sql_context"):
            yield dict(type="sql", sql=sql(GMV))
        yield dict(type="completed")

    client.app.state.chat_sandbox.stream = stream

    def send(index, question):
        return client.post(
            path + "/messages",
            json=dict(BODY, content=question, dialect="Doris", client_request_id=str(index)),
        )

    # The sample has a fixed Android filter, but no approved grouping by platform.
    rejected, _, _ = ask(client, "按安卓端统计一月 GMV", top_k=8)
    assert not rejected.options and rejected.reason == "缺少可验证的分组维度。"
    assert not rejected.can_generate_sql
    card = events(send(0, QUESTION))[-1]
    assert len(card["options"]) == 2
    url = path + "/clarifications/" + card["clarification_id"]
    events(client.post(url + "/resolve", json=dict(expected_revision=0, selected_option_key=GMV)))
    events(client.post(url + "/continue", json=dict(expected_revision=1)))
    row = data(client.get(path))["runs"][0]
    journal = row["events"]
    assert [e["event"] for e in journal[-2:]] == ["sql.validated", "run.completed"]
    assert "".join(e["data"].get("delta", "") for e in journal[:-2]) == "已选择口径说明legal_word"
    assert row["status"] == "completed"
    for index in range(1, 4):
        response = send(index, "解释出票成交额")
        assert "run.completed" in response.text and "sql.validated" not in response.text
        if index == 1:
            (summary,) = seen[-1]["conversation_summary"]
            assert summary["selected_refs"] == [GMV]
            assert not seen[-1]["can_generate_sql"] and "sql_context" not in seen[-1]
        rid = events(response)[0]["run_id"]
        with warehouse[2].begin() as db:
            prior = db.get(ChatRun, rid)
            if index == 1:
                prior.release_id = "old"
            elif index == 2:
                prior.is_evaluation = True
            elif index == 3:
                prior.context_manifest = dict(
                    prior.context_manifest, attachments=[{"filename": "sensitive.csv"}]
                )
    assert "run.completed" in send(4, "解释出票成交额").text
    assert seen[-1]["conversation_summary"] == [summary]


def test_history_revocation_removes_previously_visible_metric(warehouse, monkeypatch):
    from native_query_helpers import GMV, ambiguous, chat_path

    from semantica_agent.modules.builds import views

    client = warehouse[0]
    path = chat_path(client)
    ambiguous(warehouse)
    seen = []

    def stream(req):
        yield dict(type="ready")
        seen.append((yield dict(type="search")))
        yield dict(type="text", text="已核对本轮定义。")
        yield dict(type="completed")

    client.app.state.chat_sandbox.stream = stream
    releases = []
    for index, metric in enumerate(("出票成交额", "出票成交额", "主飞成交额")):
        if index == 2:
            monkeypatch.setattr(views, "revoked_clue_refs", lambda *args: {GMV})
        response = client.post(
            path + "/messages",
            json=dict(
                BODY, content=f"解释{metric}的定义", client_request_id=str(index), dialect="Doris"
            ),
        )
        assert "run.completed" in response.text and len(seen) == index + 1
        releases.append(events(response)[0]["release_id"])
    assert len(set(releases)) == 1
    assert len(seen[1]["conversation_summary"]) == 1
    assert GMV not in seen[2]["notice"] and GMV not in str(seen[2]["c_zone_hits"])
    assert "conversation_summary" not in seen[2]


def test_real_gap_terms_and_sensitive_question():
    from semantica_agent.modules.chat.clarifications import gap_terms

    result = dict(
        c_zone_hits=[dict(entity_kind="concept", display_name="承运人")],
        b_zone_tables=[dict(table_fqn="a.b.c")],
    )
    _, missing, tables = gap_terms("按承运人统计酒店销售额", result)
    assert missing == ["酒店销售额"] and tables == ["a.b.c"]
    hidden, missing, tables = gap_terms("密码:private", result)
    assert "已隐去原文" in hidden and not missing and not tables
    result["c_zone_hits"] = [
        dict(entity_kind=kind, display_name=name)
        for kind, name in [
            ("rule", "退票规则"),
            ("knowledge", "结算流程"),
            ("metric", "机票净销售额"),
        ]
    ]
    assert gap_terms("按未知渠道统计机票净销售额和退票规则以及结算流程", result)[1] == ["未知渠道"]


def test_rule_and_topic_are_explanations(warehouse, sources, monkeypatch):
    import yaml
    from test_native_knowledge_topics import REF, bind, commit, propose, topic
    from test_semantic_extensions import RULE, tree

    client = warehouse[0]
    docs = {p: yaml.safe_dump(doc, allow_unicode=True) for p, doc in tree().items()}
    monkeypatch.setattr("test_build_sources._air_docs", lambda: docs)
    prepare_warehouse(warehouse)
    commit(client, propose(client, [topic()], bind([sources("结算流程")])))
    release(warehouse)
    for question, ref in [("请解释退票规则", RULE), ("查询 ADP 流程的定义", REF)]:
        decision, _, citations = ask(client, question, top_k=8)
        assert not decision.reason and not decision.can_generate_sql
        assert decision.execution_notice and ref in decision.selected_refs and ref in citations


def test_pi_empty_finish_reason_only_on_completed_assistant(capsys):
    from semantica_agent.modules.chat.pi_runner import events as rpc

    accepted = dict(type="response", command="prompt", success=True)
    last = dict(role="assistant", finish_reason="")
    assert list(rpc([accepted, dict(type="agent_end", messages=[last])])) == []
    with pytest.raises(RuntimeError):
        list(rpc([accepted, dict(type="agent_end", messages=[dict(last, stopReason="error")])]))
    from semantica_agent.modules.chat.pi_runner import _relay

    for fields in [
        {},
        dict(stopReason="", finish_reason="error"),
        dict(stopReason="stop", finish_reason="length"),
    ]:
        _relay([json.dumps(dict(type="agent_end", messages=[dict(role="assistant", **fields)]))])
        relayed = json.loads(capsys.readouterr().out)
        with pytest.raises(RuntimeError):
            list(rpc([accepted, relayed]))


def test_no_dimension_can_promote_an_unapproved_metric():
    city = "concept:geo__city"
    nodes = {
        city: dict(zone="C", kind="concept", payload=dict(display_name="城市")),
        SALES: dict(
            zone="C",
            kind="metric",
            payload=dict(
                name="net_sales_amt", display_name="机票净销售额", supported_dimensions=[city]
            ),
        ),
    }
    for question in (
        "按城市统计净销售额",
        "酒店业务按城市统计净销售额",
        "酒店业务按出票承运人统计净销售额",
    ):
        assert SALES not in evidence.matched_entities(question, nodes)


@pytest.mark.parametrize(
    ("names", "question", "count"),
    [
        (("机票销售额", "火车销售额"), "请解释酒店销售额的定义", 2),
        (("成交额", "成交额"), "解释成交额", 2),
        (("机票销售额", "火车销售额"), "解释机票销售额", 0),
    ],
)
def test_definition_preserves_competing_meanings(warehouse, names, question, count):
    from native_query_helpers import ambiguous

    ambiguous(warehouse, titles=names)
    decision, result, _ = ask(warehouse[0], question, top_k=1)
    assert not decision.can_generate_sql and len(decision.options) == count
    if count:
        assert result["ambiguity_candidates"] and not decision.selected_refs
        assert not any(o["can_generate_sql"] for o in decision.options)
    else:
        assert len(decision.selected_refs) == 1 and decision.execution_notice


def test_contract_shorthand_cannot_hide_competing_domains():
    query = "按承运人统计净销售额"
    nodes = {
        ref: dict(zone="C", kind="metric", payload=dict(display_name=name + "净销售额"))
        for ref, name in [
            (SALES, "机票"),
            ("metric:rail__sales", "铁路"),
            ("metric:hotel__sales", "酒店"),
        ]
    }
    for order in (nodes, dict(reversed(nodes.items()))):
        matches = evidence.entity_matches(query, order)
        assert matches.keys() == nodes.keys() and all(not m.strong for m in matches.values())
        (group,) = evidence.ambiguities(query, order, {}, False)
        assert {c["entity_ref"] for c in group["candidates"]} == nodes.keys()


@pytest.mark.parametrize(
    ("long_name", "short_name", "extra", "ambiguous"),
    [
        ("机票销售额", "销售额", "和销售额的区别", True),
        ("机票销售额", "销售额", "的定义", False),
        ("机票GMV", "GMV", "和GMV2的区别", False),
        ("机票GMV", "GMV", "和GMV的区别", True),
    ],
)
def test_independent_occurrences_keep_ambiguity(long_name, short_name, extra, ambiguous):
    nodes = {
        f"metric:{i}": dict(zone="C", kind="metric", payload=dict(display_name=name))
        for i, name in enumerate([long_name, short_name, short_name])
    }
    query = "解释" + long_name + extra
    groups = evidence.ambiguities(query, nodes, {}, False)
    assert bool(groups) is ambiguous
    if ambiguous:
        assert {r["entity_ref"] for r in groups[0]["candidates"]} == {"metric:1", "metric:2"}


@pytest.mark.parametrize("ending", ["过程", "原理", "步骤", "含义"])
def test_calculation_questions(ending):
    from semantica_agent.modules.chat.choices import explanation_only

    assert explanation_only("请解释机票净销售额的计算" + ending)
    assert explanation_only("请查询机票净销售额的" + "含义？  ")
    assert not explanation_only("解释机票净销售额的计算" + ending + "并给出上月数值")


def test_business_dependencies_are_required_even_for_flattened_formulas(warehouse):
    from test_native_scoped_metrics import TOTAL, commit_adp, derived, files, prepare_tables

    from semantica_agent.modules.chat.grounding import sql_context

    prepare_tables(warehouse, routes=True)
    commit_adp(warehouse[0], files(derived()))
    original = release(warehouse)().manifest
    mid = "metric:air__rate"
    assert sql_context(original, [TOTAL], TOTAL)
    for case in ("missing", "quarantine", "batch", "cycle", "model"):
        view = deepcopy(original)
        item = view["evidence"][mid]
        node = next(n for n in view["graph"] if n["id"] == mid)
        if case == "missing":
            del view["evidence"][mid]
        elif case == "quarantine":
            view["quarantine"][mid] = ["项目来源已撤回"]
        elif case == "batch":
            item["batch_id"] = "old"
            assert sql_context(view, [TOTAL], TOTAL)
            continue
        else:
            data = dict(item["payload"])
            if case == "cycle":
                data["depends_on_metrics"] = [TOTAL]
            else:
                data["model"] = "other"
            item["payload"] = node["payload"] = data
        assert sql_context(view, [TOTAL], TOTAL) is None, case


def test_four_level_business_dependency_matches_s09(warehouse, monkeypatch):
    from test_native_scoped_metrics import (
        MODEL,
        TOTAL,
        commit_adp,
        derived,
        files,
        prepare_tables,
        vendor,
    )

    from semantica_agent.modules.chat import grounding
    from semantica_agent.modules.query.validation import validate

    docs = derived()
    root = "metric:air__scaled"
    metrics = docs[MODEL]["metrics"]
    metrics.append(
        dict(
            name="scaled",
            expression=dict(sql=metrics[-1]["expression"]["sql"] + " * 10"),
            nonportable_extensions=vendor(ref=root, depends_on_metrics=[TOTAL]),
        )
    )
    prepare_tables(warehouse, routes=True)
    commit_adp(warehouse[0], files(docs))
    view = release(warehouse)().manifest
    sql = (
        "SELECT ROUND((SUM(paid_cny) - SUM(cost_cny)) / NULLIF(SUM(paid_cny), 0), 2) "
        "* 100 * 10 FROM hive.air_dw.eligible_orders"
    )

    def check(expected):
        checked, _ = validate(view, sql, "Doris", {root}, allow_manifest_fallback=True)
        assert checked["valid"] is expected
        assert bool(grounding.sql_context(view, [root], root, "Doris")) is expected

    check(True)
    ref = "metric:air__rate"
    node = next(n for n in view["graph"] if n["id"] == ref)
    with monkeypatch.context() as patch:
        for payload in (node["payload"], view["evidence"][ref]["payload"]):
            patch.setitem(payload, "blocked_dialects", ["doris"])
        check(False)
    del view["metric_index"]["by_ref"][ref]
    check(False)


def test_deadline_is_measured_from_first_buffered_fragment(chat, monkeypatch):
    from semantica_agent.modules.chat import producer

    client, pi, path = setup(chat)
    original = producer._answer_frames
    original_wait = producer.wait
    now = [0.0]
    timeouts = []

    def controlled(stream, context, factory, authorized, **kwargs):
        return original(stream, context, factory, authorized, clock=lambda: now[0], **kwargs)

    def deterministic_wait(futures, timeout):
        timeouts.append(round(timeout, 4))
        return original_wait(futures, timeout=5)

    monkeypatch.setattr(producer, "_answer_frames", controlled)
    monkeypatch.setattr(producer, "wait", deterministic_wait)

    def stream(req):
        yield dict(type="ready")
        yield dict(type="search")
        yield dict(type="text", text="首")
        yield dict(type="text", text="甲")
        now[0] = 0.079
        yield dict(type="text", text="乙")
        now[0] = 0.080
        yield dict(type="text", text="丙")
        yield dict(type="text", text="丁")
        yield dict(type="completed")

    pi.stream = stream
    response = client.post(path + "/messages", json=BODY)
    assert "run.completed" in response.text
    assert timeouts == [0.08, 0.001, 0.08]
    assert [f["delta"] for f in events(response) if "delta" in f] == ["首", "甲乙丙", "丁"]


@pytest.mark.parametrize("outcome", ["cancel", "timeout", "failure"])
def test_stalled_reader_flushes_before_terminal(chat, outcome, monkeypatch):
    from test_chat_sessions import data

    from semantica_agent.modules.chat import producer

    client, pi, path = setup(chat)
    waiting, release_reader, flushed = Event(), Event(), Event()
    original = producer.append
    # Observe only connections checked out by the thread that calls wait().
    connections = local()
    waits = []
    cancelled = Event()
    engine = client.app.state.engine

    @sql_event.listens_for(engine, "checkout")
    def checkout(*args):
        connections.count = getattr(connections, "count", 0) + 1

    @sql_event.listens_for(engine, "checkin")
    def checkin(*args):
        connections.count -= 1

    original_wait = producer.wait

    def observed_wait(futures, timeout):
        waits.append((connections.count, timeout))
        if outcome == "cancel":
            assert cancelled.wait(5)
        return original_wait(futures, timeout=timeout)

    monkeypatch.setattr(producer, "wait", observed_wait)

    def observe(db, run, event, **fields):
        original(db, run, event, **fields)
        if fields.get("delta") == "缓":
            flushed.set()

    monkeypatch.setattr(producer, "append", observe)

    def stream(req):
        pi.requests.append(req)
        yield dict(type="ready")
        yield dict(type="search")
        yield dict(type="text", text="首")
        yield dict(type="text", text="缓")
        waiting.set()
        if outcome == "failure":
            raise RuntimeError
        assert release_reader.wait(10)
        yield dict(type="text", text="尾")
        yield dict(type="completed")

    pi.stream = stream
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.post, path + "/messages", json=BODY)
        try:
            assert waiting.wait(10)
            if outcome == "cancel":
                stopped = data(client.post(path + "/stop", json=dict(run_id=pi.requests[0].run_id)))
                assert stopped["status"] == "cancelled"
                cancelled.set()
                assert not flushed.is_set()
            else:
                assert flushed.wait(3)
        finally:
            cancelled.set()
            release_reader.set()
        frames = events(future.result())
    assert waits and all(count == 0 and 0 <= timeout <= 0.081 for count, timeout in waits)
    row = data(client.get(path))["runs"][0]
    assert (
        row["status"]
        == {"failure": "failed", "cancel": "cancelled", "timeout": "completed"}[outcome]
    )
    assert [e["data"] for e in row["events"]] == frames
    assert row["events"][-1]["event"] == "run." + row["status"]
    expected = {"cancel": "首", "failure": "首缓", "timeout": "首缓尾"}
    assert "".join(f.get("delta", "") for f in frames) == expected[outcome]


def test_r3_explanation_shared_synonym_gap_boundary_and_revoked_reader(chat, monkeypatch):
    from test_chat_sessions import data

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.chat import choices, clarifications, producer
    from semantica_agent.modules.mcp import evidence

    # B2: metric names containing 张数/票量 stay explanation_only; data clauses stay non-explain.
    assert choices.explanation_only("查询原始出票张数的定义？")
    assert choices.explanation_only("请解释净出票量的计算过程")
    assert choices.explanation_only("查询净出票量的计算过程")
    assert choices.explanation_only("查询净出票量的计算过程是什么？")
    assert choices.explanation_only("请问，查询机票净销售额的定义？")
    assert choices.explanation_only("合并报表的定义是什么？")
    assert choices.explanation_only("请解释该统计口径")
    assert choices.explanation_only("请解释上述计算方法")
    assert choices.explanation_only("解释机票净销售额并说明计算方法")
    assert not choices.explanation_only("查询机票净销售额并解释定义")
    assert not choices.explanation_only("解释机票净销售额并展示近七天的数据")
    assert not choices.explanation_only("解释机票净销售额并告诉我上周的实际金额")
    assert not choices.explanation_only("解释机票净销售额并告诉我上星期的金额")
    assert not choices.explanation_only("解释机票净销售额并告诉我金额")
    assert not choices.explanation_only("解释机票净销售额。告诉我金额")
    assert not choices.explanation_only("解释机票净销售额.告诉我金额")
    assert not choices.explanation_only("解释GMV.告诉我金额")
    assert not choices.explanation_only("解释机票净销售额以及告诉我金额")
    assert not choices.explanation_only("解释机票净销售额并报出金额")
    assert not choices.explanation_only("解释机票净销售额并报出该口径下的金额")
    assert not choices.explanation_only("解释机票净销售额并告诉我按该口径的金额")
    assert not choices.explanation_only("解释机票净销售额并告诉我按该业务口径的金额")
    assert not choices.explanation_only("解释机票净销售额并告诉我按这一业务口径的金额")
    assert not choices.explanation_only("解释机票净销售额并告诉我该统计口径下的金额")
    assert not choices.explanation_only("解释机票净销售额并告诉我该统计口径的金额")
    assert not choices.explanation_only("解释机票净销售额，近两礼拜的金额")
    assert not choices.explanation_only("解释机票净销售额并给出上月数值")

    # B3: shared synonyms keep ambiguity without emitting duplicate groups for the same candidates.
    nodes = {
        "metric:air__sales": dict(
            id="metric:air__sales",
            zone="C",
            kind="metric",
            name="机票销售额",
            payload=dict(display_name="机票销售额", ai_context=dict(synonyms=["销售额", "营业额"])),
        ),
        "metric:rail__sales": dict(
            id="metric:rail__sales",
            zone="C",
            kind="metric",
            name="铁路销售额",
            payload=dict(display_name="铁路销售额", ai_context=dict(synonyms=["销售额", "营业额"])),
        ),
    }
    groups = evidence.ambiguities("解释机票销售额和销售额的区别", nodes, {}, warehouse=False)
    assert len(groups) == 1 and groups[0]["term"] == "销售额"
    assert {c["entity_ref"] for c in groups[0]["candidates"]} == {
        "metric:air__sales",
        "metric:rail__sales",
    }
    dual = evidence.ambiguities("解释销售额和营业额", nodes, {}, warehouse=False)
    assert len(dual) == 1
    assert {c["entity_ref"] for c in dual[0]["candidates"]} == {
        "metric:air__sales",
        "metric:rail__sales",
    }
    assert not evidence.ambiguities("按机票销售额统计", nodes, {}, warehouse=False)

    # N2: removing known ASCII or mixed-CJK+ASCII terms keeps unknown suffixed identifiers intact.
    for known, query, expected in [
        ("GMV", "查询 GMV 和 GMV2", "GMV2"),
        ("GMV", "查询 GMV 和 GMV-2", "GMV-2"),
        ("GMV", "查询 GMV 和 GMV+2", "GMV+2"),
        ("GMV", "查询 GMV 和 GMV+", "GMV+"),
        ("GMV", "查询 GMV 和 GMV-", "GMV-"),
        ("GMV", "查询 GMV 和 GMV.x", "GMV.x"),
        ("机票GMV", "查询 机票GMV 和 机票GMV2", "机票GMV2"),
        ("机票GMV", "查询 机票GMV 和 机票GMV-2", "机票GMV-2"),
        ("机票GMV", "查询 机票GMV 和 机票GMV+2", "机票GMV+2"),
        ("机票GMV", "查询 机票GMV 和 机票GMV.x", "机票GMV.x"),
    ]:
        _, terms, _ = clarifications.gap_terms(
            query,
            dict(
                c_zone_hits=[
                    dict(
                        entity_kind="metric",
                        entity_ref="metric:air__gmv",
                        display_name=known,
                        source_path="semantic_models/air.yaml",
                    )
                ],
                b_zone_tables=[],
            ),
        )
        assert expected in terms and known not in terms

    # B5: access revocation during a blocked reader cancels sandbox, closes stream, and reports
    # ACCESS_REVOKED without ValueError clobbering.
    client, pi, path = setup(chat)
    release_reader, closed = Event(), Event()
    cancelled_ids = []
    original_append = producer.append
    revoked_once = False

    def fail_on_flush(db, run, event, **fields):
        nonlocal revoked_once
        if not revoked_once and fields.get("delta") == "缓":
            revoked_once = True
            raise AppError.unauthorized("CHAT_GRANT_INVALID", "轮次授权无效或已过期")
        return original_append(db, run, event, **fields)

    monkeypatch.setattr(producer, "append", fail_on_flush)

    def cancel(run_id):
        cancelled_ids.append(run_id)
        release_reader.set()

    pi.cancel = cancel

    def stream(req):
        try:
            yield dict(type="ready")
            yield dict(type="search")
            yield dict(type="text", text="首")
            yield dict(type="text", text="缓")
            assert release_reader.wait(5)
            yield dict(type="completed")
        finally:
            closed.set()

    pi.stream = stream
    try:
        response = client.post(path + "/messages", json=BODY)
        row = data(client.get(path))["runs"][0]
        assert cancelled_ids == [row["run_id"]]
        assert closed.wait(2)
    finally:
        release_reader.set()
    assert row["status"] == "failed"
    assert row["events"][-1]["event"] == "run.failed"
    assert row["events"][-1]["data"]["code"] == "ACCESS_REVOKED"
    assert "ACCESS_REVOKED" in response.text


def test_revocation_after_flush_unblocks_pending_reader(chat, monkeypatch):
    from test_chat_sessions import data

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.chat import producer

    # B5 (post-flush): revocation AFTER flush succeeds still unblocks pending read via periodic
    # recheck, cancels sandbox once, closes stream, and reports ACCESS_REVOKED.
    client2, pi2, path2 = setup(chat)
    release2, closed2, flushed2 = Event(), Event(), Event()
    cancelled2 = []
    original_frames = producer._answer_frames
    original_append2 = producer.append
    original_verify = producer.grants.verify

    monkeypatch.setattr(
        producer,
        "_answer_frames",
        lambda *args, **kwargs: original_frames(*args, recheck_interval=0.02, **kwargs),
    )

    def mark_flushed(db, run, event, **fields):
        result = original_append2(db, run, event, **fields)
        if fields.get("delta") == "缓":
            flushed2.set()
        return result

    def revoke_after_flush(db, token, kind, project_id, run_id):
        if flushed2.is_set():
            raise AppError.unauthorized("CHAT_GRANT_INVALID", "轮次授权无效或已过期")
        return original_verify(db, token, kind, project_id, run_id)

    monkeypatch.setattr(producer, "append", mark_flushed)
    monkeypatch.setattr(producer.grants, "verify", revoke_after_flush)
    pi2.cancel = lambda rid: (cancelled2.append(rid), release2.set())

    def stream2(req):
        try:
            yield dict(type="ready")
            yield dict(type="search")
            yield dict(type="text", text="首")
            yield dict(type="text", text="缓")
            assert release2.wait(5)
            yield dict(type="completed")
        finally:
            closed2.set()

    pi2.stream = stream2
    try:
        response2 = client2.post(path2 + "/messages", json=BODY)
        row2 = data(client2.get(path2))["runs"][0]
        assert cancelled2 == [row2["run_id"]]
        assert closed2.wait(2)
    finally:
        release2.set()
    assert row2["status"] == "failed"
    assert row2["events"][-1]["event"] == "run.failed"
    assert row2["events"][-1]["data"]["code"] == "ACCESS_REVOKED"
    assert "ACCESS_REVOKED" in response2.text
