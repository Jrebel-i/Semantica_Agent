"""S17.2 native admission, fixed release and query checks."""

import json
from copy import deepcopy
from functools import partial

import pytest
import yaml
from native_adp_helpers import (
    MAPPING,
    MODEL,
    ONTOLOGY,
    REVIEW,
    commit_adp,
    data,
    native_files,
    prepare,
)
from sqlalchemy import select
from test_join_proofs import JOIN, approve, commit, ledger, release, report
from test_mapping_physical import _tables
from test_zone_b_publication import BASE, pull
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.query import validation
from semantica_agent.modules.query.execution import Execution
from semantica_agent.modules.semantics.dependencies import link_dependencies
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.native import validate_tree
from semantica_agent.modules.semantics.physical import check_physical
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.snapshot_store import publish

# These mapping fixtures intentionally have no live warehouse catalog.
validate = partial(validation.validate, allow_manifest_fallback=True)

GMV = "metric:air__gmv"
OTHER = "metric:air__other_gmv"
TOTAL = "metric:air__total"


def documents():
    return {f["file_path"]: yaml.safe_load(f["yaml_content"]) for f in native_files()}


def extension(obj):
    return obj["nonportable_extensions"][0]["data"]


def scoped():
    docs = documents()
    model = docs[MODEL]
    other = deepcopy(model["datasets"][0])
    other.update(name="other_orders", source="hive.air_dw.other_orders")
    extension(other["metrics"][0])["ref"] = OTHER
    model["datasets"].append(other)
    total = deepcopy(other["metrics"][0])
    total.update(name="total", expression={"sql": "AGG(orders.gmv) + AGG(other_orders.gmv)"})
    extension(total).update(ref=TOTAL, depends_on_metrics=[GMV, OTHER])
    model["metrics"] = [total]
    return docs


def test_scoped_names():
    docs = scoped()
    assert list(validate_tree(docs, "warehouse")) == []
    docs[MODEL]["metrics"][0]["expression"]["sql"] = "AGG(other_orders.other_gmv)"
    path, field, reason = next(validate_tree(docs, "warehouse"))
    assert (path, field) == (MODEL, "metrics[0].expression.sql")
    assert "other_orders.other_gmv" in reason


def files(docs):
    return [dict(operation="create", file_path=p, structured_doc=d) for p, d in docs.items()]


def vendor(**kwargs):
    return [dict(vendor_name="SEMANTICA", data=dict(schema_version=1, **kwargs))]


def prepare_tables(warehouse, *, routes=False, include_day=False):
    client, gateway, factory, root = warehouse
    gateway.tables_rows = [
        {
            **gateway.tables_rows[0],
            "table_id": 101 + i,
            "table_name": table,
            "column_name": column,
            "seq_no": j,
            "data_type": "BIGINT" if column in ("paid_cny", "cost_cny") else "STRING",
            "grain": ["order_no"],
        }
        for i, table in enumerate(
            ["eligible_orders"] if routes else ["eligible_orders", "other_orders"]
        )
        for j, column in enumerate(
            ["order_no", "paid_cny", "client_os"]
            + (["day_num"] if include_day else [])
            + (["departure_code", "arrival_code", "day_num", "cost_cny"] if routes else []),
            1,
        )
    ]
    batch = pull(client)
    with factory() as session:
        row = session.get(DtbPullBatch, batch["batch_id"])
        tables = list(
            session.scalars(
                select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == row.batch_id)
            )
        )
        publish(root, json.loads(row.manifest_json), tables)
    data(client.post(BASE + "/batches/" + batch["batch_id"] + "/confirm-import"))


SELECT = "SELECT SUM(paid_cny) FROM hive.air_dw.eligible_orders"
ANDROID = "segment:air__android"
DEPART = "binding:air__departure"
ARRIVE = "binding:air__arrival"
CONCEPT = "concept:air__order_code"


AIRPORT = "concept:air__airport"


def roles():
    docs = documents()
    docs[ONTOLOGY]["ontology"].append(
        dict(
            concept="Airport",
            description="机场代码",
            type="ValueType",
            extends=["String"],
            annotations={"semantica": dict(schema_version=1, ref=AIRPORT, display_name="机场")},
        )
    )
    ds = docs[MODEL]["datasets"][0]
    ds["nonportable_extensions"] = vendor(grain=["order_code"])
    for field, column in [
        ("departure", "departure_code"),
        ("arrival", "arrival_code"),
        ("day_num", "day_num"),
    ]:
        ds["fields"].append(dict(name=field, expression={"sql": column}))
    mapping = docs[MAPPING]
    root = extension(mapping)
    predicate = "os_type = 'Android'"
    root["segments"] = [
        dict(ref=ANDROID, dataset="orders", display_name="安卓", filter_predicate=predicate)
    ]
    for role, ref in [("departure", DEPART), ("arrival", ARRIVE)]:
        field = "orders." + role
        root["bindings"].append(
            dict(
                ref=ref,
                concept_ref=AIRPORT,
                fields=[field],
                role_alias=role,
                filter_predicate=predicate,
            )
        )
        mapping["concept_mappings"].append(
            dict(concept="Airport", object_mappings=[dict(expression=field)])
        )
    extension(ds["metrics"][0]).update(
        supported_dimensions=[AIRPORT],
        dimension_roles={AIRPORT: "departure"},
        required_filters=["day_num BETWEEN :start_day AND :end_day"],
        unit="元",
        approval_policy="manual_required",
    )
    return docs


def test_separate_selection_and_date_window(warehouse):
    docs = roles()
    docs[MODEL]["datasets"][0]["metrics"][0]["expression"]["nonportable_dialects"] = [
        dict(dialect="Doris", expression="sum(pay_amount)")
    ]
    prepare_tables(warehouse, routes=True)
    client, gateway, *_ = warehouse
    preview = data(
        client.post("/api/v1/knowledge/proj_dw/zone-c/validate-batch", json={"files": files(docs)})
    )
    rows = {r["ref"]: r for r in preview["impact_summary"]["scoped_assets"]}
    assert rows[GMV]["scope"] == "air_order.orders.gmv"
    assert "安卓" in rows[ANDROID]["detail"] and "departure" in rows[DEPART]["detail"]
    commit_adp(client, files(docs))
    view = release(warehouse)().manifest
    before = len(gateway.submit_calls)
    sql = SELECT + " WHERE client_os = 'Android' AND day_num BETWEEN '20260101' AND '20260131'"
    for dialect in ["Doris", "Presto"]:
        assert not validate(view, sql.split(" AND day_num")[0], dialect, {GMV, ANDROID})[0]["valid"]
        result, refs = validate(view, sql, dialect, {GMV, ANDROID})
        assert result["valid"], result
        assert ANDROID in refs and DEPART not in refs
        grouped = sql + " GROUP BY departure_code"
        assert not validate(view, sql, dialect, {GMV, DEPART})[0]["valid"]
        role_sql = (
            "SELECT departure_code FROM hive.air_dw.eligible_orders WHERE client_os = 'Android'"
        )
        assert validate(view, role_sql, dialect, {DEPART})[0]["valid"]
        for wrong in [
            role_sql.replace("departure_code", "arrival_code") + " GROUP BY arrival_code",
            role_sql + " GROUP BY departure_code, arrival_code",
            role_sql + " AND arrival_code = 'SZX'",
        ]:
            assert not validate(view, wrong, dialect, {DEPART})[0]["valid"]
        assert not validate(view, role_sql + " GROUP BY departure_code", dialect, {ANDROID})[0][
            "valid"
        ]
        result, refs = validate(view, grouped, dialect, {GMV, DEPART, ANDROID})
        assert result["valid"] and {GMV, DEPART, ANDROID} <= set(refs), result
        detail = result["checks"]["catalog_schema"]["detail"]
        assert all(
            key in detail
            for key in [
                DEPART + ".filter_predicate",
                ANDROID + ".filter_predicate",
                GMV + ".required_filters[0]",
            ]
        )
        assert validate(view, grouped, dialect, {GMV, DEPART})[0]["valid"]
        assert not validate(view, grouped, dialect, {GMV, ANDROID})[0]["valid"]
        for query, selected in [
            (sql, {GMV, ARRIVE}),
            (sql.replace("20260131", "20260230"), {GMV}),
            (sql.replace("Android", "iOS"), {GMV, DEPART}),
            (sql.replace("Android", "iOS"), {GMV, ANDROID}),
        ]:
            assert not validate(view, query, dialect, selected)[0]["valid"]
    assert len(gateway.submit_calls) == before


def approved_pair(warehouse):
    prepare_tables(warehouse)
    docs = scoped()
    model = docs[MODEL]
    model["datasets"][0]["fields"][2]["expression"]["nonportable_dialects"] = [
        dict(dialect="Presto", expression="order_no")
    ]
    for ds in model["datasets"]:
        ds["nonportable_extensions"] = vendor(grain=["order_code"])
        extension(ds["metrics"][0])["supported_dimensions"] = [CONCEPT]
    extension(model["metrics"][0])["supported_dimensions"] = [CONCEPT]
    docs[MAPPING]["concept_mappings"].append(
        dict(concept="OrderCode", object_mappings=[dict(expression="other_orders.order_code")])
    )
    extension(docs[MAPPING])["bindings"].append(
        dict(ref="binding:air__other", concept_ref=CONCEPT, fields=["other_orders.order_code"])
    )
    model["relationships"] = [
        {
            "name": "pair",
            "from": "orders",
            "to": "other_orders",
            "from_columns": ["order_code"],
            "to_columns": ["order_code"],
            "nonportable_extensions": vendor(ref=JOIN, is_default_join=True),
        }
    ]
    client = warehouse[0]
    commit_adp(client, files(docs))
    assert not ledger(client)[JOIN]["sql_eligible"]
    digest = report(client)
    extension(model["relationships"][0])["quality_report_sha256"] = digest
    proposal = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="关联审批",
                files=[dict(operation="update", file_path=MODEL, structured_doc=model)],
            ),
        )
    )
    data(approve(client, proposal))
    data(commit(client, proposal))
    return release(warehouse), proposal, digest


PAIR_SQL = (
    "SELECT a.v + b.v FROM (SELECT order_no, SUM(paid_cny) AS v "
    "FROM hive.air_dw.eligible_orders GROUP BY order_no) a JOIN "
    "(SELECT order_no, SUM(paid_cny) AS v FROM hive.air_dw.other_orders "
    "GROUP BY order_no) b ON a.order_no=b.order_no"
)


def test_release_and_revocable_proof(warehouse):
    client = warehouse[0]
    read, proposal, digest = approved_pair(warehouse)
    view = read().manifest
    index = view["metric_index"]
    assert index["model"]["air_order.total"] == TOTAL
    assert index["by_ref"][OTHER] == ["dataset", "air_order.other_orders.gmv"]
    sql = PAIR_SQL
    result, refs = validate(view, sql, "Doris", {TOTAL})
    assert result["valid"], result
    assert {GMV, OTHER, TOTAL, JOIN} <= set(refs)
    for statement, ref in (
        (SELECT, OTHER),
        (sql.replace("a.order_no=b.order_no", "a.v=b.v"), TOTAL),
        (sql.replace(" GROUP BY order_no", "", 1), TOTAL),
        (sql.replace(" GROUP BY order_no", ""), TOTAL),
    ):
        assert statement != sql
        assert not validate(view, statement, "Doris", {ref})[0]["valid"]
    assert view["evidence"]["field:air_order.orders.os_type"]["payload"]["blocked_dialects"] == [
        "presto"
    ]
    from native_query_helpers import pair_message

    base = pair_message(client)
    summary = data(client.post(base + "/revalidate-sql", json=dict(sql=sql, dialect="Doris")))[
        "plan_summary"
    ]
    data(
        client.post(
            REVIEW + "/items/" + proposal["proposal_id"] + "/revoke-join",
            json=dict(revision=1, ref=JOIN, report_sha256=digest, reason="重复键"),
        )
    )
    before_submit = len(warehouse[1].submit_calls)
    import secrets

    from test_query_sample import KEY

    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    queued = data(
        client.post(
            base + "/execute-query", json=dict(version=summary["version"], sha256=summary["sha256"])
        )
    )
    assert queued["status"] == "queued"
    assert len(warehouse[1].submit_calls) == before_submit
    with warehouse[2]() as db:
        assert db.scalars(select(Execution)).one().query_exec_id == queued["query_exec_id"]
    revoked = read().manifest
    assert revoked["evidence"][JOIN]["sql_eligible"]
    assert revoked["evidence"][TOTAL]["sql_eligible"]
    assert validate(revoked, sql, "Doris", {TOTAL})[0]["valid"]


def test_model_namespaces_and_release_index(warehouse):
    docs = documents()
    second = deepcopy(docs[MODEL])
    second["name"] = "rail"
    metric = second["datasets"][0]["metrics"][0]
    extension(metric)["ref"] = OTHER
    metric["expression"]["nonportable_dialects"] = [
        dict(dialect="Presto", expression="SUM(missing)")
    ]
    docs["semantic_models/rail.semantic_model.yaml"] = second
    docs["ontology/rail.ontology.yaml"] = yaml.safe_load(
        yaml.safe_dump(docs[ONTOLOGY]).replace("air", "rail")
    )
    docs["mappings/rail.mapping.yaml"] = yaml.safe_load(
        yaml.safe_dump(docs[MAPPING]).replace("air_order", "rail").replace("air", "rail")
    )
    prepare(warehouse)
    commit_adp(warehouse[0], files(docs))
    view = release(warehouse)().manifest
    result, refs = validate(view, SELECT, "Doris", {OTHER})
    assert (
        result["valid"] and "dataset:rail.orders" in refs and "dataset:air_order.orders" not in refs
    )
    assert not validate(view, SELECT, "Presto", {OTHER})[0]["valid"]
    assert validate(view, SELECT, "Presto", {GMV})[0]["valid"]
    assert not validate(view, SELECT, "Doris", {GMV, OTHER})[0]["valid"]
    view["metric_index"]["dataset"]["rail.orders.gmv"] = GMV
    assert not validate(view, SELECT, "Doris", {OTHER})[0]["valid"]


@pytest.mark.parametrize("reverse", (True, False))
def test_dialect_tokens_before_normalization(warehouse, reverse):
    docs = documents()
    metric = docs[MODEL]["datasets"][0]["metrics"][0]
    metric["expression"] = dict(
        sql="COALESCE(SUM(pay_amount), 0)",
        nonportable_dialects=[
            dict(dialect="Presto", expression="NVL(SUM(pay_amount), 0)"),
            dict(dialect="Doris", expression="IFNULL(SUM(pay_amount), 0)"),
        ],
    )
    if reverse:
        metric["expression"]["nonportable_dialects"].reverse()
    assert not list(validate_tree(docs, "warehouse"))
    assert build_assets(docs)[GMV].payload["blocked_dialects"] == ["presto"]
    prepare(warehouse)
    commit_adp(warehouse[0], files(docs))
    view = release(warehouse)().manifest
    query = SELECT.replace("SUM(paid_cny)", "COALESCE(SUM(paid_cny), 0)")
    assert validate(view, query, "Doris", {GMV})[0]["valid"]
    assert not validate(view, query, "Presto", {GMV})[0]["valid"]
    metric["expression"]["sql"] = "NVL(SUM(pay_amount), 0)"
    assert "方言函数" in next(validate_tree(docs, "warehouse"))[2]


def test_role_reordering_and_bad_targets():
    docs = roles()
    mapping = docs[MAPPING]
    before = build_assets(docs)
    mapping["concept_mappings"].reverse()
    extension(mapping)["bindings"].reverse()
    assert not list(validate_tree(docs, "warehouse"))
    assert before == build_assets(docs)
    for key, value in [
        ("role_alias", "departure"),
        ("fields", ["wrong.os_type"]),
        ("relationship_path", ["wrong"]),
        ("filter_predicate", "missing = 'other'"),
    ]:
        changed = deepcopy(docs)
        extension(changed[MAPPING])["bindings"][0][key] = value
        assert next(validate_tree(changed, "warehouse"))[0] == MAPPING
    extension(mapping)["segments"][0]["filter_predicate"] = "orders.os_type = 'Android'"
    assert "segments" in next(validate_tree(docs, "warehouse"))[1]
    for bad in [
        dict(dimension_roles={AIRPORT: "unbound"}),
        dict(dimension_roles={}),
        dict(unsupported_dimensions=[AIRPORT]),
        dict(required_filters=["order_code BETWEEN :end_day AND :start_day"]),
        dict(approval_policy="automatic"),
    ]:
        changed = roles()
        extension(changed[MODEL]["datasets"][0]["metrics"][0]).update(bad)
        assert next(validate_tree(changed, "warehouse"))[0] == MODEL


def test_entity_referents_and_composite_order(warehouse):
    docs = documents()
    concepts = docs[ONTOLOGY]["ontology"]
    concepts.append(
        dict(
            concepts[0],
            concept="Channel",
            annotations={
                "semantica": dict(schema_version=1, ref="concept:air__channel", display_name="渠道")
            },
        )
    )
    keys = ["code", "channel"]
    fields = ["orders.order_code", "orders.os_type"]
    relations = [
        dict(
            name=k,
            roles=[dict(concept=c)],
            verbalizes=["业务标识"],
            annotations={"semantica": dict(schema_version=1, type="identified-by")},
        )
        for k, c in zip(keys, ["OrderCode", "Channel"], strict=True)
    ]
    concepts.append(
        dict(
            concept="Ticket",
            type="EntityType",
            description="客票",
            identify_by=keys,
            relationships=relations,
            annotations={
                "semantica": dict(schema_version=1, ref="concept:air__ticket", display_name="机票")
            },
        )
    )
    mapping = docs[MAPPING]
    target = dict(
        referent_mappings=[
            dict(relationship=k, expression=f) for k, f in zip(keys, fields, strict=True)
        ]
    )
    mapping["concept_mappings"].append(dict(concept="Ticket", object_mappings=[target]))
    binding = dict(
        ref="binding:air__ticket",
        concept_ref="concept:air__ticket",
        fields=fields,
        relationship_path=keys,
        composite_keys=["order_code", "os_type"],
    )
    extension(mapping)["bindings"].append(binding)
    assert not list(validate_tree(docs, "warehouse"))
    docs[MODEL]["datasets"][0]["nonportable_extensions"] = vendor(grain=["order_code"])
    assets = build_assets(docs)
    check_physical(assets, tables(docs), {})
    assert assets[binding["ref"]].sql_eligible, assets[binding["ref"]].issues
    duplicate = deepcopy(docs)
    duplicate[MODEL]["datasets"][0]["fields"][2]["expression"]["sql"] = "order_no"
    broken = build_assets(duplicate)
    check_physical(broken, tables(duplicate), {})
    rejected = broken[binding["ref"]]
    assert not rejected.sql_eligible and "复合键物理列不能重复" in rejected.issues
    prepare_tables(warehouse, routes=True)
    commit_adp(warehouse[0], files(docs))
    view = release(warehouse)().manifest
    selected = {binding["ref"]}
    sql = "SELECT order_no FROM hive.air_dw.eligible_orders GROUP BY order_no"
    assert validate(view, sql + ", client_os", "Doris", selected)[0]["valid"]
    assert not validate(view, sql, "Doris", selected)[0]["valid"]
    view["evidence"]["field:air_order.orders.os_type"]["column"] = "order_no"
    assert "复合键物理列不能重复" in validate(view, sql, "Doris", selected)[0]["errors"]
    for bad in [
        dict(fields=fields[::-1]),
        dict(composite_keys=["os_type"]),
        dict(relationship_path=keys[::-1]),
    ]:
        extension(mapping)["bindings"][-1] = binding | bad
        errors = list(validate_tree(docs, "warehouse"))
        assert errors and "bindings" in errors[0][1], bad
    extension(mapping)["bindings"][-1] = binding
    target["referent_mappings"].reverse()
    assert "标识" in next(validate_tree(docs, "warehouse"))[2]


def tables(docs, partition=False):
    return _tables(
        [
            dict(
                table_name=ds["source"],
                column_name=name,
                seq_no=i,
                data_type="BIGINT" if name in ("paid_cny", "cost_cny") else "STRING",
                grain=["order_no"],
                partition_column_list=["client_os"] if partition else [],
            )
            for ds in docs[MODEL]["datasets"]
            for i, name in enumerate(("order_no", "paid_cny", "client_os", "cost_cny"), 1)
        ]
    )


def test_physical_partition_direction_grain_and_default():
    docs = scoped()
    for ds in docs[MODEL]["datasets"]:
        ds["nonportable_extensions"] = vendor(grain=["order_code"])
    pair = {"from": "os_type", "to": "os_type"}
    join = {
        "name": "pair",
        "from": "orders",
        "to": "other_orders",
        "from_columns": ["order_code"],
        "to_columns": ["order_code"],
        "nonportable_extensions": vendor(ref=JOIN, is_default_join=True, partition_alignment=pair),
    }
    docs[MODEL]["relationships"] = [join]
    snapshots = tables(docs, True)
    for case in (
        "ok",
        "wrong_grain",
        "fanout",
        "unaligned",
        "duplicate_default",
        "not_default",
        "missing_column",
    ):
        changed = deepcopy(docs)
        model = changed[MODEL]
        rel = model["relationships"][0]
        if case == "wrong_grain":
            extension(model["datasets"][1])["grain"] = ["pay_amount"]
        elif case == "fanout":
            rel["cardinality"] = "OneToMany"
        elif case == "unaligned":
            del extension(rel)["partition_alignment"]
        elif case == "duplicate_default":
            model["relationships"].append(
                dict(
                    join,
                    name="second",
                    nonportable_extensions=vendor(
                        ref="join:air__second", is_default_join=True, partition_alignment=pair
                    ),
                )
            )
        elif case == "not_default":
            extension(rel)["is_default_join"] = False
        elif case == "missing_column":
            model["datasets"][1]["fields"][0]["expression"]["sql"] = "missing"
        assert not list(validate_tree(changed, "warehouse"))
        assets = build_assets(changed)
        reached = []
        check_physical(assets, snapshots, {}, verify_join=reached.append)
        assert [j.ref for j in reached] == ([JOIN] if case == "ok" else []), (
            case,
            assets[JOIN].issues,
        )
    docs[MODEL]["datasets"][0]["primary_key"] = ["order_code"]
    assert "primary_key" in next(validate_tree(docs, "warehouse"))[1]


def derived():
    docs = documents()
    model = docs[MODEL]
    ds = model["datasets"][0]
    ds["nonportable_extensions"] = vendor(grain=["order_code"])
    profit = deepcopy(ds["metrics"][0])
    profit["name"] = "profit"
    ds["fields"].append(dict(name="cost", expression={"sql": "cost_cny"}))
    profit["expression"]["sql"] = "SUM(pay_amount) - SUM(cost)"
    extension(profit)["ref"] = "metric:air__profit"
    ds["metrics"].append(profit)
    rate = "ROUND(AGG(orders.profit) / NULLIF(AGG(orders.gmv), 0), 2)"
    model["metrics"] = [
        dict(
            name="rate",
            expression={"sql": rate},
            nonportable_extensions=vendor(
                ref="metric:air__rate", depends_on_metrics=["metric:air__profit", GMV]
            ),
        ),
        dict(
            name="percent",
            expression={"sql": rate + " * 100"},
            nonportable_extensions=vendor(ref=TOTAL, depends_on_metrics=["metric:air__rate"]),
        ),
    ]
    return docs


def test_multilevel_review_and_revalidation(warehouse):
    docs = derived()
    prepare_tables(warehouse, routes=True)
    client = warehouse[0]
    cycle = deepcopy(docs)
    extension(cycle[MODEL]["metrics"][0])["depends_on_metrics"] = [TOTAL]
    rejected = data(
        client.post("/api/v1/knowledge/proj_dw/zone-c/validate-batch", json={"files": files(cycle)})
    )
    assert not rejected["valid"] and "成环" in rejected["issues"][0]["message"]
    assert (
        client.post(
            REVIEW + "/proposals", json=dict(title="非法依赖环", files=files(cycle))
        ).status_code
        == 422
    )
    bad = deepcopy(docs)
    bad[MODEL]["metrics"][1]["expression"]["sql"] = "AGG(orders.profit) / AGG(orders.gmv) * 100"
    preview = data(
        client.post("/api/v1/knowledge/proj_dw/zone-c/validate-batch", json={"files": files(bad)})
    )
    assert preview["valid"], preview
    (candidate,) = preview["impact_summary"]["pending_expansions"]
    assert candidate["ref"] == TOTAL and candidate["depends_on_metrics"] == ["metric:air__rate"]
    assert "舍入" in candidate["reason"]
    assert list(validate_tree(bad, "warehouse"))
    proposal = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="派生留审",
                files=files(bad),
                preview_manifest_sha256=preview["manifest_sha256"],
            ),
        )
    )
    endpoint = REVIEW + "/items/" + proposal["proposal_id"]
    for revision in [1, 2]:
        (item,) = proposal["pending_items"]
        assert item["required"] and item["status"] == "UNRESOLVED"
        assert item["target_ref"] == TOTAL and item["description"] == candidate["reason"]
        assert item["depends_on_metrics"] == candidate["depends_on_metrics"]
        denied = client.post(
            endpoint + "/decide",
            json=dict(
                action="approve",
                expected_revision=revision,
                expected_manifest_sha256=proposal["manifest_sha256"],
                expected_evidence_sha256=proposal["evidence_sha256"],
            ),
        )
        assert (
            denied.status_code == 409
            and denied.json()["code"] == "DISTILL_BLOCKING_ITEMS_UNRESOLVED"
        ), denied.text
        if revision == 1:
            proposal = data(
                client.patch(
                    endpoint + "/draft",
                    json=dict(
                        expected_revision=1,
                        pending_items=[dict(item, status="RESOLVED", resolution_note="手动标记")],
                    ),
                )
            )
    reset = data(client.post(endpoint + "/reset-draft", json=dict(expected_revision=2)))
    (reset_item,) = reset["pending_items"]
    assert reset_item["required"] and reset_item["status"] == "UNRESOLVED"
    assert reset_item["depends_on_metrics"] == candidate["depends_on_metrics"]
    fixed = data(
        client.patch(endpoint + "/draft", json=dict(expected_revision=3, files=files(docs)))
    )
    assert not fixed["pending_items"]
    data(
        client.post(
            endpoint + "/decide",
            json=dict(
                action="approve",
                expected_revision=4,
                expected_manifest_sha256=fixed["manifest_sha256"],
                expected_evidence_sha256=fixed["evidence_sha256"],
            ),
        )
    )
    data(
        client.post(
            "/api/v1/knowledge/proj_dw/zone-c/commits",
            json=dict(proposal_id=proposal["proposal_id"], revision=4),
        )
    )
    view = release(warehouse)().manifest
    sql = (
        "SELECT ROUND((SUM(paid_cny) - SUM(cost_cny)) / NULLIF(SUM(paid_cny), 0), 2) "
        "* 100 FROM hive.air_dw.eligible_orders"
    )
    result, refs = validate(view, sql, "Doris", {TOTAL})
    assert result["valid"] and "metric:air__rate" in refs, result
    assert not validate(view, sql.replace(", 2)", ", 1)"), "Doris", {TOTAL})[0]["valid"]
    view["quarantine"]["metric:air__rate"] = ["待复核"]
    assert validate(view, sql, "Doris", {TOTAL})[0]["valid"]
    view["quarantine"]["metric:air__rate"] = ["项目来源已撤回"]
    assert not validate(view, sql, "Doris", {TOTAL})[0]["valid"]


def test_exact_expansion_preserves_business_and_formula_dependencies():
    docs = derived()
    assert not list(validate_tree(docs, "warehouse"))
    items = build_assets(docs)
    check_physical(items, tables(docs), {})
    link_dependencies(items)
    assert items[TOTAL].sql_eligible
    assert {GMV, "metric:air__profit", "metric:air__rate"} <= set(items[TOTAL].sources)
    assert TOTAL in items[GMV].affected_metrics
    docs[MODEL]["datasets"][0]["metrics"].pop()
    assert "profit" in next(validate_tree(docs, "warehouse"))[2]


@pytest.mark.parametrize(
    "case",
    [
        "cycle",
        "pending",
        "model",
        "cross",
        "round",
        "null",
        "filters",
        "extra",
        "variant",
        "grain",
        "missing",
    ],
)
def test_reject_unproven_expansion(case):
    docs = derived()
    model = docs[MODEL]
    rate, percent = model["metrics"]
    expr = percent["expression"]
    if case == "cycle":
        extension(rate)["depends_on_metrics"] = [TOTAL]
    elif case == "pending":
        extension(percent)["depends_on_metrics"] = ["metric:air__pending"]
    elif case == "filters":
        extension(model["datasets"][0]["metrics"][0])["required_filters"] = ["os_type = 'Android'"]
    elif case == "variant":
        extension(model["datasets"][0]["metrics"][0])["metric_variants"] = [
            dict(name="含税", sql="SUM(pay_amount)")
        ]
    elif case == "grain":
        del model["datasets"][0]["nonportable_extensions"]
    elif case == "missing":
        del expr["sql"]
        expr["nonportable_dialects"] = [dict(dialect="doris", expression="AGG(orders.gmv)")]
    else:
        expr["sql"] = {
            "model": "AGG(rate)",
            "cross": "AGG(rail.orders.gmv)",
            "round": expr["sql"].replace(", 2)", ", 1)"),
            "null": expr["sql"].replace("NULLIF", "COALESCE"),
            "extra": expr["sql"] + " + AGG(orders.gmv)",
        }[case]
    errors = list(validate_tree(docs, "warehouse"))
    assert errors, case
    path, field, reason = errors[0]
    assert path == MODEL and "metrics" in field
    if case in {"round", "null", "filters", "variant", "extra", "grain"}:
        assert "留审" in reason
    else:
        assert "留审" not in reason
