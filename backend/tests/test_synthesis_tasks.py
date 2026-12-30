"""Task creation is explicit and only target discovery is narrowed by the selection."""

import pytest
from test_document_snapshots import kb as kb
from test_native_knowledge_topics import sources as sources
from test_synthesis_control import command
from test_synthesis_router import ROOT
from test_synthesis_router import published as published
from test_synthesis_worker import queue as queue
from test_zone_b_publication import warehouse as warehouse

TASKS = "/api/v1/distillation/proj_kb/synthesis-tasks"


def ok(response):
    assert response.status_code == 200, response.text[:300]
    return response.json()["data"]


def test_preview_binds_model_policy_even_without_version_bump(published):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.operations.models import PlatformModelConfig

    client, _, args, _ = published
    scope = {"mode": "full"}
    settings = client.app.state.settings
    for field in (
        "budget",
        "stage1_verification_protocol",
        "stage2_verification_protocol",
        "default_verify_model",
        "secondary_verify_model",
        "default_distill_model",
        "base_url",
    ):
        signature = ok(client.post(TASKS + "/preview", json=scope))["preview_digest"]
        with Session(args["engine"]) as db, db.begin():
            cfg = db.get(PlatformModelConfig, "default")
            if field == "budget":
                budgets = settings.platform_model_budgets
                budgets[cfg.default_distill_model] = budgets[cfg.default_distill_model].model_copy(
                    update={"audit_target_input": 1000}
                )
            elif field.endswith("_protocol"):
                setattr(settings, field, "semantic_v2")
            else:
                setattr(cfg, field, field)
        response = client.post(
            TASKS, json=scope | dict(preview_digest=signature, idempotency_key=field)
        )
        assert response.status_code == 409
        assert response.json()["code"] == "SYNTHESIS_SCOPE_CHANGED"


@pytest.mark.parametrize("change", ["model", "budget", "missing_budget", "resume"])
def test_worker_rejects_policy_change_after_multi_target_start(warehouse, sources, change):
    from native_adp_helpers import build_release, prepare
    from sqlalchemy import select
    from test_cross_doc_migration import TASKS as path
    from test_cross_doc_migration import upload
    from test_stage2_semantic_v2 import Gateway

    from semantica_agent.modules.distillation.evidence_ledger import Run
    from semantica_agent.modules.distillation.semantic_pipeline import analyze
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.jobs.usecases import claim_job
    from semantica_agent.modules.operations.models import PlatformModelConfig

    client, _, factory, _ = warehouse
    prepare(warehouse)
    for target in ("手续费", "订单金额"):
        upload(client, target, [(target, "definition", target + "指已出票金额。")])
    build_release(client)
    settings = client.app.state.settings
    settings.stage2_verification_protocol = "semantic_v2"
    with factory.begin() as db:
        cfg = db.get(PlatformModelConfig, "default")
        cfg.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            cfg.default_verify_model
        ]
    preview = ok(client.post(path + "/preview", json={"mode": "full"}))
    task = ok(
        client.post(
            path,
            json=dict(mode="full", preview_digest=preview["preview_digest"], idempotency_key="pin"),
        )
    )
    with factory.begin() as db:
        runs = db.scalars(select(Run).filter_by(task_id=task["task_id"])).all()
        assert len(runs) == 2 and runs[0].config == runs[1].config
        pinned = runs[0].config
        cfg = db.get(PlatformModelConfig, "default")
        budget = settings.platform_model_budgets["second"]
        if change == "model":
            settings.platform_model_budgets["other"] = budget
            cfg.secondary_verify_model = "other"
        elif change == "missing_budget":
            del settings.platform_model_budgets["second"]
        elif change == "budget":
            settings.platform_model_budgets["second"] = budget.model_copy(
                update={"audit_target_input": 1000}
            )
        jobs = [
            (
                r.run_id,
                db.scalar(
                    select(BackgroundJob.job_id).filter_by(
                        kind="synthesis", dedupe_key=f"{r.run_id}:{r.version}"
                    )
                ),
            )
            for r in runs
        ]
    engine = client.app.state.engine
    gateway = Gateway()
    claimed = [(rid, claim_job(engine, jid)) for rid, jid in jobs]
    if change == "resume":
        from semantica_agent.modules.distillation.semantic_batches import Calls
        from semantica_agent.modules.distillation.synthesis_records import Journal

        for rid, job in claimed:
            with factory() as db:
                live = db.get(Run, rid)
                db.expunge(live)
            journal = Journal(Calls(engine, settings, live, gateway, job), job)
            assert journal.config["pinned_models"] == pinned["pinned_models"]
        settings.platform_model_budgets["second"] = budget.model_copy(
            update={"audit_target_input": 1000}
        )
    for rid, job in claimed:
        result = analyze(engine, settings, rid, client=gateway, job=job)
        assert not gateway.calls
        assert result.phase == "blocked" and result.blocker_code == "MODEL_POLICY_CHANGED"
    assert pinned["pinned_policy_digest"] and pinned["pinned_models"][-1]["model"] == "second"


def test_reanalyze_pins_stage2_policy_and_blocks_post_enqueue_change(published):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from test_stage2_semantic_v2 import Gateway

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.distillation.evidence_ledger import Run
    from semantica_agent.modules.distillation.semantic_pipeline import analyze
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.jobs.usecases import claim_job
    from semantica_agent.modules.operations.models import PlatformModelConfig
    from semantica_agent.request_budget import ModelBudget

    client, _, args, run = published
    settings = args["settings"]
    engine = args["engine"]
    settings.stage2_verification_protocol = "semantic_v2"
    budget = ModelBudget(window=64000, output=4096, margin=512, audit_output=2048)
    factory = create_session_factory(engine)
    with factory.begin() as db:
        cfg = db.get(PlatformModelConfig, "default")
        cfg.secondary_verify_model = "second"
        for name in (cfg.default_distill_model, cfg.default_verify_model, "second"):
            settings.platform_model_budgets[name] = budget

    response = client.post(
        ROOT + run.run_id + "/reanalyze",
        json=command(run.version, "reanalyze-pinned"),
    )
    assert response.status_code == 200
    child = response.json()["data"]
    with Session(engine) as db:
        live = db.get(Run, child["synthesis_run_id"])
        assert live.config.get("pinned_policy_digest")
        assert live.config.get("pinned_models")[-1]["model"] == "second"
        job_id = db.scalar(
            select(BackgroundJob.job_id).filter_by(
                kind="synthesis", dedupe_key=f"{live.run_id}:{live.version}"
            )
        )
    settings.platform_model_budgets["second"] = budget.model_copy(
        update={"audit_target_input": 1000}
    )
    gateway = Gateway()
    result = analyze(
        engine, settings, child["synthesis_run_id"], client=gateway, job=claim_job(engine, job_id)
    )
    assert not gateway.calls
    assert result.phase == "blocked" and result.blocker_code == "MODEL_POLICY_CHANGED"


def test_new_task_requires_a_second_verifier_before_dispatch(published):
    client = published[0]
    client.app.state.settings.stage2_verification_protocol = "semantic_v2"
    scope = {"mode": "full"}
    preview = ok(client.post(TASKS + "/preview", json=scope))
    response = client.post(
        TASKS,
        json=dict(
            scope, preview_digest=preview["preview_digest"], idempotency_key="missing-verifier"
        ),
    )
    assert response.status_code == 412 and response.json()["code"] == "MODEL_POLICY_INVALID"


def test_no_applicable_evidence_is_reviewable(published, monkeypatch):
    from semantica_agent.modules.distillation import evidence_ledger

    client = published[0]
    scope = {"mode": "full"}
    preview = ok(client.post(TASKS + "/preview", json=scope))
    monkeypatch.setattr(
        evidence_ledger, "gather_many", lambda *args, targets, **kwargs: {t: {} for t in targets}
    )
    task = ok(
        client.post(
            TASKS,
            json=dict(
                scope, preview_digest=preview["preview_digest"], idempotency_key="no-evidence"
            ),
        )
    )
    (run,) = ok(client.get(TASKS + "/" + task["task_id"]))["items"]
    assert run["blocker_kind"] == run["review_kind"] == "evidence"
    assert run["blocker_code"] == "EVIDENCE_MISSING" and not run["proposal_id"]


def test_exhausted_worker_records_job_failure_without_business_review(queue):
    from datetime import timedelta

    from test_synthesis_worker import enqueue

    from semantica_agent.modules.distillation.evidence_ledger import Run
    from semantica_agent.modules.distillation.synthesis_review import migration_review_kind
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.jobs import usecases as jobs
    from semantica_agent.modules.jobs.models import BackgroundJob

    engine, settings, factory = queue
    rid, jid = enqueue(queue, max_attempts=1)
    jobs.claim_job(engine, jid, now=_utc_now() - timedelta(minutes=5))
    jobs.scan_and_recover_jobs(engine, lambda _: pytest.fail("expired"), settings=settings)
    with factory() as db:
        run = db.get(Run, rid)
        assert run.blocker_kind == "technical" and migration_review_kind(run) is None
        assert run.blocker_code == db.get(BackgroundJob, jid).error_code == "MAX_ATTEMPTS_EXCEEDED"


def test_selected_documents_do_not_hide_other_authorized_evidence(published):
    client, docs, args, run = published
    body = dict(mode="selected", doc_ids=[docs[0]["doc_id"]])
    preview = ok(client.post(TASKS + "/preview", json=body))
    assert preview["target_documents"] == 1 and preview["evidence_documents"] == 2
    assert preview["target_count"] == 1 and preview["targets"] == ["有效订单"]
    request = dict(**body, preview_digest=preview["preview_digest"], idempotency_key="selected")
    task = ok(client.post(TASKS, json=request))
    assert ok(client.post(TASKS, json=request)) == task
    assert ok(client.get(TASKS))["total"] == 1
    detail = ok(client.get(TASKS + "/" + task["task_id"]))
    assert detail["total"] == 1
    child = detail["items"][0]
    assert child["phase"] == "queued" and child["coverage"]["denominator"] == 2
    assert (
        ok(
            client.post(ROOT + child["synthesis_run_id"] + "/pause", json=command(child["version"]))
        )["phase"]
        == "paused"
    )


def test_stale_references_allow_only_reanalysis_after_pause(published):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation.evidence_ledger import Run
    from semantica_agent.modules.distillation.synthesis_tasks import Task

    client, _, args, _ = published
    scope = {"mode": "full"}
    digest = ok(client.post(TASKS + "/preview", json=scope))["preview_digest"]
    task = ok(client.post(TASKS, json=scope | dict(preview_digest=digest, idempotency_key="old")))
    path = TASKS + "/" + task["task_id"]
    ref = ok(client.get(path + "/references"))["items"][0]
    assert ref["available_actions"] == []
    rid = ref["synthesis_run_id"]
    paused = ok(client.post(ROOT + rid + "/pause", json=command(ref["version"])))
    with Session(args["engine"]) as db, db.begin():
        for row in (db.get(Task, task["task_id"]), db.get(Run, rid)):
            row.frozen = dict(row.frozen, a_snapshot_ref="expired")
    for url in (path, ROOT + rid):
        response = client.get(url)
        assert response.status_code == 409 and response.json()["code"] == "A_EVIDENCE_STALE"
    assert ok(client.get(path + "/references"))["items"] == [
        dict(synthesis_run_id=rid, version=paused["version"], available_actions=["reanalyze"])
    ]
    child = ok(client.post(ROOT + rid + "/reanalyze", json=command(paused["version"], "retry")))
    assert child["previous_id"] == rid


def test_scope_is_versioned_and_authorized(published):
    client, docs, _, _ = published
    body = {"mode": "full"}
    assert (
        client.post(TASKS + "/preview", json=body, headers={"Authorization": ""}).status_code == 401
    )
    assert (
        client.post(
            TASKS + "/preview", json=body, headers={"X-Semantica-Project": "other"}
        ).status_code
        == 400
    )
    for scope in (
        {"mode": "selected"},
        {"mode": "selected", "doc_ids": ["other"]},
        {"mode": "incremental"},
    ):
        assert client.post(TASKS + "/preview", json=scope).status_code == 409
    preview = ok(client.post(TASKS + "/preview", json=body))
    req = body | dict(preview_digest="0" * 64, idempotency_key="test")
    assert client.post(TASKS, json=req).status_code == 409
    req["preview_digest"] = preview["preview_digest"]
    first = ok(client.post(TASKS, json=req))
    assert (
        client.post(
            TASKS, json=req | dict(mode="selected", doc_ids=[docs[0]["doc_id"]])
        ).status_code
        == 409
    )
    assert (
        ok(client.get(TASKS + "/" + first["task_id"] + "/references"))["items"][0]["version"] == 2
    )


def test_exclusion_is_per_location_and_cannot_be_replayed_on_a_peer(published):
    client, _, args, run = published
    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.distillation.evidence_ledger import Run

    with create_session_factory(args["engine"]).begin() as db:
        db.get(Run, run.run_id).phase = "blocked"
    path = ROOT + run.run_id
    items = ok(client.get(path + "/evidence"))["items"]
    urls = [path + "/evidence/" + row["fingerprint"] + "/exclude" for row in items]
    body = command() | dict(reason="仅涉及旧版渠道")
    assert client.post(urls[0], json=body | dict(reason=" ")).status_code == 422
    saved = ok(client.post(urls[0], json=body))
    assert saved["version"] == 2
    assert ok(client.post(urls[0], json=body)) == saved
    assert client.post(urls[1], json=body).status_code == 409
    detail = ok(client.get(path))
    assert detail["coverage"]["excluded"] == 1 and detail["coverage"]["blocked"]


def test_completed_task_can_drive_zero_change_preview_and_create_a_review(kb):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from test_semantic_pipeline import Local, prepare
    from test_snapshot_approval import QUEUE, approve

    from semantica_agent.modules.distillation.semantic_pipeline import analyze
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.jobs.usecases import claim_job

    engine, settings, _ = prepare(kb, 2)
    client = kb[0]
    body = {"mode": "full"}
    preview = ok(client.post(TASKS + "/preview", json=body))
    receipt = ok(
        client.post(
            TASKS,
            json=body | dict(preview_digest=preview["preview_digest"], idempotency_key="full"),
        )
    )
    path = TASKS + "/" + receipt["task_id"]
    detail = ok(client.get(path))["items"][0]
    with Session(engine) as db:
        jid = db.scalar(select(BackgroundJob.job_id).filter_by(kind="synthesis"))
    inc = dict(mode="incremental", baseline_task_id=receipt["task_id"])
    assert client.post(TASKS + "/preview", json=inc).status_code == 409
    finished = analyze(
        engine, settings, detail["synthesis_run_id"], client=Local(), job=claim_job(engine, jid)
    )
    assert finished.phase == "merged"
    next_preview = ok(client.post(TASKS + "/preview", json=inc))
    assert next_preview["target_count"] == 0 and next_preview["targets"] == []
    item = ok(client.get(QUEUE + "/items/" + finished.proposal_id))
    assert not item["synthesis_blocked"]
    assert approve(client, item).is_success


def test_discovery_scans_release_once_for_many_targets(published, monkeypatch):
    from semantica_agent.modules.distillation import evidence_ledger, frozen_sources

    _, _, args, run = published
    calls = []
    read = frozen_sources._read

    def counted(*a, **kw):
        calls.append(1)
        return read(*a, **kw)

    monkeypatch.setattr(frozen_sources, "_read", counted)
    groups = evidence_ledger.gather_many(
        args["engine"],
        args["settings"],
        user_id=run.user_id,
        frozen=run.frozen,
        targets=["有效订单", "撤回词"],
    )
    assert len(groups["有效订单"]) == 2 and not groups["撤回词"]
    assert len(calls) == 1


def test_existing_proposal_entries_require_current_revision_and_project_kind(published):
    from sqlalchemy.orm import Session
    from test_snapshot_approval import proposal

    from semantica_agent.modules.distillation.models import DistillationProposal

    client, _, args, _ = published
    for source in ("correction", "conversation", "coldstart", "gaps", "b_zone_alignment", "manual"):
        item = proposal(client)
        pid = item["proposal_id"]
        with Session(args["engine"]) as db, db.begin():
            db.get(DistillationProposal, pid).source = source
        scope = dict(mode="selected", target="有效订单", proposal_id=pid, expected_revision=1)
        assert (
            client.post(TASKS + "/preview", json=scope | dict(expected_revision=2)).status_code
            == 409
        )
        result = client.post(TASKS + "/preview", json=scope)
        # Changing the source label cannot manufacture an original scan or feedback receipt.
        assert result.status_code == 409 and not result.json()["data"]


def test_reanalysis_is_visible_after_leaving_the_dialog(published):
    from test_synthesis_control import post

    client, _, _, run = published
    result = ok(post(client, run, "reanalyze"))
    for size in (1, 20, 100):
        tasks = ok(client.get(TASKS, params={"page_size": size}))
        assert tasks["total"] == 1
        (task,) = tasks["items"]
        assert task["mode"] == "selected"
        detail = ok(client.get(TASKS + "/" + task["task_id"], params={"page_size": size}))
        assert detail["items"][0]["synthesis_run_id"] == result["synthesis_run_id"]


@pytest.mark.parametrize("excluded_index", (0, 1))
def test_excluded_conflict_stays_audited_when_survivor_is_rechecked(kb, excluded_index):
    from sqlalchemy.orm import Session
    from test_semantic_pipeline import Local, prepare

    from semantica_agent.modules.distillation import evidence_ledger as ledger
    from semantica_agent.modules.distillation.semantic_pipeline import analyze
    from semantica_agent.modules.jobs.usecases import claim_job

    client = kb[0]
    engine, settings, run = prepare(kb, 2, tails=["含税。", "不含税。"])
    blocked = analyze(engine, settings, run.run_id, client=Local())
    path = ROOT + run.run_id
    items = ok(client.get(path + "/evidence"))["items"]
    assert all(i["status"] == "CONFLICTED" for i in items)
    key = items[excluded_index]["fingerprint"]
    reason = "该出处属于旧口径"
    receipt = ok(
        client.post(
            path + "/evidence/" + key + "/exclude",
            json=command(blocked.version, "exclude") | dict(reason=reason),
        )
    )
    detail = ok(client.get(path))
    assert detail["available_actions"] == ["resume", "reanalyze", "cancel"]
    assert all(detail[k] is None for k in ("blocker_kind", "blocker_code", "blocker_details"))
    job = ok(client.post(path + "/resume", json=command(receipt["version"], "again")))
    result = analyze(
        engine, settings, run.run_id, client=Local(), job=claim_job(engine, job["job_id"])
    )
    assert result.phase == "merged"
    with Session(engine) as db:
        excluded = db.get(ledger.Evidence, (run.run_id, key))
        assert excluded.status == "EXCLUDED" and excluded.reason == reason
        assert ledger.coverage(db, run.run_id)["merged"] == 1


@pytest.mark.parametrize("name", ("撤回专有词", "withdrawn_identifier"))
def test_incremental_preview_never_discloses_a_withdrawn_name(published, name):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation.synthesis_tasks import Task

    client, _, args, run = published
    with Session(args["engine"]) as db, db.begin():
        db.add(
            Task(
                task_id="old",
                project_id=run.project_id,
                user_id=run.user_id,
                key="old",
                request_digest="a" * 64,
                mode="full",
                frozen=run.frozen,
                dependencies={"withdrawn": {"terms": [name]}},
            )
        )
    scope = dict(mode="incremental", baseline_task_id="old")
    response = client.post(TASKS + "/preview", json=scope)
    assert response.status_code == 409 and name not in str(response.json())
    assert response.json()["code"] == "SYNTHESIS_SCOPE_CHANGED"

    with Session(args["engine"]) as db, db.begin():
        db.get(Task, "old").dependencies = {"withdrawn": {"terms": ["有效订单"]}}
    assert ok(client.post(TASKS + "/preview", json=scope))["targets"] == ["有效订单"]


def test_start_rejects_mid_flight_platform_policy_change_during_gather(published, monkeypatch):
    from datetime import UTC, datetime

    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation import evidence_ledger
    from semantica_agent.modules.operations.models import PlatformModelConfig

    client, _, args, _ = published
    scope = {"mode": "full"}
    first_preview = ok(client.post(TASKS + "/preview", json=scope))
    original_gather = evidence_ledger.gather_many

    def racing_gather(*a, **kw):
        result = original_gather(*a, **kw)
        now = datetime.now(UTC)
        with Session(args["engine"]) as db, db.begin():
            cfg = db.get(PlatformModelConfig, "default")
            if cfg is None:
                db.add(
                    PlatformModelConfig(
                        config_id="default",
                        base_url=args["settings"].default_litellm_base_url,
                        default_distill_model="changed-primary",
                        default_verify_model="changed-verifier",
                        secondary_verify_model="",
                        version=2,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                cfg.default_verify_model = "changed-verifier"
                cfg.version += 1
        return result

    monkeypatch.setattr(evidence_ledger, "gather_many", racing_gather)
    response = client.post(
        TASKS,
        json=scope
        | dict(preview_digest=first_preview["preview_digest"], idempotency_key="race-policy"),
    )
    assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_SCOPE_CHANGED"
