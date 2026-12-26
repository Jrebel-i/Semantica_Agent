"""S17.11 authenticated, release-bound native exports."""

import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest
import yaml
from native_adp_helpers import (
    MAPPING,
    MODEL,
    ONTOLOGY,
    REVIEW,
    build_release,
    commit_adp,
    data,
    prepare,
)
from sqlalchemy import delete
from test_document_snapshots import kb as kb
from test_native_adp import member
from test_native_knowledge_topics import BODY, PARA, PATH, REF, bind, commit, propose, topic
from test_native_knowledge_topics import sources as sources
from test_native_scenarios_pending import GMV, PROFIT, files, tree
from test_native_scoped_metrics import (
    ANDROID,
    ARRIVE,
    CONCEPT,
    DEPART,
    TOTAL,
    derived,
    extension,
    prepare_tables,
    roles,
    scoped,
    vendor,
)
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _seed_user_headers

from semantica_agent._vendor.ossie.validation import validate
from semantica_agent.modules.projects.models import Project, ProjectMember
from semantica_agent.modules.semantics import native

URL = "/api/v1/knowledge/proj_dw/export/ossie"
BINDING = "binding:air__order_code"


def exported(client, *, forbidden=(), **params):
    preview = client.get(URL, params=dict(preview=True, **params))
    report = data(preview)
    response = client.get(URL, params={**params, "release_id": report["release_id"]})
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    assert response.headers["cache-control"] == preview.headers["cache-control"] == "no-store"
    with ZipFile(BytesIO(response.content)) as archive:
        assert json.loads(archive.read("report.json")) == report
        assert "model.ossie.yaml" not in archive.namelist()
        assert sorted(archive.namelist()) == sorted(
            ["report.json", *(f["file_path"] for f in report["files"])]
        )
        for path in archive.namelist():
            raw = archive.read(path).decode()
            for value in ("doc_id", "version_id", "a_zone/", "source_evidence", PARA, *forbidden):
                assert value not in raw
        docs = {}
        for f in report["files"]:
            path = f["file_path"]
            content = archive.read(path)
            assert sha256(content).hexdigest() == f["sha256"]
            doc = docs[path] = yaml.safe_load(content)
            assert not any(
                key in str(doc) for key in ("nonportable_extensions", "annotations", "ai_context")
            )
            schema = native.validators()[native.LAYERS[path.split("/")[0]]]
            schema.validate(doc)
            assert all(
                isinstance(d, validate.ValidationWarning)
                for d in validate.validate_document(doc, schema.schema)
            )
    assert preview.headers["X-Archive-SHA256"] == sha256(response.content).hexdigest()
    return report, docs


def test_native_bundle_and_scopes(warehouse):
    client = warehouse[0]
    assert client.get(URL).status_code == 404
    batch = prepare(warehouse)
    commit_adp(client, files(tree()))
    assert client.get(URL).status_code == 404
    rid = build_release(client)
    report, docs = exported(client)
    assert set(docs) == {MODEL, MAPPING, ONTOLOGY}
    assert report["release_id"] == rid and report["b_version"] == batch["batch_id"]
    assert (
        report["datasets"],
        report["fields"],
        report["metrics"],
        report["bindings"],
        report["concepts"],
    ) == (1, 3, 1, 1, 1)
    assert docs[MODEL]["datasets"][0]["metrics"][0]["expression"] == {"sql": "SUM(pay_amount)"}
    assert docs[MAPPING]["concept_mappings"] == tree()[MAPPING]["concept_mappings"]
    assert any(i["ref"] == PROFIT and "待绑定" in i["reason"] for i in report["issues"])
    for scope, paths in [("ontology", {ONTOLOGY}), ("semantic", {MODEL}), ("mapping", set(docs))]:
        scoped, content = exported(client, scope=scope)
        assert scoped["export_scope"] == scope and scoped["scope_description"]
        assert content == {p: docs[p] for p in paths}
    assert client.get(URL, params={"release_id": "other"}).status_code == 409
    assert client.get(URL, params={"scope": "other"}).status_code == 422
    assert client.get(URL, params={"expected_sha256": "0" * 64}).status_code == 409


def test_mapping_and_bundle_share_constraints(warehouse):
    client = warehouse[0]
    prepare_tables(warehouse, routes=True)
    docs = roles()
    model = docs[MODEL]
    ds = model["datasets"][0]
    metric = ds["metrics"][0]
    extension(metric).update(
        unsupported_dimensions=[CONCEPT], metric_variants=[dict(name="平均", sql="AVG(pay_amount)")]
    )
    ds["metrics"].append(
        dict(
            name="healthy",
            expression={"sql": "COUNT(order_code)"},
            nonportable_extensions=vendor(ref="metric:air__healthy"),
        )
    )
    model["metrics"] = [
        dict(
            name="total",
            expression={"sql": "AGG(orders.gmv)"},
            nonportable_extensions=vendor(ref=TOTAL, depends_on_metrics=[GMV]),
        )
    ]
    commit_adp(client, files(docs))
    build_release(client)
    for scope in ("bundle", "mapping"):
        report, out = exported(client, scope=scope)
        assert out[MAPPING]["concept_mappings"] == tree()[MAPPING]["concept_mappings"]
        assert [m["name"] for m in out[MODEL]["datasets"][0]["metrics"]] == ["healthy"]
        assert "metrics" not in out[MODEL]
        reasons = {
            ref: " ".join(i["reason"] for i in report["issues"] if i["ref"] == ref)
            for ref in (GMV, TOTAL, ANDROID, DEPART, ARRIVE)
        }
        assert all(
            k in reasons[GMV]
            for k in (
                "required_filters",
                "dimension_roles",
                "supported_dimensions",
                "unsupported_dimensions",
                "metric_variants",
                "unit",
            )
        )
        assert "依赖" in reasons[TOTAL] and "segments" in reasons[ANDROID]
        for ref in (ARRIVE, DEPART):
            assert "filter_predicate" in reasons[ref] and "role_alias" in reasons[ref]


def test_history_membership_topics_and_source_withdrawal(warehouse, sources):
    from semantica_agent.modules.iam.models import IamRole

    client, gateway, factory, _ = warehouse
    prepare_tables(warehouse, routes=True)
    a, b = sources("专题依据"), sources("订单依据")
    forbidden = [s[k] for s in (a, b) for k in ("doc_id", "version_id")] + [
        "有效订单需已出票",
        "专题依据",
        "订单依据",
    ]
    prop = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="历史发布",
                files=[*files(derived()), topic()],
                topic_bindings=[bind([a])],
                evidence_items=[dict(target_ref=GMV, **b)],
            ),
        )
    )
    commit(client, prop)
    old = build_release(client)
    first, original = exported(client, forbidden=forbidden)
    assert first["unattached_topics"] == [dict(ref=REF, display_name="ADP 流程", file_path=PATH)]
    assert first["metrics"] == 4
    commit(client, propose(client, [topic(BODY.replace("ADP", "新版"), "update")], bind([a])))
    assert exported(client)[0] == first
    preview = client.get(URL, params={"preview": True, "release_id": old, "active_only": True})
    active_zip = {
        "release_id": old,
        "expected_sha256": preview.headers["X-Archive-SHA256"],
        "active_only": True,
    }
    assert client.get(URL, params=active_zip).is_success
    latest = build_release(client)
    rejected = client.get(URL, params=active_zip)
    assert rejected.status_code == 409 and rejected.json()["code"] == "RELEASE_CHANGED"
    assert client.get(URL, params={"release_id": latest, "active_only": True}).is_success
    assert (
        latest != old and exported(client)[0]["unattached_topics"][0]["display_name"] == "新版 流程"
    )
    assert exported(client, release_id=old, forbidden=forbidden) == (first, original)
    path = URL + "?release_id=" + old
    digest = client.get(path + "&preview=true").headers["X-Archive-SHA256"]
    removed = member(warehouse, "removed130", "knowledge:assets")
    revoked = member(warehouse, "revoked130", "knowledge:assets")
    for user in (removed, revoked):
        assert client.get(path, headers=user).is_success
    with factory.begin() as db:
        db.execute(delete(ProjectMember).where(ProjectMember.user_id == "usr_removed130"))
        db.get(IamRole, "revoked130").permissions_json = "[]"
    before = len(gateway.submit_calls)
    for user in (removed, revoked):
        for suffix in ("", "&preview=true"):
            assert client.get(path + suffix, headers=user).status_code == 403
    assert len(gateway.submit_calls) == before
    for span in (a, b):
        data(
            client.patch(
                "/api/v1/knowledge/proj_dw/zone-a/documents/" + span["doc_id"] + "/flags",
                json={"is_deprecated": True},
            )
        )
        changed = client.get(path + "&expected_sha256=" + digest)
        assert changed.status_code == 409 and changed.json()["code"] == "EXPORT_CHANGED"
        for rid in (old, latest):
            report, out = exported(client, release_id=rid, forbidden=[*forbidden, REF, PATH])
            assert report["unattached_topics"] == []
            if span == a:
                assert out == original
            else:
                assert [m["name"] for m in out[MODEL]["datasets"][0]["metrics"]] == ["profit"]
                assert "metrics" not in out[MODEL]
                assert {GMV, "metric:air__rate", TOTAL} <= {i["ref"] for i in report["issues"]}


def test_damaged_topic_and_disabled_metric(warehouse, sources):
    from sqlalchemy import select

    from semantica_agent.modules.distillation.models import DistillationRevision

    client = warehouse[0]
    prepare_tables(warehouse, routes=True)
    span = sources("损坏前")
    base = propose(client, files(derived()))
    commit(client, base)
    review = propose(client, [topic()], bind([span]))
    commit(client, review)
    rid = build_release(client)
    data(
        client.post(
            REVIEW + "/items/" + base["proposal_id"] + "/metric-impact",
            json=dict(
                release_id=rid,
                ref=GMV,
                revision=1,
                evidence_sha256=base["evidence_sha256"],
                cause_code="business_conflict",
            ),
        )
    )
    with warehouse[2].begin() as db:
        db.scalar(
            select(DistillationRevision).filter_by(proposal_id=review["proposal_id"])
        ).impact_summary_json = "{}"
    report, docs = exported(client, scope="mapping", forbidden=[REF, PATH])
    assert not report["unattached_topics"] and report["metrics"] == 1
    assert (
        "metrics" not in docs[MODEL]
        and docs[MODEL]["datasets"][0]["metrics"][0]["name"] == "profit"
    )


@pytest.mark.parametrize("target", [CONCEPT, "field:air_order.orders.order_code"])
def test_missing_target_removes_mapping(warehouse, monkeypatch, target):
    from semantica_agent.modules.builds import views

    client = warehouse[0]
    prepare(warehouse)
    commit_adp(client, files(tree()))
    build_release(client)
    original = views._runtime_blocks
    monkeypatch.setattr(
        views,
        "_runtime_blocks",
        lambda *args, **kwargs: {**original(*args, **kwargs), target: ["restricted"]},
    )
    for scope in ("bundle", "mapping"):
        report, docs = exported(client, scope=scope)
        assert MAPPING not in docs and report["bindings"] == 0
        assert {target, BINDING, "mapping:air.air_order"} <= {i["ref"] for i in report["issues"]}
        if scope == "mapping":
            assert not docs
        elif target == CONCEPT:
            assert ONTOLOGY not in docs
        else:
            assert MODEL not in docs


def test_unproven_join_and_dialect(warehouse):
    from test_join_proofs import JOIN

    client = warehouse[0]
    prepare_tables(warehouse)
    docs = scoped()
    model = docs[MODEL]
    for ds in model["datasets"]:
        ds["nonportable_extensions"] = vendor(grain=["order_code"])
    model["datasets"][0]["metrics"][0]["expression"]["nonportable_dialects"] = [
        dict(dialect="Presto", expression="AVG(pay_amount)")
    ]
    model["relationships"] = [
        {
            "name": "pair",
            "from": "orders",
            "to": "other_orders",
            "from_columns": ["order_code"],
            "to_columns": ["order_code"],
            "nonportable_extensions": vendor(
                ref=JOIN,
                is_default_join=False,
                partition_alignment={"from": "os_type", "to": "os_type"},
            ),
        }
    ]
    commit_adp(client, files(docs))
    build_release(client)
    for scope in ("bundle", "mapping"):
        report, out = exported(client, scope=scope)
        assert "relationships" not in out[MODEL] and "metrics" not in out[MODEL]
        assert "metrics" not in out[MODEL]["datasets"][0]
        assert report["metrics"] == 1
        assert any(i["ref"] == GMV and "blocked_dialects" in i["reason"] for i in report["issues"])
        reasons = str([i for i in report["issues"] if i["ref"] == JOIN])
        assert all(
            key in reasons for key in ("partition_alignment", "is_default_join", "join_proofs")
        )


def test_approved_join_then_revoked(warehouse):
    from test_join_proofs import JOIN
    from test_native_scoped_metrics import approved_pair

    client = warehouse[0]
    _, proposal, digest = approved_pair(warehouse)
    report, docs = exported(client, forbidden=[digest])
    assert report["relationships"] == 1
    link = docs[MODEL]["relationships"][0]
    assert link["from_columns"] == link["to_columns"] == ["order_code"]
    data(
        client.post(
            REVIEW + "/items/" + proposal["proposal_id"] + "/revoke-join",
            json=dict(revision=1, ref=JOIN, report_sha256=digest, reason="重复键"),
        )
    )
    report, docs = exported(
        client, scope="mapping", release_id=report["release_id"], forbidden=[digest]
    )
    assert report["relationships"] == 0 and "relationships" not in docs[MODEL]
    assert any(i["ref"] == JOIN and "join_proofs" in i["reason"] for i in report["issues"])


def test_composite_keys_do_not_leave_partial_referents(warehouse):
    from test_native_scoped_metrics import documents

    client = warehouse[0]
    prepare_tables(warehouse, routes=True)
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
    concepts.append(
        dict(
            concept="Ticket",
            type="EntityType",
            description="客票",
            identify_by=keys,
            relationships=[
                dict(
                    name=k,
                    roles=[dict(concept=c)],
                    verbalizes=["业务标识"],
                    annotations={"semantica": dict(schema_version=1, type="identified-by")},
                )
                for k, c in zip(keys, ["OrderCode", "Channel"], strict=True)
            ],
            annotations={
                "semantica": dict(schema_version=1, ref="concept:air__ticket", display_name="机票")
            },
        )
    )
    target = dict(
        referent_mappings=[
            dict(relationship=k, expression=f) for k, f in zip(keys, fields, strict=True)
        ]
    )
    docs[MAPPING]["concept_mappings"].append(dict(concept="Ticket", object_mappings=[target]))
    ref = "binding:air__ticket"
    extension(docs[MAPPING])["bindings"].append(
        dict(
            ref=ref,
            concept_ref="concept:air__ticket",
            fields=fields,
            relationship_path=keys,
            composite_keys=["order_code", "os_type"],
        )
    )
    docs[MODEL]["datasets"][0]["nonportable_extensions"] = vendor(grain=["order_code"])
    commit_adp(client, files(docs))
    build_release(client)
    for scope in ("bundle", "mapping"):
        report, out = exported(client, scope=scope)
        assert out[MAPPING]["concept_mappings"] == tree()[MAPPING]["concept_mappings"]
        assert any(i["ref"] == ref and "composite_keys" in i["reason"] for i in report["issues"])


def test_unverifiable_tree_and_validator_fail_closed(warehouse, monkeypatch):
    from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter

    client = warehouse[0]
    prepare(warehouse)
    commit_adp(client, files(tree()))
    build_release(client)
    with monkeypatch.context() as m:
        m.setattr(ZoneCGitAdapter, "read_tree", lambda *args: {})
        assert client.get(URL).status_code == 503
    with monkeypatch.context() as m:
        m.setattr(validate, "SQLGLOT_AVAILABLE", False)
        assert client.get(URL + "?preview=true").status_code == 503
    with monkeypatch.context() as m:
        m.setattr(
            validate,
            "validate_document",
            lambda doc, schema: ["bad"] if "concept_mappings" in doc else [],
        )
        assert client.get(URL).status_code == 409


def test_empty_release(warehouse):
    import secrets

    from test_native_adp import create_project
    from test_zone_b_publication import BASE, CONFIG

    client = warehouse[0]
    prepare(warehouse)
    build_release(client)
    for scope in (None, "bundle", "ontology", "mapping", "semantic"):
        params = {} if scope is None else {"scope": scope}
        report = data(client.get(URL, params={"preview": True, **params}))
        assert report.get("files") == []
        assert not report["compatible"] and exported(client, **params) == (report, {})
    create_project(client, "proj_other")
    data(
        client.put(
            "/api/v1/projects/proj_other/credentials/dtb-pull-key",
            json={"pull_key": secrets.token_urlsafe(30)},
        )
    )
    data(client.put(BASE.replace("proj_dw", "proj_other") + "/config", json=CONFIG))
    prepare(warehouse, project="proj_other")
    other = build_release(client, project="proj_other")
    assert client.get(URL, params={"release_id": other}).status_code == 409


def test_project_boundaries(warehouse):
    client, _, factory, _ = warehouse
    outsider = _seed_user_headers(
        client.app.state.settings, user_id="usr_other", username="outsider", role_id="user"
    )
    for suffix in ("", "?preview=true"):
        assert client.get(URL + suffix, headers=outsider).status_code == 403
    original = client.headers.pop("Authorization")
    for suffix in ("", "?preview=true"):
        for value in (None, "", "null", "Basic invalid", "Bearer ", "Bearer null"):
            headers = {} if value is None else {"Authorization": value}
            assert client.get(URL + suffix, headers=headers).status_code == 401
    client.headers.update({"Authorization": original})
    with factory.begin() as s:
        s.get(Project, "proj_dw").status = "archived"
    assert client.get(URL).status_code == 409


def test_knowledge_only_has_no_export(kb):
    assert kb[0].get(URL.replace("proj_dw", "proj_kb")).json()["code"] == "WAREHOUSE_REQUIRED"


def test_mutually_exclusive_concepts_and_bindings_are_excluded_in_bundle_and_mapping(warehouse):
    client = warehouse[0]
    prepare_tables(warehouse, routes=True)
    docs = derived()
    docs[ONTOLOGY]["ontology"].extend(
        [
            dict(
                concept="IssuingCarrier",
                type="ValueType",
                extends=["String"],
                description="出票承运人",
                relationships=[
                    dict(
                        name="mutually_exclusive_with_operating",
                        roles=[dict(concept="OperatingCarrier")],
                        verbalizes=["出票承运人与实际承运人互斥"],
                        annotations=dict(
                            semantica=dict(schema_version=1, type="mutually-exclusive")
                        ),
                    )
                ],
                annotations=dict(
                    semantica=dict(
                        schema_version=1,
                        ref="concept:air__issuing_carrier",
                        display_name="出票承运人",
                    )
                ),
            ),
            dict(
                concept="OperatingCarrier",
                type="ValueType",
                extends=["String"],
                description="实际承运人",
                annotations=dict(
                    semantica=dict(
                        schema_version=1,
                        ref="concept:air__operating_carrier",
                        display_name="实际承运人",
                    )
                ),
            ),
        ]
    )
    docs[MAPPING]["concept_mappings"].extend(
        [
            dict(
                concept="IssuingCarrier",
                object_mappings=[dict(expression="orders.pay_amount")],
            ),
            dict(
                concept="OperatingCarrier",
                object_mappings=[dict(expression="orders.cost")],
            ),
        ]
    )
    docs[MAPPING]["nonportable_extensions"][0]["data"]["bindings"].extend(
        [
            dict(
                ref="binding:air__issuing_carrier",
                concept_ref="concept:air__issuing_carrier",
                fields=["orders.pay_amount"],
            ),
            dict(
                ref="binding:air__operating_carrier",
                concept_ref="concept:air__operating_carrier",
                fields=["orders.cost"],
            ),
        ]
    )
    commit(client, propose(client, files(docs)))
    rid = build_release(client)

    for scope in ("bundle", "mapping"):
        report, out = exported(client, scope=scope, release_id=rid)
        issue_refs = {i["ref"] for i in report["issues"]}
        assert {
            "concept:air__issuing_carrier",
            "concept:air__operating_carrier",
            "binding:air__issuing_carrier",
            "binding:air__operating_carrier",
        } <= issue_refs
        exported_concepts = {c["concept"] for c in out[ONTOLOGY]["ontology"]}
        assert "OrderCode" in exported_concepts
        assert not ({"IssuingCarrier", "OperatingCarrier"} & exported_concepts)
        exported_mappings = {cm["concept"] for cm in out[MAPPING]["concept_mappings"]}
        assert "OrderCode" in exported_mappings
        assert not ({"IssuingCarrier", "OperatingCarrier"} & exported_mappings)
