"""Tests for persistent background job recovery, lease fencing, and dedupe."""

import json
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.jobs.celery_app import create_celery_app
from semantica_agent.modules.jobs.usecases import (
    ClaimedJob,
    JobExecutionOutcome,
    SubmitJobInput,
    claim_job,
    complete_job,
    dispatch_pending_job,
    get_job_detail,
    renew_job_lease,
    run_claimed_job,
    scan_and_recover_jobs,
    submit_job,
)


def test_crash_before_dispatch_recovers_and_produces_single_effect(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        # 1. Commit pending_dispatch and simulate process crash before broker send.
        submitted = submit_job(
            engine,
            SubmitJobInput(
                project_id="air-dw",
                kind="system.noop",
                dedupe_key="crash-before-send-1",
                payload={"step": "init"},
            ),
            user_id="usr_ops",
        )
        assert submitted.state == "pending_dispatch"

        # 2. Recovery scanner dispatches only job_id once.
        dispatched_ids: list[str] = []
        summary = scan_and_recover_jobs(engine, dispatched_ids.append)
        assert summary.dispatched_pending == 1
        assert dispatched_ids == [submitted.job_id]

        # 3. Duplicate broker delivery executes twice; only first attempt commits effect.
        first_outcome = run_claimed_job(engine, submitted.job_id)
        second_outcome = run_claimed_job(engine, submitted.job_id)
        assert first_outcome == "succeeded"
        assert second_outcome == "not_claimed"

        detail = get_job_detail(engine, submitted.job_id, project_id="air-dw")
        assert detail.state == "succeeded"
        assert detail.attempt == 1
        assert detail.business_effect_count == 1
    finally:
        engine.dispose()

    with sqlite3.connect(db_path) as conn:
        effects = conn.execute(
            "SELECT job_id, dedupe_key FROM job_business_effects WHERE job_id = ?",
            (submitted.job_id,),
        ).fetchall()
    assert effects == [(submitted.job_id, "crash-before-send-1")]


def test_duplicate_concurrent_consumers_produce_single_effect(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        submitted = submit_job(
            engine,
            SubmitJobInput(
                project_id="air-dw",
                kind="system.noop",
                dedupe_key="concurrent-claim-1",
            ),
        )
        dispatch_pending_job(engine, submitted.job_id, lambda _jid: None)

        barrier = threading.Barrier(2)

        def _worker() -> str:
            barrier.wait(timeout=5)
            return run_claimed_job(engine, submitted.job_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _i: _worker(), range(2)))

        assert sorted(outcomes) == ["not_claimed", "succeeded"]
        detail = get_job_detail(engine, submitted.job_id)
        assert detail.attempt == 1
        assert detail.business_effect_count == 1
    finally:
        engine.dispose()


def test_stale_lease_renewal_and_writeback_rejected(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, db_path = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        t0 = datetime(2026, 12, 14, 4, 0, 0, tzinfo=UTC)
        submitted = submit_job(
            engine,
            SubmitJobInput(
                project_id="air-dw",
                kind="system.noop",
                dedupe_key="stale-lease-1",
                max_attempts=3,
            ),
            now=t0,
        )
        dispatch_pending_job(engine, submitted.job_id, lambda _jid: None, now=t0)

        # Worker 1 claims attempt 1 with 10s lease.
        claim1 = claim_job(engine, submitted.job_id, lease_seconds=10, now=t0)
        assert claim1 is not None
        assert claim1.attempt == 1

        # Advance clock past lease_until: recovery requeues and Worker 2 claims attempt 2.
        t_expired = t0 + timedelta(seconds=15)
        requeued: list[str] = []
        recovery = scan_and_recover_jobs(engine, requeued.append, now=t_expired)
        assert recovery.requeued_expired == 1
        assert requeued == [submitted.job_id]

        claim2 = claim_job(engine, submitted.job_id, lease_seconds=30, now=t_expired)
        assert claim2 is not None
        assert claim2.attempt == 2
        assert claim2.lease_token != claim1.lease_token

        # Worker 1 (stale lease) attempts renewal AND completion -> both MUST be rejected.
        renew_ok = renew_job_lease(
            engine,
            submitted.job_id,
            lease_token=claim1.lease_token,
            attempt=claim1.attempt,
            lease_seconds=30,
            now=t_expired + timedelta(seconds=1),
        )
        assert renew_ok is False

        stale_commit = complete_job(
            engine,
            submitted.job_id,
            lease_token=claim1.lease_token,
            attempt=claim1.attempt,
            result_payload={"owner": "stale_worker_1"},
            effect_payload={"owner": "stale_worker_1"},
            now=t_expired + timedelta(seconds=2),
        )
        assert stale_commit is False

        # Wrong lease_token on current attempt 2 must also be rejected.
        wrong_token_commit = complete_job(
            engine,
            submitted.job_id,
            lease_token="lease_wrong_token",
            attempt=claim2.attempt,
            result_payload={"owner": "impostor"},
            effect_payload={"owner": "impostor"},
            now=t_expired + timedelta(seconds=2),
        )
        assert wrong_token_commit is False

        # Worker 2 (active lease) commits cleanly with its own payload.
        fresh_commit = complete_job(
            engine,
            submitted.job_id,
            lease_token=claim2.lease_token,
            attempt=claim2.attempt,
            result_payload={"owner": "fresh_worker_2"},
            effect_payload={"owner": "fresh_worker_2"},
            now=t_expired + timedelta(seconds=3),
        )
        assert fresh_commit is True

        detail = get_job_detail(engine, submitted.job_id)
        assert detail.state == "succeeded"
        assert detail.attempt == 2
        assert detail.result == {"owner": "fresh_worker_2"}
        assert detail.business_effect_count == 1
    finally:
        engine.dispose()

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT outcome_json FROM job_business_effects WHERE job_id = ?",
            (submitted.job_id,),
        ).fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0][0]) == {"owner": "fresh_worker_2"}


def test_unknown_external_submit_transitions_to_needs_reconcile_without_auto_retry(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        t0 = datetime(2026, 12, 14, 5, 0, 0, tzinfo=UTC)

        # Case A: handler reports unknown external submission outcome.
        unknown_job = submit_job(
            engine,
            SubmitJobInput(
                project_id="air-dw",
                kind="external.submit",
                dedupe_key="ext-unknown-1",
                idempotent=False,
            ),
            now=t0,
        )

        def _unknown_handler(_job: ClaimedJob) -> JobExecutionOutcome:
            return JobExecutionOutcome(
                status="unknown_external",
                error_code="EXTERNAL_SUBMIT_UNKNOWN",
                error_message="Gateway timed out after POST; status unknown",
            )

        res = run_claimed_job(
            engine,
            unknown_job.job_id,
            handlers={"external.submit": _unknown_handler},
            now_fn=lambda: t0,
        )
        assert res == "needs_reconcile"

        # Case B: non-idempotent job crashes while running -> recovery marks needs_reconcile.
        crashed_job = submit_job(
            engine,
            SubmitJobInput(
                project_id="air-dw",
                kind="external.submit",
                dedupe_key="ext-crash-2",
                idempotent=False,
            ),
            now=t0,
        )
        claim_crashed = claim_job(engine, crashed_job.job_id, lease_seconds=10, now=t0)
        assert claim_crashed is not None

        requeued: list[str] = []
        recovery = scan_and_recover_jobs(
            engine,
            requeued.append,
            now=t0 + timedelta(seconds=20),
        )
        assert requeued == []
        assert recovery.marked_needs_reconcile == 1
        assert recovery.reconcile_job_ids == [crashed_job.job_id]

        # Subsequent recovery scan must NEVER dispatch either needs_reconcile job.
        second_requeued: list[str] = []
        second_recovery = scan_and_recover_jobs(
            engine,
            second_requeued.append,
            now=t0 + timedelta(seconds=40),
        )
        assert second_requeued == []
        assert second_recovery.dispatched_pending == 0
        assert second_recovery.requeued_expired == 0
        assert get_job_detail(engine, unknown_job.job_id).state == "needs_reconcile"
        assert get_job_detail(engine, crashed_job.job_id).state == "needs_reconcile"
    finally:
        engine.dispose()


def test_active_dedupe_key_conflict_and_reuse_after_completion(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        first = submit_job(
            engine,
            SubmitJobInput(project_id="air-dw", kind="system.noop", dedupe_key="same-key"),
        )
        with pytest.raises(AppError) as exc_info:
            submit_job(
                engine,
                SubmitJobInput(project_id="air-dw", kind="system.noop", dedupe_key="same-key"),
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "JOB_ALREADY_ACTIVE"
        assert exc_info.value.data == {"existing_job_id": first.job_id}

        assert run_claimed_job(engine, first.job_id) == "succeeded"

        # Once completed, the same dedupe_key can be submitted again.
        second = submit_job(
            engine,
            SubmitJobInput(project_id="air-dw", kind="system.noop", dedupe_key="same-key"),
        )
        assert second.job_id != first.job_id
    finally:
        engine.dispose()


def test_system_dispatch_modes_own_delivery(migrated_settings_factory, monkeypatch):
    from semantica_agent.modules.jobs import dispatch, router

    settings, _ = migrated_settings_factory()
    admin, _, _ = _setup_admin_and_member(settings)
    settings = settings.model_copy(update={"app_env": "development"})
    sent = []
    monkeypatch.setattr(dispatch, "get_settings", lambda: settings)
    monkeypatch.setattr(
        dispatch, "_schedule", lambda engine, cfg, items: sent.extend(jid for jid, _ in items)
    )
    monkeypatch.setattr(router, "dispatch_job_via_celery", lambda cfg, jid: sent.append(jid))
    with TestClient(create_app(settings), headers=admin) as client:
        for mode, expected in [
            ("deferred_outbox", "pending_dispatch"),
            ("inline_smoke", "succeeded"),
            ("broker", "queued"),
        ]:
            result = client.post(
                "/api/v1/system/jobs",
                json=dict(
                    project_id="air-dw", kind="system.noop", dedupe_key=mode, dispatch_mode=mode
                ),
            )
            assert result.status_code == 201, result.text
            job = result.json()["data"]
            assert job["state"] == expected
            assert sent == ([job["job_id"]] if mode == "broker" else [])


def test_jobs_rest_api_pagination_lookup_and_project_isolation(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    admin, _, _ = _setup_admin_and_member(settings)
    with TestClient(create_app(settings), headers=admin) as client:
        # Submit deferred_outbox job, hit 409 on duplicate, then recover inline.
        created = client.post(
            "/api/v1/system/jobs",
            json={
                "project_id": "air-dw",
                "kind": "system.noop",
                "dedupe_key": "api-recover-1",
                "dispatch_mode": "deferred_outbox",
            },
            headers={"X-Semantica-Project": "air-dw"},
        )
        assert created.status_code == 201
        job_id = created.json()["data"]["job_id"]
        assert created.json()["data"]["state"] == "pending_dispatch"

        dup = client.post(
            "/api/v1/system/jobs",
            json={
                "project_id": "air-dw",
                "kind": "system.noop",
                "dedupe_key": "api-recover-1",
            },
        )
        assert dup.status_code == 409
        assert dup.json()["code"] == "JOB_ALREADY_ACTIVE"

        # Cross-project lookup must fail with 403.
        cross = client.get(f"/api/v1/system/jobs/{job_id}", params={"project_id": "knowledge-only"})
        assert cross.status_code == 403
        assert cross.json()["code"] == "IAM_PERMISSION_DENIED"

        # Missing job_id returns 404.
        missing = client.get("/api/v1/system/jobs/job_missing_999")
        assert missing.status_code == 404
        assert missing.json()["code"] == "NOT_FOUND"

        # Trigger recovery and verify job succeeded with 1 business effect.
        recovered = client.post("/api/v1/system/jobs/recover", json={"execute_inline": True})
        assert recovered.status_code == 200
        assert recovered.json()["data"]["dispatched_pending"] == 1
        assert recovered.json()["data"]["executed_inline"] == 1

        detail = client.get(f"/api/v1/system/jobs/{job_id}", params={"project_id": "air-dw"})
        assert detail.status_code == 200
        assert detail.json()["data"]["state"] == "succeeded"
        assert detail.json()["data"]["business_effect_count"] == 1

        listed = client.get("/api/v1/system/jobs", params={"project_id": "air-dw"})
        assert listed.status_code == 200
        assert listed.json()["data"]["total"] == 1


def test_celery_app_config_and_execute_task(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    celery = create_celery_app(settings)
    assert celery.conf.task_acks_late is True
    assert celery.conf.worker_prefetch_multiplier == 1
    assert "semantica.execute_job" in celery.tasks

    engine = create_db_engine(settings.database_url)
    try:
        submitted = submit_job(
            engine,
            SubmitJobInput(project_id="platform", kind="system.noop", dedupe_key="celery-task-1"),
        )
    finally:
        engine.dispose()

    task_result = celery.tasks["semantica.execute_job"].run(submitted.job_id)
    assert task_result == "succeeded"


def test_recovery_defers_unbound_business_jobs_and_rejects_unknown_kind(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    admin, _, _ = _setup_admin_and_member(settings)
    with TestClient(create_app(settings), headers=admin) as client:
        url = "/api/v1/system/jobs"
        ids = []
        for kind in ("zone_a.migrate", "zone_c_commit", "s07_build"):
            created = client.post(url, json={"kind": kind, "dedupe_key": kind})
            assert created.status_code == 403
            ids.append(
                submit_job(
                    client.app.state.engine, SubmitJobInput(kind=kind, dedupe_key=kind)
                ).job_id
            )
        client.post(url + "/recover", json={"execute_inline": True})
        worker = create_celery_app(settings).tasks["semantica.execute_job"]
        for job_id in ids:
            assert worker.run(job_id) == "not_claimed"
            detail = client.get(f"{url}/{job_id}").json()["data"]
            assert (detail["state"], detail["attempt"]) == ("pending_dispatch", 0)
            assert detail["error_code"] is None
        unknown = client.post(
            url,
            json={
                "kind": "unknown.kind",
                "dedupe_key": "unknown",
                "dispatch_mode": "inline_smoke",
            },
        )
        assert unknown.json()["data"]["error_code"] == "UNKNOWN_JOB_KIND"


@pytest.mark.parametrize("expired", [True, False])
def test_recovery_keeps_unsent_job_recoverable_after_broker_failure(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]], expired: bool
) -> None:
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        job = submit_job(engine, SubmitJobInput(kind="system.noop", dedupe_key="interrupted"))
        now = datetime.now(UTC)
        if expired:
            assert claim_job(engine, job.job_id, now=now - timedelta(minutes=5))

        def unavailable(job_id: str) -> None:
            # The reservation is committed before broker I/O and reversed on failure.
            assert get_job_detail(engine, job_id).state == "queued"
            raise ConnectionError("broker unavailable")

        with pytest.raises(ConnectionError):
            scan_and_recover_jobs(engine, unavailable, now=now)
        assert get_job_detail(engine, job.job_id).state == "pending_dispatch"
        sent: list[str] = []
        assert scan_and_recover_jobs(engine, sent.append).dispatched_pending == 1
        assert sent == [job.job_id]
        assert run_claimed_job(engine, job.job_id) == "succeeded"
        assert get_job_detail(engine, job.job_id).business_effect_count == 1
    finally:
        engine.dispose()


def test_inline_document_job_waits_for_config_and_rechecks_permissions(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    from test_document_migration import TEST_KEK, _FakeDualModelClient, _seed_user
    from test_zone_c_git_commit import _bootstrap_admin_headers, _create_project

    settings, db_path = migrated_settings_factory()
    settings = settings.model_copy(
        update={
            "credential_master_keys": TEST_KEK,
            "credential_active_key_version": "v1",
        }
    )
    app = create_app(settings)
    fake = _FakeDualModelClient()
    app.state.zone_a_migration_client = fake
    with TestClient(app) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        _create_project(client, headers, project_id="proj_air", admin_user_id=uid)
        operator = _seed_user(settings, user_id="usr_op", username="operator", role_id="admin")
        jobs = "/api/v1/system/jobs"
        for name, actor in [("first", headers), ("second", operator)]:
            upload = client.post(
                "/api/v1/knowledge/proj_air/zone-a/documents",
                headers=actor,
                data={"folder_path": "core"},
                files=[
                    (
                        "files",
                        (name + ".md", f"# {name}\n有效订单\n已出票且非测试单", "text/markdown"),
                    )
                ],
            )
            assert upload.status_code == 200, upload.text
        assert (
            client.post(jobs + "/recover", headers=headers, json={"execute_inline": True}).json()[
                "data"
            ]["executed_inline"]
            == 0
        )
        assert all(
            job["state"] == "pending_dispatch"
            for job in client.get(jobs, headers=headers).json()["data"]["items"]
        )
        assert (
            client.put(
                "/api/v1/admin/platform-sk",
                headers=headers,
                json={
                    "base_url": settings.default_litellm_base_url,
                    "api_key": "sk-" + "a" * 32,
                    "secret_action": "replace",
                    "default_distill_model": "qwen-plus",
                    "default_verify_model": "qwen-max",
                    "expected_version": 1,
                },
            ).status_code
            == 200
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE iam_users SET role_id='user' WHERE user_id='usr_op'")
        assert client.post(jobs + "/recover", json={"execute_inline": True}).status_code == 401
        assert (
            client.post(
                jobs + "/recover", headers=operator, json={"execute_inline": True}
            ).status_code
            == 403
        )
        assert not fake.generate_calls
        assert (
            client.post(jobs + "/recover", headers=headers, json={"execute_inline": True}).json()[
                "data"
            ]["executed_inline"]
            == 1
        )
        details = {
            job["user_id"]: job for job in client.get(jobs, headers=headers).json()["data"]["items"]
        }
        assert details[uid]["state"] == "succeeded"
        assert details["usr_op"]["error_code"] == "IAM_PERMISSION_DENIED"
        assert len(fake.generate_calls) == len(fake.verify_calls) == 1

        fake.fail_verify = True
        failed_upload = client.post(
            "/api/v1/knowledge/proj_air/zone-a/documents",
            headers=headers,
            data={"folder_path": "core"},
            files=[("files", ("third.md", "# third\n有效订单\n已出票且非测试单", "text/markdown"))],
        )
        failed_id = failed_upload.json()["data"]["items"][0]["job_id"]
        client.post(jobs + "/recover", headers=headers, json={"execute_inline": True})
        failed = client.get(f"{jobs}/{failed_id}", headers=headers).json()["data"]
        assert failed["state"] == "failed"
        assert failed["error_code"] == "MIGRATION_VERIFY_502"


def test_celery_commits_approved_revision_and_defers_build(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    from test_zone_c_git_commit import _air_docs, _bootstrap_admin_headers, _create_project

    settings, _ = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        _create_project(client, headers, project_id="proj_air", admin_user_id=uid)
        url = "/api/v1/distillation/proj_air"
        proposal = client.post(
            url + "/proposals",
            headers=headers,
            json={
                "source": "manual",
                "title": "Air ontology",
                "files": [
                    {"file_path": path, "operation": "create", "yaml_content": content}
                    for path, content in _air_docs().items()
                ],
                "evidence_refs": ["doc_air@v2#L1-L5"],
            },
        )
        assert proposal.status_code == 200, proposal.text
        prop = proposal.json()["data"]
        approved = client.post(
            url + f"/items/{prop['proposal_id']}/decide",
            headers=headers,
            json={
                "action": "approve",
                "expected_revision": 1,
                "expected_manifest_sha256": prop["manifest_sha256"],
                "expected_evidence_sha256": prop["evidence_sha256"],
            },
        )
        assert approved.status_code == 200, approved.text
        job_id = approved.json()["data"]["commit_job_id"]
        worker = create_celery_app(settings).tasks["semantica.execute_job"]
        assert worker.run(job_id) == "succeeded"
        assert worker.run(job_id) == "not_claimed"
        jobs = "/api/v1/system/jobs"
        detail = client.get(f"{jobs}/{job_id}", headers=headers).json()["data"]
        assert detail["result"]["commit_sha"]
        build = detail["result"]["build_job_id"]
        delivery = client.get(url + f"/items/{prop['proposal_id']}", headers=headers).json()[
            "data"
        ]["delivery"]
        assert delivery["waiting_reason"] == "initial_full_build_required"
        assert worker.run(build) == "not_claimed"
        assert (
            client.get(f"{jobs}/{build}", headers=headers).json()["data"]["state"]
            == "pending_dispatch"
        )


def test_first_write_job_rolls_back_with_caller_transaction(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.jobs.usecases import submit_job_in_session

    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        with create_session_factory(engine)() as session:
            job = submit_job_in_session(
                session, SubmitJobInput(kind="system.noop", dedupe_key="rollback")
            )
            session.rollback()
        with pytest.raises(AppError) as error:
            get_job_detail(engine, job.job_id)
        assert error.value.code == "NOT_FOUND"
    finally:
        engine.dispose()


def test_fast_worker_retry_is_not_overwritten_by_late_dispatch_ack(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        job = submit_job(engine, SubmitJobInput(kind="system.noop", dedupe_key="late-ack"))

        def deliver(job_id: str) -> None:
            run_claimed_job(
                engine,
                job_id,
                handlers={
                    "system.noop": lambda _: JobExecutionOutcome(status="failed", retryable=True),
                },
            )

        scan_and_recover_jobs(engine, deliver)
        assert get_job_detail(engine, job.job_id).state == "pending_dispatch"
        assert scan_and_recover_jobs(engine, lambda _: None).dispatched_pending == 1
        assert run_claimed_job(engine, job.job_id) == "succeeded"
    finally:
        engine.dispose()
