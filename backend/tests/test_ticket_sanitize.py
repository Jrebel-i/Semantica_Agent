"""Only the redacted presentation of an S09 plan may enter the ticket corpus."""

import pytest

from semantica_agent.core.errors import AppError
from semantica_agent.modules.evaluation import sanitize


@pytest.mark.parametrize("project", [sanitize.question, sanitize.label])
def test_business_text_survives_but_identifiers_do_not(project):
    for text in ("近30天有效订单的日均 GMV 是多少？", "按出票日，剔除测试单", "2025年第三季度同比"):
        assert project(text) == text
    for value in (
        "139 0000 1234",
        "１３９００００１２３４",
        "demo@example.invalid",
        "11010119990101123X",
        "6220-1234-5678-0000",
    ):
        assert project("查询" + value + "的订单") == "查询[已脱敏]的订单"


@pytest.mark.parametrize("project", [sanitize.question, sanitize.label])
@pytest.mark.parametrize(
    "text",
    [
        "",
        None,
        "   ",
        "查看附件中的订单",
        "报表.xlsx",
        "名单．ＣＳＶ",
        "图.png",
        "下载 https：//example.invalid/report",
        "明细见 example.com",
        "www.example.org",
        "订单|姓名|状态",
        "订单,客户,1234",
        "姓名：示例，工号：123，金额：50",
        "姓名是示例",
        "查张三的订单",
        "查询客户编号A1234",
        "身份证号：11010119990101123X",
        "员工,部门,薪资\n示例,测试部,3000",
        "查询user_id=123",
        "订单\t1\t示例",
        "token：隐藏",
        "ｓｋ－演示",
        "Bearer placeholder",
        "口令为测试",
        "密\u200b钥",
        "查询ＡＰＩ＿ＫＥＹ对应订单",
        "看一下 SELECT x FROM t",
        "查看[内部资料](私有地址)",
        "{}",
        "a" * 42,
        "不允许\x00控制符",
        "1.2.3.4",
    ],
)
def test_unsafe_text_fails_with_a_constant_error(project, text):
    with pytest.raises(AppError) as e:
        project(text)
    assert (e.value.status_code, e.value.code, e.value.data) == (422, "TICKET_UNSAFE", None)
    assert not text or text not in e.value.message


def test_question_and_label_limits_are_not_silent_truncation():
    long_text = "有效订单" * 50
    assert sanitize.question(long_text) == long_text
    with pytest.raises(AppError):
        sanitize.label(long_text)
    with pytest.raises(AppError):
        sanitize.question(long_text * 3)


@pytest.mark.parametrize("dialect", ["Doris", "Presto"])
def test_display_sql_keeps_relations_but_no_literals_or_comments(dialect):
    from semantica_agent.modules.query.syntax import parse_readonly

    raw = (
        "WITH issued AS (SELECT /* 备注内容 */ terminal_id, ticket_no, "
        "CASE WHEN valid = TRUE THEN 'a''b' ELSE NULL END AS flag "
        "FROM hive.air_dw.dwd_air_order_issue_di WHERE day_num = 20250101) "
        "SELECT t.terminal_id, COUNT(t.ticket_no) AS orders FROM issued t "
        "JOIN hive.air_dw.dim_client_terminal d ON t.terminal_id = d.terminal_id "
        "WHERE d.day_num = 20250101 AND d.name LIKE '%个人资料%' "
        "GROUP BY t.terminal_id HAVING COUNT(t.ticket_no)>13 LIMIT 27 -- 内部值"
    )
    example = sanitize.sql(raw, dialect)
    assert example.startswith("【仅展示】")
    for value in ("备注内容", "TRUE", "'", "NULL", "20250101", "个人资料", "13", "27", "内部值"):
        assert value not in example
    assert example.count("?") == 8
    assert "JOIN hive.air_dw.dim_client_terminal" in example
    assert "GROUP BY t.terminal_id" in example
    with pytest.raises(ValueError):
        parse_readonly(example, dialect)
    with pytest.raises(ValueError):
        parse_readonly(sanitize.sql("SELECT COUNT(*) FROM hive.air.orders", dialect), dialect)


@pytest.mark.parametrize(
    "raw",
    [
        "SELECT x AS api_key FROM hive.d.orders",
        "SELECT x AS alice_13800000000 FROM hive.d.orders",
        'SELECT x AS "测试姓名" FROM hive.d.orders',
        "WITH sk_example AS (SELECT id FROM hive.d.orders) SELECT id FROM sk_example",
        "SELECT x FROM hive.d.orders AS private_token",
        "SELECT x AS AKIA0123456789012345 FROM hive.d.orders",
        "SELECT x AS a98765bcde123456fghi FROM hive.d.orders",
        "SELECT x AS contact_email FROM hive.d.orders",
        "SELECT password FROM hive.d.orders",
        "SELECT x FROM hive.d.orders; DELETE FROM hive.d.orders",
        "SELECT system('x') FROM hive.d.orders",
        "UPDATE hive.d.orders SET x=0",
        "SELECT 'unclosed",
        None,
    ],
)
def test_private_aliases_and_unverifiable_sql_are_rejected(raw):
    with pytest.raises(AppError) as e:
        sanitize.sql(raw, "Presto")
    assert e.value.status_code == 422 and e.value.code == "TICKET_UNSAFE"
    assert not raw or raw not in e.value.message


def test_sql_typed_literals_and_unknown_dialect():
    for dialect in ("Doris", "Presto"):
        template = sanitize.sql(
            "SELECT CAST(price AS DECIMAL(15,3)), -2.50 FROM hive.dw.task_log "
            "WHERE tags IN ('x','y') AND active IS NOT NULL",
            dialect,
        )
        assert "DECIMAL(?, ?)" in template
        assert "task_log" in template
        assert template.count("?") == 6
        assert not any(c.isdigit() for c in template)
    with pytest.raises(AppError):
        sanitize.sql("SELECT x FROM hive.d.orders", "Other")


def test_review_recheck_is_idempotent_for_masked_questions_and_s09_identifiers():
    from test_query_grain import LEFT, RIGHT, SQL

    text = "引用表中近一个月的订单数是多少？"
    for original in [
        text,
        "查 demo@example.invalid 的近30天订单",
        "查 １３９００００１２３４ 的订单",
    ]:
        stored = sanitize.question(original)
        assert sanitize.question(stored) == stored
        assert sanitize.label(stored) == stored
    for dialect in ("Presto", "Doris"):
        display = sanitize.sql(SQL, dialect)
        assert LEFT in display and RIGHT in display and display.count("?") == 2
    for link in (LEFT, "https://" + LEFT, "www.internal.example", "报表 hive.air.orders.csv"):
        with pytest.raises(AppError):
            sanitize.question(link)


@pytest.mark.parametrize(
    "value",
    [
        "收货人 林示例，地址测试路3号",
        "用户ID：A1234",
        "name: private_example",
        "订单号 A-001",
        "结果行: 张三, 100",
        "查询 sda_sa_示例",
        "客户手机号为测试",
        "委托人：示例",
        "请查微信号abc",
        "查看 139_0000_1234 的明细",
    ],
)
def test_labeled_personal_data_is_not_suitable_for_few_shot(value):
    with pytest.raises(AppError):
        sanitize.question(value)
