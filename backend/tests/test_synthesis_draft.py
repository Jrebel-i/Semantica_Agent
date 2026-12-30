"""S16.4 deterministic business drafts at the persisted job/review boundary."""

from sqlalchemy import select
from test_document_snapshots import kb as kb
from test_semantic_pipeline import Local, prepare
from test_snapshot_approval import QUEUE, approve, proposal
from test_synthesis_checkpoints import dispatch
from test_synthesis_preview import data

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.semantics.models import ZoneCFile


def test_worker_registers_one_pending_ontology_revision_for_two_identical_rules(kb):
    client, settings = kb
    engine, _, run = prepare(kb, 2)
    job = dispatch(client, run, "register")
    result = analyze(engine, settings, run.run_id, client=Local(), job=job)
    assert result.proposal_id and result.revision == 1
    path = QUEUE + "/items/" + result.proposal_id
    item = data(client.get(path))
    assert item["status"] == "pending_review" and item["source"] == "migration"
    assert item["decisions"] == [] and len(item["evidence_items"]) == 2
    (file,) = item["files"]
    assert file["operation"] == "create" and file["file_path"].startswith("ontology/")
    assert file["file_path"].endswith(".ontology.yaml")
    (concept,) = file["structured_doc"]["ontology"]
    (rule,) = file["structured_doc"]["annotations"]["semantica"]["rules"]
    meta = concept["annotations"]["semantica"]
    assert "有效订单" in meta["display_name"]
    assert rule["concept_refs"] == [meta["ref"]]
    assert "非测试单" in rule["exceptions"] and "运营订单" in rule["scope"]
    assert {e["target_ref"] for e in item["evidence_items"]} == {rule["ref"]}
    with create_session_factory(engine)() as db:
        assert db.scalar(select(ZoneCFile)) is None
        assert db.scalars(select(DistillationProposal)).one().proposal_id == result.proposal_id
    assert approve(client, item).status_code == 200


def test_reanalysis_keeps_one_file_and_does_not_overwrite_existing_manual_edits(kb):
    from test_document_snapshots import publish_version
    from test_evidence_ledger import pair
    from test_evidence_sources import scope
    from test_synthesis_candidate import _merge

    from semantica_agent.modules.distillation.evidence_ledger import Run, discover
    from semantica_agent.modules.distillation.synthesis_draft import materialize

    client, settings = kb
    engine, run, uid = pair(kb)
    old = proposal(client)
    path = QUEUE + "/items/" + old["proposal_id"]
    with create_session_factory(engine).begin() as db:
        run = db.get(Run, run.run_id)
        _merge(db, run, settings)
        run.proposal_id = old["proposal_id"]
        run.revision = 1
        materialize(db, run, settings=settings, user_id=uid)
    preview = data(client.get(path + "/re-reason"))
    assert len(preview["draft"]["files"]) == 2
    assert data(client.get(path))["files"] == old["files"]
    updated = data(
        client.patch(
            path + "/draft", json=dict(expected_revision=1, preview_id=preview["preview_id"])
        )
    )
    assert len(updated["files"]) == 2 and updated["current_revision"] == 2
    with create_session_factory(engine).begin() as db:
        run = db.get(Run, run.run_id)
        assert materialize(db, run, settings=settings, user_id=uid) is None
    assert data(client.get(path + "/re-reason")) is None
    publish_version(client, settings, "新版")
    latest = discover(**scope(client), task_id="latest", target=run.target)
    with create_session_factory(engine).begin() as db:
        child = db.get(Run, latest.run_id)
        _merge(db, child, settings)
        child.proposal_id = run.proposal_id
        child.previous_id = run.run_id
        child.revision = 2
        materialize(db, child, settings=settings, user_id=uid)
    replaced = data(client.get(path + "/re-reason"))["draft"]
    assert {f["file_path"] for f in replaced["files"]} == {f["file_path"] for f in updated["files"]}
    assert replaced["preview_manifest_sha256"] == updated["manifest_sha256"]
    assert replaced["evidence_items"] != updated["evidence_items"]
    assert data(client.get(path))["files"] == updated["files"]


def test_new_analysis_can_replace_an_invalidated_preview_after_manual_save(kb):
    from test_evidence_ledger import pair
    from test_synthesis_candidate import _merge

    from semantica_agent.modules.distillation.evidence_ledger import Run, discover
    from semantica_agent.modules.distillation.synthesis_draft import materialize

    client, settings = kb
    engine, run, uid = pair(kb)
    old = proposal(client)
    path = QUEUE + "/items/" + old["proposal_id"]
    with create_session_factory(engine).begin() as db:
        run = db.get(Run, run.run_id)
        _merge(db, run, settings)
        run.proposal_id = old["proposal_id"]
        run.revision = 1
        preview = materialize(db, run, settings=settings, user_id=uid)
    saved = data(client.patch(path + "/draft", json=dict(expected_revision=1, title="重新讨论")))
    assert approve(client, saved).status_code == 409
    assert data(client.get(path + "/re-reason")) is None
    second = discover(
        engine, settings, user_id=uid, frozen=run.frozen, target=run.target, task_id="retry"
    )
    with create_session_factory(engine).begin() as db:
        child = db.get(Run, second.run_id)
        _merge(db, child, settings)
        child.proposal_id = run.proposal_id
        child.previous_id = run.run_id
        child.revision = 2
        row = materialize(db, child, settings=settings, user_id=uid)
        assert row.preview_id != preview.preview_id
    updated = data(
        client.patch(path + "/draft", json=dict(expected_revision=2, preview_id=row.preview_id))
    )
    assert updated["title"] == "重新讨论"
    assert approve(client, updated).status_code == 200


def test_formula_is_not_silently_dropped(kb):
    from test_evidence_ledger import pair, rule, step

    from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run, change
    from semantica_agent.modules.distillation.synthesis_draft import materialize

    engine, initial, uid = pair(kb)
    with create_session_factory(engine).begin() as db:
        run = db.get(Run, initial.run_id)
        keys = db.scalars(select(Evidence.fingerprint)).all()
        for status in ("EXTRACTED", "VERIFIED", "MERGED"):
            claim = rule(statement_type="formula", formula="金额 / 单量")
            change(
                db,
                run,
                {key: [step(claim, status)] for key in keys},
                user_id=uid,
                expected_version=run.version,
            )
        run.phase = "merged"
        assert materialize(db, run, settings=kb[1], user_id=uid) is None
        assert run.phase == "blocked" and run.blocker_kind == "evidence"
        assert run.blocker_code == "EVIDENCE_MISSING"
        assert "公式" in run.blocker
        assert db.scalar(select(DistillationProposal)) is None
