"""S12.2 gold revisions are validated independently of persistence and execution."""

import pytest

from semantica_agent.modules.evaluation.gold import Gold


def test_draft_needs_an_answer_or_a_reference_before_approval():
    draft = Gold(question="  怎样申请报销？  ")
    draft.validate_scope("knowledge_only")
    with pytest.raises(ValueError):
        draft.validate_scope("knowledge_only", approve=True)
    assert draft.question == "怎样申请报销？"
    for fields in (
        {"expected_answer": "按流程提交材料。"},
        {"references": ["quick_base/报销.md#L2-L5", "concept:finance__claims"]},
    ):
        Gold(question=draft.question, **fields).validate_scope("knowledge_only", approve=True)


BASE = {"question": "上月出票量是多少？", "expected_answer": "以出票日汇总。"}
SQL = {
    "gold_sql": "SELECT SUM(cnt) AS total FROM hive.demo.sales WHERE day_num = '20261101'",
    "dialect": "Presto",
    "comparison": {"ordered": False, "tolerance": 0.01, "columns": ["total"]},
}


def test_only_warehouse_can_review_a_complete_read_only_query(caplog):
    Gold(**BASE).validate_scope("warehouse", approve=True)
    for dialect in ("Presto", "Doris"):
        gold = Gold(**BASE, **{**SQL, "dialect": dialect})
        gold.validate_scope("warehouse", approve=True)
        with pytest.raises(ValueError):
            gold.model_copy(
                update={"gold_sql": "WITH t AS (SHOW INVALID_MARKER) SELECT 1"}
            ).validate_scope("warehouse")
        assert "INVALID_MARKER" not in caplog.text
        with pytest.raises(ValueError):
            gold.validate_scope("knowledge_only")
    for key in SQL:
        for partial in ({key: SQL[key]}, {k: v for k, v in SQL.items() if k != key}):
            with pytest.raises(ValueError):
                Gold(**BASE, **partial).validate_scope("warehouse")
    for statement in (
        "DELETE FROM hive.demo.sales",
        "SHOW INVALID_MARKER",
        "SELECT 1; SELECT 2",
        "SELECT unapproved(cnt) FROM hive.demo.sales",
        "【仅展示】SELECT ? FROM hive.demo.sales",
    ):
        with pytest.raises(ValueError) as error:
            Gold(**BASE, **{**SQL, "gold_sql": statement}).validate_scope("warehouse")
        assert "INVALID_MARKER" not in str(error.value) + caplog.text


def test_knowledge_questions_must_not_smuggle_physical_bindings_in_text_or_refs():
    for ref in (
        "table:demo",
        "B:orders",
        "field:sales.amount",
        "dataset:sales",
        "mapping:shop__orders",
        "binding:air__net",
        "b_zone/tables/sales.yaml",
        "hive.demo.sales",
        "ＨＩＶＥ．demo．sales",
    ):
        with pytest.raises(ValueError):
            Gold(**BASE, references=[ref]).validate_scope("knowledge_only")
    for key in ("question", "expected_answer", "clarifications"):
        text = "核对 `hive` . `demo` . `sales` 的口径"
        with pytest.raises(ValueError):
            Gold(**{**BASE, key: [text] if key == "clarifications" else text}).validate_scope(
                "knowledge_only"
            )
    Gold(**BASE, references=["hive.demo.sales"]).validate_scope("warehouse")
    with pytest.raises(ValueError):
        Gold(**BASE).validate_scope("unknown")


def test_safe_ticket_summary_survives_but_sensitive_data_is_rejected_in_every_field():
    Gold(
        question="联系[已脱敏]确认口径？",
        references=["doc_0123456789abcd", "metric:air__net_sales_amt", "field:sales.net_amount"],
        clarifications=["按出票时间"],
    ).validate_scope("warehouse", approve=True)
    for sensitive in (
        "Ｂｅａｒｅｒ example",
        "sample@example.org",
        "手机 138 0000 0000",
        "身份证号",
        "api_key=demo",
        "https://example.org/link",
        "客户编号:ABC123",
    ):
        for change in (
            {"question": sensitive},
            {"expected_answer": sensitive},
            {"references": [sensitive]},
            {"clarifications": [sensitive]},
            {"gold_sql": f"SELECT '{sensitive}' FROM hive.demo.sales"},
            {"comparison": {**SQL["comparison"], "columns": [sensitive]}},
        ):
            with pytest.raises(ValueError) as error:
                Gold(**{**BASE, **SQL, **change}).validate_scope("warehouse")
            assert sensitive not in str(error.value)


def test_bounds_and_comparison_types_are_checked_before_review():
    maximum = ["长" * 200] * 32
    Gold(
        question="题" * 512,
        expected_answer="答" * 2000,
        references=maximum,
        clarifications=maximum,
        gold_sql="SELECT 1",
        dialect="Doris",
        comparison={"ordered": True, "tolerance": 1, "columns": maximum},
    ).validate_scope("warehouse", approve=True)
    for patch in (
        {"question": " "},
        {"question": "长" * 513},
        {"expected_answer": "长" * 2001},
        {"references": [""]},
        {"clarifications": ["口径一\n口径二"]},
        {"references": ["长" * 201]},
        {"clarifications": maximum + ["多"]},
        {"dialect": "Other"},
        {"gold_sql": "x" * 8001},
        {"approved": True},
    ):
        with pytest.raises(ValueError):
            Gold(**{**BASE, **patch})
    for patch in (
        {"ordered": "false"},
        {"tolerance": -0.1},
        {"tolerance": 1.1},
        {"tolerance": float("nan")},
        {"columns": []},
        {"columns": [" "]},
        {"columns": maximum + ["多"]},
        {"execute": True},
    ):
        with pytest.raises(ValueError):
            Gold(**BASE, comparison={**SQL["comparison"], **patch})


def test_knowledge_cannot_hide_sql_inside_a_business_field():
    for text in ["SELECT 1", "执行 select amount from orders", "drop table orders"]:
        with pytest.raises(ValueError):
            Gold(question=text).validate_scope("knowledge_only")
