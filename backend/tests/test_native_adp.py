"""L16-10. Shared 0003 subset used by the workbench and the review pipeline."""

import builtins
import io
import json
import os
import secrets
import socket
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
import yaml
from native_adp_helpers import (
    JOBS,
    MAPPING,
    MODEL,
    ONTOLOGY,
    REVIEW,
    ROOT,
    ZONE,
    build_release,
    commit_adp,
    data,
    native_files,
    prepare,
    with_order_grain,
)
from sqlalchemy import select
from test_mapping_physical import _tables
from test_zone_b_publication import BASE, CONFIG
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _git_count, _seed_user_headers

from semantica_agent._vendor.ossie.validation import validate as upstream
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.iam.models import IamRole
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.models import Project, ProjectMember
from semantica_agent.modules.semantics import native
from semantica_agent.modules.semantics.batch_validator import (
    BaselineFileRecord,
    BatchFileChangeInput,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.dependencies import impact_refs, link_dependencies
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.physical import check_physical
from semantica_agent.modules.semantics.validator import (
    StrictYamlError,
    load_strict_yaml,
    validate_zone_c_document,
)


@pytest.fixture
def adp():
    return {path: (ROOT / path).read_text() for path in (ONTOLOGY, MODEL, MAPPING)}


def preview(docs):
    return validate_zone_c_batch_overlay(
        baseline_files={},
        project_type="warehouse",
        changes=[BatchFileChangeInput(p, "create", yaml_content=y) for p, y in docs.items()],
    )


def test_adp_without_iri(adp):
    result = preview(adp)
    assert result.valid, result.issues
    assert result.impact_summary["affected_metrics"] == ["metric:air__gmv"]
    assert {item.file_path: item.structured_doc for item in result.prepared_files} == {
        path: yaml.safe_load(raw) for path, raw in adp.items()
    }


def test_native_publication(warehouse, adp):
    client, _, _, root = warehouse
    prepare(warehouse)
    state = client.app.state
    repo = state.settings.resolved_zone_c_git_root / "proj_dw"
    adp[MODEL] = with_order_grain(adp[MODEL]).replace("demo.air.", "hive.air_dw.")
    files = [{"operation": "create", "file_path": p, "yaml_content": y} for p, y in adp.items()]
    preview = data(client.post(ZONE + "/validate-batch", json={"files": files}))
    assert preview["valid"], preview
    assert all(
        f["structured_doc"] == yaml.safe_load(adp[f["file_path"]]) for f in preview["files_summary"]
    )
    assert all(
        yaml.safe_load(f["normalized_yaml"]) == f["structured_doc"]
        for f in preview["files_summary"]
    )
    assert data(client.get(ZONE + "/files"))["items"]["total"] == 0
    form = [
        {"operation": "create", "file_path": p, "structured_doc": yaml.safe_load(y)}
        for p, y in adp.items()
    ]
    assert (
        data(client.post(ZONE + "/validate-batch", json={"files": form}))["manifest_sha256"]
        == preview["manifest_sha256"]
    )
    request = {"source": "manual", "title": "ADP", "files": files}
    conflict = client.post(
        REVIEW + "/proposals", json={**request, "preview_manifest_sha256": "0" * 64}
    )
    assert conflict.status_code == 409
    prop = data(
        client.post(
            REVIEW + "/proposals",
            json={**request, "preview_manifest_sha256": preview["manifest_sha256"]},
        )
    )
    assert prop["manifest_sha256"] == preview["manifest_sha256"]
    pid = prop["proposal_id"]
    target = {"proposal_id": pid, "revision": 1}
    assert client.post(ZONE + "/commits", json=target).status_code == 409
    assert data(client.get(ZONE + "/entities"))["items"]["total"] == 0
    assert data(client.get(JOBS))["current"] is None
    assert client.get(ZONE + "/published").status_code == 404
    decision = data(
        client.post(
            f"{REVIEW}/items/{pid}/decide",
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": prop["manifest_sha256"],
                "expected_evidence_sha256": prop["evidence_sha256"],
            },
        )
    )
    assert decision["commit_status"] == "queued"
    committed = data(client.post(ZONE + "/commits", json=target))
    assert (
        data(client.post(ZONE + "/commits", json=target))["commit_sha"] == committed["commit_sha"]
    )
    assert _git_count(repo) == 1
    assert client.get(ZONE + "/published").status_code == 404
    for path, content in adp.items():
        assert yaml.safe_load((repo / "c_zone" / path).read_text()) == yaml.safe_load(content)
    for entry in files:
        payload = {key: entry[key] for key in ("file_path", "yaml_content")}
        single = data(client.post(ZONE + "/validate", json=payload))
        assert single["valid"], single
        checked = data(
            client.post(
                ZONE + "/validate",
                json={"file_path": entry["file_path"], "structured_doc": single["structured_doc"]},
            )
        )
        assert checked["valid"] and checked["normalized_yaml"] == single["normalized_yaml"]
    invalid = data(
        client.post(
            ZONE + "/validate",
            json={
                "file_path": MODEL,
                "yaml_content": adp[MODEL].replace("SUM(pay_amount)", "SUM(unknown)"),
            },
        )
    )
    assert not invalid["valid"] and invalid["issues"][0]["path"].endswith("expression.sql")

    assert {f["file_path"] for f in data(client.get(ZONE + "/files"))["items"]["items"]} == set(adp)
    assert data(client.get(JOBS))["current"] is None
    job = data(client.post(JOBS, json={"mode": "full", "trigger_reason": "ADP"}))["job_id"]
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    rid = data(client.get(JOBS))["current"]["release_id"]
    response = data(client.get(ZONE + "/published", params={"release_id": rid}))
    assert response["release_id"] == rid
    assert response["commit_sha"] == committed["commit_sha"]
    assets = {a["entity_ref"]: a["definition"] for a in response["items"]}
    assert assets["concept:air__order_code"]["concept"] == "OrderCode"
    assert assets["metric:air__gmv"]["expression"] == {"sql": "SUM(pay_amount)"}
    assert assets["binding:air__order_code"]["fields"] == ["orders.order_code"]
    assert client.get(ZONE + "/published", params={"release_id": "wrong"}).status_code == 409
    assert (
        data(client.get(ZONE + "/entities", params={"entity_ref": "metric:air__gmv"}))[
            "selected_entity"
        ]["structured_payload"]["expression"]["sql"]
        == "SUM(pay_amount)"
    )
    # Queue a genuinely different approved version. Break its dependency after admission.
    updated = {
        **files[1],
        "operation": "update",
        "yaml_content": adp[MODEL].replace("机票成交金额", "修订成交金额"),
    }
    proposal = data(client.post(REVIEW + "/proposals", json={**request, "files": [updated]}))
    pid = proposal["proposal_id"]
    data(
        client.post(
            f"{REVIEW}/items/{pid}/decide",
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": proposal["manifest_sha256"],
                "expected_evidence_sha256": proposal["evidence_sha256"],
            },
        )
    )
    data(client.post(ZONE + "/commits", json={"proposal_id": pid, "revision": 1}))
    job = data(client.post(JOBS, json={"mode": "full", "trigger_reason": "新版"}))["job_id"]
    root.rename(root.with_name("offline"))
    assert run_claimed_job(state.engine, job, settings=state.settings) == "failed"
    assert not client.post(
        JOBS, json={"mode": "full", "trigger_reason": "B unavailable"}
    ).is_success
    assert data(client.get(JOBS))["current"]["release_id"] == rid
    root.with_name("offline").rename(root)
    assert response["evidence_base_sha256"]
    assert data(client.get(ZONE + "/published", params={"release_id": rid})) == {
        **response,
        "evidence_base_sha256": None,
    }


@pytest.mark.parametrize("ref", ["ontology_ref", "semantic_model_ref"])
@pytest.mark.parametrize("uri", ["path", "http://invalid.local/test", "https://invalid.local/test"])
def test_iri_never_opened(adp, ref, uri, monkeypatch, tmp_path):
    target = tmp_path / "target.yaml"
    target.write_text(adp[ONTOLOGY])
    iri = str(target) if uri == "path" else uri
    doc = yaml.safe_load(adp[MAPPING])
    doc[ref]["iri"] = iri
    adp[MAPPING] = yaml.safe_dump(doc)
    attempts = []

    def guard(fn):
        def checked(path, *args, **kwargs):
            if str(path) in (iri, str(target)):
                attempts.append(path)
                raise AssertionError("unexpected open")
            return fn(path, *args, **kwargs)

        return checked

    monkeypatch.setattr(builtins, "open", guard(builtins.open))
    monkeypatch.setattr(io, "open", guard(io.open))
    monkeypatch.setattr(os, "open", guard(os.open))
    network = Mock(side_effect=AssertionError("unexpected network"))
    monkeypatch.setattr(socket.socket, "connect", network)
    monkeypatch.setattr(socket, "getaddrinfo", network)
    result = preview(adp)
    assert not result.valid
    assert (result.issues[0].file_path, result.issues[0].path) == (MAPPING, ref + ".iri")
    assert not attempts
    network.assert_not_called()


@pytest.mark.parametrize(
    ("path", "old", "new", "field"),
    [
        (ONTOLOGY, "name: air", "name: air\nontology_mappings: []", "ontology_mappings"),
        (ONTOLOGY, "name: air", "name: air\nlayer: ontology", "layer"),
        (
            ONTOLOGY,
            "schema_version: 1",
            "schema_version: 1\n      extra: true",
            "annotations.semantica.extra",
        ),
        (MODEL, "sql: paid_cny", "nonportable_dialects: []", "fields[1].expression.sql"),
        (MODEL, "sql: SUM(pay_amount)", "nonportable_dialects: []", "metrics[0].expression.sql"),
        (MODEL, "SUM(pay_amount)", "SUM(missing)", "expression.sql"),
        (MODEL, "SUM(pay_amount)", "SUM(orders.pay_amount)", "expression.sql"),
        (MODEL, "SUM(pay_amount)", "SUM(pay_amount); DROP TABLE x", "expression.sql"),
        (MODEL, "SUM(pay_amount)", "SUM(", "expression.sql"),
        (MODEL, "name: gmv", "name: pay_amount", "metrics[0].name"),
        (MODEL, "ref: metric:", "ref: binding:", "data.ref"),
        (MODEL, "schema_version: 1", "schema_version: true", "data.schema_version"),
        (MODEL, "vendor_name: SEMANTICA", "vendor_name: OTHER", "vendor_name"),
        (MAPPING, "name: air_order\n", "name: wrong\n", "semantic_model_ref.name"),
        (MAPPING, "name: air\n", "name: wrong\n", "ontology_ref.name"),
        (MAPPING, "concept: OrderCode", "concept: Unknown", "concept_mappings[0].concept"),
        (
            MAPPING,
            "expression: orders.order_code",
            "expression: orders.unknown",
            "object_mappings[0].expression",
        ),
        (MAPPING, "- orders.order_code", "- orders.unknown", "bindings[0].fields[0]"),
        (MAPPING, "- orders.order_code", "- orders.pay_amount", "bindings[0].fields[0]"),
        (MAPPING, "concept_ref: concept:", "concept_ref: metric:", "bindings[0].concept_ref"),
        (MAPPING, "schema_version: 1", "schema_version: 1\n    rogue: true", "data.rogue"),
        (
            MAPPING,
            "concept: OrderCode",
            "concept: OrderCode\n  nonportable_extensions: []",
            "concept_mappings[0].nonportable_extensions",
        ),
    ],
)
def test_rejection_location(adp, path, old, new, field):
    assert old in adp[path]
    adp[path] = adp[path].replace(old, new)
    result = preview(adp)
    assert not result.valid
    assert any(i.file_path == path and field in i.path for i in result.issues), result.issues


@pytest.mark.parametrize("scalar", ["2026-01-02", "2026-01-02T03:00:00Z", ".inf", "-.Inf", ".NaN"])
def test_extension_scalars(adp, scalar):
    adp[MAPPING] = adp[MAPPING].replace("schema_version: 1", "schema_version: " + scalar)
    result = preview(adp)
    assert not result.valid
    assert result.issues[0].path == "nonportable_extensions[0].data.schema_version"
    assert "标量" in result.issues[0].message


@pytest.mark.parametrize(
    "path",
    [
        "overrides/a.yaml",
        "scenarios/a.yaml",
        "ontology/air.yaml",
        "semantic/air.yaml",
        "ontology/x/y.ontology.yaml",
        "../" + MODEL,
    ],
)
def test_reject_old_path(adp, path):
    result = preview({path: adp[ONTOLOGY]})
    assert not result.valid and result.issues[0].code == "SEMANTIC_INVALID_PATH"


@pytest.mark.parametrize("path", [ONTOLOGY, MODEL, MAPPING])
def test_duplicate_document(adp, path):
    adp[path.replace("air", "duplicate")] = adp[path]
    result = preview(adp)
    assert not result.valid and result.issues[0].path == "name"


def test_unique_mapping_pair_and_scope(adp):
    adp["mappings/second.mapping.yaml"] = adp[MAPPING].replace("air_order_mapping", "another")
    result = preview(adp)
    assert not result.valid and "重复" in result.issues[0].message
    del adp["mappings/second.mapping.yaml"]
    adp["semantic_models/second.semantic_model.yaml"] = (
        adp[MODEL]
        .replace("air_order", "second")
        .replace("air__gmv", "second__gmv")
        .replace("order_code", "other")
    )
    adp[MAPPING] = adp[MAPPING].replace("name: air_order\n", "name: second\n")
    result = preview(adp)
    assert not result.valid and result.issues[0].path.endswith("object_mappings[0].expression")


def test_unedited_mapping_rechecked(adp):
    base = {p: BaselineFileRecord(p, y, "sha", yaml.safe_load(y)) for p, y in adp.items()}
    changed = adp[MODEL].replace("name: order_code", "name: other")
    result = validate_zone_c_batch_overlay(
        baseline_files=base,
        project_type="warehouse",
        changes=[BatchFileChangeInput(MODEL, "update", yaml_content=changed)],
    )
    assert not result.valid and result.issues[0].unedited_downstream
    assert result.issues[0].file_path == MAPPING
    single = validate_zone_c_document(
        file_path=MODEL,
        structured_doc=yaml.safe_load(changed),
        peer_docs={k: v.structured_doc for k, v in base.items()},
    )
    assert not single.valid and MAPPING in single.issues[0].message


@pytest.mark.parametrize("layer", ["semantic", "ontology", "mapping"])
def test_pinned_schemas(adp, layer, monkeypatch, tmp_path):
    import shutil

    for path, _ in native.SCHEMAS.values():
        (tmp_path / path).parent.mkdir(exist_ok=True)
        shutil.copyfile(native.ROOT / path, tmp_path / path)
    monkeypatch.setattr(native, "ROOT", tmp_path)
    native.validators.cache_clear()
    path = tmp_path / native.SCHEMAS[layer][0]
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(RuntimeError, match="digest mismatch"):
        preview(adp)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        preview(adp)


@pytest.mark.parametrize(
    ("section", "field"),
    [
        ("ontology", "ontology[1].annotations.semantica.ref"),
        ("metrics", "metrics[1].nonportable_extensions[0].data.ref"),
        ("ref", "bindings[1].ref"),
        ("concept_ref", "bindings[1].concept_ref"),
    ],
)
def test_duplicate_stable_identifiers(adp, section, field):
    import copy

    path = {"ontology": ONTOLOGY, "metrics": MODEL}.get(section, MAPPING)
    doc = yaml.safe_load(adp[path])
    if section == "ontology":
        entries = doc["ontology"]
        duplicate = copy.deepcopy(entries[0])
        duplicate["concept"] = "OtherCode"
    elif section == "metrics":
        entries = doc["datasets"][0]["metrics"]
        duplicate = copy.deepcopy(entries[0])
        duplicate["name"] = "other_gmv"
    else:
        entries = doc["nonportable_extensions"][0]["data"]["bindings"]
        duplicate = copy.deepcopy(entries[0])
        if section == "concept_ref":
            duplicate["ref"] = "binding:air__other"
    entries.append(duplicate)
    adp[path] = yaml.safe_dump(doc)
    result = preview(adp)
    assert not result.valid and field in result.issues[0].path, result.issues


def test_legacy_endpoints_cannot_create_drafts(warehouse):
    client, *_ = warehouse
    payload = {"title": "历史模板", "domain": "air", "legacy_concepts_yaml": "concepts: []"}
    for route in (ZONE + "/import-legacy", REVIEW + "/proposals/from-legacy-import"):
        response = client.post(route, json=payload)
        assert response.status_code == 404
    assert not data(client.get(ZONE + "/files"))["drafts"]


def test_native_overlay_rejects_multiple_documents_and_duplicate_keys(adp):
    duplicate = adp[ONTOLOGY] + "\nname: another\n"
    for raw, code in [
        (duplicate, "SEMANTIC_DUPLICATE_KEY"),
        (adp[ONTOLOGY] + "---\n{}", "SEMANTIC_MULTI_DOC_NOT_ALLOWED"),
    ]:
        result = preview({**adp, ONTOLOGY: raw})
        assert not result.valid and result.issues[0].code == code


@pytest.mark.parametrize("key", ["semantica", "nonportable_extensions", "other"])
@pytest.mark.parametrize("form", [True, False])
def test_closed_ai_context(adp, key, form):
    doc = yaml.safe_load(adp[MODEL])
    doc["datasets"][0]["metrics"][0]["ai_context"][key] = {"secret": True}
    result = validate_zone_c_document(
        file_path=MODEL,
        **({"structured_doc": doc} if form else {"yaml_content": yaml.safe_dump(doc)}),
    )
    assert not result.valid and result.structured_doc is None
    assert result.issues[0].path == f"datasets[0].metrics[0].ai_context.{key}"
    batch = preview({**adp, MODEL: yaml.safe_dump(doc)})
    assert not batch.valid and not batch.prepared_files and not batch.impact_summary


@pytest.mark.parametrize("field", ["date", "decimal", "integer", "pay_amount"])
@pytest.mark.parametrize("physical", ["BIGINT", "STRING"])
def test_numeric_column_type(adp, field, physical):
    adp[MODEL] = (
        with_order_grain(adp[MODEL]).replace("pay_amount", field).replace("demo.air.", "hive.air.")
    )
    result = preview(adp)
    assert result.valid, result.issues
    assets = build_assets({f.file_path: f.structured_doc for f in result.prepared_files})
    tables = _tables(
        [
            dict(
                table_name="hive.air.eligible_orders",
                column_name=name,
                seq_no=i,
                grain=["order_no"],
                data_type=physical if name == "paid_cny" else "STRING",
            )
            for i, name in enumerate(("order_no", "paid_cny", "client_os"), 1)
        ]
    )
    check_physical(assets, tables, {})
    link_dependencies(assets)
    metric = assets["metric:air__gmv"]
    assert (metric.status, metric.sql_eligible) == (
        ("valid", True) if physical == "BIGINT" else ("incompatible", False)
    )


def test_semantic_template_tracks_dataset_and_fields(adp):
    assets = build_assets({path: yaml.safe_load(raw) for path, raw in adp.items()})
    link_dependencies(assets)
    for ref in ("dataset:air_order.orders", "field:air_order.orders.pay_amount"):
        assert ref in impact_refs(assets, "template:semantic")
        assert ref not in impact_refs(assets, "template:mapping")


def test_ontology_matches_upstream_cycle_check(adp):
    doc = yaml.safe_load(adp[ONTOLOGY])
    assert not upstream.validate_ontology(doc)
    assert validate_zone_c_document(file_path=ONTOLOGY, structured_doc=doc).valid
    doc["ontology"][0]["concept"] = "String"
    assert any("extends itself" in issue for issue in upstream.validate_ontology(doc))
    for name in sorted(upstream.BUILT_IN_CONCEPTS | {"Timestamp", "Double", "Binary", "Time"}):
        doc["ontology"][0]["concept"] = name
        outcome = validate_zone_c_document(file_path=ONTOLOGY, structured_doc=doc)
        assert not outcome.valid and outcome.issues[0].path == "ontology[0].concept", name


@pytest.mark.parametrize(
    ("text", "allowed"),
    [
        ("金额SUM(pay_amount)", False),
        ("金额SUM\u3000(pay_amount)", False),
        ("金额SUM\u2009(pay_amount)", False),
        ("读取hive.air.orders", False),
        ("合同版本 v1.2.3", True),
        ("用户在 1.2.3 版查看订单", True),
        ("摘要SUMMARY", True),
    ],
)
def test_ontology_text_boundaries(adp, text, allowed):
    doc = yaml.safe_load(adp[ONTOLOGY])
    doc["description"] = text
    result = validate_zone_c_document(file_path=ONTOLOGY, structured_doc=doc)
    assert result.valid is allowed, result.issues


@pytest.mark.parametrize(
    ("path", "field", "value"),
    [
        (ONTOLOGY, "description", "来自 a_zone/air/ticket.md"),
        (ONTOLOGY, "description", "来源_doc_0123456789abcd"),
        (ONTOLOGY, "ontology.0.concept", "Order_doc_0123456789abcd"),
        (MODEL, "datasets.0.metrics.0.name", "gmv_doc_0123456789abcd"),
        (MODEL, "datasets.0.fields.0.name", "amount_doc_0123456789abcd"),
        (MODEL, "datasets.0.name", "orders_doc_0123456789abcd"),
        (MAPPING, "name", "mapping_doc_0123456789abcd"),
        (ONTOLOGY, "ontology.0.annotations.semantica.display_name", "zone_a\\air\\ticket.md"),
        (MODEL, "datasets.0.fields.0.description", "见 doc_id=abcd"),
        (MODEL, "datasets.0.metrics.0.ai_context.examples.0", "原始资料doc_0123456789abcd"),
        (
            MODEL,
            "datasets.0.metrics.0.ai_context.synonyms.0",
            "/api/v1/knowledge/p/zone-a/documents/123",
        ),
        (MODEL, "datasets.0.metrics.0.ai_context.instructions", "https://docs.invalid/original.md"),
        (MODEL, "datasets.0.metrics.0.display_name", "来源 doc_id/abc"),
        (MAPPING, "description", "[原文](a_zone/air/example.md)"),
        (MAPPING, "description", "来源 zone_a%2Fair%2Fexample.md"),
    ],
)
def test_no_source_links_in_public_text(adp, path, field, value):
    doc = yaml.safe_load(adp[path])
    cursor = doc
    parts = [int(key) if key.isdigit() else key for key in field.split(".")]
    for key in parts[:-1]:
        cursor = cursor[key]
    cursor[parts[-1]] = value
    result = preview({**adp, path: yaml.safe_dump(doc)})
    assert not result.valid
    issue = result.issues[0]
    assert issue.file_path == path and issue.path.replace("[", ".").replace("]", "") == field
    assert value not in issue.message


@pytest.mark.parametrize(
    "bad", ["!!bool abc", "!!timestamp abc", '!!int ""', "!!map [foo]", r'"订单\0编号"']
)
def test_bad_scalar_http(warehouse, adp, bad):
    client, *_ = warehouse
    content = adp[ONTOLOGY].replace("机票业务", bad)
    if bad.startswith("!!"):
        code, field = "SEMANTIC_INVALID_YAML", "$"
    else:
        code, field = "SEMANTIC_SCHEMA_VIOLATION", "description"
    _check_malformed_file(client, {"file_path": ONTOLOGY, "yaml_content": content}, code, field)


def _check_malformed_file(client, entry, code, field):
    file = {**entry, "operation": "create"}
    for url, body in (("/validate", entry), ("/validate-batch", {"files": [file]})):
        result = data(client.post(ZONE + url, json=body))
        issue = result["issues"][0]
        assert not result["valid"] and (issue["code"], issue["path"]) == (code, field)
    error = client.post(REVIEW + "/proposals", json={"title": "输入校验", "files": [file]})
    assert error.status_code == 422 and error.json()["code"] == code
    issue = error.json()["data"]["issues"][0]
    assert (issue["file_path"], issue["path"]) == (entry["file_path"], field)
    files = data(client.get(ZONE + "/files"))
    assert files["current_head"] is None and files["items"]["total"] == 0
    assert data(client.get(REVIEW + "/items"))["total"] == 0


def test_invalid_explicit_map_tag():
    with pytest.raises(StrictYamlError) as error:
        load_strict_yaml("!!map [foo]")
    assert error.value.code == "SEMANTIC_INVALID_YAML"


def test_nul_key_and_value_in_form(warehouse, adp):
    for path, source in adp.items():
        for key, value, field in (
            ("description", "订单\x00编号", "description"),
            ("bad\x00key", "abc", "$"),
        ):
            doc = {**yaml.safe_load(source), key: value}
            result = validate_zone_c_document(file_path=path, structured_doc=doc)
            assert not result.valid and "NUL" in result.issues[0].message
            for body in ({"structured_doc": doc}, {"yaml_content": yaml.safe_dump(doc)}):
                entry = {"file_path": path, **body}
                _check_malformed_file(warehouse[0], entry, "SEMANTIC_SCHEMA_VIOLATION", field)


@pytest.mark.parametrize("numeric", ("INT", "BIGINT"))
def test_reviewed_second_snapshot(warehouse, numeric):
    client, *_ = warehouse
    first = prepare(warehouse, "STRING")
    second = prepare(warehouse, numeric)
    assert first["batch_id"] != second["batch_id"]
    commit_adp(client, native_files())
    rid = build_release(client)
    entry = data(client.get(ZONE + "/entities", params={"entity_ref": "metric:air__gmv"}))[
        "selected_entity"
    ]
    assert entry["batch_id"] == second["batch_id"]
    assert entry["sql_eligible"], entry["physical_issues"]
    result = data(client.get(ZONE + "/published", params={"release_id": rid}))
    assert "metric:air__gmv" in {x["entity_ref"] for x in result["items"]}
    from test_build_sources import compile_project

    evidence = compile_project(client, "proj_dw")["evidence"]["metric:air__gmv"]
    assert evidence["status"] == "valid" and evidence["sql_eligible"]


@pytest.mark.parametrize("second_name", ["aaa_orders", "zzz_orders"])
def test_shared_table_keeps_each_models_reviewed_snapshot(warehouse, second_name):
    from test_build_sources import compile_project

    client, *_ = warehouse
    first = prepare(warehouse, "BIGINT")
    files = native_files()
    commit_adp(client, files)
    second = prepare(warehouse, "INT")
    assert first["batch_id"] != second["batch_id"]
    # Both datasets are named orders. Reverse filename order to catch last-writer wins.
    second_file = {
        **files[1],
        "file_path": f"semantic_models/{second_name}.semantic_model.yaml",
        "yaml_content": files[1]["yaml_content"]
        .replace("air_order", second_name)
        .replace("air__gmv", "second__gmv"),
    }
    commit_adp(client, [second_file])
    view = compile_project(client, "proj_dw")
    assert view["reviews"][MODEL]["b_snapshot"] == first["batch_id"]
    assert view["reviews"][second_file["file_path"]]["b_snapshot"] == second["batch_id"]
    evidence = view["evidence"]
    for ref in ("field:air_order.orders.pay_amount", "metric:air__gmv"):
        assert evidence[ref]["status"] == "valid" and evidence[ref]["sql_eligible"]
    for ref in (f"field:{second_name}.orders.pay_amount", "metric:second__gmv"):
        assert evidence[ref]["status"] == "valid" and evidence[ref]["sql_eligible"]
    rid = build_release(client)
    published = data(client.get(ZONE + "/published", params={"release_id": rid}))
    metrics = {
        row["entity_ref"] for row in published["items"] if row["entity_ref"].startswith("metric:")
    }
    assert metrics == {"metric:air__gmv", "metric:second__gmv"}


@pytest.mark.parametrize("replacement", ("new_paid", "net_paid_cny"))
def test_alignment_uses_the_dataset_approval_for_a_shared_table(warehouse, replacement):
    from warehouse_build_helpers import _next

    from semantica_agent.modules.distillation.alignment import discover

    client, gateway, factory, _ = warehouse
    prepare(warehouse, "BIGINT")
    files = native_files()
    commit_adp(client, files)
    prepare(warehouse, "INT")
    second = {
        **files[1],
        "file_path": "semantic_models/other.semantic_model.yaml",
        "yaml_content": files[1]["yaml_content"]
        .replace("air_order", "other")
        .replace("air__gmv", "other__gmv"),
    }
    commit_adp(client, [second])
    gateway.tables_rows[1]["column_name"] = replacement
    view = _next(warehouse)
    with factory() as session:
        project = session.get(Project, "proj_dw")
        _, _, queue, _ = discover(
            session, client.app.state.settings, project, project.created_by, "c_head",
            expected=view["b_version"],
        )
        suggestions = {candidate.target: candidate for _, candidate in queue}
    assert suggestions["field:air_order.orders.pay_amount"].patch is None
    patch = suggestions["field:other.orders.pay_amount"].patch
    assert patch and patch.replacement == replacement
    edit = patch.materialize()
    assert edit.file_path == second["file_path"]
    assert edit.structured_doc["datasets"][0]["fields"][1]["expression"]["sql"] == replacement


def test_complete_http_baseline(warehouse):
    client, *_ = warehouse
    prepare(warehouse)
    files = native_files()
    commit_adp(client, files)
    baseline = []
    for file in files:
        row = data(client.get(ZONE + "/files", params={"path": file["file_path"]}))["selected_file"]
        baseline.append({k: row[k] for k in ("file_path", "commit_sha", "yaml_content")})
    update = {
        **files[1],
        "operation": "update",
        "yaml_content": files[1]["yaml_content"].replace("order_code", "changed"),
    }

    def check(base):
        return data(
            client.post(ZONE + "/validate-batch", json={"files": [update], "baseline_files": base})
        )

    assert data(
        client.post(
            ZONE + "/validate-batch",
            json={"files": [{**files[1], "operation": "update"}], "baseline_files": baseline},
        )
    )["valid"]
    failure = check(baseline)
    assert not failure["valid"] and failure["issues"][0]["file_path"] == MAPPING
    for bad in (
        baseline[:-1],
        baseline + baseline[:1],
        [],
        [{**baseline[0], "commit_sha": "wrong"}, *baseline[1:]],
        [{**baseline[0], "yaml_content": "garbage"}, *baseline[1:]],
    ):
        result = check(bad)
        assert (
            not result["valid"] and result["issues"][0]["code"] == "SEMANTIC_BASE_COMMIT_CONFLICT"
        ), result


def member(warehouse, key, permission, project="proj_dw"):
    client, _, factory, _ = warehouse
    now = datetime.now(UTC)
    with factory.begin() as db:
        db.add(
            IamRole(
                role_id=key,
                name=key,
                description=key,
                permissions_json=json.dumps([permission]),
                created_at=now,
                updated_at=now,
            )
        )
    headers = _seed_user_headers(
        client.app.state.settings, user_id="usr_" + key, username=key, role_id=key
    )
    with factory.begin() as db:
        db.add(
            ProjectMember(
                project_id=project,
                user_id="usr_" + key,
                role_id=key,
                created_at=now,
                updated_at=now,
            )
        )
    return headers


def create_project(client, pid, kind="warehouse"):
    data(
        client.post(
            "/api/v1/projects",
            json={
                "id": pid,
                "name": pid,
                "type": kind,
                "default_dialect": "Doris" if kind == "warehouse" else None,
                "initial_members": [],
            },
        )
    )


def test_manual_review_permissions(warehouse):
    client, *_ = warehouse
    prepare(warehouse)
    create_project(client, "proj_other")
    author = member(warehouse, "writer", "knowledge:assets")
    reviewer = member(warehouse, "reviewer", "distill:manage")
    outsider = member(warehouse, "outsider", "knowledge:assets", "proj_other")
    other_reviewer = member(warehouse, "foreignreview", "distill:manage", "proj_other")
    files = native_files()
    payload = {"source": "manual", "title": "人工送审", "files": files}
    for user in (reviewer, outsider):
        assert (
            client.post(ZONE + "/validate-batch", json={"files": files}, headers=user).status_code
            == 403
        )
        assert client.post(REVIEW + "/proposals", json=payload, headers=user).status_code == 403
    assert (
        client.post(
            REVIEW + "/proposals", json={**payload, "source": "conversation"}, headers=author
        ).status_code
        == 403
    )
    assert data(client.post(ZONE + "/validate-batch", json={"files": files}, headers=author))[
        "valid"
    ]
    assert client.post(ZONE + "/drafts", json=files[0], headers=reviewer).status_code == 403
    proposal = data(client.post(REVIEW + "/proposals", json=payload, headers=author))
    endpoint = REVIEW + "/items/" + proposal["proposal_id"]
    decision = {
        "action": "approve",
        "expected_revision": 1,
        "expected_manifest_sha256": proposal["manifest_sha256"],
        "expected_evidence_sha256": proposal["evidence_sha256"],
    }
    for user in (author, other_reviewer):
        assert client.post(endpoint + "/decide", json=decision, headers=user).status_code == 403
    assert (
        client.patch(
            endpoint + "/draft", json={"expected_revision": 1, "files": files}, headers=reviewer
        ).status_code
        == 403
    )
    assert (
        data(client.post(endpoint + "/decide", json=decision, headers=reviewer))["commit_status"]
        == "queued"
    )


def test_published_isolation(warehouse):
    client, _, factory, _ = warehouse
    prepare(warehouse)
    commit_adp(client, native_files())
    rid = build_release(client)
    create_project(client, "proj_other")
    create_project(client, "proj_kb", "knowledge_only")
    data(
        client.put(
            "/api/v1/projects/proj_other/credentials/dtb-pull-key",
            json={"pull_key": secrets.token_urlsafe(30)},
        )
    )
    data(client.put(BASE.replace("proj_dw", "proj_other") + "/config", json=CONFIG))
    prepare(warehouse, project="proj_other")
    files = native_files()
    for file in files:
        file["yaml_content"] = file["yaml_content"].replace("air__", "other__")
    commit_adp(client, files, project="proj_other")
    other_rid = build_release(client, project="proj_other")
    assert rid != other_rid
    author = member(warehouse, "writer", "knowledge:assets")
    other = member(warehouse, "outsider", "knowledge:assets", "proj_other")
    reviewer = member(warehouse, "reviewer", "distill:manage")
    url = ZONE + "/published"
    own = data(client.get(url, headers=author))
    peer = data(client.get(url.replace("proj_dw", "proj_other"), headers=other))
    assert own["release_id"] == rid and peer["release_id"] == other_rid
    assert "metric:air__gmv" in str(own) and "other__" not in str(own)
    assert "metric:other__gmv" in str(peer) and "air__" not in str(peer)

    def denied(response, status):
        assert response.status_code == status
        for marker in ("air__", "other__", '"definition"', "SUM(pay_amount)"):
            assert marker not in response.text

    peer_url = url.replace("proj_dw", "proj_other")
    for user, path in [(reviewer, url), (other, url), (author, peer_url)]:
        denied(client.get(path, headers=user), 403)
        for version in (rid, other_rid):
            denied(client.get(path, headers=user, params={"release_id": version}), 403)
    for user, path, foreign in [(other, peer_url, rid), (author, url, other_rid)]:
        denied(client.get(path, headers=user, params={"release_id": foreign}), 409)
    denied(client.get(url.replace("proj_dw", "proj_kb")), 409)
    with factory.begin() as session:
        session.get(Project, "proj_dw").status = "archived"
    denied(client.get(url), 409)
    denied(client.get(url, params={"release_id": rid}), 409)


def test_revision_gate_and_superseded_release(warehouse):
    client, _, factory, _ = warehouse
    prepare(warehouse)
    files = native_files()
    commit_adp(client, files)
    old = build_release(client)
    url = ZONE + "/published"
    assert data(client.get(url, params={"release_id": old}))["release_id"] == old

    def replace(version, revision):
        with factory.begin() as session:
            row = session.scalar(select(Build).where(Build.release_id == version))
            inputs = json.loads(row.manifest)
            if revision is None:
                del inputs["ossie_revision"]
            else:
                inputs["ossie_revision"] = revision
            row.manifest = json.dumps(
                inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            row.published_digest = digest(row.manifest)

    for revision in (None, "old"):
        replace(old, revision)
        response = client.get(url)
        assert (
            response.status_code == 409 and response.json()["code"] == "OSSIE_REVISION_MISMATCH"
        ), response.text
        replace(old, native.REVISION)
    update = {
        **files[1],
        "operation": "update",
        "yaml_content": files[1]["yaml_content"].replace("机票成交金额", "新版金额"),
    }
    commit_adp(client, [update])
    new = build_release(client)
    assert new != old
    stale = client.get(url, params={"release_id": old})
    assert stale.is_success and "新版金额" not in stale.text and "air__gmv" in stale.text
    assert "新版金额" in client.get(url, params={"release_id": new}).text
    rollback = JOBS.removesuffix("/jobs") + f"/snapshots/{old}/rollback"
    payload = {"expected_release_id": new}
    for revision in (None, "wrong"):
        replace(old, revision)
        for response in (client.get(rollback), client.post(rollback, json=payload)):
            assert (
                response.status_code == 409 and response.json()["code"] == "OSSIE_REVISION_MISMATCH"
            ), response.text
        assert data(client.get(url))["release_id"] == new
        replace(old, native.REVISION)
    assert client.get(rollback).is_success
    data(client.post(rollback, json=payload))
    assert data(client.get(url))["release_id"] == old
