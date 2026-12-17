"""Scenario membership is indexed from the owning ontology, including historical trees."""

import yaml
from native_adp_helpers import build_release, prepare
from native_air import ONTOLOGY as PATH
from native_air import air_tree, reviewed
from test_document_snapshots import kb as kb
from test_native_knowledge_topics import REF, bind, commit, propose, shared, topic
from test_native_knowledge_topics import sources as sources
from test_native_scenarios_pending import files
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _seed_user_headers

KB = "/api/v1/knowledge/proj_kb/zone-c/entities/scenarios"
DW = KB.replace("proj_kb", "proj_dw")
RATIO = "metric:air__refund_ticket_ratio"
SALES = "metric:air__net_sales_amt"
ADP = "scenario:air__adp"
MARKET = "scenario:air__market"


def scenes(*, warehouse=False, count=1):
    doc = air_tree()[PATH]
    root = {"schema_version": 1}
    doc["annotations"] = {"semantica": root}
    if not warehouse:
        root["pending_metrics"] = [
            dict(
                ref=SALES,
                display_name="机票净销售额",
                business_formula="销售额扣减退款",
                pending_reason="尚无物理来源",
            )
        ]
    members = [RATIO, SALES] if warehouse else [SALES]
    entries = [
        dict(
            ref=ADP,
            display_name="机票 ADP",
            description="机票业务",
            ai_context=dict(synonyms=["票务"], examples=["昨日成交如何？"]),
            metric_groups=[dict(name="经营", metrics=members)],
            overview_metrics=list(reversed(members)),
        ),
        dict(
            ref=MARKET,
            display_name="大盘",
            description="全量成交",
            metric_groups=[dict(name="财务", metrics=[SALES])],
        ),
    ]
    root["scenarios"] = entries[:count]
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)


BASE = scenes()
AIR = scenes(warehouse=True, count=2)


def read(client, url, **params):
    response = client.get(url, params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_pinned_search_reverse_lookup_counts_and_derived_mapping(warehouse):
    from test_build_sources import prepare_warehouse

    client = warehouse[0]
    prepare_warehouse(warehouse)
    assert read(client, DW)["items"]["total"] == 0
    sha = reviewed(client, "proj_dw", {PATH: AIR}, "update")["commit_sha"]
    assert (
        read(client, DW, target_ref=SALES, page_size=1, page=2)["items"]["items"][0]["display_name"]
        == "大盘"
    )
    for term in ("adp", "票务", "机票"):
        page = read(client, DW, search=term)
        assert page["items"]["total"] == 1 and page["commit_sha"] == sha
    adp = page["items"]["items"][0]
    assert adp["metric_count"] == 2 and [m["ref"] for m in adp["overview"]] == [SALES, RATIO]
    assert adp["groups"][0]["metrics"][0]["tables"] == ["hive.air_dw.dws_air_ticket_sales_1d"]
    reviewed(client, "proj_dw", {PATH: AIR.replace("机票业务", "新口径")}, "update")
    assert "新口径" in str(read(client, DW)) and "新口径" not in str(
        read(client, DW, commit_sha=sha, scenario_ref=ADP)
    )
    for args in (dict(commit_sha="HEAD"), dict(scenario_ref="scenario:air__missing")):
        assert client.get(DW, params=args).status_code == 404
    assert read(client, DW, search="找不到")["items"]["total"] == 0
    denied = client.get(
        DW,
        headers=_seed_user_headers(
            client.app.state.settings, user_id="outside", username="outside", role_id="user"
        ),
    )
    assert denied.status_code == 403 and SALES not in denied.text


def test_topic_reverse_lookup_filters_pages_and_live_withdrawal(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    span = sources("结算流程")
    commit(client, propose(client, [*files(shared()), topic()], bind([span])))
    build_release(client)
    page = read(client, DW, target_ref=REF, page_size=1)
    assert page["items"]["total"] == 1 and REF in str(page) and span["doc_id"] not in str(page)
    pin = dict(commit_sha=page["commit_sha"], a_snapshot_ref=page["a_snapshot_ref"])
    assert read(client, DW, target_ref=REF, page=2, page_size=1, **pin)["items"]["items"] == []
    assert client.patch(
        "/api/v1/knowledge/proj_dw/zone-a/documents/" + span["doc_id"] + "/flags",
        json={"is_deprecated": True},
    ).is_success
    assert read(client, DW, target_ref=REF, **pin)["items"]["total"] == 0
    assert REF not in str(read(client, DW, **pin))


def test_partial_dependency_failure_retains_only_known_tables():
    from semantica_agent.modules.semantics.catalog import _detail
    from semantica_agent.modules.semantics.mapping_types import build_assets

    docs = air_tree()
    docs[PATH] = yaml.safe_load(AIR)
    assets = build_assets(docs)
    del assets["metric:air__refund_ticket_cnt"]
    row = _detail(assets[ADP].payload, assets, True)
    assert row.overview[1].tables == ["hive.air_dw.dws_air_ticket_sales_1d"] and row.unavailable
