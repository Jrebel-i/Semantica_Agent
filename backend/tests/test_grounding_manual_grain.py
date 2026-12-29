"""Online consumers of a published, revocable manual grain declaration."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from native_adp_helpers import MAPPING, MODEL, ONTOLOGY, build_release, commit_adp, data, prepare
from test_grain_declarations import PID, URL, _confirm, _read, _revoke
from test_native_scoped_metrics import GMV, documents, files
from test_query_business_target import plan
from test_query_business_target import queries as queries
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import _next

from semantica_agent.modules.chat.choices import assess
from semantica_agent.modules.chat.grounding import sql_context
from semantica_agent.modules.mcp import evidence
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.query.validation import validate

DATASET = "air_order.orders"
TABLE = "hive.air_dw.eligible_orders"
QUESTION = "GMV 多少"
OS_CONCEPT = "concept:air__client_os"
OS_BINDING = "binding:air__os_type"
COST_METRIC = "metric:air__cost"


@pytest.fixture
def published(warehouse):
    client, gateway, factory, _ = warehouse
    prepare(warehouse)
    rows = gateway.tables_rows
    rows.append(dict(rows[1], column_name="cost_cny", seq_no=4))
    for row in rows:
        comment = (
            "客户端系统"
            if row["column_name"] == "client_os"
            else "成本金额"
            if row["column_name"] == "cost_cny"
            else ""
        )
        row.update(grain=[], column_comment=comment, column_business_comment="")
    _next(warehouse)
    (item,) = data(client.get(URL))["items"]
    assert item["raw_grain_candidates"] == []
    item["columns"] = ["order_no"]
    (confirmed,) = _confirm(client, item)
    assert confirmed["state"] == "CONFIRMED"
    docs = documents()
    docs[ONTOLOGY]["ontology"].append(
        dict(
            concept="ClientOs",
            type="ValueType",
            extends=["String"],
            description="下单终端操作系统",
            annotations=dict(
                semantica=dict(schema_version=1, ref=OS_CONCEPT, display_name="客户端系统")
            ),
        )
    )
    docs[MODEL]["datasets"][0]["fields"].append(dict(name="cost", expression={"sql": "cost_cny"}))
    gmv_metric = docs[MODEL]["datasets"][0]["metrics"][0]
    gmv_metric["nonportable_extensions"][0]["data"]["supported_dimensions"] = [OS_CONCEPT]
    docs[MODEL]["datasets"][0]["metrics"].append(
        dict(
            name="total_cost",
            display_name="成本",
            description="成本金额汇总",
            expression=dict(sql="SUM(cost)"),
            nonportable_extensions=[
                dict(vendor_name="SEMANTICA", data=dict(schema_version=1, ref=COST_METRIC))
            ],
        )
    )
    docs[MAPPING]["concept_mappings"].append(
        dict(concept="ClientOs", object_mappings=[dict(expression="orders.os_type")])
    )
    docs[MAPPING]["nonportable_extensions"][0]["data"]["bindings"].append(
        dict(ref=OS_BINDING, concept_ref=OS_CONCEPT, fields=["orders.os_type"])
    )
    commit_adp(client, files(docs))
    version = build_release(client)
    with factory() as db:
        uid = db.get(Project, PID).created_by
    return _read(client, uid, version), uid, item, confirmed["declaration_id"], version


def test_web_executes_with_manual_grain(warehouse, queries, published):
    view, *_ = published
    client = warehouse[0]
    ask, calls, run = queries
    seen = []
    base, frames = ask(QUESTION, explain=seen)
    assert seen[0]["can_generate_sql"]
    context = sql_context(view, [GMV], QUESTION)
    assert context and seen[0]["sql_context"] == context
    dataset = context["datasets"][DATASET]
    assert dataset["table_fqn"] == TABLE
    assert dataset["grain"] == ["order_no"]
    assert dataset["fields"] == {"order_code": "order_no", "pay_amount": "paid_cny"}
    assert {c["name"]: c["data_type"] for c in dataset["columns"]} == {
        "order_no": "STRING",
        "paid_cny": "BIGINT",
    }
    summary, body = plan(frames)
    assert summary["target_refs"] == [GMV]
    key = data(client.post(base + "/execute-query", json=body))["query_exec_id"]
    assert run(key) == "succeeded" and len(calls) == 1
    (result,) = data(client.get(base + "/queries"))["executions"]
    assert result["result"]["preview"] == [{"amount": "40"}]


def test_explicit_dimension_projection_respects_bindings_roles_and_measures(published):
    view, *_ = published
    # 1. Bound & supported dimension projects cleanly and passes S09 grouped SQL validation.
    for term in ("OS_TYPE", "CLIENT_OS", "客户端系统", "client_os2", "net_os_type"):
        context = sql_context(view, [GMV], f"按{term}统计 GMV")
        assert context
        ds = context["datasets"][DATASET]
        fields = ds["fields"]
        columns = {c["name"] for c in ds["columns"]}
        if term in {"client_os2", "net_os_type"}:
            assert fields == {"order_code": "order_no", "pay_amount": "paid_cny"}, term
            assert columns == {"order_no", "paid_cny"}, term
        else:
            assert fields == {
                "order_code": "order_no",
                "os_type": "client_os",
                "pay_amount": "paid_cny",
            }, term
            assert columns == {"order_no", "paid_cny", "client_os"}, term
        assert "cost_cny" not in str(context)

    checked, _ = validate(
        view,
        f"SELECT client_os, SUM(paid_cny) AS gmv FROM {TABLE} GROUP BY client_os",
        "Doris",
        {GMV},
        allow_manifest_fallback=True,
    )
    assert checked["valid"], checked

    # 2. Explicitly mentioning an unrelated measure column or comment must NEVER project it.
    for question in ("GMV 多少，不含 cost", "GMV 多少，不含 cost_cny", "GMV 多少，不看成本金额"):
        context = sql_context(view, [GMV], question)
        assert context
        assert context["datasets"][DATASET]["fields"] == {
            "order_code": "order_no",
            "pay_amount": "paid_cny",
        }, question

    # 3. Multi-metric intersection: COST_METRIC does not support OS_CONCEPT, so client_os stays out.
    multi = sql_context(view, [GMV, COST_METRIC], "按客户端系统统计 GMV 和成本")
    assert multi
    assert multi["datasets"][DATASET]["fields"] == {
        "cost": "cost_cny",
        "order_code": "order_no",
        "pay_amount": "paid_cny",
    }

    # 4. Multi-metric intersection must NOT mask per-metric binding ambiguity on client_os.
    ambig_view = deepcopy(view)
    device_concept = "concept:air__device_os"
    device_binding = "binding:air__device_os"
    os_node = deepcopy(next(n for n in ambig_view["graph"] if n["id"] == OS_BINDING))
    os_node["id"] = device_binding
    os_node["payload"]["concept_ref"] = device_concept
    ambig_view["graph"].append(os_node)
    os_ev = deepcopy(ambig_view["evidence"][OS_BINDING])
    os_ev["payload"]["concept_ref"] = device_concept
    ambig_view["evidence"][device_binding] = os_ev
    for entry in (
        next(n for n in ambig_view["graph"] if n["id"] == GMV),
        ambig_view["evidence"][GMV],
    ):
        entry["sources"] = [*entry["sources"], device_binding]
        entry["payload"]["supported_dimensions"] = [OS_CONCEPT, device_concept]
    for entry in (
        next(n for n in ambig_view["graph"] if n["id"] == COST_METRIC),
        ambig_view["evidence"][COST_METRIC],
    ):
        entry["sources"] = [*entry["sources"], OS_BINDING]
        entry["payload"]["supported_dimensions"] = [OS_CONCEPT]
    ambig_ctx = sql_context(ambig_view, [GMV, COST_METRIC], "按客户端系统统计 GMV 和成本")
    assert ambig_ctx
    ambig_ds = ambig_ctx["datasets"][DATASET]
    assert ambig_ds["fields"] == {
        "cost": "cost_cny",
        "order_code": "order_no",
        "pay_amount": "paid_cny",
    }
    assert {c["name"] for c in ambig_ds["columns"]} == {"cost_cny", "order_no", "paid_cny"}
    ambig_checked, _ = validate(
        ambig_view,
        f"SELECT client_os, SUM(paid_cny) AS gmv, SUM(cost_cny) AS total_cost "
        f"FROM {TABLE} GROUP BY client_os",
        "Doris",
        {GMV, COST_METRIC},
        allow_manifest_fallback=True,
    )
    assert not ambig_checked["valid"]
    # Even when the binding carries a matching literal ('android'), per-metric ambiguity blocks it.
    for entry in (
        next(n for n in ambig_view["graph"] if n["id"] == OS_BINDING),
        ambig_view["evidence"][OS_BINDING],
    ):
        entry["payload"]["filter_predicate"] = "os_type = 'android'"
    ambig_lit_ctx = sql_context(
        ambig_view, [GMV, COST_METRIC], "按客户端系统统计 android 的 GMV 和成本"
    )
    assert ambig_lit_ctx
    assert ambig_lit_ctx["datasets"][DATASET]["fields"] == {
        "cost": "cost_cny",
        "order_code": "order_no",
        "pay_amount": "paid_cny",
    }
    assert not ambig_lit_ctx["dimension_values"]
    ambig_lit_checked, _ = validate(
        ambig_view,
        f"SELECT client_os, SUM(paid_cny) AS gmv, SUM(cost_cny) AS total_cost "
        f"FROM {TABLE} WHERE client_os = 'android' GROUP BY client_os",
        "Doris",
        {GMV, COST_METRIC},
        allow_manifest_fallback=True,
    )
    assert not ambig_lit_checked["valid"]

    # 5. Multi-role bindings on the same concept & dimension_roles conflict.
    role_view = deepcopy(view)
    pay_role_binding = "binding:air__os_pay"
    for entry in (
        next(n for n in role_view["graph"] if n["id"] == OS_BINDING),
        role_view["evidence"][OS_BINDING],
    ):
        entry["payload"]["role_alias"] = "order_os"
    pay_node = deepcopy(next(n for n in role_view["graph"] if n["id"] == OS_BINDING))
    pay_node["id"] = pay_role_binding
    pay_node["payload"]["role_alias"] = "pay_os"
    role_view["graph"].append(pay_node)
    pay_ev = deepcopy(role_view["evidence"][OS_BINDING])
    pay_ev["payload"]["role_alias"] = "pay_os"
    role_view["evidence"][pay_role_binding] = pay_ev
    for entry in (
        next(n for n in role_view["graph"] if n["id"] == GMV),
        role_view["evidence"][GMV],
    ):
        entry["sources"] = [*entry["sources"], pay_role_binding]
        entry["payload"]["dimension_roles"] = {OS_CONCEPT: "order_os"}
    role_ctx = sql_context(role_view, [GMV], "按客户端系统统计 GMV")
    assert role_ctx and role_ctx["datasets"][DATASET]["fields"] == {
        "order_code": "order_no",
        "pay_amount": "paid_cny",
    }
    chosen_ctx = sql_context(role_view, [GMV, OS_BINDING], "按客户端系统统计 GMV")
    assert chosen_ctx and chosen_ctx["datasets"][DATASET]["fields"] == {
        "order_code": "order_no",
        "os_type": "client_os",
        "pay_amount": "paid_cny",
    }
    assert sql_context(role_view, [GMV, pay_role_binding], "按客户端系统统计 GMV") is None

    # 6. Unsupported dimension must NOT be projected even if explicitly mentioned.
    unsupported_view = deepcopy(view)
    for entry in (
        next(n for n in unsupported_view["graph"] if n["id"] == GMV),
        unsupported_view["evidence"][GMV],
    ):
        entry["payload"]["supported_dimensions"] = []
        entry["payload"]["unsupported_dimensions"] = [OS_CONCEPT]
    unsupported_ctx = sql_context(unsupported_view, [GMV], "按客户端系统统计 GMV")
    assert unsupported_ctx and unsupported_ctx["datasets"][DATASET]["fields"] == {
        "order_code": "order_no",
        "pay_amount": "paid_cny",
    }

    # 7. Hidden, stale, missing-source, or invalid-column fields must NOT crash GMV
    # (including when a binding literal such as 'android' matches the question).
    lit_view = deepcopy(view)
    for entry in (
        next(n for n in lit_view["graph"] if n["id"] == OS_BINDING),
        lit_view["evidence"][OS_BINDING],
    ):
        entry["payload"]["filter_predicate"] = "os_type = 'android'"
    baseline_lit = sql_context(lit_view, [GMV], "android GMV 多少")
    assert baseline_lit and OS_BINDING in baseline_lit["dimension_values"]
    assert baseline_lit["datasets"][DATASET]["fields"] == {
        "order_code": "order_no",
        "os_type": "client_os",
        "pay_amount": "paid_cny",
    }

    ref = f"field:{DATASET}.os_type"
    for mode in ("hidden", "stale", "missing_source", "ghost_column"):
        broken_view = deepcopy(lit_view)
        fnode = next(n for n in broken_view["graph"] if n["id"] == ref)
        fev = broken_view["evidence"][ref]
        if mode == "hidden":
            for entry in (fnode, fev):
                entry["payload"]["extended_metadata"] = {"hidden": True}
        elif mode == "stale":
            fev["batch_id"] = "stale_batch"
        elif mode == "missing_source":
            for entry in (fnode, fev):
                entry["sources"] = []
        elif mode == "ghost_column":
            for entry in (fnode, fev):
                entry["payload"]["expression"] = {"sql": "ghost_col"}
            fev["column"] = "ghost_col"
        for q in ("按客户端系统统计 GMV", "按os_type统计 GMV", "android GMV 多少"):
            broken_ctx = sql_context(broken_view, [GMV], q)
            assert broken_ctx, (mode, q)
            if mode == "stale":
                assert broken_ctx["datasets"][DATASET]["fields"]["os_type"] == "client_os"
                continue
            assert broken_ctx["datasets"][DATASET]["fields"] == {
                "order_code": "order_no",
                "pay_amount": "paid_cny",
            }, (mode, q)
            assert {c["name"] for c in broken_ctx["datasets"][DATASET]["columns"]} == {
                "order_no",
                "paid_cny",
            }, (mode, q)
            assert not broken_ctx["dimension_values"], (mode, q)


def _search_grain(client, uid):
    actor = SimpleNamespace(project_type="warehouse")
    ctx = SimpleNamespace(project_id=PID, user_id=uid, release_id=None, backend=None, evidence={})
    result, _ = evidence.search(client.app.state, actor, ctx, dict(query=TABLE, zones=["B"]))
    (table,) = result["b_zone_tables"]
    assert table["table_fqn"] == TABLE
    return table["grain"]


def test_search_and_revocation(warehouse, published):
    view, uid, item, key, version = published
    client = warehouse[0]
    assert _search_grain(client, uid) == ""
    assert sql_context(view, [GMV], QUESTION)
    _revoke(client, item, key)
    assert sql_context(_read(client, uid), [GMV], QUESTION)
    assert _search_grain(client, uid) == ""
    # D2 changes never alter the SQL eligibility of a committed dataset.
    _confirm(client, item)
    assert sql_context(_read(client, uid, version), [GMV], QUESTION)


def test_invalid_proof_and_native_grain_conflict(published):
    original, *_ = published
    node = next(n for n in original["graph"] if n["id"] == "table:" + TABLE)
    original["grain_proofs"] = {
        TABLE: dict(
            source="verified_declaration",
            columns=["order_no"],
            schema_core_hash=node["schema_core_hash"],
        )
    }
    expected = sql_context(original, [GMV], QUESTION)
    assert expected
    for change in (
        None,
        {"source": "suggestion"},
        {"schema_core_hash": "stale"},
        {"table_fqn": "hive.other.wrong"},
        {"columns": []},
        {"columns": ["order_no", "order_no"]},
        {"columns": ["ghost"]},
    ):
        view = deepcopy(original)
        if change is None:
            del view["grain_proofs"]
        else:
            view["grain_proofs"][TABLE].update(change)
        node = next(n for n in view["graph"] if n["id"] == "table:" + TABLE)
        assert evidence.effective_grain(view, node) == [], change
        assert sql_context(view, [GMV], QUESTION) == expected, change

    node = next(n for n in original["graph"] if n["id"] == "table:" + TABLE)
    del node["payload"]["grain_candidates"]
    assert sql_context(original, [GMV], QUESTION) == expected
    node["payload"]["grain_candidates"] = [123]
    assert evidence.effective_grain(original, node) == []
    assert sql_context(original, [GMV], QUESTION) == expected
    node["payload"]["grain_candidates"] = ["client_os"]
    assert evidence.effective_grain(original, node) == ["client_os"]
    assert sql_context(original, [GMV], QUESTION) == expected
    node["payload"]["grain_candidates"] = ["order_no"]
    original["grain_proofs"][TABLE]["columns"] = ["client_os"]
    assert evidence.effective_grain(original, node) == ["order_no"]
    assert sql_context(original, [GMV], QUESTION)


def test_choices_grounding_and_s09_end_to_end_on_manual_grain_table(warehouse, published):
    _, uid, *_ = published
    client = warehouse[0]
    actor = SimpleNamespace(project_type="warehouse")
    for question in ("按客户端系统统计 GMV", "按 client_os 统计 GMV"):
        ctx = SimpleNamespace(
            project_id=PID, user_id=uid, release_id=None, backend=None, evidence={}
        )
        result, _ = evidence.search(client.app.state, actor, ctx, dict(query=question))
        # Without a D2 hint the table remains usable and the displayed grain stays empty.
        result["b_zone_tables"] = [dict(table_fqn=TABLE, grain="")]
        decision = assess(client.app.state, ctx, result, "warehouse", question)
        assert decision.can_generate_sql, (question, decision)
        assert set(decision.selected_refs) == {GMV, OS_BINDING}, (question, decision)
        assert result["b_zone_tables"] == [dict(table_fqn=TABLE, grain="")]
        view = ctx._choice_search[0].manifest
        context = sql_context(view, decision.selected_refs, question)
        assert context and context["datasets"][DATASET]["fields"] == {
            "order_code": "order_no",
            "os_type": "client_os",
            "pay_amount": "paid_cny",
        }
        checked, _ = validate(
            view,
            f"SELECT client_os, SUM(paid_cny) AS gmv FROM {TABLE} GROUP BY client_os",
            "Doris",
            set(decision.selected_refs),
            allow_manifest_fallback=True,
        )
        assert checked["valid"], checked

    # Invalid grain proofs must NOT be backfilled by choices._include_physical().
    for bad_proof in ({"columns": ["order_no", "order_no"]}, {"table_fqn": "hive.other.wrong"}):
        ctx = SimpleNamespace(
            project_id=PID, user_id=uid, release_id=None, backend=None, evidence={}
        )
        result, _ = evidence.search(
            client.app.state, actor, ctx, dict(query="按客户端系统统计 GMV")
        )
        release_obj, zones, query_text = ctx._choice_search
        bad_view = deepcopy(release_obj.manifest)
        bad_view["grain_proofs"] = {TABLE: bad_proof}
        ctx._choice_search = (
            SimpleNamespace(**{**release_obj.__dict__, "manifest": bad_view}),
            zones,
            query_text,
        )
        result["b_zone_tables"] = [dict(table_fqn=TABLE, grain="")]
        assess(client.app.state, ctx, result, "warehouse", "按客户端系统统计 GMV")
        assert result["b_zone_tables"] == [dict(table_fqn=TABLE, grain="")], bad_proof
