import json
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_evidence_ledger import rule
from test_stage2_semantic_v2 import Gateway, setup
from test_synthesis_checkpoints import dispatch

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import (
    budget_ledger,
    semantic_batches,
    semantic_pipeline,
    semantic_verify,
    synthesis,
    synthesis_worker,
)
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run
from semantica_agent.request_budget import BudgetError


def scenario(kb, count, **kwargs):
    engine, settings, run = setup(kb, count, **kwargs)
    for name, budget in settings.platform_model_budgets.items():
        settings.platform_model_budgets[name] = budget.model_copy(
            update=dict(
                window=131072,
                target_input=64000,
                output=24000,
                synthesis_output=12000,
                audit_output=8000,
            )
        )
    return engine, settings, run


class Adaptive(Gateway):
    def __init__(self, fail="extract", size=2):
        super().__init__()
        self.fail = fail
        self.size = size
        self.requests = []

    def complete(self, *, request, model, **kwargs):
        system, user = json.loads(request)["messages"]
        data = json.loads(user["content"])
        if "sources" not in data:
            return super().complete(request=request, model=model, **kwargs)
        role = "2" if model == "second" else "1"
        if "InventoryWireV3" in system["content"]:
            stage = "inv_" + role
        elif "AuditWireV3" in system["content"]:
            stage = "audit_" + role
        else:
            stage = "repair" if "repair_hints" in data else "extract"
        keys = [s["id"] for s in data["sources"]]
        self.requests.append((stage, keys))
        answer = super().complete(request=request, model=model, **kwargs)
        return self.result(stage, keys, answer)

    def result(self, stage, keys, answer):
        if stage == self.fail and len(keys) == self.size:
            raise synthesis.OutputCapacityError("finish_length")
        return answer

    def sizes(self, stage):
        return [len(keys) for name, keys in self.requests if name == stage]


def analyze(case, gateway, **kwargs):
    engine, settings, run = case
    return semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, **kwargs)


@pytest.fixture
def historical_caps(monkeypatch):
    monkeypatch.setattr(
        semantic_verify, "DEFAULT_PARTITION_CAPS", {"extract": 12, "inventory": 8, "audit": 6}
    )


@pytest.mark.parametrize("count", [2, 4, 8])
def test_validation_retry_then_local_split(kb, count, historical_caps):
    case = scenario(kb, count)

    class Invalid(Adaptive):
        def result(self, stage, keys, answer):
            return {} if stage == "extract" and len(keys) == self.size else answer

    gateway = Invalid(size=count)
    done = analyze(case, gateway)
    assert gateway.sizes("extract") == [count, count, count // 2, count // 2]
    first, retry, left, right = [keys for stage, keys in gateway.requests if stage == "extract"]
    assert first == retry == left + right
    assert done.phase == "merged" and done.usage["batches"] == 3
    with Session(case[0]) as db:
        parent = next(
            row
            for row in db.scalars(select(records.BatchRecord).filter_by(stage="extract"))
            if row.state == "rejected"
        )
        assert [a["count_map_batch"] for a in parent.attempts] == [True, False]
        assert parent.attempts[-1]["outcome"] == "split"
        assert len(list(db.scalars(select(budget_ledger._Reservation)))) == done.usage["requests"]


def test_twelve_source_extract_recovers_as_two_sixes(kb, historical_caps):
    gateway = Adaptive(size=12)
    done = analyze(scenario(kb, 12), gateway)
    assert gateway.sizes("extract") == [12, 6, 6]
    assert gateway.requests[0][1] == gateway.requests[1][1] + gateway.requests[2][1]
    assert done.phase == "merged" and done.usage["batches"] == 3


def test_six_source_audit_one_recovers_as_two_threes(kb, historical_caps):
    gateway = Adaptive("audit_1", 6)
    case = scenario(kb, 6)
    assert analyze(case, gateway).phase == "merged"
    assert gateway.sizes("audit_1") == [6, 3, 3]
    assert gateway.sizes("audit_2") == [6]
    with Session(case[0]) as db:
        rows = db.scalars(select(records.BatchRecord).filter_by(stage="audit_1")).all()
        assert len({r.candidate_digest for r in rows}) == 3
        assert all(r.role == "verifier_1" and r.repair_round == 0 for r in rows)


def test_inventory_split_is_role_local(kb, historical_caps):
    gateway = Adaptive("inv_2", 4)
    assert analyze(scenario(kb, 4), gateway).phase == "merged"
    assert gateway.sizes("inv_2") == [4, 2, 2]
    assert gateway.sizes("inv_1") == [4]
    assert gateway.sizes("audit_2") == [4]


def request_exception_repair(votes):
    for vote in votes:
        vote.update(
            verdict="FAIL_REPAIRABLE",
            defects=[dict(code="EXCEPTION_OMISSION", obligation_id="o1")],
            repair_hints=[vote["source_id"]],
        )


def test_repair_split_keeps_one_round(kb):
    class Repair(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "audit_1" and len(self.sizes(stage)) == 1:
                request_exception_repair(answer["verdicts"])
            return super().result(stage, keys, answer)

    case = scenario(kb, 2)
    gateway = Repair("repair")
    done = analyze(case, gateway)
    assert gateway.sizes("repair") == [2, 1, 1]
    assert done.phase == "merged" and done.usage["batches"] == 1
    assert gateway.sizes("audit_1") == gateway.sizes("audit_2") == [2, 2]
    for _, _, payload in gateway.calls:
        if "repair_hints" in payload:
            assert payload["repair_hints"] == {s["id"]: [s["id"]] for s in payload["sources"]}
    with Session(case[0]) as db:
        rows = db.scalars(select(records.BatchRecord).filter_by(stage="repair")).all()
        assert len({r.candidate_digest for r in rows}) == 3
        assert all(r.repair_round == 1 and r.role == "primary" for r in rows)


def test_four_way_wave_survives_one_split(kb, historical_caps):
    barrier = Barrier(4, timeout=15)

    class Four(Adaptive):
        def result(self, stage, keys, answer):
            if stage.startswith("inv_") and len(keys) in (8, 2):
                barrier.wait()
            return super().result(stage, keys, answer)

    gateway = Four("inv_1", 8)
    assert analyze(scenario(kb, 10), gateway).phase == "merged"
    assert sorted(gateway.sizes("inv_1")) == [2, 4, 4, 8]
    assert sorted(gateway.sizes("inv_2")) == [2, 8]


def test_failed_wave_retains_three_successful_siblings(kb, historical_caps):
    from test_phase2_checkpoints import Crash

    class Interrupted(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "inv_1" and len(keys) == 4:
                raise Crash
            return super().result(stage, keys, answer)

    case = scenario(kb, 10)
    with pytest.raises(Crash):
        analyze(case, Interrupted("inv_1", 8))
    with Session(case[0]) as db, db.begin():
        run = db.get(Run, case[2].run_id)
        records.reconcile(db, run, ack=True)
    gateway = Adaptive("inv_1", 8)
    assert analyze(case, gateway).phase == "merged"
    assert gateway.sizes("inv_1") == [4, 4] and not gateway.sizes("inv_2")
    assert not gateway.sizes("extract")


def test_split_parent_does_not_poison_budget_version(kb):
    case = scenario(kb, 2)
    done = analyze(case, Adaptive())
    with Session(case[0]) as db:
        parent = db.scalars(
            select(records.BatchRecord).filter_by(stage="extract", state="rejected")
        ).one()
        assert parent.result == {} and parent.checksum == records.digest({})
        (marker,) = parent.attempts
        assert marker["outcome"] == "split" and marker["reason"] == "finish_length"
        assert not marker.get("budget_error")
        assert (
            budget_ledger.concept_failed_version(db, done.project_id, done.task_id, done.run_id)
            is None
        )


def test_real_usage_overrun_still_poison_budget_version(kb):
    class Overrun(Adaptive):
        def result(self, stage, keys, answer):
            return synthesis.Answer(
                {"oversize": "x" * 70000}, dict(prompt_tokens=5, completion_tokens=12001)
            )

    case = scenario(kb, 2)
    gateway = Overrun()
    done = analyze(case, gateway)
    assert gateway.sizes("extract") == [2] and "预算" in done.blocker
    with Session(case[0]) as db:
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        assert row.attempts[-1]["budget_error"]
        assert (
            budget_ledger.concept_failed_version(db, done.project_id, done.task_id, done.run_id)
            == row.attempts[-1]["version"]
        )


def test_split_child_requires_new_reservation(kb):
    case = scenario(kb, 2)
    analyze(case, Adaptive())
    with Session(case[0]) as db:
        reservations = [
            r for r in db.scalars(select(budget_ledger._Reservation)) if r.reserved.get("batches")
        ]
        assert len({r.request_id for r in reservations}) == 3
        assert all(
            r.reserved["rounds"] == 1 and r.reserved["output_tokens"] == 12000 and r.settled_at
            for r in reservations
        )


@pytest.mark.parametrize("allocation", [1, 2])
def test_batch_limit_between_children_resumes_exact_tree(kb, allocation):
    from test_phase2_checkpoints import jobs_for

    from semantica_agent.modules.jobs.usecases import claim_job

    case = scenario(kb, 2)
    engine, settings, run = case
    settings.synthesis_map_batches_per_job = allocation
    settings.synthesis_auto_continue = True
    gateway = Adaptive()
    job = dispatch(kb[0], run, "start")
    seen = set()
    for _ in range(3):
        seen.add(job.job_id)
        done = analyze(case, gateway, job=job)
        if done.phase == "merged":
            break
        assert done.phase == "queued"
        with Session(engine) as db:
            (next_id,) = [j.job_id for j in jobs_for(db, run) if j.job_id not in seen]
        job = claim_job(engine, next_id)
    assert done.phase == "merged" and done.usage["batches"] == 3
    assert gateway.sizes("extract") == [2, 1, 1]
    assert gateway.requests[0][1] == gateway.requests[1][1] + gateway.requests[2][1]


def test_map_manifest_survives_pending_source_changes(kb):
    case = scenario(kb, 3)
    engine, settings, run = case
    settings.synthesis_map_batches_per_job = 1
    with Session(engine) as db, db.begin():
        from semantica_agent.modules.distillation import semantic_batches

        calls = semantic_batches.Calls(engine, settings, run, None)
        db.get(Run, run.run_id).config = records.configuration(
            calls.models, policy=calls.policy, partition_caps=dict(extract=2, inventory=3, audit=2)
        )
    gateway = Adaptive(size=4)
    first = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    assert first.phase == "blocked"
    with Session(engine) as db:
        plan = db.scalars(select(records.BatchRecord).filter_by(stage="map_plan")).one()
        assert plan.request_ids == plan.attempts == [] and plan.state == "verified"
        assert [len(root["inputs"]) for root in plan.result["roots"]] == [2, 1]
        assert plan.checksum == records.digest(plan.result)
    done = analyze(case, gateway, job=dispatch(kb[0], first, "resume"))
    assert done.phase == "merged" and gateway.sizes("extract") == [2, 1]
    with Session(engine) as db:
        assert (
            db.scalars(select(records.BatchRecord).filter_by(stage="map_plan")).one().result
            == plan.result
        )


def test_unknown_dispatch_requires_reconciliation(kb):
    class Unknown(Adaptive):
        def result(self, stage, keys, answer):
            raise TimeoutError

    case = scenario(kb, 2)
    gateway = Unknown()
    done = analyze(case, gateway)
    assert done.phase == "blocked" and gateway.sizes("extract") == [2]
    with Session(case[0]) as db:
        assert records.uncertain_summary(db, done)[0] == 1
        with pytest.raises(AppError, match=".*") as err:
            records.reconcile(db, done, ack=False)
        assert err.value.code == "SYNTHESIS_USAGE_UNCERTAIN"


def test_pending_pause_prevents_child_dispatch(kb):
    from test_synthesis_control import command, post

    case = scenario(kb, 2)
    job = dispatch(kb[0], case[2], "start")
    barrier = Barrier(2, timeout=10)

    class Pause(Adaptive):
        def result(self, stage, keys, answer):
            if stage.startswith("inv_"):
                barrier.wait()
                if stage == "inv_1":
                    response = post(
                        kb[0], case[2], "pause", command(job.payload["version"], "pause")
                    )
                    assert response.json()["data"]["phase"] == "pausing"
            return super().result(stage, keys, answer)

    gateway = Pause("inv_1")
    with pytest.raises(synthesis_worker.Paused):
        analyze(case, gateway, job=job)
    assert gateway.sizes("inv_1") == [2]
    with Session(case[0]) as db:
        rows = {r.stage: r for r in db.scalars(select(records.BatchRecord))}
        assert (
            rows["inv_1"].attempts[-1]["outcome"] == "split" and rows["inv_2"].state == "verified"
        )


class Restricted(Adaptive):
    def __init__(self, columns=("PrivateColumn",)):
        super().__init__()
        self.columns = columns

    def result(self, stage, keys, answer):
        if stage == "extract" and len(keys) == 2:
            return synthesis.Answer(
                dict(physical_evidence=[dict(dimensions=list(self.columns))], padding="x" * 70000),
                dict(prompt_tokens=21, completion_tokens=30),
            )
        return answer


def private_case(kb):
    return scenario(kb, 2, tails=["非测试单 PrivateColumn"] * 2)


def distinct_columns(kb, count=2, *, aggregate=False):
    # Wave E permits a name in its own source. Read the frozen order, since doc ids vary.
    names = [f"PrivateColumn{i}" for i in range(count)]
    tails = [f"SUM({name})" if aggregate else name for name in names]
    case = scenario(kb, count, tails=tails)
    engine, settings, run = case
    ordered = [
        next(name for name in names if name in source["text"])
        for source in semantic_pipeline._inputs(engine, settings, run, run.user_id)
    ]
    assert sorted(ordered) == names
    return case, ordered


@pytest.mark.parametrize("supported", [False, True])
def test_rejected_child_identifier_demotes_earlier_success(kb, supported):
    if supported:
        case, column = private_case(kb), "PrivateColumn"
    else:
        case, (_, column) = distinct_columns(kb)

    class Late(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract" and len(keys) == 1:
                if keys[0] == self.requests[0][1][0]:
                    answer["claims"][0]["rule"]["assertion"] += " " + column
                    return answer
                return dict(physical_evidence=[dict(dimensions=[column])])
            return super().result(stage, keys, answer)

    gateway = Late()
    assert analyze(case, gateway).phase == "blocked"
    with Session(case[0]) as db:
        earlier = db.get(Evidence, (case[2].run_id, gateway.requests[0][1][0]))
        if supported:
            assert earlier.status == "MERGED" and gateway.sizes("inv_1") == [1]
        else:
            assert earlier.status == "PENDING" and "PHYSICAL_LEAK" in earlier.reason
            assert not gateway.sizes("inv_1")


def test_rejected_parent_identifier_survives_split(kb):
    case = private_case(kb)
    gateway = Restricted()
    assert analyze(case, gateway).phase == "merged"
    assert gateway.sizes("extract") == [2, 1, 1]
    with Session(case[0]) as db:
        parent = db.scalars(
            select(records.BatchRecord).filter_by(stage="extract", state="rejected")
        ).one()
        assert parent.attempts[0]["restricted_identifiers"] == ["PrivateColumn"]
        assert parent.attempts[0]["reason"] == "content_bytes"
        receipt = db.scalar(
            select(budget_ledger._Reservation).filter_by(
                request_id=parent.request_ids[0] + "/model/1"
            )
        )
        assert receipt.actual["output_tokens"] == 30 and receipt.actual["input_tokens"] == 21


def reanalyze_split(client, case, parent, action):
    from test_synthesis_control import command, post

    from semantica_agent.modules.jobs.usecases import claim_job

    engine, settings, run = case
    assert parent.run_id == run.run_id
    response = post(client, parent, "reanalyze", command(parent.version, action))
    assert response.status_code == 200, response.text
    child = response.json()["data"]
    gateway = Adaptive()
    done = semantic_pipeline.analyze(
        engine,
        settings,
        child["synthesis_run_id"],
        client=gateway,
        job=claim_job(engine, child["job_id"]),
    )
    return done, gateway


@pytest.mark.parametrize("leak_at", (0, 1))
def test_reanalysis_reextracts_only_disclosure_failed_split_child(kb, leak_at):
    class Leaking(Restricted):
        def result(self, stage, keys, answer):
            if stage == "extract" and keys == [self.requests[0][1][leak_at]]:
                answer["claims"][0]["rule"]["assertion"] += " " + self.columns[0]
            return super().result(stage, keys, answer)

    case, columns = distinct_columns(kb)
    engine, _, run = case
    parent = Leaking([columns[1 - leak_at]])
    blocked = analyze(case, parent, job=dispatch(kb[0], run, "start"))
    assert blocked.phase == "blocked"
    ids = parent.requests[0][1]
    leaking, clean = ids[leak_at], ids[1 - leak_at]
    with Session(engine) as db:
        assert "PHYSICAL_LEAK" in db.get(Evidence, (run.run_id, leaking)).reason
        assert db.get(Evidence, (run.run_id, clean)).status == "MERGED"
    done, gateway = reanalyze_split(kb[0], case, blocked, "retry")
    assert [keys for stage, keys in gateway.requests if stage == "extract"] == [[leaking]]
    assert done.phase == "merged"


def test_reanalysis_inherits_split_attempt_restrictions(kb):
    case = private_case(kb)
    engine, _, run = case
    done = analyze(case, Restricted(), job=dispatch(kb[0], run, "start"))
    child, gateway = reanalyze_split(kb[0], case, done, "reanalyze")
    assert child.phase == "merged" and not gateway.sizes("extract")
    with Session(engine) as db:
        row = db.scalars(
            select(records.BatchRecord).filter_by(
                run_id=child.run_id, state="rejected", stage="extract"
            )
        ).one()
        assert row.attempts[-1]["restricted_identifiers"] == ["PrivateColumn"]
        assert not row.request_ids


@pytest.mark.parametrize("stage", ["extract", "inv_1", "audit_2"])
def test_singleton_capacity_failure_remains_pending(kb, stage):
    case = scenario(kb, 1)
    gateway = Adaptive(stage, 1)
    assert analyze(case, gateway).phase == "blocked"
    assert gateway.sizes(stage) == [1]
    with Session(case[0]) as db:
        evidence = db.scalars(select(Evidence)).one()
        assert evidence.status == "PENDING" and not evidence.rules
        row = db.scalars(select(records.BatchRecord).filter_by(stage=stage)).one()
        assert row.attempts[-1]["outcome"] == "terminal_invalid"
        assert not row.attempts[-1].get("budget_error")


@pytest.mark.parametrize(
    "field", ["inputs", "children", "node_digest", "manifest_checksum", "manifest_inputs"]
)
def test_corrupt_checkpoint_blocks_resume_before_dispatch(kb, field):
    case = scenario(kb, 2)
    engine, settings, run = case
    settings.synthesis_map_batches_per_job = 1
    first = analyze(case, Adaptive(), job=dispatch(kb[0], run, "start"))
    assert first.phase == "blocked"
    with Session(engine) as db, db.begin():
        stage = "map_plan" if field.startswith("manifest") else "extract"
        row = db.scalars(select(records.BatchRecord).filter_by(stage=stage)).one()
        if field.endswith("inputs"):
            row.inputs = row.inputs[::-1]
        elif field == "manifest_checksum":
            row.checksum = "0" * 64
        else:
            row.attempts = [{**row.attempts[-1], field: [] if field == "children" else "0" * 64}]
    gateway = Adaptive()
    with pytest.raises(AppError) as err:
        analyze(case, gateway, job=dispatch(kb[0], first, "resume"))
    assert err.value.code == "SYNTHESIS_UNRESOLVED" and not gateway.requests


@pytest.mark.parametrize("reason", ["wire_bytes", "finish_length", "usage_overrun"])
def test_http_capacity_respects_usage_and_legacy_hard_limit(monkeypatch, reason):
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    from semantica_agent.modules.distillation import investigation

    conn = MagicMock()
    response = MagicMock(status=200)
    conn.getresponse.return_value = nullcontext(response)
    monkeypatch.setattr("http.client.HTTPSConnection", lambda *args, **kw: conn)
    usage = dict(prompt_tokens=4, completion_tokens=11 if reason == "usage_overrun" else 8)
    response.read.return_value = json.dumps(
        dict(choices=[dict(finish_reason="length")], usage=usage)
    ).encode()
    request = b'{"max_tokens":10}'
    for split in (False, True):
        ledger = MagicMock()
        ledger.reserve.return_value = 1
        attempt = synthesis.Attempt("id", ledger)
        client = investigation.HttpInvestigator(
            attempt, split_capacity=split, wire_limit=8 if reason == "wire_bytes" else 1024
        )
        recoverable = split and reason != "usage_overrun"
        error = synthesis.OutputCapacityError if recoverable else synthesis.ResponseBudgetError
        with pytest.raises(error) as err, attempt.model(1, len(request), 10, 1, fail_version=7):
            client.complete(
                base_url="https://example.invalid",
                model="gateway",
                api_key="",
                request=request,
                timeout=1,
            )
        settlement = ledger.settle.call_args.kwargs
        if recoverable:
            assert not isinstance(err.value, BudgetError) and err.value.reason == reason
            assert settlement["fail_version"] is None
            if reason == "wire_bytes":
                assert settlement == {"fail_version": None}
            else:
                assert (settlement["input_tokens"], settlement["output_tokens"]) == (4, 8)
        else:
            assert settlement["fail_version"] == 7


def test_unknown_capacity_retains_full_reservation(kb):
    case = scenario(kb, 1)
    done = analyze(case, Adaptive(size=1))
    with Session(case[0]) as db:
        receipt = db.scalars(select(budget_ledger._Reservation)).one()
        assert receipt.status == "unknown" and not receipt.actual
        assert done.usage["unknown"] >= 1
        for field in ("input_tokens", "output_tokens"):
            assert done.usage[field] == receipt.reserved[field] > 0


class Echo(Restricted):
    def result(self, stage, keys, answer):
        if stage == "extract":
            answer["claims"][0]["rule"]["assertion"] += " " + " ".join(self.columns)
        return answer


def prior_public_echo(kb):
    case, names = distinct_columns(kb, 4)
    # Each child of the second batch must echo a name owned by its sibling.
    columns = sorted(names[2:])
    engine, settings, run = case
    settings.synthesis_map_batches_per_job = 1
    calls = semantic_batches.Calls(engine, settings, run, None)
    with Session(engine) as db, db.begin():
        db.get(Run, run.run_id).config = records.configuration(
            calls.models, policy=calls.policy, partition_caps=dict(extract=2, inventory=3, audit=2)
        )
    gateway = Echo(columns)
    first = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    key = (run.run_id, gateway.requests[0][1][0])
    with Session(engine) as db:
        assert db.get(Evidence, key).status == "VERIFIED"
    return case, key, columns, dispatch(kb[0], first, "resume")


@pytest.mark.parametrize(
    "failure", ["length", "overrun", "truncated", "bad_usage", "content_filter", "negative_tokens"]
)
def test_http_finish_length_and_usage_overrun_harvest_complete_json_identifiers(
    kb, monkeypatch, failure
):
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    case, key, columns, job = prior_public_echo(kb)
    conn = MagicMock()
    response = MagicMock(status=200)
    conn.getresponse.return_value = nullcontext(response)
    for scheme in ("HTTP", "HTTPS"):
        monkeypatch.setattr(f"http.client.{scheme}Connection", lambda *args, **kw: conn)
    content = json.dumps(dict(physical_evidence=[dict(dimensions=columns)]))
    if failure == "truncated":
        content = content[:-1]
    finish = (
        "content_filter"
        if failure == "content_filter"
        else "stop"
        if failure in ("bad_usage", "negative_tokens")
        else "length"
    )
    usage = (
        []
        if failure == "bad_usage"
        else dict(
            prompt_tokens=4,
            completion_tokens=12001
            if failure == "overrun"
            else -1
            if failure == "negative_tokens"
            else 8,
        )
    )
    response.read.return_value = json.dumps(
        dict(
            choices=[dict(finish_reason=finish, message=dict(content=content))],
            usage=usage,
        )
    ).encode()
    blocked = analyze(case, None, job=job)
    assert blocked.phase == "blocked"
    with Session(case[0]) as db:
        marker = (
            db.scalars(select(records.BatchRecord).filter_by(stage="extract", state="rejected"))
            .one()
            .attempts[-1]
        )
        if failure == "overrun":
            assert marker["budget_error"]
        elif failure in ("length", "truncated"):
            assert marker["reason"] == "finish_length"
        item = db.get(Evidence, key)
        if failure == "truncated":
            assert "restricted_identifiers" not in marker and item.status == "VERIFIED"
        else:
            assert marker.get("restricted_identifiers") == columns
            assert item.status == "PENDING" and "PHYSICAL_LEAK" in item.reason

    if failure == "length":
        case[1].synthesis_map_batches_per_job = 2
        child = Echo(columns)
        resumed = analyze(case, child, job=dispatch(kb[0], blocked, "child"))
        assert resumed.phase == "blocked" and not child.sizes("inv_1")
        with Session(case[0]) as db:
            assert db.get(Evidence, (key[0], child.requests[0][1][0])).status == "PENDING"


@pytest.mark.parametrize("count", (0, 1, 2))
def test_credential_app_error_exit_scrubs_prior_verified_leak_durably(kb, count):
    class MissingKey(Restricted):
        def result(self, stage, keys, answer):
            if len(keys) == 1:
                raise AppError(status_code=412, code="CREDENTIAL_NOT_BOUND", message="missing")
            return super().result(stage, keys, answer)

    case, key, columns, job = prior_public_echo(kb)
    case[1].synthesis_map_batches_per_job = 2
    with pytest.raises(AppError) as err:
        analyze(case, MissingKey(columns[:count]), job=job)
    assert err.value.code == "CREDENTIAL_NOT_BOUND"
    with Session(case[0]) as db:
        item = db.get(Evidence, key)
        if count:
            assert item.status == "PENDING" and not item.rules and "PHYSICAL_LEAK" in item.reason
        else:
            assert item.status == "VERIFIED"


class LeftFails(Adaptive):
    def result(self, stage, keys, answer):
        if stage == "extract" and keys[0] == self.requests[0][1][0]:
            raise synthesis.OutputCapacityError("wire_bytes")
        return answer


def test_persistent_terminal_singleton_does_not_starve_sibling(kb):
    case = scenario(kb, 2)
    case[1].synthesis_map_batches_per_job = 1
    gateway = LeftFails()
    live = case[2]
    for action in ("parent", "left", "right"):
        live = analyze(case, gateway, job=dispatch(kb[0], live, action))
        assert live.phase == "blocked"
    left, right = gateway.requests[0][1]
    assert [k for stage, k in gateway.requests if stage == "extract"] == [
        [left, right],
        [left],
        [right],
    ]
    assert live.usage["batches"] == 3
    with Session(case[0]) as db:
        assert db.get(Evidence, (live.run_id, right)).status == "MERGED"


@pytest.mark.parametrize(
    "fields",
    [
        ("count_map_batch",),
        ("outcome", "children", "node_digest"),
        ("version",),
        ("fenced_dispatch",),
        ("request",),
        ("job",),
    ],
)
def test_corrupt_split_billing_metadata_fails_closed(kb, fields):
    case = scenario(kb, 2)
    case[1].synthesis_map_batches_per_job = 1
    first = analyze(case, Adaptive(), job=dispatch(kb[0], case[2], "start"))
    with Session(case[0]) as db, db.begin():
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        row.attempts = [{k: v for k, v in row.attempts[0].items() if k not in fields}]
    gateway = Adaptive()
    with pytest.raises(AppError) as err:
        analyze(case, gateway, job=dispatch(kb[0], first, "resume"))
    assert err.value.code == "SYNTHESIS_UNRESOLVED" and not gateway.requests


def test_same_job_cannot_restore_allocation_from_missing_batch_count(kb, monkeypatch):
    from test_phase2_checkpoints import Crash

    engine, settings, run = case = scenario(kb, 2)
    settings.synthesis_map_batches_per_job = 1
    job = dispatch(kb[0], run, "start")

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(semantic_pipeline, "_save", crash)
        with pytest.raises(Crash):
            analyze(case, Adaptive(), job=job)
    with Session(engine) as db, db.begin():
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        row.attempts = [{k: v for k, v in row.attempts[0].items() if k != "count_map_batch"}]
        calls = semantic_batches.Calls(engine, settings, db.get(Run, run.run_id), None, job)
        db.expunge(calls.run)
    with pytest.raises(AppError) as err:
        records.Journal(calls, job)
    assert err.value.code == "SYNTHESIS_UNRESOLVED"


@pytest.mark.parametrize("missing", ["planner", "calibration"])
def test_pre_p1b_v3_checkpoint_without_planner_fails_closed_instead_of_rebilling(kb, missing):
    engine, settings, run = case = scenario(kb, 2)
    settings.synthesis_map_batches_per_job = 1
    first = analyze(case, Adaptive(), job=dispatch(kb[0], run, "start"))
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        live.config = {k: v for k, v in live.config.items() if k != missing}
        db.delete(db.scalars(select(records.BatchRecord).filter_by(stage="map_plan")).one())
    job = dispatch(kb[0], first, "resume")
    with Session(engine) as db:
        calls = semantic_batches.Calls(engine, settings, db.get(Run, run.run_id), None, job)
    with pytest.raises(BudgetError, match="执行配置已过期，请重新分析"):
        records.Journal(calls, job)
    gateway = Adaptive()
    blocked = analyze(case, gateway, job=job)
    assert blocked.blocker == "执行配置已过期，请重新分析" and not gateway.requests


def test_unstarted_legacy_config_freezes_actual_planner_and_calibration(kb):
    engine, settings, run = scenario(kb, 1)
    calls = semantic_batches.Calls(engine, settings, run, None)
    config = records.configuration(calls.models, policy=calls.policy, partition_caps=None)
    with Session(engine) as db, db.begin():
        db.get(Run, run.run_id).config = {
            k: v for k, v in config.items() if k not in ("planner", "calibration")
        }
    records.Journal(calls, None)
    with Session(engine) as db:
        assert db.get(Run, run.run_id).config == config


def test_verified_sibling_survives_a_block_until_explicit_supplement(kb):
    from test_synthesis_control import command, post

    from semantica_agent.modules.jobs.usecases import claim_job

    class BlockRight(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "audit_1":
                answer["verdicts"][-1].update(
                    verdict="FAIL_BLOCKING",
                    defects=[dict(code="FORMULA_OR_UNIT_DRIFT", obligation_id="o1")],
                )
            return super().result(stage, keys, answer)

    case = scenario(kb, 2)
    gateway = BlockRight()
    first = analyze(case, gateway, job=dispatch(kb[0], case[2], "start"))
    left, right = gateway.requests[0][1]
    with Session(case[0]) as db:
        assert db.get(Evidence, (first.run_id, left)).status == "MERGED"
        assert db.get(Evidence, (first.run_id, right)).status == "PENDING"
    assert post(kb[0], first, body=command(first.version, "resume")).status_code == 409
    body = dict(command(first.version, "review"), decision="supplement", reason="核实订单范围")
    response = post(kb[0], first, "review", body)
    assert response.status_code == 200, response.text

    class Corrected(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract" and keys == [right]:
                answer["claims"][0]["rule"]["assertion"] = "已出票的非测试订单为有效订单"
            return super().result(stage, keys, answer)

    recovery = Corrected()
    done = analyze(case, recovery, job=claim_job(case[0], response.json()["data"]["job_id"]))
    assert done.phase == "merged", (done.blocker, done.blocker_code, recovery.requests)
    # A supplement changes the primary request for the entire target. Original blind
    # inventories stay valid, while both reviewers must audit the changed batch.
    assert sorted((op, keys) for op, keys in recovery.requests if op != "extract") == [
        (stage, [left, right]) for stage in ("audit_1", "audit_2")
    ]
    with Session(case[0]) as db:
        assert all(db.get(Evidence, (done.run_id, k)).status == "MERGED" for k in (left, right))


def test_same_job_takeover_preserves_verified_child_progress_for_continuation(kb, monkeypatch):
    from test_phase2_checkpoints import Crash, jobs_for

    from semantica_agent.modules.jobs.usecases import claim_job

    case = scenario(kb, 2)
    case[1].synthesis_map_batches_per_job = 1
    gateway = Adaptive()
    first = analyze(case, gateway, job=dispatch(kb[0], case[2], "start"))
    job = dispatch(kb[0], first, "resume")
    case[1].synthesis_auto_continue = True

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(semantic_pipeline, "_save", crash)
        with pytest.raises(Crash):
            analyze(case, gateway, job=job)
    queued = analyze(case, gateway, job=job)
    assert queued.phase == "queued" and gateway.sizes("extract") == [2, 1]
    with Session(case[0]) as db:
        (next_id,) = [
            j.job_id
            for j in jobs_for(db, first)
            if j.dedupe_key == f"{queued.run_id}:{queued.version}"
        ]
    done = analyze(case, gateway, job=claim_job(case[0], next_id))
    assert done.phase == "merged" and gateway.sizes("extract") == [2, 1, 1]


def test_invalid_merged_repair_keeps_turn_zero_success(kb, monkeypatch):
    class RepairTwo(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "audit_1" and len(keys) == 3:
                request_exception_repair(answer["verdicts"][1:])
            return super().result(stage, keys, answer)

    validate = semantic_verify.validate_primary_v2

    def reject_merged(target, sources, payload, **kwargs):
        if len(sources) == 2:
            raise ValueError
        return validate(target, sources, payload, **kwargs)

    monkeypatch.setattr(semantic_verify, "validate_primary_v2", reject_merged)
    case = scenario(kb, 3)
    gateway = RepairTwo("repair")
    done = analyze(case, gateway)
    assert gateway.sizes("repair") == [2, 1, 1]
    with Session(case[0]) as db:
        assert [db.get(Evidence, (done.run_id, k)).status for k in gateway.requests[0][1]] == [
            "MERGED",
            "PENDING",
            "PENDING",
        ]


def test_terminal_child_blocks_auto_continue_and_does_not_replay_on_resume(kb):
    case = scenario(kb, 2)
    engine, settings, run = case
    settings.synthesis_auto_continue = True
    settings.synthesis_map_batches_per_job = 2
    gateway = LeftFails()
    job = dispatch(kb[0], run, "start")
    first = analyze(case, gateway, job=job)
    assert first.phase == "blocked" and first.continuation_count == 0
    with Session(engine) as db:
        left = db.get(Evidence, (run.run_id, gateway.requests[0][1][0]))
        assert left.status == "PENDING" and left.reason == "提取未通过 · INCOMPLETE"
    resume_job = dispatch(kb[0], first, "resume")
    done = analyze(case, gateway, job=resume_job)
    assert done.phase == "blocked" and gateway.sizes("extract") == [2, 1, 1]
    with Session(engine) as db:
        assert set(db.scalars(select(Evidence.status))) == {"PENDING", "MERGED"}


def test_corrupt_first_false_batch_fails_closed(kb):
    case = scenario(kb, 2)
    case[1].synthesis_map_batches_per_job = 1
    first = analyze(case, Adaptive(), job=dispatch(kb[0], case[2], "start"))
    with Session(case[0]) as db, db.begin():
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        row.attempts = [{**row.attempts[0], "count_map_batch": False}]
    gw = Adaptive()
    with pytest.raises(AppError) as err:
        analyze(case, gw, job=dispatch(kb[0], first, "resume-bad-batch"))
    assert err.value.code == "SYNTHESIS_UNRESOLVED" and not gw.requests


def test_corrupt_stripped_inv_split_fails_closed(kb):
    case = scenario(kb, 2)
    done = analyze(case, Adaptive("inv_1"), job=dispatch(kb[0], case[2], "start-inv"))
    assert done.phase == "merged"
    with Session(case[0]) as db, db.begin():
        inv = db.scalars(
            select(records.BatchRecord).filter_by(stage="inv_1", state="rejected")
        ).one()
        inv.attempts = [
            {
                k: v
                for k, v in inv.attempts[-1].items()
                if k not in ("outcome", "children", "node_digest")
            }
        ]
        for ev in db.scalars(select(Evidence).filter_by(run_id=done.run_id)):
            ev.status, ev.rules = "PENDING", []
        run_row = db.get(Run, done.run_id)
        run_row.phase = "blocked"
        run_row.blocker = "retry"
    gw = Adaptive()
    with pytest.raises(AppError) as err:
        analyze(case, gw, job=dispatch(kb[0], done, "resume-inv"))
    assert err.value.code == "SYNTHESIS_UNRESOLVED" and not gw.sizes("inv_1")


def test_reconciled_timeout_history_permits_validation_retry(kb):
    case = scenario(kb, 2)
    engine, _, run = case

    class TimeoutOnce(Adaptive):
        timed_out = False

        def result(self, stage, keys, answer):
            if stage == "extract" and not self.timed_out:
                self.timed_out = True
                raise TimeoutError
            return answer

    first = analyze(case, TimeoutOnce(), job=dispatch(kb[0], run, "t1"))
    assert first.phase == "blocked"
    with Session(engine) as db, db.begin():
        records.reconcile(db, db.get(Run, run.run_id), ack=True)

    class InvalidOnceThenOk(Adaptive):
        bad = False

        def result(self, stage, keys, answer):
            if stage == "extract" and not self.bad:
                self.bad = True
                return {}
            return answer

    second = analyze(case, InvalidOnceThenOk(), job=dispatch(kb[0], first, "t2"))
    assert second.phase == "merged"


def test_invalid_then_budget_overrun_allows_same_config_reanalysis(kb):
    from test_synthesis_control import command, post

    from semantica_agent.modules.jobs.usecases import claim_job

    case = scenario(kb, 2)
    engine, settings, run = case

    class InvalidThenOverrun(Adaptive):
        step = 0

        def result(self, stage, keys, answer):
            if stage == "extract":
                self.step += 1
                if self.step == 1:
                    return {}
                raise synthesis.ResponseBudgetError("usage overrun")
            return answer

    blocked = analyze(case, InvalidThenOverrun(), job=dispatch(kb[0], run, "o1"))
    assert blocked.phase == "blocked"
    resp = post(kb[0], blocked, "reanalyze", command(blocked.version, "reanalyze-after-overrun"))
    assert resp.status_code == 200, resp.text
    child = resp.json()["data"]
    done = semantic_pipeline.analyze(
        engine,
        settings,
        child["synthesis_run_id"],
        client=Adaptive(),
        job=claim_job(engine, child["job_id"]),
    )
    assert done.phase == "merged"


def _synthetic_primary_tree(kb, *, leaking=(), physical_evidence=None):
    engine, settings, run = scenario(kb, 2)
    with Session(engine) as db:
        rows = [
            dict(id=r.fingerprint, anchor=r.anchor, mentions=r.mentions)
            for r in db.scalars(select(Evidence).filter_by(run_id=run.run_id))
        ]
    sources = list(semantic_pipeline._pending(engine, settings, run, run.user_id, rows))
    models = semantic_batches.platform(engine, settings)
    claims = [
        dict(
            id=f"c{i}",
            source_id=source["id"],
            quote=source["text"],
            mention_ids=[m["mention_id"] for m in source["mentions"]],
            rule=rule(
                target=run.target,
                business_domain="交易",
                effective_from=None,
                assertion="仅统计 biz_secret 订单" if i in leaking else "仅统计已出票订单",
                unit="不适用",
                precision="不适用",
                grain="不适用",
            ),
        )
        for i, source in enumerate(sources, 1)
    ]
    part = semantic_verify.BatchSemanticExtractV2(
        core_definitions=claims,
        physical_evidence=physical_evidence or [],
        source_coverage=[dict(source_id=c["source_id"], rule_ids=[c["id"]]) for c in claims],
        formulas_and_grains=[],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
    )

    class SyntheticJournal:
        calls = type("Calls", (), {"run": run, "models": models})()

        def run_node(self, spec):
            return records.CallOutcome("verified", result=part.model_dump())

    issues = {}
    restricted = {"biz_secret"}
    kept, merged = semantic_verify._primary_tree(
        SyntheticJournal(),
        sources,
        restricted,
        restricted.update,
        issues,
        packed=semantic_verify.extract_batch(run.target, sources, models[0]),
    )
    return sources, kept, merged, issues


@pytest.mark.parametrize("leaking", [(), (1,), (2,), (1, 2)])
def test_per_source_physical_leak_isolates_leaking_sibling_without_poisoning_clean_sibling(
    kb, leaking
):
    sources, kept, merged, issues = _synthetic_primary_tree(kb, leaking=leaking)
    assert kept == [s for i, s in enumerate(sources, 1) if i not in leaking]
    assert (merged is None) == (not kept)
    if kept:
        assert list(merged.grouped()) == [s["id"] for s in kept]
    assert issues == {sources[i - 1]["id"]: "核验未通过 · PHYSICAL_LEAK" for i in leaking}


def test_structural_ownership_error_still_rejects_entire_part(kb):
    (left, right), kept, merged, issues = _synthetic_primary_tree(
        kb,
        physical_evidence=[
            dict(
                candidate_id="c1",
                formula="SUM(amt)",
                formula_span="SUM(amt)",
                source_tables=["dw.tbl"],
            )
        ],
    )
    assert kept == [] and merged is None
    assert set(issues) == {left["id"], right["id"]}


def test_behavior_revision_change_blocks_started_resume_but_backfills_unstarted(kb):
    engine, settings, run = scenario(kb, 1)
    calls = semantic_batches.Calls(engine, settings, run, None)
    full_config = records.configuration(calls.models, policy=calls.policy, partition_caps=None)
    assert full_config["behavior_revision"] == semantic_verify.STAGE2_BEHAVIOR_REVISION
    with Session(engine) as db, db.begin():
        db.get(Run, run.run_id).config = {
            k: v for k, v in full_config.items() if k != "behavior_revision"
        }
    records.Journal(calls, None)
    with Session(engine) as db:
        assert db.get(Run, run.run_id).config == full_config

    case = scenario(kb, 2)
    eng2, set2, run2 = case
    set2.synthesis_map_batches_per_job = 1
    first = analyze(case, Adaptive(), job=dispatch(kb[0], run2, "start-rev"))
    with Session(eng2) as db, db.begin():
        live = db.get(Run, first.run_id)
        live.config = {**live.config, "behavior_revision": "stage2-old-v1"}
    job = dispatch(kb[0], first, "resume-rev")
    with Session(eng2) as db:
        calls2 = semantic_batches.Calls(eng2, set2, db.get(Run, first.run_id), None, job)
    with pytest.raises(BudgetError, match="执行配置已过期，请重新分析"):
        records.Journal(calls2, job)


def test_stagnant_batch_limit_wave_does_not_auto_continue(kb):
    engine, settings, run = scenario(kb, 2)
    settings.synthesis_auto_continue = True
    job = dispatch(kb[0], run, "stagnant")
    with Session(engine) as db:
        live = db.get(Run, run.run_id)
        db.expunge(live)
    done = semantic_pipeline._save(
        engine,
        settings,
        live,
        None,
        {},
        {},
        None,
        job,
        hit_batch_limit=True,
        progressed=True,
        metadata={},
    )
    assert done.phase == "blocked" and done.continuation_count == 0


@pytest.mark.parametrize(
    "mode,failure",
    [(mode, None) for mode in ("known", "same", "late", "repair", "limit", "child_limit")]
    + [("repair", BudgetError), ("repair", TimeoutError)],
)
def test_live_disclosure_attribution(kb, mode, failure):
    count = {"same": 3, "late": 4}.get(mode, 2)
    case, names = distinct_columns(kb, count, aggregate=True)
    column = names[0 if mode == "same" else -1]
    engine, settings, run = case
    leak_index = 1 if mode == "same" else 0
    limited = mode in ("limit", "child_limit")
    if limited:
        settings.synthesis_auto_continue = True
        settings.synthesis_map_batches_per_job = 1 if mode == "limit" else 2
    if mode not in ("same", "late"):
        calls = semantic_batches.Calls(engine, settings, run, None)
        config = records.configuration(calls.models, policy=calls.policy)
        if mode == "limit":
            config["partition_caps"]["extract"] = 1
        with Session(engine) as db, db.begin():
            db.get(Run, run.run_id).config = config
            db.add(
                records.BatchRecord(
                    run_id=run.run_id,
                    stage="repair",
                    digest="prior",
                    ordinal=0,
                    inputs=[],
                    state="rejected",
                    attempts=[dict(job=None, restricted_identifiers=[column])],
                )
            )

    class Disclosure(Adaptive):
        def result(self, stage, keys, answer):
            root = self.requests[0][1]
            if failure and stage == "audit_1" and len(self.sizes(stage)) == 2:
                raise failure("sibling verification failed")
            if mode == "repair" and stage == "audit_1" and len(self.sizes(stage)) == 1:
                request_exception_repair(answer["verdicts"])
            if stage == ("repair" if mode == "repair" else "extract"):
                if mode in ("late", "child_limit") and keys == root:
                    raise synthesis.OutputCapacityError("finish_length")
                for claim in answer["claims"]:
                    key = claim["source_id"]
                    if key == root[leak_index]:
                        claim["rule"]["assertion"] += " " + column
                    elif (mode == "same" and key == root[0]) or (
                        mode == "late" and key == root[-1]
                    ):
                        claim["rule"].update(statement_type="formula", formula=f"SUM({column})")
            return answer

    gateway = Disclosure()
    job = dispatch(kb[0], run, "start")
    done = analyze(case, gateway, job=job)
    assert done.phase == "blocked" and done.continuation_count == 0
    expected = {"limit": [1], "child_limit": [2, 1], "late": [4, 2, 2]}
    assert gateway.sizes("extract") == expected.get(mode, [count])
    if mode == "repair":
        assert gateway.sizes("repair") == [2]
    root = gateway.requests[0][1]
    leaking = root[leak_index]
    with Session(engine) as db:
        item = db.get(Evidence, (run.run_id, leaking))
        assert item.status == "PENDING" and item.reason == "核验未通过 · PHYSICAL_LEAK"
        assert not item.rules
        if failure:
            assert gateway.sizes("audit_1") == [2, 1]
            sibling = db.get(Evidence, (run.run_id, root[1]))
            assert sibling.status == "PENDING"
            if failure is TimeoutError:
                assert sibling.reason == "提取或独立核验不完整，请回读原文"
            else:
                assert "预算不足" in done.blocker
        elif limited:
            completed = db.scalars(
                select(records.BatchRecord).filter_by(
                    run_id=run.run_id, stage="extract", state="verified"
                )
            ).one()
            assert completed.inputs == [leaking] and completed.attempts[-1]["job"] == job.job_id
            assert records.has_durable_job_progress(db, run.run_id, job.job_id)
            assert not records.has_durable_job_progress(db, run.run_id, "other-job")
        else:
            for key in set(root) - {leaking}:
                sibling = db.get(Evidence, (run.run_id, key))
                assert sibling.status == "MERGED", sibling.reason


@pytest.mark.parametrize(
    "field,value",
    [
        (None, None),
        ("behavior_revision", None),
        ("behavior_revision", "old"),
        ("rules", None),
        ("rules", "semantic-v11"),
    ],
)
def test_started_stale_config_blocks_resume(kb, field, value):
    case = scenario(kb, 2)
    engine, settings, run = case
    settings.synthesis_map_batches_per_job = 1
    first = analyze(case, Adaptive(), job=dispatch(kb[0], run, "start"))
    job = dispatch(kb[0], first, "resume")
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        config = dict(live.config) if field else {}
        if field:
            config.pop(field)
            if value:
                config[field] = value
        live.config = config
    with Session(engine) as db:
        calls = semantic_batches.Calls(engine, settings, db.get(Run, run.run_id), None, job)
    with pytest.raises(records.StaleExecutionConfig, match="执行配置已过期，请重新分析"):
        records.Journal(calls, job)
    gateway = Adaptive()
    done = analyze(case, gateway, job=job)
    assert done.phase == "blocked" and done.blocker == "执行配置已过期，请重新分析"
    assert not gateway.requests


def test_unstarted_config_upgrades_only_revisions_and_missing_plan(kb):
    engine, settings, run = scenario(kb, 1)
    calls = semantic_batches.Calls(engine, settings, run, None)
    current = records.configuration(calls.models, policy=calls.policy)
    for field in ("models", "policy_digest", "planner", "calibration"):
        with Session(engine) as db, db.begin():
            db.get(Run, run.run_id).config = {**current, field: "changed"}
        with pytest.raises(records.StaleExecutionConfig):
            records.Journal(calls, None)
    for revisions in ({}, dict(behavior_revision="old", rules="semantic-v11")):
        with Session(engine) as db, db.begin():
            config = {
                k: v
                for k, v in current.items()
                if k not in ("planner", "calibration", "behavior_revision", "rules")
            }
            db.get(Run, run.run_id).config = {**config, **revisions}
        records.Journal(calls, None)
        with Session(engine) as db:
            assert db.get(Run, run.run_id).config == current
