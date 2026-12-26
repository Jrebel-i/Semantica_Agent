"""S17.3 native ADP scenario, review and publication boundaries."""

from copy import deepcopy

import pytest
import yaml
from native_adp_helpers import (
    JOBS,
    MODEL,
    ONTOLOGY,
    REVIEW,
    ZONE,
    build_release,
    commit_adp,
    data,
    native_files,
    prepare,
)
from test_agent_runners_and_probes import PLAT_LITELLM_SECRET
from test_document_migration import _FakeDualModelClient
from test_document_snapshots import publish_version, put_migration_models
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.builds import diff
from semantica_agent.modules.builds.policy import baseline
from semantica_agent.modules.builds.sources import compile_sources
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.query.mapping import Mapping
from semantica_agent.modules.semantics.dependencies import link_dependencies
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.native import validate_tree

GMV = "metric:air__gmv"
PROFIT = "metric:air__profit"
RATE = "metric:air__profit_rate"
YOY = RATE + "_yoy"
ADP = "scenario:air__adp"
OTHER = "scenario:air__dashboard"


def pending(ref, name, formula, deps):
    return dict(
        ref=ref,
        display_name=name,
        business_formula=formula,
        pending_reason="尚缺结算来源",
        depends_on_metrics=deps,
    )


def tree():
    docs = {f["file_path"]: yaml.safe_load(f["yaml_content"]) for f in native_files()}
    docs[ONTOLOGY]["annotations"] = dict(
        semantica=dict(
            schema_version=1,
            pending_metrics=[
                pending(PROFIT, "利润", "结算收入减去成本", []),
                pending(RATE, "利润率", "利润除以成交金额", [PROFIT, GMV]),
                pending(YOY, "利润率同比", "利润率与去年同期对比", [RATE]),
            ],
            scenarios=[
                dict(
                    ref=ref,
                    display_name=name,
                    description="交易分析",
                    ai_context=dict(synonyms=["机票"], examples=["昨天经营如何？"]),
                    concept_refs=["concept:air__order_code"],
                    metric_groups=[dict(name="经营", metrics=[GMV, RATE])],
                    overview_metrics=[GMV, RATE],
                )
                for ref, name in [(ADP, "机票 ADP"), (OTHER, "大盘")]
            ],
        )
    )
    return docs


def test_native_members_and_reverse_refs():
    docs = tree()
    assert list(validate_tree(docs, "warehouse")) == []
    assets = build_assets(docs)
    link_dependencies(assets)
    assert assets[GMV].reverse_refs == [RATE, ADP, OTHER]
    assert assets[PROFIT].reverse_refs == [RATE]
    assert assets[RATE].reverse_refs == [YOY, ADP, OTHER]
    for ref in (PROFIT, RATE, YOY):
        assert assets[ref].kind == "pending_metric" and not assets[ref].sql_eligible


def root(doc):
    return doc["annotations"]["semantica"]


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r["scenarios"][0].update(overview_metrics=[PROFIT]),
        lambda r: r["scenarios"][0]["metric_groups"][0].update(metrics=["concept:air__order_code"]),
        lambda r: r["scenarios"][0]["metric_groups"][0]["metrics"].append("metric:x__missing"),
        lambda r: r["scenarios"][0].update(unknown=True),
        lambda r: r["pending_metrics"][0].update(depends_on_metrics=[YOY]),
        lambda r: r["pending_metrics"][0].update(depends_on_metrics=["metric:x__missing"]),
        lambda r: r["pending_metrics"][0].update(ref=GMV),
        lambda r: r["pending_metrics"][0].update(business_formula="orders.amount"),
        lambda r: r["pending_metrics"][0].update(
            business_formula="SELECT SUM(paid_cny) FROM orders"
        ),
        lambda r: r["pending_metrics"][0].update(sql_eligible=True),
    ],
)
def test_closed_members(change):
    docs = tree()
    change(root(docs[ONTOLOGY]))
    assert list(validate_tree(docs, "warehouse"))


def files(docs, operation="create"):
    return [dict(file_path=p, structured_doc=d, operation=operation) for p, d in docs.items()]


def decide(client, pid, revision=1):
    proposal = data(client.get(f"{REVIEW}/items/{pid}"))
    return client.post(
        f"{REVIEW}/items/{pid}/decide",
        json=dict(
            action="approve",
            expected_revision=revision,
            expected_manifest_sha256=proposal["manifest_sha256"],
        ),
    )


def commit(client, pid, revision=1):
    data(decide(client, pid, revision))
    return data(client.post(ZONE + "/commits", json=dict(proposal_id=pid, revision=revision)))


def release(warehouse, rid):
    with warehouse[2]() as session:
        return baseline(session, "proj_dw", rid)


def test_create_and_delete_only_scenario(warehouse):
    client = warehouse[0]
    prepare(warehouse)
    commit_adp(client, native_files())
    editor = data(client.get(ZONE + "/scenario-editor"))
    original = editor["ontologies"][ONTOLOGY]
    entry = root(tree()[ONTOLOGY])["scenarios"][0]
    entry["metric_groups"][0]["metrics"] = [GMV]
    entry["overview_metrics"] = [GMV]
    updated = {
        **original,
        "annotations": {"semantica": {"schema_version": 1, "scenarios": [entry]}},
    }
    request = dict(
        file_path=ONTOLOGY,
        operation="create",
        base_commit=editor["base_commit"],
        a_snapshot_ref=editor["a_snapshot_ref"],
        scenario_ref=ADP,
        expected_revision=0,
        structured_doc=updated,
    )
    assert (
        client.post(
            ZONE + "/drafts", json={**request, "file_path": "scenarios/adp.yaml"}
        ).status_code
        == 422
    )
    draft = data(client.post(ZONE + "/drafts", json=request))
    pid = draft["proposal_id"]
    altered = deepcopy(updated)
    altered["ontology"][0]["description"] = "改写概念"
    assert (
        client.patch(
            f"{REVIEW}/items/{pid}/draft",
            json={"expected_revision": 1, "files": files({ONTOLOGY: altered}, "update")},
        ).status_code
        == 422
    )
    request["base_commit"] = commit(client, pid)["commit_sha"]
    request.pop("structured_doc")
    request["operation"] = "delete"
    removal = data(client.post(ZONE + "/drafts", json=request))
    commit(client, removal["proposal_id"])
    result = data(client.get(ZONE + "/scenario-editor"))["ontologies"][ONTOLOGY]
    assert result["ontology"] == original["ontology"] and not root(result)["scenarios"]


def test_cross_domain_and_blocked_derived_metric():
    docs = tree()
    target = root(docs[ONTOLOGY])["scenarios"][0]
    foreign = deepcopy(docs[ONTOLOGY])
    foreign.pop("annotations")
    foreign["name"] = "hotel"
    foreign["ontology"][0]["annotations"]["semantica"]["ref"] = "concept:hotel__order"
    docs["ontology/hotel.ontology.yaml"] = foreign
    target["concept_refs"].append("concept:hotel__order")
    assert not list(validate_tree(docs, "warehouse"))
    for dependency in (PROFIT, RATE, YOY):
        docs[MODEL]["metrics"] = [
            dict(
                name="premature",
                expression={"sql": "AGG(orders.gmv)"},
                nonportable_extensions=[
                    dict(
                        vendor_name="SEMANTICA",
                        data=dict(
                            schema_version=1,
                            ref="metric:air__early",
                            depends_on_metrics=[dependency],
                        ),
                    )
                ],
            )
        ]
        assert "待绑定" in next(validate_tree(docs, "warehouse"))[2]


def test_unassigned_merge_preserves_legacy_duplicates_and_distinct_anchors():
    from semantica_agent.modules.distillation.usecases import (
        EvidenceAnchorInput,
        _merge_unassigned_items,
    )

    old = EvidenceAnchorInput(
        target_ref=PROFIT,
        evidence_id="old",
        doc_id="doc_a",
        version_id="v1",
        start_line=1,
        end_line=3,
        excerpt="相同口径",
    ).model_dump()
    history = [old, dict(reversed(old.items()), evidence_id="legacy")]
    repeat = EvidenceAnchorInput(**dict(old, target_ref="", evidence_id="regenerated"))
    other = EvidenceAnchorInput(**dict(old, excerpt="独立说明", evidence_id="other"))
    variations = dict(
        source_type="manual",
        doc_id="doc_b",
        version_id="v2",
        start_line=2,
        end_line=4,
        excerpt="其他口径",
        scope="退款",
        effective_from="2026-01-01",
        effective_to="2026-12-31",
        authority="财务",
    )
    for field, value in variations.items():
        new = old | {field: value}
        left, right = (EvidenceAnchorInput(**dict(new, evidence_id=k)) for k in ("a", "b"))
        for first, later in ((left, right), (right, left)):
            saved = deepcopy(history)
            batch = [repeat, first, other, later, repeat]
            merged = _merge_unassigned_items(PROFIT, saved, batch)
            assert saved == history and merged == [*history, first.model_dump(), other.model_dump()]
            assert _merge_unassigned_items(PROFIT, merged, batch[::-1]) == merged


@pytest.mark.parametrize(
    "new_evidence",
    [
        {"evidence_refs": ["manual:finance"]},
        {"evidence_items": [dict(source_type="manual", excerpt="已复核退款成本")]},
    ],
    ids=["ref", "item"],
)
def test_unassigned_merge_and_bind(warehouse, new_evidence):
    client = warehouse[0]
    metric = root(tree()[ONTOLOGY])["pending_metrics"][0]
    metric["scope"] = "仅适用于已结算机票，不含测试订单与跨月退票，按出票日汇总，结算日复核。" * 3
    request = dict(
        title="利润",
        source="manual",
        summary="待归属本体",
        decision_rationale="",
        unassigned_metric=metric,
        evidence_items=[dict(source_type="manual", excerpt="已确认收入和成本口径")],
    )
    url = REVIEW + "/proposals"
    initial = request["evidence_items"]
    first = data(client.post(url, json=request | {"evidence_items": initial * 2}))
    pid = first["proposal_id"]
    assert first["current_revision"] == 1
    assert len(first["evidence_items"]) == 1
    assert first["files"] == [] and first["impact_summary"]["unassigned_metric"] == metric

    def replay(frozen, **evidence):
        linked = data(client.post(url, json=request | evidence))
        for field in (
            "proposal_id",
            "current_revision",
            "status",
            "files",
            "evidence_sha256",
            "evidence_refs",
            "evidence_items",
        ):
            assert linked[field] == frozen[field], field

    replay(first)
    repeated = {k: values * 2 for k, values in new_evidence.items()}
    repeated["evidence_items"] = initial + repeated.get("evidence_items", [])
    merged = data(client.post(url, json=request | repeated))
    assert merged["proposal_id"] == pid and merged["current_revision"] == 2
    assert merged["evidence_refs"] == new_evidence.get("evidence_refs", [])
    assert merged["evidence_items"][:1] == first["evidence_items"]
    items = initial + new_evidence.get("evidence_items", [])
    assert [i["excerpt"] for i in merged["evidence_items"]] == [i["excerpt"] for i in items]
    for batch in (items, items[::-1]):
        replay(merged, evidence_items=batch, evidence_refs=merged["evidence_refs"])
    replay(merged)
    assert decide(client, pid, 2).status_code == 409
    assert data(client.get(ZONE + "/files"))["items"]["total"] == 0
    assert data(client.get(ZONE + "/entities"))["items"]["total"] == 0
    path = f"{REVIEW}/items/{pid}/draft"
    assert (
        client.post(
            url, json={**request, "unassigned_metric": {**metric, "business_formula": "其他口径"}}
        ).status_code
        == 409
    )
    collision = data(
        client.post(url, json={**request, "unassigned_metric": {**metric, "ref": GMV}})
    )
    bind = dict(expected_revision=2, ontology_path=ONTOLOGY, summary_note="绑定归属本体")
    assert client.patch(path, json=bind).status_code == 422
    docs = tree()
    root(docs[ONTOLOGY])["pending_metrics"].pop(0)
    assert not data(client.post(ZONE + "/validate-batch", json={"files": files(docs)}))["valid"]
    prepare(warehouse)
    blocked_gmv = client.post(url, json={"title": "冲突文件提案", "files": native_files()})
    assert blocked_gmv.status_code == 409 and blocked_gmv.json()["code"] == "METRIC_REF_CONFLICT"
    data(
        client.post(
            f"{REVIEW}/items/{collision['proposal_id']}/decide",
            json=dict(
                action="reject",
                expected_revision=1,
                expected_manifest_sha256=collision["manifest_sha256"],
                rationale="先由正式模型提交",
            ),
        )
    )
    commit_adp(client, native_files())
    occupied = client.post(url, json={**request, "unassigned_metric": {**metric, "ref": GMV}})
    assert occupied.status_code == 409 and occupied.json()["code"] == "METRIC_REF_CONFLICT"
    assigned = data(client.patch(path, json=bind))
    assert assigned["current_revision"] == 3
    assert root(assigned["files"][0]["structured_doc"])["pending_metrics"] == [metric]
    assert assigned["evidence_items"] == merged["evidence_items"]
    assert assigned["evidence_refs"] == merged["evidence_refs"]
    duplicate_doc = assigned["files"][0]["structured_doc"]
    file_conflict = client.post(
        url,
        json=dict(
            title="同标识文件提案",
            source="manual",
            files=[dict(operation="update", file_path=ONTOLOGY, structured_doc=duplicate_doc)],
        ),
    )
    assert (
        file_conflict.status_code == 409 and file_conflict.json()["code"] == "METRIC_REF_CONFLICT"
    )
    other_ont = yaml.safe_load(native_files()[0]["yaml_content"])
    other_ont["description"] = "普通修订"
    other_prop = data(
        client.post(
            url,
            json=dict(
                title="普通本体修订",
                source="manual",
                files=[dict(operation="update", file_path=ONTOLOGY, structured_doc=other_ont)],
            ),
        )
    )
    patch_conflict = client.patch(
        f"{REVIEW}/items/{other_prop['proposal_id']}/draft",
        json=dict(
            expected_revision=1,
            files=[dict(operation="update", file_path=ONTOLOGY, structured_doc=duplicate_doc)],
        ),
    )
    assert (
        patch_conflict.status_code == 409 and patch_conflict.json()["code"] == "METRIC_REF_CONFLICT"
    )
    for status in ("pending_review", "approved"):
        if status == "approved":
            data(decide(client, pid, 3))
        frozen = assigned | {"status": status}
        replay(frozen)
        replay(frozen, evidence_refs=["manual:late"])
        assert (
            client.post(
                url,
                json={**request, "unassigned_metric": {**metric, "business_formula": "其他公式"}},
            ).status_code
            == 409
        )
    data(client.post(ZONE + "/commits", json=dict(proposal_id=pid, revision=3)))
    details = data(client.get(ZONE + "/entities", params={"entity_ref": PROFIT}))
    entity = next(row for row in details["items"]["items"] if row["entity_ref"] == PROFIT)
    assert entity["sub_type"] == "pending_binding" and len(entity["sub_type"]) <= 32
    assert details["selected_entity"]["structured_payload"]["scope"] == metric["scope"]
    assert client.post(url, json=request).status_code == 409
    view = release(warehouse, build_release(client))
    assert next(n for n in view["graph"] if n["id"] == PROFIT)["payload"] == metric


def test_patch_rejects_drift_after_ontology_assignment(warehouse):
    client = warehouse[0]
    prepare(warehouse)
    docs = tree()
    metric = root(docs[ONTOLOGY])["pending_metrics"].pop()
    proposal = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(title="同比", unassigned_metric=metric, evidence_refs=["manual:finance"]),
        )
    )
    endpoint = f"{REVIEW}/items/{proposal['proposal_id']}"
    commit_adp(client, files(docs))
    bound = data(
        client.patch(endpoint + "/draft", json={"expected_revision": 1, "ontology_path": ONTOLOGY})
    )
    root(docs[ONTOLOGY])["scenarios"][0]["display_name"] = "他人修改"
    head = commit_adp(client, files({ONTOLOGY: docs[ONTOLOGY]}, "update"))["commit_sha"]
    for edits in (
        {"summary_note": "补充证据"},
        {"files": files({ONTOLOGY: bound["files"][0]["structured_doc"]}, "update")},
    ):
        stale = client.patch(endpoint + "/draft", json={"expected_revision": 2, **edits})
        assert stale.status_code == 409 and stale.json()["data"]["current"]["base_commit"] == head
    assert data(client.get(endpoint))["current_revision"] == 2


@pytest.mark.parametrize("source", ["refs", "conflict"])
def test_withdrawal_after_scene_rename(warehouse, source):
    client, _, factory, _ = warehouse
    prepare(warehouse)
    state = client.app.state
    state.zone_a_migration_client = _FakeDualModelClient()
    data(put_migration_models(client, api_key=PLAT_LITELLM_SECRET))
    task = publish_version(client, state.settings, "初版", "proj_dw")
    doc, version = task["doc_id"], task["version_id"]
    target = "concept:air__order_code"
    docs = tree()
    commit_adp(client, native_files())
    evidence = (
        {"evidence_refs": [f"{doc}@{version}#L2-L2"]}
        if source == "refs"
        else {
            "conflicts": [
                dict(
                    target_ref=target,
                    side_a=dict(source_ref="manual", claim="订单"),
                    side_b=dict(
                        source_ref="zone_a", doc_id=doc, version_id=version, claim="有效订单"
                    ),
                    status="resolved",
                    resolution_rationale="采用有效订单",
                )
            ]
        }
    )
    proposal = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="核对订单", files=files({ONTOLOGY: docs[ONTOLOGY]}, "update"), **evidence
            ),
        )
    )
    commit(client, proposal["proposal_id"])
    build_release(client)
    editor = data(client.get(ZONE + "/scenario-editor", params={"scenario_ref": ADP}))
    root(docs[ONTOLOGY])["scenarios"][0]["display_name"] = "新版"
    draft = data(
        client.post(
            ZONE + "/drafts",
            json=dict(
                file_path=ONTOLOGY,
                operation="update",
                base_commit=editor["base_commit"],
                a_snapshot_ref=editor["a_snapshot_ref"],
                scenario_ref=ADP,
                expected_revision=0,
                structured_doc=docs[ONTOLOGY],
            ),
        )
    )
    commit(client, draft["proposal_id"])
    view = release(warehouse, build_release(client))
    assert [doc, version] in view["asset_reviews"][target]["anchors"]
    assert doc in next(n for n in view["graph"] if n["id"] == target)["sources"]
    data(
        client.patch(
            f"/api/v1/knowledge/proj_dw/zone-a/documents/{doc}/flags", json={"is_deprecated": True}
        )
    )
    with factory() as session:
        after = compile_sources(
            session, state.settings, session.get(Project, "proj_dw"), allow_stale=True
        )
    stale = after["reviews"][ONTOLOGY]["stale_targets"]
    assert target in stale and ADP not in stale
    assert (OTHER in stale) == (source == "refs")
    published = release(warehouse, build_release(client))
    assert "binding:air__order_code" in published["quarantine"]


@pytest.mark.parametrize("new_name", ("new_metric", "profit"))
def test_split_promotion_still_requires_dependencies_and_physical_proof(
    warehouse, monkeypatch, new_name
):
    client = warehouse[0]
    prepare(warehouse)
    docs = tree()
    ontology = root(docs[ONTOLOGY])
    ontology["scenarios"] = []
    commit_adp(client, files(docs))
    build_release(client)
    ontology["pending_metrics"] = []
    commit_adp(client, files({ONTOLOGY: docs[ONTOLOGY]}, "update"))
    empty = build_release(client)
    ds = docs[MODEL]["datasets"][0]
    extra = deepcopy(ds["metrics"][0])
    extra["name"] = new_name
    ds["metrics"].append(extra)
    data_block = extra["nonportable_extensions"][0]["data"]
    data_block["ref"] = RATE

    def request():
        return {"title": "分批转正", "files": files({MODEL: docs[MODEL]}, "update")}

    preview = data(client.post(ZONE + "/validate-batch", json={"files": request()["files"]}))
    assert not preview["valid"] and preview["issues"][0]["code"] == "METRIC_DEPENDENCY_CHANGED"
    single = data(
        client.post(ZONE + "/validate", json={"file_path": MODEL, "structured_doc": docs[MODEL]})
    )
    assert not single["valid"] and single["issues"][0]["code"] == "METRIC_DEPENDENCY_CHANGED"
    assert client.post(ZONE + "/drafts", json=request()["files"][0]).status_code == 422
    assert client.post(REVIEW + "/proposals", json=request()).status_code == 422
    data_block["ref"] = PROFIT
    extra["expression"]["sql"] = "SUM(profit_value)"
    ds["fields"].append(dict(name="profit_value", expression={"sql": "missing_profit"}))
    proposed = data(client.post(REVIEW + "/proposals", json=request()))
    assert PROFIT in proposed["impact_summary"]["promotions"]
    assert decide(client, proposed["proposal_id"]).json()["code"] == "PROMOTION_UNVERIFIED"
    ds["fields"][-1]["expression"]["sql"] = "paid_cny"
    patched = data(
        client.patch(
            f"{REVIEW}/items/{proposed['proposal_id']}/draft",
            json=dict(expected_revision=1, files=request()["files"]),
        )
    )
    data(
        client.post(
            f"{REVIEW}/items/{proposed['proposal_id']}/decide",
            json=dict(
                action="approve",
                expected_revision=2,
                expected_manifest_sha256=patched["manifest_sha256"],
            ),
        )
    )
    data(client.post(ZONE + "/commits", json=dict(proposal_id=proposed["proposal_id"], revision=2)))
    from semantica_agent.modules.builds import policy

    original = policy.restrict

    def lose_node(inputs, disabled):
        original(inputs, disabled)
        inputs["graph"] = [n for n in inputs["graph"] if n["id"] != PROFIT]

    monkeypatch.setattr(policy, "restrict", lose_node)
    denied = client.post(JOBS, json={"mode": "full", "trigger_reason": "转正节点缺失"})
    assert denied.status_code == 409 and denied.json()["code"] == "BUILD_INPUT_INVALID"
    assert data(client.get(JOBS))["current"]["release_id"] == empty


def test_promote_requires_approval_physical_proof_and_preserves_downstream(warehouse, monkeypatch):
    client = warehouse[0]
    prepare(warehouse)
    docs = tree()
    commit_adp(client, files(docs))
    before = build_release(client)
    ds = docs[MODEL]["datasets"][0]
    metric = deepcopy(ds["metrics"][0])
    metric.update(
        name="profit",
        display_name="利润",
        description="结算利润",
        expression={"sql": "SUM(settled_profit)"},
    )
    metric["nonportable_extensions"][0]["data"]["ref"] = PROFIT
    ds["fields"].append(dict(name="settled_profit", expression={"sql": "missing_profit"}))
    ds["metrics"].append(metric)
    assert list(validate_tree(docs, "warehouse"))
    root(docs[ONTOLOGY])["pending_metrics"].pop(0)

    def request():
        return dict(
            title="利润转正", files=files({p: docs[p] for p in (ONTOLOGY, MODEL)}, "update")
        )

    bad = data(client.post(REVIEW + "/proposals", json=request()))
    assert decide(client, bad["proposal_id"]).json()["code"] == "PROMOTION_UNVERIFIED"
    ds["fields"][-1]["expression"]["sql"] = "paid_cny"
    pid = bad["proposal_id"]
    proposal = data(
        client.patch(
            f"{REVIEW}/items/{pid}/draft",
            json=dict(expected_revision=1, files=request()["files"]),
        )
    )
    assert client.post(ZONE + "/commits", json=dict(proposal_id=pid, revision=2)).status_code == 409
    assert data(client.get(JOBS))["current"]["release_id"] == before
    data(
        client.post(
            f"{REVIEW}/items/{pid}/decide",
            json=dict(
                action="approve",
                expected_revision=2,
                expected_manifest_sha256=proposal["manifest_sha256"],
            ),
        )
    )
    data(client.post(ZONE + "/commits", json=dict(proposal_id=pid, revision=2)))
    compare = diff.compare

    def disable_after_analysis(*args):
        delta = compare(*args)
        delta["disabled"][PROFIT] = ["故障注入：依赖失效"]
        return delta

    with monkeypatch.context() as patch:
        patch.setattr(diff, "compare", disable_after_analysis)
        for mode in ("full", "incremental"):
            rejected = client.post(JOBS, json={"mode": mode, "trigger_reason": "隔离转正项"})
            assert rejected.status_code == 409 and rejected.json()["code"] == "BUILD_INPUT_INVALID"
            assert data(client.get(JOBS))["current"]["release_id"] == before
    current = release(warehouse, build_release(client))
    graph = {n["id"]: n for n in current["graph"]}
    assert graph[PROFIT]["sql_eligible"] and graph[PROFIT]["kind"] == "metric"
    assert all(
        not graph[r]["sql_eligible"] and graph[r]["kind"] == "pending_metric" for r in (RATE, YOY)
    )
    old = release(warehouse, before)
    assert graph[ADP]["payload"] == next(n for n in old["graph"] if n["id"] == ADP)["payload"]
    with pytest.raises(ValueError):
        Mapping(old, {PROFIT})
    Mapping(current, {PROFIT})
    root(docs[ONTOLOGY])["pending_metrics"].pop(0)
    replacement = deepcopy(metric)
    replacement.update(name="rate")
    replacement["nonportable_extensions"][0]["data"]["ref"] = RATE
    ds["metrics"].append(replacement)
    preview = data(client.post(ZONE + "/validate-batch", json={"files": request()["files"]}))
    assert not preview["valid"] and preview["issues"][0]["code"] == "METRIC_DEPENDENCY_CHANGED"


def test_catalog_publication_and_local_edit(warehouse):
    client = warehouse[0]
    prepare(warehouse)
    docs = tree()
    commit_adp(client, files(docs))
    old = release(warehouse, build_release(client))
    graph = {n["id"]: n for n in old["graph"]}
    assert graph[ADP]["kind"] == "scenario"
    published = data(client.get(ZONE + "/published"))["items"]
    assert {ADP, PROFIT, RATE, YOY, GMV} <= {entry["entity_ref"] for entry in published}
    filtered = data(
        client.get(
            ZONE + "/entities",
            params={"entity_kind": "metric", "binding_status": "pending_binding"},
        )
    )
    assert filtered["items"]["total"] == 3
    assert graph[GMV]["sql_eligible"]
    for ref in (PROFIT, RATE, YOY):
        assert not graph[ref]["sql_eligible"] and ref not in old["metric_index"]["by_ref"]
        with pytest.raises(ValueError, match="待绑定"):
            Mapping(old, {ref})
    Mapping(old, {GMV})
    catalog = data(client.get(ZONE + "/entities/scenarios", params={"target_ref": RATE}))
    assert catalog["published"] and catalog["items"]["total"] == 2
    row = catalog["items"]["items"][0]
    assert not row["unavailable"] and row["file_path"] == ONTOLOGY
    assert row["overview"] == row["groups"][0]["metrics"]
    bound, pending_member = row["overview"]
    assert bound["sql_eligible"] and bound["binding_status"] == "bound"
    assert pending_member["pending_reason"] == "尚缺结算来源" and not pending_member["sql_eligible"]
    assert pending_member["binding_status"] == "pending_binding"
    drafts = []
    for i, ref in enumerate((ADP, OTHER)):
        editor = data(client.get(ZONE + "/scenario-editor", params={"scenario_ref": ref}))
        doc = editor["structured_doc"]
        root(doc)["scenarios"][i]["display_name"] += "新版"
        payload = {
            k: editor[k]
            for k in (
                "file_path",
                "scenario_ref",
                "base_commit",
                "a_snapshot_ref",
                "structured_doc",
                "operation",
            )
        }
        payload["expected_revision"] = 0
        for bad in [
            lambda d: d["ontology"][0].update(description="覆盖"),
            lambda d: root(d)["pending_metrics"][0].update(unit="元"),
            lambda d, index=i: root(d)["scenarios"][1 - index].update(display_name="覆盖"),
        ]:
            altered = deepcopy(doc)
            bad(altered)
            assert (
                client.post(
                    ZONE + "/drafts", json={**payload, "structured_doc": altered}
                ).status_code
                == 422
            )
        drafts.append(data(client.post(ZONE + "/drafts", json=payload))["proposal_id"])
    data(decide(client, drafts[1]))
    head = commit(client, drafts[0])["commit_sha"]
    conflict = client.post(ZONE + "/commits", json=dict(proposal_id=drafts[1], revision=1))
    assert (
        conflict.status_code == 409 and conflict.json()["data"]["conflict"]["live_db_head"] == head
    )
    assert decide(client, drafts[1]).status_code == 409
    stale = client.post(ZONE + "/drafts", json=payload)
    assert stale.status_code == 409 and stale.json()["data"]["current"]["base_commit"] == head
    new = release(warehouse, build_release(client))
    for ref in ("concept:air__order_code", OTHER, PROFIT):
        assert new["asset_reviews"][ref] == old["asset_reviews"][ref]
    assert new["asset_reviews"][ADP] != old["asset_reviews"][ADP]
    assert new["evidence"][GMV] == old["evidence"][GMV]
    assert data(client.get(ZONE + "/scenario-editor", params={"scenario_ref": OTHER}))[
        "structured_doc"
    ] == {
        **docs[ONTOLOGY],
        "annotations": {
            "semantica": {
                **root(docs[ONTOLOGY]),
                "scenarios": [
                    {**root(docs[ONTOLOGY])["scenarios"][0], "display_name": "机票 ADP新版"},
                    root(docs[ONTOLOGY])["scenarios"][1],
                ],
            }
        },
    }
