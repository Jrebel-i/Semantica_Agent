import pytest
from pydantic import ValidationError

from semantica_agent.semantic_audit.contracts import (
    AuditDefect,
    ObligationItem,
    SemanticAuditResponse,
    SourceObligationInventory,
)
from semantica_agent.semantic_audit.grounding import (
    structured_defects,
    validate_public_content,
    validate_quote,
)
from semantica_agent.semantic_audit.policy import evaluate_quorum


def audit(verdict="PASS", **kwargs):
    return SemanticAuditResponse(verdicts=[dict(source_id="a", verdict=verdict, **kwargs)])


def test_quorum_never_ignores_an_independent_verifier():
    advice = AuditDefect(code="WORDING_VARIATION", severity="ADVISORY")
    votes = {1: audit(defects=[advice])}

    def decision():
        return evaluate_quorum(["a"], votes, required_verifiers=(1, 2))

    assert decision().blocking_source_ids == {"a"}
    votes[2] = audit("INCOMPLETE")
    assert decision().blocking_source_ids == {"a"}
    votes[2] = audit()
    assert decision().accepted_source_ids == {"a"}
    votes[2] = audit("FAIL_REPAIRABLE", repair_hints=["补齐条件"])
    assert decision().repair_hints_by_source["a"] == ["补齐条件"]
    votes[1] = audit("FAIL_BLOCKING")
    assert decision().blocking_source_ids == {"a"}
    with pytest.raises(ValidationError):
        audit(extra=True)
    with pytest.raises(ValidationError):
        AuditDefect(code="NEGATION_INVERSION", severity="ADVISORY")


@pytest.mark.parametrize("status", [None, "MISSING", "DISTORTED"])
def test_pass_cannot_override_blind_obligations(status):
    inventory = SourceObligationInventory(
        source_id="a",
        obligations=[
            ObligationItem(id="o", kind="EXCEPTION", polarity="EXCLUDED", source_span="测试单除外")
        ],
    )
    rows = [dict(obligation_id="o", disposition=status)] if status else []
    result = evaluate_quorum(
        ["a"],
        {1: audit(dispositions=rows)},
        required_verifiers=(1,),
        inventories_by_verifier={1: [inventory]},
    )
    assert result.repairable_source_ids == {"a"}
    assert result.defects_by_source["a"][0].severity == "SUBSTANTIVE"


@pytest.mark.parametrize(
    "text,changed",
    [
        ("金额 > 100", "金额 >= 100"),
        ("x NOT IN (1)", "x IN (1)"),
        ("SUM(x)", "AVG(x)"),
        ("比例 < 5%", "比例 < 5"),
        ("2026-01-01 至 2026-02-01", "2026-01-01"),
    ],
)
def test_explicit_drift(text, changed):
    assert structured_defects(text, changed)
    assert not structured_defects(text, text)
    validate_quote({"text": text}, text)
    with pytest.raises(ValueError):
        validate_quote({"text": text}, changed + "!")


def test_many_to_many_links_and_exact_frozen_coverage():
    from test_semantic_pipeline import reply

    from semantica_agent.modules.distillation.evidence_identity import evidence_fingerprint
    from semantica_agent.modules.distillation.semantic_verify import validate_primary_v2

    anchor = dict(
        project_id="p",
        doc_id="a",
        version_id="v",
        parser_version="1",
        section_id="s",
        start_line=1,
        end_line=1,
    )
    text = "有效订单须出票，测试单除外。"
    source = dict(
        id=evidence_fingerprint(anchor, text),
        anchor=anchor,
        text=text,
        mentions=[dict(mention_id=m) for m in ["m1", "m2"]],
    )
    answer = reply(dict(sources=[source]))
    first = answer["core_definitions"][0]
    first["mention_ids"] = ["m1", "m2"]
    first["rule"]["assertion"] = "排除测试单后的出票订单"
    second = dict(first, id="r1", mention_ids=["m1"], rule=dict(first["rule"], assertion="已出票"))
    answer["core_definitions"].append(second)
    answer["source_coverage"][0]["rule_ids"].append("r1")

    def validate():
        return validate_primary_v2("有效订单", [source], answer)

    assert len(validate().core_definitions) == 2
    for ids in (["m1"], ["m2", "unknown"], []):
        first["mention_ids"] = ids
        with pytest.raises(ValueError):
            validate()
    first["mention_ids"] = ["m2"]
    second["quote"] = "伪造片段"
    with pytest.raises(ValueError):
        validate()
    second["quote"] = text
    answer["source_coverage"].clear()
    with pytest.raises(ValueError):
        validate()


def test_deterministic_defect_cannot_be_voted_away():
    defect = AuditDefect(code="TEMPORAL_DRIFT", severity="SUBSTANTIVE")
    result = evaluate_quorum(
        ["a"], {1: audit()}, required_verifiers=[1], deterministic_defects_by_source={"a": [defect]}
    )
    assert result.repairable_source_ids == {"a"}


def test_public_prose_isolated():
    import subprocess
    import sys

    from semantica_agent.semantic_audit.contracts import PhysicalEvidenceItem
    from semantica_agent.semantic_audit.grounding import physical_identifiers

    assert not validate_public_content(["仅统计已支付订单，退款除外。"])
    assert not validate_public_content(
        ["指标编码 METRIC-ORDER-FEE-001，采用 UTF-8 与 ISO-8601 格式。"]
    )
    for text in (
        "cat.db.events",
        "status = 'ok'",
        "SUM(cost)",
        "列 Ｂｉｚ＿Ｋｅｙ",
        "a - 1",
        "amount-1",
        "A-1",
        "AMOUNT-1",
        "A - 1",
        "COL_A-1",
        "METRIC-BIZ_KEY-001",
    ):
        assert validate_public_content([text], restricted_identifiers=["biz_key"])
    assert "SENSITIVE_CONTENT" in validate_public_content(
        ["毛利 = 收入 - sk-1234567890abcdef"], allow_business_equation=True
    )
    assert validate_public_content(["status = 'ok'"], allow_business_equation=True) == [
        "PHYSICAL_LEAK"
    ]
    assert not validate_public_content(["毛利 = 收入 - 成本"], allow_business_equation=True)
    bad_item = PhysicalEvidenceItem(
        candidate_id="c1",
        formula="SELECT (((",
        formula_span="SELECT (((",
        source_tables=["db.tbl"],
    )
    with pytest.raises(ValueError):
        physical_identifiers(bad_item)
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, semantica_agent.semantic_audit.grounding as g; "
            "bad = ('sqlalchemy', 'semantica_agent.modules'); "
            "assert not any(m.startswith(bad) for m in sys.modules); "
            "assert g.validate_public_content(['status = 1']) == ['PHYSICAL_LEAK']",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
