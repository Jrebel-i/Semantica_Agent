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
    concept = doc["ontology"][0]
    ref = concept["annotations"]["semantica"]["ref"]
    mapping = documents()[MAPPING]
    mapping["name"] = "feedback_orders"
    mapping["ontology_ref"]["name"] = doc["name"]
    mapping["concept_mappings"][0]["concept"] = concept["concept"]
    extension(mapping)["bindings"][0].update(ref="binding:review__order", concept_ref=ref)
    files = [
        dict(file_path=original["file_path"], structured_doc=doc, operation="create"),
        dict(
            file_path="mappings/feedback_orders.mapping.yaml",
            structured_doc=mapping,
            operation="create",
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
    edited = ok(
        client.patch(path + "/draft", json=dict(expected_revision=2, summary="人工补充说明"))
    )
    assert adopt(client, path, old).status_code == 409
    refreshed = ok(client.get(path + "/re-reason"))
    assert refreshed and refreshed["revision"] == edited["current_revision"] == 3
    assert ok(client.get(url))["usage"] == usage
    adopted = ok(adopt(client, path, refreshed))
    assert adopted["summary"] == "人工补充说明"
    assert ok(client.post(path + "/decide", json=decision(adopted)))["status"] == "approved"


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
        for endpoint in [
            url,
            url + "/evidence",
            TASKS + "/" + task["task_id"],
            path + "/re-reason",
            ROOT + "/synthesis-reviews/" + path.split("/")[-1] + "?expected_revision=2",
        ]:
            locks.clear()
            reads.clear()
            ok(client.get(endpoint))
            assert reads, endpoint
            assert not locks or "project" in locks[0], locks
        locks.clear()
        ok(adopt(client, path, preview))
    finally:
        event.remove(Session, "do_orm_execute", observe)


def test_edit_racing_worker_completion_does_not_read_storage_under_lock(warehouse, monkeypatch):
    from semantica_agent.modules.distillation import usecases as distill_usecases
    from semantica_agent.modules.documents import snapshots

    client = warehouse[0]
    baseline(warehouse, "gaps")
    prior = scanned(warehouse, "gaps", monkeypatch)
    path = ROOT + "/items/" + prior["proposal_id"]
    preview_ready = []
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
        return original_read(*args, **kwargs)

    def complete_before_lock(session, project_id, actor, permission):
        if not preview_ready:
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
        assert edited["current_revision"] == 3
        locks.clear()
        refreshed = ok(client.get(path + "/re-reason"))
        assert refreshed and refreshed["revision"] == 3
    finally:
        event.remove(Session, "do_orm_execute", observe)


def test_edit_during_queued_reanalysis_rebases_parent_preview(warehouse, monkeypatch):
    client = warehouse[0]
    path, old, url, _ = setup(warehouse, monkeypatch, "coldstart")
    parent = ok(client.get(url))
    usage = parent["usage"]
    ok(
        client.post(
            url + "/reanalyze",
            json=dict(expected_version=parent["version"], idempotency_key="queued-reanalysis"),
        )
    )
    edited = ok(
        client.patch(path + "/draft", json=dict(expected_revision=2, summary="重分析中编辑"))
    )
    assert edited["current_revision"] == 3
    assert adopt(client, path, old).status_code == 409
    refreshed = ok(client.get(path + "/re-reason"))
    assert refreshed and refreshed["revision"] == 3
    assert ok(client.get(url))["usage"] == usage
    adopted = ok(adopt(client, path, refreshed))
    assert ok(client.post(path + "/decide", json=decision(adopted)))["status"] == "approved"


def test_post_adoption_contradictory_concept_edit_is_rejected_at_approval(warehouse, monkeypatch):
    client = warehouse[0]
    path, preview, _, _ = setup(warehouse, monkeypatch, "gaps", unedited=True)
    adopted = ok(adopt(client, path, preview))
    files = [
        dict(file_path=f["file_path"], operation=f["operation"], structured_doc=f["structured_doc"])
        for f in adopted["files"]
    ]
    ont = next(f for f in files if f["file_path"].startswith("ontology/"))
    ont["structured_doc"]["ontology"][0]["description"] = "包含测试单且未出票的订单。"
    edited = ok(
        client.patch(
            path + "/draft", json=dict(expected_revision=adopted["current_revision"], files=files)
        )
    )
    denied = client.post(path + "/decide", json=decision(edited))
    assert denied.status_code == 409 and denied.json()["code"] == "SYNTHESIS_UNRESOLVED"


def test_updated_existing_ontology_draft_reconciles_by_business_identity(warehouse, monkeypatch):
    from sqlalchemy import select

    from semantica_agent.modules.semantics.models import ZoneCFile
    from semantica_agent.modules.semantics.validator import load_zone_c

    client = warehouse[0]
    baseline(warehouse, "gaps")
    prior = scanned(warehouse, "gaps", monkeypatch, unedited=True)
    path = ROOT + "/items/" + prior["proposal_id"]
    draft_concept = prior["files"][0]["structured_doc"]["ontology"][0]
    with Session(client.app.state.engine) as db:
        raw = db.scalar(
            select(ZoneCFile.yaml_content).filter_by(project_id="proj_dw", file_path=ONTOLOGY)
        )
    existing = load_zone_c(ONTOLOGY, raw)
    doc = dict(existing, ontology=[*existing["ontology"], draft_concept])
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
    names = [
        c["annotations"]["semantica"]["display_name"]
        for c in ont_files[0]["structured_doc"]["ontology"]
    ]
    assert names.count("有效订单") == 1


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
