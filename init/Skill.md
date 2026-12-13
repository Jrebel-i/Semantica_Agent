---
name: semantica-knowledge-and-sql-retrieval
description: Semantica DataAgent 标准问数检索、C/A/B 三区口径对齐、Doris/Presto 方言 SQL 校验与全量结果文件化分析技能。处理任何指标口径问答、数仓表/血缘探查或在线取数任务时必加载此技能。
version: 2.0.0
metadata:
  domain: data-warehouse-and-semantic-layer
  compatible_agents:
    - pi
    - claude-code
    - codex
  mcp_server_pattern: https://dataagent.internal.corp/mcp/{project_id}
---

# Semantica 问数检索与可信取数执行协议 (SKILL.md)

本技能定义在 Semantica DataAgent 项目空间（`{{PROJECT_ID}}`）内，通过 MCP 工具链完成**零幻觉口径检索、维度码值对齐、多口径澄清、三重校验 SQL 编写与沙箱文件化数据分析**的标准作业细则。

**快照与查询准入**　只使用当前用户获准查看的同版证据。`lineage_only` 仅供血缘追溯，不能选表、查维值或取样。缺失映射、已隔离或未核实的依赖只解释原因，禁止绕过限制生成 SQL。疑似改名和 ETL 证据只可送审。重验发布前不得使用候选。历史计划执行前须复核当前权限、实际结构和版本，版本变化需重新校验并由本人确认。

## 1. 项目空间模式前置判定

开始检索前，先依据 `search_knowledge` 返回的 `project_type` 或工作区环境变量判定执行分支：

| 项目类型 (`project_type`) | 知识分区构成 | 允许调用的 MCP 工具集 | 交付物形态 |
| :--- | :--- | :--- | :--- |
| `warehouse` | A 区文档 + B 区 DTB 物理表/血缘 + C 区本体语义 | 全部 10 个 MCP 工具 | 审定口径引用 + 三重校验只读 SQL + 两步确认取数结果与沙箱统计摘要 |
| `knowledge_only` | 仅 A 区文档 + C 区本体语义（无 B 区数仓表） | `search_knowledge`, `read_knowledge_doc`, `request_clarification`, `report_knowledge_gap` | 概念/指标业务定义、条款边界对比、A/C 区行号级溯源结论（**严禁编造 SQL**） |

## 2. 渐进式四步知识检索工作流

### 第一步：构造高召回复合检索词调用 `search_knowledge`
- 将用户口语化问题拆解并重组为**“核心业务实体 + 度量指标 + 筛选修饰词”**的紧凑检索串，避免直接传入整段寒暄语。
  - 反例：`"你好，麻烦帮我拉一下上个月咱们在安卓手机端卖得最好的前五名航司的出票张数和净收入是多少？"`
  - 正例：`"安卓端 承运人 航司 净出票量 净销售额 出票张数"`
- 同时检查返回结果中的四个关键槽位：
  1. `c_zone_hits`：优先锁定 `MetricDefinition` 中的 `dialect_expressions`、`required_filters`、`base_table_refs` 以及 `SDAConcept` 中的 `maps_to_b_zone`。
  2. `ambiguity_candidates`：检查是否存在同名异义概念或多物理字段映射。
  3. `a_zone_chunks`：核对是否有排除条件（如“剔除测试单”“不含联程虚拟航段”“税费扣除规则”）。
  4. `similar_tickets`：参考历史点赞成功工单中的标准表选择与关联写法（注意：若历史工单与最新 `c_zone/overrides/` 冲突，以最新 C 区 YAML 为准）。

### 第二步：按需下钻精读 `read_knowledge_doc` 与 `describe_tables`
- 当 A 区切块含“详见下表”“例外情形如下”或上下文未完整闭合时，立即调用 `read_knowledge_doc(zone="A", path=..., start_line=..., end_line=...)` 读取完整条款。
- 在 `warehouse` 项目中，对拟选用的每一张物理表**必须调用 `describe_tables`**，逐项核实：
  - **表粒度 (`grain`)**：确认汇总表粒度是否覆盖全部 `GROUP BY` 与 `WHERE` 维度（优先选用已预聚合的 DWS 轻度汇总表，仅在 DWS 缺失维度时下钻 DWD 明细表）。
  - **必选分区键 (`partition_columns`)**：确认分区字段名（如 `day_num`、`month_num`、`dt`）及其字面量格式（如 `'20261101'` 8 位字符串还是 `'2026-11-01'`）。
  - **精确字段名与类型**：杜绝把 `net_sales_amt` 误写为 `net_sale_amount` 等近似拼写。

### 第三步：强制枚举值归一化 `lookup_dim_values`
- 凡是 `WHERE` 或 `CASE WHEN` 中涉及分类枚举筛选（终端系统、渠道、承运人、舱位等级、地域、交易状态），**必须调用 `lookup_dim_values`** 将用户自然语言词汇映射为物理表真实存储值：
  - 示例：用户输入 `"安卓"` → `lookup_dim_values(keyword="安卓", table_fqn="hive.air_dw.dws_air_ticket_sales_1d", column_name="os_type")` → 命中真实物理码值 `'android'`（而非 `'Android'` 或 `'ANDROID'`）。
- 若低基数枚举已在 `describe_tables` 的 `inline_enum_values` 中完整列出且精确匹配，可直接引用该内联枚举，无需重复请求。

### 第四步：复杂排障场景补调 `trace_lineage` 与 `sample_table_data`
- 当用户询问“两个看板数值为何不一致”“该字段上游取自哪里”时，调用 `trace_lineage(table_fqn=..., column_name=..., include_etl_sql=true)` 提取 B2 字段级血缘路径与 B3 加工 SQL 表达式。
- 当复合字符串字段格式（如航段拼接串、日期时间截断格式）不确定时，调用 `sample_table_data(table_fqn=..., columns=[...], limit=5)` 查看最新分区真实样本。

## 3. 歧义澄清 vs 知识缺口判定决策表

在进入 SQL 编写前，对照下表执行严格分流：

| 检索证据状态 | 判定结论 | 必须执行的工具动作 | 禁止行为 |
| :--- | :--- | :--- | :--- |
| C/A/B 证据齐全，字段、公式、过滤条件唯一确定 | **证据充分** | 直接编写 SQL 并调用 `validate_sql` | 禁止做无意义的反问打扰用户 |
| 用户提问已显式指定口径（如“按出票承运人统计”），或挂载的个人 Skill 已声明默认偏好 | **口径已收敛** | 采用该口径编写 SQL，并在回复首句显式回显所选口径 | 禁止忽略用户显式限定词 |
| 同一业务术语命中 2 个及以上有效 C/B 区口径（如 `plating_carrier` vs `main_carrier`），且每项均有明确业务场景 | **多口径歧义** | 调用 `request_clarification`，附上各选项的场景标签与 A/C 区出处行号 | **严禁私自盲选其一直接出数** |
| 仅部分子指标无证据，或核心指标在 A/B/C 区完全无公式与字段映射 | **知识缺口** | 调用 `report_knowledge_gap` 上报缺失概念与已查范围，如实告知缺口单号 | **严禁凭行业经验猜测编造 SQL** |
| 用户要求统计的时间范围未指明（如只说“查一下各航司销售额”） | **时间窗口缺失** | 调用 `request_clarification` 提供常用统计周期选项（如昨日最新分区、近 7 天、上个完整自然月） | 禁止不带时间范围扫全表历史分区 |

## 4. Doris / Presto 方言 SQL 编写与防错清单

编写 SQL 并送入 `validate_sql` 前，逐条自检以下工程规范：

1. **三段式全限定表名**：所有表必须写全 `catalog.database.table`（例如 `hive.air_dw.dws_air_ticket_sales_1d`），禁止省略 `catalog` 或 `database`。
2. **显式分区裁剪谓词**：
   - 分区列上**严禁包裹函数**（反例：`SUBSTR(day_num, 1, 6) = '202611'` 会导致分区裁剪失效退化为全表扫描；正例：`day_num BETWEEN '20261101' AND '20261130'`）。
   - **Doris 方言日期计算**：使用 `DATE_FORMAT(DATE_SUB(CURDATE(), INTERVAL 1 MONTH), '%Y%m01')` 或明确解析后的静态日期字面量区间。
   - **Presto 方言日期计算**：使用 ` format_datetime(date_add('month', -1, current_date), 'yyyyMMdd')` 或 `date_trunc('month', ...)`，注意字符串与 ` VARCHAR` 类型显式对齐。
3. **C 区必选业务过滤继承**：若 C 区 `MetricDefinition` 中声明了 `required_filters`（如 `is_test_order = 0`、`ticket_valid_flag = 1`），必须在 `WHERE` 子句或指标条件聚合 `SUM(CASE WHEN ... THEN ... ELSE 0 END)` 中完整继承，不得遗漏。
4. **防多表关联扇出膨胀（Fan-out Trap）**
   - 在当前发布的 Mapping 中解析逻辑字段、概念谓词和已核验的定向关联。缺失必要绑定或唯一性证明时停止拼接，澄清或上报缺口。派生指标先分别聚合其依赖，严禁将 `AGG` 宏直接发送给引擎。
   - 事实表关联维表（`DIM`）前，确认维表关联键唯一（若维表为每日快照分区表，必须同时关联维表的对应日期分区或最新快照分区 `day_num = ...`）。
   - 两个不同粒度的事实表（如“订单粒度表”与“航段退改明细表”）严禁直接 `JOIN` 后再 `SUM`，必须分别在 CTE（`WITH cte_a AS (...), cte_b AS (...)`）中聚合到相同主键粒度后再关联。
5. **数值精度与除零保护**：
   - 金额指标统一使用 `ROUND(SUM(...), 2)`；比率/占比指标统一使用 `ROUND(100.0 * numerator / NULLIF(denominator, 0), 2)`。
   - 排序取 Top N 时显式声明 `NULLS LAST`（Presto）或处理 `COALESCE(..., 0)`，并加上合理的 `LIMIT`。

## 5. 全量结果文件沙箱分析模板

当 `execute_query` 成功返回 `workspace_result_csv`（或 `workspace_result_parquet`）后，若结果行数超过预览范围或需计算派生分析指标（如总计、CR3 市场集中度、平均客单价/票均价 ATP、长尾占比），在沙箱执行如下轻量脚本提取精确统计量，**切勿直接读取整份 CSV 原始文本进入上下文**：

```python
import pandas as pd

df = pd.read_csv("/workspace/results/<query_exec_id>.csv")
total_sales = float(df["net_sales_amt"].sum())
total_tickets = int(df["net_ticket_cnt"].sum())
top3_share = float(df.nlargest(3, "net_sales_amt")["net_sales_amt"].sum() / total_sales * 100) if total_sales else 0.0
df["avg_ticket_price"] = (df["net_sales_amt"] / df["net_ticket_cnt"].replace(0, pd.NA)).round(2)

summary = {
    "row_count": len(df),
    "total_tickets": total_tickets,
    "total_sales": round(total_sales, 2),
    "cr3_sales_share_pct": round(top3_share, 2),
    "top5_records": df.head(5).to_dict(orient="records"),
}
print(summary)
```

## 6. 标准回复交付结构

完成校验（及可选取数）后，向用户输出清晰紧凑的结构化结论：
1. **口径与范围确认（1–2 句）**：点明本次采用的核心口径定义、时间分区起止区间（如 `day_num: 20261101 ~ 20261130`）与过滤边界，并在句末附上 `[C区: ...]` / `[A区: ...#Lxx]` 引用。
2. **核心数据洞察（已执行取数时提供）**：直接给出榜首表现、Top 3 集中度（CR3）、票均价/结构差异等高信息密度结论（已融合用户个人 `SKILL.md` 中的格式与单位偏好）。
3. **校验通过的只读 SQL 与下游动作**：提供已通过 `validate_sql` 三重校验的标准 SQL（前端自动挂载三重绿标、图表切换器与全量 `.xlsx` / `.csv` 下载入口）。
