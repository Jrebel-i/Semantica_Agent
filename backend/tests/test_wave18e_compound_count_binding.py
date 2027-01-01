"""Source-local descriptive counts and stored decision parity."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_wave16_stage2_binding import bind, decide

from semantica_agent.modules.distillation import synthesis_quarantine
from semantica_agent.modules.distillation.semantic_verify import BatchSemanticExtractV2
from semantica_agent.modules.distillation.synthesis_records import digest
from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim


@pytest.mark.parametrize(
    "owner,phrase,literal",
    [
        ("甲项、乙项", "内部 14 项", "项"),
        ("甲类", "内部 14 项", "内部 14 项"),
        ("甲类", "内部 14 项", "14 项"),
        ("甲类", "内部 14 项", "内部项"),
        ("甲类", "内部 14 项", "内部...项"),
        ("甲类", "共 4 类", "共4类"),
        ("甲类、乙类", "合计 5 组", "组"),
        ("甲类", "7笔", "笔"),
    ],
)
def test_descriptive_subject_binds_complete_row(owner, phrase, literal):
    source = f"| {owner} | 分类指标，{phrase} |"
    claim = Claim("definition", source, target=owner, object_name=owner, unit=phrase[-1])
    subject = owner + "的分类指标"
    assert not bind(source, claim, literal, subject=subject, polarity="NEUTRAL")
    assert not decide(source, claim, [("UNIT", "NEUTRAL", literal, subject)])


ROW = "| 甲类 | 分类指标，内部 14 项 |"
CLAIM = Claim("definition", ROW, target="甲类", object_name="甲类", unit="项")
SUBJECT = "甲类的分类指标"
DRIFT = "FORMULA_OR_UNIT_DRIFT"


def reject(source=ROW, claim=CLAIM, literal="项", subject=SUBJECT, peers=()):
    defects = bind(source, claim, literal, subject=subject, peers=peers, polarity="NEUTRAL")
    assert [d.code for d in defects] == [DRIFT]


def test_complete_second_cell_with_explicit_owner_and_compound_unit():
    claim = replace(CLAIM, assertion="分类指标，内部 14 项", unit="内部项")
    assert not bind(ROW, claim, "内部 14 项", subject=SUBJECT, polarity="NEUTRAL")


@pytest.mark.parametrize("subject", [SUBJECT, "甲类"])
@pytest.mark.parametrize(
    "change",
    [
        dict(assertion=ROW.replace("14", "15")),
        dict(assertion=ROW.replace("项", "组")),
        dict(assertion=ROW.replace(" 项", "")),
        dict(assertion=ROW.replace("分类指标，", "")),
        dict(assertion=ROW.replace("内部", "")),
        dict(assertion=ROW.replace("甲类", "乙类")),
        dict(unit="组"),
        dict(unit=""),
        dict(unit="15 项"),
        dict(defaulted_fields=("unit",)),
        dict(target="乙类"),
        dict(object_name="乙类"),
    ],
)
def test_exact_target_never_rescues_incomplete_evidence(subject, change):
    reject(claim=replace(CLAIM, **change), subject=subject)


@pytest.mark.parametrize("literal", ["15 项", "组", "外部项", "4 项", "内部 15 项"])
def test_obligation_must_describe_same_occurrence(literal):
    reject(literal=literal)


@pytest.mark.parametrize(
    "subject",
    [
        "乙类的分类指标",
        "乙类中甲类的分类指标",
        "甲类和乙类的分类指标",
        "甲类的乙类指标",
    ],
)
def test_subject_cannot_embed_or_coordinate_another_owner(subject):
    reject(subject=subject)
    assert set(decide(ROW, CLAIM, [("UNIT", "NEUTRAL", "项", subject)])) == {DRIFT}


@pytest.mark.parametrize("phrase", ["乙类有 14 项", "乙类包含 14 项"])
def test_competing_owner_in_count_clause_is_rejected(phrase):
    source = f"| 甲类 | 分类指标，{phrase} |"
    claim = replace(CLAIM, assertion=source)
    reject(source, claim)
    assert set(decide(source, claim, [("UNIT", "NEUTRAL", "项", SUBJECT)])) == {DRIFT}


def test_complete_compound_unit_with_exact_owner_survives():
    source = "| 甲类 | 分类指标，内部 14 项/组 |"
    claim = replace(CLAIM, assertion=source, unit="项/组")
    assert not bind(source, claim, "项/组", subject="甲类", polarity="NEUTRAL")
    assert not decide(source, claim, [("UNIT", "NEUTRAL", "项/组", "甲类")])


@pytest.mark.parametrize(
    "source,unit,literal",
    [
        (ROW, "部项", "内部 14 项"),
        ("| 甲类 | 分类指标，内部 14 项/组 |", "项", "项"),
        ("| 甲类 | 分类指标，内部 14 个百分点 |", "个", "个"),
    ],
)
def test_truncated_qualifiers_and_compound_suffixes_are_rejected(source, unit, literal):
    claim = replace(CLAIM, assertion=source, unit=unit)
    reject(source, claim, literal=literal)
    assert set(decide(source, claim, [("UNIT", "NEUTRAL", literal, SUBJECT)])) == {DRIFT}


@pytest.mark.parametrize("phrase", ["内部为 14 项", "内部：14 项", "内部有 14 项"])
def test_assignment_punctuation_in_single_count_survives(phrase):
    source = f"| 甲类 | 分类指标，{phrase} |"
    claim = replace(CLAIM, assertion=source)
    assert not bind(source, claim, "项", subject="甲类", polarity="NEUTRAL")
    assert not decide(source, claim, [("UNIT", "NEUTRAL", "项", "甲类")])


@pytest.mark.parametrize(
    "source",
    [
        ROW + "\n| 乙类 | 合计 5 组 |",
        ROW.replace("14 项", "14 项，合计 5 组"),
        ROW.replace("14 项", "14 项，另有五组"),
        ROW.replace("14 项", "14 项、14 项"),
        ROW.replace("14 项", "14，项"),
        ROW.replace("14 项", "14、项"),
        ROW.replace("14 项", "14 - 项"),
        ROW.replace("14 项", "14…项"),
        ROW.replace("14 项", "14.5 项"),
        ROW.replace("甲类", "甲类、乙类"),
    ],
)
def test_competing_or_disconnected_evidence(source):
    reject(source, replace(CLAIM, assertion=source))
    reject(source, replace(CLAIM, assertion=source), subject="甲类")
    assert (
        set(decide(source, replace(CLAIM, assertion=source), [("UNIT", "NEUTRAL", "项", "甲类")]))
        == {DRIFT}
    )


def test_two_linked_owners_are_ambiguous():
    peer = replace(CLAIM, target="乙类", object_name="乙类")
    codes = decide(
        ROW, CLAIM, [("UNIT", "NEUTRAL", "项", SUBJECT)], peers=(peer,), links={"0": ["0", "1"]}
    )
    assert set(codes) == {DRIFT}


def test_owner_followed_by_exact_cell_clause():
    assert not bind(ROW, CLAIM, "项", subject="甲类分类指标", polarity="NEUTRAL")


def test_competing_peer_cannot_supply_or_share_count():
    other = Claim("definition", "| 乙类 | 合计 5 组 |", target="乙类", unit="组")
    same_owner = replace(CLAIM, unit="组")
    reject(peers=(other,))
    reject(peers=(same_owner,))
    for peer in (other, same_owner):
        codes = decide(
            ROW,
            CLAIM,
            [("UNIT", "NEUTRAL", "项", SUBJECT), ("FACT", "NEUTRAL", "分类指标", "甲类")],
            peers=(peer,),
            links={"0": ["0"], "1": ["1"]},
        )
        assert set(codes) == {DRIFT}


@pytest.mark.parametrize(
    "claim",
    [
        replace(CLAIM, assertion=ROW.replace("14", "15")),
        replace(CLAIM, assertion=ROW.replace("项", "组")),
        replace(CLAIM, object_name="乙类"),
    ],
)
def test_pending_replay_reconstructs_exact_live_drift(claim):
    assert set(decide(ROW, claim, [("UNIT", "NEUTRAL", "项", SUBJECT)])) == {DRIFT}
    rule = dict(
        target=claim.target,
        object=claim.object_name,
        assertion=claim.assertion,
        unit=claim.unit,
        business_domain="甲",
        applicable_scope="甲",
        effective_from=None,
        effective_to=None,
        statement_type="definition",
        formula=None,
        precision="无",
        grain="无",
        conditions=[],
        exceptions=[],
    )
    stored = BatchSemanticExtractV2(
        core_definitions=[dict(id="甲", source_id="甲", mention_ids=["甲"], quote=ROW, rule=rule)],
        formulas_and_grains=[],
        filters_and_exclusions=[],
        intra_batch_conflicts=[],
        exceptions_and_boundaries=[],
        unresolved_subterms=[],
        source_coverage=[dict(source_id="甲", rule_ids=["甲"])],
    ).subset(["甲"])
    receipts = {}

    def record(stage, role, turn, result):
        receipts[stage, role, turn] = SimpleNamespace(
            stage=stage,
            inputs=["甲"],
            run_id="甲",
            state="verified",
            result=result,
            digest=digest(result),
            checksum=digest(result),
            candidate_digest=digest(stored),
            request_ids=[stage],
        )

    roles = [(1, "verifier_1"), (2, "verifier_2")]
    obligation = dict(
        id="甲",
        source_span=ROW,
        kind="UNIT",
        polarity="NEUTRAL",
        value_or_operator="项",
        applies_to=SUBJECT,
    )
    vote = dict(
        source_id="甲",
        verdict="PASS",
        dispositions=[dict(obligation_id="甲", disposition="COVERED", claim_ids=["甲"])],
    )
    for turn, stage in enumerate(("extract", "repair")):
        record(stage, "primary", turn, stored)
        for number, role in roles:
            record(f"audit_{number}", role, turn, dict(verdicts=[vote]))
    for number, role in roles:
        inventory = dict(source_id="甲", obligations=[obligation])
        record(f"inv_{number}", role, 0, dict(inventories=[inventory]))
    pending = SimpleNamespace(fingerprint="甲", reason="核验未通过 · " + DRIFT)
    assert synthesis_quarantine._proof(pending, receipts, roles)


def test_valid_claim_no_longer_matches_historical_drift_proof():
    rule = dict(
        target=CLAIM.target,
        object=CLAIM.object_name,
        assertion=CLAIM.assertion,
        unit=CLAIM.unit,
        business_domain="甲",
        applicable_scope="甲",
        effective_from=None,
        effective_to=None,
        statement_type="definition",
        formula=None,
        precision="无",
        grain="无",
        conditions=[],
        exceptions=[],
    )
    stored = BatchSemanticExtractV2(
        core_definitions=[dict(id="甲", source_id="甲", mention_ids=["甲"], quote=ROW, rule=rule)],
        formulas_and_grains=[],
        filters_and_exclusions=[],
        intra_batch_conflicts=[],
        exceptions_and_boundaries=[],
        unresolved_subterms=[],
        source_coverage=[dict(source_id="甲", rule_ids=["甲"])],
    ).subset(["甲"])
    receipts = {}

    def record(stage, role, turn, result):
        receipts[stage, role, turn] = SimpleNamespace(
            stage=stage,
            inputs=["甲"],
            run_id="甲",
            state="verified",
            result=result,
            digest=digest(result),
            checksum=digest(result),
            candidate_digest=digest(stored),
            request_ids=[stage],
        )

    roles = [(1, "verifier_1"), (2, "verifier_2")]
    obligation = dict(
        id="甲",
        source_span=ROW,
        kind="UNIT",
        polarity="NEUTRAL",
        value_or_operator="项",
        applies_to=SUBJECT,
    )
    vote = dict(
        source_id="甲",
        verdict="PASS",
        dispositions=[dict(obligation_id="甲", disposition="COVERED", claim_ids=["甲"])],
    )
    for turn, stage in enumerate(("extract", "repair")):
        record(stage, "primary", turn, stored)
        for number, role in roles:
            record(f"audit_{number}", role, turn, dict(verdicts=[vote]))
    for number, role in roles:
        inv = dict(inventories=[dict(source_id="甲", obligations=[obligation])])
        record(f"inv_{number}", role, 0, inv)
    pending = SimpleNamespace(fingerprint="甲", reason="核验未通过 · " + DRIFT)
    with pytest.raises(ValueError):
        synthesis_quarantine._proof(pending, receipts, roles)
