import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import confirm, stage
from test_document_snapshots import kb as kb
from test_native_knowledge_topics import sources as sources
from test_snapshot_approval import QUEUE
from test_sql_variant_integration import add_document, claim, merged_run, setup_release
from test_stage2_semantic_v2 import Gateway, setup
from test_synthesis_checkpoints import dispatch
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation import semantic_batches
from semantica_agent.modules.distillation import semantic_pipeline as pipeline
from semantica_agent.modules.distillation import synthesis_control as control
from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation import synthesis_tasks as tasks
from semantica_agent.modules.distillation import synthesis_worker as worker
from semantica_agent.modules.distillation.batch import preserve_requirements
from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.jobs import usecases as jobs
from semantica_agent.modules.jobs.models import BackgroundJob


class LocalDefect(Gateway):
    bad = None

    def respond(self, **kwargs):
        result = super().respond(**kwargs)
        if "core_definitions" in result and not self.bad:
            self.bad = result["core_definitions"][-1]["source_id"]
        for vote in result.get("verdicts", []):
            if vote["source_id"] == self.bad:
                vote.update(
                    verdict="FAIL_REPAIRABLE",
                    defects=[dict(code="MISSING_OBLIGATION", obligation_id="o1")],
                    repair_hints=["保留原文限定"],
                )
        return result


@pytest.mark.parametrize("enabled", [False, True])
def test_dual_verifier_terminal_defect(kb, enabled):
    kb[1].stage2_partial_quarantine_enabled = enabled
    engine, settings, run = setup(kb, 3)
    assert bool(run.config.get("partial_quarantine_enabled")) == enabled
    settings.distillation_require_manual_approval = False
    gateway = LocalDefect()
    done = pipeline.analyze(
        engine, settings, run.run_id, client=gateway, job=dispatch(kb[0], run, "first")
    )
    with Session(engine) as db:
        row = db.get(ledger.Evidence, (run.run_id, gateway.bad))
        assert ("partial_quarantine_enabled" in done.config) == enabled
        if not enabled:
            assert done.phase == "blocked" and row.status == "PENDING"
            return
        assert done.phase == "merged", (row.reason, done.blocker)
        assert row.status == "QUARANTINED" and not row.rules
        decision = db.scalar(
            select(ledger.Decision).filter_by(run_id=run.run_id, status="QUARANTINED")
        )
        assert "attempt_digest=" in decision.reason and row.reason in decision.reason
        stats = ledger.coverage(db, run.run_id)
        assert stats["quarantined_count"] == stats["quarantined_statements"] == 1
        assert stats["verification_rate"] == stats["merge_rate"] == 2 / 3
        assert stats["required_statements"] == stats["routed_statements"] + 1
        proposal = db.get(DistillationProposal, done.proposal_id)
        assert proposal.status == "pending_review" and ledger.reviewed_runs(db, proposal)
        rev = db.scalar(select(DistillationRevision).filter_by(proposal_id=done.proposal_id))
        (pending,) = json.loads(rev.pending_items_json)
        assert pending["status"] == "QUARANTINED" and not pending["required"]
        assert (
            pending["item_id"].startswith("qrn_") and row.anchor["doc_id"] in pending["description"]
        )
        assert "QUARANTINED" not in rev.files_json
        with pytest.raises(AppError):
            preserve_requirements(rev, [], [])
        with pytest.raises(AppError):
            preserve_requirements(rev, [dict(pending, status="RESOLVED")], [])
        with pytest.raises(AppError):
            preserve_requirements(rev, [dict(pending, resolution_note="changed")], [])
        payload = dict(
            action="approve",
            expected_revision=1,
            expected_manifest_sha256=rev.manifest_sha256,
            expected_evidence_sha256=rev.evidence_sha256,
        )
    url = f"{QUEUE}/items/{done.proposal_id}"
    rejected = kb[0].patch(url + "/draft", json=dict(expected_revision=1, pending_items=[]))
    assert rejected.json()["code"] == "REVIEW_REQUIREMENT_CHANGED", rejected.text
    approved = kb[0].post(url + "/decide", json=payload)
    assert approved.json()["data"]["status"] == "approved", approved.text


@pytest.mark.parametrize(
    "failure",
    [
        "TimeoutError",
        "核验未通过 · INCOMPLETE",
        "UNRESOLVED_REFERENCE",
        "CONFLICTED",
        "unvisited",
        "missing_vote",
        "missing_repair",
        "missing_inventory",
        "missing_extract",
        "incomplete_vote",
        "batch_limit",
        "skip_only",
        "sent",
        "fatal",
    ],
)
def test_partial_fails_closed(kb, monkeypatch, failure):
    kb[1].stage2_partial_quarantine_enabled = True
    engine, settings, run = setup(kb, 2)
    gateway = LocalDefect()
    save = pipeline._save

    def inject(engine, settings, run, calls, rules, issues, blocker, job, **kwargs):
        key = gateway.bad
        assert issues[key].startswith("核验未通过 · MISSING_OBLIGATION")
        with Session(engine) as db, db.begin():
            batch = records.BatchRecord
            audit = db.scalar(
                select(batch).filter_by(run_id=run.run_id, stage="audit_2", repair_round=1)
            )
            if failure in ("missing_repair", "missing_inventory", "missing_extract"):
                stage = {
                    "missing_repair": "repair",
                    "missing_inventory": "inv_2",
                    "missing_extract": "extract",
                }[failure]
                db.delete(db.scalar(select(batch).filter_by(run_id=run.run_id, stage=stage)))
            elif failure == "missing_vote":
                db.delete(audit)
            elif failure == "incomplete_vote":
                audit.result = dict(verdicts=[dict(source_id=key, verdict="INCOMPLETE")])
                audit.checksum = records.digest(audit.result)
            elif failure == "sent":
                audit.state = "sent"
            elif failure in ("unvisited", "CONFLICTED"):
                row = db.get(ledger.Evidence, (run.run_id, key))
                db.add(
                    ledger.Evidence(
                        run_id=run.run_id,
                        fingerprint="x" * 64,
                        anchor=row.anchor,
                        mentions=row.mentions,
                        rules=[],
                        required=True,
                        status="CONFLICTED" if failure == "CONFLICTED" else "PENDING",
                        reason=issues[key],
                    )
                )
            elif failure == "skip_only":
                good = next(iter(rules))
                rules.clear()
                row = db.get(ledger.Evidence, (run.run_id, good))
                row.status = "MERGED"
                row.rules = [
                    dict(
                        fingerprint=good,
                        status="MERGED",
                        rule=dict(statement_type="skip"),
                        reason="skip",
                        mention_ids=[m["mention_id"] for m in row.mentions],
                        destination="skip",
                    )
                ]
            elif failure == "batch_limit":
                kwargs["hit_batch_limit"] = True
            elif failure == "fatal":
                blocker = "fatal"
            else:
                issues[key] = failure
        return save(engine, settings, run, calls, rules, issues, blocker, job, **kwargs)

    monkeypatch.setattr(pipeline, "_save", inject)
    done = pipeline.analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "blocked"
    with Session(engine) as db:
        assert ledger.coverage(db, run.run_id)["quarantined_count"] == 0


@pytest.mark.parametrize("blocking", [True, False])
def test_turn_zero_block_or_invalid_repair(kb, blocking):
    kb[1].stage2_partial_quarantine_enabled = True
    engine, settings, run = setup(kb, 2)
    assert run.config == {"partial_quarantine_enabled": True}

    class Terminal(LocalDefect):
        def respond(self, **kwargs):
            data = super().respond(**kwargs)
            if "repair_hints" in self.calls[-1][2]:
                return {}
            for vote in data.get("verdicts", []):
                if vote["source_id"] == self.bad and blocking:
                    vote.update(
                        verdict="FAIL_BLOCKING",
                        repair_hints=[],
                        defects=[dict(code="NEGATION_INVERSION", obligation_id="o1")],
                    )
            return data

    gateway = Terminal()
    done = pipeline.analyze(engine, settings, run.run_id, client=gateway)
    with Session(engine) as db:
        row = db.get(ledger.Evidence, (run.run_id, gateway.bad))
        repair = db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id, stage="repair"))
        stats = ledger.coverage(db, run.run_id, before_routing=True)
        assert stats["merged"] == 1
        if blocking:
            assert repair is None and done.phase == "merged" and row.status == "QUARANTINED", (
                row.reason
            )
            assert "NEGATION_INVERSION" in row.reason
            decision = db.scalar(
                select(ledger.Decision).filter_by(run_id=run.run_id, status="QUARANTINED")
            )
            from semantica_agent.modules.distillation import synthesis_quarantine as proof

            receipts = proof._receipts(db, done, {gateway.bad})
            digest = proof._proof(
                row, receipts[gateway.bad], [(1, "verifier_1"), (2, "verifier_2")]
            )
            assert decision.reason.endswith("attempt_digest=" + digest)
        else:
            assert (
                repair.state == "rejected" and repair.attempts[-1]["outcome"] == "terminal_invalid"
            )
            assert (
                row.status == "PENDING"
                and stats["quarantined_count"] == 0
                and done.phase == "blocked"
            )


def test_disabled_worker_rejects_quarantine_run(kb):
    kb[1].stage2_partial_quarantine_enabled = True
    engine, settings, run = setup(kb, 2)
    assert run.config == {"partial_quarantine_enabled": True}
    settings.stage2_partial_quarantine_enabled = False
    done = pipeline.analyze(engine, settings, run.run_id, client=LocalDefect())
    assert done.phase == "blocked"
    assert done.blocker and "重新分析" in done.blocker
    with Session(engine) as db:
        assert ledger.coverage(db, run.run_id)["quarantined_count"] == 0


def test_clean_approval_and_legacy_resume(kb):
    engine, settings, run = setup(kb)
    settings.distillation_require_manual_approval = False
    calls = semantic_batches.Calls(engine, settings, run, Gateway())
    strict = records.Journal(calls, None).config
    assert "partial_quarantine_enabled" not in strict
    settings.stage2_partial_quarantine_enabled = True
    assert (
        semantic_batches.platform_policy(engine, settings).policy_digest != strict["policy_digest"]
    )
    done = pipeline.analyze(
        engine, settings, run.run_id, client=Gateway(), job=dispatch(kb[0], run, "legacy")
    )
    assert done.config == strict
    with Session(engine) as db:
        assert db.get(DistillationProposal, done.proposal_id).status == "approved"


def test_dedup_includes_pending_sources(warehouse, sources):
    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    context = setup_release(warehouse)
    ids = []
    for task, fp in enumerate(["a", "b", "b"]):
        with factory.begin() as db:
            run = merged_run(db, context, task=str(task))
            run.config = dict(partial_quarantine_enabled=True)
            db.add(
                ledger.Evidence(
                    run_id=run.run_id,
                    fingerprint=fp * 64,
                    anchor=dict(doc_id=fp, start_line=1, end_line=1, version_id="v"),
                    mentions=[dict(mention_id=fp)],
                    rules=[],
                    status="QUARANTINED",
                    reason="核验未通过 · MISSING_OBLIGATION",
                    required=True,
                )
            )
            draft.materialize(db, run, settings=settings, user_id=run.user_id)
            assert run.proposal_id
            ids.append(run.proposal_id)
    assert ids[0] != ids[1] == ids[2]


def expire_job(engine, factory, job, settings):
    with factory.begin() as db:
        row = db.get(BackgroundJob, job.job_id)
        row.max_attempts = row.attempt
        row.lease_until = _utc_now() - timedelta(seconds=1)
    result = jobs.scan_and_recover_jobs(
        engine, lambda _: False, settings=settings, job_filter=BackgroundJob.job_id == job.job_id
    )
    assert result.marked_failed == 1


@pytest.mark.parametrize("same_fingerprint", [True, False])
def test_shared_source_cannot_enter_proposal(warehouse, sources, same_fingerprint):
    client, _, factory, _ = warehouse
    context = setup_release(warehouse)
    with factory.begin() as db:
        good = merged_run(db, context)
        other = ledger.create(
            db,
            user_id=good.user_id,
            task_id=good.task_id,
            frozen=good.frozen,
            target="其他",
            source="migration",
        )
        other.phase = "merged"
        other.config = {"partial_quarantine_enabled": True}
        add_document(db, other, context[2], formula_only=True)
        db.flush()
        source = db.scalar(
            select(ledger.Evidence)
            .filter_by(run_id=good.run_id)
            .where(
                ledger.Evidence.fingerprint.not_in(
                    select(ledger.Evidence.fingerprint).filter_by(run_id=other.run_id)
                )
            )
        )
        db.add(
            ledger.Evidence(
                run_id=other.run_id,
                fingerprint=source.fingerprint if same_fingerprint else "z" * 64,
                anchor=source.anchor,
                mentions=source.mentions,
                rules=[],
                required=True,
                status="QUARANTINED",
                reason="核验未通过 · MISSING_OBLIGATION",
            )
        )
        db.flush()
        assert not draft.publication_closed(db, [other], [source.anchor])
        assert not draft.publication_closed(
            db, [other], bindings=[dict(source_evidence_refs=[source.anchor])]
        )
        draft.materialize(db, good, settings=client.app.state.settings, user_id=good.user_id)
        assert good.phase == other.phase == "blocked"
        assert not db.scalar(select(DistillationProposal).filter_by(source="migration"))
        other.target = "zone-a/private.md"
        db.flush()
        for labels, expected in [({}, "待核实业务名称"), ({other.target: "安全名称"}, "安全名称")]:
            (item,) = draft.quarantined_items(db, [other], public_labels=labels)
            assert item["target_ref"] == expected and other.target not in json.dumps(
                item, ensure_ascii=False
            )


@pytest.mark.parametrize(
    "path",
    [
        "blocked",
        "failed",
        "exhausted",
        "cancelled",
        "label",
        "plan",
        "review",
        "conflict",
        "stale_lease",
        "barrier_expired",
        "barrier_failed",
        "merged",
    ],
)
def test_terminal_barrier(warehouse, sources, path, monkeypatch):
    client, _, factory, _ = warehouse
    settings, engine = client.app.state.settings, client.app.state.engine

    def upload(target):
        return confirm(client, settings, stage(client, f"\n{target}\n", "proj_dw", target + ".md"))

    extra = upload("统计总额")
    other = upload("另一目标")
    context = setup_release(warehouse)
    with factory.begin() as db:
        good = merged_run(db, context)
        peer = ledger.create(
            db,
            user_id=good.user_id,
            task_id=good.task_id,
            frozen=good.frozen,
            target="另一目标",
            source="migration",
        )
        second = ledger.create(
            db,
            user_id=good.user_id,
            task_id=good.task_id,
            frozen=good.frozen,
            target="统计总额",
            source="migration",
        )
        add_document(db, second, extra["version_id"], formula="统计总额", formula_only=True)
        second_row = db.scalar(select(ledger.Evidence).filter_by(run_id=second.run_id))
        definition = claim("definition", "统计总额", target=second.target).statement
        second_row.rules = [
            dict(
                second_row.rules[0],
                rule=definition.model_dump(),
                fingerprint=semantic_fingerprint(definition),
                destination="rule",
            )
        ]
        second.phase = "merged"
        for phase in ["discovered", "queued", "paused"]:
            peer.phase = phase
            assert draft.materialize(db, good, settings=settings, user_id=good.user_id) is None
            assert not good.proposal_id
        if path in ("review", "conflict", "merged"):
            add_document(db, peer, other["version_id"], formula="另一目标", formula_only=True)
            db.flush()
            source = db.scalar(select(ledger.Evidence).filter_by(run_id=peer.run_id))
            base = source.rules[0]
            if path != "merged":
                if path == "review":
                    rule = claim("definition", "SUM(...)", target=peer.target).statement
                    links = [
                        dict(
                            base,
                            rule=rule.model_dump(),
                            fingerprint=semantic_fingerprint(rule),
                            destination="rule",
                        )
                    ]
                else:
                    links = []
                    for i, text in enumerate(["金额 + 税额", "金额 - 税额"]):
                        rule = claim("formula", text, target=peer.target).statement.model_copy(
                            update={"effective_from": f"202{i}-01-01"}
                        )
                        links.append(
                            dict(
                                base, rule=rule.model_dump(), fingerprint=semantic_fingerprint(rule)
                            )
                        )
                source.rules = links
                peer.phase = "merged"
                draft.materialize(db, good, settings=settings, user_id=good.user_id)
                assert (
                    peer.blocker
                    and ("AGGREGATE_OWNER_UNPROVEN" if path == "review" else "业务分歧")
                    in peer.blocker
                ), (peer.blocker, good.blocker, second.blocker, source.rules)
                assert not any("target_ref" in link for link in source.rules), (
                    peer.blocker,
                    good.blocker,
                    second.blocker,
                    source.rules,
                )
            else:
                definition = claim("definition", "另一目标", target=peer.target).statement
                source.rules = [
                    dict(
                        base,
                        rule=definition.model_dump(),
                        fingerprint=semantic_fingerprint(definition),
                        destination="rule",
                    )
                ]
                peer.phase = "queued"
                jid = control.enqueue(db, peer, peer.user_id).job_id
        elif path in ("label", "plan"):
            if path == "label":
                peer.target = "zone-a/a.md"
            else:
                build = draft.NativePlan.build

                def broken(plan):
                    if any(c.statement.target == peer.target for c in plan.claims):
                        raise ValueError("invalid target")
                    return build(plan)

                monkeypatch.setattr(draft.NativePlan, "build", broken)
            add_document(db, peer, context[2])
            peer.phase = "merged"
            draft.materialize(db, good, settings=settings, user_id=good.user_id)
        elif path != "cancelled":
            peer.phase = "queued"
            jid = control.enqueue(db, peer, peer.user_id).job_id
    if path == "cancelled":
        control.control(
            engine,
            settings,
            project_id=peer.project_id,
            run_id=peer.run_id,
            user_id=peer.user_id,
            action="cancel",
            body=control.SynthesisCommand(expected_version=peer.version, idempotency_key="cancel"),
        )
        with factory() as db:
            assert not db.get(ledger.Run, good.run_id).proposal_id
            jid = db.scalar(
                select(BackgroundJob.job_id).where(BackgroundJob.dedupe_key.startswith("barrier:"))
            )
        assert jobs.run_claimed_job(engine, jid, settings=settings) == "succeeded"
    elif path not in ("label", "plan", "review", "conflict"):
        job = jobs.claim_job(engine, jid)
        if path == "exhausted":
            expire_job(engine, factory, job, settings)
        elif path == "failed":
            with factory.begin() as db:
                worker._failed(db, job, "FAILED", "failed", settings)
        else:
            pipeline._save(
                engine, settings, peer, None, {}, {}, None if path == "merged" else "blocked", job
            )
        with factory.begin() as db:
            assert not db.get(ledger.Run, good.run_id).proposal_id
            barrier = db.scalars(
                select(BackgroundJob).filter_by(state="pending_dispatch", kind="synthesis")
            ).one()
            assert barrier.dedupe_key.startswith("barrier:")
            jid = barrier.job_id
            assert (
                worker.trigger_task_barrier(
                    db,
                    project_id=good.project_id,
                    task_id=good.task_id,
                    user_id=good.user_id,
                    settings=settings,
                )
                == jid
            )
        if path == "stale_lease":
            job = jobs.claim_job(engine, jid)
            with monkeypatch.context() as patch:
                patch.setattr(worker, "complete_in_session", lambda *args: False)
                with pytest.raises(AppError) as lost:
                    worker._execute_barrier(engine, settings, job)
                assert lost.value.code == worker.LEASE_LOST
            with factory.begin() as db:
                assert not db.get(ledger.Run, good.run_id).proposal_id
                assert not db.scalar(select(DistillationProposal).filter_by(source="migration"))
            expire_job(engine, factory, job, settings)
            with factory.begin() as db:
                assert (
                    db.scalars(
                        select(BackgroundJob.job_id).filter_by(
                            state="pending_dispatch", kind="synthesis"
                        )
                    ).all()
                    == []
                )
                jid = worker.trigger_task_barrier(
                    db,
                    project_id=good.project_id,
                    task_id=good.task_id,
                    user_id=good.user_id,
                    settings=settings,
                )
        if path in ("barrier_expired", "barrier_failed"):
            job = jobs.claim_job(engine, jid)
            if path == "barrier_expired":
                expire_job(engine, factory, job, settings)
            else:
                with factory.begin() as db:
                    db.get(BackgroundJob, jid).max_attempts = job.attempt
                    db.flush()
                    worker._failed(db, job, "FAILED", "failed", settings)
            with factory.begin() as db:
                assert db.get(BackgroundJob, jid).state == "failed"
                anchor = db.get(ledger.Run, job.payload["run_id"])
                assert anchor.phase == "merged" and not anchor.proposal_id and not anchor.blocker
                assert (
                    db.scalars(
                        select(BackgroundJob.job_id).filter_by(
                            state="pending_dispatch", kind="synthesis"
                        )
                    ).all()
                    == []
                )
                jid = worker.trigger_task_barrier(
                    db,
                    project_id=good.project_id,
                    task_id=good.task_id,
                    user_id=good.user_id,
                    settings=settings,
                )
        assert jobs.run_claimed_job(engine, jid, settings=settings) == "succeeded"
    with factory.begin() as db:
        healthy = db.get(ledger.Run, good.run_id)
        bad = db.get(ledger.Run, peer.run_id)
        if path == "merged":
            assert (
                healthy.proposal_id
                and bad.proposal_id
                == healthy.proposal_id
                == db.get(ledger.Run, second.run_id).proposal_id
            )
            return
        assert healthy.proposal_id and not bad.proposal_id
        assert db.get(ledger.Run, second.run_id).proposal_id == healthy.proposal_id
        assert bad.phase == ("cancelled" if path == "cancelled" else "blocked")
        worker.trigger_task_barrier(
            db,
            project_id=good.project_id,
            task_id=good.task_id,
            user_id=good.user_id,
            settings=settings,
        )
        assert (
            len(list(db.scalars(select(DistillationProposal).filter_by(source="migration")))) == 1
        )
        db.add(
            tasks.Task(
                task_id=good.task_id,
                project_id=good.project_id,
                user_id=good.user_id,
                key="first",
                request_digest="test",
                mode="full",
                frozen=good.frozen,
                dependencies={},
            )
        )
        db.flush()
        with pytest.raises(AppError):
            tasks.select_targets(
                db,
                good.project_id,
                tasks.MigrationScope(mode="incremental", baseline_task_id=good.task_id),
                {},
                good.frozen,
            )
