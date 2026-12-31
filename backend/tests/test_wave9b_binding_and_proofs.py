"""Stage 2 binding, receipt replay and mention correction regressions."""

import json
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_phase2_checkpoints import Crash
from test_semantic_wire_v3 import frozen_source
from test_stage2_adaptive_execution import Adaptive, analyze, request_exception_repair, scenario
from test_synthesis_checkpoints import dispatch

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import (
    evidence_ledger,
    semantic_batches,
    semantic_pipeline,
    semantic_verify,
    synthesis_quarantine,
    synthesis_records,
)
from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.grounding import structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def bind(source, claim, literal=None, kind="FORMULA", owner=None):
    item = ObligationItem(
        id="o",
        kind=kind,
        polarity="REQUIRED",
        source_span=source,
        value_or_operator=literal,
        applies_to=owner,
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, source)
    return [d.code for d in validate_semantic_binding(item, [claim], evidence)]


def test_case_fallback_requires_exact_branches():
    sql = "SUM(CASE WHEN x=1 THEN y ELSE 0 END)"
    fallback = "条件不成立时，取值为 0"
    claim = Claim("formula", sql, ("x=1", fallback), (fallback,), formula=sql)
    assert not bind(sql, claim)
    for altered in ("x=2 THEN y ELSE 0", "x=1 THEN 0 ELSE y", "x=1 THEN y ELSE 2"):
        assert bind(sql, replace(claim, formula=sql.replace("x=1 THEN y ELSE 0", altered)))
    assert bind(sql, replace(claim, conditions=(fallback, "exclude x=1")))
    wrong = fallback.replace("0", "2")
    assert bind(sql, replace(claim, conditions=(wrong,), exceptions=(wrong,)))


def test_case_order_and_unrelated_exclusion_stay_guarded():
    branches = ["WHEN a=1 THEN b", "WHEN a=2 THEN c"]
    sql = f"CASE {' '.join(branches)} ELSE 0 END"
    fallback = "条件不成立时，取值为 0"
    claim = Claim("formula", sql, (fallback,), (fallback,), formula=sql)
    assert not bind(sql, claim)
    assert bind(sql, replace(claim, formula=f"CASE {' '.join(reversed(branches))} ELSE 0 END"))
    assert bind(sql, replace(claim, exceptions=(fallback, "exclude a=1")))


def test_positive_alternative_must_still_be_asserted():
    alt = "若甲成立则采用乙"
    source = "通常采用丙；" + alt
    claim = Claim("definition", source, exceptions=(alt,))
    assert not bind(source, claim, alt, "FACT")
    for other in ("排除" + alt, "若甲成立则采用丁", "若丁成立则采用乙", "若甲成立则不采用乙"):
        assert bind(source, replace(claim, exceptions=(other,)), alt, "FACT")
    assert bind(source, replace(claim, assertion="通常采用丙"), alt, "FACT")
    scoped = "仅限甲，若乙成立，则采用丙"
    scoped_claim = Claim("definition", scoped, exceptions=("若乙成立，则采用丙",))
    assert not bind(scoped, scoped_claim, "若乙成立，则采用丙", "FACT")
    assert bind(scoped, replace(scoped_claim, assertion=scoped.replace("甲", "丁")), None, "FACT")


def test_classifier_belongs_to_the_described_count():
    source = "甲共包含14 项分组"
    claim = Claim("definition", source, target="甲")
    assert not bind(source, claim, "项", "UNIT", "分组数量")
    for altered in ("乙共包含14 项分组", "甲共包含15 项分组", "甲共包含14 类分组"):
        assert bind(source, replace(claim, assertion=altered), "项", "UNIT", "分组数量")
    assert bind("A (kg)", Claim("definition", "A (kg)", target="B", unit="kg"), "kg", "UNIT", "A")


@pytest.mark.parametrize("token", ["A_123", "A-123", "A.B123"])
def test_identifier_suffix_is_not_an_independent_quantity(token):
    source = f"标识为 {token}"
    claim = Claim("definition", source)
    assert not bind(source, claim, "123", "FACT")
    assert bind(source, replace(claim, assertion="标识为 B_123，数量 123"), "123", "FACT")
    assert bind(source + "，数量 123", claim, "123", "FACT")


@pytest.mark.parametrize("field", ["assertion", "filters", "conditions"])
def test_filter_preserves_the_call_in_its_own_field(field):
    sql = "F(x, 'a') = 1"
    claim = replace(Claim("filter", ""), **{field: sql if field == "assertion" else (sql,)})
    assert not bind(sql, claim, "F(x, 'a')")
    for altered in ("G(x, 'a') = 1", "F(y, 'a') = 1", "F(x, 'a') = 2"):
        assert bind(sql, Claim("filter", altered), "F(x, 'a')")
    assert bind(sql, Claim("definition", sql), "F(x, 'a')")


@pytest.mark.parametrize("kind", ["filter", "condition", "boundary"])
def test_placeholder_predicate_with_a_separate_annotation(kind):
    call = "F('<x>', 'a')"
    sql = f"t <= {call}"
    source = f"| {sql} | 说明(值仅示例) |"
    assert not bind(source, Claim(kind, sql), call)
    for other in ("z <= ", "t >= "):
        assert bind(source, Claim(kind, other + call), call)


def test_sql_adjacent_prose_is_not_a_second_function():
    sql = "F(x) = 1"
    source = sql + " 说明(值仅示例)"
    assert not structured_defects(source, sql)
    for altered in ("G(x) = 1", "F(y) = 1"):
        assert structured_defects(source, altered)


def test_repeated_fallback_cannot_mask_swapped_assertion():
    sql = "CASE WHEN a=1 THEN b ELSE 0 END"
    fallback = "条件不成立时，取值为 0"
    changed = sql.replace("THEN b ELSE 0", "THEN 0 ELSE b")
    assert bind(sql, Claim("formula", changed, (fallback,), (fallback,), formula=sql))


def test_compound_noun_is_not_a_conditional():
    source = "临时账户"
    assert bind(source, Claim("definition", source, exceptions=(source,)), source, "FACT")


def test_classifier_cannot_transfer_a_count_to_another_owner():
    source = "甲含14项，乙含5项"
    assert not bind(source, Claim("definition", source, target="甲"), "14项", "UNIT", "甲数量")
    assert bind(source, Claim("definition", source, target="乙"), "14项", "UNIT", "甲数量")


def test_condition_cannot_hide_a_changed_identifier():
    claim = Claim("definition", "标识为 B_123", conditions=("A_123",))
    assert bind("标识为 A_123", claim, "123", "FACT")


@pytest.mark.parametrize(
    "claim", [Claim("filter", "-F(x) > 0"), Claim("filter", "F(x)", ("F(y)",))]
)
def test_filter_cannot_change_sign_or_arguments(claim):
    assert bind("F(x)", claim, "F(x)")


@pytest.mark.parametrize("operator", ["AND", "OR", "WHERE", "&&", "||"])
def test_boolean_operand_is_not_annotation(operator):
    assert structured_defects(f"F(x) {operator} 函数(用户仅付费)", "F(x)")


class SplitRepair(Adaptive):
    def __init__(self):
        super().__init__(fail="repair", size=2)
        self.bad = set()

    def result(self, stage, keys, answer):
        if stage == "extract":
            self.bad.update(keys[:2])
        if stage in ("extract", "repair"):
            for claim in answer["claims"]:
                if claim["source_id"] in self.bad:
                    claim["rule"].update(assertion="A", exceptions=[])
        return super().result(stage, keys, answer)


def test_two_pass_votes_and_split_repair_prove_only_exact_defects(kb):
    kb[1].stage2_partial_quarantine_enabled = True
    case = engine, settings, run = scenario(kb, 3)
    gateway = SplitRepair()
    done = analyze(case, gateway, job=dispatch(kb[0], run, "first"))
    assert gateway.sizes("repair") == [2, 1, 1]
    assert gateway.sizes("audit_1") == gateway.sizes("audit_2") == [3, 2]
    with Session(engine) as db:
        rows = list(db.scalars(select(evidence_ledger.Evidence).filter_by(run_id=run.run_id)))
        failed = [row for row in rows if row.fingerprint in gateway.bad]
        assert done.phase == "merged", [(row.reason, row.status) for row in rows]
        assert len(failed) == 2 and all(row.status == "QUARANTINED" for row in failed)
        item, peer = failed
        key = item.fingerprint
        run = db.get(evidence_ledger.Run, run.run_id)
        receipts = synthesis_quarantine._receipts(db, run, {key})
        roles = [(i, f"verifier_{i}") for i in (1, 2)]
        from semantica_agent.modules.distillation.migration_verification import _reduction_sources

        text = _reduction_sources(db, run, {key})[key]
        source = dict(id=key, text=text, anchor=item.anchor, mentions=item.mentions)

        def prove():
            return synthesis_quarantine._proof(item, receipts, roles, source)

        assert prove()
        audit = receipts[key]["audit_1", "verifier_1", 1]
        saved = audit.result
        for claim_id, quote, error in (
            ("nonexistent", text, "UNKNOWN_ALIAS"),
            (None, None, "MISSING_EVIDENCE"),
            (None, "absent quote", "引文"),
        ):
            audit.result = deepcopy(saved)
            vote = next(v for v in audit.result["verdicts"] if v["source_id"] == key)
            vote.update(
                verdict="FAIL_REPAIRABLE",
                defects=[
                    dict(
                        code="EXCEPTION_OMISSION",
                        severity="SUBSTANTIVE",
                        claim_id=claim_id,
                        quote=quote,
                    )
                ],
            )
            audit.checksum = synthesis_records.digest(audit.result)
            with pytest.raises(ValueError, match=error):
                prove()
        audit.result = saved
        audit.checksum = synthesis_records.digest(saved)
        with pytest.raises(KeyError):
            missing = receipts[key].pop(("audit_2", "verifier_2", 1))
            prove()
        receipts[key]["audit_2", "verifier_2", 1] = missing
        original = item.reason
        item.reason += ", UNRESOLVED_REFERENCE"
        with pytest.raises(ValueError):
            prove()
        item.reason = original
        slot = ("repair", "primary", 1)
        repair = receipts[peer.fingerprint].pop(slot)
        with pytest.raises(KeyError):
            prove()
        receipts[peer.fingerprint][slot] = repair
        repair.candidate_digest = "tampered"
        with pytest.raises(ValueError):
            prove()


def test_corrected_extract_is_replayable_and_covers_every_alias(kb):
    engine, settings, run = scenario(kb, 1)
    source = frozen_source("A")
    source["mentions"].append(dict(mention_id="other"))
    packets = []

    class MissingMention(Adaptive):
        def complete(self, *, request, **kwargs):
            packets.append(request)
            answer = super().complete(request=request, **kwargs)
            answer["unresolved_subterms"] = [dict(source_id=source["id"], term="XYZ")]
            answer["claims"][0]["mention_ids"] = ["u1"] if len(packets) == 1 else ["u1", "u2"]
            return answer

    calls = semantic_batches.Calls(engine, settings, run, MissingMention(fail=None))
    journal = synthesis_records.Journal(calls, None)
    primary = calls.models[0]
    packed = semantic_verify.extract_batch(run.target, [source], primary, guidance=True)
    issues = {}
    _, batch = semantic_verify._primary_tree(
        journal, [source], set(), lambda _: None, issues, packed=packed
    )
    assert not issues
    assert [r.term for r in semantic_verify.substantive_unresolved_subterms(batch)] == ["XYZ"]
    assert batch.grouped()[source["id"]][0].mention_ids == ["persistent", "other"]
    first, retry = packets
    assert first == packed.generate
    messages = json.loads(retry)["messages"]
    payload = json.loads(messages[1]["content"])
    assert all(word in payload["guidance"] for word in ("FQN", "acronym", "navigation"))
    assert messages[0]["content"] == semantic_verify.PROMPTS[
        0
    ] + "\n" + semantic_verify._schema_text(semantic_verify.Stage2ExtractWireV3)
    reason = payload["correction"]["failure_code"]
    assert reason == "incomplete_mention_coverage"
    assert (
        semantic_verify._extract_retry(run.target, [source], None, primary, reason, guidance=True)
        == retry
    )
    reopened = synthesis_records.Journal(calls, None)
    _, replay = semantic_verify._primary_tree(
        reopened, [source], set(), lambda _: None, issues, packed=packed
    )
    assert replay == batch and packets == [first, retry]
    with Session(engine) as db:
        record = db.scalars(select(synthesis_records.BatchRecord).filter_by(stage="extract")).one()
        assert [a["request_sha256"] for a in record.attempts] == [
            sha256(packet).hexdigest() for packet in packets
        ]
        assert [a["count_map_batch"] for a in record.attempts] == [True, False]
        assert record.state == "verified"
        assert record.attempts[1]["validation_parent"] == record.attempts[0]["request"]
        original = record.attempts
    for field in ("validation_parent", "request_sha256"):
        with Session(engine) as db, db.begin():
            record = db.scalars(
                select(synthesis_records.BatchRecord).filter_by(stage="extract")
            ).one()
            record.attempts = [original[0], dict(original[1], **{field: "0" * 64})]
        with pytest.raises(AppError):
            semantic_verify._primary_tree(
                synthesis_records.Journal(calls, None),
                [source],
                set(),
                lambda _: None,
                {},
                packed=packed,
            )
        with Session(engine) as db, db.begin():
            record = db.scalars(
                select(synthesis_records.BatchRecord).filter_by(stage="extract")
            ).one()
            record.attempts = original
    assert packets == [first, retry]


def test_unknown_alias_corrected_send_reconciles_and_proves_quarantine(kb):
    kb[1].stage2_partial_quarantine_enabled = True
    case = engine, _, run = scenario(kb, 3)
    packets = []

    class UnknownAlias(SplitRepair):
        def complete(self, *, request, **kwargs):
            system, user = json.loads(request)["messages"]
            data = json.loads(user["content"])
            if "Stage2ExtractWireV3" not in system["content"] or "repair_hints" in data:
                return super().complete(request=request, **kwargs)
            packets.append(request)
            if len(packets) == 2:
                assert data["correction"]["failure_code"] == "unknown_alias"
                raise TimeoutError
            answer = super().complete(request=request, **kwargs)
            if len(packets) == 1:
                answer["claims"][0]["mention_ids"] = ["u999"]
            return answer

    gateway = UnknownAlias()
    first = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    assert first.phase == "blocked"
    with Session(engine) as db, db.begin():
        live = db.get(evidence_ledger.Run, run.run_id)
        sent = db.scalars(select(synthesis_records.BatchRecord).filter_by(state="sent")).one()
        assert sent.stage == "extract"
        original = sent.attempts
        for field in ("validation_parent", "request_sha256"):
            sent.attempts = [original[0], dict(original[1], **{field: "0" * 64})]
            with pytest.raises(AppError) as exc:
                synthesis_records.reconcile(db, live, ack=True)
            assert exc.value.code != "SYNTHESIS_USAGE_UNCERTAIN"
        sent.attempts = original
        with pytest.raises(AppError) as exc:
            synthesis_records.reconcile(db, live, ack=False)
        assert exc.value.code == "SYNTHESIS_USAGE_UNCERTAIN"
        synthesis_records.reconcile(db, live, ack=True)
    done = analyze(case, gateway, job=dispatch(kb[0], first, "resume"))
    assert len(packets) == 3 and packets[1] == packets[2]
    assert done.phase == "merged"
    with Session(engine) as db:
        item = db.scalars(select(evidence_ledger.Evidence).filter_by(status="QUARANTINED")).first()
        assert item is not None
        receipts = synthesis_quarantine._receipts(db, done, {item.fingerprint})
        roles = [(1, "verifier_1"), (2, "verifier_2")]
        assert synthesis_quarantine._proof(item, receipts, roles)
        record = receipts[item.fingerprint]["extract", "primary", 0]
        assert record.attempts[1]["reconciled"]
        assert record.attempts[2]["validation_parent"] == record.attempts[0]["request"]
        assert record.attempts[2]["request_sha256"] == sha256(packets[2]).hexdigest()
        # Reopening/replaying the reconciled corrected extract must pass _charged_attempts.
        charged = list(synthesis_records._charged_attempts("extract", record.attempts))
        assert [c for _, c in charged] == [True, False, False]
        # Invalid physical_evidence candidate_id in primary receipt must be rejected by _proof().
        orig_res, orig_sum = record.result, record.checksum
        bad_res = dict(
            orig_res,
            physical_evidence=[
                dict(
                    candidate_id="nonexistent_claim_id",
                    formula="SUM(x)",
                    formula_span="SUM(x)",
                    source_tables=[],
                    grain_columns=[],
                    dimensions=[],
                    filters=[],
                )
            ],
        )
        record.result = bad_res
        record.checksum = synthesis_records.digest(bad_res)
        with pytest.raises(ValueError):
            synthesis_quarantine._proof(item, receipts, roles)
        record.result, record.checksum = orig_res, orig_sum


def test_pre_wave9b_plan_and_all_request_hashes_resume(kb, monkeypatch):
    case = engine, _, _ = scenario(kb, 2)
    configure = synthesis_records.configuration
    serialize = semantic_verify.request
    hashes = set()
    dispatched = set()

    def historical_config(*args, **kwargs):
        config = configure(*args, **kwargs)
        config.pop("extract_corrections")
        config.pop("target_guidance")
        return config

    def capture(model, prompt, payload, schema, **kwargs):
        packet = serialize(model, prompt, payload, schema, **kwargs)
        if prompt in semantic_verify.PROMPTS[:4]:
            system, user = json.loads(packet)["messages"]
            assert system["content"] == prompt + "\n" + semantic_verify._schema_text(schema)
            assert '"guidance"' not in user["content"]
            hashes.add((prompt, sha256(packet).hexdigest()))
        return packet

    class Repair(Adaptive):
        def complete(self, *, request, **kwargs):
            system = json.loads(request)["messages"][0]["content"]
            prompt = system.rsplit("\n", 1)[0]
            if prompt in semantic_verify.PROMPTS[:4]:
                dispatched.add((prompt, sha256(request).hexdigest()))
            return super().complete(request=request, **kwargs)

        def result(self, stage, keys, answer):
            if stage == "audit_1" and len(self.sizes(stage)) == 1:
                request_exception_repair(answer["verdicts"])
            return answer

    def interrupt(*args, **kwargs):
        raise Crash

    monkeypatch.setattr(semantic_verify, "request", capture)
    with monkeypatch.context() as old:
        old.setattr(synthesis_records, "configuration", historical_config)
        old.setattr(semantic_pipeline, "_save", interrupt)
        with pytest.raises(Crash):
            analyze(case, Repair())
    with Session(engine) as db:
        stages = set(
            db.scalars(select(synthesis_records.BatchRecord.stage).filter_by(state="verified"))
        )
        assert {"map_plan", "extract", "audit_1", "audit_2", "repair"} <= stages
    before = hashes.copy()
    hashes.clear()
    resumed = Adaptive(fail=None)
    done = analyze(case, resumed)
    assert done.phase == "merged" and not resumed.requests
    assert "target_guidance" not in done.config and "extract_corrections" not in done.config
    assert {prompt for prompt, _ in dispatched} == set(semantic_verify.PROMPTS[:4])
    # Initial planning also sizes dummy audit requests. Resume skips those probes.
    assert dispatched <= hashes <= before
