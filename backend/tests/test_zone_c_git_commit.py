"""Tests for Issue #36: idempotent atomic Zone C Git commits, recovery, and conflict guards."""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import permutations
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from identity_helpers import bootstrap_admin_headers as _bootstrap_admin_headers
from identity_helpers import create_project as _create_project
from identity_helpers import seed_user_headers as _seed_user_headers
from native_air import MAPPING, MODEL, ONTOLOGY
from native_air import air_docs as _air_docs
from sqlalchemy import event, select

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.distillation import usecases as review
from semantica_agent.modules.distillation.models import (
    DistillationDecision,
    DistillationProposal,
    DistillationRevision,
)
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.iam.usecases import (
    resolve_authenticated_session,
)
from semantica_agent.modules.jobs import business
from semantica_agent.modules.jobs import usecases as jobs
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job, run_claimed_job, scan_and_recover_jobs
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter, resolve_project_git_repo
from semantica_agent.modules.semantics.models import ZoneCCommit, ZoneCCommitRun, ZoneCFile
from semantica_agent.modules.semantics.usecases import (
    CommitApprovedRevisionInput,
    commit_approved_revision,
)

ZONE = "/api/v1/knowledge/proj_air/zone-c"
ITEMS = "/api/v1/distillation/proj_air/items"


def reviewed(client, project, docs, operation="create"):
    from native_adp_helpers import commit_adp

    files = [dict(file_path=p, operation=operation, yaml_content=t) for p, t in docs.items()]
    return commit_adp(client, files, project=project)


@contextmanager
def _reviewed_air(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        _create_project(client, headers, project_id="proj_air", admin_user_id=uid)
        client.headers.update(headers)
        docs = _air_docs()
        reviewed(client, "proj_air", docs)
        yield client, settings, docs, _manual_repo(settings).repo_dir, uid, headers


@contextmanager
def _persisted_state(settings):
    engine = create_db_engine(settings.database_url)
    try:
        with create_session_factory(engine)() as session:
            yield session
    finally:
        engine.dispose()


def _proposal(client, title, evidence, documents):
    files = [
        dict(file_path=path, operation="update", yaml_content=source)
        for path, source in documents.items()
    ]
    response = client.post(
        "/api/v1/distillation/proj_air/proposals",
        json=dict(source="manual", title=title, files=files, evidence_refs=[evidence]),
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _approve(client, proposal, revision=1):
    result = client.post(
        f"{ITEMS}/{proposal['proposal_id']}/decide",
        json=dict(
            action="approve",
            expected_revision=revision,
            expected_manifest_sha256=proposal["manifest_sha256"],
            expected_evidence_sha256=proposal["evidence_sha256"],
        ),
    )
    assert result.status_code == 200, result.text
    return result.json()["data"]


def _commit(client, pid, revision=1, **fields):
    return client.post(f"{ZONE}/commits", json=dict(proposal_id=pid, revision=revision, **fields))


def _git_count(repo_dir: Path) -> int:
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-list", "--count", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(res.stdout.strip())


def test_atomic_multifile_git_commit_idempotency_and_approval_guards(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Verify real atomic Git commit, S11 outbox & reopen cancellation, RBAC, and replay."""
    with _reviewed_air(migrated_settings_factory) as setup:
        client, settings, base_docs, repo_dir, admin_uid, admin_h = setup
        viewer_h = _seed_user_headers(
            settings, user_id="usr_git_view", username="git-viewer", role_id="user"
        )
        _create_project(client, admin_h, project_id="proj_other", admin_user_id=admin_uid)

        assert _git_count(repo_dir) == 1

        # Propose coordinated update across ALL 3 layers (ontology + mapping + semantic)
        ont_v2 = base_docs["ontology/air.ontology.yaml"].replace(
            "两位大写字母或数字编码", "两位大写IATA航司代码"
        )
        map_v2 = base_docs["mappings/air.mapping.yaml"].replace(
            "filter_predicate: os_type = 'android'",
            "filter_predicate: os_type = 'android' AND net_amount IS NOT NULL",
        )
        sem_v2 = base_docs["semantic_models/air.semantic_model.yaml"].replace(
            "按票面销售扣减退票金额", "按实收票款扣减退票与税费"
        )

        prop = _proposal(
            client,
            "Coordinated 3-layer air update",
            "doc_air@v2#L1-L20",
            {ONTOLOGY: ont_v2, MAPPING: map_v2, MODEL: sem_v2},
        )
        pid = prop["proposal_id"]

        # 1. Admin CANNOT commit before S11 approval
        r_unapproved = _commit(client, pid)
        assert r_unapproved.status_code == 409
        assert r_unapproved.json()["code"] == "SEMANTIC_APPROVAL_REQUIRED"
        assert _git_count(repo_dir) == 1

        # Viewer RBAC rejected & cross-project access rejected
        assert (
            client.post(
                "/api/v1/knowledge/proj_air/zone-c/commits",
                headers=viewer_h,
                json={"proposal_id": pid, "revision": 1},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/knowledge/proj_other/zone-c/commits",
                headers=admin_h,
                json={"proposal_id": pid, "revision": 1},
            ).status_code
            == 409
        )

        # Approve rev 1 -> queues BackgroundJob + ZoneCCommitRun without writing Git
        approved_1 = _approve(client, prop)
        assert approved_1["commit_status"] == "queued"
        assert approved_1["commit_job_id"]
        assert _git_count(repo_dir) == 1

        # Reopen after approval -> cancels old commit job & supersedes run, blocking rev 1 commit
        r_reopen = client.post(
            f"/api/v1/distillation/proj_air/items/{pid}/reopen",
            headers=admin_h,
            json={"expected_revision": 1, "comment": "Need wording tweak before commit"},
        )
        assert r_reopen.status_code == 200, r_reopen.text
        reopened = r_reopen.json()["data"]
        assert reopened["current_revision"] == 2
        assert reopened["commit_status"] is None

        r_old_rev = _commit(client, pid)
        assert r_old_rev.status_code == 409
        assert r_old_rev.json()["code"] == "SEMANTIC_APPROVAL_REQUIRED"

        # Single-file PUT still forbidden on multi-file proposals
        r_put_blocked = client.put(
            "/api/v1/knowledge/proj_air/zone-c/files",
            headers=admin_h,
            json={
                "file_path": "ontology/air.ontology.yaml",
                "yaml_content": ont_v2,
                "commit_message": "try single put",
                "proposal_id": pid,
                "revision": 2,
            },
        )
        assert r_put_blocked.status_code == 409
        assert r_put_blocked.json()["code"] == "MULTIFILE_REVISION_REQUIRES_ATOMIC_COMMIT"

        # Re-approve rev 2 -> commit with tampered manifest rejected (409 MANIFEST_HASH_MISMATCH)
        _approve(client, reopened, revision=2)
        r_bad_manifest = _commit(client, pid, 2, expected_manifest_sha256="0" * 64)
        assert r_bad_manifest.status_code == 409
        assert r_bad_manifest.json()["code"] == "MANIFEST_HASH_MISMATCH"
        assert _git_count(repo_dir) == 1

        # 2. Execute atomic 3-file commit to Git + idempotent replay
        r_commit = _commit(
            client,
            pid,
            2,
            expected_manifest_sha256=reopened["manifest_sha256"],
            commit_message="feat: atomic 3-layer air update",
        )
        assert r_commit.status_code == 200, r_commit.text
        c_data = r_commit.json()["data"]
        assert c_data["status"] == "committed"
        assert c_data["idempotent_replay"] is False
        assert c_data["recovered_from_git"] is False
        assert len(c_data["commit_sha"]) == 40
        assert c_data["build_job_id"]
        assert _git_count(repo_dir) == 2

        # Inspect real Git HEAD commit on disk: all 3 files + exact trailers in ONE commit
        adapter = ZoneCGitAdapter(repo_dir)
        head = adapter.inspect_head_commit()
        assert head is not None
        assert head.commit_sha == c_data["commit_sha"]
        assert head.parent_sha == c_data["parent_commit_sha"]
        assert head.trailers["Semantica-Project"] == "proj_air"
        assert head.trailers["Semantica-Proposal"] == pid
        assert head.trailers["Semantica-Revision"] == "2"
        assert head.trailers["Semantica-Manifest-SHA256"] == reopened["manifest_sha256"]
        assert not head.has_non_zone_c_changes
        assert set(head.changed_files.keys()) == {
            "ontology/air.ontology.yaml",
            "mappings/air.mapping.yaml",
            "semantic_models/air.semantic_model.yaml",
        }

        # Idempotent replay preserves the commit and build job.
        r_replay = _commit(client, pid, 2)
        assert r_replay.status_code == 200
        replay_data = r_replay.json()["data"]
        assert replay_data["idempotent_replay"] is True
        assert replay_data["commit_sha"] == c_data["commit_sha"]
        assert replay_data["build_job_id"] == c_data["build_job_id"]
        assert _git_count(repo_dir) == 2

        # GET /zone-c/commits lists run + current_head
        r_list = client.get(
            f"/api/v1/knowledge/proj_air/zone-c/commits?proposal_id={pid}",
            headers=admin_h,
        )
        assert r_list.status_code == 200
        assert r_list.json()["data"]["current_head"] == c_data["commit_sha"]
        assert len(r_list.json()["data"]["items"]) == 2  # rev 1 superseded + rev 2 committed

        # Verify single deduplicated S07 build job and updated Project.git_head in DB
        with _persisted_state(settings) as session:
            proj = session.get(Project, "proj_air")
            assert proj is not None and proj.git_head == c_data["commit_sha"]
            s07_jobs = (
                session.query(BackgroundJob)
                .filter_by(
                    project_id="proj_air",
                    kind="s07_build",
                    dedupe_key=f"s07_build:proj_air:{c_data['commit_sha']}",
                )
                .all()
            )
            assert len(s07_jobs) == 1


def test_crash_recovery_reconcile_and_tamper_mismatch_rejection(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Crash after Git write-back reconciles DB safely once; forged trailers are rejected."""
    with _reviewed_air(migrated_settings_factory) as setup:
        client, settings, base_docs, repo_dir, _, admin_h = setup
        ont_v2 = base_docs["ontology/air.ontology.yaml"].replace(
            "两位大写字母或数字编码", "两位大写数字IATA编码"
        )
        prop = _proposal(
            client,
            "Crash Recovery Test",
            "doc_air@v2#L1-L5",
            {ONTOLOGY: ont_v2, MAPPING: base_docs[MAPPING]},
        )
        pid = prop["proposal_id"]
        _approve(client, prop)

        # Git advances while the database still contains the previously reviewed tree.
        _interrupt_commit(client, settings, dict(proposal_id=pid, revision=1))
        assert _git_count(repo_dir) == 2
        with _persisted_state(settings) as session:
            p_row = session.get(DistillationProposal, pid)
            assert p_row is not None and p_row.commit_status == "queued"
            assert (
                session.query(BackgroundJob)
                .filter_by(project_id="proj_air", kind="s07_build")
                .count()
                == 1
            )

        r_reconcile = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits/reconcile",
            headers=admin_h,
            json={"proposal_id": pid, "revision": 1},
        )
        assert r_reconcile.status_code == 200, r_reconcile.text
        rec_data = r_reconcile.json()["data"]
        assert rec_data["status"] == "committed"
        assert rec_data["recovered_from_git"] is True
        assert rec_data["build_job_id"]
        assert _git_count(repo_dir) == 2

        with _persisted_state(settings) as session:
            jobs = session.query(BackgroundJob).filter_by(project_id="proj_air", kind="s07_build")
            assert jobs.count() == 2
            proj = session.get(Project, "proj_air")
            assert proj is not None and proj.git_head == rec_data["commit_sha"]

        # Forged/tampered commit claiming next proposal revision with mismatched content is rejected
        ont_v3 = ont_v2.replace("两位大写数字IATA编码", "两位IATA编码v3")
        prop2 = _proposal(client, "Tamper Detection Test", "doc_air@v2#L1-L5", {ONTOLOGY: ont_v3})
        pid2 = prop2["proposal_id"]
        _approve(client, prop2)

        # Write a rogue commit directly to HEAD with matching trailers but altered file bytes
        adapter = ZoneCGitAdapter(repo_dir)
        adapter.commit_files_atomically(
            files=[("ontology/air.ontology.yaml", ont_v3 + "\n# tampered externally\n")],
            commit_message="forged commit",
            trailers={
                "Semantica-Project": "proj_air",
                "Semantica-Proposal": pid2,
                "Semantica-Revision": "1",
                "Semantica-Manifest-SHA256": prop2["manifest_sha256"],
                "Semantica-Evidence-SHA256": prop2["evidence_sha256"],
            },
        )
        r_mismatch = client.post(
            "/api/v1/knowledge/proj_air/zone-c/commits/reconcile",
            headers=admin_h,
            json={"proposal_id": pid2, "revision": 1},
        )
        assert r_mismatch.status_code == 409
        assert r_mismatch.json()["code"] == "COMMIT_RECONCILE_MISMATCH"


def test_concurrent_baseline_drift_conflict_preserves_draft_and_allows_rebase(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Two proposals on same baseline: first commits, second fails keeping manual edits."""
    with _reviewed_air(migrated_settings_factory) as setup:
        client, settings, base_docs, repo_dir, _, admin_h = setup

        # Proposal A and Proposal B start from the SAME HEAD
        ont_a = base_docs["ontology/air.ontology.yaml"].replace("出票承运人", "出票方航司")
        ont_b = base_docs["ontology/air.ontology.yaml"].replace("主飞承运人", "实际执飞航司")

        prop_a = _proposal(client, "User A Edit", "doc_a#1", {ONTOLOGY: ont_a})
        prop_b = _proposal(client, "User B Edit", "doc_b#1", {ONTOLOGY: ont_b})
        _approve(client, prop_a)
        _approve(client, prop_b)

        r_commit_a = _commit(client, prop_a["proposal_id"])
        assert r_commit_a.status_code == 200
        sha_a = r_commit_a.json()["data"]["commit_sha"]
        assert _git_count(repo_dir) == 2

        r_commit_b = _commit(client, prop_b["proposal_id"])
        assert r_commit_b.status_code == 409
        assert r_commit_b.json()["code"] == "BASE_COMMIT_STALE"
        assert _git_count(repo_dir) == 2

        # Confirm User B proposal reset to pending_review, conflict recorded, and YAML preserved
        b_after = client.get(
            f"/api/v1/distillation/proj_air/items/{prop_b['proposal_id']}",
            headers=admin_h,
        ).json()["data"]
        assert b_after["status"] == "pending_review"
        assert b_after["approved_revision"] is None
        assert b_after["commit_status"] == "conflict"
        assert b_after["commit_error_code"] == "BASE_COMMIT_STALE"
        assert "实际执飞航司" in b_after["files"][0]["yaml_content"]

        # Confirm conflict history & live file still holds User A's committed content
        with _persisted_state(settings) as session:
            zcf = (
                session.query(ZoneCFile)
                .filter_by(project_id="proj_air", file_path="ontology/air.ontology.yaml")
                .one()
            )
            assert zcf.commit_sha == sha_a
            assert "出票方航司" in zcf.yaml_content
            decs = (
                session.query(DistillationDecision)
                .filter_by(proposal_id=prop_b["proposal_id"])
                .all()
            )
            assert [d.action for d in decs] == ["approve", "commit_conflict"]
            run_b = (
                session.query(ZoneCCommitRun)
                .filter_by(proposal_id=prop_b["proposal_id"], revision=1)
                .one()
            )
            assert run_b.status == "conflict"

        # User B rebases onto new HEAD, saves rev 2, re-approves & commits cleanly
        merged_ont = ont_a.replace("主飞承运人", "实际执飞航司")
        r_b_patch = client.patch(
            f"/api/v1/distillation/proj_air/items/{prop_b['proposal_id']}/draft",
            headers=admin_h,
            json={
                "expected_revision": 1,
                "files": [
                    {
                        "file_path": "ontology/air.ontology.yaml",
                        "operation": "update",
                        "yaml_content": merged_ont,
                    }
                ],
                "summary_note": "Rebased onto User A commit",
            },
        )
        assert r_b_patch.status_code == 409 and r_b_patch.json()["code"] == "BASE_COMMIT_STALE"
        # Reopen on the latest ontology through an explicitly reviewed new proposal.
        result = reviewed(client, "proj_air", {"ontology/air.ontology.yaml": merged_ont}, "update")
        assert result["commit_sha"] != sha_a
        merged = client.get(
            "/api/v1/knowledge/proj_air/zone-c/files",
            params=dict(path="ontology/air.ontology.yaml"),
        ).json()["data"]["selected_file"]["yaml_content"]
        assert "出票方航司" in merged and "实际执飞航司" in merged
        assert _git_count(repo_dir) == 3


@pytest.fixture
def manual_revision(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> Iterator[tuple[TestClient, Settings, dict]]:
    settings, _ = migrated_settings_factory()
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        client.headers.update(headers)
        _create_project(client, headers, project_id="proj_air", admin_user_id=uid)
        path = "ontology/air.ontology.yaml"
        yaml_text = _air_docs()[path]
        reviewed(client, "proj_air", {path: yaml_text})
        draft = client.post(
            f"{ZONE}/drafts",
            json={
                "file_path": path,
                "operation": "update",
                "yaml_content": yaml_text.replace("出票承运人", "出票方航司"),
            },
        )
        assert draft.status_code == 201, draft.text
        yield client, settings, draft.json()["data"]


def _approve_manual(client: TestClient, draft: dict) -> dict:
    detail = client.get(f"{ITEMS}/{draft['proposal_id']}").json()["data"]
    _approve(client, detail, detail["current_revision"])
    return {
        "proposal_id": draft["proposal_id"],
        "revision": detail["current_revision"],
        "file_path": detail["files"][0]["file_path"],
        "yaml_content": detail["files"][0]["yaml_content"],
        "commit_message": "Approved manual revision",
    }


def _worker_target(manual_revision):
    client, settings, draft = manual_revision
    _approve_manual(client, draft)
    detail = client.get(f"{ITEMS}/{draft['proposal_id']}").json()["data"]
    return client.app.state.engine, settings, detail["commit_job_id"]


def test_delivery_tracks_own_commit_and_superseded_head(manual_revision):
    from test_native_adp import member

    client, settings, draft = manual_revision
    engine, _, jid = _worker_target(manual_revision)
    factory = create_session_factory(engine)
    other = _independent_draft(client)
    viewer = member((client, settings, factory, None), "review_only", "distill:manage", "proj_air")
    assert _delivery(client, draft)["waiting_reason"] == "dispatch_pending"
    for state, reason in [
        ("queued", "commit_queued"),
        ("running", "commit_queued"),
        ("needs_reconcile", "commit_reconcile_required"),
    ]:
        with factory.begin() as db:
            db.get(BackgroundJob, jid).state = state
            if state == "needs_reconcile":
                db.query(ZoneCCommitRun).filter_by(commit_job_id=jid).one().status = state
        assert _delivery(client, draft)["waiting_reason"] == reason
    assert "reconcile_commit" in _delivery(client, draft)["available_actions"]
    assert "reconcile_commit" not in _delivery(client, draft, headers=viewer)["available_actions"]
    blocked = _delivery(client, other)
    assert blocked["waiting_reason"] == "commit_reconcile_required"
    assert "reconcile_commit" not in blocked["available_actions"]
    with factory.begin() as db:
        db.get(BackgroundJob, jid).state = "queued"
        db.query(ZoneCCommitRun).filter_by(commit_job_id=jid).one().status = "queued"
    assert run_claimed_job(engine, jid, settings=settings) == "succeeded"
    assert "start_full_build" in _delivery(client, draft)["available_actions"]
    assert "start_full_build" not in _delivery(client, draft, headers=viewer)["available_actions"]
    payload = _approve_manual(client, other)
    assert client.put(f"{ZONE}/files", json=payload).status_code == 200
    assert _delivery(client, other)["waiting_reason"] == "initial_full_build_required"
    old = _delivery(client, draft)
    assert old["waiting_reason"] == "event_superseded" and "refresh" not in old["available_actions"]


def test_stale_commit_cannot_write_or_clear_successor(manual_revision):
    engine, settings, jid = _worker_target(manual_revision)
    repo = _manual_repo(settings)
    parent = repo.get_head_sha()
    first = claim_job(engine, jid, lease_seconds=0)
    second = claim_job(engine, jid)
    outcome = business.execute(engine, settings, first, None)
    assert repo.get_head_sha() == parent
    assert outcome.error_code == "COMMIT_LEASE_LOST"
    with create_session_factory(engine)() as db:
        assert db.get(BackgroundJob, jid).lease_token == second.lease_token


@pytest.mark.parametrize("status", [403, 409, 503])
def test_commit_terminal_failure(manual_revision, monkeypatch, status):
    engine, settings, jid = _worker_target(manual_revision)

    def reject(*args, **kwargs):
        raise AppError(status_code=status, code="COMMIT_REJECTED", message="blocked")

    monkeypatch.setattr(business, "commit_approved_revision", reject)
    for attempt in range(1, 4 if status == 503 else 2):
        assert run_claimed_job(engine, jid, settings=settings) == "failed"
        with create_session_factory(engine)() as db:
            run = db.query(ZoneCCommitRun).filter_by(commit_job_id=jid).one()
            job = db.get(BackgroundJob, jid)
            proposal = db.get(DistillationProposal, run.proposal_id)
            assert proposal.commit_status == run.status
            assert proposal.commit_error_code == run.error_code
            if status == 503 and attempt < 3:
                assert (run.status, job.state) == ("queued", "pending_dispatch")
            else:
                assert run.status == job.state == "failed"
                assert run.error_code == job.error_code == "COMMIT_REJECTED"
    client, _, draft = manual_revision
    assert _delivery(client, draft)["waiting_reason"] == "commit_failed"


def _delivery(client, draft, **kwargs):
    response = client.get(f"{ITEMS}/{draft['proposal_id']}", **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["data"]["delivery"]


def _ledger(engine):
    with engine.connect() as db:
        return {
            model.__tablename__: db.execute(
                select(model.__table__).order_by(*model.__table__.primary_key)
            ).all()
            for model in (
                DistillationProposal,
                DistillationDecision,
                ZoneCCommitRun,
                BackgroundJob,
                Project,
                ZoneCCommit,
                ZoneCFile,
                AuthAuditLog,
            )
        }


def _advance_head(settings):
    return _manual_repo(settings).commit_files_atomically(
        files=[("ontology/air.ontology.yaml", "# drift\n" + _air_docs()[ONTOLOGY])],
        commit_message="Independent change",
        trailers={},
    )[0]


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("path", ["success", "conflict", "failure", "unknown"])
def test_commit_final_deadline_rolls_back_entire_ledger(manual_revision, monkeypatch, path, offset):
    engine, settings, jid = _worker_target(manual_revision)
    client, _, draft = manual_revision
    if path == "conflict":
        _advance_head(settings)
    if path in ("failure", "unknown"):

        def reject(*args, **kwargs):
            if path == "unknown":
                raise RuntimeError("interrupted")
            raise AppError.forbidden("DENIED", "blocked")

        monkeypatch.setattr(business, "commit_approved_revision", reject)

    # Move the clock after the terminal UPDATE, while the transaction still owns the row.
    start = datetime.now(UTC)
    deadline = start + timedelta(seconds=30)
    clock = start
    snapshots = []
    original_claim = jobs.claim_job

    def capture(*args, **kwargs):
        claim = original_claim(*args, **kwargs)
        snapshots.append(_ledger(engine))
        return claim

    def advance(conn, cursor, statement, params, context, many):
        nonlocal clock
        if snapshots and statement.startswith("UPDATE background_jobs SET"):
            clock = deadline + timedelta(microseconds=offset)

    monkeypatch.setattr(jobs, "claim_job", capture)
    monkeypatch.setattr(
        jobs, "_utc_now", lambda now=None: now.replace(tzinfo=UTC) if now else clock
    )
    event.listen(engine, "after_cursor_execute", advance)
    try:
        result = run_claimed_job(engine, jid, settings=settings, now_fn=lambda: clock)
    finally:
        event.remove(engine, "after_cursor_execute", advance)
    assert clock == deadline + timedelta(microseconds=offset)
    if offset >= 0:
        assert result == "stale_lease_rejected"
        assert _ledger(engine) == snapshots[0]
        return
    expected = {
        "success": ("succeeded", "committed"),
        "conflict": ("failed", "conflict"),
        "failure": ("failed", "failed"),
        "unknown": ("needs_reconcile", "needs_reconcile"),
    }
    state, status = expected[path]
    assert result == state
    with create_session_factory(engine)() as db:
        job = db.get(BackgroundJob, jid)
        proposal = db.get(DistillationProposal, draft["proposal_id"])
        run = db.query(ZoneCCommitRun).filter_by(commit_job_id=jid).one()
        assert job.state == state and proposal.commit_status == run.status == status
        assert job.error_code == proposal.commit_error_code == run.error_code
        if path == "conflict":
            assert job.error_code == "BASE_COMMIT_STALE" and proposal.status == "pending_review"
            assert not proposal.approved_revision and not run.build_job_id
        if path == "success":
            assert db.get(BackgroundJob, run.build_job_id).kind == "s07_build"
            assert _manual_repo(settings).get_head_sha() == run.commit_sha


@pytest.mark.parametrize("failed_at", ["commit-tree", "update-ref"])
@pytest.mark.parametrize("error", [True, False])
def test_heartbeat_failure_stops_live_commit(manual_revision, monkeypatch, failed_at, error):
    from sqlalchemy.exc import SQLAlchemyError

    engine, settings, jid = _worker_target(manual_revision)
    repo = _manual_repo(settings)
    parent = repo.get_head_sha()
    clock = datetime.now(UTC)
    reached = threading.Event()
    finished = threading.Event()
    heartbeat = []
    observed = []
    original = ZoneCGitAdapter._run_git
    execute = business.execute

    def fail_renew(*args, **kwargs):
        if not reached.is_set():
            return True
        heartbeat.append(threading.current_thread())
        finished.set()
        if error:
            raise SQLAlchemyError("renewal unavailable")
        return False

    def intercept(self, args, **kwargs):
        result = original(self, args, **kwargs)
        if args[0] == failed_at:
            reached.set()
            assert finished.wait(5)
            heartbeat[0].join(timeout=5)
        return result

    def record(*args, **kwargs):
        outcome = execute(*args, **kwargs)
        observed.append(outcome.error_code)
        return outcome

    monkeypatch.setattr(jobs, "renew_job_lease", fail_renew)
    monkeypatch.setattr(jobs, "_utc_now", lambda now=None: now or clock)
    monkeypatch.setattr(business, "execute", record)
    monkeypatch.setattr(ZoneCGitAdapter, "_run_git", intercept)
    result = run_claimed_job(engine, jid, settings=settings, lease_seconds=3, now_fn=lambda: clock)
    assert heartbeat and not heartbeat[0].is_alive()
    assert observed == ["COMMIT_LEASE_LOST"] and result == "stale_lease_rejected"
    assert (repo.get_head_sha() == parent) == (failed_at == "commit-tree")
    with create_session_factory(engine)() as db:
        job = db.get(BackgroundJob, jid)
        assert job.state == "running" and job.lease_until.replace(tzinfo=UTC) > clock
        assert db.get(Project, "proj_air").git_head == parent
        run = db.query(ZoneCCommitRun).filter_by(commit_job_id=jid).one()
        assert run.status == "queued" and not run.build_job_id


@pytest.mark.parametrize("broken", [None, "broken_ref", "read_error"])
def test_first_commit_retries_only_verified_unborn_head(
    migrated_settings_factory, monkeypatch, broken
):
    settings, _ = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        client.headers.update(headers)
        _create_project(client, headers, project_id="proj_air", admin_user_id=uid)
        draft = _independent_draft(client)
        engine, _, jid = _worker_target((client, settings, draft))
        repo = _manual_repo(settings)
        clock = datetime.now(UTC)
        original = ZoneCGitAdapter._run_git

        def expire(self, args, **kwargs):
            nonlocal clock
            result = original(self, args, **kwargs)
            if args[0] == "commit-tree":
                clock += timedelta(seconds=30)
            return result

        monkeypatch.setattr(jobs, "_utc_now", lambda now=None: now or clock)
        with monkeypatch.context() as patch:
            patch.setattr(ZoneCGitAdapter, "_run_git", expire)
            assert (
                run_claimed_job(engine, jid, settings=settings, now_fn=lambda: clock)
                == "stale_lease_rejected"
            )
        assert (repo.repo_dir / ".git").is_dir() and repo.get_head_sha() is None
        if broken == "read_error":

            def unreadable(self, args, **kwargs):
                if args[0] == "show-ref":
                    raise OSError("cannot read refs")
                return original(self, args, **kwargs)

            monkeypatch.setattr(ZoneCGitAdapter, "_run_git", unreadable)
        elif broken == "broken_ref":
            branch = repo._run_git(["symbolic-ref", "HEAD"]).stdout.strip()
            (repo.repo_dir / ".git" / branch).write_text("broken ref\n")
        result = run_claimed_job(engine, jid, settings=settings, now_fn=lambda: clock)
        with create_session_factory(engine)() as db:
            job = db.get(BackgroundJob, jid)
            assert job.attempt == 2
            if broken:
                assert job.state == result == "needs_reconcile"
                assert job.error_code == "COMMIT_HEAD_UNKNOWN" and not repo.get_head_sha()
            else:
                assert job.state == result == "succeeded"
                assert db.get(Project, "proj_air").git_head == repo.get_head_sha()
                assert _git_count(repo.repo_dir) == 1


def test_lease_lost_during_commit_tree_prevents_update_ref(manual_revision, monkeypatch):
    engine, settings, jid = _worker_target(manual_revision)
    repo = _manual_repo(settings)
    parent = repo.get_head_sha()
    original = ZoneCGitAdapter._run_git
    clock = datetime.now(UTC)
    commands = []

    def advance(self, args, **kwargs):
        nonlocal clock
        commands.append(args[0])
        result = original(self, args, **kwargs)
        if args[0] == "commit-tree":
            clock += timedelta(seconds=30)
        return result

    monkeypatch.setattr(ZoneCGitAdapter, "_run_git", advance)
    monkeypatch.setattr(
        jobs, "_utc_now", lambda now=None: now.replace(tzinfo=UTC) if now else clock
    )
    assert (
        run_claimed_job(engine, jid, settings=settings, now_fn=lambda: clock)
        == "stale_lease_rejected"
    )
    assert "commit-tree" in commands and "update-ref" not in commands
    assert repo.get_head_sha() == parent


def test_last_lease_lost_after_git_requires_reconciliation(manual_revision, monkeypatch):

    engine, settings, jid = _worker_target(manual_revision)
    factory = create_session_factory(engine)
    with factory.begin() as db:
        db.get(BackgroundJob, jid).max_attempts = 1
    clock = datetime.now(UTC)
    original = ZoneCGitAdapter.commit_files_atomically

    def interrupt(self, **kwargs):
        nonlocal clock
        result = original(self, **kwargs)
        clock += timedelta(minutes=2)
        return result

    monkeypatch.setattr(ZoneCGitAdapter, "commit_files_atomically", interrupt)
    monkeypatch.setattr(jobs, "_utc_now", lambda now=None: now or clock)
    assert (
        run_claimed_job(engine, jid, settings=settings, now_fn=lambda: clock)
        == "stale_lease_rejected"
    )
    summary = scan_and_recover_jobs(engine, lambda _: False, settings=settings, now=clock)
    assert summary.reconcile_job_ids == [jid]
    with factory() as db:
        assert db.get(Project, "proj_air").git_head != _manual_repo(settings).get_head_sha()
        assert db.get(BackgroundJob, jid).state == "needs_reconcile"
        run = db.query(ZoneCCommitRun).filter_by(commit_job_id=jid).one()
        assert run.status == "needs_reconcile" and not run.build_job_id
    client, _, draft = manual_revision
    detail = client.get(f"{ITEMS}/{draft['proposal_id']}").json()["data"]
    assert detail["delivery"]["waiting_reason"] == "commit_reconcile_required"


@pytest.mark.parametrize("interruption", ["head_unavailable", "after_ref_update"])
def test_uncertain_git_result_needs_reconciliation(manual_revision, monkeypatch, interruption):
    engine, settings, jid = _worker_target(manual_revision)
    repo = _manual_repo(settings)
    parent = repo.get_head_sha()
    original = ZoneCGitAdapter.commit_files_atomically

    def interrupted(self, **kwargs):
        original(self, **kwargs)
        raise AppError.unavailable("GIT_IO_ERROR", "interrupted")

    with monkeypatch.context() as patch:
        if interruption == "head_unavailable":
            patch.setattr(ZoneCGitAdapter, "get_head_sha", lambda self: None)
        else:
            patch.setattr(ZoneCGitAdapter, "commit_files_atomically", interrupted)
        assert run_claimed_job(engine, jid, settings=settings) == "needs_reconcile"
    with create_session_factory(engine)() as db:
        run = db.query(ZoneCCommitRun).filter_by(commit_job_id=jid).one()
        assert run.status == db.get(BackgroundJob, jid).state == "needs_reconcile"
        assert db.get(Project, "proj_air").git_head == parent
        assert (repo.get_head_sha() == parent) == (interruption == "head_unavailable")
    if interruption == "after_ref_update":
        client, _, draft = manual_revision
        sha = repo.get_head_sha()
        result = client.post(
            f"{ZONE}/commits/reconcile", json=dict(proposal_id=draft["proposal_id"], revision=1)
        )
        assert result.status_code == 200 and repo.get_head_sha() == sha
        with create_session_factory(engine)() as db:
            assert db.get(BackgroundJob, jid).state == "succeeded"
            assert db.get(Project, "proj_air").git_head == sha


def _manual_repo(settings: Settings) -> ZoneCGitAdapter:
    return ZoneCGitAdapter(
        resolve_project_git_repo(
            "proj_air",
            zone_c_git_root=settings.resolved_zone_c_git_root,
            database_url=settings.database_url,
        )
    )


@pytest.mark.parametrize("advances, same_path", [(1, False), (2, True), (4, False), (5, True)])
def test_manual_put_rejects_stale_git_head(manual_revision, advances, same_path):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    repo = _manual_repo(settings)
    original = _air_docs()["ontology/air.ontology.yaml"]
    for i in range(advances):
        path = payload["file_path"] if same_path else f"ontology/other{i}.ontology.yaml"
        sha, _ = repo.commit_files_atomically(
            files=[(path, original if not i and not same_path else f"# rev {i}\n" + original)],
            commit_message=f"Another revision {i}",
            trailers={},
        )
    expected = repo.read_tree(sha)
    res = client.put(f"{ZONE}/files", json=payload)
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "BASE_COMMIT_STALE"
    assert repo.get_head_sha() == sha
    assert repo.read_tree(sha) == expected
    assert (
        client.get(f"{ITEMS}/{draft['proposal_id']}").json()["data"]["status"] == "pending_review"
    )


def test_revision_inputs_reject_values_that_coerce_to_an_approved_integer(manual_revision):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    repo = _manual_repo(settings)
    head = repo.get_head_sha()
    assert payload["revision"] == 1
    for call, path in (
        (client.put, "files"),
        (client.post, "commits"),
        (client.post, "commits/reconcile"),
    ):
        for bad in (True, 1.0, "1", "01", "1.0"):
            result = call(f"{ZONE}/{path}", json=dict(payload, revision=bad))
            assert result.status_code == 422, (path, bad, result.text)
            assert repo.get_head_sha() == head
    client.put(f"{ZONE}/files", json=payload).raise_for_status()
    assert repo.get_head_sha() != head


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_revision_replay_order_never_changes_the_first_approved_commit(manual_revision, order):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    target = {"proposal_id": draft["proposal_id"], "revision": 1}
    for name in ("未审改写", "新版出票方", "第三方"):
        changed = payload["yaml_content"].replace("出票方航司", name)
        assert changed != payload["yaml_content"]
        response = client.put(f"{ZONE}/files", json=dict(payload, yaml_content=changed))
        assert response.status_code == 409
    _interrupt_commit(client, settings, target)
    repo = _manual_repo(settings)
    sha = repo.get_head_sha()
    calls = [
        lambda: client.put(f"{ZONE}/files", json=payload),
        lambda: client.post(f"{ZONE}/commits", json=target),
        lambda: client.post(f"{ZONE}/commits/reconcile", json=target),
    ]
    # Keep the original 18-call trace while also recovering from all six fresh interruptions.
    sequence = (
        [i for replay in permutations(range(3)) for i in replay]
        if order == (0, 1, 2)
        else [*order, order[0]]
    )
    for index in sequence:
        response = calls[index]()
        assert response.is_success, response.text
        assert response.json()["data"]["commit_sha"] == sha
    assert _git_count(repo.repo_dir) == 2
    assert repo.read_tree(sha)[draft["file_path"]] == payload["yaml_content"]


def test_fixed_git_tree_and_changes_match_an_independent_file_map(tmp_path):
    repo = ZoneCGitAdapter(tmp_path)
    paths = [f"knowledge/air/item_{i}.md" for i in range(6)]
    values = ("", "正文\n", "𠀀\r\n", "正文\n", "a\x00b", "a\nblob 10\n")
    expected = {}
    parent = None
    for step in range(5):
        updates = {p: values[(i + step) % len(values)] for i, p in enumerate(paths)}
        if step:
            updates[paths[step]] = None
        sha, prior = repo.commit_files_atomically(
            files=list(reversed(updates.items())),
            expected_head=parent or "empty_tree",
            commit_message="版本变更",
            trailers={"Semantica-Revision": str(step)},
        )
        assert prior == parent
        if parent:
            assert repo.read_tree(parent) == expected
            with pytest.raises(AppError, match="Git 基准已变化"):
                repo.commit_files_atomically(
                    files=list(updates.items()),
                    expected_head=parent,
                    commit_message="迟到的提交",
                    trailers={},
                )
        snapshot = repo.inspect_head_commit()
        assert snapshot.parent_sha == parent and snapshot.commit_sha == sha
        assert snapshot.trailers == {"Semantica-Revision": str(step)}
        assert snapshot.changed_files == {
            p: sha256((v or "").encode()).hexdigest()
            for p, v in updates.items()
            if expected.get(p) != v
        }
        expected = {p: v for p, v in updates.items() if v is not None}
        assert repo.read_tree(sha) == expected
        parent = sha


@pytest.mark.parametrize("index", [0, 1, 2])
def test_missing_blob_never_becomes_an_empty_asset_or_a_deletion(tmp_path, index):
    repo = ZoneCGitAdapter(tmp_path)
    files = [(f"knowledge/air/k{i}.md", f"# 标题 {i}\n\n正文。\n") for i in range(3)]
    sha, _ = repo.commit_files_atomically(files=files, commit_message="原始提交", trailers={})
    missing = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", f"{sha}:c_zone/{files[index][0]}"],
        text=True,
    ).strip()
    (tmp_path / ".git" / "objects" / missing[:2] / missing[2:]).unlink()
    for read in (lambda: repo.read_tree(sha), repo.inspect_head_commit):
        with pytest.raises(AppError) as exc:
            read()
        assert exc.value.code == "GIT_COMMIT_FAILED"


def test_bulk_commit_read_and_audit_do_not_launch_a_process_per_asset(tmp_path, monkeypatch):
    repo = ZoneCGitAdapter(tmp_path)
    files = [(f"knowledge/air/item_{i}.md", f"订单 {i}\n") for i in range(20)]
    run = subprocess.run
    calls = []

    def record(argv, **kwargs):
        calls.append(argv[0])
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", record)
    sha, _ = repo.commit_files_atomically(files=files, commit_message="批量提交", trailers={})
    assert len(calls) < len(files)
    calls.clear()
    assert repo.read_tree(sha) == dict(files)
    assert set(repo.inspect_head_commit().changed_files) == dict(files).keys()
    assert len(calls) < len(files)


@pytest.mark.parametrize("name", ["new", "travel", "agency_v2"])
def test_manual_path_change_tracks_approved_file(manual_revision, name):
    client, settings, draft = manual_revision
    path = f"ontology/{name}.ontology.yaml"
    patch = client.patch(
        f"{ITEMS}/{draft['proposal_id']}/draft",
        json={
            "expected_revision": 1,
            "files": [
                {
                    "file_path": path,
                    "operation": "create",
                    "yaml_content": draft["yaml_content"]
                    .replace("name: air\n", f"name: {name}\n")
                    .replace("ref: concept:", f"ref: concept:{name}_"),
                }
            ],
        },
    )
    assert patch.status_code == 200, patch.text
    payload = _approve_manual(client, draft)
    linked = client.get(f"{ZONE}/files").json()["data"]["drafts"][0]
    assert (linked["file_path"], linked["operation"], linked["base_commit"]) == (
        path,
        "create",
        None,
    )
    wrong = client.put(f"{ZONE}/files", json={**payload, "file_path": draft["file_path"]})
    assert wrong.status_code == 409
    correct = client.put(f"{ZONE}/files", json=payload)
    assert correct.status_code == 200, correct.text
    replay = client.post(
        f"{ZONE}/commits", json={"proposal_id": draft["proposal_id"], "revision": 2}
    )
    assert replay.json()["data"]["commit_sha"] == correct.json()["data"]["commit_sha"]
    assert _git_count(_manual_repo(settings).repo_dir) == 2


@pytest.mark.parametrize("count", [1, 3, 8])
def test_manual_interrupted_staging_excluded_from_next_revision(manual_revision, count):
    client, settings, draft = manual_revision
    repo = _manual_repo(settings)
    orphans = [f"c_zone/ontology/unrelated_{i}.ontology.yaml" for i in range(count)]
    for orphan in orphans:
        (repo.repo_dir / orphan).write_text(draft["yaml_content"])
    git = ["git", "-C", str(repo.repo_dir)]
    subprocess.run([*git, "add", "--", *orphans], check=True)
    result = client.put(f"{ZONE}/files", json=_approve_manual(client, draft))
    assert result.status_code == 200, result.text
    assert repo.inspect_head_commit().changed_files == {draft["file_path"]: draft["content_sha256"]}
    staged = subprocess.check_output([*git, "diff", "--cached", "--name-only"], text=True)
    assert set(staged.splitlines()) == set(orphans)


def _interrupt_commit(client: TestClient, settings: Settings, target: dict) -> None:
    engine = create_db_engine(settings.database_url)
    try:
        actor = resolve_authenticated_session(
            engine, settings, client.headers["Authorization"].split()[1]
        )

        def interrupt(_sha: str) -> None:
            raise RuntimeError("interrupted")

        with pytest.raises(RuntimeError, match="interrupted"):
            commit_approved_revision(
                engine,
                "proj_air",
                CommitApprovedRevisionInput(**target),
                actor=actor,
                request_id="manual",
                zone_c_git_root=settings.resolved_zone_c_git_root,
                after_git_commit_hook=interrupt,
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("when", ("parent", "candidate"))
def test_recovery_rechecks_head_after_reading_frozen_trees(manual_revision, monkeypatch, when):
    client, settings, draft = manual_revision
    repo = _manual_repo(settings)
    parent = repo.get_head_sha()
    _approve_manual(client, draft)
    target = dict(proposal_id=draft["proposal_id"], revision=1)
    _interrupt_commit(client, settings, target)
    candidate = repo.get_head_sha()
    engine = client.app.state.engine
    with create_session_factory(engine)() as db:
        jid = db.get(DistillationProposal, draft["proposal_id"]).commit_job_id
    if when == "candidate":
        assert claim_job(engine, jid)
    read_tree = ZoneCGitAdapter.read_tree
    advanced = []

    def read_then_advance(self, sha):
        tree = read_tree(self, sha)
        if not advanced and sha == (parent if when == "parent" else candidate):
            self._run_git(["commit", "--allow-empty", "-m", "Another local commit"])
            advanced.append(self.get_head_sha())
        return tree

    monkeypatch.setattr(ZoneCGitAdapter, "read_tree", read_then_advance)
    result = client.post(f"{ZONE}/commits/reconcile", json=target)
    assert advanced == [repo.get_head_sha()] and advanced[0] != candidate
    assert result.status_code == 409, result.text
    assert result.json()["code"] == "COMMIT_RECONCILE_MISMATCH"
    with create_session_factory(client.app.state.engine)() as db:
        assert db.get(Project, "proj_air").git_head == parent
        run = db.query(ZoneCCommitRun).filter_by(**target).one()
        assert run.status == "needs_reconcile" and run.build_job_id is None
        proposal = db.get(DistillationProposal, draft["proposal_id"])
        job = db.get(BackgroundJob, jid)
        assert job.state == proposal.commit_status == run.status
        assert (
            job.error_code
            == proposal.commit_error_code
            == run.error_code
            == "COMMIT_RECONCILE_MISMATCH"
        )
        assert job.lease_token is None and job.lease_until is None
        assert not business.ready(engine, job, settings)
    delivery = _delivery(client, draft)
    assert delivery["waiting_reason"] == "commit_reconcile_required"
    assert "reconcile_commit" in delivery["available_actions"]
    sent = []
    scan_and_recover_jobs(
        engine, sent.append, settings=settings, now=datetime.now(UTC) + timedelta(hours=1)
    )
    assert jid not in sent
    assert run_claimed_job(engine, jid, settings=settings) == "not_claimed"


def test_manual_put_recovers_git_commit_once(manual_revision):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    target = {"proposal_id": draft["proposal_id"], "revision": 1}
    _interrupt_commit(client, settings, target)
    repo = _manual_repo(settings)
    head = repo.get_head_sha()
    res = client.put(f"{ZONE}/files", json=payload)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["commit_sha"] == head
    assert client.post(f"{ZONE}/commits", json=target).json()["data"]["recovered_from_git"]
    assert repo.get_head_sha() == head


@pytest.mark.parametrize("mode", ["approve", "commit", "reconcile"])
def test_manual_frozen_content_drift_rejected(manual_revision, mode):
    client, settings, draft = manual_revision
    target = {"proposal_id": draft["proposal_id"], "revision": 1}
    url = f"{ITEMS}/{draft['proposal_id']}"
    detail = client.get(url).json()["data"]
    if mode != "approve":
        _approve_manual(client, draft)
    if mode == "reconcile":
        _interrupt_commit(client, settings, target)
    repo = _manual_repo(settings)
    head = repo.get_head_sha()
    engine = create_db_engine(settings.database_url)
    try:
        with create_session_factory(engine)() as session:
            revision = session.query(DistillationRevision).filter_by(**target).one()
            files = json.loads(revision.files_json)
            files[0]["yaml_content"] = draft["yaml_content"].replace("出票方航司", "未审内容")
            revision.files_json = json.dumps(files)
            session.commit()
        if mode == "approve":
            res = client.post(
                f"{url}/decide",
                json={
                    "action": "approve",
                    "expected_revision": 1,
                    "expected_manifest_sha256": detail["manifest_sha256"],
                    "expected_evidence_sha256": detail["evidence_sha256"],
                },
            )
        else:
            suffix = "/reconcile" if mode == "reconcile" else ""
            res = client.post(f"{ZONE}/commits{suffix}", json=target)
        assert res.status_code == 409, res.text
        assert res.json()["code"] == "MANIFEST_HASH_MISMATCH"
        with create_session_factory(engine)() as session:
            assert session.query(BackgroundJob).filter_by(kind="s07_build").count() == 1
            if mode == "approve":
                assert session.query(BackgroundJob).filter_by(kind="zone_c_commit").count() == 1
            assert "未审内容" not in session.query(ZoneCFile).one().yaml_content
        assert repo.get_head_sha() == head
    finally:
        engine.dispose()


@pytest.mark.parametrize("writers", [2, 3, 5])
def test_manual_concurrent_patch_returns_conflict(manual_revision, monkeypatch, writers):
    client, _, draft = manual_revision
    barrier = threading.Barrier(writers, timeout=10)
    # Validation runs under the project lock. Compete before acquiring it.
    lock = review.lock_revision_actor

    def simultaneous_lock(*args, **kwargs):
        barrier.wait()
        return lock(*args, **kwargs)

    monkeypatch.setattr(review, "lock_revision_actor", simultaneous_lock)
    url = f"{ITEMS}/{draft['proposal_id']}"

    def edit(note):
        return client.patch(
            f"{url}/draft", json={"expected_revision": 1, "decision_rationale": note}
        )

    with ThreadPoolExecutor(max_workers=writers) as pool:
        responses = list(pool.map(edit, [f"edit-{i}" for i in range(writers)]))
    assert sorted(r.status_code for r in responses) == [200] + [409] * (writers - 1)
    assert all(r.json()["code"] == "REVISION_CONFLICT" for r in responses if not r.is_success)
    assert client.get(url).json()["data"]["current_revision"] == 2


def _shop_change(client, extra=""):
    return client.post(
        f"{ZONE}/drafts",
        json={
            "file_path": "ontology/shop.ontology.yaml",
            "operation": "create",
            "yaml_content": """version: 0.3.0.dev0
name: shop
ontology:
- concept: Region
  type: ValueType
  description: 门店区域
  extends: [String]
  annotations:
    semantica: {schema_version: 1, ref: 'concept:shop__region', display_name: 门店区域}
"""
            + extra,
        },
    )


def _independent_draft(client):
    response = _shop_change(client)
    assert response.status_code == 201, response.text
    return response.json()["data"]


@pytest.mark.parametrize("mode", ["approve", "commit", "recover"])
def test_independent_approval_keeps_reviewed_base_and_actual_parent(manual_revision, mode):
    client, settings, draft = manual_revision
    repo = _manual_repo(settings)
    before = repo.get_head_sha()
    other = _approve_manual(client, _independent_draft(client))
    if mode != "approve":
        payload = _approve_manual(client, draft)
    result = client.put(f"{ZONE}/files", json=other)
    assert result.status_code == 200, result.text
    parent = repo.get_head_sha()
    assert parent != before
    if mode == "approve":
        payload = _approve_manual(client, draft)
    target = {"proposal_id": draft["proposal_id"], "revision": 1}
    if mode == "recover":
        _interrupt_commit(client, settings, target)
    result = client.put(f"{ZONE}/files", json=payload)
    assert result.status_code == 200, result.text
    run = client.post(f"{ZONE}/commits", json=target).json()["data"]
    assert run["base_c_commit"] == before and run["parent_commit_sha"] == parent
    assert repo.inspect_head_commit().parent_sha == parent
    assert run["recovered_from_git"] == (mode == "recover")
    assert _git_count(repo.repo_dir) == 3


@pytest.mark.parametrize("direction", ["source", "consumer"])
def test_other_path_does_not_hide_a_dependency_change(manual_revision, direction):
    client, settings, draft = manual_revision
    related = _shop_change(
        client,
        """annotations:
  semantica:
    schema_version: 1
    rules:
    - ref: rule:shop__issuer
      display_name: 票务归属
      scope: 门店
      description: 按出票方航司归属
      concept_refs: ['concept:air__plating_carrier']
""",
    )
    assert related.status_code == 201, related.text
    air = _approve_manual(client, draft)
    shop = _approve_manual(client, related.json()["data"])
    first, second = (air, shop) if direction == "source" else (shop, air)
    assert client.put(f"{ZONE}/files", json=first).status_code == 200
    rejected = client.put(f"{ZONE}/files", json=second)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "BASE_COMMIT_STALE"
    assert _git_count(_manual_repo(settings).repo_dir) == 2


def test_frozen_evidence_must_match_the_approved_digest(manual_revision):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    with create_session_factory(client.app.state.engine)() as db:
        rev = db.query(DistillationRevision).filter_by(proposal_id=draft["proposal_id"]).one()
        rev.decision_rationale = "审批后修改"
        db.commit()
    rejected = client.put(f"{ZONE}/files", json=payload)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "EVIDENCE_HASH_MISMATCH"
    assert _git_count(_manual_repo(settings).repo_dir) == 1


@pytest.mark.parametrize(
    "stage",
    [
        "parent",
        "update-ref",
        "after-ref",
        "signal-after-ref",
        "positive-exit-after-advance",
        "lock-contention",
        "head-read-oserror",
    ],
)
def test_worker_git_drift_before_and_after_ref(manual_revision, monkeypatch, stage):
    engine, settings, jid = _worker_target(manual_revision)
    repo = _manual_repo(settings)
    parent = repo.get_head_sha()
    original = ZoneCGitAdapter._run_git
    original_get_head = ZoneCGitAdapter.get_head_sha
    raced = []
    fail_next_head_read = False

    def advance(self, args, **kwargs):
        nonlocal fail_next_head_read
        if args[0] == "update-ref" and stage in ("update-ref", "head-read-oserror"):
            original(self, ["commit", "--allow-empty", "-m", "Concurrent edit"])
            raced.append(repo.get_head_sha())
            if stage == "head-read-oserror":
                fail_next_head_read = True
        if args[0] == "update-ref" and stage == "lock-contention":
            return subprocess.CompletedProcess(args, 128, "", "cannot lock ref")
        result = original(self, args, **kwargs)
        if args[0] == "update-ref" and stage == "after-ref":
            raise AppError.conflict("BASE_COMMIT_STALE", "outcome uncertain")
        if args[0] == "update-ref" and stage == "signal-after-ref":
            return subprocess.CompletedProcess(args, -9, "", "")
        if args[0] == "update-ref" and stage == "positive-exit-after-advance":
            # Simulates ref switching A->B, another commit advancing HEAD to C,
            # and update-ref exiting with a generic positive code (non-CAS).
            original(self, ["commit", "--allow-empty", "-m", "Follow-up commit C"])
            return subprocess.CompletedProcess(args, 128, "", "")
        return result

    def get_head(self):
        nonlocal fail_next_head_read
        if fail_next_head_read:
            fail_next_head_read = False
            raise OSError("disk read failure")
        return original_get_head(self)

    original_commit = ZoneCGitAdapter.commit_files_atomically

    def commit(self, **kwargs):
        if stage == "parent":
            original(self, ["commit", "--allow-empty", "-m", "Concurrent edit"])
            raced.append(repo.get_head_sha())
        return original_commit(self, **kwargs)

    monkeypatch.setattr(ZoneCGitAdapter, "_run_git", advance)
    monkeypatch.setattr(ZoneCGitAdapter, "get_head_sha", get_head)
    monkeypatch.setattr(ZoneCGitAdapter, "commit_files_atomically", commit)
    result = run_claimed_job(engine, jid, settings=settings)
    with create_session_factory(engine)() as db:
        job = db.get(BackgroundJob, jid)
        run = db.query(ZoneCCommitRun).filter_by(commit_job_id=jid).one()
        proposal = db.get(DistillationProposal, run.proposal_id)
        assert db.get(Project, "proj_air").git_head == parent and not run.build_job_id
        assert job.lease_token is None and job.lease_until is None
        if stage in (
            "after-ref",
            "signal-after-ref",
            "positive-exit-after-advance",
            "lock-contention",
            "head-read-oserror",
        ):
            if stage != "lock-contention":
                assert repo.get_head_sha() != parent
            else:
                assert repo.get_head_sha() == parent
            expected_code = (
                "COMMIT_HEAD_UNKNOWN"
                if stage == "head-read-oserror"
                else "COMMIT_OUTCOME_UNKNOWN"
            )
            assert result == job.state == run.status == proposal.commit_status == "needs_reconcile"
            assert (
                job.error_code
                == run.error_code
                == proposal.commit_error_code
                == expected_code
            )
            assert proposal.status == "approved"
        else:
            assert raced == [repo.get_head_sha()]
            assert result == job.state == "failed"
            assert run.status == proposal.commit_status == "conflict"
            assert proposal.status == "pending_review" and proposal.approved_revision is None
            assert (
                job.error_code
                == run.error_code
                == proposal.commit_error_code
                == "BASE_COMMIT_STALE"
            )
            assert json.loads(run.conflict_details_json)["live_git_head"] == raced[0]


def test_branch_reflog_and_head_read_error_require_reconcile(
    manual_revision, monkeypatch, tmp_path
):
    from semantica_agent.modules.semantics.usecases import verified_empty_repository

    # Branch-specific reflog without logs/HEAD must reject empty-repo assumption.
    repo = ZoneCGitAdapter(tmp_path / "empty_reflog")
    repo.ensure_repo()
    branch_log = repo.repo_dir / ".git" / "logs" / "refs" / "heads" / "main"
    branch_log.parent.mkdir(parents=True, exist_ok=True)
    branch_log.write_text("0" * 40 + "\n")
    assert not verified_empty_repository(repo)

    # Unreadable HEAD object during pre-commit inspect must map to COMMIT_HEAD_UNKNOWN.
    engine, settings, jid = _worker_target(manual_revision)

    def broken_inspect(self):
        raise AppError(status_code=500, code="GIT_COMMIT_FAILED", message="git show failed")

    monkeypatch.setattr(ZoneCGitAdapter, "inspect_head_commit", broken_inspect)
    result = run_claimed_job(engine, jid, settings=settings)
    with create_session_factory(engine)() as db:
        job = db.get(BackgroundJob, jid)
        run = db.query(ZoneCCommitRun).filter_by(commit_job_id=jid).one()
        proposal = db.get(DistillationProposal, run.proposal_id)
        assert result == job.state == run.status == proposal.commit_status == "needs_reconcile"
        assert (
            job.error_code
            == run.error_code
            == proposal.commit_error_code
            == "COMMIT_HEAD_UNKNOWN"
        )
        assert proposal.status == "approved"


def test_compare_and_swap_rejects_a_late_head_change(manual_revision, monkeypatch):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    repo = _manual_repo(settings)
    run = ZoneCGitAdapter._run_git
    raced = []

    def advance(self, args, **kwargs):
        if args[0] == "update-ref" and not raced:
            run(self, ["commit", "--allow-empty", "-m", "Concurrent edit"])
            raced.append(repo.get_head_sha())
        return run(self, args, **kwargs)

    monkeypatch.setattr(ZoneCGitAdapter, "_run_git", advance)
    result = client.put(f"{ZONE}/files", json=payload)
    assert result.status_code == 409, result.text
    assert raced == [repo.get_head_sha()]
    assert _git_count(repo.repo_dir) == 2
    assert repo.get_file_content_at_head(draft["file_path"]) != payload["yaml_content"]
    path = repo.repo_dir / "c_zone" / draft["file_path"]
    assert path.read_text() == repo.get_file_content_at_head(draft["file_path"])


@pytest.mark.parametrize(
    "baseline",
    [
        "broken",
        "null",
        "[]",
        "{}",
        '{"ontology/other.ontology.yaml":null}',
        '{"ontology/air.ontology.yaml":"stale"}',
    ],
)
def test_broken_path_baseline_rejects_approval(manual_revision, baseline):
    client, _, draft = manual_revision
    with create_session_factory(client.app.state.engine)() as db:
        rev = db.query(DistillationRevision).filter_by(proposal_id=draft["proposal_id"]).one()
        manifest = rev.manifest_sha256
        evidence = rev.evidence_sha256
        rev.base_commits_json = baseline
        db.commit()
    result = client.post(
        f"{ITEMS}/{draft['proposal_id']}/decide",
        json=dict(
            action="approve",
            expected_revision=1,
            expected_manifest_sha256=manifest,
            expected_evidence_sha256=evidence,
        ),
    )
    assert result.status_code == 409, result.text
    assert result.json()["code"] == "MANIFEST_HASH_MISMATCH"


def test_reconcile_pre_upgrade_interruption_with_exact_parent(manual_revision):
    client, settings, draft = manual_revision
    payload = _approve_manual(client, draft)
    target = dict(proposal_id=draft["proposal_id"], revision=1)
    repo = _manual_repo(settings)
    with create_session_factory(client.app.state.engine)() as db:
        rev = db.query(DistillationRevision).filter_by(**target).one()
        summary = json.loads(rev.impact_summary_json)
        summary.pop("review_dependencies")
        rev.impact_summary_json = json.dumps(summary)
        rev.evidence_sha256 = review._compute_evidence_sha256(
            impact_summary=summary,
            base_c_commit=rev.base_c_commit,
            a_snapshot_ref=rev.a_snapshot_ref,
            b_snapshot_ref=rev.b_snapshot_ref,
            config_version=rev.config_version,
            evidence_refs=[],
            evidence_items=[],
            pending_items=[],
            conflicts=[],
            field_pairs=[],
            ambiguous_candidates=[],
            clarifications={},
            decision_rationale="",
        )
        db.query(DistillationDecision).filter_by(
            **target
        ).one().evidence_sha256 = rev.evidence_sha256
        sha, _ = repo.commit_files_atomically(
            files=[(payload["file_path"], payload["yaml_content"])],
            commit_message="Approved",
            trailers={
                "Semantica-Project": "proj_air",
                "Semantica-Proposal": draft["proposal_id"],
                "Semantica-Revision": "1",
                "Semantica-Manifest-SHA256": rev.manifest_sha256,
                "Semantica-Evidence-SHA256": rev.evidence_sha256,
            },
        )
        db.commit()
    result = client.post(f"{ZONE}/commits/reconcile", json=target)
    assert result.status_code == 200, result.text
    assert result.json()["data"]["commit_sha"] == sha
