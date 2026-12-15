"""Release input boundaries through real snapshot, approval and Git paths."""

import json

import pytest
import yaml
from sqlalchemy import select
from test_document_migration import _FakeDualModelClient
from test_document_snapshots import confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_snapshot_approval import anchor, approve, proposal
from test_zone_b_publication import BASE, pull
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _air_docs

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.sources import compile_sources
from semantica_agent.modules.distillation.models import DistillationRevision
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.usecases import commit_zone_c_file_baseline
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
    target = "concept:air__carrier_code"
    draft = proposal(
        client, evidence_items=[dict(anchor(first), target_ref=target, start_line=2, end_line=3)]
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
    root = settings.resolved_zone_a_snapshot_root
    root.rename(root.with_name("offline"))
    with pytest.raises((AppError, ValueError)):
        compile_project(client)


def prepare_warehouse(warehouse):
    client, gateway, factory, root = warehouse
    docs = _air_docs()
    template = gateway.tables_rows[0]
    gateway.tables_rows = []
    for i, ds in enumerate(yaml.safe_load(docs["mappings/air.mapping.yaml"])["datasets"]):
        for n, field in enumerate(ds["fields"].values(), 1):
            name = field["column"]
            gateway.tables_rows.append(
                {
                    **template,
                    "table_id": i + 101,
                    "table_name": ds["table_ref"].split(".")[-1],
                    "column_name": name,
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
        uid = row.triggered_by_user_id
    for path, content in docs.items():
        commit_zone_c_file_baseline(
            client.app.state.engine,
            "proj_dw",
            file_path=path,
            yaml_content=content,
            actor_user_id=uid,
            zone_c_git_root=client.app.state.settings.resolved_zone_c_git_root,
        )
    assert client.post(BASE + "/batches/" + batch["batch_id"] + "/confirm-import").is_success
    return batch


def test_physical_proofs_are_bound_to_delivery_and_unverified_join_is_absent(warehouse):
    client, _, _, root = warehouse
    batch = prepare_warehouse(warehouse)
    view = compile_project(client, "proj_dw")
    assert view["b_version"] == batch["batch_id"]
    assert view["templates"] == {"ontology": 3, "mapping": 1, "semantic": 2}
    assert view["scope_hash"] and view["mapping_sha256"]
    join = "join:air__ticket_terminal"
    assert join in view["quarantine"] and not view["evidence"][join]["sql_eligible"]
    assert join not in str(view["graph"] + view["chunks"])
    assert view["evidence"]["binding:air__sales_android"]["sql_eligible"]
    assert any(g["id"] == "metric:air__net_sales_amt" for g in view["graph"])
    root.rename(root.with_name("offline-b"))
    with pytest.raises((AppError, ValueError)):
        compile_project(client, "proj_dw")


def test_long_lines_keep_original_section_identity_and_line_range(kb):
    client, settings = kb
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
        files=[("ontology/air.yaml", _air_docs()["ontology/air.yaml"])],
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


def test_only_projects_with_scenario_files_pin_the_optional_template(kb):
    client, settings = kb
    assert "scenario" not in compile_project(client)["templates"]
    with create_session_factory(client.app.state.engine)() as session:
        uid = session.get(Project, "proj_kb").created_by
    commit_zone_c_file_baseline(
        client.app.state.engine,
        "proj_kb",
        file_path="scenarios/air.yaml",
        yaml_content="""layer: scenario
template_version: 1
scenarios:
  - ref: scenario:air__adp
    display_name: 机票 ADP
    description: 场景组织清单
""",
        actor_user_id=uid,
        zone_c_git_root=settings.resolved_zone_c_git_root,
    )
    view = compile_project(client)
    assert view["templates"]["scenario"] == 1
    assert "scenario:air__adp" not in str(view["graph"] + view["chunks"])
