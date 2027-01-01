import json
from hashlib import sha256

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_semantic_wire_v3 import frozen_source
from test_wave20f_repair_retry import Crash, Repair, analyze, payload, prepare, without_lineage

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_ledger import Run


def test_stage2_frozen_bytes():
    assert (verify.PROTOCOL_V3, verify.RULES_V3, verify.STAGE2_BEHAVIOR_REVISION) == (
        "verify-v3",
        "semantic-v15",
        "stage2-ossie-v1",
    )
    assert [sha256(p.encode()).hexdigest() for p in (*verify.PROMPTS, verify.STRICT_INVENTORY)] == [
        "c23428662ada93c31f7ae0f27c0c22ee6e0bcaa94e901d62ed015534247e8956",
        "b1590dbc65d169bb3d1714f886c3551b8edd358e698beb8e4bd35b3b26127bed",
        "44eab6253b8f0be7279bdf96a3279a763d3f16fe6457c895e0d3b4fefd333e53",
        "e509446155aa7249a303e10d69c4cb63c86cd35a57c853bf2868df4292bbbdab",
        "634243c2bf51aba03d7297b1d6b914a5dfbc41a19487428e88ad791723e46f91",
        "b25212d7082342e18a4987a62d71d898d58f601164460945b50faea23aa9bd82",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("按甲汇总 x_17", {"x_17"}),
        ("按甲汇总 `x_17`", {"x_17"}),
        ("按甲汇总 `a``b`", {"a`b"}),
        ("按甲汇总 x_17。", {"x_17"}),
        ("按乙计数 y_18", {"y_18"}),
        ("SELECT x_17 AS y_18", {"x_17"}),
        ("SELECT 甲乙 x_17", {"甲乙"}),
        ("甲乙 AS x_17", {"甲乙"}),
        ("`甲乙` x_17", {"甲乙"}),
        ("SUM(甲.x_17) + SUM(`a``b`)", {"甲", "x_17", "a`b"}),
    ],
)
def test_summary_operand_and_sql_aliases(text, expected):
    assert verify._physical_formula_identifiers(text, source_text=text) == expected


def test_projection_fragment_uses_source_sql():
    assert verify._physical_formula_identifiers("甲乙 x_17", source_text="SELECT 甲乙 x_17") == {
        "甲乙"
    }


def test_summary_operand_must_be_local():
    assert not verify._physical_formula_identifiers("按甲汇总 x_17", source_text="按甲汇总 x_172")


def test_fenced_sql_projection_preserves_physical_column_isolation():
    fenced = "```sql\nSELECT 甲乙 x_17 FROM t_1\n```"
    assert verify._physical_formula_identifiers("甲乙 x_17", source_text=fenced) == {"甲乙"}
    sql_source = frozen_source(fenced)
    other_source = frozen_source("说明文本包含未声明引用")
    answer = dict(
        claims=[
            dict(
                source_id=sql_source["id"],
                lines=[7, sql_source["anchor"]["end_line"]],
                rule=dict(
                    target="甲项",
                    business_domain="分类甲",
                    object="乙项",
                    applicable_scope="范围甲",
                    assertion="甲乙 x_17",
                    statement_type="formula",
                    formula="甲乙 x_17",
                ),
            ),
            dict(
                source_id=other_source["id"],
                lines=[7, other_source["anchor"]["end_line"]],
                rule=dict(
                    target="甲项",
                    business_domain="分类甲",
                    object="乙项",
                    applicable_scope="范围甲",
                    assertion="跨源引用 甲乙",
                    statement_type="definition",
                ),
            ),
        ],
        physical_evidence=[],
    )
    with pytest.raises(ValueError, match="PHYSICAL_LEAK|未在来源原文中出现|实体标识"):
        verify.materialize_stage2_extract_v3(
            "甲项", [sql_source, other_source], answer, validate_public=True
        )


BASE = "甲项 乙项\n= SUM(x_17)"
QUALIFIERS = ["分类甲/分类乙条件", "y_18 >= z_19", "y_18 < w_20"]
BLOCK = BASE + "\n+ " + "\n+ ".join(QUALIFIERS)


def formula_answer(text, formula, conditions):
    source = frozen_source(text)
    lines = [7, source["anchor"]["end_line"]]
    answer = dict(
        claims=[
            dict(
                source_id=source["id"],
                lines=lines,
                rule=dict(
                    target="甲项",
                    business_domain="分类甲",
                    object="乙项",
                    applicable_scope="范围甲",
                    assertion="甲项",
                    statement_type="formula",
                    formula=formula,
                    conditions=conditions,
                ),
            )
        ],
        physical_evidence=[dict(claim_index=0, formula=formula, evidence=dict(lines=lines))],
    )
    return source, answer


def test_full_assignment_proves_aggregate_and_preserves_qualifications():
    source, answer = formula_answer(BLOCK, "SUM(x_17)", QUALIFIERS)
    assert verify._grounded_formula_expression("SUM(x_17)", BLOCK)
    batch = verify.materialize_stage2_extract_v3("甲项", [source], answer, validate_public=False)
    assert batch.physical_evidence[0].formula_span == BLOCK
    assert batch.formulas_and_grains[0].rule.conditions == QUALIFIERS


@pytest.mark.parametrize(
    "suffix",
    [
        "+ y_18",
        "+ SUM(y_18)",
        "+ 10",
        "- y_18",
        "+ 乙项",
        "+ 甲项/乙项",
        "+ y_18 + 10 >= z_19",
        "+ y_18 <",
        "+ x >= y\n- y_18",
    ],
)
def test_every_continuation_must_be_a_qualification(suffix):
    for prefix in (BASE, BLOCK):
        assert not verify._grounded_formula_expression("SUM(x_17)", prefix + "\n" + suffix)


@pytest.mark.parametrize("text", ["SUM(x)\n+ y = z", "甲乙 = SUM(x)\n+ 甲乙/丙丁条件"])
def test_unproven_qualification_cannot_shorten_arithmetic(text):
    assert not verify._grounded_formula_expression("SUM(x)", text)
    source, answer = formula_answer(text, "SUM(x)", [])
    with pytest.raises(ValueError, match="物理公式不符"):
        verify.materialize_stage2_extract_v3("甲项", [source], answer, validate_public=False)


@pytest.mark.parametrize("conditions", [[], QUALIFIERS[1:], QUALIFIERS[:-1]])
def test_assignment_must_retain_every_qualification(conditions):
    source, answer = formula_answer(BLOCK, "SUM(x_17)", conditions)
    with pytest.raises(ValueError, match="物理公式不符"):
        verify.materialize_stage2_extract_v3("甲项", [source], answer, validate_public=False)


def test_unknown_normalized_mention_precedes_empty_second_claim():
    source, answer = formula_answer(BLOCK, "SUM(x_17)", QUALIFIERS)
    claim = answer["claims"][0]
    answer["claims"].append(dict(claim, rule=dict(claim["rule"], assertion="乙项")))
    normalized = wire.normalize_extract(
        wire.Stage2ExtractWireV3.model_validate(answer), wire.Stage2EvidenceIndex([source])
    )
    first, second = normalized["formulas_and_grains"]
    first["mention_ids"] = ["unknown"]
    second["mention_ids"] = []
    with pytest.raises(wire.MentionValidationError) as error:
        verify.validate_primary_v2("甲项", [source], normalized, validate_public=False)
    assert error.value.subtype == "unknown_mention_alias"


@pytest.mark.parametrize(
    ("ids", "reason", "subtype"),
    [
        ([], "invalid_mention_link", "empty_mention_list"),
        (None, "invalid_mention_link", "empty_mention_list"),
        (["u1", "u1"], "invalid_mention_link", "duplicate_mention_alias"),
        (["untrusted"], "unknown_alias", "unknown_mention_alias"),
        (["u1"], "incomplete_mention_coverage", "incomplete_mention_union"),
    ],
)
def test_bounded_repair_diagnostic(kb, ids, reason, subtype):
    class Invalid(Repair):
        def result(self, stage, answer):
            if stage == "repair" and len(self.packets) == 1:
                claim = answer["claims"][0]
                claim["mention_ids"] = ids
                if ids is None:
                    # The missing multi-mention list fails before this duplicate.
                    answer["claims"].append(dict(claim, mention_ids=["u1", "u1"]))
            return answer

    case = prepare(kb, 1)
    gateway = Invalid()
    analyze(case, gateway)
    with Session(case[0]) as db:
        row = db.scalars(select(records.BatchRecord).filter_by(stage="repair")).one()
        parent, child = row.attempts
        assert parent["error_reason"] == reason
        assert parent.get("error_subtype") == subtype
        assert "untrusted" not in json.dumps(parent)
        assert child["validation_parent"] == parent["request"]


def test_singleton_claims_require_individual_links(kb):
    class EmptySecondClaim(Repair):
        def result(self, stage, answer):
            if stage == "repair":
                for claim in answer["claims"]:
                    if claim["mention_ids"] == ["u1"]:
                        answer["claims"].append(dict(claim, mention_ids=[]))
                        break
            return answer

    gateway = EmptySecondClaim()
    analyze(prepare(kb, 2), gateway)
    constraints = dict(
        nonempty_per_claim=True,
        unique_within_claim=True,
        reuse_across_supported_claims=True,
        source_local_only=True,
        complete_union=True,
    )
    retries = [payload(p)["correction"] for p in gateway.packets if "correction" in payload(p)]
    mixed, singleton = retries
    assert mixed["mention_constraints"] == constraints
    assert list(singleton["allowed_mention_aliases"].values()) == [["u1"]]
    assert singleton["mention_constraints"] == dict(constraints, singleton_valid_example=["u1"])


@pytest.mark.parametrize(
    "reason",
    ["invalid_mention_link", "invalid_mention_ref", "unknown_alias", "incomplete_mention_coverage"],
)
def test_mention_correction_payload_by_reason(reason):
    data = dict(sources=[dict(id="s", mentions=[dict(mention_id="u1")])])
    expected = dict(failure_code=reason, instruction="i", allowed_mention_aliases={"s": ["u1"]})
    assert wire.repair_correction(data, reason, "i") == expected
    if reason == "invalid_mention_link":
        expected["mention_constraints"] = dict(
            wire.MENTION_CONSTRAINTS, singleton_valid_example=["u1"]
        )
    assert wire.repair_correction(data, reason, "i", mention_constraints=True) == expected


class FormulaMismatch(Repair):
    def result(self, stage, answer):
        if stage == "extract" and len(self.sizes(stage)) == 1:
            formula = "SUM(x_17)"
            answer["claims"][0]["rule"].update(statement_type="formula", formula=formula)
            answer["physical_evidence"] = [
                dict(claim_index=0, formula=formula, evidence=dict(lines=[2, 2]))
            ]
        return super().result(stage, answer)


def test_oversized_formula_correction_stops_before_resend(kb, monkeypatch):
    case = prepare(kb, 1)
    gateway = FormulaMismatch()
    serialize = verify.synthesis.serialize
    sizes = []

    def limited(window, model, system, data, **options):
        if data.get("correction", {}).get("failure_code") == "physical_formula_mismatch":
            original = {key: value for key, value in data.items() if key != "correction"}
            limit = len(serialize(window, model, system, original, **options))
            sizes.append((limit, len(serialize(window, model, system, data, **options))))
            window = window.model_copy(update={"target_input": limit})
        return serialize(window, model, system, data, **options)

    monkeypatch.setattr(verify.synthesis, "serialize", limited)
    assert analyze(case, gateway).phase == "blocked"
    assert sizes and all(original < corrected for original, corrected in sizes)
    assert gateway.sizes("extract") == [1]
    with Session(case[0]) as db:
        run = db.get(Run, case[2].run_id)
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        assert len(row.attempts) == 1 and row.state == "rejected"
        assert row.attempts[0]["error_reason"] == "physical_formula_mismatch"
        records._validate_record_receipts(
            db, run, row.stage, row.digest, row.state, row.request_ids, row.attempts
        )


def assert_lineage_required(db, run, row):
    attempts = row.attempts
    model = attempts[0]["model"]
    assert records.verified_request_ids(db, run, row, model) == [a["request_id"] for a in attempts]
    for index in range(1, len(attempts)):
        row.attempts = [without_lineage(a) if i == index else a for i, a in enumerate(attempts)]
        with pytest.raises(AppError):
            records.verified_request_ids(db, run, row, model)
    row.attempts = attempts


def test_formula_receipts_require_lineage_including_protocol_fallback(kb):
    case = prepare(kb, 1)
    assert analyze(case, FormulaMismatch()).phase == "merged"
    with Session(case[0]) as db:
        run = db.get(Run, case[2].run_id)
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        assert_lineage_required(db, run, row)
        parent, child = row.attempts
        token = "fallback_parent"
        checksum = sha256(b"corrected before downgrade").hexdigest()
        rejected = dict(
            child,
            request=token,
            request_id=records.request_id(run.run_id, token, row.stage),
            outcome="protocol_rejected",
            parameter="response_format",
            request_sha256=checksum,
            validation_digest=records._extract_validation_digest(parent, checksum),
            fallback_sha256=child["request_sha256"],
        )
        row.attempts = [parent, rejected, dict(child, protocol_parent=token)]
        assert_lineage_required(db, run, row)


@pytest.mark.parametrize(
    "capability", ["repair_mention_constraints", "extract_formula_corrections"]
)
def test_individual_capability_drift_blocks_resume(kb, monkeypatch, capability):
    case = prepare(kb, 1)

    class Interrupted(FormulaMismatch):
        def complete(self, **kwargs):
            if "correction" in payload(kwargs["request"]):
                raise Crash
            return super().complete(**kwargs)

    with pytest.raises(Crash):
        analyze(case, Interrupted())
    with Session(case[0]) as db, db.begin():
        records.reconcile(db, db.get(Run, case[2].run_id), ack=True)
    mapping = (
        wire.MENTION_CONSTRAINTS
        if capability == "repair_mention_constraints"
        else verify._EXTRACT_FORMULA_CORRECTIONS
    )
    monkeypatch.setitem(mapping, "changed", True)
    done = analyze(case, Repair())
    assert done.phase == "blocked" and done.blocker_code == "STALE_EXECUTION_CONFIG"


@pytest.mark.parametrize("stage", ["repair", "extract"])
@pytest.mark.parametrize("mentions", [True, False])
@pytest.mark.parametrize("formulas", [True, False])
def test_retry_bytes_survive_resume(kb, monkeypatch, stage, mentions, formulas):
    configure = records.configuration
    old_digest = "b514ce51f816e82fe9d9bfe46acfe519a6804ca3e8e08a73e76f0d4553763905"

    def legacy(*args, **kwargs):
        config = configure(*args, **kwargs)
        if not mentions:
            config.pop("repair_mention_constraints")
        if not formulas:
            config.pop("extract_formula_corrections")
        assert config["repair_corrections"] == config["extract_corrections"] == old_digest
        return config

    packets = []

    class Interrupted(FormulaMismatch if stage == "extract" else Repair):
        def complete(self, *, request, **kwargs):
            data = payload(request)
            if "Stage2ExtractWireV3" in json.loads(request)["messages"][0]["content"] and (
                ("repair_hints" in data) == (stage == "repair")
            ):
                packets.append(request)
                if len(packets) == 2:
                    raise Crash
            return super().complete(request=request, **kwargs)

    case = prepare(kb, 1)
    gateway = Interrupted()
    with monkeypatch.context() as patch:
        patch.setattr(records, "configuration", legacy)
        with pytest.raises(Crash):
            analyze(case, gateway)
    with Session(case[0]) as db, db.begin():
        records.reconcile(db, db.get(Run, case[2].run_id), ack=True)
    assert analyze(case, gateway).phase == "merged"
    first, retry, replay = packets
    assert retry == replay
    if stage == "repair":
        correction = payload(retry)["correction"]
        assert ("mention_constraints" in correction) is mentions
    elif not formulas:
        assert first == retry
    else:
        assert first != retry
        with Session(case[0]) as db:
            row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
            assert row.attempts[1]["reconciled"]
            assert_lineage_required(db, db.get(Run, case[2].run_id), row)
        correction = payload(retry)["correction"]
        assert correction["failure_code"] == "physical_formula_mismatch"
        assert correction["source_line_bounds"] == {payload(first)["sources"][0]["id"]: [2, 2]}
