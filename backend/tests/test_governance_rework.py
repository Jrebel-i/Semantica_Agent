"""Review revisions, reanalysis and original feedback at the public S17.12 boundaries."""

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_document_snapshots import confirm, stage
from test_frozen_sources import publish
from test_migration_delivery import (
    COMMIT,
    ONTOLOGY,
    ROOT,
    TASKS,
    PlatformModels,
    baseline,
    decision,
    ok,
    scanned,
    synthesize,
)
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.jobs.usecases import claim_job


def setup(warehouse, monkeypatch, source="coldstart", *, unedited=False):
    baseline(warehouse, source)
    prior = scanned(warehouse, source, monkeypatch, unedited=unedited)
    preview, run, task = synthesize(warehouse, prior, adopt=False, original=unedited)
    return (
        ROOT + "/items/" + prior["proposal_id"],
        preview,
        ROOT + "/synthesis-runs/" + run["synthesis_run_id"],
        task,
    )


def adopt(client, path, preview):
    return client.patch(
        path + "/draft",
        json=dict(expected_revision=preview["revision"], preview_id=preview["preview_id"]),
    )


def reanalyze(client, url, version):
    receipt = ok(
        client.post(url + "/reanalyze", json=dict(expected_version=version, idempotency_key="new"))
    )
    model = PlatformModels()
    state = client.app.state
    result = analyze(
        state.engine,
        state.settings,
        receipt["synthesis_run_id"],
        client=model,
        job=claim_job(state.engine, receipt["job_id"]),
    )
    return result, model.requests


@pytest.mark.parametrize("source", ["gaps", "conversation", "correction", "coldstart"])
def test_original_feedback_has_one_concept_and_valid_rule_refs(warehouse, monkeypatch, source):
    client = warehouse[0]
    path, preview, _, _ = setup(warehouse, monkeypatch, source, unedited=True)
    original = ok(client.get(path))
    item = ok(adopt(client, path, preview))
    docs = [f["structured_doc"] for f in item["files"] if f["layer"] == "ontology"]
    concepts = [c["annotations"]["semantica"] for d in docs for c in d["ontology"]]
    assert len({c["display_name"] for c in concepts}) == len(concepts), concepts
    (target,) = [c for c in concepts if c["display_name"] == "有效订单"]
    rules = [
        r for d in docs for r in d.get("annotations", {}).get("semantica", {}).get("rules", [])
    ]
    assert rules and all(r["concept_refs"] == [target["ref"]] for r in rules)
    for file in original["files"]:
        if file["layer"] == "ontology":
            for concept in file["structured_doc"]["ontology"]:
                assert concept["annotations"]["semantica"] in concepts


def test_preserves_mapping_to_draft_concept_and_blocks_incompatible_edit(warehouse, monkeypatch):
    from native_adp_helpers import MAPPING
    from test_native_scoped_metrics import documents, extension

    client = warehouse[0]
    baseline(warehouse, "gaps")
    prior = scanned(warehouse, "gaps", monkeypatch, unedited=True)
    path = ROOT + "/items/" + prior["proposal_id"]
    (original,) = prior["files"]
    doc = original["structured_doc"]
    concept = next(
        c for c in doc["ontology"] if c["annotations"]["semantica"]["display_name"] == "有效订单"
    )
    ref = concept["annotations"]["semantica"]["ref"]
    mapping = documents()[MAPPING]
    mapping["ontology_ref"]["name"] = doc["name"]
    mapping["concept_mappings"].append(
        dict(mapping["concept_mappings"][0], concept=concept["concept"])
    )
    extension(mapping)["bindings"].append(
        dict(
            extension(mapping)["bindings"][0],
            ref="binding:review__order",
            concept_ref=ref,
            role_alias="review_order",
        )
    )
    files = [
        dict(file_path=original["file_path"], structured_doc=doc, operation=original["operation"]),
        dict(
            file_path=MAPPING,
            structured_doc=mapping,
            operation="update",
        ),
    ]
    current = ok(client.patch(path + "/draft", json=dict(expected_revision=1, files=files)))
    preview, run, _ = synthesize(warehouse, current, adopt=False, original=True)
    assert len(preview["draft"]["files"]) == 2
    assert any(
        "binding:review__order" in f["yaml_content"] and ref in f["yaml_content"]
        for f in preview["draft"]["files"]
    )
    concept["description"] = "不要求出票，包含测试单。"
    updated = ok(client.patch(path + "/draft", json=dict(expected_revision=2, files=files)))
    result = ok(client.get(ROOT + "/synthesis-runs/" + run["synthesis_run_id"]))
    assert result["phase"] == "blocked" and "业务分歧" in result["blocker"]
    assert ok(client.get(path + "/re-reason")) is None
    assert ok(client.get(path))["files"] == updated["files"]


def test_completed_preview_rebases_unrelated_edit_without_model(warehouse, monkeypatch):
    client = warehouse[0]
    path, old, url, _ = setup(warehouse, monkeypatch)
    usage = ok(client.get(url))["usage"]
    monkeypatch.setattr(
        PlatformModels, "complete", lambda *a, **kw: pytest.fail("unexpected model")
    )
    current = _edit_without_rebilling(client, path, old, url, usage)
    adopted = ok(adopt(client, path, current))
    assert adopted["summary"] == "人工补充说明"
    assert ok(client.post(path + "/decide", json=decision(adopted)))["status"] == "approved"


def _edit_without_rebilling(client, path, preview, url, usage):
    stale = []
    for rev, summary in enumerate(("重分析中编辑", "人工补充说明"), 2):
        stale.append(preview)
        edited = ok(
            client.patch(path + "/draft", json=dict(expected_revision=rev, summary=summary))
        )
        for previous in stale:
            assert adopt(client, path, previous).status_code == 409
        preview = ok(client.get(path + "/re-reason"))
        assert preview and preview["revision"] == edited["current_revision"] == rev + 1
        assert ok(client.get(url))["usage"] == usage
    return preview


def test_reopen_replans_without_billing_after_rejection(warehouse, monkeypatch):
    client = warehouse[0]
    path, old, url, _ = setup(warehouse, monkeypatch)
    usage = ok(client.get(url))["usage"]
    item = ok(client.get(path))
    ok(
        client.post(
            path + "/decide", json=dict(decision(item), action="reject", comment="重新核实")
        )
    )
    assert adopt(client, path, old).status_code == 409
    reopened = ok(client.post(path + "/reopen", json=dict(expected_revision=2)))
    fresh = ok(client.get(path + "/re-reason"))
    assert fresh and fresh["revision"] == reopened["current_revision"] == 3
    assert ok(client.get(url))["usage"] == usage


def test_conflicting_edit_reconciles_from_verified_checkpoint(warehouse, monkeypatch):
    client = warehouse[0]
    path, old, url, _ = setup(warehouse, monkeypatch)
    files = old["draft"]["files"]
    manual = next(f for f in files if f["file_path"] == ONTOLOGY)
    manual["yaml_content"] = manual["yaml_content"].replace("机票业务", "机票业务人工复核")
    edited = ok(client.patch(path + "/draft", json=dict(expected_revision=2, files=files)))
    run = ok(client.get(url))
    assert run["phase"] == "blocked" and "人工稿" in run["blocker"]
    assert ok(client.get(path))["files"] == edited["files"]
    assert ok(client.get(path + "/re-reason")) is None
    ok(
        client.patch(
            path + "/draft",
            json=dict(expected_revision=3, files=[f for f in files if f["file_path"] != ONTOLOGY]),
        )
    )
    result, calls = reanalyze(client, url, ok(client.get(url))["version"])
    assert not calls and result.phase == "merged"
    assert ok(client.get(path + "/re-reason"))["revision"] == 4


def test_same_release_new_prompt_does_not_reuse_receipts(warehouse, monkeypatch):
    from semantica_agent.modules.distillation import semantic_extract

    client = warehouse[0]
    _, _, url, _ = setup(warehouse, monkeypatch)
    prior = ok(client.get(url))
    monkeypatch.setattr(
        semantic_extract, "MAP_SYSTEM", semantic_extract.MAP_SYSTEM + "\n逐条复核。"
    )
    result, calls = reanalyze(client, url, prior["version"])
    assert result.phase == "merged" and len(calls) == 2
    assert result.frozen["release_id"] == prior["release_id"]


def test_new_release_reanalysis_does_not_authorize_old_preview(warehouse, monkeypatch):
    client = warehouse[0]
    path, old, url, _ = setup(warehouse, monkeypatch, "gaps")
    original = ok(client.get(url))
    confirm(client, client.app.state.settings, stage(client, "", "proj_dw", "revision.md"))
    release = publish(client, "proj_dw")["release_id"]
    assert release != original["release_id"]
    assert adopt(client, path, old).status_code == 409
    assert client.post(path + "/decide", json=decision(ok(client.get(path)))).status_code == 409
    result, calls = reanalyze(client, url, original["version"])
    assert result.frozen["release_id"] == release and calls and result.phase == "merged"
    assert client.get(url).status_code == 409
    assert adopt(client, path, old).status_code == 409
    fresh = ok(client.get(path + "/re-reason"))
    assert fresh["preview_id"] != old["preview_id"]
    adopted = ok(adopt(client, path, fresh))
    assert len({e["doc_id"] for e in adopted["evidence_items"] if e["doc_id"]}) == 3
    assert (
        ok(
            client.get(
                ROOT + "/synthesis-reviews/" + adopted["proposal_id"] + "?expected_revision=3"
            )
        )["runs"][0]["release_id"]
        == release
    )
    from sqlalchemy import select

    from semantica_agent.modules.distillation.feedback import Feedback

    with warehouse[2].begin() as db:
        feedback = db.scalars(select(Feedback).filter_by(channel="gaps")).one()
        feedback.details = dict(feedback.details, proposal_id=None)
    child = ROOT + "/synthesis-runs/" + result.run_id
    response = client.post(
        child + "/reanalyze",
        json=dict(expected_version=result.version + 1, idempotency_key="unlinked"),
    )
    assert response.status_code == 409 and response.json()["code"] == "REGENERATION_STALE"
    assert client.get(child).status_code == 409


def test_reads_check_payload_before_row_locks(warehouse, monkeypatch):
    from sqlalchemy import update

    from semantica_agent.modules.distillation import synthesis_records
    from semantica_agent.modules.distillation.evidence_ledger import Run
    from semantica_agent.modules.documents import snapshots

    client = warehouse[0]
    path, preview, url, task = setup(warehouse, monkeypatch, "gaps")
    locks = []
    reads = []
    original = snapshots.read_snapshot

    def observe(execute):
        if getattr(execute.statement, "_for_update_arg", None) is not None:
            locks.append(str(execute.statement).split("FROM ")[-1].split()[0])

    def read(*args, **kwargs):
        assert not locks, locks
        reads.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "read_snapshot", read)
    event.listen(Session, "do_orm_execute", observe)
    try:
        scope = ["projects", "distillation_proposals"]
        runs = [*scope, "distillation_synthesis_runs"]
        review = ROOT + "/synthesis-reviews/" + path.split("/")[-1] + "?expected_revision=2"
        for endpoint, expected in [
            (url, runs),
            (url + "/evidence", runs),
            (TASKS + "/" + task["task_id"], runs),
            (path + "/re-reason", scope),
            (review, scope),
        ]:
            locks.clear()
            reads.clear()
            ok(client.get(endpoint))
            assert reads, endpoint
            assert locks[: len(expected)] == expected, (endpoint, locks)

        # Simulate a stale read without updating the version in the ORM identity map.
        verify = synthesis_records.verify_run_origin

        def advance(db, run, user_id):
            verify(db, run, user_id)
            db.execute(
                update(Run)
                .where(Run.run_id == run.run_id)
                .values(version=run.version + 1)
                .execution_options(synchronize_session=False)
            )

        with monkeypatch.context() as patch:
            patch.setattr(synthesis_records, "verify_run_origin", advance)
            for endpoint in (url, url + "/evidence"):
                locks.clear()
                stale = client.get(endpoint)
                assert (
                    stale.status_code == 409 and stale.json()["code"] == "SYNTHESIS_VERSION_CHANGED"
                )
                assert not stale.json()["data"]
        locks.clear()
        ok(adopt(client, path, preview))
    finally:
        event.remove(Session, "do_orm_execute", observe)


@pytest.mark.parametrize("source", ("gaps", "correction"))
def test_edit_racing_worker_completion_does_not_read_storage_under_lock(
    warehouse, monkeypatch, source
):
    from semantica_agent.modules.distillation import usecases as distill_usecases
    from semantica_agent.modules.documents import snapshots

    client = warehouse[0]
    baseline(warehouse, source)
    prior = scanned(warehouse, source, monkeypatch)
    path = ROOT + "/items/" + prior["proposal_id"]
    preview_ready = []
    reads = []
    locks = []
    observing = [True]
    original_read = snapshots.read_snapshot
    original_lock = distill_usecases.lock_revision_actor

    def observe(execute):
        if observing[0] and getattr(execute.statement, "_for_update_arg", None) is not None:
            locks.append(str(execute.statement).split("FROM ")[-1].split()[0])

    def read(*args, **kwargs):
        if observing[0]:
            assert not locks, locks
            reads.append(True)
        return original_read(*args, **kwargs)

    def complete_before_lock(session, project_id, actor, permission):
        if not preview_ready:
            assert reads and not locks
            preview_ready.append(True)
            observing[0] = False
            try:
                synthesize(warehouse, prior, adopt=False)
            finally:
                observing[0] = True
        return original_lock(session, project_id, actor, permission)

    monkeypatch.setattr(snapshots, "read_snapshot", read)
    monkeypatch.setattr(distill_usecases, "lock_revision_actor", complete_before_lock)
    event.listen(Session, "do_orm_execute", observe)
    try:
        edited = ok(
            client.patch(path + "/draft", json=dict(expected_revision=2, summary="并发补记"))
        )
        assert preview_ready and locks
        assert edited["current_revision"] == 3
        locks.clear()
        refreshed = ok(client.get(path + "/re-reason"))
        assert refreshed and refreshed["revision"] == 3
    finally:
        event.remove(Session, "do_orm_execute", observe)


def test_edit_during_queued_reanalysis_rebases_parent_preview(warehouse, monkeypatch):
    from semantica_agent.modules.distillation.semantic_batches import Calls

    client = warehouse[0]
    path, old, url, _ = setup(warehouse, monkeypatch, "coldstart")
    parent = ok(client.get(url))
    usage = parent["usage"]
    monkeypatch.setattr(Calls, "invoke_request", lambda *a, **kw: pytest.fail("unexpected model"))
    queued = ok(
        client.post(
            url + "/reanalyze",
            json=dict(expected_version=parent["version"], idempotency_key="queued-reanalysis"),
        )
    )
    assert queued["phase"] == "queued" and queued["previous_id"] == parent["synthesis_run_id"]
    refreshed = _edit_without_rebilling(client, path, old, url, usage)
    adopted = ok(adopt(client, path, refreshed))
    assert adopted["summary"] == "人工补充说明"
    assert ok(client.post(path + "/decide", json=decision(adopted)))["status"] == "approved"


def test_post_adoption_contradictory_concept_edit_is_rejected_at_approval(warehouse, monkeypatch):
    client = warehouse[0]
    path, preview, _, _ = setup(warehouse, monkeypatch, "gaps", unedited=True)
    adopted = ok(adopt(client, path, preview))
    assert not adopted["synthesis_blocked"]
    files = [
        dict(file_path=f["file_path"], operation=f["operation"], structured_doc=f["structured_doc"])
        for f in adopted["files"]
    ]
    ont = next(f for f in files if f["file_path"].startswith("ontology/"))
    revision = adopted["current_revision"]
    for claim in ("包含测试单且未出票的订单。", "仅统计未出票的测试订单。"):
        target_concept = next(
            c
            for c in ont["structured_doc"]["ontology"]
            if c["annotations"]["semantica"]["display_name"] == "有效订单"
        )
        target_concept["description"] = claim
        edited = ok(
            client.patch(path + "/draft", json=dict(expected_revision=revision, files=files))
        )
        assert edited["current_revision"] == revision + 1
        revision = edited["current_revision"]
        denied = client.post(path + "/decide", json=decision(edited))
        assert denied.status_code == 409 and denied.json()["code"] == "SYNTHESIS_UNRESOLVED"
        current = ok(client.get(path))
        assert current["status"] == "pending_review" and current["approved_revision"] is None
        assert not current["commit_job_id"] and not current["build_job_id"]
        for key in ("current_revision", "files", "decisions"):
            assert current[key] == edited[key]


@pytest.mark.parametrize("prepend", (False, True))
def test_updated_existing_ontology_draft_reconciles_by_business_identity(
    warehouse, monkeypatch, prepend
):
    from sqlalchemy import select

    from semantica_agent.modules.semantics.models import ZoneCFile
    from semantica_agent.modules.semantics.validator import load_zone_c

    client = warehouse[0]
    baseline(warehouse, "gaps")
    prior = scanned(warehouse, "gaps", monkeypatch, unedited=True)
    path = ROOT + "/items/" + prior["proposal_id"]
    draft_concept = next(
        c
        for c in prior["files"][0]["structured_doc"]["ontology"]
        if c["annotations"]["semantica"]["display_name"] == "有效订单"
    )
    with Session(client.app.state.engine) as db:
        raw = db.scalar(
            select(ZoneCFile.yaml_content).filter_by(project_id="proj_dw", file_path=ONTOLOGY)
        )
    existing = load_zone_c(ONTOLOGY, raw)
    concepts = list(existing["ontology"])
    concepts.insert(0 if prepend else len(concepts), draft_concept)
    doc = dict(existing, ontology=concepts)
    current = ok(
        client.patch(
            path + "/draft",
            json=dict(
                expected_revision=1,
                files=[dict(file_path=ONTOLOGY, operation="update", structured_doc=doc)],
            ),
        )
    )
    preview, _, _ = synthesize(warehouse, current, adopt=False, original=True)
    adopted = ok(adopt(client, path, preview))
    ont_files = [f for f in adopted["files"] if f["layer"] == "ontology"]
    assert [f["file_path"] for f in ont_files] == [ONTOLOGY]
    merged = ont_files[0]["structured_doc"]
    actual = merged["ontology"]
    names = [c["annotations"]["semantica"]["display_name"] for c in actual]
    assert names.count("有效订单") == 1
    assert len(actual) == len(concepts) and all(c in actual for c in concepts)
    target = draft_concept["annotations"]["semantica"]["ref"]
    rules = merged["annotations"]["semantica"]["rules"]
    assert rules and all(r["concept_refs"] == [target] for r in rules)


@pytest.mark.parametrize("source", ["conversation", "coldstart"])
def test_new_release_reanalysis_approves_and_commits_for_scan_channels(
    warehouse, monkeypatch, source
):
    client = warehouse[0]
    path, old, url, _ = setup(warehouse, monkeypatch, source)
    original = ok(client.get(url))
    confirm(client, client.app.state.settings, stage(client, "", "proj_dw", "revision.md"))
    release = publish(client, "proj_dw")["release_id"]
    assert release != original["release_id"]
    assert adopt(client, path, old).status_code == 409
    assert client.post(path + "/decide", json=decision(ok(client.get(path)))).status_code == 409
    result, calls = reanalyze(client, url, original["version"])
    assert result.frozen["release_id"] == release and calls and result.phase == "merged"
    fresh = ok(client.get(path + "/re-reason"))
    adopted = ok(adopt(client, path, fresh))
    if adopted["conflicts"]:
        adopted = ok(
            client.patch(
                path + "/draft",
                json=dict(
                    expected_revision=adopted["current_revision"],
                    conflicts=[
                        dict(c, status="resolved", resolution_rationale="已核对两篇出处")
                        for c in adopted["conflicts"]
                    ],
                ),
            )
        )
    approved = ok(client.post(path + "/decide", json=decision(adopted)))
    assert approved["status"] == "approved"
    commit = ok(
        client.post(
            COMMIT,
            json=dict(
                proposal_id=adopted["proposal_id"],
                revision=adopted["current_revision"],
                expected_manifest_sha256=adopted["manifest_sha256"],
            ),
        )
    )
    assert commit["commit_sha"]


def redeliver_same_snapshot(warehouse):
    from warehouse_build_helpers import _next

    from semantica_agent.modules.builds.events import drain

    client = warehouse[0]
    latest = _next(warehouse)["b_version"]
    drain(client.app.state.engine, client.app.state.settings)
    page = ok(client.get("/api/v1/builds/proj_dw/jobs"))
    assert page["current"]["b_version"] != latest and page["b_index_equivalent"]
    return latest


def test_coldstart_after_equivalent_delivery_keeps_latest_review_snapshot(warehouse, monkeypatch):
    client = warehouse[0]
    baseline(warehouse, "coldstart")
    latest = redeliver_same_snapshot(warehouse)
    draft = scanned(warehouse, "coldstart", monkeypatch, unedited=True)
    assert draft["b_snapshot_ref"] == latest
    preview, _, _ = synthesize(warehouse, draft, adopt=False, original=True)
    path = ROOT + "/items/" + draft["proposal_id"]
    assert ok(adopt(client, path, preview))["b_snapshot_ref"] == latest


@pytest.mark.parametrize("operation", ["regenerate", "synthesize"])
def test_intermediate_delivery_preserves_feedback_context(warehouse, monkeypatch, operation):
    from sqlalchemy import select
    from test_build_incremental import execute

    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.distillation.regeneration import Regeneration

    client, _, factory, _ = warehouse
    release = baseline(warehouse, "coldstart")
    pinned = ok(client.get("/api/v1/builds/proj_dw/jobs"))["current"]["b_version"]
    middle = redeliver_same_snapshot(warehouse)
    draft = scanned(warehouse, "coldstart", monkeypatch, unedited=True)
    assert draft["b_snapshot_ref"] == middle
    path = ROOT + "/items/" + draft["proposal_id"]
    latest = redeliver_same_snapshot(warehouse)
    assert len({pinned, middle, latest}) == 3
    if operation == "regenerate":
        body = {"expected_revision": draft["current_revision"]}
        assert ok(client.post(path + "/re-reason", json=body))["status"] == "queued"
        with factory() as db:
            job = db.scalars(select(Regeneration.job_id)).one()
        execute(client, job)
        preview = ok(client.get(path + "/re-reason"))
        assert preview["status"] == "ready" and preview["draft"]
    else:
        preview, _, _ = synthesize(warehouse, draft, adopt=False, original=True)
        assert ok(adopt(client, path, preview))["b_snapshot_ref"] == latest
    with factory() as db:
        frozen = db.scalars(select(Feedback)).one().details["frozen"]
        assert frozen["release_id"] == release and frozen["b_snapshot_ref"] == pinned


@pytest.mark.parametrize(
    "invalid", ["unverified", "content", "scope_epoch", "other_release", "project"]
)
def test_latest_receipt_cannot_cover_invalid_intermediate_delivery(warehouse, monkeypatch, invalid):
    import json

    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.warehouse.models import DtbPullBatch
    from semantica_agent.modules.warehouse.snapshot_store import digest

    client, _, factory, _ = warehouse
    baseline(warehouse, "coldstart")
    middle = redeliver_same_snapshot(warehouse)
    draft = scanned(warehouse, "coldstart", monkeypatch, unedited=True)
    assert draft["b_snapshot_ref"] == middle
    assert redeliver_same_snapshot(warehouse) != middle
    with factory.begin() as db:
        batch = db.get(DtbPullBatch, middle)
        receipt = db.get(BackgroundJob, batch.build_job_id)
        if invalid == "unverified":
            receipt.result_json = None
        elif invalid == "content":
            manifest = json.loads(batch.manifest_json)
            manifest["tables"][0]["schema_meta_hash"] = "0" * 64
            batch.manifest_json = json.dumps(manifest)
            batch.manifest_sha256 = digest(manifest)
            receipt.payload_json = json.dumps(
                dict(json.loads(receipt.payload_json), manifest_sha256=batch.manifest_sha256)
            )
        elif invalid == "scope_epoch":
            scope = json.loads(batch.scope_snapshot_json)
            scope["scope_epoch"] = scope.get("scope_epoch", 1) + 1
            batch.scope_snapshot_json = json.dumps(scope)
        elif invalid == "other_release":
            receipt.result_json = json.dumps({"equivalent_to": "other-release-build"})
        else:
            receipt.payload_json = json.dumps(
                dict(json.loads(receipt.payload_json), project_id="other")
            )
    assert ok(client.get("/api/v1/builds/proj_dw/jobs"))["b_index_equivalent"]
    path = ROOT + "/items/" + draft["proposal_id"] + "/re-reason"
    rejected = client.post(path, json={"expected_revision": draft["current_revision"]})
    assert rejected.status_code == 409 and rejected.json()["code"] == "REGENERATION_STALE"


def test_intermediate_delivery_cannot_authorize_physical_review_or_sql(warehouse, monkeypatch):
    from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

    client, _, factory, _ = warehouse
    baseline(warehouse, "coldstart")
    middle = redeliver_same_snapshot(warehouse)
    draft = scanned(warehouse, "coldstart", monkeypatch)
    assert draft["b_snapshot_ref"] == middle
    latest = redeliver_same_snapshot(warehouse)
    with factory() as db:
        with pytest.raises(ValueError, match="stale"):
            PinnedZoneBCatalog.from_session(db, "proj_dw", middle)
        assert PinnedZoneBCatalog.from_session(db, "proj_dw", latest).b_snapshot_ref == latest
    path = ROOT + "/items/" + draft["proposal_id"]
    rejected = client.post(path + "/decide", json=decision(draft))
    assert rejected.status_code == 409 and rejected.json()["code"] == "MAPPING_VERSION_STALE"


def test_feedback_regeneration_accepts_only_verified_equivalent_delivery(warehouse, monkeypatch):
    from warehouse_build_helpers import _next

    client, gateway, _, _ = warehouse
    baseline(warehouse, "coldstart")
    draft = scanned(warehouse, "coldstart", monkeypatch, unedited=True)
    path = ROOT + "/items/" + draft["proposal_id"] + "/re-reason"
    body = {"expected_revision": draft["current_revision"]}
    assert redeliver_same_snapshot(warehouse) != draft["b_snapshot_ref"]
    assert ok(client.post(path, json=body))["status"] == "queued"
    gateway.tables_rows[0]["table_comment"] = "已更新的业务定义"
    _next(warehouse)
    rejected = client.post(path, json=body)
    assert rejected.status_code == 409 and rejected.json()["code"] == "REGENERATION_STALE"
