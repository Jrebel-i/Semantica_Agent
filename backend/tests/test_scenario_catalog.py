"""S15.2 public queries against real project repositories and confirmed S04 evidence."""

from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version
from test_zone_c_git_commit import _air_docs, _seed_user_headers

from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline

PATH = "scenarios/air/adp.yaml"
KB = "/api/v1/knowledge/proj_kb/zone-c/entities/scenarios"
DW = KB.replace("proj_kb", "proj_air")
BASE = """layer: scenario
template_version: 1
scenarios:
  - ref: scenario:air__adp
    display_name: 机票 ADP
    description: 机票业务
    ai_context: {synonyms: [票务], examples: [昨日成交如何？]}
"""
RATIO = "metric:air__refund_ticket_ratio"
SALES = "metric:air__net_sales_amt"
AIR = (
    BASE
    + f"""    metric_groups:
      - name: 经营
        metrics: [{RATIO}, {SALES}]
      - name: 财务
        metrics: [{SALES}]
    overview_metrics: [{SALES}, {RATIO}]
  - ref: scenario:air__market
    display_name: 大盘
    description: 全量成交
    metric_groups: [{{name: 经营, metrics: [{SALES}]}}]
"""
)


def commit(client, settings, project, path, content):
    return commit_zone_c_file_baseline(
        client.app.state.engine,
        project,
        file_path=path,
        yaml_content=content,
        actor_user_id="maintainer",
        zone_c_git_root=settings.resolved_zone_c_git_root,
    ).commit_sha


def read(client, url, **params):
    response = client.get(url, params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def warehouse(client, settings):
    assert (
        client.post(
            "/api/v1/projects",
            json=dict(id="proj_air", name="机票", type="warehouse", initial_members=[]),
        ).status_code
        == 201
    )
    for path, content in _air_docs().items():
        commit(client, settings, "proj_air", path, content)
    return commit(client, settings, "proj_air", PATH, AIR)


def test_pinned_search_reverse_lookup_counts_and_derived_mapping(kb):
    client, settings = kb
    assert read(client, KB)["items"]["total"] == 0
    sha = warehouse(client, settings)
    page = read(client, DW, target_ref=SALES, page_size=1, page=2)
    assert page["items"]["total"] == 2 and page["items"]["items"][0]["display_name"] == "大盘"
    for q in ["票务", "adp", "air__adp"]:
        page = read(client, DW, search=q)
        assert page["items"]["total"] == 1
    assert page["commit_sha"] == sha
    adp = page["items"]["items"][0]
    assert adp["metric_count"] == 2
    assert [m["ref"] for m in adp["overview"]] == [SALES, RATIO]
    assert adp["groups"][0]["metrics"][0]["tables"] == ["hive.air_dw.dws_air_ticket_sales_1d"]
    mapping = "mappings/air.mapping.yaml"
    commit(
        client,
        settings,
        "proj_air",
        mapping,
        _air_docs()[mapping].replace("dws_air_ticket_sales_1d", "sales_new"),
    )
    assert "sales_new" in str(read(client, DW))
    assert "sales_new" not in str(read(client, DW, commit_sha=sha, scenario_ref=adp["ref"]))
    assert client.get(KB, params=dict(commit_sha=sha)).status_code == 404
    assert client.get(DW, params=dict(commit_sha="HEAD")).status_code == 404
    assert client.get(DW, params=dict(scenario_ref="scenario:air__missing")).status_code == 404
    assert read(client, DW, search="找不到")["items"]["total"] == 0
    viewer = _seed_user_headers(settings, user_id="usr_limited", username="limited", role_id="user")
    denied = client.get(DW, headers=viewer, params=dict(target_ref=SALES))
    assert denied.status_code == 403 and "机票" not in denied.text and SALES not in denied.text


def seed_reading(client, settings):
    task = publish_version(client, settings)
    path = "ontology/air.yaml"
    commit(client, settings, "proj_kb", path, _air_docs()[path])
    commit(
        client,
        settings,
        "proj_kb",
        PATH,
        BASE
        + f"""    concept_refs: [concept:air__carrier_code]
    document_refs: [{{doc_id: {task["doc_id"]}}}]
""",
    )
    return task


def test_snapshot_is_verified_and_withdrawal_removes_both_directions(kb):
    client, settings = kb
    task = seed_reading(client, settings)
    doc = task["doc_id"]
    old = read(client, KB, target_ref="concept:air__carrier_code")
    assert old["items"]["total"] == 1 and "hive." not in str(old)
    pin = dict(commit_sha=old["commit_sha"], a_snapshot_ref=old["a_snapshot_ref"])
    second = publish_version(client, settings, "第二版")
    assert second["version_id"] in str(read(client, KB))
    assert read(client, KB, doc_id=doc, **pin) == old
    assert read(client, KB, doc_id=doc, version_id=task["version_id"]) == old
    assert read(client, KB, doc_id=doc, version_id="absent")["items"]["total"] == 0
    assert task["version_id"] in str(old)
    assert (
        client.get(KB, params=dict(a_snapshot_ref=pin["a_snapshot_ref"] + "0")).status_code == 404
    )
    assert (
        client.patch(
            "/api/v1/knowledge/proj_kb/zone-a/documents/" + doc + "/flags",
            json={"is_deprecated": True},
        ).status_code
        == 200
    )
    missing = read(client, KB, **pin)["items"]["items"][0]
    assert missing["unavailable"] and missing["documents"] == []
    assert doc not in str(missing) and task["version_id"] not in str(missing)
    assert read(client, KB, doc_id=doc, **pin)["items"]["total"] == 0


def test_filters_and_pages_before_reading_snapshots(kb, monkeypatch):
    from test_document_snapshots import confirm, stage

    from semantica_agent.modules.documents import snapshots

    client, settings = kb
    first = seed_reading(client, settings)["doc_id"]
    other = confirm(client, settings, stage(client, filename="other.md"))["doc_id"]
    commit(
        client,
        settings,
        "proj_kb",
        "scenarios/air/other.yaml",
        BASE.replace("air__adp", "air__other") + f"    document_refs: [{{doc_id: {other}}}]\n",
    )
    reads = []
    original = snapshots.verified_payload

    def track(session, project_id, doc_id, version_id, digest):
        reads.append(doc_id)
        return original(session, project_id, doc_id, version_id, digest)

    monkeypatch.setattr(snapshots, "verified_payload", track)
    assert read(client, KB, page_size=1)["items"]["total"] == 2
    assert reads == [first]
    reads.clear()
    assert read(client, KB, search="air__other")["items"]["total"] == 1
    assert reads == [other]
    reads.clear()
    assert read(client, KB, doc_id=first, page=2, page_size=1)["items"]["total"] == 1
    assert reads == [first]


def test_reverse_distinguishes_broken_visible_evidence_from_hidden(kb):
    client, settings = kb
    task = seed_reading(client, settings)
    doc = task["doc_id"]
    version = task["version_id"]
    settings.resolved_zone_a_snapshot_root.rename(
        settings.resolved_zone_a_snapshot_root.with_name("offline")
    )
    assert read(client, KB)["items"]["items"][0]["unavailable"]
    for params in [dict(doc_id=doc), dict(doc_id=doc, version_id=version)]:
        failed = client.get(KB, params=params)
        assert failed.status_code == 409
        assert failed.json()["code"] == "SCENARIO_SOURCE_UNAVAILABLE"
        assert doc not in failed.text and version not in failed.text
    assert read(client, KB, doc_id=doc, version_id="unrelated")["items"]["total"] == 0
    assert (
        client.patch(
            "/api/v1/knowledge/proj_kb/zone-a/documents/" + doc + "/flags",
            json={"is_deprecated": True},
        ).status_code
        == 200
    )
    assert read(client, KB, doc_id=doc, version_id=version)["items"]["total"] == 0


def test_partial_dependency_failure_retains_only_known_tables():
    from semantica_agent.modules.semantics.catalog import _detail
    from semantica_agent.modules.semantics.mapping_types import MappingAsset

    def asset(ref, **kwargs):
        return MappingAsset(
            ref=ref, kind=ref.split(":")[0], name=ref, file_path="a", yaml_content="", **kwargs
        )

    assets = {
        RATIO: asset(
            RATIO, payload=dict(description="比例", depends_on_metrics=[SALES, "metric:gone"])
        ),
        SALES: asset(SALES, dataset="sales"),
        "dataset:sales": asset("dataset:sales", table_ref="hive.air.sales"),
    }
    row = _detail(
        dict(ref="scenario:x", display_name="销售", description="", overview_metrics=[RATIO]),
        assets,
        {},
        True,
    )
    assert row.overview[0].tables == ["hive.air.sales"]
    assert row.unavailable
