import json
import time
from types import SimpleNamespace

import pytest

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation.evidence_identity import evidence_fingerprint
from semantica_agent.modules.distillation.semantic_wire import Stage2EvidenceIndex
from semantica_agent.modules.distillation.synthesis_records import CallOutcome
from semantica_agent.request_budget import ModelBudget
from semantica_agent.semantic_audit.wire import INVENTORY_LITERAL_GUIDANCE, EvidencePointer


def frozen_source(text, *, first=7, doc_id="d"):
    anchor = dict(
        project_id="p",
        doc_id=doc_id,
        version_id="v",
        parser_version="parser",
        section_id="s",
        start_line=first,
        end_line=first + text.count("\n"),
        start_offset=None,
        end_offset=None,
    )
    return dict(
        id=evidence_fingerprint(anchor, text),
        text=text,
        anchor=anchor,
        mentions=[dict(mention_id="m")],
    )


def harvest(source, answer):
    return verify.harvest_wire_physical(answer, sources=Stage2EvidenceIndex([source]))


def formula_claim(source, formula="Metric = SUM(base_col)", *, lines=None):
    first = source["anchor"]["start_line"]
    return dict(
        source_id=source["id"],
        lines=lines or [first, first],
        rule=dict(
            statement_type="formula",
            target="Metric",
            object="Metric",
            business_domain="general",
            applicable_scope="all",
            assertion=formula,
            formula=formula,
        ),
    )


def definition_claim(source, assertion, *, lines=None):
    first = source["anchor"]["start_line"]
    return dict(
        source_id=source["id"],
        lines=lines or [first, first],
        rule=dict(
            statement_type="definition",
            target="Metric",
            object="Metric",
            business_domain="general",
            applicable_scope="all",
            assertion=assertion,
        ),
    )


def test_omitted_formula_harvests_distinct_evidence_identifier_without_prose():
    source = frozen_source("SUM(claim_col)\n在 | 的 数值 `ev_col` 去重 不固定")
    result = harvest(
        source,
        dict(
            claims=[formula_claim(source, "Metric = SUM(claim_col)", lines=[7, 7])],
            physical_evidence=[dict(claim_index=0, evidence=dict(lines=[8, 8]))],
        ),
    )
    assert result == {"claim_col", "ev_col"}


def test_omitted_filter_harvests_independent_filter_identifiers_without_prose():
    source = frozen_source("SUM(base_col)\n在 | 的 状态 `filt_col` 满足 pred_col = 1")
    result = harvest(
        source,
        dict(
            claims=[formula_claim(source, "Metric = SUM(base_col)", lines=[7, 7])],
            physical_evidence=[
                dict(
                    claim_index=0,
                    evidence=dict(lines=[7, 7]),
                    filters=[dict(kind="REQUIRED", evidence=dict(lines=[8, 8]))],
                )
            ],
        ),
    )
    assert result == {"base_col", "filt_col", "pred_col"}


def test_explicit_formula_and_multiple_physical_items_are_independently_harvested():
    source = frozen_source("SUM(base_col)\nSUM(phys_only_col)\nSUM(second_item_col)")
    result = harvest(
        source,
        dict(
            claims=[
                formula_claim(source, "Metric = SUM(base_col)", lines=[7, 7]),
                formula_claim(source, "Metric = SUM(base_col)", lines=[9, 9]),
            ],
            physical_evidence=[
                dict(
                    claim_index=0,
                    formula="SUM(phys_only_col)",
                    evidence=dict(lines=[8, 8]),
                ),
                dict(
                    claim_index=1,
                    formula="SUM(second_item_col)",
                    evidence=dict(lines=[9, 9]),
                ),
            ],
        ),
    )
    assert result == {"base_col", "phys_only_col", "second_item_col"}


def test_materialize_does_not_reintroduce_prose_after_omitted_filter_normalization():
    source = frozen_source("SUM(base_x)\n在 | 的 数值 `x_y` 去重 不固定")
    discovered = set()
    raw_answer = dict(
        claims=[formula_claim(source, "Metric = SUM(base_x)", lines=[7, 7])],
        physical_evidence=[
            dict(
                claim_index=0,
                evidence=dict(lines=[7, 7]),
                filters=[dict(kind="REQUIRED", evidence=dict(lines=[8, 8]))],
            )
        ],
    )
    with pytest.raises(ValueError, match="筛选依据不符"):
        verify.materialize_stage2_extract_v3(
            "Metric", [source], raw_answer, discovered=discovered, validate_public=False
        )
    assert discovered == {"base_x", "x_y"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("在 | `x_y`", {"x_y"}),
        ("状态 `flag_a`", {"flag_a"}),
        ("在 | 的 状态 flag_a > 1 去重 不固定", {"flag_a"}),
        ("`a-b`", {"a-b"}),
        ("在 | 的 状态 `a-b` 去重 不固定", {"a-b"}),
        ("在 | 的 状态 `a b` 去重 不固定", {"a b"}),
        ("在 | 的 状态 `表-甲`.`字段-乙` 去重 不固定", {"表-甲", "字段-乙"}),
        ("有效订单", set()),
        ("__bt__ = 1", {"__bt__"}),
        ("说明 字段甲 = 字段乙 去重", {"字段甲", "字段乙"}),
        ("说明 KeyAlpha = '`PrivateColumn`' 去重", {"KeyAlpha"}),
        ("说明 KeyAlpha = '`PrivateColumn`'AND KeyBeta=1 去重", {"KeyAlpha", "KeyBeta"}),
        ("说明 ```PrivateColumn = 1``` 和", {"PrivateColumn"}),
        ("在 | 的 状态 PrivateColumn = 1", {"PrivateColumn"}),
        ("在 | 的 状态 `PrivateColumn = 1`", {"PrivateColumn"}),
        ("PrivateColumn IN (", {"PrivateColumn"}),
        ("在 | 的 状态 PrivateColumn IS NULL", {"PrivateColumn"}),
        ("在 | 的 状态 COALESCE(PrivateColumn, 0) > 0", {"PrivateColumn"}),
        ("SUM(PrivateColumn +", {"PrivateColumn"}),
        ("在 | 的 状态 字段乙 = 1", {"字段乙"}),
        ("col_alpha", {"col_alpha"}),
        ("表甲.字段乙 `字段乙` SUM(字段乙)", {"表甲", "字段乙"}),
        ("KeyAlpha = 'a.b'", {"KeyAlpha"}),
        ("KeyAlpha = '去重.不固定'", {"KeyAlpha"}),
        ("KeyAlpha = 'SUM(PrivateColumn)'", {"KeyAlpha"}),
        ("说明 KeyAlpha = 'a.b' 且 KeyBeta = 'SUM(PrivateColumn)'", {"KeyAlpha", "KeyBeta"}),
    ],
)
def test_physical_evidence_fragments_precision_and_recall(text, expected):
    assert verify._physical_evidence_fragments(text, for_filter=True) == expected


def test_omitted_explanatory_filter_does_not_poison_restrictions():
    source = frozen_source("SUM(base_x)\n去重")
    explicit_discovered = set()
    omitted_discovered = set()
    base_claim = formula_claim(source, "Metric = SUM(base_x)", lines=[7, 7])
    explicit_answer = dict(
        claims=[base_claim],
        physical_evidence=[
            dict(
                claim_index=0,
                evidence=dict(lines=[7, 7]),
                filters=[dict(kind="EXPLANATORY", expression="去重", evidence=dict(lines=[8, 8]))],
            )
        ],
    )
    omitted_answer = dict(
        claims=[base_claim],
        physical_evidence=[
            dict(
                claim_index=0,
                evidence=dict(lines=[7, 7]),
                filters=[dict(kind="EXPLANATORY", evidence=dict(lines=[8, 8]))],
            )
        ],
    )
    verify.materialize_stage2_extract_v3(
        "Metric", [source], explicit_answer, discovered=explicit_discovered
    )
    verify.materialize_stage2_extract_v3(
        "Metric", [source], omitted_answer, discovered=omitted_discovered
    )
    assert explicit_discovered == {"base_x"}
    assert omitted_discovered == {"base_x"}


@pytest.mark.parametrize(
    "evidence_line",
    [
        "在 | 的 状态 PrivateColumn = 1",
        "在 | 的 状态 `PrivateColumn = 1`",
        "PrivateColumn IN (",
        "在 | 的 状态 PrivateColumn IS NULL",
        "在 | 的 状态 COALESCE(PrivateColumn, 0) > 0",
        "SUM(PrivateColumn +",
    ],
)
def test_rejected_sibling_omitted_filter_purges_earlier_public_leak_and_keeps_clean_sibling(
    evidence_line,
):
    leaking_src = frozen_source("说明包含 PrivateColumn 指标规则", doc_id="d1")
    clean_src = frozen_source("说明包含 通用业务规则", doc_id="d2")
    rejected_src = frozen_source(f"SUM(base_x)\n{evidence_line}", doc_id="d3")
    sources = [leaking_src, clean_src, rejected_src]

    window = ModelBudget(window=65536, output=4096, margin=1024)
    primary = SimpleNamespace(
        role="primary",
        model="model-primary",
        window=window,
        disable_thinking=False,
        wire_limit=131072,
    )
    verifier = SimpleNamespace(
        role="verifier_1",
        model="model-verifier",
        window=window,
        disable_thinking=False,
        wire_limit=131072,
    )
    policy = SimpleNamespace(verifiers=[verifier])
    calls = SimpleNamespace(
        run=SimpleNamespace(target="Metric"), models=[primary, verifier], policy=policy
    )

    class MemoryJournal:
        def __init__(self):
            self.calls = calls
            self.config = {}
            self.max_parallel = 2
            self.partition_caps = {"extract": 3, "inventory": 3, "audit": 3}

        def run_node(self, spec):
            stage = spec.call["stage"]
            inputs = spec.call["inputs"]
            if stage == "extract":
                raw = dict(
                    claims=[
                        definition_claim(leaking_src, "PrivateColumn 业务说明"),
                        definition_claim(clean_src, "通用业务规则"),
                        definition_claim(rejected_src, "待修复初始描述", lines=[7, 7]),
                    ]
                )
                grounded = set()
                validated = spec.call["validate"](raw, grounded)
                spec.call["grounded_collector"](grounded)
                return CallOutcome("verified", validated, False)
            if stage == "repair" and inputs == [rejected_src["id"]]:
                bad_raw = dict(
                    claims=[formula_claim(rejected_src, "Metric = SUM(base_x)", lines=[7, 7])],
                    physical_evidence=[
                        dict(
                            claim_index=8,
                            evidence=dict(lines=[7, 7]),
                            filters=[dict(kind="REQUIRED", evidence=dict(lines=[8, 8]))],
                        )
                    ],
                )
                harvested = spec.harvest(bad_raw)
                spec.call["grounded_collector"](harvested)
                with pytest.raises(ValueError):
                    spec.call["validate"](bad_raw, harvested)
                return CallOutcome("terminal_invalid", None, False)
            raise AssertionError(f"unexpected stage={stage} inputs={inputs}")

        def run_nodes_parallel(self, specs):
            out = []
            for spec in specs:
                stage = spec.call["stage"]
                inputs = spec.call["inputs"]
                if stage.startswith("inv_"):
                    raw = dict(inventories=[dict(source_id=k, obligations=[]) for k in inputs])
                    out.append(CallOutcome("verified", spec.call["validate"](raw), False))
                elif stage.startswith("audit_"):
                    verdicts = []
                    for k in inputs:
                        if k == rejected_src["id"]:
                            verdicts.append(
                                dict(
                                    source_id=k,
                                    verdict="FAIL_REPAIRABLE",
                                    dispositions=[],
                                    defects=[
                                        dict(
                                            code="MISSING_OBLIGATION",
                                            evidence=dict(lines=[7, 7]),
                                        )
                                    ],
                                )
                            )
                        else:
                            verdicts.append(dict(source_id=k, verdict="PASS", dispositions=[]))
                    raw = dict(verdicts=verdicts)
                    out.append(CallOutcome("verified", spec.call["validate"](raw), False))
                else:
                    raise AssertionError(f"unexpected parallel stage={stage}")
            return out

    packed = verify.extract_batch("Metric", sources, primary)
    metadata = {}
    issues = {}
    verified, out_issues = verify.extract(MemoryJournal(), packed, metadata, out_issues=issues)

    assert leaking_src["id"] in verified
    assert leaking_src["id"] in metadata
    assert leaking_src["id"] not in out_issues
    assert clean_src["id"] in verified
    assert clean_src["id"] in metadata
    assert rejected_src["id"] not in verified


def test_extract_process_does_not_reharvest_normalized_omitted_filter(monkeypatch):
    source = frozen_source("SUM(base_x)\nPrivateColumn = 1", doc_id="d_proc")
    window = ModelBudget(window=65536, output=4096, margin=1024)
    primary = SimpleNamespace(
        role="primary",
        model="model-primary",
        window=window,
        disable_thinking=False,
        wire_limit=131072,
    )
    verifier = SimpleNamespace(
        role="verifier_1",
        model="model-verifier",
        window=window,
        disable_thinking=False,
        wire_limit=131072,
    )
    policy = SimpleNamespace(verifiers=[verifier])
    calls = SimpleNamespace(
        run=SimpleNamespace(target="Metric"), models=[primary, verifier], policy=policy
    )
    harvest_calls = []
    original_harvest = verify._harvest_grounded_physical

    def spy_harvest(indexed, answer):
        harvest_calls.append(answer)
        return original_harvest(indexed, answer)

    monkeypatch.setattr(verify, "_harvest_grounded_physical", spy_harvest)

    class MemoryJournal:
        def __init__(self):
            self.calls = calls
            self.config = {}
            self.max_parallel = 2
            self.partition_caps = {"extract": 2, "inventory": 2, "audit": 2}

        def run_node(self, spec):
            raw = dict(
                claims=[formula_claim(source, "Metric = SUM(base_x)", lines=[7, 7])],
                physical_evidence=[
                    dict(
                        claim_index=0,
                        evidence=dict(lines=[7, 7]),
                        filters=[dict(kind="REQUIRED", evidence=dict(lines=[8, 8]))],
                    )
                ],
            )
            grounded = set()
            validated = spec.call["validate"](raw, grounded)
            spec.call["grounded_collector"](grounded)
            return CallOutcome("verified", validated, False)

        def run_nodes_parallel(self, specs):
            out = []
            for spec in specs:
                stage = spec.call["stage"]
                inputs = spec.call["inputs"]
                if stage.startswith("inv_"):
                    raw = dict(inventories=[dict(source_id=k, obligations=[]) for k in inputs])
                else:
                    raw = dict(
                        verdicts=[
                            dict(source_id=k, verdict="PASS", dispositions=[]) for k in inputs
                        ]
                    )
                out.append(CallOutcome("verified", spec.call["validate"](raw), False))
            return out

    packed = verify.extract_batch("Metric", [source], primary)
    metadata = {}
    verified, issues = verify.extract(MemoryJournal(), packed, metadata, out_issues={})
    assert source["id"] in verified
    assert not issues
    assert len(harvest_calls) == 1
    assert "expression" not in harvest_calls[0]["physical_evidence"][0]["filters"][0]


def test_explicit_malformed_formula_and_filter_keep_grounded_identifiers():
    source = frozen_source("SUM(base_only)\nSUM(col_a +\ncol_b IN (")
    result = harvest(
        source,
        dict(
            claims=[formula_claim(source, "Metric = SUM(base_only)", lines=[7, 7])],
            physical_evidence=[
                dict(
                    claim_index=0,
                    formula="SUM(col_a +",
                    evidence=dict(lines=[8, 8]),
                    filters=[
                        dict(
                            kind="REQUIRED",
                            expression="col_b IN (",
                            evidence=dict(lines=[9, 9]),
                        )
                    ],
                )
            ],
        ),
    )
    assert result == {"base_only", "col_a", "col_b"}


def test_invalid_ownership_materialization_rejects_and_retains_restriction():
    source = frozen_source("SUM(col_alpha)")
    discovered = set()
    raw_answer = dict(
        claims=[definition_claim(source, "通用定义")],
        physical_evidence=[
            dict(
                claim_index=8,
                formula="SUM(col_alpha)",
                evidence=dict(lines=[7, 7]),
            )
        ],
    )
    with pytest.raises(ValueError, match="INVALID_CLAIM_INDEX"):
        verify.materialize_stage2_extract_v3(
            "Metric", [source], raw_answer, discovered=discovered, validate_public=False
        )
    assert "col_alpha" in discovered


def test_invalid_pointer_does_not_guess_from_source_text():
    source = frozen_source("自然语言 col_alpha 仍然不是证据")
    result = harvest(
        source,
        dict(
            claims=[definition_claim(source, "自然语言说明")],
            physical_evidence=[dict(claim_index=0, evidence=dict(lines=[99, 99]))],
        ),
    )
    assert result == set()


def test_negated_filter_context_and_truncated_formula_rejected():
    assert not verify._grounded_filter_expression("flag_a = 1", "NOT (flag_a = 1)")
    assert not verify._grounded_formula_expression("SUM(col_a)", "SUM(col_a +")


def test_repeated_evidence_coordinates_resolve_distinct_lines_independently():
    source = frozen_source("`col_first`\n`col_second`")
    index = Stage2EvidenceIndex([source])
    assert index.resolve(source["id"], EvidencePointer(lines=[7, 7])).text == "`col_first`"
    assert index.resolve(source["id"], EvidencePointer(lines=[8, 8])).text == "`col_second`"
    assert harvest(
        source,
        dict(
            claims=[definition_claim(source, "通用定义")],
            physical_evidence=[
                dict(claim_index=0, evidence=dict(lines=[7, 7])),
                dict(claim_index=0, evidence=dict(lines=[8, 8])),
            ],
        ),
    ) == {"col_first", "col_second"}


def test_blind_inventory_request_exposes_registered_literals_and_resolves_value_ref():
    source = frozen_source("k >= 15%")
    window = ModelBudget(window=65536, output=4096, margin=1024)
    verifier = SimpleNamespace(
        role="verifier_1",
        model="model-verifier",
        window=window,
        disable_thinking=False,
        wire_limit=131072,
    )
    packet = verify._verifier_request(verifier, "Metric", [source], None, [])
    body = json.loads(packet)
    payload = json.loads(body["messages"][1]["content"])
    src_payload = payload["sources"][0]

    assert "mentions" not in src_payload
    assert src_payload["literals"] == [
        ["l1", 7, 2, 4, ">="],
        ["l2", 7, 5, 8, "15%"],
    ]
    index = Stage2EvidenceIndex([source])
    materialized = verify._validate_inventory(
        dict(
            inventories=[
                dict(
                    source_id=source["id"],
                    obligations=[
                        dict(
                            kind="BOUNDARY",
                            polarity="REQUIRED",
                            evidence=dict(lines=[7, 7]),
                            value_ref="l2",
                        )
                    ],
                )
            ]
        ),
        role="verifier_1",
        index=index,
        keys=[source["id"]],
    )
    assert materialized["inventories"][0]["obligations"][0]["value_or_operator"] == "15%"


def test_omitted_formula_case_when_equality_keeps_identifiers():
    text = "说明 CASE WHEN KeyAlpha = KeyBeta THEN SUM(amount) END 去重"
    assert verify._physical_evidence_fragments(text, for_filter=False) == {
        "KeyAlpha",
        "KeyBeta",
        "amount",
    }
    assert verify._physical_evidence_fragments(
        "说明 Metric = SUM(amount) 去重", for_filter=False
    ) == {"amount"}
    assert verify._physical_evidence_fragments(
        "有效订单=SUM(secretAmt)，非测试单", for_filter=False
    ) == {"secretAmt"}
    assert verify._physical_evidence_fragments(
        "说明 PrivateColumn = SUM(amount) 去重", for_filter=True
    ) == {"PrivateColumn", "amount"}
    assert all(m[2] != "SU" for m in verify._PRED_COMP.findall("Metric = SUM(amount)"))


def test_fragment_scanning_is_linear_on_long_and_nested_inputs():
    started = time.perf_counter()
    assert verify._physical_evidence_fragments("a" * 8000 + " 字 段", for_filter=True) == set()
    assert verify._physical_evidence_fragments("f(" * 4000 + "x", for_filter=True) == set()
    assert verify._physical_evidence_fragments(
        "__bt0__" + "x" * 16000 + " `k`", for_filter=True
    ) == {"k"}
    assert time.perf_counter() - started < 0.5


def test_prompts_include_inventory_guidance_and_operational_derivation_rules():
    derive = " ".join(verify._DERIVE.split())
    assert INVENTORY_LITERAL_GUIDANCE in verify._LIST
    assert "claim_index is the zero-based position" in derive
    assert "verbatim grounded in formula_span" in derive
    assert "negated or otherwise" in derive
    assert "Metric" not in verify._LIST and "candidate" not in verify._LIST


def test_stage2_revision_constants():
    assert verify.RULES_V3 == "semantic-v14"
    assert verify.STAGE2_BEHAVIORAL_REVISION == "stage2-wave-e-v1"
    assert verify.STAGE2_BEHAVIOR_REVISION == "stage2-wave-e-v1"
    assert verify.PROTOCOL_V3 == "verify-v3"
    assert verify.RULES_V2 == "semantic-v10"
    assert verify.PROTOCOL_V2 == "verify-v2"


def test_physical_formula_mismatch_allows_business_formula_with_grounded_physical_span():
    source = frozen_source("净额 = SUM(net_amt_cny) - SUM(fee_cny)")
    raw = dict(
        claims=[formula_claim(source, "净额 = 收入 - 费用", lines=[7, 7])],
        physical_evidence=[
            dict(
                claim_index=0,
                formula="SUM(net_amt_cny) - SUM(fee_cny)",
                evidence=dict(lines=[7, 7]),
            )
        ],
    )
    batch = verify.materialize_stage2_extract_v3("Metric", [source], raw, validate_public=True)
    assert len(batch.physical_evidence) == 1
    assert batch.physical_evidence[0].formula == "SUM(net_amt_cny) - SUM(fee_cny)"

    ungrounded = dict(
        claims=[formula_claim(source, "净额 = 收入 - 费用", lines=[7, 7])],
        physical_evidence=[
            dict(
                claim_index=0,
                formula="SUM(hallucinated_col)",
                evidence=dict(lines=[7, 7]),
            )
        ],
    )
    with pytest.raises(ValueError, match="物理公式不符"):
        verify.materialize_stage2_extract_v3("Metric", [source], ungrounded, validate_public=True)
