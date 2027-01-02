import json
from hashlib import sha256
from types import SimpleNamespace

import pytest
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.request_budget import ModelBudget

TARGET = "标题甲"
LINK = "[项甲](./doc_a.md)"
ROW = f"| {LINK} | CODE-001 | 角色说明甲 |"
TEXT = "项甲属于项乙；项甲适用条件甲"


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


def claim(source, kind, assertion, **fields):
    rule = dict(
        target=TARGET,
        statement_type=kind,
        assertion=assertion,
        business_domain="分类甲",
        applicable_scope="范围甲",
    )
    if kind in ("definition", "formula"):
        rule["object"] = "项乙"
    rule.update(fields)
    return dict(source_id=source["id"], lines=7, rule=rule)


def sample(kind):
    source = frozen_source(TEXT if kind == "skip" else ROW)
    parts = (
        TEXT.split("；")
        if kind == "skip"
        else ["标题甲包含项甲", "项甲编号为CODE-001", "项甲的角色为角色说明甲"]
    )
    extra = claim(source, kind, TEXT if kind == "skip" else "项甲的链接")
    return source, [extra, *(claim(source, "definition", part) for part in parts)]


def round_trip(source, claims, **fields):
    batch = verify.materialize_stage2_extract_v3(TARGET, [source], dict(claims=claims, **fields))
    assert (
        verify.validate_primary_v2(TARGET, [source], batch.model_dump(), reject_unnormalized=True)
        == batch
    )
    return batch


@pytest.mark.parametrize("kind", ["skip", "reference"])
def test_normalized_identity_matches_explicit_candidate(kind):
    source, claims = sample(kind)
    assert round_trip(source, claims) == round_trip(source, claims[1:])


@pytest.mark.parametrize("kind", ["skip", "reference"])
@pytest.mark.parametrize(
    "case", ["sole", "mention", "unique", "metric", "evidence", "unresolved_owner"]
)
def test_preserves_independent_claims(kind, case):
    source, claims = sample(kind)
    if case == "sole":
        claims = claims[:1]
    elif case == "mention":
        source["mentions"].append(dict(mention_id="m2"))
        for i, item in enumerate(claims):
            item["mention_ids"] = ["u1" if i else "u2"]
    elif case == "unique":
        claims[0]["rule"]["assertion"] += "；仅限条件乙"
    elif case == "metric":
        claims[0]["rule"]["metric_names"] = ["项丙"]
    elif case == "evidence":
        claims[0]["source_evidence_refs"] = [dict(lines=[7, 7])]
    else:
        claims[-1]["rule"]["business_domain"] = "未说明"
    batch = round_trip(source, claims)
    assert batch.core_definitions[0].rule.statement_type == kind


@pytest.mark.parametrize("kind", ["skip", "reference"])
def test_preserved_narrative_has_canonical_identity(kind):
    source, claims = sample(kind)
    expected = round_trip(source, claims[:1])
    claims[0]["rule"].update(
        target=f" {TARGET} ", applicable_scope=" 范围甲 ", business_domain=" 分类甲 "
    )
    assert round_trip(source, claims[:1]) == expected


@pytest.mark.parametrize("kind", ["skip", "reference"])
def test_other_unresolved_claim_does_not_prevent_normalization(kind):
    source, claims = sample(kind)
    claims.append(claim(source, "definition", "项丙", business_domain="未说明"))
    assert round_trip(source, claims) == round_trip(source, claims[1:])


@pytest.mark.parametrize("kind", ["skip", "reference"])
def test_negated_sibling_does_not_prove_coverage(kind):
    source, claims = sample(kind)
    claims[1]["rule"]["assertion"] = "并非" + claims[1]["rule"]["assertion"]
    if kind == "reference":
        claims[-1]["rule"]["assertion"] = "项甲不适用角色说明甲"
    assert round_trip(source, claims).core_definitions[0].rule.statement_type == kind


def test_destination_is_not_visible_cell_coverage():
    source, claims = sample("reference")
    claims[2]["rule"]["assertion"] = "[项甲](./CODE-001)"
    batch = verify.materialize_stage2_extract_v3(
        TARGET, [source], dict(claims=claims), validate_public=False
    )
    assert batch.core_definitions[0].rule.statement_type == "reference"


def test_only_surviving_claims_can_cover_other_candidates():
    source, claims = sample("reference")
    claims.insert(0, claim(source, "skip", "项甲的链接"))
    assert round_trip(source, claims) == round_trip(source, [claims[0], *claims[2:]])
    claims[0]["rule"]["assertion"] = "项甲编号为CODE-001"
    assert round_trip(source, claims) == round_trip(source, claims[2:])


def test_union_of_mentions_and_lines_survives():
    source = frozen_source(TEXT.replace("；", "\n"))
    source["mentions"].append(dict(mention_id="m2"))
    claims = [dict(claim(source, "skip", TEXT), lines=[7, 8], mention_ids=["u1", "u2"])]
    for i, part in enumerate(TEXT.split("；")):
        claims.append(
            dict(claim(source, "definition", part), lines=7 + i, mention_ids=[f"u{i + 1}"])
        )
    assert round_trip(source, claims) == round_trip(source, claims[1:])


@pytest.mark.parametrize("crossed", [False, True])
def test_single_mention_with_separate_clause_lines(crossed):
    source = frozen_source(TEXT.replace("；", "\n"))
    claims = [dict(claim(source, "skip", TEXT), lines=[7, 8])]
    for i, part in enumerate(TEXT.split("；")):
        claims.append(dict(claim(source, "definition", part), lines=8 - i if crossed else 7 + i))
    assert len(round_trip(source, claims).core_definitions) == (3 if crossed else 2)


@pytest.mark.parametrize("change", ["object", "mention", "target", "subject"])
def test_reference_cells_must_belong_to_same_owner(change):
    source, claims = sample("reference")
    if change == "mention":
        source["mentions"].append(dict(mention_id="m2"))
        for item in claims:
            item["mention_ids"] = ["u1"]
        claims[-1]["mention_ids"] = ["u2"]
    elif change == "subject":
        claims[-1]["rule"]["assertion"] = "项甲乙的角色为角色说明甲"
    else:
        claims[-1]["rule"][change] = "项丙"
    if change == "target":
        with pytest.raises(ValueError, match="目标无效"):
            verify.materialize_stage2_extract_v3(TARGET, [source], dict(claims=claims))
        return
    assert round_trip(source, claims).core_definitions[0].rule.statement_type == "reference"


def test_deduplication_exposes_single_aggregate():
    source = frozen_source("SUM(col_a)")
    items = [claim(source, kind, source["text"]) for kind in ("skip", "definition")]
    items.append(claim(source, "definition", "项丙", business_domain="未说明"))
    batch = verify.materialize_stage2_extract_v3(
        TARGET, [source], dict(claims=items), validate_public=False
    )
    assert batch.formulas_and_grains[0].rule.formula == source["text"]
    verify.validate_primary_v2(
        TARGET, [source], batch.model_dump(), validate_public=False, reject_unnormalized=True
    )


def test_same_quote_on_different_lines_is_not_coverage():
    source = frozen_source("项甲\n项甲")
    skip = claim(source, "skip", "项甲")
    definition = dict(claim(source, "definition", "项甲"), lines=8)
    assert len(round_trip(source, [skip, definition]).core_definitions) == 2


@pytest.mark.parametrize(
    "cell",
    [
        "必须采用项甲所列规则",
        "沿用项甲的定义",
        "依**赖**项甲",
        "依`赖`项甲",
        "依_赖_项甲",
        "按项甲口径",
        "遵循项甲",
        "依据项甲",
        "参考项甲",
        "参见文档甲",
        "详见文档甲",
        "依赖项乙",
        "以项乙为准",
        "继承项乙",
        "引用项乙",
        "见项乙文档",
        "[项乙](./doc_b.md)",
    ],
)
def test_dependency_or_second_link_is_preserved(cell):
    source = frozen_source(f"| {LINK} | {cell} |")
    claims = [
        claim(source, "reference", "项甲"),
        claim(source, "definition", "项甲"),
        claim(source, "definition", "项乙" if cell.startswith("[") else cell),
    ]
    assert len(round_trip(source, claims).core_definitions) == 3


@pytest.mark.parametrize(
    "text",
    [
        "若项甲属于项乙，则执行操作",
        "如果项甲属于项乙，则执行操作",
        "项甲属于项乙方",
        "项甲属于项乙A",
    ],
)
def test_only_complete_clauses_can_cover_skip(text):
    fact = "项甲属于项乙"
    source = frozen_source(f"{fact}；{text}")
    items = [claim(source, "skip", fact), claim(source, "definition", text)]
    assert len(round_trip(source, items).core_definitions) == 2


@pytest.mark.parametrize("kind", ["skip", "reference"])
@pytest.mark.parametrize(
    "fields",
    [
        dict(conditions=["仅限条件甲"]),
        dict(exceptions=["例外甲"]),
        dict(applicable_scope="范围乙"),
        dict(business_domain="分类乙"),
        dict(effective_from="2026-01-01"),
        dict(effective_to="2026-01-01"),
        dict(grain="粒度甲"),
    ],
)
def test_qualified_witness_cannot_replace_unqualified_fact(kind, fields):
    source, claims = sample(kind)
    claims[-1]["rule"].update(fields)
    assert round_trip(source, claims).core_definitions[0].rule.statement_type == kind


@pytest.mark.parametrize("part", ["项甲", "角色说明甲"])
def test_extended_cell_identifier_is_distinct(part):
    source, claims = sample("reference")
    for item in claims[1:]:
        rule = item["rule"]
        rule["assertion"] = rule["assertion"].replace(part, part + "乙")
    assert round_trip(source, claims).core_definitions[0].rule.statement_type == "reference"


@pytest.mark.parametrize(
    "text", ["CODE-001", "必须采用项甲所列规则", "沿用项甲的定义", "依**赖**项甲"]
)
def test_non_navigation_assertion_survives(text):
    source, claims = sample("reference")
    claims[0]["rule"]["assertion"] = text
    assert round_trip(source, claims).core_definitions[0].rule.statement_type == "reference"


def test_crossed_mention_coverage_preserves_skip():
    source, claims = sample("skip")
    source["mentions"].append(dict(mention_id="m2"))
    claims[0]["rule"]["assertion"] = TEXT.split("；")[0]
    for item, alias in zip(claims, ["u1", "u2", "u1"], strict=True):
        item["mention_ids"] = [alias]
    assert round_trip(source, claims).core_definitions[0].rule.statement_type == "skip"


def test_crossed_line_coverage_preserves_skip():
    source = frozen_source("项甲；项乙\n项甲")
    claims = [
        claim(source, "skip", "项甲"),
        claim(source, "definition", "项乙"),
        dict(claim(source, "definition", "项甲"), lines=8),
    ]
    assert round_trip(source, claims).core_definitions[0].rule.statement_type == "skip"


def test_navigation_alone_cannot_cover_skip():
    source, claims = sample("reference")
    items = [claim(source, "skip", "项甲的链接"), claims[0]]
    assert [c.rule.statement_type for c in round_trip(source, items).core_definitions] == [
        "skip",
        "reference",
    ]


def test_unresolved_reference_cannot_remove_last_rule():
    source = frozen_source("SUM(col_a)")
    items = [
        claim(source, "skip", source["text"]),
        claim(source, "reference", source["text"], business_domain="未说明"),
    ]
    batch = verify.materialize_stage2_extract_v3(
        TARGET, [source], dict(claims=items), validate_public=False
    )
    assert batch.source_coverage[0].rule_ids
    assert batch.core_definitions[0].rule.statement_type == "skip"
    assert (
        verify.validate_primary_v2(
            TARGET, [source], batch.model_dump(), validate_public=False, reject_unnormalized=True
        )
        == batch
    )


@pytest.mark.parametrize("missing", [1, 2, 3])
def test_every_cell_must_be_covered(missing):
    source, claims = sample("reference")
    if missing == 1:
        for c in claims[1:]:
            c["rule"]["assertion"] = c["rule"]["assertion"].replace("项甲", "项乙")
    elif missing == 2:
        claims[2]["rule"]["assertion"] += "2"
    else:
        claims.pop()
    assert round_trip(source, claims).core_definitions[0].rule.statement_type == "reference"


@pytest.mark.parametrize(
    "text",
    [
        LINK,
        ROW,
        ROW.replace(LINK, "项甲"),
        "项甲",
        "项甲链接",
        "./doc_a.md",
        "doc_a.md",
        "链接到项甲",
        "项甲链接指向 ./doc_a.md",
        "项甲链接至doc_a.md",
    ],
)
def test_navigation_variants(text):
    source, claims = sample("reference")
    claims[0]["rule"]["assertion"] = text
    assert round_trip(source, claims) == round_trip(source, claims[1:])


@pytest.mark.parametrize("kind", ["skip", "reference"])
def test_physical_index_remapped_and_checked_against_original(kind):
    source, claims = sample(kind)
    other = frozen_source("SUM(col_a)", first=12)
    claims.append(dict(claim(other, "formula", "项乙汇总", formula=other["text"]), lines=12))
    physical = dict(claim_index=len(claims) - 1, evidence=dict(lines=[12, 12]))

    def materialize(items, binding):
        return verify.materialize_stage2_extract_v3(
            TARGET, [source, other], dict(claims=items, physical_evidence=[binding])
        )

    batch = materialize(claims, physical)
    assert batch == materialize(claims[1:], dict(physical, claim_index=len(claims) - 2))
    assert batch.physical_evidence[0].candidate_id == batch.formulas_and_grains[0].id
    with pytest.raises(ValueError, match="INVALID_CLAIM_INDEX"):
        materialize(claims, dict(physical, claim_index=len(claims)))
    with pytest.raises(ValueError, match="物理证据归属无效"):
        materialize(claims, dict(physical, claim_index=0, evidence=dict(lines=[7, 7])))


@pytest.mark.parametrize("kind", ["skip", "reference"])
@pytest.mark.parametrize(
    "mode",
    ["fresh", "padded", "padded_unresolved", "normalized", "bypass_extract", "bypass_repair"],
)
def test_dual_verification_and_cache_paths(kind, mode):
    source, claims = sample(kind)
    key = source["id"]
    extra = round_trip(source, claims[:1]).core_definitions[0]
    models = [
        SimpleNamespace(
            model=name,
            window=ModelBudget(window=64000, output=8000, margin=500, audit_output=4000),
            disable_thinking=False,
        )
        for name in "abc"
    ]
    obligations = {"verifier_1": "FACT", "verifier_2": "DEFINITION"}
    expected = []
    blind = []
    receipts = []

    def primary(stage, packet, keys, *, validate, validate_cached, can_inherit, role, **kwargs):
        assert role == "primary" and kwargs["model_spec"] is models[0]
        assert json.loads(packet)["model"] == "a"
        assert stage == ("repair" if expected else "extract")
        items = list(claims)
        if stage == "repair":
            assert kwargs["candidate_digest"] == verify.digest(expected[0].subset([key]))
            items.append(claim(source, "definition", "项甲"))
        if mode == "padded_unresolved":
            items.append(claim(source, "definition", "项丙", business_domain="未说明"))
        canonical = round_trip(source, items[1:])
        if mode.startswith("padded"):
            items[1] = dict(items[1], rule=dict(items[1]["rule"], target=f" {TARGET} "))
        expected.append(canonical)
        # Reconstruct a valid pre-change batch from independently materialized claims.
        stale = canonical.model_dump()
        stale["core_definitions"].insert(0, extra.model_dump())
        stale["source_coverage"][0]["rule_ids"].insert(0, extra.id)
        old = verify.validate_primary_v2(TARGET, [source], stale)
        assert verify.digest(old.subset([key])) != verify.digest(canonical.subset([key]))
        assert not can_inherit(stale)
        with pytest.raises(ValueError, match="缓存候选项需重新规范化"):
            validate_cached(stale)
        if mode == f"bypass_{stage}":
            return stale, True
        result = validate(dict(claims=items), set())
        strict = verify.validate_primary_v2(TARGET, [source], result, reject_unnormalized=True)
        assert verify.digest(strict.subset([key])) == verify.digest(canonical.subset([key]))
        assert result == canonical.model_dump()
        assert can_inherit(result)
        validate_cached(result)
        return result, mode == "normalized"

    def audit(spec):
        role = spec["role"]
        model = models[1 if role == "verifier_1" else 2]
        packet = json.loads(spec["request_bytes"])
        assert spec["model_spec"] is model and packet["model"] == model.model
        (row,) = json.loads(packet["messages"][1]["content"])["sources"]
        if spec["stage"].startswith("inv_"):
            assert (
                not spec["candidate_digest"] and "claims" not in row and "own_inventory" not in row
            )
            blind.append(role)
            obligation = dict(kind=obligations[role], polarity="REQUIRED", evidence=dict(lines=7))
            response = dict(inventories=[dict(source_id=key, obligations=[obligation])])
        else:
            turn = spec["repair_round"]
            batch = expected[turn]
            assert spec["candidate_digest"] == verify.digest(batch.subset([key]))
            assert [c["rule"]["assertion"] for c in row["claims"]] == [
                c.rule.assertion for c in batch.core_definitions
            ]
            assert all(c["rule"]["statement_type"] == "definition" for c in row["claims"])
            assert [o["kind"] for o in row["own_inventory"]] == [obligations[role]]
            if turn:
                vote = dict(
                    verdict="PASS",
                    dispositions=[
                        dict(
                            obligation_id="o1",
                            disposition="COVERED",
                            claim_ids=[c["id"] for c in row["claims"]],
                        )
                    ],
                )
            else:
                vote = dict(
                    verdict="FAIL_REPAIRABLE",
                    dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                    defects=[dict(code="MISSING_OBLIGATION", obligation_id="o1")],
                )
            response = dict(verdicts=[dict(source_id=key, **vote)])
            receipts.append((turn, role, spec["candidate_digest"]))
        result = spec["validate"](response)
        spec["validate_cached"](result)
        return result, False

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
    if mode.startswith("bypass_"):
        assert not verified and key in issues
        assert len(receipts) == (2 if mode == "bypass_repair" else 0)
        return
    if mode == "padded_unresolved":
        assert issues == {key: verify.UNRESOLVED_CONTEXT_REASON}
    else:
        assert not issues and key in verified
    assert blind == list(obligations)
    assert len(expected) == 2 and expected[0] != expected[1]
    assert receipts == [
        (turn, role, verify.digest(batch.subset([key])))
        for turn, batch in enumerate(expected)
        for role in obligations
    ]


def test_skip_covered_when_witness_exception_is_verbatim_in_skip_assertion():
    text = "项甲属于项乙的子集，不作为第三类追加。"
    source = frozen_source(text)
    skip = claim(source, "skip", text)
    definition = claim(source, "definition", text, exceptions=["不作为第三类追加"])
    assert round_trip(source, [skip, definition]) == round_trip(source, [definition])
    # An exception absent from the skip assertion must still preserve skip.
    partial_skip = claim(source, "skip", "项甲属于项乙的子集。")
    assert len(round_trip(source, [partial_skip, definition]).core_definitions) == 2


def test_navigation_reference_with_self_metric_and_attribute_objects():
    source = frozen_source(ROW)
    ref = claim(source, "reference", "项甲", metric_names=["项甲"])
    witnesses = [
        claim(source, "definition", "项甲是分类甲的依赖组件。", object="项甲"),
        claim(source, "definition", "项甲的场景 ID 为 CODE-001。", object="场景 ID"),
        claim(source, "definition", "项甲在分类甲中的组合角色为角色说明甲。", object="组合角色"),
    ]
    assert round_trip(source, [ref, *witnesses]) == round_trip(source, witnesses)
    # Extra metric_names outside {target, label} must preserve the reference.
    extra_ref = claim(source, "reference", "项甲", metric_names=["项甲", "指标乙"])
    assert round_trip(source, [extra_ref, *witnesses]).core_definitions[0].rule.statement_type == (
        "reference"
    )
    # An object not naming either the owner or the asserted attribute must preserve the reference.
    bad_witnesses = [
        *witnesses[:-1],
        claim(source, "definition", "项甲在分类甲中的组合角色为角色说明甲。", object="项丙"),
    ]
    assert round_trip(source, [ref, *bad_witnesses]).core_definitions[0].rule.statement_type == (
        "reference"
    )
    # Changing the identifier value or adding extra tokens around the object must still preserve.
    bad_value = [
        witnesses[0],
        claim(source, "definition", "项甲的场景 ID 为 CODE-002。", object="场景 ID"),
        witnesses[2],
    ]
    assert round_trip(source, [ref, *bad_value]).core_definitions[0].rule.statement_type == (
        "reference"
    )
