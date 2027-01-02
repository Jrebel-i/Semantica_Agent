import json
from hashlib import sha256
from types import SimpleNamespace

import pytest
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.request_budget import ModelBudget

TARGET = "甲项"
AGG = "SUM(col_a * col_b)"
PRED = "col_c <= 'G3'"
NOTE = "标签甲(值仅示例)"
ROW = f"| {PRED} | {NOTE} |"


def test_frozen_contract():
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


def answer(source, kind, **fields):
    rule = dict(
        target=TARGET,
        business_domain="分类甲",
        applicable_scope="范围甲",
        statement_type=kind,
        assertion=source["text"],
    )
    if kind not in ("process", "skip"):
        rule["object"] = "乙项"
    rule.update(fields)
    return dict(claims=[dict(source_id=source["id"], lines=7, rule=rule)])


@pytest.mark.parametrize(
    "cache_mode", ["miss", "stale", "normalized", "bypass_extract", "bypass_repair"]
)
@pytest.mark.parametrize(
    "text,kind,fields,expected",
    [
        (
            AGG,
            "definition",
            dict(assertion=f"甲项为 {AGG}"),
            dict(statement_type="formula", formula=AGG, object="乙项"),
        ),
        (
            "SUM(col_a)",
            "process",
            {},
            dict(statement_type="formula", formula="SUM(col_a)", object=TARGET),
        ),
        (ROW, "filter", dict(conditions=["值仅示例"]), dict(conditions=[PRED, "值仅示例"])),
        (
            ROW,
            "filter",
            dict(assertion=f"甲项满足 {PRED}，{NOTE}", conditions=[NOTE]),
            dict(conditions=[PRED, NOTE]),
        ),
        (
            "| col_d >= 7 | 标签丙(≥80%) |",
            "filter",
            dict(conditions=["≥80%"]),
            dict(conditions=["col_d >= 7", "≥80%"]),
        ),
    ],
)
def test_both_audits_receive_normalized_candidate(
    text, kind, fields, expected, cache_mode, monkeypatch
):
    source = frozen_source(text)
    key = source["id"]
    raw = answer(source, kind, **fields)
    with monkeypatch.context() as legacy:
        legacy.setattr(wire, "_normalize_single_claim", lambda rule, source: rule)
        stale = verify.materialize_stage2_extract_v3(TARGET, [source], raw)
    explicit = answer(source, kind, **fields)
    explicit["claims"][0]["rule"].update(expected)
    canonical = verify.materialize_stage2_extract_v3(TARGET, [source], explicit)
    old_digest = verify.digest(stale.subset([key]))
    budget = ModelBudget(window=64000, output=8000, margin=500, audit_output=4000)
    models = [SimpleNamespace(model=m, window=budget, disable_thinking=False) for m in "abc"]
    obligations = {
        "verifier_1": "FACT",
        "verifier_2": "CONDITION" if kind == "filter" else "FORMULA",
    }
    stages = []
    submitted = []

    def primary(stage, packet, keys, *, validate, validate_cached, can_inherit, role, **kwargs):
        stages.append(stage)
        assert role == "primary" and kwargs["model_spec"] is models[0]
        assert json.loads(packet)["model"] == "a"
        if cache_mode == "normalized":
            result = canonical.model_dump()
            assert can_inherit(result)
            validate_cached(result)
            return result, True
        if cache_mode == f"bypass_{stage}":
            return stale.model_dump(), True
        if cache_mode == "stale":
            assert not can_inherit(stale.model_dump())
            with pytest.raises(ValueError, match="缓存候选项需重新规范化"):
                validate_cached(stale.model_dump())
        return validate(raw, set()), False

    def audit(spec):
        role = spec["role"]
        model = models[1 if role == "verifier_1" else 2]
        assert spec["model_spec"] is model
        assert json.loads(spec["request_bytes"])["model"] == model.model
        if spec["stage"].startswith("inv_"):
            obligation = dict(kind=obligations[role], polarity="REQUIRED", evidence=dict(lines=7))
            response = dict(inventories=[dict(source_id=key, obligations=[obligation])])
        else:
            submitted.append(spec)
            if spec["repair_round"] == 0:
                vote = dict(
                    verdict="FAIL_REPAIRABLE",
                    dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                    defects=[dict(code="MISSING_OBLIGATION", obligation_id="o1")],
                )
            else:
                vote = dict(
                    verdict="PASS",
                    dispositions=[
                        dict(obligation_id="o1", disposition="COVERED", claim_ids=["r1"])
                    ],
                )
            response = dict(verdicts=[dict(source_id=key, **vote)])
        return spec["validate"](response), False

    journal = SimpleNamespace(
        calls=SimpleNamespace(
            run=SimpleNamespace(target=TARGET),
            models=models,
            policy=SimpleNamespace(verifiers=[SimpleNamespace(role=r) for r in obligations]),
        ),
        run_call=primary,
        run_calls_parallel=lambda specs: [audit(s) for s in specs],
    )
    verified, issues = verify.extract(
        journal, verify.extract_batch(TARGET, [source], models[0]), {}
    )
    if cache_mode.startswith("bypass_"):
        assert not verified and key in issues
        assert stages[-1] == cache_mode.removeprefix("bypass_")
        assert len(submitted) == (2 if cache_mode == "bypass_repair" else 0)
        return
    assert not issues and key in verified
    assert stages == ["extract", "repair"]
    assert [(s["repair_round"], s["role"]) for s in submitted] == [
        (turn, role) for turn in (0, 1) for role in obligations
    ]
    for spec in submitted:
        assert spec["candidate_digest"] == verify.digest(canonical.subset([key]))
        packet = json.loads(spec["request_bytes"])
        (row,) = json.loads(packet["messages"][1]["content"])["sources"]
        assert spec["candidate_digest"] != old_digest
        (own,) = row["own_inventory"]
        assert own["kind"] == obligations[spec["role"]]
        (claim,) = row["claims"]
        rule = claim["rule"]
        assert rule["assertion"] == fields.get("assertion", text)
        assert expected.items() <= rule.items()


@pytest.mark.parametrize(
    "text,kind,fields",
    [
        (f"甲项为 {AGG}", "definition", {}),
        (f"{AGG} 甲项", "definition", {}),
        (f"{AGG}, SUM(col_c)", "definition", {}),
        (f"{AGG}; SUM(col_c)", "definition", {}),
        (f"{AGG}\nSUM(col_c)", "definition", {}),
        (f"{AGG} + SUM(col_c)", "definition", {}),
        *[
            (sql, "definition", {})
            for sql in (
                "SUM(,col_a)",
                "SUM(, col_a * col_b)",
                "SUM(*)",
                "SUM((col_a,col_b))",
                "SUM()",
                "SUM(col_a,,col_b)",
                "SUM(?)",
                "COUNT(*, col_a)",
                "SUM((SELECT col_a))",
                "SUM(AVG(col_a) OVER ())",
            )
        ],
        *[
            ("SUM(col_a)", "definition", dict(assertion=value))
            for value in (
                "SUM(col_a) * 2",
                "-SUM(col_a)",
                "AVG(col_a) /* SUM(col_a) */",
                "SUM(col_a) > 0",
                "NOT SUM(col_a)",
                "'SUM(col_a)'",
                "col_b = SUM(col_a)",
                "SUM(col_a) IS NULL",
                "SUM(col_a) AND col_b",
                "SUM(col_a) IN (1,2)",
            )
        ],
        *[
            ("| col_d >= 7 | 标签甲 |", "filter", dict(assertion=value, conditions=["标签甲"]))
            for value in (
                "col_d >= 7 + 1",
                "NOT (col_d >= 7)",
                "col_d >= 7 IS FALSE",
                "col_d >= 7 OR col_b",
                "col_d >= 7 = 1",
                "! (col_d >= 7)",
            )
        ],
        (ROW, "filter", dict(assertion="col_c < 'G3' /* col_c <= 'G3' */", conditions=[NOTE])),
        *[
            (f"| {sql} | 标签甲 |", "filter", dict(conditions=["标签甲"]))
            for sql in (
                "SUM(col_d) >= 7",
                "col_d IN (SELECT col_a)",
                "col_d = (col_a > 1)",
                "col_d = 1 OR col_a = 2",
                "col_d = ROW_NUMBER() OVER ()",
                "NOT col_d = 7",
            )
        ],
        ("SUM(col_a,)", "definition", {}),
        ("SUM(AVG(col_a))", "definition", {}),
        ("SUM(col_a /* x */)", "definition", {}),
        ("ABS(col_a)", "definition", {}),
        (AGG, "definition", dict(formula="SUM(col_c)")),
        (AGG, "formula", dict(formula="AVG(col_a)")),
        (AGG, "definition", dict(conditions=["甲"])),
        (AGG, "definition", dict(exceptions=["乙"])),
        (AGG, "skip", {}),
        ("SUM(col_a)", "process", dict(assertion="AVG(col_a)")),
        ("SUM(col_a)", "definition", dict(assertion="SUM(col_b)")),
        ("SUM(col_a)", "definition", dict(assertion="xSUM(col_a)")),
        (ROW, "filter", dict(assertion=ROW.replace("<=", "<"), conditions=[NOTE])),
        (ROW, "filter", dict(assertion=ROW.replace("G3", "G4"), conditions=[NOTE])),
        (ROW, "filter", dict(conditions=["值固定"])),
        (ROW, "filter", dict(conditions=["≥80%"])),
        (ROW, "filter", dict(conditions=[NOTE, "乙"])),
        (ROW, "filter", dict(conditions=[PRED, NOTE])),
        (ROW, "filter", dict(conditions=[])),
        (ROW, "filter", dict(conditions=[NOTE], exceptions=["甲"])),
        (ROW, "filter", dict(conditions=[NOTE], formula=PRED)),
        (ROW, "definition", dict(conditions=[NOTE])),
        (f"{ROW}\n{ROW}", "filter", dict(conditions=[NOTE])),
        (f"{ROW} 乙 |", "filter", dict(conditions=[NOTE])),
        (f"| col_c | {NOTE} |", "filter", dict(conditions=[NOTE])),
        (f"| col_c <= | {NOTE} |", "filter", dict(conditions=[NOTE])),
        (f"| {PRED} AND col_d = 1 | {NOTE} |", "filter", dict(conditions=[NOTE])),
        (f"| {PRED} | SUM(col_a) |", "filter", dict(conditions=["SUM(col_a)"])),
        (f"| {PRED} | col_d IS NULL |", "filter", dict(conditions=["col_d IS NULL"])),
        (f"| {PRED} | SELECT col_d |", "filter", dict(conditions=["SELECT col_d"])),
    ],
)
def test_unproven_claim_is_unchanged(text, kind, fields):
    source = frozen_source(text)
    raw = answer(source, kind, **fields)
    batch = verify.materialize_stage2_extract_v3(TARGET, [source], raw, validate_public=False)
    (claim,) = batch.grouped()[source["id"]]
    assert claim.rule.statement_type == kind
    assert getattr(claim.rule, "formula", None) == fields.get("formula")
    assert getattr(claim.rule, "conditions", []) == fields.get("conditions", [])


@pytest.mark.parametrize("sql", ["SUM(col_a)", AGG, "COUNT(*)", "COUNT(DISTINCT col_a)"])
def test_standalone_aggregate_in_prose(sql):
    source = frozen_source(sql)
    raw = answer(source, "definition", assertion=f"甲项：（`{sql}`），乙项。")
    batch = verify.materialize_stage2_extract_v3(TARGET, [source], raw, validate_public=False)
    (claim,) = batch.grouped()[source["id"]]
    assert claim.rule.statement_type == "formula" and claim.rule.formula == sql


@pytest.mark.parametrize("names", [[], [TARGET]])
def test_narrative_promotion_preserves_metric_names(names):
    source = frozen_source(AGG)
    raw = answer(source, "process", metric_names=names)
    batch = verify.materialize_stage2_extract_v3(TARGET, [source], raw, validate_public=False)
    (claim,) = batch.grouped()[source["id"]]
    if names:
        assert isinstance(claim.rule, wire.Narrative) and claim.rule.metric_names == names
    else:
        assert claim.rule.statement_type == "formula" and claim.rule.formula == AGG


@pytest.mark.parametrize(
    "sql",
    [
        "col_d IS NULL",
        "col_d IS NOT NULL",
        "col_d IN (1,2)",
        "col_d BETWEEN 1 AND 3",
        "col_d NOT IN (1,2)",
        "col_d NOT BETWEEN 1 AND 3",
        "col_d NOT LIKE '甲%'",
        "col_d LIKE '甲%'",
        "col_d REGEXP '甲'",
    ],
)
def test_standalone_predicate(sql):
    source = frozen_source(f"| {sql} | 标签甲 |")
    raw = answer(source, "filter", conditions=["标签甲"])
    batch = verify.materialize_stage2_extract_v3(TARGET, [source], raw, validate_public=False)
    (claim,) = batch.grouped()[source["id"]]
    assert claim.rule.conditions == [sql, "标签甲"]


@pytest.mark.parametrize(
    "text,kind,fields", [(AGG, "definition", {}), (ROW, "filter", dict(conditions=[NOTE]))]
)
def test_ambiguous_source_does_not_block_independent_source(text, kind, fields):
    first = frozen_source(text)
    second = frozen_source(text, first=8)
    raw = answer(first, kind, **fields)
    raw["claims"].append(answer(first, kind, **fields, assertion=f"甲 {text}")["claims"][0])
    raw["claims"].append(dict(answer(second, kind, **fields)["claims"][0], lines=8))
    grouped = verify.materialize_stage2_extract_v3(TARGET, [first, second], raw).grouped()
    for claim in grouped[first["id"]]:
        assert claim.rule.statement_type == kind
        assert claim.rule.conditions == fields.get("conditions", [])
    (single,) = grouped[second["id"]]
    if kind == "definition":
        assert single.rule.formula == AGG
    else:
        assert single.rule.conditions == [PRED, NOTE]


def test_fresh_whitespace_annotation_round_trips_cache_validation():
    source = frozen_source(ROW)
    raw = answer(source, "filter", conditions=[f" {NOTE} "])
    batch = verify.materialize_stage2_extract_v3(TARGET, [source], raw, validate_public=False)
    (claim,) = batch.grouped()[source["id"]]
    assert claim.rule.conditions == [PRED, NOTE]
    payload = batch.model_dump()
    verify.validate_primary_v2(
        TARGET, [source], payload, validate_public=False, reject_unnormalized=True
    )


@pytest.mark.parametrize(
    "text,kind,fields",
    [(AGG, "definition", {}), (ROW, "filter", dict(conditions=[NOTE]))],
)
def test_fresh_surviving_claim_after_unresolved_sibling_round_trips_cache_validation(
    text, kind, fields
):
    source = frozen_source(text)
    raw = answer(source, kind, **fields)
    unresolved = answer(source, "definition", assertion=f"甲 {text}")["claims"][0]
    unresolved["rule"]["business_domain"] = "未说明"
    raw["claims"].append(unresolved)
    batch = verify.materialize_stage2_extract_v3(TARGET, [source], raw, validate_public=False)
    (claim,) = batch.grouped()[source["id"]]
    if kind == "definition":
        assert claim.rule.statement_type == "formula" and claim.rule.formula == AGG
    else:
        assert claim.rule.conditions == [PRED, NOTE]
    payload = batch.model_dump()
    verify.validate_primary_v2(
        TARGET, [source], payload, validate_public=False, reject_unnormalized=True
    )


@pytest.mark.parametrize(
    "assertion",
    ["ROUND(SUM(col_a), 2)", "COALESCE(0, SUM(col_a))", "CAST(SUM(col_a) AS DECIMAL(10, 2))"],
)
def test_aggregate_nested_inside_sql_call_is_not_promoted(assertion):
    source = frozen_source("SUM(col_a)")
    raw = answer(source, "definition", assertion=assertion)
    batch = verify.materialize_stage2_extract_v3(TARGET, [source], raw, validate_public=False)
    (claim,) = batch.grouped()[source["id"]]
    assert claim.rule.statement_type == "definition" and claim.rule.formula is None
