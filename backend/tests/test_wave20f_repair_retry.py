import json
from hashlib import sha256

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import confirm
from test_document_snapshots import kb as kb
from test_evidence_sources import scope

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import budget_ledger, evidence_ledger, semantic_pipeline
from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run
from semantica_agent.modules.operations.models import PlatformModelConfig
from semantica_agent.semantic_audit.quarantine import stage2_reason_quarantinable


class Crash(BaseException):
    pass


def prepare(kb, count):
    client, settings = kb
    engine = client.app.state.engine
    settings.stage2_verification_protocol = "semantic_v2"
    with Session(engine) as db, db.begin():
        config = db.get(PlatformModelConfig, "default")
        config.secondary_verify_model = "second"
        budgets = settings.platform_model_budgets
        budgets["second"] = budgets[config.default_verify_model]
        for name, budget in budgets.items():
            budgets[name] = budget.model_copy(
                update=dict(
                    window=131072,
                    target_input=64000,
                    output=24000,
                    synthesis_output=12000,
                    audit_output=8000,
                )
            )

    def generate(*, lines, **kwargs):
        text = next(line["text"] for line in lines if line["line_no"] == 2)
        span = dict(section_id="sec_1", start_line=2, end_line=2)
        mention = dict(
            **span,
            normalized_term="甲类",
            triage_category="DEFINITIONAL",
            mention_role="primary_def",
            summary_claim=text,
            unresolved_terms=[],
            business_domain="域甲",
            applicable_scope="范围甲",
            effective_from=None,
            statement_type="定义",
            source_authority="self_proclaimed_official",
        )
        return dict(
            candidates=[dict(**span, term="甲类", summary=text)],
            mentions=[mention, dict(mention, summary_claim="甲类包含乙项，排除丙项。")]
            if "片段一" in text
            else [mention],
            pending_verification_items=[],
        )

    client.app.state.zone_a_migration_client.generate_structured_candidates = generate
    zone = "/api/v1/knowledge/proj_kb/zone-a"
    for label in ("一", "二")[:count]:
        text = f"# 甲类\n片段{label}：甲类包含乙项，排除丙项。x_17\n详见说明。\n"
        files = [("files", (f"{label}.md", text.encode(), "text/markdown"))]
        item = client.post(zone + "/documents", files=files).json()["data"]["items"][0]
        task = client.post(f"{zone}/migration-tasks/{item['task_id']}/run").json()["data"]
        assert task["stage"] == "staged_candidate", str(task)
        confirm(client, settings, task)
    run = evidence_ledger.discover(**scope(client), target="甲类", task_id="task")
    return engine, settings, run


def analyze(case, gateway):
    engine, settings, run = case
    return semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)


def payload(request):
    return json.loads(json.loads(request)["messages"][1]["content"])


def aliases(data):
    return {
        s["id"]: ["u1", "u2"] if "片段一" in s["rows"][0][1] else ["u1"] for s in data["sources"]
    }


class Repair:
    def __init__(self, *, persistent=False):
        self.requests = []
        self.packets = []
        self.persistent = persistent

    def sizes(self, stage):
        return [size for name, size in self.requests if name == stage]

    def complete(self, *, request, model, **kwargs):
        prompt = json.loads(request)["messages"][0]["content"]
        data = payload(request)
        if "pairs" in data:
            return dict(
                relations=[
                    dict(left_id=a, right_id=b, relation="EQUIVALENT") for a, b in data["pairs"]
                ]
            )
        sources = data["sources"]
        if "InventoryWireV3" in prompt:
            assert set(data) == {"target", "sources"}
            return dict(
                inventories=[
                    dict(
                        source_id=s["id"],
                        obligations=[
                            dict(kind="EXCEPTION", polarity="EXCLUDED", evidence=dict(lines=[2, 2]))
                        ],
                    )
                    for s in sources
                ]
            )
        if "AuditWireV3" in prompt:
            stage = "audit_2" if model == "second" else "audit_1"
            self.requests.append((stage, len(sources)))
            votes = []
            for s in sources:
                vote = dict(
                    source_id=s["id"],
                    verdict="PASS",
                    dispositions=[
                        dict(
                            obligation_id=o["id"],
                            disposition="COVERED",
                            claim_ids=[c["id"] for c in s["claims"]],
                        )
                        for o in s["own_inventory"]
                    ],
                )
                if stage == "audit_1" and len(self.sizes(stage)) == 1:
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        repair_hints=[s["id"]],
                        defects=[dict(code="EXCEPTION_OMISSION", obligation_id="o1")],
                    )
                votes.append(vote)
            return dict(verdicts=votes)
        stage = "repair" if "repair_hints" in data else "extract"
        self.requests.append((stage, len(sources)))
        if stage == "repair":
            self.packets.append(request)
        rule = dict(
            target="甲类",
            business_domain="域甲",
            applicable_scope="范围甲",
            object="甲类",
            statement_type="definition",
            assertion="甲类包含乙项，排除丙项",
            exceptions=["排除丙项"],
        )
        answer = dict(
            claims=[
                dict(source_id=k, lines=[2, 2], rule=rule, mention_ids=ids)
                for k, ids in aliases(data).items()
            ]
        )
        return self.result(stage, answer)

    def result(self, stage, answer):
        if stage == "repair" and (self.persistent or len(self.packets) == 1):
            answer["claims"][0]["mention_ids"] = []
        return answer


def test_repair_corrects_only_local_aliases_and_binds_receipts(kb):
    case = prepare(kb, 2)
    gateway = Repair()
    done = analyze(case, gateway)
    first, retry = gateway.packets
    original, corrected = payload(first), payload(retry)
    correction = corrected.pop("correction", None)
    assert correction and correction["failure_code"] == "invalid_mention_link"
    assert sorted(aliases(original).values()) == [["u1"], ["u1", "u2"]]
    assert correction["allowed_mention_aliases"] == aliases(original)
    assert corrected == original
    assert json.loads(first)["messages"][0] == json.loads(retry)["messages"][0]
    assert done.phase == "merged" and done.usage["batches"] == 1
    assert gateway.sizes("audit_1") == gateway.sizes("audit_2") == [2, 2]
    with Session(case[0]) as db:
        run = db.get(Run, done.run_id)
        row = db.scalars(select(records.BatchRecord).filter_by(stage="repair")).one()
        parent, child = row.attempts
        receipts = {r.attempt_id: r for r in db.scalars(select(budget_ledger._Reservation))}
        assert len(receipts) == done.usage["requests"]
        assert sum(r.reserved["batches"] for r in receipts.values()) == 1
        for attempt, packet in zip(row.attempts, gateway.packets, strict=True):
            receipt = receipts[attempt["request_id"]]
            assert receipt.settled_at and receipt.reserved["input_tokens"] == len(packet)
            assert not receipt.reserved["batches"]
        assert row.repair_round == 1 and run.config["repair_corrections"]
        assert child["validation_parent"] == parent["request"]
        assert child["candidate_digest"] == parent["candidate_digest"] == row.candidate_digest
        assert child["count_map_batch"] is False
        assert child["request_sha256"] == sha256(retry).hexdigest()
        assert parent["request_sha256"] == sha256(first).hexdigest()

        def validate(stage, attempts):
            records._validate_record_receipts(
                db, run, stage, row.digest, row.state, row.request_ids, attempts
            )

        validate("repair", row.attempts)
        with pytest.raises(AppError):
            validate("repair", [parent, without_lineage(child) | {"version": child["version"] + 1}])
        for patch in (
            {"validation_parent": "other"},
            {"request_sha256": parent["request_sha256"]},
            {"candidate_digest": "0" * 64},
            {"validation_digest": "0" * 64},
            {"count_map_batch": True},
        ):
            with pytest.raises(AppError):
                validate("repair", [parent, dict(child, **patch)])
        with pytest.raises(AppError):
            validate("repair", [parent, without_lineage(child)])
        with pytest.raises(AppError):
            validate("extract", row.attempts)
        row.candidate_digest = "0" * 64
        with pytest.raises(AppError):
            validate("repair", row.attempts)


def test_pending_repair_rejects_foreign_candidate(kb, monkeypatch):
    case = prepare(kb, 1)
    gateway = Repair()
    complete = records.Journal._complete

    def corrupt_parent(self, key, *args, **kwargs):
        result = complete(self, key, *args, **kwargs)
        if key[1] == "repair" and not kwargs["valid"]:
            with Session(case[0]) as db, db.begin():
                run = db.get(Run, key[0])
                row = db.get(records.BatchRecord, key)
                (parent,) = row.attempts
                assert row.state == "rejected" and parent["outcome"] == "retry_validation"
                spec = kwargs["node_spec"]
                assert records._recorded_outcome(row, spec) is None
                records._validate_record_receipts(
                    db, run, row.stage, row.digest, row.state, row.request_ids, row.attempts
                )
                for invalid in (
                    {k: v for k, v in parent.items() if k != "candidate_digest"},
                    dict(parent, candidate_digest="0" * 64),
                ):
                    row.attempts = [invalid]
                    with pytest.raises(AppError):
                        records._validate_record_receipts(
                            db, run, row.stage, row.digest, row.state, row.request_ids, row.attempts
                        )
                    with pytest.raises(AppError):
                        records._recorded_outcome(row, spec)
        return result

    def unexpected_correction(*args, **kwargs):
        pytest.fail("A foreign candidate reached request construction")

    monkeypatch.setattr(records.Journal, "_complete", corrupt_parent)
    monkeypatch.setattr(verify, "_repair_retry", unexpected_correction)
    with pytest.raises(AppError):
        analyze(case, gateway)
    assert len(gateway.packets) == 1
    with Session(case[0]) as db:
        row = db.scalars(select(records.BatchRecord).filter_by(stage="repair")).one()
        (parent,) = row.attempts
        assert parent["candidate_digest"] == "0" * 64 != row.candidate_digest


@pytest.mark.parametrize("legacy", [False, True])
def test_repair_resume_preserves_frozen_request_bytes(kb, monkeypatch, legacy):
    case = prepare(kb, 1)
    configure = records.configuration

    def historical(*args, **kwargs):
        config = configure(*args, **kwargs)
        config.pop("repair_corrections", None)
        return config

    class Interrupted(Repair):
        def result(self, stage, answer):
            if stage == "repair":
                if len(self.packets) == 2:
                    raise Crash
                if len(self.packets) == 1:
                    answer["claims"][0]["mention_ids"] = ["u99"]
                    answer["physical_evidence"] = [
                        dict(claim_index=0, formula="SUM(x_17)", evidence=dict(lines=[2, 2]))
                    ]
            return answer

    gateway = Interrupted()
    with monkeypatch.context() as old:
        if legacy:
            old.setattr(records, "configuration", historical)
        with pytest.raises(Crash):
            analyze(case, gateway)
    with Session(case[0]) as db, db.begin():
        run = db.get(Run, case[2].run_id)
        records.reconcile(db, run, ack=True)
    done = analyze(case, gateway)
    assert done.phase == "merged"
    first, interrupted, replay = gateway.packets
    assert (first == interrupted) is legacy
    assert replay == interrupted
    assert ("repair_corrections" not in done.config) is legacy
    with Session(case[0]) as db:
        row = db.scalars(select(records.BatchRecord).filter_by(stage="repair")).one()
        parent, acknowledged, replayed = row.attempts
        assert acknowledged["reconciled"]
        assert "x_17" in parent["restricted_identifiers"]
        assert "x_17" not in replayed.get("restricted_identifiers", [])
        if not legacy:
            run = db.get(Run, done.run_id)
            for checksum in (replayed["request_sha256"], parent["request_sha256"]):
                stripped = without_lineage(replayed) | {"request_sha256": checksum}
                with pytest.raises(AppError):
                    records._validate_record_receipts(
                        db,
                        run,
                        "repair",
                        row.digest,
                        row.state,
                        row.request_ids,
                        [parent, acknowledged, stripped],
                    )


def without_lineage(entry):
    return {k: v for k, v in entry.items() if not k.startswith("validation_")}


def test_terminal_invalid_repair_is_structural_after_split(kb):
    case = prepare(kb, 2)
    gateway = Repair(persistent=True)
    analyze(case, gateway)
    assert gateway.sizes("repair") == [2, 2, 1, 1, 1, 1]
    with Session(case[0]) as db:
        items = db.scalars(select(Evidence)).all()
        assert len(items) == 2
        for item in items:
            assert item.reason == "修复未通过 · INVALID_RESPONSE"
            assert item.status == "PENDING" and not stage2_reason_quarantinable(item.reason)
        rows = db.scalars(select(records.BatchRecord).filter_by(stage="repair")).all()
        assert sorted(r.attempts[-1]["outcome"] for r in rows) == [
            "split",
            "terminal_invalid",
            "terminal_invalid",
        ]
        for packet in gateway.packets[1::2]:
            data = payload(packet)
            assert data["correction"]["allowed_mention_aliases"] == aliases(data)
            assert set(aliases(data)) == set(data["defects"])


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("SUM(甲.乙)", {"甲", "乙"}),
        ("SUM(甲_17)", {"甲_17"}),
        ("SUM(t_1.count)", {"t_1", "count"}),
        ("SUM(t_1.user)", {"t_1", "user"}),
        ("SUM(`a``b`)", {"a`b"}),
        ("使用 SUM(甲.乙) 汇总", {"甲", "乙"}),
        ("使用 SUM(甲_17) + `乙`.丙 汇总", {"甲_17", "乙", "丙"}),
        ("使用 x_17 汇总", {"x_17"}),
        ("使用x_17汇总", {"x_17"}),
        ("使用 x_17 和 y_18 汇总", {"x_17", "y_18"}),
        ("使用 `甲` 和 `乙` 汇总", {"甲", "乙"}),
        ("使用 SUM(t_1.x_17) 汇总", {"t_1", "x_17"}),
        ("SELECT SUM(`甲`) FROM `s_1`.`t_1` WHERE x_2 IS NOT NULL", {"甲", "s_1", "t_1", "x_2"}),
    ],
)
def test_formula_harvest_ignores_prose_and_keywords(formula, expected):
    assert verify._physical_formula_identifiers(formula, source_text=formula) == expected


def test_oversized_repair_correction_aborts_before_corrupting_receipts(kb, monkeypatch):
    from semantica_agent.request_budget import BudgetError

    case = prepare(kb, 1)
    gateway = Repair()
    original_retry = verify._repair_retry

    def oversized(*args, **kwargs):
        raise BudgetError("repair correction exceeds input window")

    monkeypatch.setattr(verify, "_repair_retry", oversized)
    try:
        done = analyze(case, gateway)
    finally:
        monkeypatch.setattr(verify, "_repair_retry", original_retry)
    assert done.phase == "blocked"
    assert len(gateway.packets) == 1
    with Session(case[0]) as db:
        run = db.get(Run, case[2].run_id)
        row = db.scalars(select(records.BatchRecord).filter_by(stage="repair")).one()
        assert len(row.attempts) == 1 and row.state == "rejected"
        records._validate_record_receipts(
            db, run, "repair", row.digest, row.state, row.request_ids, row.attempts
        )
