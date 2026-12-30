import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_stage1_adaptive_execution import error
from test_stage1_adaptive_execution import gateway as gateway
from test_stage1_semantic_v2 import MODELS, upload
from test_stage1_semantic_v2 import env as env

from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents import semantic_repair as repair
from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.checkpoints import STAGE1_BEHAVIORAL_REVISION
from semantica_agent.modules.documents.models import (
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from semantica_agent.modules.documents.semantic_extraction import (
    REDACTED_MAPPING,
    _operators,
    redaction_tokens,
)
from semantica_agent.modules.documents.semantic_migration import (
    _KNOWLEDGE_PROMPTS,
    PROMPTS,
    Runner,
    _clean_warehouse_reply,
    _cross_piece,
    _redact_row,
)
from semantica_agent.modules.documents.semantic_spans import SpanUnit, group_spans
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.request_budget import ModelBudget
from semantica_agent.semantic_audit.contracts import (
    InventoryResponse,
    SourceObligationInventory,
)
from semantica_agent.semantic_audit.coverage import validate_dispositions
from semantica_agent.semantic_audit.diagnostics import classify_validation_error
from semantica_agent.semantic_audit.grounding import _facts
from semantica_agent.semantic_audit.planning import estimate_stage
from semantica_agent.semantic_audit.wire import (
    AuditWireV3,
    EvidenceIndex,
    EvidencePointer,
    InventoryWireV3,
    materialize_audit_v3,
    materialize_inventory_v3,
    restore_inventory_evidence,
)


def span(source_id="s1", text="业务金额 >= 10%", start_line=1):
    rows = tuple(
        {"line_no": start_line + i, "text": line, "section_id": "section"}
        for i, line in enumerate(text.split("\n"))
    )
    return SpanUnit(
        source_id,
        "section",
        start_line,
        start_line + len(rows) - 1,
        None,
        None,
        text,
        rows,
    )


def test_single_line_pointers_normalize_and_reject_ambiguous_values():
    assert EvidencePointer(lines=[3]).lines == [3, 3]
    assert EvidencePointer(lines=3).lines == [3, 3]
    for value in (True, "3", [True], ["3"], [0], [2, 1]):
        with pytest.raises(ValidationError):
            EvidencePointer(lines=value)


@pytest.mark.parametrize("pointer", [1, [1], [1, 1]])
def test_mapping_grounding_and_redaction_across_all_pointer_shapes(pointer):
    grounded_span = span("p1_s1", "订单金额对应物理列 order_amt\n次行出现 secret_col_99")

    def clean(column, summary, claim):
        source = dict(
            source_id="p1_s1",
            claims=[dict(lines=pointer, term="订单金额", type="definition", claim=claim)],
            candidates=[
                dict(lines=pointer, term="订单金额", summary=summary, proposed_column=column)
            ],
        )
        blocked, rejected, tokens = set(), set(), []
        reply = _clean_warehouse_reply(
            dict(sources=[source]),
            rejected,
            tokens,
            patch=False,
            spans=[grounded_span],
            blocked_sources=blocked,
        )
        return reply, blocked, rejected, tokens

    cleaned, blocked_sources, rejected_values, tokens = clean(
        "order_amt", "按订单金额统计", "订单总金额"
    )
    assert not blocked_sources and not rejected_values and not tokens
    assert cleaned["sources"][0]["candidates"][0]["proposed_column"] == "order_amt"

    cleaned_bad, blocked_sources, rejected_values, tokens = clean(
        "secret_col_99", "引用 secret_col_99", "来源于 secret_col_99 字段"
    )
    assert blocked_sources == {"p1_s1"}
    assert "secret_col_99" in rejected_values and tokens
    assert "proposed_column" not in cleaned_bad["sources"][0]["candidates"][0]
    assert "secret_col_99" not in cleaned_bad["sources"][0]["claims"][0]["claim"]
    row = dict(lines=pointer, summary="echo secret_col_99")
    _redact_row(row, grounded_span, rejected_values, tokens)
    assert row["summary"] == REDACTED_MAPPING


_TABLE = "dm.dm_air_order_item_metrics_d"
_COLUMN = f"{_TABLE}.total_profit_cny"


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("echo", [_TABLE, _COLUMN])
def test_qualified_mapping_redaction_protects_only_grounded_occurrence(echo, legacy):
    grounded_span = span(text=f"物理映射 {echo} 已确认\n无关锚点")
    # A restriction can arrive as a complete path or as a separately rejected component.
    tokens = [redaction_tokens("a" * 16, {echo}, legacy=legacy)]
    for values in ({echo}, set(echo.split("."))):
        row = dict(lines=1, proposed_table_ref=echo, summary=f"摘要 {echo} 和 {echo}")
        _redact_row(row, grounded_span, values, tokens, legacy=legacy)
        assert row["proposed_table_ref"] == echo
        assert row["summary"] == f"摘要 {echo} 和 {echo}"

    for value in (
        "ods.dm_air_order_item_metrics_d",
        "dm_air_order_item_metrics_d",
        "dm.dm_air_order_item_metrics_d.total_profit_cny_extra",
        f"{echo} 和 dm_air_order_item_metrics_d",
        f"{echo} 和 ods.dm_air_order_item_metrics_d",
        *echo.split("."),
    ):
        rejected = dict(lines=1, summary=value)
        _redact_row(rejected, grounded_span, (), tokens, legacy=legacy)
        assert rejected["summary"] == REDACTED_MAPPING

    offset = dict(start_line=1, end_line=1, start_offset=5, end_offset=5 + len(echo))
    supported = dict(offset, summary=echo)
    _redact_row(supported, grounded_span, (), tokens, legacy=legacy)
    assert supported["summary"] == echo

    for anchor in (
        dict(lines=2),
        dict(offset, start_offset=0, end_offset=4),
        dict(offset, end_offset=999),
    ):
        unrelated = dict(anchor, proposed_table_ref=echo)
        _redact_row(unrelated, grounded_span, (), tokens, legacy=legacy)
        assert unrelated["proposed_table_ref"] == REDACTED_MAPPING

    unsupported = dict(
        lines=1,
        proposed_table_ref="ods.dm_air_order_item_metrics_d",
        proposed_column="dm",
        proposed_predicate=_TABLE,
    )
    _redact_row(unsupported, span(text=_COLUMN), (), tokens, legacy=legacy)
    for field in ("proposed_table_ref", "proposed_column", "proposed_predicate"):
        assert unsupported[field] == REDACTED_MAPPING

    for restriction in (_TABLE, *echo.split(".")):
        tokens = [redaction_tokens("b" * 16, {restriction}, legacy=legacy)]
        row = dict(lines=1, summary=echo, proposed_table_ref=_TABLE)
        if echo == _COLUMN:
            row["proposed_column"] = "total_profit_cny"
        expected = row.copy()
        _redact_row(row, grounded_span, (), tokens, legacy=legacy)
        assert row == expected


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("combined", [False, True])
def test_qualified_rejection_survives_extract_replay_and_repair(legacy, combined):
    source = span(text=f"利润 {_COLUMN}\n无关锚点")
    candidate = dict(
        term="利润", summary=_COLUMN, proposed_table_ref=_TABLE, proposed_column="total_profit_cny"
    )
    row = dict(
        source_id="s1",
        claims=[dict(lines=1, term="利润", type="definition", claim=_COLUMN)],
        candidates=[dict(candidate, lines=i) for i in (1, 2)],
    )
    if combined:
        row["candidates"][1].pop("proposed_table_ref")
        row["candidates"][1]["proposed_column"] = _COLUMN
    reply = dict(sources=[row])
    blocked = set()
    cleaned = _clean_warehouse_reply(
        reply,
        set(),
        [],
        patch=False,
        spans=[source],
        blocked_sources=blocked,
        strict_restrictions=not legacy,
    )
    assert blocked == {"s1"}
    assert cleaned["sources"][0]["claims"][0]["claim"] == _COLUMN
    assert cleaned["sources"][0]["candidates"][0] == dict(candidate, lines=1)
    tokens = []
    replay = migration._validate_extract(
        [source],
        "v1",
        "warehouse",
        json.loads(json.dumps(cleaned)),
        rejected_tokens=tokens,
        strict_restrictions=not legacy,
    )
    assert tokens == [cleaned["_redaction_tokens"]]
    index = EvidenceIndex([source])
    target = repair.RepairTarget(
        "t1",
        "s1",
        ("CONDITION_OMISSION",),
        (),
        (),
        (replay.candidates[0].candidate_id,),
        (),
        (index.full_line(1), index.full_line(2)),
        (),
        repair.digest(replay.model_dump()),
    )
    component = repair.RepairComponent("t1", (target,), target.records, ())
    _, decode = repair.repair_request([component], replay, index)
    patch = dict(
        source_id="s1",
        target_ids=["t1"],
        replace_candidates=[dict(candidate_id="c1", value=dict(candidate, lines=1))],
        add_mentions=[dict(lines=2, term="利润", type="definition", claim=_COLUMN)],
    )
    repaired = _clean_warehouse_reply(
        dict(patches=[patch]),
        set(),
        tokens,
        patch=True,
        spans=[source],
        blocked_sources=set(),
        strict_restrictions=not legacy,
    )
    assert repaired["patches"][0]["replace_candidates"] == patch["replace_candidates"]
    assert repaired["patches"][0]["add_mentions"][0]["claim"] == REDACTED_MAPPING
    merged, *_ = repair._apply_batch(
        replay, decode(repaired, False), [source], "v1", tokens=tokens
    )
    result = migration._redact_for_spans(merged, [source], "warehouse", (), tokens, legacy=legacy)
    assert [m.summary_claim for m in result.mentions] == [_COLUMN, REDACTED_MAPPING]
    candidates, defects, _ = result.sanitize([source], "warehouse", tokens=tokens, legacy=legacy)
    assert candidates[0]["proposed_table_ref"] == _TABLE
    assert candidates[0]["proposed_column"] == "total_profit_cny"
    assert candidates[0]["summary"] == replay.mentions[0].summary_claim == _COLUMN
    assert candidates[1]["physical_mapping_blocked"] is True
    assert candidates[1]["summary"] == REDACTED_MAPPING
    assert [d["code"] for d in defects] == ["FABRICATED_MAPPING_BLOCKED"]

    knowledge = migration._clean_knowledge_reply(
        reply, set(), [], patch=False, spans=[source], blocked_sources=set()
    )["sources"][0]
    assert knowledge["claims"][0]["claim"] == REDACTED_MAPPING
    assert all(c["summary"] == REDACTED_MAPPING for c in knowledge["candidates"])


@pytest.mark.parametrize("legacy", [False, True])
def test_cross_table_column_combination_is_not_authorized(legacy):
    source = span(text="dm.orders.qty 与 ods.payments.amount\n无关锚点")
    fabricated = dict(
        term="金额",
        summary="dm.orders.amount",
        proposed_table_ref="dm.orders",
        proposed_column="amount",
    )
    reply = dict(
        sources=[
            dict(
                source_id="s1",
                claims=[dict(lines=1, term="金额", type="definition", claim="dm.orders.qty")],
                candidates=[
                    dict(fabricated, lines=1),
                    dict(fabricated, lines=2),
                ],
            )
        ]
    )
    cleaned = _clean_warehouse_reply(
        reply,
        set(),
        [],
        patch=False,
        spans=[source],
        blocked_sources=set(),
        strict_restrictions=not legacy,
    )
    cand0 = cleaned["sources"][0]["candidates"][0]
    assert cand0["proposed_table_ref"] == REDACTED_MAPPING
    assert cand0["proposed_column"] == REDACTED_MAPPING
    assert cand0["summary"] == REDACTED_MAPPING
    assert cleaned["sources"][0]["claims"][0]["claim"] == "dm.orders.qty"


@pytest.mark.parametrize("legacy", [False, True])
def test_truncated_predicate_is_not_a_grounded_mapping_component_on_replay(legacy):
    source = span(text=f"x = {_COLUMN}")
    row = dict(
        source_id="s1",
        claims=[dict(lines=1, term="item", type="definition", claim=source.text)],
        candidates=[
            dict(lines=1, term="item", summary="item", proposed_predicate="total_profit_cny")
        ],
    )
    receipt = _clean_warehouse_reply(
        dict(sources=[row]),
        set(),
        [],
        patch=False,
        spans=[source],
        blocked_sources=set(),
        strict_restrictions=not legacy,
    )
    tokens = []
    migration._validate_extract(
        [source],
        "v1",
        "warehouse",
        json.loads(json.dumps(receipt)),
        rejected_tokens=tokens,
        strict_restrictions=not legacy,
    )
    echo = dict(lines=1, summary=source.text)
    _redact_row(echo, source, (), tokens, legacy=legacy)
    assert echo["summary"] == REDACTED_MAPPING


def test_audit_inventory_uses_only_its_resolved_evidence():
    source = span(text=f"映射 {_TABLE}\n无关锚点")
    index = EvidenceIndex([source])
    own = SourceObligationInventory(
        source_id="s1",
        obligations=[
            dict(
                id=f"o{i}",
                kind="FACT",
                polarity="REQUIRED",
                source_span=index.full_line(i).text,
                applies_to=_TABLE,
            )
            for i in (1, 2)
        ],
    )
    items = [
        migration.AuditWorkItem("obligation", f"o{i}", (index.full_line(i),), ())
        for i in (1, 2)
    ]
    claim = dict(lines=1, term="映射", type="definition", claim=_TABLE)
    result = migration._validate_extract(
        [source], "v1", "warehouse", dict(sources=[dict(source_id="s1", claims=[claim])])
    )
    payload, _ = migration._audit_request(
        Piece(list(source.lines), []),
        [source],
        {"s1": source},
        {"s1": items},
        result,
        {"s1": own},
        "verifier_1",
        {},
        [redaction_tokens("a" * 16, {_TABLE})],
        {"s1": source},
    )
    inventory = payload["sources"][0]["own_inventory"]
    assert [o["applies_to"] for o in inventory] == [_TABLE, REDACTED_MAPPING]


def test_repair_records_use_only_their_own_evidence():
    source = span(text=f"{_TABLE} 其他\n无关锚点")
    runner = Runner(
        None,
        None,
        None,
        "v1",
        warehouse_spans={"s1": source},
        rejected_tokens=[redaction_tokens("a" * 16, {_TABLE})],
    )
    pointers = [dict(lines=1), dict(lines=2), dict(ref="e1"), dict(ref="e2"), dict(ref="missing")]
    end = len(_TABLE)
    payload = runner.repair_payload(
        dict(
            sources=[dict(id="s1", refs=[["e1", 1, 0, end], ["e2", 1, end, end + 2]])],
            targets=[
                dict(
                    source_id="s1",
                    obligations=[dict(evidence=p, applies_to=_TABLE) for p in pointers],
                    defects=[dict(evidence=dict(lines=2), detail=_TABLE)],
                )
            ],
            current=dict(
                mentions=[dict(source_id="s1", claim=_TABLE, **p) for p in pointers],
                candidates=[dict(source_id="s1", start_line=2, end_line=2, summary=_TABLE)],
            ),
        )
    )
    expected = [_TABLE, REDACTED_MAPPING, _TABLE, REDACTED_MAPPING, REDACTED_MAPPING]
    target = payload["targets"][0]
    assert [o["applies_to"] for o in target["obligations"]] == expected
    assert target["defects"][0]["detail"] == REDACTED_MAPPING
    assert [m["claim"] for m in payload["current"]["mentions"]] == expected
    assert payload["current"]["candidates"][0]["summary"] == REDACTED_MAPPING


def _literal_inventory(*, lines, **value):
    fact = dict(kind="FACT", polarity="REQUIRED", evidence=dict(lines=lines), **value)
    return InventoryWireV3(inventories=[dict(source_id="s1", obligations=[fact])])


def test_registered_literal_identity_restoration_and_tokenization():
    source = span("s1", "生效日期 2025-01-02 且 x>=10 且比例 >= 10%")
    index = EvidenceIndex([source])
    literals = {row[4]: row[0] for row in index.payload("s1")["literals"]}
    assert "2025-01-02" in literals
    assert ">=" in literals
    assert "10" in literals
    assert "10%" in literals

    by_ref = materialize_inventory_v3(
        _literal_inventory(lines=1, value_ref=literals["10%"]),
        role="verifier_1",
        sources=index,
        expected_source_ids=("s1",),
    )
    by_value = materialize_inventory_v3(
        _literal_inventory(lines=[1, 1], value_or_operator="10%"),
        role="verifier_1",
        sources=EvidenceIndex([source]),
        expected_source_ids=("s1",),
    )
    assert by_ref.inventories[0].obligations[0].value_or_operator == "10%"
    assert by_ref.inventories[0].obligations[0].id == by_value.inventories[0].obligations[0].id

    restored_index = EvidenceIndex([source])
    reloaded = InventoryResponse.model_validate_json(by_ref.model_dump_json())
    restore_inventory_evidence(
        reloaded,
        role="verifier_1",
        sources=restored_index,
        expected_source_ids=("s1",),
    )
    oid = reloaded.inventories[0].obligations[0].id
    assert restored_index.obligation_evidence["verifier_1", "s1", oid].text == source.text

    with pytest.raises(ValidationError, match="DUPLICATE_VALUE_SOURCE"):
        _literal_inventory(lines=1, value_ref=literals["10%"], value_or_operator="10%")


def test_literal_ref_cannot_escape_its_evidence_span():
    source = span("s1", "第一行无数字\n第二行 10%")
    index = EvidenceIndex([source])
    line2_lit = next(row[0] for row in index.payload("s1")["literals"] if row[4] == "10%")
    for bad_ref in ("l99", line2_lit):
        with pytest.raises(ValueError, match="UNGROUNDED_LITERAL"):
            materialize_inventory_v3(
                _literal_inventory(lines=1, value_ref=bad_ref),
                role="verifier_1",
                sources=index,
                expected_source_ids=("s1",),
            )


def test_full_width_formula_calls_remain_deterministically_recognized():
    assert _facts("SUM（x）")[1] == _facts("SUM(x)")[1]


def test_stage1_formula_operator_check_calendar_vs_division_and_compact_arithmetic():
    assert _operators("日/周/月") == set()
    assert _operators("日 / 周 / 月") == set()
    assert _operators("年/季/月/日") == set()
    assert _operators("排除退款") == set()
    assert _operators("x = -5") == set()
    assert _operators("比率 = 日/月") == {"/"}
    assert _operators("比率 = 日/月/年") == {"/"}
    assert _operators("按日/周/月统计") == set()
    assert _operators("按日/周统计") == set()
    assert _operators("A = x；按日/周统计") == set()
    assert _operators("活跃日/月天数") == {"/"}
    assert _operators("活跃日/月天数 × 100%") == {"/", "*"}
    assert _operators("毛利率 = 利润 / 收入，按日/周/月统计") == {"/"}
    assert _operators("比率 = 活跃日/月天数") == {"/"}
    assert _operators("日均销售额 = 销售额 / 天数") == {"/"}
    assert _operators("毛利率 = 利润 / 收入，按月统计") == {"/"}
    assert _operators("a / b") == {"/"}
    assert _operators("a减b") == {"-"}
    assert _operators("a减b + c") == {"+", "-"}
    assert _operators("收入×单价÷100") == {"*", "/"}
    assert _operators(" + ".join(["a"] * 600)) == {"+"}


def test_question_excerpt_ref_verbatim_ambiguous_duplicate_and_repair():
    long_line = "安全业务描述段落。" * 40
    source = span("p1_s1", long_line + "\n业务影响说明")
    index = EvidenceIndex([source])
    ref = index.payload("p1_s1")["refs"][0][0]
    expected_excerpt = long_line[:256]
    assert len(expected_excerpt) < len(long_line)

    wire = Stage1ExtractWireV3(
        sources=[
            dict(
                source_id="p1_s1",
                claims=[dict(lines=[1], term="金额", type="definition", claim="业务金额")],
            )
        ],
        questions=[
            dict(
                category="definition",
                question="业务定义需要确认",
                impact="影响业务解释",
                left_ref=ref,
                right_line=2,
            )
        ],
    )
    response = materialize_extract_v3(wire, version_id="v1", spans=[source], evidence=index)
    q = response.business_questions[0]
    assert q.left_line == 1 and q.right_line == 2
    assert q.left_quote == expected_excerpt and q.left_quote != long_line

    with pytest.raises(ValueError, match="SAME_QUESTION_LINE"):
        materialize_extract_v3(
            Stage1ExtractWireV3(
                sources=wire.sources,
                questions=[
                    dict(
                        category="definition",
                        question="同行冲突",
                        impact="影响",
                        left_ref=ref,
                        right_line=1,
                    )
                ],
            ),
            version_id="v1",
            spans=[source],
            evidence=index,
        )

    other = span("p1_s2", "另一段超长业务规则。" * 40 + "\n补充", start_line=3)
    ambiguous_index = EvidenceIndex([source, other])
    with pytest.raises(ValueError, match="UNKNOWN_REF"):
        materialize_extract_v3(
            Stage1ExtractWireV3(
                sources=[
                    dict(
                        source_id="p1_s1",
                        claims=[dict(lines=1, term="金额", type="definition", claim="口径")],
                    ),
                    dict(
                        source_id="p1_s2",
                        claims=[dict(lines=3, term="口径", type="definition", claim="补充")],
                    ),
                ],
                questions=[
                    dict(
                        category="definition",
                        question="歧义引用",
                        impact="影响",
                        left_ref="e1",
                        right_line=2,
                    )
                ],
            ),
            version_id="v1",
            spans=[source, other],
            evidence=ambiguous_index,
        )

    base_extract = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id="p1_s1",
                    claims=[dict(lines=1, term="金额", type="definition", claim="口径")],
                )
            ]
        ),
        version_id="v1",
        spans=[source],
        evidence=index,
    )
    base_digest = repair.digest(base_extract.model_dump())
    target = repair.RepairTarget(
        "t1",
        "p1_s1",
        ("CONDITION_OMISSION",),
        (),
        (base_extract.mentions[0].mention_id,),
        (),
        (),
        (index.full_line(1), index.full_line(2)),
        (),
        base_digest,
    )
    comp = repair.RepairComponent(target.target_id, (target,), target.records, ())
    _, decode = repair.repair_request([comp], base_extract, index)

    def add_questions(*questions):
        patch = dict(source_id="p1_s1", target_ids=["t1"], add_questions=list(questions))
        return repair._apply_batch(
            base_extract, decode(dict(patches=[patch]), True), [source], "v1"
        )

    repaired, *_ = add_questions(
        dict(
            category="condition",
            question="口径适用边界待确认",
            impact="影响指标统计",
            left_ref=ref,
            right_line=2,
        )
    )
    assert len(repaired.business_questions) == 1
    assert repaired.business_questions[0].left_quote == expected_excerpt
    assert repaired.business_questions[0].left_line == 1

    with pytest.raises(repair.PatchValidationError) as dup_exc:
        add_questions(
            dict(
                category="condition",
                question="A",
                impact="影响1",
                left_ref=ref,
                right_line=2,
            ),
            dict(
                category="condition",
                question="B",
                impact="影响2",
                left_line=1,
                right_line=2,
            ),
        )
    assert classify_validation_error(dup_exc.value) == "patch_duplicate_question"

    with pytest.raises(repair.PatchValidationError) as bad_exc:
        add_questions(
            dict(
                category="condition",
                question="未知摘录",
                impact="影响",
                left_ref="e99",
                right_line=2,
            )
        )
    assert classify_validation_error(bad_exc.value) == "patch_invalid_attribution"


def test_audit_payload_aliases_and_recursive_obligation_subdivision_read_only_claims():
    piece = Piece(
        [
            {"line_no": 1, "section_id": "s", "text": "基础口径说明"},
            {"line_no": 2, "section_id": "s", "text": "a=1 b=2 c=3 d=4 e=5"},
        ],
        [],
    )
    (source,) = group_spans(piece, 1)
    index = EvidenceIndex([source])
    extract = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=source.source_id,
                    claims=[
                        dict(
                            lines=2,
                            term="口径",
                            type="definition",
                            claim="a=1 b=2 c=3 d=4 e=5",
                        )
                    ],
                )
            ],
            questions=[
                dict(
                    category="definition",
                    question="第一行与第二行口径是否冲突",
                    impact="影响指标解释",
                    left_line=1,
                    right_line=2,
                )
            ],
        ),
        version_id="v1",
        spans=[source],
        evidence=index,
    )
    inv = materialize_inventory_v3(
        InventoryWireV3(
            inventories=[
                dict(
                    source_id=source.source_id,
                    obligations=[
                        dict(
                            kind="FACT",
                            polarity="REQUIRED",
                            evidence=dict(lines=2),
                            value_or_operator=str(i),
                        )
                        for i in range(1, 6)
                    ],
                )
            ]
        ),
        role="verifier_1",
        sources=index,
        expected_source_ids=(source.source_id,),
    ).inventories[0]
    own = {source.source_id: migration.InventoryPartitions(source.source_id, (inv,))}
    tight_audit = ModelBudget(window=64000, output=600, margin=100, audit_output=210)
    verifier = SimpleNamespace(
        role="verifier_1",
        model="v1",
        window=tight_audit,
        wire_limit=1_000_000,
        disable_thinking=True,
    )
    runner = Runner(
        SimpleNamespace(digest="d", strict_restrictions=True),
        None,
        SimpleNamespace(primary=verifier, verifiers=[verifier], base_url="u", policy_digest="p"),
        "v1",
        number=1,
    )
    runner.evidence = index
    dispatched_payloads = []

    def fake_invoke(model, stage, request, validate, node, children, **kwargs):
        payload = request[0]["payload"]
        src_row = payload["sources"][0]
        dispatched_payloads.append(payload)
        answer = dict(
            verdicts=[
                dict(
                    source_id=src_row["id"],
                    verdict="PASS",
                    dispositions=[
                        dict(obligation_id=o["id"], disposition="COVERED", claim_ids=["m1"])
                        for o in src_row["own_inventory"]
                    ],
                )
            ]
        )
        return validate(answer)

    runner.invoke = fake_invoke
    (verdict,) = runner.waves(verifier, piece, [source], extraction=extract, own=own)
    assert all(len(p["sources"][0]["own_inventory"]) <= 2 for p in dispatched_payloads)
    obligation_leaves = [p for p in dispatched_payloads if p["sources"][0]["own_inventory"]]
    assert len(obligation_leaves) == 3
    assert sorted(len(p["sources"][0]["own_inventory"]) for p in obligation_leaves) == [1, 2, 2]
    question_payloads = [p for p in obligation_leaves if p.get("questions")]
    assert len(question_payloads) == 1
    assert ".og" in question_payloads[0]["sources"][0]["id"]
    for p in obligation_leaves:
        row = p["sources"][0]
        assert row["allowed_claim_aliases"] == ["m1"]
        assert row["allowed_obligation_aliases"] == [
            f"o{i}" for i in range(1, len(row["own_inventory"]) + 1)
        ]
        assert len(row["claims"]) == 1
        assert all(claim.get("read_only") is True for claim in row["claims"])
    assert len(verdict.dispositions) == 5
    assert len({d.obligation_id for d in verdict.dispositions}) == 5
    validate_dispositions(
        own[source.source_id],
        verdict,
        allowed_claim_ids={extract.mentions[0].mention_id},
    )

    s1 = span("p1_s1", "口径一")
    s2 = span("p1_s2", "口径二", start_line=2)
    idx2 = EvidenceIndex([s1, s2])
    with pytest.raises(ValueError, match="UNKNOWN_ALIAS"):
        materialize_audit_v3(
            AuditWireV3(
                verdicts=[
                    dict(
                        source_id="p1_s1",
                        verdict="PASS",
                        dispositions=[
                            dict(obligation_id="o1", disposition="COVERED", claim_ids=["m2"])
                        ],
                    )
                ]
            ),
            role="verifier_1",
            sources=idx2,
            inventories={
                "p1_s1": SourceObligationInventory(
                    source_id="p1_s1", obligations=[inv.obligations[0]]
                )
            },
            claim_aliases={"p1_s1": {"m1": "claim_1"}},
            expected_source_ids=("p1_s1",),
        )


def test_cross_piece_per_wave_bindings_nullable_detail_and_per_finding_dedup():
    s1 = span("p1_s1", "口径A：按订单金额汇总")
    s2 = span("p2_s1", "口径B：按实付金额汇总")
    s3 = span("p3_s1", "口径C：按结算金额汇总")
    summaries = [
        (1, [(s1, {"claims": [{"term": "金额", "claim": "按订单金额汇总"}]})]),
        (2, [(s2, {"claims": [{"term": "金额", "claim": "按实付金额汇总"}]})]),
        (3, [(s3, {"claims": [{"term": "金额", "claim": "按结算金额汇总"}]})]),
    ]

    def finding(other, *, line=1, reverse=False, code="SCOPE_DRIFT", detail=None):
        evidence = [dict(source_id="p1_s1", lines=1), dict(source_id=other, lines=line)]
        if reverse:
            evidence.reverse()
        return dict(code=code, detail=detail, evidence=evidence)

    def blocking(*defects):
        return dict(verdict="FAIL_BLOCKING", defects=list(defects))

    class MultiWaveRunner:
        number = 0
        policy = SimpleNamespace(
            verifiers=[SimpleNamespace(role="verifier_1"), SimpleNamespace(role="verifier_2")]
        )

        def tree(self, model, name, stage, pieces, prepare, **kwargs):
            _, val_ab = prepare([pieces[0], pieces[1]])
            _, val_ac = prepare([pieces[0], pieces[2]])
            if model.role == "verifier_1":
                part_ab = val_ab(
                    blocking(
                        finding("p2_s1"),
                        finding("p2_s1", detail="仅 v1 报告的附加差异"),
                    )
                )
                part_ac = val_ac(blocking(finding("p3_s1")))
                return [part_ab, part_ac]
            part_ab_v2 = val_ab(
                blocking(
                    finding("p2_s1"),
                    finding("p2_s1", code="FORMULA_OR_UNIT_DRIFT", detail="仅 v2 报告的公式差异"),
                )
            )
            return [part_ab_v2]

    receipt = {"verifier_verdicts": {"verifier_1": {}, "verifier_2": {}}}
    diffs = []
    _cross_piece(MultiWaveRunner(), summaries, [], receipt, diffs)
    v1_w1_sources = sorted(
        {
            b["source_id"]
            for b in receipt["verifier_verdicts"]["verifier_1"]["doc_cross_piece_w1"]["bindings"]
        }
    )
    v1_w2_sources = sorted(
        {
            b["source_id"]
            for b in receipt["verifier_verdicts"]["verifier_1"]["doc_cross_piece_w2"]["bindings"]
        }
    )
    assert v1_w1_sources == ["p1_s1", "p2_s1"]
    assert v1_w2_sources == ["p1_s1", "p3_s1"]
    assert len(diffs) == 3
    all_findings = [(d["source_ids"], f["code"], f["detail"]) for d in diffs for f in d["findings"]]
    assert all_findings.count((["p1_s1", "p2_s1"], "SCOPE_DRIFT", None)) == 1
    assert (["p1_s1", "p2_s1"], "SCOPE_DRIFT", "仅 v1 报告的附加差异") in all_findings
    assert (["p1_s1", "p3_s1"], "SCOPE_DRIFT", None) in all_findings
    assert (["p1_s1", "p2_s1"], "FORMULA_OR_UNIT_DRIFT", "仅 v2 报告的公式差异") in all_findings

    a_multi = span("p1_s1", "口径A1")
    b_multi = span("p2_s1", "口径B1\n口径B2", start_line=5)
    multi_summaries = [
        (1, [(a_multi, {"claims": [{"term": "金额", "claim": "A1"}]})]),
        (2, [(b_multi, {"claims": [{"term": "金额", "claim": "B1/B2"}]})]),
    ]

    class OrderRunner:
        number = 0
        policy = SimpleNamespace(
            verifiers=[SimpleNamespace(role="verifier_1"), SimpleNamespace(role="verifier_2")]
        )

        def tree(self, model, name, stage, pieces, prepare, **kwargs):
            _, validate = prepare(pieces)
            reverse = model.role != "verifier_1"
            return [
                validate(
                    blocking(
                        finding("p2_s1", line=5, reverse=reverse, detail="同源不同行差异"),
                        finding("p2_s1", line=6, reverse=reverse, detail="同源不同行差异"),
                    )
                )
            ]

    order_receipt = {"verifier_verdicts": {"verifier_1": {}, "verifier_2": {}}}
    order_diffs = []
    _cross_piece(OrderRunner(), multi_summaries, [], order_receipt, order_diffs)
    assert len(order_diffs) == 1
    assert len(order_diffs[0]["findings"]) == 2
    assert all(f["source_ids"] == ["p1_s1", "p2_s1"] for f in order_diffs[0]["findings"])


def test_cross_piece_nested_findings_redacted_through_document_api(env, monkeypatch):
    client, settings, gateway = env
    settings.zone_a_max_batch_bytes = 24
    secret = "secret_phy_tbl_777"
    orig_call = gateway.call_semantic_stage

    def injected_call(*, stage, payload, **kwargs):
        answer = orig_call(stage=stage, payload=payload, **kwargs)
        if stage == "extract" and payload["sources"][0]["id"] == "p1_s1":
            row = answer["sources"][0]
            first_line = payload["sources"][0]["rows"][0][0]
            row["candidates"] = [
                dict(
                    lines=first_line,
                    term="指标甲",
                    summary="业务描述",
                    proposed_table_ref=secret,
                )
            ]
        if stage.startswith("cross_piece_audit"):
            sources = [s for p in payload["pieces"] for s in p["sources"]]
            return dict(
                verdict="FAIL_BLOCKING",
                defects=[
                    dict(
                        code="SCOPE_DRIFT",
                        detail=f"发现跨片冲突涉及 {secret}",
                        evidence=[
                            dict(source_id=sources[0]["id"], lines=sources[0]["rows"][0][0]),
                            dict(source_id=sources[-1]["id"], lines=sources[-1]["rows"][0][0]),
                        ],
                    )
                ],
            )
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", injected_call)
    url = upload(client, "# 第一部分\n口径说明甲\n# 第二部分\n口径说明乙")
    task = client.post(url + "/run").json()["data"]
    assert task["status"] == "verify_warning"
    doc_resp = client.get(f"/api/v1/knowledge/proj_kb/zone-a/documents/{task['doc_id']}")
    assert doc_resp.status_code == 200
    body = doc_resp.text
    assert secret not in body
    diffs = doc_resp.json()["data"]["verification_diffs"]
    cross_diffs = [d for d in diffs if d["code"] == "CROSS_PIECE_SEMANTIC_DEFECT"]
    assert cross_diffs and cross_diffs[0]["findings"][0]["detail"] == REDACTED_MAPPING


def test_overrun_recovery_requires_bound_call_reconciliation_and_replan(env, gateway, monkeypatch):
    client, settings, _ = env
    settings.stage1_max_model_calls_per_task = 2
    orig_respond = gateway.respond
    mode = {"value": "timeout"}

    def respond(stage, **kw):
        if mode["value"] == "timeout":
            raise TimeoutError("gateway timeout")
        if mode["value"] == "overrun":
            return error(stage, "MODEL_USAGE_OVERRUN")
        return orig_respond(stage, **kw)

    gateway.respond = respond
    url = upload(client, "short")
    task = client.post(url + "/run").json()["data"]
    tid = task["task_id"]
    timeout_cid = task["outstanding_call_id"]
    assert task["error_code"] == "MODEL_RESULT_UNKNOWN" and timeout_cid

    assert (
        client.post(url + "/retry", params={"reconciled_call_id": timeout_cid}).status_code == 200
    )
    mode["value"] = "overrun"
    task = client.post(url + "/run").json()["data"]
    overrun_cid = task["outstanding_call_id"]
    assert (
        task["error_code"] == "MODEL_USAGE_OVERRUN" and overrun_cid and overrun_cid != timeout_cid
    )
    doc_detail = client.get(f"/api/v1/knowledge/proj_kb/zone-a/documents/{task['doc_id']}").json()[
        "data"
    ]
    assert doc_detail["latest_task"]["outstanding_call_id"] == overrun_cid

    unchanged = client.post(url + "/retry", params={"reconciled_call_id": overrun_cid})
    assert unchanged.status_code == 409 and unchanged.json()["code"] == "TASK_NOT_RETRYABLE"
    with Session(client.app.state.engine) as db:
        assert not db.scalar(
            select(AuthAuditLog).filter_by(
                action="zone_a_call_reconciled", target_id=tid, reason_code=overrun_cid
            )
        )

    monkeypatch.setitem(STAGE1_BEHAVIORAL_REVISION, "repair_planning_application", "changed")

    no_confirm = client.post(url + "/retry")
    assert no_confirm.status_code == 409 and no_confirm.json()["code"] == "TASK_NOT_RETRYABLE"

    wrong_confirm = client.post(url + "/retry", params={"reconciled_call_id": timeout_cid})
    assert (
        wrong_confirm.status_code == 409 and wrong_confirm.json()["code"] == "STALE_RECONCILIATION"
    )

    with Session(client.app.state.engine) as db, db.begin():
        db.add(
            ZoneAMigrationCall(
                call_id="extra_unknown_call",
                task_id=tid,
                batch_number=1,
                stage="extract",
                role="primary",
                model_name=MODELS[0],
                request_sha256="0" * 64,
                state="unknown",
                error_code="MODEL_RESULT_UNKNOWN",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
    blocked_by_unknown = client.post(url + "/retry", params={"reconciled_call_id": overrun_cid})
    assert (
        blocked_by_unknown.status_code == 409
        and blocked_by_unknown.json()["code"] == "MODEL_RESULT_UNKNOWN"
    )
    with Session(client.app.state.engine) as db, db.begin():
        db.delete(db.get(ZoneAMigrationCall, "extra_unknown_call"))

    replan = client.post(url + "/retry", params={"reconciled_call_id": overrun_cid})
    assert replan.status_code == 200, replan.text
    fresh = replan.json()["data"]
    assert fresh["task_id"] != tid and fresh["stage"] == "queued"
    with Session(client.app.state.engine) as db:
        assert db.get(ZoneAMigrationTask, tid).stale_ignored
        assert db.scalar(
            select(AuthAuditLog).filter_by(
                action="zone_a_call_reconciled", target_id=tid, reason_code=overrun_cid
            )
        )

    mode["value"] = ""
    gateway.respond = orig_respond
    settings.stage1_max_model_calls_per_task = 20
    done = client.post(url.rsplit("/", 1)[0] + "/" + fresh["task_id"] + "/run").json()["data"]
    assert done["stage"] == "staged_candidate"


def test_cross_capacity_prediction_uses_production_receipt_findings_for_two_sources():
    base = estimate_stage("cross_piece_audit", sources=2, claims=2)
    dense = estimate_stage(
        "cross_piece_audit",
        sources=2,
        claims=2,
        dependency_count=4,
        finding_density=3,
    )
    assert dense.visible_tokens > base.visible_tokens
    assert dense.wire_bytes > base.wire_bytes

    s1 = span("p1_s1", "规则一\n规则二\n规则三\n规则四")
    s2 = span("p2_s1", "规则五\n规则六", start_line=5)
    summaries = [
        (1, [(s1, {"claims": [{"term": "甲", "claim": "规则", "lines": [1, 4]}]})]),
        (2, [(s2, {"claims": [{"term": "乙", "claim": "规则", "lines": [5, 6]}]})]),
    ]
    tight = ModelBudget(window=64000, output=600, margin=100, audit_output=420)
    verifier = SimpleNamespace(
        role="verifier_1",
        model="v1",
        window=tight,
        wire_limit=1_000_000,
        disable_thinking=True,
    )
    runner = Runner(
        SimpleNamespace(digest="d", strict_restrictions=True),
        None,
        SimpleNamespace(primary=verifier, verifiers=[verifier], base_url="u", policy_digest="p"),
        "v1",
        number=0,
    )
    invoked_paths = []

    def fake_invoke(model, stage, request, validate, node, children, **kwargs):
        invoked_paths.append(node.path)
        return validate(dict(verdict="PASS", defects=[]))

    runner.invoke = fake_invoke
    receipt_clean = {"verifier_verdicts": {"verifier_1": {}}, "defects_by_source": {}}
    _cross_piece(runner, summaries, [], receipt_clean, [])
    assert invoked_paths == [""]

    invoked_paths.clear()
    receipt_dense = {
        "verifier_verdicts": {
            "verifier_1": {
                "p1_s1": {
                    "defects": [{"code": "CONDITION_OMISSION"}] * 6,
                    "repair_hints": ["hint"] * 4,
                }
            }
        },
        "defects_by_source": {},
    }
    _cross_piece(runner, summaries, [], receipt_dense, [])
    assert len(invoked_paths) >= 2 and all(path != "" for path in invoked_paths)
    assert (
        migration._cross_finding_density(
            [(1, [(span("p1_s1.L.L", "a"), {}), (span("p1_s1.L.R", "b"), {})])],
            {"p1_s1.L": 10},
        )
        == 10
    )


def test_legacy_replacement_v1_preserves_frozen_plan_and_resumes_end_to_end(env):
    import json
    from hashlib import sha256

    from sqlalchemy.orm import sessionmaker

    from semantica_agent.modules.documents.checkpoints import (
        Checkpoints,
        stage1_limits,
    )
    from semantica_agent.modules.documents.models import ZoneADocumentVersion
    from semantica_agent.modules.operations.model_policy import resolve_model_policy
    from semantica_agent.semantic_audit.wire import canonical_bytes

    assert (
        sha256(migration._LEGACY_PROMPTS["extract"].encode()).hexdigest()
        == "2a28762958a3972be9018f589ab7ad71710b9b87095edefc670df560fa2922a4"
    )
    assert (
        sha256(
            canonical_bytes(migration._legacy_schema_dict(migration._SCHEMAS["inventory"]))
        ).hexdigest()
        == "4c45e6091652a7725155f932b8cfa9d21eb173898f33d727291760a4e5565ac7"
    )

    client, settings, gateway = env
    tight = ModelBudget(window=16000, output=2000, margin=100, audit_output=2000)
    for model_name in MODELS:
        settings.platform_model_budgets[model_name] = tight
    doc_text = "\n".join(f"阈值 = {n}%" for n in range(1, 101))
    url = upload(client, doc_text)
    tid = url.split("/")[-1]
    engine = client.app.state.engine
    policy = resolve_model_policy(engine, settings, protocol_version="semantic_v2")
    with Session(engine) as db:
        task = db.get(ZoneAMigrationTask, tid)
        version = db.get(ZoneADocumentVersion, task.version_id)
        raw_lines = json.loads(version.lines_json)
        raw_sections = json.loads(version.sections_json)
        legacy_pieces, legacy_digest = migration.prepare_plan(
            settings,
            policy,
            raw_lines,
            raw_sections,
            version.parser_version,
            version.content_sha256,
            "knowledge_only",
            legacy_replacement=True,
        )
        assert [len(p.lines) for p in legacy_pieces] == [100]
        cp = Checkpoints(
            sessionmaker(engine),
            tid,
            task.attempt_count,
            legacy_digest,
            limits=stage1_limits(settings),
        )
        cp.repair_protocol = "replacement-v1"
    cp.freeze_semantic_v3(
        legacy_pieces, policy.primary.model, ",".join(v.model for v in policy.verifiers)
    )
    done = client.post(url + "/run").json()["data"]
    assert done["stage"] == "staged_candidate" and done["error_code"] is None
    assert gateway.calls
    for _, _, payload in gateway.calls:
        for row in payload.get("sources", ()):
            assert "literals" not in row
            assert "allowed_claim_aliases" not in row
            assert "allowed_obligation_aliases" not in row
    assert legacy_digest == migration.plan_digest_v3(
        policy,
        version.parser_version,
        version.content_sha256,
        "knowledge_only",
        legacy_pieces,
        limits=stage1_limits(settings),
        repair_protocol="replacement-v1",
    ) and legacy_digest != migration.plan_digest_v3(
        policy,
        version.parser_version,
        version.content_sha256,
        "knowledge_only",
        legacy_pieces,
        limits=stage1_limits(settings),
        repair_protocol="obligation-patch-v1",
    )
    single_piece = Piece([{"line_no": 1, "section_id": "s", "text": "a=1 b=2 c=3"}], [])
    (single_span,) = group_spans(single_piece, 1)
    single_idx = EvidenceIndex([single_span], include_literals=False)
    single_ext = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=single_span.source_id,
                    claims=[dict(lines=[1, 1], term="k", type="definition", claim="a=1 b=2 c=3")],
                )
            ]
        ),
        version_id="v1",
        spans=[single_span],
        evidence=single_idx,
    )
    single_inv = materialize_inventory_v3(
        InventoryWireV3(
            inventories=[
                dict(
                    source_id=single_span.source_id,
                    obligations=[
                        dict(
                            kind="FACT",
                            polarity="REQUIRED",
                            evidence=dict(lines=[1, 1]),
                            value_or_operator=str(i),
                        )
                        for i in (1, 2, 3)
                    ],
                )
            ]
        ),
        role="verifier_1",
        sources=single_idx,
        expected_source_ids=(single_span.source_id,),
    ).inventories[0]
    legacy_runner = Runner(
        SimpleNamespace(digest="d", strict_restrictions=False, repair_protocol="replacement-v1"),
        None,
        policy,
        "v1",
        number=1,
    )
    legacy_runner.evidence = single_idx
    seen_children = []

    def inspect_invoke(model, stage, request, validate, node, children, **kwargs):
        seen_children.append(children())
        row = request[0]["payload"]["sources"][0]
        return validate(
            dict(
                verdicts=[
                    dict(
                        source_id=row["id"],
                        verdict="PASS",
                        dispositions=[
                            dict(obligation_id=o["id"], disposition="COVERED", claim_ids=["m1"])
                            for o in row["own_inventory"]
                        ],
                    )
                ]
            )
        )

    legacy_runner.invoke = inspect_invoke
    legacy_runner.waves(
        policy.verifiers[0],
        single_piece,
        [single_span],
        extraction=single_ext,
        own={
            single_span.source_id: migration.InventoryPartitions(
                single_span.source_id, (single_inv,)
            )
        },
    )
    assert seen_children == [[]]


def test_stage_specific_prompt_guidance_is_internally_consistent():
    assert "allowed_claim_aliases" in PROMPTS["audit"]
    assert "allowed_obligation_aliases" in PROMPTS["audit"]
    assert "allowed_claim_aliases" not in PROMPTS["extract"]
    assert "allowed_claim_aliases" not in PROMPTS["inventory"]
    assert "allowed_claim_aliases" not in PROMPTS["cross_piece_audit"]
    assert "value_ref" in PROMPTS["inventory"]
    assert "value_ref" not in PROMPTS["audit"]
    assert "value_ref" not in PROMPTS["cross_piece_audit"]
    assert "proposed_column" not in _KNOWLEDGE_PROMPTS["extract"]
