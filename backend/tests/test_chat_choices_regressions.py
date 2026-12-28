"""Regression coverage for intent and release-local choice evidence."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_build_sources import prepare_warehouse
from test_chat_choices import MAIN, SALES
from test_join_proofs import release
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.chat.choices import assess, explanation_only
from semantica_agent.modules.mcp import evidence
from semantica_agent.modules.query.targets import UNKNOWN

TABLE = "hive.air_dw.dws_air_ticket_sales_1d"
RATIO = "metric:air__refund_ticket_ratio"


@pytest.fixture
def snapshot(warehouse):
    prepare_warehouse(warehouse)
    snapshot = replace(release(warehouse)(), a_recall_enabled=True)
    view = snapshot.manifest
    nodes = {node["id"]: node for node in view["graph"]}
    columns = nodes["table:" + TABLE]["payload"]["columns"]
    next(c for c in columns if c["name"] == "main_carrier")["comment"] = "航线类型"
    next(c for c in columns if c["name"] == "issue_ticket_cnt")["comment"] = (
        "仅计有效订单的出票张数"
    )
    return snapshot, nodes


def decide(snapshot, question, *terms, with_ambiguities=False):
    current, nodes = snapshot
    current.manifest["mentions"] = [
        dict(
            normalized_term=term,
            mention_role="primary_def",
            mention_id="other_table:" + term,
            effective_from=None,
            effective_to=None,
        )
        for term in terms
    ]
    ctx = SimpleNamespace(
        project_id=current.project_id,
        release_id=None,
        evidence={},
        _choice_search=(current, "ABC", question),
    )
    groups = (
        evidence.ambiguities(question, nodes, current.manifest["evidence"], True)
        if with_ambiguities
        else []
    )
    result = dict(
        a_zone_chunks=[{}],
        b_zone_tables=[],
        c_zone_hits=[],
        ambiguity_candidates=groups,
    )
    return assess(None, ctx, result, "warehouse", question), result["b_zone_tables"]


def test_dictionary_terms_only_cover_visible_fields_of_the_matched_metric(snapshot):
    current, nodes = snapshot
    for expected_refs, question, term in [
        (
            [MAIN, SALES],
            "请帮我查询最近7天（day_num 从 20261220 到 20261226）按航线类型拆解的机票净销售额数据",
            "DAY_NUM",
        ),
        ([SALES], "查询航线类型的机票净销售额", "航线类型"),
        ([SALES], "查询 issued 的机票净销售额", "issued"),
        ([RATIO], "查询 issue_ticket_cnt 的当期退票张数率", "issue_ticket_cnt"),
    ]:
        decision, _ = decide(snapshot, question, term)
        assert decision.can_generate_sql and decision.selected_refs == expected_refs, question

    decision, _ = decide(snapshot, "查询航线类型的机票净销售额", "航")
    assert decision.reason == UNKNOWN and not decision.can_generate_sql

    field = "field:air.sales.main_carrier"
    for row in (nodes[field], current.manifest["evidence"][field]):
        row["payload"]["extended_metadata"] = {"hidden": True}
    for question, terms in [
        ("统计有效订单量", ["有效订单"]),
        ("按承运人统计有效订单量", ["有效订单"]),
        ("查询有效订单和机票净销售额", ["有效订单"]),
        ("查询有效订单量和机票净销售额", ["有效订单"]),
        ("查询 day_num 有效订单和机票净销售额", ["day_num", "有效订单"]),
        ("查询 order_id 和机票净销售额", ["order_id"]),
        ("查询航线类型的机票净销售额", ["航线类型"]),
    ]:
        decision, _ = decide(snapshot, question, *terms)
        assert decision.reason == UNKNOWN and not decision.can_generate_sql, question


def test_grouping_requires_a_visible_supported_field_in_the_metric_dataset(snapshot):
    current, nodes = snapshot
    # MAIN is a role-free supported binding on SALES & RATIO; grouping by its raw field/comment
    # passes MAIN into selected_refs so grounding & S09 enforce the exact binding & filter.
    for dimension in ("main_carrier", "航线类型"):
        decision, _ = decide(snapshot, f"按{dimension}统计净票款")
        assert decision.can_generate_sql and set(decision.selected_refs) == {SALES, MAIN}, dimension
    decision, _ = decide(snapshot, "按航线类型汇总当期退票张数率")
    assert decision.can_generate_sql and set(decision.selected_refs) == {RATIO, MAIN}

    # Single-char substring, unbound fields, Chinese-comma compound unknown dimensions must fail.
    for bad_query in (
        "按航统计净票款",
        "按issued统计净票款",
        "按day_num统计净票款",
        "按出票承运人和未知渠道统计净票款",
        "按出票承运人，未知渠道统计净票款",
        "按出票承运人和issued统计净票款",
    ):
        decision, _ = decide(snapshot, bad_query)
        assert decision.reason == "缺少可验证的分组维度。" and not decision.can_generate_sql, (
            bad_query
        )

    # Role-aliased binding must require explicit role selection (not raw column fallback).
    for row in (nodes[MAIN], current.manifest["evidence"][MAIN]):
        row["payload"]["role_alias"] = "operating_carrier"
    decision, _ = decide(snapshot, "按航线类型统计净票款")
    assert decision.reason == "缺少可验证的分组维度。" and not decision.can_generate_sql
    for row in (nodes[MAIN], current.manifest["evidence"][MAIN]):
        row["payload"].pop("role_alias", None)

    # Unsupported dimension & expired binding must fail closed.
    concept = nodes[MAIN]["payload"]["concept_ref"]
    for row in (nodes[SALES], current.manifest["evidence"][SALES]):
        row["payload"]["supported_dimensions"] = [
            c for c in row["payload"].get("supported_dimensions", []) if c != concept
        ]
        row["payload"]["unsupported_dimensions"] = [concept]
    for dimension in ("未知渠道", "order_id", "day_num2", "main_carrier", "航线类型"):
        decision, _ = decide(snapshot, f"按{dimension}统计净票款")
        assert decision.reason == "缺少可验证的分组维度。" and not decision.can_generate_sql, (
            dimension
        )

    # Even if supported_dimensions is restored, an expired binding still fails closed.
    for row in (nodes[SALES], current.manifest["evidence"][SALES]):
        row["payload"]["supported_dimensions"] = [
            *row["payload"].get("supported_dimensions", []),
            concept,
        ]
        row["payload"]["unsupported_dimensions"] = []
    orig_main_batch = current.manifest["evidence"][MAIN]["batch_id"]
    current.manifest["evidence"][MAIN]["batch_id"] = "obsolete"
    for dimension in ("main_carrier", "航线类型"):
        decision, _ = decide(snapshot, f"按{dimension}统计净票款")
        assert decision.reason == "缺少可验证的分组维度。" and not decision.can_generate_sql, (
            dimension
        )
    current.manifest["evidence"][MAIN]["batch_id"] = orig_main_batch

    # Independently test expired field evidence (with MAIN active) -> fails closed cleanly.
    main_field = "field:air.sales.main_carrier"
    orig_field_batch = current.manifest["evidence"][main_field]["batch_id"]
    current.manifest["evidence"][main_field]["batch_id"] = "obsolete"
    decision, _ = decide(snapshot, "按航线类型统计净票款")
    assert decision.reason == "缺少可验证的分组维度。" and not decision.can_generate_sql
    current.manifest["evidence"][main_field]["batch_id"] = orig_field_batch

    # Independently test broken expression_dependencies on a derived metric -> fails closed cleanly.
    orig_deps = list(nodes[RATIO]["payload"].get("expression_dependencies", []))
    for row in (nodes[RATIO], current.manifest["evidence"][RATIO]):
        row["payload"]["expression_dependencies"] = ["metric:air__missing_dep"]
    decision, _ = decide(snapshot, "按航线类型汇总当期退票张数率")
    assert decision.reason == "缺少可验证的分组维度。" and not decision.can_generate_sql
    for row in (nodes[RATIO], current.manifest["evidence"][RATIO]):
        row["payload"]["expression_dependencies"] = orig_deps

    # Hidden field in compound grouping must fail (both direct and with concept ambiguity).
    hidden_field = "field:air.sales.os_type"
    for row in (nodes[hidden_field], current.manifest["evidence"][hidden_field]):
        row["payload"]["extended_metadata"] = {"hidden": True}
    for bad_compound in (
        "按出票承运人和os_type统计净票款",
        "按承运人、未知渠道统计净票款",
        "按承运人、os_type统计净票款",
    ):
        decision, _ = decide(snapshot, bad_compound, with_ambiguities=True)
        assert decision.reason == "缺少可验证的分组维度。" and not decision.can_generate_sql, (
            bad_compound
        )

    # Ambiguous metric clarification must still propagate matched bound dimension refs per option.
    ambig_metrics = ("metric:air__raw_issue_ticket_cnt", "metric:air__refund_ticket_cnt")
    for ref in ambig_metrics:
        for row in (nodes[ref], current.manifest["evidence"][ref]):
            ai_ctx = dict(row["payload"].get("ai_context") or {})
            ai_ctx["synonyms"] = [*ai_ctx.get("synonyms", []), "业务张数"]
            row["payload"]["ai_context"] = ai_ctx
    decision, _ = decide(snapshot, "按 main_carrier 统计业务张数", with_ambiguities=True)
    assert not decision.can_generate_sql and len(decision.options) == 2
    assert {frozenset(opt["selected_refs"]) for opt in decision.options} == {
        frozenset({MAIN, ambig_metrics[0]}),
        frozenset({MAIN, ambig_metrics[1]}),
    }


@pytest.mark.parametrize(
    "question",
    [
        "仅做知识解答，请解释机票净销售额的统计口径，不需要执行 SQL",
        "不用查询，机票净销售额怎么算？",
        "机票净销售额的定义，仅限口径说明，不必取数",
        "机票净销售额支持按哪些维度拆解？",
        "支持哪些维度，适用范围有哪些，不要生成SQL？",
        "请解释机票净销售额，支持哪些维度，适用范围是什么？",
        "机票净销售额的统计口径适用范围是什么？",
        "请解释机票净销售额的统计口径支持哪些维度？",
        "查询净票款的定义，不必取数",
        "不用查询，查询净票款的定义",
    ],
)
def test_definition_and_metadata_requests(question):
    assert explanation_only(question)


@pytest.mark.parametrize(
    "question",
    [
        "不用查询，不要生成 SQL",
        "仅做知识解答",
        "不用解释净票款，不必取数",
        "查数后告诉我净票款支持哪些维度",
        "解释净票款，不用查询但给出上月数值",
        "解释净票款，仅需口径说明并导出明细",
        "支持按哪些维度拆解，统计净票款",
        "查询净票款支持哪些维度",
        "解释净票款，支持哪些维度拆解最近七天的数据",
    ],
)
def test_disclaimers_cannot_hide_data_requests(question):
    assert not explanation_only(question)


def test_physical_grain_requires_a_current_verified_declaration(snapshot):
    current, nodes = snapshot
    table = nodes["table:" + TABLE]
    proof = dict(
        source="verified_declaration",
        columns=["day_num", "main_carrier"],
        schema_core_hash=table["schema_core_hash"],
    )
    current.manifest["grain_proofs"] = {TABLE: proof}

    def grain():
        decision, (physical,) = decide(snapshot, "统计净票款")
        assert decision.can_generate_sql and physical["table_fqn"] == TABLE
        return physical["grain"]

    table["payload"]["grain_candidates"] = ["day_num"]
    assert grain() == "day_num"
    table["payload"]["grain_candidates"] = []
    assert grain() == "day_num、main_carrier"
    # Pre-populated empty-grain B-zone table hit is also backfilled.
    ctx = SimpleNamespace(
        project_id=current.project_id,
        release_id=None,
        evidence={},
        _choice_search=(current, "ABC", "统计净票款"),
    )
    pre_hit = dict(
        a_zone_chunks=[{}],
        b_zone_tables=[dict(table_fqn=TABLE, layer="DWS", grain="", partition_columns=["day_num"])],
        c_zone_hits=[],
        ambiguity_candidates=[],
    )
    assess(None, ctx, pre_hit, "warehouse", "统计净票款")
    assert pre_hit["b_zone_tables"][0]["grain"] == "day_num、main_carrier"
    for change in (dict(source="verified_b1"), dict(schema_core_hash="old"), dict(columns=[])):
        current.manifest["grain_proofs"][TABLE] = {**proof, **change}
        assert grain() == ""
