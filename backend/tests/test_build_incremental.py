"""S07.2 incremental publication, automatic outbox and failure boundaries."""

import json

import pytest
from native_adp_helpers import approve
from sqlalchemy import select
from test_build_sources import compile_project, prepare_warehouse
from test_document_snapshots import ZONE, confirm, publish_version, stage
from test_document_snapshots import kb as kb
from test_native_knowledge_topics import sources as sources
from test_snapshot_approval import anchor, proposal
from test_zone_b_publication import BASE, CONFIG
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import NET, REFUND, _next

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.policy import baseline
from semantica_agent.modules.builds.sources import compile_sources
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.models import Project

URL = "/api/v1/builds/proj_kb/jobs"


def submit(client, mode="incremental", url=URL):
    res = client.post(url, json={"mode": mode, "trigger_reason": "更新"})
    assert res.status_code == 200, res.text
    return res.json()["data"]["job_id"]


def execute(client, job):
    state = client.app.state
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"


def test_incremental_add_retains_old_chunks_and_reuses_same_full_result(kb):
    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    old = client.get(URL).json()["data"]["current"]
    confirm(client, settings, stage(client, "新增", filename="hotel.md"))
    job = submit(client)
    execute(client, job)
    page = client.get(URL).json()["data"]
    assert page["current"]["mode"] == "incremental"
    assert page["current"]["chunk_total"] > old["chunk_total"] > 0
    assert page["current"]["reused_chunks"] == old["chunk_total"]
    assert submit(client, "full") == job


def test_jobs_focus_outside_page_is_project_scoped(kb):
    client, settings = kb
    publish_version(client, settings)
    first = submit(client, "full")
    execute(client, first)
    confirm(client, settings, stage(client, "新增", filename="hotel.md"))
    second = submit(client)
    execute(client, second)
    page = client.get(URL, params={"page_size": 1, "job_id": first}).json()["data"]
    assert [item["job_id"] for item in page["items"]] == [second]
    assert page["focused_job"]["job_id"] == first
    assert client.post(
        "/api/v1/projects",
        json=dict(id="proj_other", name="其他项目", type="knowledge_only", initial_members=[]),
    ).is_success
    other = URL.replace("proj_kb", "proj_other")
    assert client.get(other, params={"job_id": first}).json()["data"]["focused_job"] is None
    assert client.get(URL, params={"job_id": "unknown"}).json()["data"]["focused_job"] is None


def test_evidence_only_approval_is_pending_until_publication(warehouse, sources):
    from native_adp_helpers import JOBS, REVIEW, build_release, data
    from test_evidence_only_release import approve as approve_evidence
    from test_evidence_only_release import read, run, workbench
    from test_native_knowledge_topics import bind, commit, propose, topic

    client = warehouse[0]
    original, revised = sources("初版"), sources("修订")
    commit(client, propose(client, [topic()], bind([original])))
    release = build_release(client)
    catalog = read(client, release)
    draft = data(client.post(REVIEW + "/proposals", json=workbench(catalog, revised)))
    approve_evidence(client, draft)
    page = data(client.get(JOBS))
    assert page["latest_c_commit"] == page["current"]["c_commit"]
    assert page["latest_c_evidence_pending"]
    assert run(client) != release
    assert not data(client.get(JOBS))["latest_c_evidence_pending"]


def test_authenticated_delivery_events_coalesce_behind_active_job(warehouse):
    from test_zone_b_publication import pull

    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
    from semantica_agent.modules.warehouse.snapshot_store import publish

    client, gateway, factory, root = warehouse
    state = client.app.state
    url = URL.replace("proj_kb", "proj_dw")

    def deliver():
        batch = pull(client)["batch_id"]
        with factory() as s:
            row = s.get(DtbPullBatch, batch)
            publish(
                root,
                json.loads(row.manifest_json),
                list(
                    s.scalars(
                        select(ZoneBTableSnapshot).where(ZoneBTableSnapshot.batch_id == batch)
                    )
                ),
            )
        res = client.post(BASE + "/batches/" + batch + "/confirm-import")
        assert res.is_success, res.text
        return res.json()["data"]

    def scan():
        from semantica_agent.db.engine import create_db_engine

        engine = create_db_engine(state.settings.database_url)
        try:
            drain(engine, state.settings)
        finally:
            engine.dispose()
        return client.get(url).json()["data"]

    def history():
        return {item["batch_id"]: item for item in client.get(BASE).json()["data"]["items"]}

    first = deliver()
    assert scan()["total"] == 0
    full = submit(client, "full", url)
    assert history()[first["batch_id"]]["build_task_id"] == full
    execute(client, full)
    published = history()[first["batch_id"]]
    assert published["build_status"] == "published" and published["build_is_current"]
    assert published["build_task_id"] == full != published["build_job_id"]
    assert published["build_release_id"] == scan()["current"]["release_id"]
    assert scan()["total"] == 1
    gateway.tables_rows[0]["table_comment"] = "变更一"
    queued = deliver()
    job = scan()["active_job_id"]
    assert job == queued["build_job_id"]
    assert history()[queued["batch_id"]]["build_status"] == "queued"
    gateway.tables_rows[0]["table_comment"] = "变更二"
    second = deliver()
    gateway.tables_rows[0]["table_comment"] = "变更三"
    last = deliver()
    assert scan()["total"] == 2
    assert run_claimed_job(state.engine, job, settings=state.settings) == "failed"
    page = scan()
    assert page["total"] == 3 and page["active_job_id"] == last["build_job_id"]
    execute(client, last["build_job_id"])
    final = scan()
    assert final["current"]["b_version"] == last["batch_id"]
    assert final["current"]["mode"] == "incremental"
    items = history()
    assert not items[first["batch_id"]]["build_is_current"]
    failed = items[queued["batch_id"]]
    assert failed["build_status"] == "failed" and failed["build_error_code"]
    assert items[second["batch_id"]]["build_status"] == "superseded"
    assert items[last["batch_id"]]["build_is_current"]
    assert items[last["batch_id"]]["build_release_id"] == final["current"]["release_id"]

    from sqlalchemy import event

    reads = []

    def capture(conn, cursor, statement, params, context, many):
        if "dtb_pull_batches" in statement:
            reads.append(statement)

    event.listen(state.engine, "before_cursor_execute", capture)
    try:
        drain(state.engine, state.settings)
    finally:
        event.remove(state.engine, "before_cursor_execute", capture)
    assert len(reads) <= 1  # No per-event ownership or baseline reads for an idle project.
    assert not any("raw_tables_json" in sql or "manifest_json" in sql for sql in reads)
    assert scan()["total"] == 3
    with factory() as session:
        merged = session.get(BackgroundJob, second["build_job_id"])
        assert merged.state == "pending_dispatch" and not merged.result_json


def test_proof_free_full_and_incremental_publish_structural_assets(warehouse):
    client, gateway, factory, _ = warehouse
    url = URL.replace("proj_kb", "proj_dw")
    prepare_warehouse(warehouse, without_grain=True)
    refs = {REFUND, NET, "join:air__ticket_terminal"}
    for mode in ("full", "incremental"):
        if mode == "incremental":
            row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
            row["column_name"] = "refund_new"
            _next(warehouse)
        job = submit(client, mode, url)
        execute(client, job)
        current = client.get(url).json()["data"]["current"]
        assert current["job_id"] == job and current["mode"] == mode
        with factory() as session:
            view = baseline(session, "proj_dw", current["release_id"])
        assert not view.get("grain_proofs") and not view.get("join_proofs")
        assert refs <= {node["id"] for node in view["graph"]}
        assert refs <= {chunk["source"] for chunk in view["chunks"]}
    assert submit(client, "full", url) == job


@pytest.mark.parametrize("upgrade", [False, True])
def test_approved_commit_dispatches_only_after_git_and_upgrades_compiler(kb, monkeypatch, upgrade):
    from semantica_agent.modules.builds import sources
    from semantica_agent.modules.builds.events import drain

    client, settings = kb
    engine = client.app.state.engine
    first = publish_version(client, settings)

    def legacy_sources(*args, **kwargs):
        inputs = compile_sources(*args, **kwargs)
        inputs["parser_versions"]["compiler"] = 1
        inputs["build_contract_version"] = "s17.5"
        return inputs

    with monkeypatch.context() as patch:
        if upgrade:
            patch.setattr(sources, "compile_sources", legacy_sources)
        execute(client, submit(client, "full"))
    draft = proposal(
        client,
        evidence_items=[
            dict(anchor(first), target_ref="concept:air__order_code", start_line=2, end_line=3)
        ],
    )
    response = approve(client, draft, project="proj_kb")
    assert response.is_success, response.text
    drain(engine, settings)
    assert client.get(URL).json()["data"]["total"] == 1
    response = client.post(
        "/api/v1/knowledge/proj_kb/zone-c/commits",
        json={"proposal_id": draft["proposal_id"], "revision": 1},
    )
    assert response.is_success
    if upgrade:
        manual = client.post(URL, json=dict(mode="incremental", trigger_reason="手动"))
        assert manual.status_code == 409 and manual.json()["code"] == "FULL_BUILD_REQUIRED"
    drain(engine, settings)
    job = client.get(URL).json()["data"]["active_job_id"]
    assert job == response.json()["data"]["build_job_id"]
    execute(client, job)
    drain(engine, settings)
    page = client.get(URL).json()["data"]
    assert page["total"] == 2 and page["active_job_id"] is None
    assert page["current"]["mode"] == ("full" if upgrade else "incremental")
    assert page["current"]["c_commit"] != "empty_tree"


def test_tightened_deletion_limit_after_import(warehouse):
    client, gateway, _, _ = warehouse
    url = URL.replace("proj_kb", "proj_dw")
    relaxed = dict(CONFIG, max_deletions=1, max_table_drop_ratio=0.5, max_column_drop_ratio=0.5)
    assert client.put(BASE + "/config", json=relaxed).is_success
    gateway.tables_rows.append(dict(gateway.tables_rows[0], table_id=123, table_name="tmp_new"))
    _next(warehouse)
    original = submit(client, "full", url)
    execute(client, original)
    gateway.tables_rows.pop()
    _next(warehouse)
    tightened = dict(CONFIG, max_deletions=0, max_table_drop_ratio=0.10, max_column_drop_ratio=0.15)
    assert client.put(BASE + "/config", json=tightened).is_success
    job = submit(client, url=url)
    execute(client, job)
    assert client.get(url).json()["data"]["current"]["job_id"] == job


def test_new_mentions_and_withdrawal_update_reviewed_links(kb):
    client, settings = kb
    first = publish_version(client, settings)
    target = "concept:air__order_code"
    draft = proposal(
        client, evidence_items=[dict(anchor(first), target_ref=target, start_line=2, end_line=3)]
    )
    response = approve(client, draft, project="proj_kb")
    assert response.is_success, response.text
    assert client.post(
        "/api/v1/knowledge/proj_kb/zone-c/commits",
        json={"proposal_id": draft["proposal_id"], "revision": 1},
    ).is_success
    before = compile_project(client)
    from test_document_migration import _FakeDualModelClient

    class OtherScope(_FakeDualModelClient):
        def generate_structured_candidates(self, **kwargs):
            result = super().generate_structured_candidates(**kwargs)
            result["mentions"][0]["applicable_scope"] = "财务订单"
            return result

    client.app.state.zone_a_migration_client = OtherScope()
    confirm(client, settings, stage(client, "财务", filename="finance.md"))
    scoped = compile_project(client)
    assert scoped["mentions"] != before["mentions"]
    client.app.state.zone_a_migration_client = _FakeDualModelClient()
    confirm(client, settings, stage(client, "补充", filename="new.md"))
    added = compile_project(client)
    assert len(added["mentions"]) > len(scoped["mentions"])
    assert client.patch(
        ZONE + "/documents/" + first["doc_id"] + "/flags", json={"is_deprecated": True}
    ).is_success
    with create_session_factory(client.app.state.engine)() as session:
        current = compile_sources(
            session, settings, session.get(Project, "proj_kb"), allow_stale=True
        )
    assert first["doc_id"] not in next(n for n in current["graph"] if n["id"] == target)["sources"]


def test_only_committed_remap_updates_the_indexed_column(warehouse):
    from semantica_agent.modules.distillation.models import DistillationRevision

    client, gateway, factory, _ = warehouse
    prepare_warehouse(warehouse)
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_name"] = "refunded_ticket_cnt"
    missing = _next(warehouse)
    assert REFUND in {node["id"] for node in missing["graph"]}
    zone = "/api/v1/knowledge/proj_dw/zone-c"
    preview = client.post(
        zone + "/mapping-ledger/preview",
        json=dict(
            batch_id=missing["b_version"],
            commit_sha=missing["c_commit"],
            action="remap",
            dataset="air.sales",
            field="refunded",
            column="refunded_ticket_cnt",
        ),
    )
    assert preview.is_success, preview.text
    data = preview.json()["data"]
    response = client.post(
        zone + "/drafts",
        json=dict(
            operation="update",
            file_path=data["file_path"],
            base_commit=data["base_commit"],
            yaml_content=data["yaml_content"],
            mapping_batch_id=missing["b_version"],
            mapping_commit_sha=missing["c_commit"],
        ),
    )
    assert response.is_success, response.text
    with factory() as session:
        rev = session.scalars(
            select(DistillationRevision).order_by(DistillationRevision.created_at.desc())
        ).first()
        proposal_id = rev.proposal_id
        approval = dict(
            action="approve",
            expected_revision=1,
            expected_manifest_sha256=rev.manifest_sha256,
            expected_evidence_sha256=rev.evidence_sha256,
        )
    assert client.post(
        f"/api/v1/distillation/proj_dw/items/{proposal_id}/decide", json=approval
    ).is_success
    assert compile_project(client, "proj_dw") == missing
    response = client.post(zone + "/commits", json={"proposal_id": proposal_id, "revision": 1})
    assert response.is_success, response.text
    fixed = compile_project(client, "proj_dw")
    assert fixed["c_commit"] != missing["c_commit"]
    assert fixed["evidence"]["field:air.sales.refunded"]["column"] == "refunded_ticket_cnt"


def test_assess_rejects_missing_document_without_withdrawal_event(kb):
    from semantica_agent.modules.builds.policy import assess

    client, settings = kb
    publish_version(client, settings)
    previous = dict(compile_project(client), index_config={"backend": "local"})
    assert previous["documents"]
    truncated = dict(previous, a_version="a_snap_empty", documents={})
    with create_session_factory(client.app.state.engine)() as session:
        project = session.get(Project, "proj_kb")
        for mode in ("incremental", "full"):
            with pytest.raises(ValueError, match="Missing withdrawal evidence"):
                assess(session, project, previous, truncated, mode)
