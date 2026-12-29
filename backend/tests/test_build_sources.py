"""Release input boundaries through real snapshot, approval and Git paths."""

import json

import pytest
import yaml
from native_adp_helpers import ZONE, commit_adp, native_files, prepare
from sqlalchemy import event, select
from test_document_migration import _FakeDualModelClient
from test_document_snapshots import confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_snapshot_approval import anchor, approve, proposal
from test_zone_b_publication import BASE, pull
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _air_docs

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds import pg_store, sources
from semantica_agent.modules.builds.document_policy import check_coverage
from semantica_agent.modules.builds.sources import compile_sources
from semantica_agent.modules.distillation.models import DistillationRevision
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.snapshot_store import publish


def compile_project(client, project_id="proj_kb"):
    with create_session_factory(client.app.state.engine)() as session:
        return compile_sources(session, client.app.state.settings, session.get(Project, project_id))


def test_only_selected_versions_and_reviewed_targets_link_both_ways(kb):
    client, settings = kb
    first = publish_version(client, settings)

    class Hotel(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["mentions"][0]["business_domain"] = "酒店"
            return result

    client.app.state.zone_a_migration_client = Hotel()
    confirm(client, settings, stage(client, "酒店", filename="hotel.md"))
    stage(client, "未发布")
    target = "concept:air__order_code"
    draft = proposal(
        client,
        files=[native_files()[0]],
        evidence_items=[dict(anchor(first), target_ref=target, start_line=2, end_line=3)],
    )
    before = compile_project(client)
    assert before["c_commit"] == "empty_tree" and before["b_version"] is None
    assert target not in str(before) and "未发布" not in str(before)
    assert approve(client, draft).status_code == 200
    assert before == compile_project(client)
    response = client.post(
        "/api/v1/knowledge/proj_kb/zone-c/commits",
        json={"proposal_id": draft["proposal_id"], "revision": 1},
    )
    assert response.is_success, response.text
    view = compile_project(client)
    assert view == json.loads(json.dumps(compile_project(client)))
    assert view["c_commit"] != "empty_tree"
    mentions = {m["business_domain"]: m for m in view["mentions"]}
    assert set(mentions) == {"机票", "酒店"}
    assert {m["normalized_term"] for m in mentions.values()} == {"有效订单"}
    nodes = {g["id"]: g for g in view["graph"]}
    air = mentions["机票"]["mention_id"]
    assert air in nodes[target]["sources"]
    assert target in nodes[air]["reverse_refs"]
    assert not nodes[mentions["酒店"]["mention_id"]]["reverse_refs"]
    assert view["documents"][first["doc_id"]]["version_id"] == first["version_id"]
    assert all(not row.get("sql_eligible") for row in view["graph"])
    assert "未发布" not in str(view)
    assert any("初版" in c["text"] and c["start_line"] == 1 for c in view["chunks"])
    factory = create_session_factory(client.app.state.engine)
    with factory.begin() as s:
        review = s.scalar(select(DistillationRevision))
        original = review.evidence_items_json
        review.evidence_items_json = "[]"
    with pytest.raises((AppError, ValueError)):
        compile_project(client)
    with factory.begin() as s:
        s.scalar(select(DistillationRevision)).evidence_items_json = original
    publish_version(client, settings, "新版")
    with pytest.raises((AppError, ValueError)):
        compile_project(client)


def test_inaccessible_active_snapshot_is_not_an_empty_project(kb):
    client, settings = kb
    publish_version(client, settings)
    version = compile_project(client)["a_version"]
    root = settings.resolved_zone_a_snapshot_root
    offline = root.rename(root.with_name("offline"))
    for empty_mount in (False, True):
        if empty_mount:
            root.mkdir(exist_ok=True)
        with pytest.raises(AppError) as error:
            compile_project(client)
        assert error.value.status_code == 404 and error.value.code == "DOC_VERSION_NOT_FOUND"
    root.rmdir()
    offline.rename(root)
    assert compile_project(client)["a_version"] == version


def prepare_warehouse(warehouse, *, ticket_grain=None, without_grain=False):
    client, gateway, factory, root = warehouse
    docs = _air_docs()
    template = gateway.tables_rows[0]
    gateway.tables_rows = []
    for i, ds in enumerate(
        yaml.safe_load(docs["semantic_models/air.semantic_model.yaml"])["datasets"]
    ):
        grain = ds["nonportable_extensions"][0]["data"]["grain"]
        if ds["name"] == "tickets" and ticket_grain:
            grain = ticket_grain
        for n, field in enumerate(ds["fields"], 1):
            name = field["expression"]["sql"]
            gateway.tables_rows.append(
                {
                    **template,
                    "table_id": i + 101,
                    "table_name": ds["source"].split(".")[-1],
                    "column_name": name,
                    "grain": grain if n == 1 and not without_grain else [],
                    "seq_no": 10001 if name == "day_num" else n,
                    "data_type": "BIGINT" if name.endswith(("_cnt", "_amt")) else "STRING",
                }
            )
    batch = pull(client)
    with pytest.raises((AppError, ValueError)):
        compile_project(client, "proj_dw")
    with factory() as s:
        row = s.get(DtbPullBatch, batch["batch_id"])
        tables = list(
            s.scalars(select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == row.batch_id))
        )
        publish(root, json.loads(row.manifest_json), tables)
    assert client.post(BASE + "/batches/" + batch["batch_id"] + "/confirm-import").is_success
    commit_adp(
        client,
        [dict(file_path=p, operation="create", yaml_content=text) for p, text in docs.items()],
    )
    return batch


def test_compile_reads_each_delivered_table_once(warehouse):
    client = warehouse[0]
    batch = prepare(warehouse)
    engine = client.app.state.engine
    queries = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "FROM zone_b_table_snapshots" in statement:
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        view = compile_project(client, "proj_dw")
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert view["b_version"] == batch["batch_id"]
    assert any(chunk["zone"] == "B" for chunk in view["chunks"])
    assert len(queries) == 1


def test_structural_index_and_pg_projection_without_grain_or_join_proofs(warehouse):
    client = warehouse[0]
    batch = prepare_warehouse(warehouse, without_grain=True)
    view = compile_project(client, "proj_dw")
    nodes = {node["id"]: node for node in view["graph"]}
    chunks = {chunk["source"] for chunk in view["chunks"]}
    join = "join:air__ticket_terminal"
    binding = "binding:air__terminal_android"
    table = "hive.air_dw.dim_client_terminal"
    table_node = nodes["table:" + table]
    assert not table_node["payload"]["grain_candidates"]
    bound = ("dataset:air.terminals", "field:air.terminals.os", binding)
    for ref in (*bound, "metric:air__net_sales_amt", join):
        assert nodes[ref]["sql_eligible"] is True
        assert ref in chunks
        item = view["evidence"][ref]
        assert item["status"] == "valid" and item["sql_eligible"] is True
        assert item["batch_id"] == batch["batch_id"]
    for ref in bound:
        item = view["evidence"][ref]
        assert item["table_ref"] == table
        assert item["schema_core_hash"] == table_node["schema_core_hash"]
    assert view["evidence"][binding]["column"] == "os_platform_code"
    assert view["build_contract_version"] == "s18.0"
    assert view["parser_versions"]["compiler"] == 2
    assert not {"join_proofs", "join_failures", "grain_proofs"}.intersection(view)

    view["index_config"] = dict(
        backend="postgresql",
        model="fixture",
        dim=32,
        model_version="1",
        preprocessing_version="1",
        card_version="1",
        tokenizer_version="1",
    )
    view["dictionary"] = []
    projection = pg_store._project(view)
    assert ("graph", join) in projection.members
    assert any(card["source_ref"] == join for card in projection.cards.values())
    view["join_proofs"] = {
        join: dict(scope=dict(project_id="proj_dw", ref=join), report_sha256="0" * 64)
    }
    with pytest.raises(ValueError, match="mismatched join proof"):
        pg_store._project(view)


def test_missing_table_keeps_declared_evidence_without_dangling_graph_edges(warehouse, monkeypatch):
    client = warehouse[0]
    prepare(warehouse)
    commit_adp(client, native_files())
    table = "hive.air_dw.eligible_orders"
    original = sources._warehouse

    def dropped_table(session, settings, project_id, view, nodes):
        original(session, settings, project_id, view, nodes)
        nodes.pop("table:" + table)
        view["chunks"] = [c for c in view["chunks"] if c["source"] != "table:" + table]

    monkeypatch.setattr(sources, "_warehouse", dropped_table)
    view = compile_project(client, "proj_dw")
    nodes = {node["id"]: node for node in view["graph"]}
    ref = "dataset:air_order.orders"
    assert view["coverage_index"][table]["dataset_refs"] == [ref]
    assert "table:" + table in view["evidence"][ref]["sources"]
    assert view["evidence"][ref]["schema_core_hash"] is None
    assert nodes[ref]["sql_eligible"] and any(c["source"] == ref for c in view["chunks"])
    for node in nodes.values():
        for source in node["sources"]:
            assert node["id"] in nodes[source]["reverse_refs"]


def test_deprecated_definition_is_quarantined(kb, monkeypatch):
    client, _ = kb
    ref = "concept:air__order_code"
    original = sources.build_assets

    def deprecated_assets(*args, **kwargs):
        assets = original(*args, **kwargs)
        assets[ref].payload["deprecated"] = {"reason": "历史定义"}
        return assets

    commit_adp(client, [native_files()[0]], project="proj_kb")
    monkeypatch.setattr(sources, "build_assets", deprecated_assets)
    view = compile_project(client)
    assert view["quarantine"][ref] == ["已废弃：历史定义"]
    assert all(node["id"] != ref for node in view["graph"])
    assert all(chunk["source"] != ref for chunk in view["chunks"])


def test_coverage_ignores_legacy_quarantine_but_rejects_lost_or_stale_targets():
    ref = "metric:air__gmv"
    path = "semantic_models/air_order.semantic_model.yaml"
    node = dict(id=ref, zone="C", file_path=path)
    review = dict(anchors=[["doc", "version"]])
    active = dict(graph=[node], reviews={path: review}, evidence={}, quarantine={})
    legacy = dict(active, graph=[], evidence={ref: node}, quarantine={ref: ["unverified"]})
    check_coverage(legacy, active)
    with pytest.raises(AppError):
        check_coverage(active, legacy)
    with pytest.raises(AppError):
        check_coverage(active, dict(active, reviews={path: dict(review, stale_targets=[ref])}))


def test_delivery_is_verified_and_self_asserted_join_is_rejected(warehouse):
    client, _, _, root = warehouse
    batch = prepare(warehouse)
    files = native_files()
    # A document cannot grant itself JOIN eligibility in this subset.
    model = yaml.safe_load(files[1]["yaml_content"])
    model["relationships"] = [{"name": "ticket_terminal", "verified": True}]
    invalid = client.post(
        ZONE + "/validate-batch",
        json={
            "files": [
                files[0],
                {
                    "file_path": files[1]["file_path"],
                    "operation": "create",
                    "structured_doc": model,
                },
                files[2],
            ]
        },
    ).json()["data"]
    assert not invalid["valid"] and invalid["issues"][0]["path"].startswith("relationships")
    commit_adp(client, files)
    view = compile_project(client, "proj_dw")
    assert view["b_version"] == batch["batch_id"]
    assert view["templates"] == {"ontology": 1, "mapping": 1, "semantic": 1, "knowledge": 1}
    assert view["scope_hash"] and view["mapping_sha256"]
    assert "ticket_terminal" not in str(view["graph"] + view["chunks"])
    assert view["evidence"]["binding:air__order_code"]["sql_eligible"]
    assert any(g["id"] == "metric:air__gmv" for g in view["graph"])
    root.rename(root.with_name("offline-b"))
    with pytest.raises((AppError, ValueError)):
        compile_project(client, "proj_dw")


def test_long_lines_keep_original_section_identity_and_line_range(kb):
    client, settings = kb
    for name, budget in settings.platform_model_budgets.items():
        settings.platform_model_budgets[name] = budget.model_copy(
            update={"window": 64000, "target_input": 48000}
        )
    publish_version(client, settings, "长段" * 1800)
    view = compile_project(client)
    nodes = {node["id"]: node for node in view["graph"]}
    rows = view["chunks"]
    assert len({row["id"] for row in rows}) == len(rows)
    assert all(row["source"] in nodes and nodes[row["source"]]["kind"] == "section" for row in rows)
    assert all(row["start_line"] == row["end_line"] == 2 for row in rows if "长段" in row["text"])
    assert sum(row["text"].count("长") for row in rows) == 1800


def test_unrecorded_git_commit_cannot_be_treated_as_empty_tree(kb):
    from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter

    client, settings = kb
    adapter = ZoneCGitAdapter(settings.resolved_zone_c_git_root / "proj_kb")
    adapter.ensure_repo()
    assert compile_project(client)["c_commit"] == "empty_tree"
    adapter.commit_files_atomically(
        files=[(native_files()[0]["file_path"], native_files()[0]["yaml_content"])],
        commit_message="模拟 Git 完成后中断",
        trailers={},
    )
    with pytest.raises((AppError, ValueError)):
        compile_project(client)


def test_releases_pin_selected_document_until_new_build(kb):
    from semantica_agent.modules.builds.views import read_release
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, settings = kb
    engine = client.app.state.engine
    with create_session_factory(engine)() as session:
        uid = session.get(Project, "proj_kb").created_by

    def build(*, replay=False):
        response = client.post(
            "/api/v1/builds/proj_kb/jobs", json={"mode": "full", "trigger_reason": "核对文档"}
        )
        assert response.is_success, response.text
        job_id = response.json()["data"]["job_id"]
        expected = "not_claimed" if replay else "succeeded"
        assert run_claimed_job(engine, job_id, settings=settings) == expected
        return read_release(engine, settings, "proj_kb", user_id=uid)

    first = publish_version(client, settings)
    old = build()
    stage(client, "待审核")
    assert build(replay=True).release_id == old.release_id
    second = publish_version(client, settings, "证据更新")
    assert read_release(engine, settings, "proj_kb", user_id=uid).release_id == old.release_id
    new = build()
    archived = read_release(engine, settings, "proj_kb", user_id=uid, release_id=old.release_id)
    assert archived.release_id != new.release_id
    for release, task, expected, forbidden in [
        (archived, first, "初版", "证据更新"),
        (new, second, "证据更新", "初版"),
    ]:
        chunks = release.manifest["chunks"]
        assert {row["version_id"] for row in chunks} == {task["version_id"]}
        assert expected in str(chunks) and forbidden not in str(chunks)
        assert "待审核" not in str(release.manifest)


@pytest.mark.parametrize("name", ["air", "hotel", "sales_2026"])
def test_standalone_scenarios_rejected_before_commit(kb, name):
    client, _ = kb
    before = compile_project(client)
    response = client.post(
        "/api/v1/knowledge/proj_kb/zone-c/validate-batch",
        json={
            "files": [
                {
                    "file_path": f"scenarios/{name}.yaml",
                    "operation": "create",
                    "yaml_content": "layer: scenario\ntemplate_version: 1\nscenarios: []",
                }
            ]
        },
    )
    invalid = response.json()["data"]
    assert not invalid["valid"] and invalid["issues"][0]["code"] == "SEMANTIC_INVALID_PATH"
    assert compile_project(client) == before and "scenario" not in before["templates"]
