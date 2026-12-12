# Semantica DataAgent 本体、语义与物理映射 YAML 规范及对标优化方案

> 讨论材料。项目采用范围见[三层设计及可校验样例](c_zone/README.md)。以下“当前系统”指讨论时的参考实现，自动入库、B3 样本、额外 MCP 检查字段和上游兼容性声明均须按本仓库决策核对。

本文档完整汇编了 Semantica DataAgent 当前 C 区本体（`ontology_template`）与语义（`semantic_template`）YAML 规范基线，并深入对标 [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology) 与 [Apache Ossie (0.3.0.dev0)](https://www.google.com/search?q=https%3A%2F%2Fgithub.com%2Fapache%2Fossie) 的最新标准定义，给出从“两层紧耦合”演进至“纯本体 + 独立映射 + 双作用域语义指标”三层解耦规范的完整改造方案与 YAML 样板。

## 1. 当前系统本体与语义 YAML 规范基线

当前系统中 C 区（`c_zone/`）遵循**双模板严格分离、强 Schema 闭合校验（`additionalProperties: false`）、对 B 区符号软引用延迟绑定、分级审批准入**四项基线准则，由 Git 统一维护版本演进。

### 1.1 四条顶层设计铁律

1. **职责边界物理隔离（本体不管聚合、语义专管计算）**
   - **本体层（`ontology_template` v2 → `SDAConcept`）**：只定义业务世界里的实体、概念关系、同义词与适用边界，严禁包含 `SUM` / `COUNT` 等聚合公式及下钻维度列表。
   - **语义层（`semantic_template` v1 → `MetricDefinition`）**：专门定义指标在多方言下的聚合计算表达式、必选 `WHERE` 过滤条件、同名多口径变体，以及允许或禁止下钻的本体概念列表，并通过 `references` 复用本体层共享的溯源与认证结构。
2. **多目录物理组织与覆写优先级**
   - 本体概念基线目录：`c_zone/model/concepts/{业务域}/*.yaml`
   - 语义指标基线目录：`c_zone/model/metrics/{业务域}/*.yaml`
   - 蒸馏与纠错覆写层：`c_zone/overrides/ontology_overrides.yaml` 与 `c_zone/overrides/semantic_overrides.yaml`（在线检索时覆写层优先级高于基线层；所有演化提案仅提交至 C 区 Git，绝不反向篡改 A 区只读业务原文档）。
3. **对 B 区物理表的符号软引用与每日延迟绑定核验**
   - C 区不与 B 区物理表做硬外键死锁（使仅含 A+C 的纯业务知识项目可脱离物理数仓独立运行），统一按三段式 `catalog.db.table` 软引用物理表与字段。
   - 每日 B 区从 DTB 定时拉取最新表结构（产出单表原子三件套 `*.ossie.yaml` + `*.lineage.json` + `*.samples.json`）后，构建器对照 `certification.binding` 快照做符号对齐，自动标记为有效（`current`）、字段类型漂移不兼容（`incompatible`）或物理表下线悬空（`dangling`）。
4. **双轨分级治理准入**
   - **本体概念（`SDAConcept`）**：A 区业务文档经双模型（生成模型 + 校验模型）交叉核验一致后可自动放行入库。
   - **语义指标（`MetricDefinition`）**：严格执行 **ADR-0015** 准则，`approval_policy` 固定为 `manual_required`，无论来自 A 区迁移还是四路知识蒸馏，一切指标聚合公式的新增或变更必须经人工审校批准后方可提交构建。

### 1.2 当前本体层字段契约（`ontology_template` v2 · `SDAConcept`）

| 字段路径 | 类型 | 必填 | 格式约束与语义准则 |
| :--- | :--- | :--- | :--- |
| `ref` | `string` | 必填 | 全局唯一标识，格式固定为 `concept:{source_key}__{name}` |
| `name` | `string` | 必填 | 英文小写蛇形标识符（`snake_case`，长度 ≤ 64 字符） |
| `display_name` | `string` | 必填 | 中文标准业务概念名称（长度 ≤ 128 字符） |
| `description` | `string` | 必填 | 精确业务口径定义说明（长度 ≥ 20 字符） |
| `origin` | `string` | 必填 | 来源枚举：`migration`（A 区迁移）、`manual`（人工建档）、`override` / `distillation`（蒸馏沉淀） |
| `synonyms` | `array<string>` | 可选 | 业务同义词与口语别称列表，注入 Neo4j 全文与语义召回索引 |
| `boundary_notes` | `array<string>` | 可选 | 适用场景边界与明确排除条件，防止跨业务场景误用 |
| `relations` | `array<object>` | 可选 | 概念间语义关系边，支持 `is-a`、`relates-to`、`mutually-exclusive` |
| `maps_to_b_zone` | `array<object>` | 可选 | 指向 B 区物理表与字段的软引用列表（含 `table_ref`、`column`、`is_primary`、`note`） |
| `certification` / `evidence_refs` | `object` / `array` | 可选 | 记录 `review_status`（`current` / `pending` / `incompatible`）、物理绑定快照及 A 区证据引用 |

当前本体层 YAML 基线示例（`c_zone/model/concepts/air_ticketing/carrier_concepts.yaml`）：

```yaml
# 契约: ontology_template (v2) · 仅定义业务概念、关系与 B 区库表名软引用
layer: ontology
entity_kind: SDAConcept
file_path: "model/concepts/air_ticketing/carrier_concepts.yaml"
concepts:
  - ref: "concept:air__plating_carrier"
    name: "plating_carrier"
    display_name: "出票承运人"
    description: "机票票证签发航司二字码（如 CA/MU/CZ），用于财务结算与销售收入归属统计的唯一审定承运人口径。"
    origin: "migration"
    synonyms: ["票证航司", "结算归属航司", "签发承运人"]
    domain: "Air Ticketing & Settlement (机票交易与结算域)"
    boundary_notes:
      - "仅用于财务收入归属与销售业绩报表，不得用于航线运力、客座率统计"
      - "代码共享航班按票证前缀对应签发航司归集"
    relations:
      - type: "mutually-exclusive"
        target: "concept:air__main_carrier"
        method: "declared"
    maps_to_b_zone:
      - table_ref: "hive.air_dw.dws_air_ticket_sales_1d"
        column: "plating_carrier"
        is_primary: true
        note: "B 区每日构建符号对齐：已挂载 hive catalog"
    certification:
      review_status: "current"
    evidence_refs: ["evidence:8f3a91c04e2b...d19"]
```

### 1.3 当前语义层字段契约（`semantic_template` v1 · `MetricDefinition`）

| 字段路径 | 类型 | 必填 | 格式约束与语义准则 |
| :--- | :--- | :--- | :--- |
| `ref` | `string` | 必填 | 全局唯一标识，格式固定为 `metric:{source_key}__{name}` |
| `name` / `display_name` | `string` | 必填 | 英文小写 `snake_case`（≤ 64 字符）与中文指标名称（≤ 128 字符） |
| `description` / `origin` | `string` | 必填 | 指标计算定义说明及来源标识 |
| `approval_policy` | `string` | 必填 | 固定为 `manual_required`（遵循 ADR-0015 强制人工审批生效） |
| `base_table_refs` | `array<string>` | 必填 | 承载该指标计算的 B 区三段式事实表软引用数组 |
| `dialect_expressions` | `object` | 必填 | 按引擎方言分别声明聚合公式（`doris`、`spark_sql`、`hive` / `presto`） |
| `required_filters` | `array<string>` | 可选 | 脱离该过滤即导致口径失真或全表扫描事故的必选条件 |
| `metric_variants` | `array<object>` | 可选 | 同名指标多口径变体列表；存在多变体且用户未指明时强制触发 `request_clarification` |
| `supported_dimensions` | `array<string>` | 可选 | 允许分组下钻的本体概念 `concept:*` 引用白名单 |
| `unsupported_dimensions` | `array<string>` | 可选 | 明确禁止交叉聚合的本体概念黑名单，拦截粒度不匹配与关联膨胀 |

当前语义层 YAML 基线示例（`c_zone/model/metrics/air_sales/ticket_volume_metrics.yaml`）：

```yaml
# 契约: semantic_template (v1) · 定义指标多方言聚合公式、过滤约束与可下钻本体概念
layer: semantic
entity_kind: MetricDefinition
file_path: "model/metrics/air_sales/ticket_volume_metrics.yaml"
references:
  shared_structures_template: "ontology_template"
  shared_structures_version: 1
metrics:
  - ref: "metric:air__net_ticket_cnt"
    name: "net_ticket_cnt"
    display_name: "净出票量"
    description: "统计周期内已出票张数扣减当期退票张数后的净客票量。"
    origin: "migration"
    approval_policy: "manual_required"
    base_table_refs: ["hive.air_dw.dws_air_ticket_sales_1d"]
    dialect_expressions:
      doris: "SUM(issue_ticket_cnt - refund_ticket_cnt)"
      spark_sql: "SUM(issue_ticket_cnt - COALESCE(refund_ticket_cnt, 0))"
      hive: "SUM(issue_ticket_cnt - NVL(refund_ticket_cnt, 0))"
    required_filters:
      - "day_num 分区必传 (避免全表扫描)"
    metric_variants:
      - name: "net_ticket_cnt (默认净出票口径)"
        expr: "SUM(issue_ticket_cnt - refund_ticket_cnt)"
      - name: "raw_issue_ticket_cnt (原始出票张数变体)"
        expr: "SUM(issue_ticket_cnt)"
    supported_dimensions: ["concept:air__plating_carrier", "concept:settlement__mobile_direct_channel", "concept:channel__android_native_client"]
    unsupported_dimensions: ["concept:flight_leg_aircraft_tail_no"]
    evidence_refs: ["evidence:4c12b9e801a7...f02"]
```

## 2. 对标 NVIDIA Auto Ontology 与 Apache Ossie (`0.3.0.dev0`)

### 2.1 两套业界开源规范的核心机制拆解

- **NVIDIA Auto Ontology（[GitHub](https://github.com/NVIDIA/auto-ontology) · [架构规范](https://github.com/NVIDIA/auto-ontology/blob/main/docs/architecture.md)）**：
  围绕 6 个核心问题定义本体图谱元素：**Concept (`Term`)**（业务术语与同义词，并将同构新旧影子表归入 `Term Families`）、**Mapping (`Column Attributes`)**（绑定表列，并在编译期做 1,000 行 SQL 采样探查，自动识别全表 `NULL` 空列、唯一率 `distinct_ratio`、低基数枚举值与日期物理格式）、**Relationship (`Semantic FK`)**（对候选外键执行真实 SQL JOIN 验证有交集才落库，识别多对多 `Bridge Tables` 并为多路径连接选定唯一 `default_join`）、**Metric (`SQL Attributes`)**（挂载在术语或桥接表下、从历史查询提炼并经专家审阅的 SQL 片段）、**Lineage**（表列来源与返回执行 SQL）以及 **Certification**（专家认证标记），同时支持导入导出 Apache Ossie YAML，并在运行时提供 `check_answerable`（问题实体覆盖率预检）与 `FANOUT_CHECK`（基于列重复率采样的 JOIN 扇出膨胀拦截）。
- **Apache Ossie (`0.3.0.dev0`，原 Open Semantic Interchange · [核心规范](https://github.com/apache/ossie/blob/main/core-spec/spec.md) · [本体与映射规范](https://github.com/apache/ossie/blob/main/ontology/ontology.md)）**：
  采用“语义模型 + 本体模型 + 独立映射文档”三文件架构：
  1. **语义模型 (`core-spec/spec.md`)**：每个 YAML 顶层直接是一个扁平模型（已移除旧版 `semantic_model: []` 包装）；严格划分三级命名空间（底层物理列 `source.column` → 数据集暴露字段 `datasets[].fields` → 指标 `metrics`，严禁 `relationships` 或跨表指标越过 `fields` 直接引用物理列）；严格区分单表指标（`datasets[].metrics`）与跨表指标（顶层 `metrics`，必须用 `AGG(dataset.metric)` 组合单表指标以保证多表 JOIN 不重复累加行）；表达式采用可移植 `expression.sql`（`OSSIE_SQL_2026`）+ `expression.nonportable_dialects`；标准化了 `ai_context: { instructions, synonyms, examples }` 与 `extended_metadata`（`desired_direction`、`default_aggregation`、`default_time_granularity`）。
  2. **本体规范 (`ontology/ontology.md`)**：将概念明确区分为 `EntityType`（实体型，通过 `identify_by` 标识关系引用）与 `ValueType`（值域型，通过 `extends` 继承内置基础类型并用 `requires` 约束取值范围）；关系支持多元角色 `roles`、`ManyToOne` / `OneToOne` 基数、`derived_by` 推导规则，并强制声明 `verbalizes` 自然语言关系句式模板。
  3. **独立映射规范 (`ontology/mapping.json` · PR `#458`)**：**正式废弃内嵌在本体里的 `ontology_mappings`**，拆分为独立的 `*.mapping.yaml` 文档，通过 `ontology_ref` 与 `semantic_model_ref` 连接一份本体与一份语义模型（一对本体与语义模型最多一份映射文档），用 `concept_mappings`（支持 `object_mappings` 表达式、复合主键 `referent_mappings` 与树状 `link_mappings`）把逻辑字段映射到本体概念与关系。

### 2.2 三方核心建模能力横向对照表

| 对比维度 | NVIDIA Auto Ontology | Apache Ossie (`0.3.0.dev0`) | 当前 Semantica DataAgent 基线 |
| :--- | :--- | :--- | :--- |
| **本体层 (Ontology)** | `Term` 术语 + 同义词 + 同构分表家族 `Term Families` | 区分 `EntityType` 与 `ValueType`，含 `identify_by`、`extends`、`requires` 及关系 `verbalizes` 自然语言句式 | `SDAConcept` 扁平概念列表，含 `synonyms`、`boundary_notes` 与 `mutually-exclusive` 互斥边，未区分实体与值类型 |
| **语义指标层 (Semantic)** | `SQL Attributes`（挂载在特定 `Term` 或桥接表下的复用 SQL 片段） | 严格区分单表 `datasets[].metrics` 与跨表顶层 `metrics`（`AGG()` 防膨胀），`expression.sql` + `nonportable_dialects` | `MetricDefinition` 全局平铺，使用自定义 `dialect_expressions`，缺少单表原子指标与跨表复合指标的正式组合语法 |
| **映射与关联层 (Mapping)** | `Column Attributes`（含空列/日期格式探查）+ 经真实数据 JOIN 验证的 `Semantic FK` 与唯一默认连接 | **独立 `*.mapping.yaml` 文档**（已废弃内嵌映射），支持复合主键 `referent_mappings` 与树状关系映射 | **仍内嵌在 `SDAConcept.maps_to_b_zone`**，仅支持 `table_ref + column` 字符串对，过滤谓词只能写在纯文本 `note` 中 |
| **治理与运行时护栏** | 专家 `Certification` 标签（目前未做检索硬过滤）+ `check_answerable` 覆盖度预检 + `FANOUT_CHECK` | `ai_context` 三元组 + `extended_metadata`（`desired_direction`、`default_aggregation: none`） | **已领先项**：A 区制度原文驱动 + `required_filters` 必选过滤 + 多变体 `request_clarification` + ADR-0015 强制人工审批 |

### 2.3 当前设计已具备的三大领先优势（需完整保留）

1. **A 区非结构化业务规范驱动 + 四路蒸馏 C 区覆写**：Auto Ontology 目前仅从数据库表结构和历史 SQL 自底向上反推初稿，尚未覆盖企业非结构化口径制度文档；我们的 A/B/C 分区与四路蒸馏覆写机制在业务规则溯源上更加完整。
2. **一等公民的 `required_filters` 与 `metric_variants` 多口径澄清**：Apache Ossie 社区（如 Discussion `#342`）目前仍受困于指标缺少独立过滤机制而不得不在每个 `SUM(CASE WHEN ...)` 中重复硬编码过滤条件；我们的 `required_filters` 与多变体自动触发 `request_clarification` 恰好补齐了这一工业痛点。
3. **查询态 JOIN 关系（B1）与离线 ETL 加工血缘（B2）物理隔离 + ADR-0015 强准入控制**：杜绝了把离线 `UPSTREAM_OF` 调度边误作在线 `JOIN` 键，也弥补了 Auto Ontology 中 `certification` 仅作 UI 展示标签而缺乏强准入拦截的短板。

## 3. 当前设计亟需优化的六大结构性问题与改造方案

### 优化一：将 `maps_to_b_zone` 从本体概念中剥离为独立 `*.mapping.yaml`，支持结构化条件谓词与复合主键
- **问题根因**：当前将 `maps_to_b_zone` 直接内嵌在 `SDAConcept` 中，导致一套集团通用业务本体（如财务或航司本体）无法同时映射到多套物理数仓（如离线 Hive 数仓与实时 Doris 数仓）；同时，像“安卓原生端”这类带筛选条件的维度概念，目前只能把 `os_platform_code = 'android'` 写进自然语言字符串 `note`，无法被 AST 校验器解析，也无法表达“订单航段（订单号 + 航段序号）”等复合主键实体。
- **改造方案**：对齐 Apache Ossie PR `#458`，在 `c_zone/` 下增设 `c_zone/mappings/*.mapping.yaml`：
  - `c_zone/model/concepts/*.yaml` 保持 100% 纯业务定义（零物理库表名，天然适配 `knowledge_only` 项目与跨库复用）；
  - `c_zone/mappings/*.mapping.yaml` 专门承载 `concept_ref` 到物理表/逻辑字段的绑定，将原 `note` 升级为结构化可校验字段：`expression`（支持单列或标量转换式）、`filter_predicate`（SQL 布尔过滤谓词）与 `composite_keys[]`（复合标识键）。

### 优化二：补齐“经数据验证的显式关联图 (`verified_joins`)”与“原子/派生双层指标作用域”，拦截多表关联扇出膨胀
- **问题根因**：当前 `MetricDefinition` 仅有 `base_table_refs` 和 `unsupported_dimensions` 黑名单，未显式声明跨表查询时的标准关联路径、基数（`ManyToOne` / `OneToOne`）、桥接表与维表快照分区对齐规则，跨表聚合依赖大模型临场拼写 `JOIN ON`，极易触发一对多扇出膨胀（Fan-out Trap）。
- **改造方案**：
  - 吸收 NVIDIA Auto Ontology 经验，在映射层显式维护经真实 SQL 探查确认非空的 `verified_joins[]`，声明 `cardinality`、`partition_alignment`（如 `from.day_num = to.day_num`）以及多路径下的唯一默认连接 `is_default_join: true`；
  - 吸收 Apache Ossie `Metric Scoping` 与 `AGG()` 设计，将语义指标显式划分为 `scope: dataset`（单表原子指标）与 `scope: derived`（跨表或复合比率派生指标，通过 `depends_on_metrics: ["metric:..."]` 引用原子指标，强制先各自按关联键预聚合 CTE 再关联计算）；
  - 在 MCP `validate_sql` 现有三重校验之上新增第四重 **`fanout_grain_check`**（若检测到 `JOIN` 键未命中 `ManyToOne`/`OneToOne` 主键或采样列存在重复值却直接外层 `SUM`，立即拦截打回重写）。

### 优化三：修复 B1 单表 `.ossie.yaml` 与 C 区指标表达式对 Apache Ossie `0.3.0.dev0` 官方 Schema 的两处不兼容
- **问题根因**：
  1. 我们在 B1 按单表生成 `<table>.ossie.yaml` 并在顶层 `relationships[]` 中指向了其他文件的维表，但 Apache Ossie `0.3.0.dev0` 规定单个 YAML 文件是一份自包含模型，`relationships[].from` 与 `to` 必须引用**同一文件 `datasets[]` 内已声明的数据集名称**（且 `from_columns` / `to_columns` 必须引用逻辑 `fields` 名而非物理列名），直接用官方 `validate.py` 校验单表跨外部表引用会报错；
  2. C 区指标目前使用自定义 `dialect_expressions: { doris, spark_sql, hive }`，与 Ossie `0.3.0.dev0` 的 `expression: { sql, nonportable_dialects: [{ dialect, expression }] }` 不一致。
- **改造方案**：
  - B1 单表 `.ossie.yaml` 内的跨表外键提示移入 `nonportable_extensions`（`vendor_name: "SEMANTICA"`），而在执行“导出标准 Apache Ossie 0.3.0 模型”时，由导出器按业务域自动将事实表与被引用维表打包进同一份 `.ossie.yaml` 的 `datasets[]` 与顶层 `relationships[]`；
  - C 区指标统一升级为 `expression.sql`（可移植标准 SQL 主表达式）+ `expression.nonportable_dialects`（Doris / Presto / Spark 引擎特定方言覆写）。

### 优化四：在本体层引入 `EntityType` / `ValueType` 分类与 `verbalizes` 自然语言关系句式
- **问题根因**：当前本体层所有概念平铺为同一种 `SDAConcept`，未区分“承运人（业务实体）”与“航司二字码 / 舱位等级代码（带格式约束的值类型）”，且概念间关系仅有 `is-a`、`relates-to`、`mutually-exclusive` 枚举，缺少面向自然语言推理的业务动词描述。
- **改造方案**：对齐 Apache Ossie `ontology.md`，为概念增加 `concept_type: "EntityType" | "ValueType"`、`identify_by`（实体首选标识属性）与 `requires`（值域正则或范围约束，如二字码长度约束），并为每条关系增加 `verbalizes` 自然语言句式数组（例如 `"{机票订单} 由 {出票承运人} 签发票证"`），在双轨构建时直接作为高质量图谱边文本写入 Neo4j 与 Milvus。

### 优化五：将 `ai_context` 与 `extended_metadata` 纳入正式 YAML 字段契约
- **问题根因**：前端原型内存对象中虽存在 `ai_context`，但 `ontology_template` 与 `semantic_template` 的正式序列化 YAML 中未输出该结构，也缺乏防止 Agent 对数字型 ID 列误做 `SUM` 以及标识指标优劣方向的元数据。
- **改造方案**：全面对齐 Apache Ossie `0.3.0.dev0` 标准扩展属性：
  - 本体、字段与指标统一支持 `ai_context: { instructions, synonyms, examples }`（将原顶层 `synonyms` 收敛或兼容映射至此）；
  - 字段级支持 `extended_metadata: { default_aggregation: "none" | "sum" | ..., default_time_granularity: "day" | "month" | "auto", hidden: false }`；
  - 指标级支持 `extended_metadata: { desired_direction: "higher_is_better" | "lower_is_better" | "neutral", group_labels: [...] }`，供前端双指标图表与 AI 摘要自动渲染正向/负向波动语义。

### 优化六：下沉 B 区数据探查特征（空列、日期格式、同构分表家族）并增加 `check_answerable` 覆盖度门控
- **问题根因**：数仓中普遍存在历史遗留全 `NULL` 空列、新旧备份影子表（如 `dws_air_ticket_sales_1d` 与 `dws_air_ticket_sales_1d_bak`）以及形态各异的分区日期字符串格式（`'20261101'` vs `'2026-11-01'`）；此外目前触发 `report_knowledge_gap` 主要依赖通用 Agent 的提示词遵循，缺少确定性覆盖率打分。
- **改造方案**：
  - 借鉴 NVIDIA Auto Ontology 的编译探查流水线，在 B3 `*.samples.json` 与 B1 `nonportable_extensions` 中增加 `is_empty_column`（全表空列标记，检索展示时显式警告禁用）、`detected_date_format`（自动推断的日期字面量格式）以及 `table_family`（标记活跃主表 vs 历史影子表及行数对比）；
  - 在 `search_knowledge` MCP 工具内部集成类似 Auto Ontology `check_answerable` 的实体覆盖度评估，返回 `entity_coverage_score` 与 `unmatched_terms[]`，同时强制在线问数默认仅召回 `certification.review_status == "current"` 的已核验条目，使知识缺口拦截具备确定性阈值托底。

## 4. 融合升级后的 C 区三层 YAML 完整规范样板

### 4.1 纯本体层规范样板（`c_zone/model/concepts/air_ticketing/carrier_concepts.yaml`）

```yaml
# 契约: ontology_template (v3) · 纯业务本体层（零物理库表耦合，支持跨数仓与仅 A+C 项目复用）
layer: ontology
template_version: 3
domain: "Air Ticketing & Settlement"
concepts:
  - ref: "concept:air__iata_carrier_code"
    name: "iata_carrier_code"
    concept_type: "ValueType"
    extends: ["String"]
    display_name: "国际航协航司二字码"
    description: "由 IATA 分配的两位大写字母或字母数字组合航空公司标准编码，如 CA、CZ、MU、3U。"
    origin: "migration"
    requires:
      - "LENGTH(iata_carrier_code) = 2"

  - ref: "concept:air__plating_carrier"
    name: "plating_carrier"
    concept_type: "EntityType"
    display_name: "出票承运人"
    description: "机票票证签发归属的航空公司实体（对应 13 位票号前 3 位结算码签发方），是财务结算与销售收入归属统计的唯一审定承运人口径。"
    identify_by: ["carrier_code"]
    origin: "migration"
    ai_context:
      instructions: "当用户询问财务收入、净销售额或未指明实际执飞运力场景的承运人时，优先推荐本概念，或与 main_carrier 发起澄清。"
      synonyms: ["票证航司", "结算归属航司", "签发承运人"]
      examples:
        - "上月安卓端前五大出票承运人净销售额对比"
    boundary_notes:
      - "仅用于财务收入归属与销售业绩报表，不得用于航线运力投放、客座率统计"
      - "代码共享航班按票证前缀对应签发航司归集，而非实际执飞航司"
    relations:
      - name: "carrier_code"
        type: "identified-by"
        target: "concept:air__iata_carrier_code"
        multiplicity: "OneToOne"
        verbalizes:
          - "{出票承运人} 由唯一的 {国际航协航司二字码} 标识"
      - name: "mutually_exclusive_with_operating_carrier"
        type: "mutually-exclusive"
        target: "concept:air__main_carrier"
        multiplicity: "OneToOne"
        verbalizes:
          - "{出票承运人} 按票证签发归属，与按航班实际执飞归属的 {主飞承运人} 在代码共享场景下口径互斥"
    certification:
      review_status: "current"
      reviewed_by: "dual-model-verifier"
    evidence_refs:
      - "quick_base/air/航空出票与销售额口径规范.md#L15"
```

### 4.2 独立物理映射与验证关联层样板（`c_zone/mappings/air_warehouse.mapping.yaml`）

```yaml
# 契约: mapping_template (v1) · 借鉴 Apache Ossie PR #458 独立映射文档 + NVIDIA Auto Ontology 验证关联
layer: mapping
template_version: 1
name: "air_dw_hive_mapping"
ontology_scope: "model/concepts/**"
target_catalog: "hive.air_dw"

concept_mappings:
  - concept_ref: "concept:air__plating_carrier"
    bindings:
      - table_ref: "hive.air_dw.dws_air_ticket_sales_1d"
        expression: "plating_carrier"
        is_primary: true
        column_profile:
          is_empty_column: false
          distinct_count_est: 68
          sample_values: ["CA", "CZ", "MU", "HU", "3U"]

  - concept_ref: "concept:channel__android_native_client"
    bindings:
      - table_ref: "hive.air_dw.dws_air_ticket_sales_1d"
        expression: "os_type"
        filter_predicate: "os_type = 'android'"
        is_primary: true
      - table_ref: "hive.air_dw.dim_client_terminal"
        expression: "os_platform_code"
        filter_predicate: "os_platform_code = 'android'"
        is_primary: false

verified_joins:
  - name: "dws_ticket_sales_to_dim_terminal"
    from_table: "hive.air_dw.dws_air_ticket_sales_1d"
    to_table: "hive.air_dw.dim_client_terminal"
    join_keys:
      - from_expr: "terminal_id"
        to_expr: "terminal_id"
    partition_alignment: "from.day_num = to.day_num"
    cardinality: "ManyToOne"
    is_default_join: true
    data_verified: true
```

### 4.3 双作用域语义指标层规范样板（`c_zone/model/metrics/air_sales/revenue_and_refund_metrics.yaml`）

```yaml
# 契约: semantic_template (v2) · 对齐 Ossie 0.3.0 可移植表达式、单表/派生双作用域与 ADR-0015 强审批
layer: semantic
template_version: 2
file_path: "model/metrics/air_sales/revenue_and_refund_metrics.yaml"
references:
  shared_structures_template: "ontology_template"
  shared_structures_version: 3

metrics:
  # 类型一：单表原子指标 (scope: dataset)
  - ref: "metric:air__net_sales_amt"
    name: "net_sales_amt"
    scope: "dataset"
    datatype: "Decimal"
    display_name: "机票净销售额"
    description: "统计周期内已出票票面金额扣减当期退票金额，不含机场建设费与燃油附加费。"
    origin: "migration"
    approval_policy: "manual_required"
    base_table_refs: ["hive.air_dw.dws_air_ticket_sales_1d"]
    expression:
      sql: "ROUND(SUM(ticket_price_amt - refund_amt), 2)"
      nonportable_dialects:
        - dialect: "DORIS"
          expression: "ROUND(SUM(net_sales_amt), 2)"
        - dialect: "PRESTO"
          expression: "ROUND(SUM(CAST(net_sales_amt AS DECIMAL(18, 2))), 2)"
        - dialect: "SPARK_SQL"
          expression: "ROUND(SUM(ticket_price_amt - COALESCE(refund_amt, 0)), 2)"
    required_filters:
      - "day_num BETWEEN :start_day AND :end_day"
      - "order_status IN ('ISSUED', 'PARTIAL_REFUND')"
    metric_variants:
      - name: "net_sales_amt (剔税扣退净销售额·财务默认)"
        sql: "ROUND(SUM(net_sales_amt), 2)"
      - name: "gross_ticket_gmv (含机建燃油税总成交额)"
        sql: "ROUND(SUM(gross_ticket_amt + airport_tax_amt + fuel_surcharge_amt), 2)"
    supported_dimensions:
      - "concept:air__plating_carrier"
      - "concept:channel__android_native_client"
    unsupported_dimensions:
      - "concept:flight_leg_aircraft_tail_no"
    ai_context:
      instructions: "输出金额指标时须注明已剔除机场建设费与燃油附加费；未指明含税与否时发起变体澄清。"
      synonyms: ["净票款收入", "税前净销售额"]
      examples: ["查询上月安卓端各承运人机票净销售额"]
    extended_metadata:
      desired_direction: "higher_is_better"
      group_labels: ["机票交易核心财务指标"]
    certification:
      review_status: "current"
      reviewed_by: "jrebel-admin"
    evidence_refs:
      - "business_base/settlement/机票净销售额与退改手续费结算规则.md#L12-L20"

  # 类型二：复合/跨表派生指标 (scope: derived，强制基于原子指标预聚合结果组合计算，杜绝 JOIN 扇出膨胀)
  - ref: "metric:air__refund_ticket_ratio"
    name: "refund_ticket_ratio"
    scope: "derived"
    datatype: "Decimal"
    display_name: "当期退票张数率"
    description: "统计周期内发生退票的客票张数占同期原始签发出票总张数的百分比，分母为零时返回 NULL。"
    origin: "distillation"
    approval_policy: "manual_required"
    depends_on_metrics:
      - "metric:air__refund_ticket_cnt"
      - "metric:air__raw_issue_ticket_cnt"
    expression:
      sql: "ROUND(100.0 * AGG(metric:air__refund_ticket_cnt) / NULLIF(AGG(metric:air__raw_issue_ticket_cnt), 0), 2)"
    supported_dimensions:
      - "concept:air__plating_carrier"
      - "concept:air__main_carrier"
    ai_context:
      instructions: "跨表计算退票率时，必须先在各自事实表按分组键独立聚合退票张数与出票张数 CTE，再关联相除。"
      synonyms: ["客票退票率", "退座张数占比"]
    extended_metadata:
      desired_direction: "lower_is_better"
      group_labels: ["机票交易服务质量指标"]
    certification:
      review_status: "current"
    evidence_refs:
      - "business_base/settlement/机票净销售额与退改手续费结算规则.md#L28-L35"
```

## 5. 分阶段平滑演进落地路线图

| 优先级阶段 | 核心改造项 | 影响范围 | 预期收益 |
| :--- | :--- | :--- | :--- |
| **P0（低成本高收益 · 立即可做）** | 补齐 `ai_context` 与 `extended_metadata`（`default_aggregation: none`、`desired_direction`）；指标表达式兼容 `expression.sql` + `nonportable_dialects`；检索层强制过滤 `review_status == "current"` | C 区 YAML Schema、构建器序列化与前端蒸馏表单 | 零破坏兼容现有文件，直接消灭对 ID 列误求和、涨跌红绿反色与草稿概念误召回 |
| **P1（解耦与防膨胀核心）** | 拆出 `c_zone/mappings/*.mapping.yaml`（支持 `filter_predicate` 与 `verified_joins`）；指标区分 `scope: dataset \| derived`；`validate_sql` 增加第四重 `fanout_grain_check` | C 区目录树、MCP `validate_sql` 与 Apache Ossie 导出器 | 一套业务本体可复用于多套离线/实时数仓，彻底堵住多表 JOIN 扇出重复累加 |
| **P2（编译探查与智能门控）** | B3 采样探查下沉全空列 `is_empty_column`、自动日期格式 `detected_date_format` 与新旧分表家族；`search_knowledge` 内置 `check_answerable` 实体覆盖度打分 | DTB 定时拉取器 `dtb_puller` 与 MCP `search_knowledge` | 大幅降低选错废弃备份表与分区日期格式写错率，让知识缺口自动上报具备确定性算法阈值 |
