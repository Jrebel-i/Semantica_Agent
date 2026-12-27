"""Wave 4 on disposable PostgreSQL, using the runtime and builder roles."""

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
import test_pg_store as store
from native_air import reviewed
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import DIGEST_PI_V1, TEST_KEK, FakeRunnerVerifier, runner_catalog
from test_build_sources import compile_project
from test_chat_runs import API, BODY, KB, Pi, data, events
from test_eval_runs import START, approve
from test_personal_model_pool import RUNNERS, SYNC, PersonalGateway, bind
from test_project_pg import BASE, PAYLOAD
from test_zone_c_git_commit import _air_docs

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.pg_store import write_candidate
from semantica_agent.modules.chat import sandbox
from semantica_agent.modules.chat.models import ChatRun
from semantica_agent.modules.distillation.evolution_models import EvolutionCase, EvolutionSignal
from semantica_agent.modules.distillation.feedback import Feedback, Mention
from semantica_agent.modules.evaluation.runs import Batch, Task
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope

sandbox_pg = store.sandbox_pg
stores = store.stores
pytestmark = store.pytestmark


@pytest.fixture(scope="module")
def client(sandbox_pg):
    client = sandbox_pg[0]
    state = client.app.state
    state.settings.credential_master_keys = TEST_KEK
    state.settings.credential_active_key_version = "v1"
    state.settings.chat_sandbox = runner_catalog()
    state.agent_runner_verifier = FakeRunnerVerifier()
    state.personal_model_gateway = PersonalGateway()
    data(client.get(RUNNERS))
    data(client.post(RUNNERS + "/pi/verify", json={"candidate_image_digest": DIGEST_PI_V1}))
    bind(client)
    data(client.post(SYNC))
    return client


@pytest.fixture
def publish(client, stores, monkeypatch):
    pid, _, reader, builder = stores
    state = client.app.state
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 0] for _ in texts]
    )
    source = "ontology/air.ontology.yaml"
    reviewed(client, pid, {source: _air_docs()[source]})
    overlay = compile_project(client, pid)
    state.chat_sandbox = Pi()
    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: state.chat_sandbox)

    def release(model):
        version = store._build(stores, model=model, overlay=overlay)
        write_candidate(builder, *version, lambda texts: [[1, 0] for _ in texts])
        store._publish(stores, *version)
        with Session(reader) as db, db.begin():
            db.merge(CurrentRelease(project_id=pid, release_id=version[1]))
        return version[1]

    return release


def counts(stores):
    pid, uid, reader, _ = stores
    with Session(reader) as db:
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid)
        return tuple(
            db.scalar(select(func.count()).select_from(model).where(model.project_id == pid))
            for model in (Feedback, EvolutionSignal, EvolutionCase)
        ) + (
            db.scalar(
                select(func.count())
                .select_from(Mention)
                .join(Feedback)
                .where(Feedback.project_id == pid)
            ),
        )


def test_e2e_10_two_releases_no_feedback(client, stores, publish, sandbox_pg):
    pid, _, reader, _ = stores
    state = client.app.state
    root = f"/api/v1/eval/{pid}"
    runs = f"/api/v1/evaluations/{pid}/runs"
    v1 = publish("v1")
    questions = [f"安卓端口径第{i}题" for i in range(7)]
    keys = [
        approve(
            client,
            dict(
                question=q,
                expected_answer="正确",
                references=["concept:air__missing"] if i == 3 else [],
            ),
            root + "/cases",
        )["case_id"]
        for i, q in enumerate(questions)
    ]

    def run(name, ids, passed):
        def stream(req):
            yield {"type": "ready"}
            yield {"type": "search"}
            yield {
                "type": "text",
                "text": "正确" if questions.index(req.question) in passed else "私密回答",
            }
            yield {"type": "completed"}

        state.chat_sandbox.stream = stream
        rid = data(
            client.post(root + "/runs", json=dict(START, client_request_id=name, case_ids=ids))
        )["run_id"]
        with Session(reader) as db:
            jobs = list(db.scalars(select(Task.job_id).filter_by(run_id=rid)))
        assert len(jobs) == len(ids)
        for job in jobs:
            assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
        assert {i["status"] for i in data(client.get(root + "/runs/" + rid))["items"]} == {
            "completed"
        }
        assert counts(stores) == (0, 0, 0, 0)
        return rid

    baseline = run("base", keys[:6], {1, 2, 3, 4, 5})
    same_release = run("same", keys[:1], {0})
    v2 = publish("v2")
    path = root + "/cases/" + keys[4]
    data(
        client.put(
            path,
            json=dict(
                expected_revision=2,
                action="edit",
                gold=dict(question=questions[4], expected_answer="新版"),
            ),
        )
    )
    data(client.put(path, json=dict(expected_revision=3, action="approve")))
    candidate = run("next", keys[:5] + keys[6:], {0, 2, 3})
    outsider = sandbox_pg[3]
    assert client.get(f"{runs}/{baseline}/diagnostics", headers=outsider).status_code == 403
    assert (
        client.post(
            runs + "/compare",
            headers=outsider,
            json=dict(baseline_eval_run_id=baseline, candidate_eval_run_id=candidate),
        ).status_code
        == 403
    )
    diag = data(client.get(f"{runs}/{baseline}/diagnostics"))
    assert (diag["total"], diag["passed"], diag["failed"], diag["errors"]) == (6, 4, 2, 0)
    assert diag["failure_buckets"] == dict(
        retrieval_missing=1,
        sql_validation_failed=0,
        execution_failed=0,
        result_mismatch=1,
        clarification_blocked=0,
        timeout_or_system_error=0,
    )
    assert diag["affected_refs"] == {"concept:air__missing": 1}
    assert {i["case_id"] for i in diag["items"]} == {keys[0], keys[3]}
    assert all(i["suggested_next_action"] and i["release_id"] == v1 for i in diag["items"])

    def compare(other):
        return client.post(
            runs + "/compare", json=dict(baseline_eval_run_id=baseline, candidate_eval_run_id=other)
        )

    for other, code in ((baseline, "EVAL_SAME_RUN"), (same_release, "EVAL_SAME_RELEASE")):
        response = compare(other)
        assert response.status_code == 422 and response.json()["code"] == code
    result = data(compare(candidate))
    assert "私密回答" not in str((diag, result))
    assert result["baseline_run"]["release_id"] == v1 != v2 == result["candidate_run"]["release_id"]
    assert result["baseline_run"]["pass_rate"] == 4 / 6
    assert result["candidate_run"]["pass_rate"] == 2 / 6
    assert result["summary"] == dict(
        matched_total=4,
        improved=1,
        regressed=1,
        unchanged_pass=1,
        unchanged_fail=1,
        case_drifted=1,
        baseline_only=1,
        candidate_only=1,
        pass_rate_delta=0,
        avg_score_delta=0,
    )
    assert {i["case_id"]: i["status"] for i in result["items"]} == dict(
        zip(
            keys,
            [
                "improved",
                "regressed",
                "unchanged_pass",
                "unchanged_fail",
                "case_drifted",
                "baseline_only",
                "candidate_only",
            ],
            strict=True,
        )
    )
    assert result["baseline_run"]["avg_score"] == 4.5 / 6
    assert result["candidate_run"]["avg_score"] == 2.5 / 6
    assert result["baseline_run"]["completed_at"] <= result["candidate_run"]["completed_at"]
    assert counts(stores) == (0, 0, 0, 0)
    # A permission change must not look like a regression on a previously passing case.
    with Session(reader) as db, db.begin():
        task = db.get(Task, (candidate, keys[2]))
        saved_report = task.report
        task.status = "unauthorized"
        task.report = dict(error_code="EVAL_RESULT_UNVERIFIED")
    unauthorized = data(client.get(f"{runs}/{candidate}/diagnostics"))
    assert (
        unauthorized["unauthorized"],
        unauthorized["passed"],
        unauthorized["failed"],
        unauthorized["errors"],
    ) == (1, 1, 4, 0)
    assert unauthorized["failure_buckets"]["execution_failed"] == 0
    changed = data(compare(candidate))
    assert changed["candidate_run"]["unauthorized"] == 1
    assert changed["candidate_run"]["pass_rate"] == 1 / 5
    assert changed["candidate_run"]["avg_score"] == 1.5 / 5
    assert changed["summary"]["matched_total"] == 3 and changed["summary"]["regressed"] == 1
    excluded = next(i for i in changed["items"] if i["case_id"] == keys[2])
    assert excluded["status"] == "unauthorized" and excluded["candidate_score"] is None
    assert excluded["candidate_passed"] is excluded["candidate_failure_category"] is None
    assert changed["summary"]["pass_rate_delta"] == changed["summary"]["avg_score_delta"] == 0
    with Session(reader) as db, db.begin():
        task = db.get(Task, (candidate, keys[2]))
        task.status, task.report = "completed", saved_report
    # A changed frozen label digest under the same revision must not count as a fix.
    with Session(reader) as db, db.begin():
        task = db.get(Task, (candidate, keys[0]))
        task.report = dict(task.report, gold_digest="0" * 64)
    drift = data(compare(candidate))["summary"]
    assert (drift["case_drifted"], drift["matched_total"], drift["improved"]) == (2, 3, 0)
    assert drift["pass_rate_delta"] == drift["avg_score_delta"] == -1 / 3
    # Historical task errors can carry private debugging fields. Only emit categories.
    with Session(reader) as db, db.begin():
        for key, code in zip(
            keys[:4],
            ["QUERY_PLAN_STALE", "EVAL_QUERY_FAILED", "CLARIFICATION_REQUIRED", "RUN_TIMEOUT"],
            strict=True,
        ):
            task = db.get(Task, (baseline, key))
            task.status = "failed"
            task.report = dict(
                error_code=code, rows=[["private-row"]], query={"token": "private-key"}
            )
    errors = data(client.get(f"{runs}/{baseline}/diagnostics"))
    assert errors["errors"] == 4 and errors["passed"] == 2
    assert {k: v for k, v in errors["failure_buckets"].items() if v} == dict(
        sql_validation_failed=1,
        execution_failed=1,
        clarification_blocked=1,
        timeout_or_system_error=1,
    )
    assert "private-" not in str((errors, data(compare(candidate))))
    queued = data(client.post(root + "/runs", json=dict(START, client_request_id="later")))[
        "run_id"
    ]
    diag_url = f"{runs}/{queued}/diagnostics"

    def incomplete():
        for response in (compare(queued), client.get(diag_url)):
            assert response.status_code == 409 and response.json()["code"] == "EVAL_NOT_COMPLETED"

    incomplete()
    with Session(reader) as db, db.begin():
        for task in db.scalars(select(Task).filter_by(run_id=queued)):
            task.status = "running"
    incomplete()
    with Session(reader) as db, db.begin():
        for index, task in enumerate(db.scalars(select(Task).filter_by(run_id=queued))):
            job = db.get(BackgroundJob, task.job_id)
            job.state = "needs_reconcile" if index % 2 else "failed"
    interrupted = data(client.get(diag_url))
    assert interrupted["errors"] == interrupted["total"] == 7
    assert data(compare(queued))["candidate_run"]["pass_rate"] == 0
    # B4-R2: Even when zero tasks created a ChatRun, substituting another valid release
    # or omitting frozen Job release metadata must fail closed.
    v3_early = publish("v3-no-turn")
    with Session(reader) as db, db.begin():
        batch_q = db.get(Batch, queued)
        orig_q_release = batch_q.snapshot["release_id"]
        batch_q.snapshot = dict(batch_q.snapshot, release_id=v3_early)
    for response in (compare(queued), client.get(diag_url)):
        assert response.status_code == 409 and response.json()["code"] == "EVAL_SNAPSHOT_CHANGED"
    with Session(reader) as db, db.begin():
        batch_q = db.get(Batch, queued)
        batch_q.snapshot = dict(batch_q.snapshot, release_id=orig_q_release)
        first_task = db.get(Task, (queued, keys[0]))
        first_job = db.get(BackgroundJob, first_task.job_id)
        orig_payload = first_job.payload_json
        first_job.payload_json = json.dumps({"run_id": queued, "case_id": keys[0]})
    for response in (compare(queued), client.get(diag_url)):
        assert response.status_code == 409 and response.json()["code"] == "EVAL_SNAPSHOT_CHANGED"
    with Session(reader) as db, db.begin():
        first_job = db.get(BackgroundJob, db.get(Task, (queued, keys[0])).job_id)
        first_job.payload_json = orig_payload
    # R2-N2: Candidate-only and drifted cases keep their structural status even if unauthorized.
    from semantica_agent.modules.evaluation.diagnostics import Outcome, _compare
    from semantica_agent.modules.evaluation.gold import Gold

    g1 = Gold(question="题1", expected_answer="答1")
    g2 = Gold(question="题2", expected_answer="答2")
    now_t = datetime.now(UTC)
    unauth = Outcome(1, "d1", g1, None, None, False, now_t)
    unauth_v2 = Outcome(2, "d2", g2, None, None, False, now_t)
    summary_u, items_u = _compare({"c_drift": unauth}, {"c_drift": unauth_v2, "c_new": unauth})
    assert {i.case_id: i.status for i in items_u} == {
        "c_drift": "case_drifted",
        "c_new": "candidate_only",
    }
    assert summary_u.case_drifted == 1 and summary_u.candidate_only == 1
    with Session(reader) as db, db.begin():
        task = db.get(Task, (queued, keys[0]))
        task.status, task.report = "failed", {}
    assert client.get(diag_url).json()["code"] == "EVAL_SNAPSHOT_CHANGED"
    with Session(reader) as db, db.begin():
        task = db.get(Task, (candidate, keys[1]))
        task.status = "pending_confirmation"
        task.report = dict(
            query=dict(expires_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat())
        )
    assert data(client.get(f"{runs}/{candidate}/diagnostics"))["errors"] == 1
    assert data(compare(candidate))["candidate_run"]["release_id"] == v2
    # A foreign or non-evaluation turn must not masquerade as a missing failed turn.
    for field, invalid in [
        ("project_id", "foreign"),
        ("backend", "wrong"),
        ("is_evaluation", False),
        ("user_id", "other"),
        ("release_id", v1),
    ]:
        with Session(reader) as db, db.begin():
            turn_id = db.get(Task, (candidate, keys[1])).turn_id
            turn = db.get(ChatRun, turn_id)
            original = getattr(turn, field)
            setattr(turn, field, invalid)
        for response in (compare(candidate), client.get(f"{runs}/{candidate}/diagnostics")):
            assert (
                response.status_code == 409 and response.json()["code"] == "EVAL_SNAPSHOT_CHANGED"
            )
        with Session(reader) as db, db.begin():
            setattr(db.get(ChatRun, turn_id), field, original)
    v3 = publish("v3")
    with Session(reader) as db, db.begin():
        batch = db.get(Batch, candidate)
        batch.snapshot = dict(batch.snapshot, release_id=v3)
    for response in (compare(candidate), client.get(f"{runs}/{candidate}/diagnostics")):
        assert response.status_code == 409 and response.json()["code"] == "EVAL_SNAPSHOT_CHANGED"
    assert compare("unknown").status_code == 404
    with Session(reader) as db, db.begin():
        db.get(Batch, candidate).project_id = "another_project"
    assert compare(candidate).status_code == 404
    with Session(reader) as db, db.begin():
        batch = db.get(Batch, candidate)
        batch.project_id = pid
        batch.snapshot = dict(batch.snapshot, release_id="invalid")
    assert compare(candidate).status_code == 409
    assert counts(stores) == (0, 0, 0, 0)


def test_ticket_transfer(client, stores, publish):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic

    from identity_helpers import seed_user_headers

    from semantica_agent.modules.evaluation.models import Ticket, Transfer
    from semantica_agent.modules.iam.models import IamRole
    from semantica_agent.modules.iam.usecases import lock_membership_writes
    from semantica_agent.modules.projects.models import Project, ProjectMember

    pid, uid, reader, _ = stores
    publish("ticket")
    state = client.app.state

    def stream(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "text", "text": "原始回答不可复制"}
        yield {"type": "completed"}

    state.chat_sandbox.stream = stream
    path = API + "/" + data(client.post(API, json=dict(KB, project_id=pid)))["session_id"]
    mid = events(client.post(path + "/messages", json=dict(BODY, content="安卓端口径是什么")))[0][
        "message_id"
    ]
    key = data(client.post(f"{path}/messages/{mid}/upvote-ticket"))["ticket_id"]
    url = f"/api/v1/tickets/{pid}/{key}"
    assert client.post(url + "/evolution").status_code == 409
    ticket = data(client.post(url + "/approve"))
    now = datetime.now(UTC)
    with Session(reader) as db, db.begin():
        db.add(
            IamRole(
                role_id="distiller",
                name="演化",
                description="演化",
                permissions_json='["distill:manage"]',
                created_at=now,
                updated_at=now,
            )
        )
    for role in ("eval_auditor", "distiller"):
        headers = seed_user_headers(state.settings, user_id=role, username=role, role_id=role)
        with Session(reader) as db, db.begin():
            db.add(
                ProjectMember(
                    project_id=pid, user_id=role, role_id=role, created_at=now, updated_at=now
                )
            )
        assert client.post(url + "/evolution", headers=headers).status_code == 403
    with Session(reader) as db, db.begin():
        db.get(IamRole, "distiller").permissions_json = '["distill:manage", "eval:manage"]'
    # The revoker owns #10. After the request queues on it, #20 must still be free.
    with ThreadPoolExecutor(1) as pool:
        with Session(reader) as db, db.begin():
            lock_membership_writes(db)
            pending = pool.submit(client.post, url + "/evolution", headers=headers)
            wait = text("""SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted
                AND locktype='advisory' AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))""")
            deadline = monotonic() + 10
            while not db.scalar(wait):
                assert not pending.done() and monotonic() < deadline
            assert db.get(Project, pid, with_for_update={"nowait": True})
            db.get(ProjectMember, (pid, "distiller")).role_id = "eval_auditor"
        assert pending.result(timeout=10).status_code == 403
    with Session(reader) as db:
        assert db.scalar(select(Transfer).filter_by(ticket_id=key)) is None
    assert counts(stores) == (0, 0, 0, 0)
    data(client.post(BASE, json={**PAYLOAD, "id": "other_ticket"}))
    assert client.post(url.replace(pid, "other_ticket") + "/evolution").status_code == 404
    assert counts(stores) == (0, 0, 0, 0)
    assert (
        client.post(
            url + "/evolution", json={"target_entity_ref": "metric:air__unknown"}
        ).status_code
        == 422
    )
    with Session(reader) as db, db.begin():
        db.get(Ticket, key).question = "订单口径 token=private-value"
    refused = client.post(url + "/evolution")
    assert refused.status_code == 422 and "private-value" not in refused.text
    assert counts(stores) == (0, 0, 0, 0)
    with Session(reader) as db, db.begin():
        db.get(Ticket, key).question = ticket["question"]
        db.add(
            Transfer(
                transfer_id="EV-pending",
                ticket_id=key,
                project_id=pid,
                kind="evolution",
                status="pending",
                created_by=uid,
                created_at=now,
            )
        )

    def submit():
        return data(
            client.post(url + "/evolution", json={"target_entity_ref": ticket["references"][0]})
        )

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.submit(submit), pool.submit(submit)
        receipt = first.result()
        assert second.result() == receipt
    assert receipt == data(client.post(url + "/evolution"))
    assert data(client.post(url + "/send-to-evolution"))["evolution_id"] == receipt["evolution_id"]
    assert counts(stores) == (1, 1, 1, 1)
    with Session(reader) as db:
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid)
        transfer = db.get(Transfer, receipt["evolution_id"])
        assert transfer.feedback_id == receipt["feedback_id"]
        row = db.get(Feedback, transfer.feedback_id)
        signal = db.scalar(select(EvolutionSignal))
        assert row.details["question"] == ticket["question"]
        assert signal.target_ref == row.details["target_entity_ref"] in ticket["references"]
        assert signal.evidence_role == "USAGE_HINT"
        assert db.scalar(select(EvolutionCase)).signal_count == 1
        assert "原始回答不可复制" not in str((receipt, row.details, signal.payload_json))
        assert "private-value" not in str((receipt, row.details, signal.payload_json))
        assert "verified_sql" not in str((receipt, row.details, signal.payload_json))
    assert receipt["evolution_id"] == "EV-pending"
    # A historical scan already registered this ticket before the transfer was linked.
    with Session(reader) as db, db.begin():
        db.get(Transfer, "EV-pending").feedback_id = None
    assert receipt == data(client.post(url + "/evolution"))
    assert counts(stores) == (1, 1, 1, 1)
    with Session(reader) as db, db.begin():
        row = db.get(Feedback, receipt["feedback_id"])
        release = row.release_id
        row.release_id = "wrong"
    assert client.post(url + "/evolution").status_code == 409
    with Session(reader) as db, db.begin():
        db.get(Feedback, receipt["feedback_id"]).release_id = release
        db.scalars(
            select(Mention).filter_by(item_id=receipt["feedback_id"])
        ).one().source_ref = "ticket:other"
    assert client.post(url + "/evolution").status_code == 409
    data(client.delete(url))
    assert client.post(url + "/evolution").status_code == 409


def test_cli_clues_survive_session_but_not_revocation(client, stores, publish):
    from identity_helpers import seed_user_headers
    from test_project_mcp import account, initialize

    from semantica_agent.modules.distillation.conversations import (
        collect,
        decode_cli_ref,
        still_valid,
    )
    from semantica_agent.modules.distillation.evolution import clustering
    from semantica_agent.modules.distillation.evolution_models import CliEvolutionClue
    from semantica_agent.modules.distillation.models import (
        DistillationProposal,
        DistillationRevision,
    )
    from semantica_agent.modules.mcp.models import McpSession
    from semantica_agent.modules.projects.models import Project, ProjectMember

    pid, uid, reader, _ = stores
    release = publish("cli")
    other = "other_cli"
    data(client.post(BASE, json={**PAYLOAD, "id": other}))
    auth, sa = account(client, project=pid)
    initialize(client, auth, "/mcp/" + pid)
    start = datetime.now(UTC) - timedelta(minutes=2)
    end = start + timedelta(minutes=1)
    owner = "cli_owner"
    headers = seed_user_headers(client.app.state.settings, user_id=owner, username=owner)
    with Session(reader) as db, db.begin():
        db.add(
            ProjectMember(
                project_id=pid, user_id=owner, role_id="user", created_at=start, updated_at=start
            )
        )
    key = "a1" * 32
    target = "metric:air__orders"
    with Session(reader) as db:
        sid = db.scalars(select(McpSession.session_hash).filter_by(sa_id=sa)).one()
    for project, clue_id, time, status in [
        (pid, key, start, "ACTIVE"),
        (pid, "withdrawn", start, "REVOKED"),
        (pid, "late", end, "ACTIVE"),
        (pid, "early", start - timedelta(microseconds=1), "ACTIVE"),
        (other, "foreign", start, "ACTIVE"),
    ]:
        with Session(reader) as db, db.begin():
            authorize_evolution_scope(db, project_id=project, actor_user_id=uid, action="write")
            db.add(
                CliEvolutionClue(
                    clue_id=clue_id,
                    project_id=project,
                    user_id=owner if clue_id == key else uid,
                    mcp_session_hash=sid,
                    release_id=release,
                    question_redacted="确认订单口径",
                    selected_ref=target,
                    consent_version=3,
                    state=status,
                    created_at=time,
                )
            )
    with Session(reader) as db, db.begin():
        db.delete(db.get(McpSession, sid))
    scope = dict(uid=uid, pid=pid, release_id=release)
    window = dict(start=start, end=end, limit=10)
    with Session(reader) as db:
        assert db.get(McpSession, sid) is None
        assert not db.scalars(select(CliEvolutionClue)).all()
    with Session(reader) as db:
        authorize_evolution_scope(db, project_id=other, actor_user_id=uid)
        assert db.scalars(select(CliEvolutionClue.clue_id)).all() == ["foreign"]
    with Session(reader) as db:
        assert not collect(db, **dict(scope, uid=owner), **window)
        assert not collect(db, **dict(scope, pid=other), **window)
    with Session(reader) as db:
        clues = collect(db, **scope, **window)
        assert not db.scalars(select(CliEvolutionClue)).all()
        offset = timezone(timedelta(hours=8))
        assert (
            collect(
                db, **scope, start=start.astimezone(offset), end=end.astimezone(offset), limit=10
            )
            == clues
        )
        assert len(clues) == 1
        clue = clues[0]
        assert clue.clue_id == key and clue.consent_version == 3
        assert decode_cli_ref(clue.source_ref) == (key, 3)
        assert decode_cli_ref("cli_clue:short") == ("short", 1)
        for invalid in (
            "ticket:short",
            "cli_clue:~bad.3",
            "cli_clue:short.0",
            "cli_clue:short.2147483648",
        ):
            assert decode_cli_ref(invalid) is None
        assert clue.dedupe_key == "cli_clue:" + key
        assert (clue.kind, clue.target, clue.question) == ("cli_clue", target, "确认订单口径")
        assert still_valid(db, **scope, source_ref=clue.source_ref)
        assert not collect(
            db, **scope, **window, exclude_messages=[clue.source_ref.partition(":")[2]]
        )
    contributions = "/api/v1/chat/cli-contributions"

    def receipt():
        rows = data(client.get(contributions, headers=headers, params={"project_id": pid}))
        assert len(rows) == 1 and rows[0]["clue_id"] == key
        return rows[0]

    assert receipt()["stage"] == "captured"
    url = f"/api/v1/distillation/{pid}/conversation/extract"
    body = dict(start=start.isoformat(), end=end.isoformat(), limit=10, authorized=True)
    assert data(client.post(url, json=body))["queued"] == 1
    assert data(client.post(url, json=body))["deduplicated"] == 1
    with Session(reader) as db:
        saved = db.scalars(select(Feedback).filter_by(project_id=pid)).one()
        assert saved.details["source_refs"] == [f"cli_clue:{key}@3"]
        assert saved.details["target_entity_ref"] == target
        assert (
            db.scalar(select(Mention.source_ref).filter_by(item_id=saved.item_id))
            == clue.source_ref
        )
    assert receipt()["stage"] == "clustered"
    with Session(reader) as db, db.begin():
        clustering.authorize(db, pid, uid, write=True)
        assert not db.execute(clustering._missing(pid)).first()
        clustering.synchronize(db, pid, uid, project_locked=True)
        signal = db.scalars(select(EvolutionSignal)).one()
        assert (signal.channel, signal.source_ref, signal.actor_user_id) == (
            "cli_evolution_clue",
            key,
            owner,
        )
        payload = json.loads(signal.payload_json)
        assert payload["consent_version"] == 3
        assert payload["mention_key"] == db.scalar(
            select(Mention.receipt_id).filter_by(item_id=saved.item_id)
        )
        from semantica_agent.modules.distillation import usecases as distill_usecases
        from semantica_agent.modules.iam.usecases import resolve_job_actor

        actor_obj = resolve_job_actor(db, user_id=uid, job_id="cli-test", project_id=pid)
        project_obj = db.get(Project, pid)
        created_a = distill_usecases._register_draft(
            db,
            project_obj,
            actor_obj,
            distill_usecases.CreateProposalRequest(
                source="conversation",
                title="CLI A",
                summary="CLI A 提案",
                evidence_refs=[saved.item_id],
                pending_items=[
                    distill_usecases.PendingVerificationItemInput(
                        description="unassigned: 请确认归属"
                    )
                ],
            ),
            request_id="req-cli-a",
            ts=end,
        )
        prop_a_id = created_a.proposal_id
        rev_a = db.scalar(
            select(DistillationRevision).filter_by(
                project_id=pid, proposal_id=prop_a_id, revision=1
            )
        )
        frozen = clustering.revision_sources(db, rev_a, uid)
        assert len(frozen) == 1
        source = frozen[0]
        assert (
            source["source_channel"],
            source["source_id"],
            source["signal_id"],
            source["source_version"],
            source["consent_version"],
        ) == ("cli_evolution_clue", key, signal.signal_id, "3", 3)
        assert db.scalars(select(EvolutionCase)).one().active_proposal_id == prop_a_id
        # Multi-case proposal: a sibling case sharing prop_a_id without clue A must also
        # release its active_proposal_id when clue A revokes and rejects prop_a_id.
        db.add(
            EvolutionCase(
                case_id="case-sibling-cli",
                project_id=pid,
                subject_key="sibling-subject",
                target_ref="metric:air__other",
                target_kind="metric",
                state="NEEDS_REVIEW",
                priority="P2",
                active_proposal_id=prop_a_id,
                created_at=start,
                updated_at=start,
                generation=1,
            )
        )
    assert receipt()["stage"] == "in_review"
    revoked = data(
        client.post(f"{contributions}/{key}/revoke", headers=headers, params={"project_id": pid})
    )
    persisted = receipt()
    assert datetime.fromisoformat(revoked["revoked_at"]) == datetime.fromisoformat(
        persisted["revoked_at"]
    )
    assert revoked == dict(persisted, revoked_at=revoked["revoked_at"])
    assert (revoked["state"], revoked["stage"], revoked["consent_version"]) == (
        "REVOKED",
        "in_review",
        4,
    )
    with Session(reader) as db:
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid)
        assert json.loads(db.scalars(select(EvolutionSignal)).one().payload_json)["revoked"]
        case = db.scalars(
            select(EvolutionCase).where(EvolutionCase.case_id != "case-sibling-cli")
        ).one()
        assert (case.state, case.disposition, case.active_proposal_id) == (
            "NEEDS_REVIEW",
            "SOURCE_REVOKED",
            None,
        )
        sibling = db.get(EvolutionCase, "case-sibling-cli")
        assert sibling.active_proposal_id is None and sibling.generation == 2
        assert db.get(DistillationProposal, prop_a_id).status == "rejected"
        assert not db.execute(clustering._missing(pid)).first()
    with Session(reader) as db:
        assert not collect(db, **scope, **window)
        assert not still_valid(db, **scope, source_ref=clue.source_ref)

    # B2-R2: A second contributor on the exact same target & redacted question gets an
    # isolated Feedback lifecycle and is not blocked by user A's revocation.
    owner_b = "cli_owner_b"
    headers_b = seed_user_headers(client.app.state.settings, user_id=owner_b, username=owner_b)
    with Session(reader) as db, db.begin():
        db.add(
            ProjectMember(
                project_id=pid,
                user_id=owner_b,
                role_id="user",
                created_at=start,
                updated_at=start,
            )
        )
    key_b = "b2" * 32
    with Session(reader) as db, db.begin():
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid, action="write")
        db.add(
            CliEvolutionClue(
                clue_id=key_b,
                project_id=pid,
                user_id=owner_b,
                mcp_session_hash=None,
                release_id=release,
                question_redacted="确认订单口径",
                selected_ref=target,
                consent_version=1,
                state="ACTIVE",
                created_at=start,
            )
        )
    assert data(client.post(url, json=body))["queued"] == 1
    with Session(reader) as db, db.begin():
        clustering.authorize(db, pid, uid, write=True)
        fb_rows = db.scalars(
            select(Feedback).filter_by(project_id=pid).order_by(Feedback.created_at)
        ).all()
        assert len(fb_rows) == 2
        saved_b = next(r for r in fb_rows if f"cli_clue:{key_b}@1" in r.details["source_refs"])
        from semantica_agent.modules.distillation.feedback import check_scan_sources

        check_scan_sources(db, saved_b)
        cases_b, sources_b = clustering.collect_sources(db, pid, uid, [saved_b.item_id], [])
        assert len(cases_b) == 1
        assert cases_b[0].disposition is None
        actor_obj = resolve_job_actor(db, user_id=uid, job_id="cli-test-b", project_id=pid)
        project_obj = db.get(Project, pid)
        created_b = distill_usecases._register_draft(
            db,
            project_obj,
            actor_obj,
            distill_usecases.CreateProposalRequest(
                source="conversation",
                title="CLI B",
                summary="CLI B 提案",
                evidence_refs=[saved_b.item_id],
                pending_items=[
                    distill_usecases.PendingVerificationItemInput(
                        description="unassigned: 请确认归属 B"
                    )
                ],
            ),
            request_id="req-cli-b",
            ts=end,
        )
        prop_b_id = created_b.proposal_id
        rev_b = db.scalar(
            select(DistillationRevision).filter_by(
                project_id=pid, proposal_id=prop_b_id, revision=1
            )
        )
        frozen_b = clustering.revision_sources(db, rev_b, uid)
        assert [s["source_id"] for s in frozen_b] == [key_b]
        extended_b = clustering.extend_sources(db, pid, prop_b_id, list(frozen_b), cases=cases_b)
        assert [s["source_id"] for s in extended_b] == [key_b]
        # User A's immutable revision-source link remains preserved on prop_a_id.
        rev_a_check = db.scalar(
            select(DistillationRevision).filter_by(
                project_id=pid, proposal_id=prop_a_id, revision=1
            )
        )
        assert [s["source_id"] for s in clustering.revision_sources(db, rev_a_check, uid)] == [key]
        # Pre-sync revoked CLI mention must be skipped cleanly without bricking _missing().
        key_c = "c3" * 32
        db.add(
            CliEvolutionClue(
                clue_id=key_c,
                project_id=pid,
                user_id=owner_b,
                mcp_session_hash=None,
                release_id=release,
                question_redacted="确认订单口径",
                selected_ref=target,
                consent_version=1,
                state="REVOKED",
                revoked_at=end,
                created_at=start,
            )
        )
        from semantica_agent.modules.distillation.conversations import _cli_ref

        fb_c = Feedback(
            item_id="CHAT-presync",
            project_id=pid,
            channel="conversation",
            scope_key="presync",
            release_id=release,
            job_id=saved_b.job_id,
            status="open",
            trigger_count=1,
            details={"source_kind": "cli_clue", "source_refs": [f"cli_clue:{key_c}@1"]},
            created_at=start,
        )
        db.add(fb_c)
        db.flush()
        db.add(
            Mention(
                fingerprint="f" * 64,
                receipt_id="r" * 64,
                item_id=fb_c.item_id,
                user_id=uid,
                source_ref=_cli_ref(key_c, 1),
                fields={"question": "确认订单口径", "target_entity_ref": target},
                created_at=start,
            )
        )
        db.flush()
        clustering.synchronize(db, pid, uid, project_locked=True)
        assert not db.execute(clustering._missing(pid)).first()
    rows_b = data(client.get(contributions, headers=headers_b, params={"project_id": pid}))
    stage_b = {r["clue_id"]: r["stage"] for r in rows_b}
    assert stage_b[key_b] == "in_review"
