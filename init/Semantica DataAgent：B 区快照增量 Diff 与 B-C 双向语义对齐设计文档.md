# **Semantica DataAgent：B 区快照增量 Diff 与 B-C 双向语义对齐设计文档**

| 属性 | 内容 |
| :---- | :---- |
| **关联仓库** | [Jrebel-i/Semantica\_Agent](https://github.com/Jrebel-i/Semantica_Agent) |
| **涉及模块** | [S04 文档迁移](https://github.com/Jrebel-i/Semantica_Agent/blob/master/docs/specs/04-documents.md)、[S05 数仓元数据](https://github.com/Jrebel-i/Semantica_Agent/blob/master/docs/specs/05-warehouse.md)、[S06 语义资产](https://github.com/Jrebel-i/Semantica_Agent/blob/master/docs/specs/06-semantics.md)、[S07 构建发布](https://github.com/Jrebel-i/Semantica_Agent/blob/master/docs/specs/07-builds.md)、[S08 检索与 MCP](https://github.com/Jrebel-i/Semantica_Agent/blob/master/docs/specs/08-retrieval-mcp.md)、[S09 查询交付](https://github.com/Jrebel-i/Semantica_Agent/blob/master/docs/specs/09-query.md)、[S11 蒸馏与审校](https://github.com/Jrebel-i/Semantica_Agent/blob/master/docs/specs/11-distillation.md) |
| **关联契约** | [C 区三层语义规范 (init/c\_zone)](https://github.com/Jrebel-i/Semantica_Agent/tree/master/init/c_zone)（`ontology_template v3`、`mapping_template v1`、`semantic_template v2`） |
| **架构基线** | [系统总体架构](https://github.com/Jrebel-i/Semantica_Agent/blob/master/init/Semantica%20System%20Architecture.md)、[本体与语义优化讨论](https://github.com/Jrebel-i/Semantica_Agent/blob/master/init/semantica_ontology_semantic_spec_and_optimization.md)、[ADR 0001 模块化单体](https://github.com/Jrebel-i/Semantica_Agent/blob/master/docs/adr/0001-modular-monolith.md) |
| **文档版本与日期** | v1.0（2026-12-13） |

## v1.1 评审结论与实施边界

建议采纳授权范围全量拉取、分层差异、局部隔离和双向提案。下文保留 v1.0 原始讨论，开发与验收以 [v1.1 实施细则](../docs/snapshot-alignment.md)、[模块任务](../docs/specs/tickets.md)及 ADR 0001 为准。可在 [快照差异](semantica_dataagent.html#diff) 和 [对齐审校](semantica_dataagent.html#alignment) 预演。

| 原文段落 | 采用时的修订 |
| --- | --- |
| `2、`3.1–3.3 | 在 S07 现有增量上扩展。相对生效 B 比较，范围变化单独处理。源端缺页、截断或授权缩小均不能推断删除。哈希保留顺序语义、版本及依赖，血缘、策略和 ETL 变化也触发重验 |
| `3.2、`3.4 | B3 只存脱敏加工 SQL。禁用共享取样文件和 Pull Key 业务探查，维值删除与撤权同步生效。数量、耗时和复用率供压测验证 |
| `4 | 分批生成双向候选，复用 S11 人工审校。离线过滤与 JOIN 只提供证据。三层模板和十项 MCP 签名不变，未映射字段默认只供发现 |
| `5 | 缺列在修复前保持 L3，不能凭疑似改名降级。只有完整且影响可穷尽的候选才考虑局部发布。阻止切换或回滚时，已知损坏与撤权仍须即时拦截 |
| `6 | 优先验收差异、执行防护和提案恢复，再按实测扩展热度排序及治理。原稿提及的新增工具、ADR 编号及固定性能目标不构成当前契约 |

---

# **一、 设计背景与核心问题剖析**

## **1.1 现有 A/B/C 三区解耦架构的演进初衷**

在 Semantica DataAgent 的总体架构中，知识资产被划分为职责边界清晰的三区，并在 C 区内部采用"纯本体 \+ 独立映射 \+ 双作用域语义指标"的三层解耦结构：

* **A 区（只读原始业务文档）**：接入 Markdown、PDF、Word 等业务规范文档，经 S04 双模型（生成切片 \+ 原文行号交叉校验）提取结构化证据锚点（`evidence_refs`）。
* **B 区（只读数仓物理元数据快照）**：经 S05 定时或手动拉取数仓项目元数据，静态解析生成单表三件套——**B1（`*.ossie.yaml` 物理表结构、粒度与分区）**、**B2（`lineage.json` 调度与字段加工血缘）** 以及 **B3（脱敏后的 `etl_task.sql` 离线任务脚本）**。
* **C 区（唯一可写的 Git 版本化语义层）**：
  * **纯本体层（`ontology/`，v3 契约）**：仅定义 100% 纯业务实体（`EntityType`）、值域（`ValueType`）、同义词与概念关系，严禁耦合任何物理库表名、字段名或 SQL 片段。
  * **物理映射层（`mappings/*.mapping.yaml`，v1 契约）**：作为连接业务概念与物理数仓的胶水层，通过三段式表名（`catalog.db.table`）软引用 B1 表与字段表达式（`concept_mappings`），并声明经真实数据验证的关联路径（`verified_joins`）。
  * **语义指标层（`semantic/`，v2 契约）**：定义单表原子指标（`scope: dataset`）的计算口径、必选过滤条件（`required_filters`）与跨表预聚合派生指标（`scope: derived`），遵循 ADR-0015 强制人工审批（`approval_policy: manual_required`）。

**原有设计不在 A 区迁移 C 区阶段引入 B 区数据，主要出于两项架构考量**：一是支持无物理数仓的纯业务知识空间形态（`knowledge_only`，访问物理数仓工具直接返回 `422 PROJECT_NO_WAREHOUSE_ZONE`）；二是让核心业务本体与底层存储引擎解耦，确保未来从离线 Hive 迁移至实时 Doris 或重构宽表时，顶层业务概念无需推倒重写。

## **1.2 真实数仓敏捷研发场景下的四大痛点（本次改造动因）**

虽然"纯本体与物理映射解耦"在静态模型上是合理的，但在企业数仓**开发人员每天高频更新表结构与离线 SQL 任务**、且 **A 区业务文档天然模糊缺失物理信息**的真实场景下，现有单靠"每日覆盖式重验 \+ 被动四路蒸馏 \+ 异常全局阻断发布"的机制面临四个严重卡点：

1. **痛点一：A 区文档缺失物理表信息，导致冷启动期 C 区语义层"空心化"**\
   A 区业务文档通常只描述宏观业务规则（如"净成交额需剔除测试单与全额退款单"），极少包含准确的数仓物理表名、字段名或分区键。S04 迁移产出的纯 `ontology/` 概念不包含任何物理映射；而根据 S06 与 S08 规范，缺失有效 `mapping.yaml` 绑定的概念与指标在问数时**仅保留业务名词解释能力，不可用于生成 SQL 取数**。若缺乏上线初期从 B 区主动对齐 A 区本体的自动化管道，仅靠人工逐表编写 YAML 或等待线上报错触发被动蒸馏，冷启动期本体语义层的实际问数效果将大打折扣。
2. **痛点二：B3 离线任务（`etl_task.sql`）蕴含的隐性口径金矿未被主动挖掘**\
   业务口径最真实的落地逻辑往往不在文档里，而在数仓开发人员每天编写的 DWS/ADS 层离线加工 SQL（如 `CASE WHEN` 状态归类、固定 `WHERE` 过滤谓词、指标算术加减公式）及 B1 表字段注释中。现有规范为防止"误将离线 ETL 加工血缘（`UPSTREAM_OF`）当作在线查询 JOIN 路径导致多表扇出膨胀（Fan-out）"，对 B2/B3 采取了严格的查询态物理隔离，但同时也缺少了一条安全提取 B3 投影公式与过滤谓词来逆向喂养 `mapping v1` 和 `semantic v2` 草稿的通道。
3. **痛点三：B 区每日全量重算开销大，且"一处失效、全局卡死"无法适应敏捷迭代**\
   数仓团队每天都有表结构调整与离线任务发版。如果下游图谱（Neo4j）与向量库（Milvus）每天对全量表覆盖重建，算力与 I/O 浪费严重；更致命的是，现有 S07 规定"若新 B 快照导致在用映射失效，阻止自动切换发布指针"。在每日变更常态化的数仓中，某张边缘表的字段调整就会卡死整个项目的快照发布指针，导致其余 99% 的正常表更新与最新元数据无法上线。
4. **痛点四："新上线表沦为语义盲区"与"全字段纳管维护爆炸"的两难困境**\
   开发人员每天新建的宽表或新增的业务列，因没有任何存量 `mapping.yaml` 引用它，在 S07 校验中不会触发漂移告警，容易长期游离在 C 区语义层视野之外；反之，若试图将 B 区每张表上百个明细属性列全部写入 C 区 YAML，开发人员每次新增一个普通展示列都需要人工走一遍 S11 审校与 Git Commit，审校团队很快就会被淹没。

# **二、 设计目标与总体架构演进原则**

为彻底解决上述矛盾，在不破坏现有 C 区三层解耦契约与安全护栏的前提下，将 B 区同步与 B-C 联动机制升级为**"源端全量快照拉取 \+ 单表分层哈希增量 Diff \+ A/B 双向语义锚定 \+ 三级漂移局部熔断 \+ C 区抓骨架/B1 兜长尾"**架构。

## **2.1 演进前后核心机制对比**

| 架构维度 | 调整前（全量覆盖 / 被动蒸馏 / 全局阻断） | 调整后（全量快照 \+ 增量 Diff \+ 双向锚定 \+ 局部熔断） |
| :---- | :---- | :---- |
| **1\. B 区源端拉取** | 定时全量拉取生成单表快照，按整体清单识别变化 | **保持每日全量快照拉取**（杜绝漏抓 `DROP` 删表/删列幽灵数据），引入**单表三件套分层哈希**精准定位变更粒度 |
| **2\. 图谱与向量构建** | 倾向于随新批次做大范围重建与双库快照切换 | **纯增量索引构建**：95% 以上未变表直接复用索引；仅对 `ADDED / MODIFIED / REMOVED` 差异集执行版本化 Upsert 与下线标记 |
| **3\. B 区向 C 区供给** | A→C 只产裸本体，物理绑定依赖人工编写或线上被动蒸馏 | **主动双向锚定**：冷启动与每日增量均基于 B1 注释 \+ B3 离线 SQL AST 逆向合成 `mapping v1` 与原子指标草稿推入 S11 |
| **4\. 漂移与发布控制** | 任一在用 Mapping 失效即阻止切换项目全局发布指针 | **三级漂移判定 \+ 局部熔断**：新快照照常发布，仅将被破坏的局部 Mapping/指标降级隔离（暂停 SQL 生成，保留业务解释） |
| **5\. 字段纳管边界** | 概念映射与普通物理列边界模糊，易陷入全量手工映射负担 | **C 区抓四类核心骨架，B1 动态兜底普通长尾列**：已认证核心表的新增普通展示列可直接由 `describe_tables` 动态读取并查询 |

# **三、 B 区"全量快照拉取 \+ 分层哈希增量 Diff"设计（S05 与 S07 改造）**

## **3.1 为什么源端必须坚持"全量快照拉取"而非"纯增量拉取"**

在企业数仓环境中，Hive/Spark/Doris 元数据与调度系统脚本往往不具备完整可靠的 CDC（变更数据捕获）删除事件流。当开发人员执行 `DROP TABLE`、`ALTER TABLE DROP COLUMN`、重命名离线脚本或下线调度任务时，"纯增量拉取接口"极易漏掉删除信号，导致 B 区残留大量已废弃的幽灵表。

因此，/api/v1/builds/{project\_id}/dtb-pull 必须坚持**"源端全量清单快照拉取，服务端计算单表哈希 Diff"**（原理同 Git 快照树对比）：即便某天同步作业异常中断或数仓发生批量重构，次日一次全量快照对比即可自动对齐最终状态，具备天然的幂等自愈能力。

## **3.2 动静载荷分流与单表“四维分层哈希（Layered Hash）”模型**

由于 DTB 元数据拉取接口在返回表结构的同时，通常会携带每日随分区推进而必变的采样数据（`sample_rows`）、表行数（`row_count`）、最新分区号（`latest_partition`）与拉取时间戳，若将动态样本混入主元数据文件参与哈希对比，会导致每日 100% 的表发生“假阳性哈希失效”，使增量短路与免重建机制彻底破功。

因此，S05 在接收 DTB 响应包的第一时间执行**“动静物理分流（Static-Volatile Split）”**，将返回内容按变更性质拆分为三路处理：

| DTB 拉取返回内容分类 | 物理落盘位置 | 是否纳入哈希对比 | 每日更新与运行时消费机制 |
| :---- | :---- | :---- | :---- |
| 1\. 静态契约与加工脚本（DDL 列名/类型/注释、粒度与分区键、离线 SQL 文本） | 主文件 `*.ossie.yaml`、`lineage.json`、`etl_task.sql` | 纳入（计算 `raw_static_hash` 与四维分层哈希） | 仅当静态契约或 SQL 逻辑真正变化时，才触发 AST 解析、S07 增量索引更新与漂移重验 |
| 2\. 高频易变样本与统计量（最新 5 至 10 行 Sample 数据、`row_count`、`latest_partition`、拉取时间戳） | 旁路文件 `*.sample.json` | 完全剔除，不参与任何哈希计算 | 遵循项目级公共样本脱敏规范做基础敏感正则掩码后，每日原地静默覆盖（Silent Overwrite）；不触发 S07 构建，由在线 `describe_tables` 运行时动态拼接读取 |
| 3\. 低基数枚举列的观测样本值（如渠道码、端类型、状态码去重值） | 累积枚举集 `observed_enums` | 仅在“集合扩张”时触发变更 | 每日新样本值与历史已知枚举集求并集（Union）：若均为已知老枚举值则忽略；仅当首次出现全新枚举值时，才增量刷新 `schema_meta_hash` 与 `lookup_dim_values` 维值索引 |

在剥离高频易变样本后，S05 在 `manifest.json` 中仅针对静态资产计算以下 4 个细粒度归一化哈希，避免注释微调误触发下游物理兼容性重验：

1. **`schema_core_hash`（B1 核心结构哈希）**：仅对 `*.ossie.yaml` 中的三段式表名（`catalog.db.table`）、列名集合、标准化物理数据类型、表粒度键（`grain_keys`）与分区键（`partition_keys`）排序后计算 SHA-256。**仅当该哈希变化时，才触发 S07 的物理兼容性与悬空级联重验。**
2. **`schema_meta_hash`（B1 描述与累积枚举哈希）**：仅对表中文名、表业务注释、列注释及低基数枚举列的累积去重集合（`observed_enums`，严格排除原始高基数 `sample_rows` 与行数统计）计算 SHA-256。**该哈希变化仅触发 Milvus 向量切片、全文检索与维值索引增量更新，不阻塞或重验存量 SQL 绑定。**
3. **`lineage_hash`（B2 血缘拓扑哈希）**：对 `lineage.json` 中与当前表相关的上下游有向边（`UPSTREAM_OF`）及字段级来源映射计算 SHA-256，用于增量更新 Neo4j 血缘边及辅助字段重命名自愈推断。
4. **`etl_ast_hash`（B3 离线 SQL 语义哈希）**：对脱敏后的 `etl_task.sql` 先使用 `sqlglot` 解析为标准 AST，剥离空白符、注释以及调度动态日期宏变量（如 `${bizdate}`）后序列化计算 SHA-256，用于精准捕捉开发人员对业务加工口径（`WHERE` 过滤条件、`CASE WHEN` 分支、聚合公式）的实质性修改。

## **3.3 增量变更事件模型（`BZoneDiffReport`）**

每次 S05 导入作业完成快照落盘后，将当前批次 `manifest_curr` 与当前线上激活发布版本 `manifest_active` 进行树状对比，产出结构化增量报告 `BZoneDiffReport`，将所有对象划分为四类事件交由 S07 与 S11 消费：

```
# BZoneDiffReport 结构示意
project_id: "proj_ecommerce_dw"
base_snapshot_id: "b_snap_20261212_01"
target_snapshot_id: "b_snap_20261213_01"
summary:
  unchanged_tables: 842
  added_tables: 3
  modified_tables: 11
  removed_tables: 1
events:
  - table_ref: "hive_prod.dws.dws_trd_order_shop_1d"
    diff_type: "MODIFIED"
    sub_types: ["COLUMN_ADDED", "ETL_LOGIC_CHANGED"]
    added_columns: ["live_channel_type"]
    removed_columns: []
    type_changed_columns: []
    etl_ast_diff:
      where_added: ["order_source <> 'INTERNAL_TEST'"]
  - table_ref: "hive_prod.dwd.dwd_usr_legacy_tag_df"
    diff_type: "MODIFIED"
    sub_types: ["COLUMN_REMOVED"]
    removed_columns: ["old_vip_level"]
```

* **`UNCHANGED`（通常占每日 95%–99% 的表）**：四个哈希完全一致，S07 直接在发布视图中继承上一版本的图节点、向量切片与 C 区认证绑定证明，**零重算开销**。
* **`ADDED`（新增表或新增离线任务）**：增量写入 Neo4j 与 Milvus，并进入"核心表识别过滤器"决定是否向 S11 推送新资产纳管提案。
* **`MODIFIED`（存量表结构、注释或 ETL 口径变更）**：增量刷新该表图谱属性与向量 Chunk，并按 `sub_types` 路由至第五章的"三级漂移状态机"。
* **`REMOVED`（表下线删除）**：在当前快照视图中软下线（Tombstone）对应检索索引，并将引用该表的 C 区 Mapping 标记为 `dangling`。

## **3.4 全量数仓整库接入的三道性能与安全护栏**

当项目采用“整库全量拉取所有数仓表进入 B 区”策略时，虽然免去了人工维护白名单的负担并保证了 B2/B3 跨层加工血缘不断链，但面对动辄数千张表的全仓规模，必须在 S05、S08/S09 与 S11 之间部署以下三道工程护栏：

1. **护栏一：B1 表级查询准入分级（`query_policy: queryable | lineage_only`）——保留完整血缘，严禁直查中间表**
   * **问题动因**：全量拉取不可避免地会把 `tmp_*`、`stg_*`、`mid_*`、`*_bak` 等 ETL 临时过程表与历史备份表带入 B 区。这些表是串联底层明细到顶层宽表血缘的关键跳板，但数据往往未经清洗去重或仅保留局部中间态，绝不能用于直接回答业务问数。
   * **工程机制**：S05 在生成 `*.ossie.yaml` 时自动识别并写入 `query_policy` 字段。命中过程表/备份表规则的对象标记为 `lineage_only`（其余标准表标记为 `queryable`）：
     * 在血缘与挖掘侧：`lineage_only` 表**正常参与 B2 血缘拓扑构建与 B3 口径溯源**，确保跨多层加工的字段血缘不断裂；
     * 在检索与执行侧：S08 `search_knowledge` 与 `describe_tables` 默认过滤 `lineage_only` 表（仅在 `trace_lineage` 血缘溯源时可见）；S09 `validate_sql` 执行硬性护栏拦截——一旦检测到待执行 SQL 在 `FROM` 或 `JOIN` 中直接引用了 `lineage_only` 表，立即拒绝通过并引导 Agent 改用下游 `queryable` 标准层表。
2. **护栏二：剥离动态样本后的静态预哈希短路（Static-Payload Pre-Hash Short-Circuit）——防 Sample 假阳性失效并跳过重复 AST 解析**
   * **问题动因**：全仓包含数千张表结构与数千个混杂 Shell 变量、Heredoc、Livy/Beeline 命令及 Spark SQL 的离线脚本，且每次 DTB 拉取响应中均附带每日变化的 `sample_rows` 采样行与统计字段。若不先剥离动态样本就计算预哈希，会导致短路命中率归零；若每日全仓重跑 `sqlglot` AST 解析，同步窗口与 CPU 消耗将急剧膨胀。
   * **工程机制**：S05 拉回单表响应载荷后，先执行毫秒级 `O(1)` 字段剥离——将 `sample_rows`、`row_count`、`latest_partition` 等易变键值摘出并经基础正则脱敏后静默覆盖写入旁路 `*.sample.json`（严格采用项目级服务 Key 公共样本，严禁混入个人取样），随后**仅对纯静态 DDL 定义与原始脚本字符串计算轻量级 `raw_static_hash`（静态载荷 SHA-256）** 并与上一已发布快照比对。对于每日 95%–99% `raw_static_hash` 未变动的表与脚本，直接短路跳过 SQL 脱敏与 `sqlglot` AST 解析环节（同时快速完成低基数枚举列的 `observed_enums` 并集检查），原样复用上一批次静态产物，实现“样本天天静默保鲜、静态哈希纹丝不动、千表分钟级同步”。
3. **护栏三：真实数据采样探查惰性化（Lazy Data Profiling）——严禁全仓扫表挤占数仓算力**
   * **问题动因**：C 区 `mapping v1` 需要列维值画像（`column_profile`）支撑枚举映射，且 `verified_joins` 需要真实数据唯一性/基数验证（`ManyToOne` / `OneToOne`）。若在 S05 全量拉表阶段对数千张表自动下发 `SELECT COUNT / DISTINCT` 探查 SQL，将严重冲击生产数仓计算队列。
   * **工程机制**：严格限定 S05 每日全量同步为**纯静态元数据与脚本文本拉取（零数仓计算查询下发）**。涉及生产数仓计算的列维值采样探查与 JOIN 基数核验，改为走独立限流队列并**仅在资产向 C 区晋升时按需惰性触发**：
     * 触发节点 A：某张 `queryable` 表入选 4.1 节冷启动锚定批次或因线上问数热度达标被提拔，准备生成 C 区 `mapping.yaml` 草稿时；
     * 触发节点 B：审校人在 S11 工作台显式批准/核验某条跨表 `verified_joins` 关联或配置 `lookup_dim_values` 枚举索引时。

# **四、 A+B 双向语义对齐与离线 SQL 逆向挖掘机制（S04/S05 → S11 → S06）**

为了解决"A 迁 C 只有裸概念、缺乏表结构支撑"的核心短板，在保持 `ontology/` 纯洁性的基础上，建立从 B 区向 C 区 mappings/ 与 semantic/ 主动输血的双向对齐引擎。

## **4.1 冷启动“A+B 自适应联合锚定”与长尾热度晋升流水线**

由于不同项目通过 S05 接入 B 区的表规模与分层纯净度差异极大（既有仅包含几十张精选集市宽表的轻量项目，也有整库拉取上千张全分层表的原始大仓），若采用固定百分比（如一律截取 20%）会导致小项目漏绑核心表、大项目审校爆仓或同名脏字段跨层打架。因此，在 `warehouse` 类型项目完成首次 S04 文档切片与 S05 元数据拉取后，由平台级凭据（Platform SK）按以下四步自适应流水线执行联合锚定：

1. **第一步：规则硬去噪（Blacklist Denoising，全规模必选）**\
   无论接入表总数多少，统一先通过表名正则与元数据特征剔除明显的非查询态过程表与历史备份表（如匹配 `tmp_*`、`stg_*`、`mid_*`、`*_bak`、`*_old`、`*_temp` 等规则的物理表），输出干净候选表集合 `N_clean`，从源头屏蔽 ETL 中间半成品表的高频变动噪音。
2. **第二步：基于单批审校容量阈值 `K` 的三档自适应路由**\
   引入项目级可配置参数“单批人工审校容量上限 `K`”（`initial_grounding_cap`，默认值为 60 张表），根据去噪后有效表数量 `N_clean` 自动匹配锚定策略：

| 项目有效表规模（去噪后 `N_clean`） | 典型接入场景 | 自适应锚定路由动作 | 设计依据与防污染收益 |
| :---- | :---- | :---- | :---- |
| 小规模精选项目（不超过 K，如 60 张以内） | 建项目时已配置白名单，仅拉取干净的业务集市宽表与公共维表 | **100% 全量联合锚定**：所有有效表一次性生成 `mapping.yaml` 草稿推入 S11 | 表本身已经过人工精选且规模处于半天可审完的容量内，全量绑定可一步到位实现最高问数覆盖率 |
| 中型业务域项目（K+1 至 300 张表） | 接入单一业务域完整 DWD \+ DWS \+ ADS 分层表，含少量加工表 | **分层优先 \+ 按批滚动推送**：按综合评分排序后以每批 K 张表滚动推入 S11，审完一批自动解锁下一批 | 既不遗漏核心 DWD 明细表，又遵循 ADR-0015 将审校拆分为人工可消化的批次，防止审校员疲劳盲审 |
| 大型未裁剪全仓（超过 300 张表） | 整库无差别接入，底层包含 70% 以上 ODS 贴源表与细碎加工表 | **Top-K 封顶精选 \+ 热度插队晋升**：冷启动仅取评分最高的前 60 至 100 张顶层标准表锚定；其余留 B1 兜底 | 阻断 ODS/中间表与 ADS/DWS 同名字段在 C 区跨层打架导致选错底表；避免数万条未核验映射冲垮审校台 |

3. **第三步：三维优先级打分与正向/逆向交叉合成（当 `N_clean` 超过 `K` 时启用）**\
   对超出单批阈值 `K` 的大中型项目，系统按三项确定性特征计算表级优先级得分并截取前 `K` 张表：
   1. **数仓分层权重**：`ADS / DWS / 公共 DIM` 赋予高权重，核心 `DWD` 赋予中权重，`ODS` 贴源层赋予低权重，为 Agent 确立“官方标准出数层”；
   2. **B2 血缘中心度**：统计该表在 `lineage.json` 中被下游报表或汇总任务引用的度数，优先覆盖公共复用度高的核心模型；
   3. **B1 语义可读性**：评估表中文名、列注释及采样维值画像（`column_profile`）完整度，优先锚定自动合成准确率高、人工返工少的表。

随后将入选表的 B1 字段元数据与 `c_zone/ontology/` 中的 `EntityType` / `ValueType`（含 `display_name`、`synonyms`、`description`）做向量召回 \+ LLM 交叉核验，批量生成标注 `origin: "b_zone_alignment"` 的 `mappings/{domain}.mapping.yaml` 初稿推入 S11 勾选入库。

4. **第四步：未锚定长尾表的“B1 检索兜底 \+ 线上问数热度晋升”闭环**
   1. **B1 全量在库兜底**：冷启动未进入首批锚定的其余长尾表仍 100% 保留在 B1 快照中。在线问数时按 S08 分层检索顺序（`C 区审定覆写 → C 区基线 → A 区 → B 区`），当冷门明细需求未命中 C 区时，仍可回退检索 B1 元数据或触发 `report_knowledge_gap` 上报；
   2. **真实热度驱动转正**：上线运行后，S11 持续统计未锚定表在历史成功 SQL、用户纠错与知识缺口上报中的命中频次；一旦某张长尾表触达热度阈值，立即自动插队触发单表 A+B 联合锚定并推入 S11 审校晋升进 C 区，实现“有人问才精标、没人问不空转”。

## **4.2 B3 离线任务（`etl_task.sql`）的逆向语义挖掘与安全红线**

针对"A 区业务文档描述不确定、真实口径藏在开发代码里"的现状，使用 `sqlglot` 对核心表的 B3 离线加工 SQL 进行静态 AST 挖掘，但严格划定"能挖什么"与"严禁挖什么"的边界：

* **允许并鼓励自动挖掘的三类高价值语义**：
  1. **隐性必选过滤条件（喂养 `required_filters` 与 `filter_predicate`）**：提取离线宽表加工 SQL 中常驻的硬编码业务清洗条件（例如 `is_deleted = 0`、`pay_status IN (2, 4)`、`env = 'prod'`），作为对应表或指标的必选过滤草稿，补齐 A 区文档未写明的底层数据陷阱。
  2. **原子指标计算公式（喂养 `semantic v2` 的 `scope: dataset`）**：提取 ADS/DWS 生成脚本中带有明确业务别名或注释的 `SELECT` 聚合表达式（例如 `SUM(pay_amount - refund_amount) AS net_gmv`），结合表分区键自动组装成单表原子指标 YAML 草稿。
  3. **B→C 反向提名缺失本体概念**：当多条核心层离线 SQL 反复产出某高价值业务字段/指标（如"复购留存率"），但 A 区文档从未提及时，允许对齐器反向生成 `ontology v3` 概念草稿与 `mapping v1` 草稿成对提交至 S11，彻底打破"A 区没写、C 区就永远没有"的单向瓶颈。
* **必须死守的安全红线（严禁照搬离线 JOIN）**：\
  离线 ETL 脚本中的多表 `JOIN` 往往包含多步临时表去重、特定窗口截断或容忍中间态发散，**绝对禁止将 B2/B3 中的 ETL `JOIN` 直接转录为 `mapping.yaml` 中的 `verified_joins`**。所有在线查询跨表 `verified_joins` 必须通过真实数据唯一性/基数探查（确认 `ManyToOne` 或 `OneToOne` 且分区对齐）并经人工审批（ADR-0015）后方可生效。

## **4.3 C 区与 B1 的职责边界："C 区锁骨架红线，B1 兜底长尾字段"**

为防止开发人员每天新增普通字段导致 C 区 YAML 维护崩溃，明确划分运行时双层职责：

* **C 区必须显式纳管的四类骨架资产**：1）核心业务实体标识与主键（`identify_by` / `composite_keys`）；2）含特定聚合公式或多口径变体的业务指标（`semantic/`）；3）表级与指标级必选过滤红线（`required_filters`）；4）跨表安全关联路径（`verified_joins`）。
* **B1 动态兜底的长尾属性列**：对于一张**已在 `mapping.yaml` 完成表级认证与必选过滤约束**的核心表，开发人员日常新增的普通描述性维度列或明细展示列（如新增 `live_channel_type` 渠道标签列），**无需强制写入 C 区 YAML**。在线问数时，Agent 通过 `search_knowledge` 命中 C 区表级映射与必选过滤条件后，调用 `describe_tables` 直接读取同 `release_id` 下的最新 B1 快照获取该新增列名即可拼装 SQL，并在 S09 `validate_sql` 中结合 B1 Schema、必选过滤条件、分区裁剪与 `fanout_grain_check` 完成安全校验。

# **五、 三级漂移判定状态机与"局部熔断"发布机制（S07/S08/S09 协同）**

针对每日 `BZoneDiffReport` 识别出的增量变化，废除原有"一处映射失效即阻断全局发布指针切换"的刚性规则，改为**三级漂移分类处置与局部降级机制**。

## **5.1 三级漂移判定与处置矩阵**

| 漂移等级 | 典型 B 区每日变更场景 | S07 发布指针动作 | C 区绑定状态流转 | S11 审校台与通知动作 | S08 / S09 在线问数表现 |
| :---- | :---- | :---- | :---- | :---- | :---- |
| **L1：无损增量变更** | 新增表、存量表新增列、仅修改表/列注释（`schema_meta_hash` 变而 `schema_core_hash` 未变） | **自动放行切换**至新快照 `release_id` | 原有绑定直接继承 `current` | 若新增表属于 DWS/ADS 核心层，自动生成新表纳管提案卡片（低优提醒） | 全量最新表结构、新字段与新注释立即可查可用 |
| **L2：兼容或可自愈变更** | 数值类型安全拓宽（如 `INT` 拓宽为 `BIGINT`）；或检测到字段重命名；或 B3 `etl_ast_hash` 口径微调 | **自动放行切换**（重命名在未合并补丁前对该单指标局部挂起） | 类型拓宽保持 `current`；字段重命名暂标 `dangling` 并附带自愈补丁 | 自动生成单行 YAML 修复补丁（如更新 `expression` 列名或提示核对新 ETL 过滤条件）供一键审批 | 未受影响指标全部正常；重命名字段待一键合并补丁后即刻恢复 |
| **L3：破坏性漂移** | C 区在用映射引用的物理表被删、核心列被删、不兼容类型变更（`DECIMAL` 变 `STRING`）、表粒度或分区键变更 | **全局快照照常切换发布，仅对受损资产执行"局部熔断"** | 按 `字段 → Mapping → 原子指标 → 派生指标` 级联标记为 `dangling` 或 `incompatible` | 立即生成高优告警工单推送给项目维护人，展示级联受影响指标清单 | 其余 99% 正常资产用最新快照查数；**仅被熔断指标隔离 SQL 生成能力**（保留业务口径解释并明确告知底层表结构变更维护中） |

## **5.2 基于 B2/B3 列级血缘的"字段重命名自愈提案"**

开发人员重构表结构时极常见的一种操作是规范化改名（例如将 `usr_id` 改为 `buyer_user_id`）。当 S05 Diff 发现某表同时存在 `removed_columns: [col_old]` 与 `added_columns: [col_new]` 时：

1. 对齐器检查该表当日更新的 B3 `etl_task.sql` AST 与 B2 列级血缘，确认是否存在同一上游源字段原先投影为 `col_old`、现投影为 `col_new`（且物理类型兼容）；
2. 若确认匹配，S11 自动生成一份预填充 Diff 的审校提案（将 `mappings/*.mapping.yaml` 中的 `col_old` 替换为 `col_new`），审校人点击批准后触发 S07 极速增量重验，几秒内即可将该指标从 `dangling` 恢复为 `current`。

## **5.3 会话级快照一致性与执行前二次防漂移校验**

1. **轮次级读视图锁定**：在线问数会话启动时，S08 锁定当前激活的 `project_id + release_id`（对应唯一确定的 `c_commit_sha + b_snapshot_id` 组合），保证同一次推理中的 `search_knowledge`、`describe_tables` 与 `validate_sql` 看到完全一致的表结构与映射状态。
2. **局部熔断精准拦截**：S08 在检索召回时默认过滤或显式标注状态非 `current` 的 C 区映射；若用户直接点名查询某处于 `dangling` / `incompatible` 状态的指标，MCP 工具直接返回该指标的业务定义及"底层物理表字段于今日快照发生破坏性变更，已暂停取数等待审校修复"的结构化提示，严禁大模型退化为盲猜物理列名硬拼 SQL。
3. **执行前版本核验**：若用户在确认 SQL 期间后台恰好完成了包含破坏性修复的新 `release_id` 切换，S09 `execute_query` 检测到计划绑定的旧绑定已失效时，拒绝直接执行旧 SQL 并引导基于最新快照秒级重验。

# **六、 模块增量改造清单与分阶段落地建议**

为配合当前仓库 `S01`–`S14` 的工程研发节奏，建议分三个迭代阶段将本设计融入现有模块规范：

## **6.1 各模块具体契约补充点**

* **S05（`05-warehouse.md`）**：引入动静载荷分流机制，将每日变化的采样行与统计量剥离至旁路 `*.sample.json` 原地脱敏静默覆盖，仅对纯静态 DDL 与脚本计算 `raw_static_hash` 预哈希短路（跳过重复 AST 解析），并对低基数枚举列维护 `observed_enums` 集合扩张检测；严格保持同步期零数仓计算 SQL 下发；在 `*.ossie.yaml` 中新增 `query_policy`（`queryable` / `lineage_only`）准入标记；在 `manifest.json` 中扩展 `schema_core_hash`、`schema_meta_hash`、`lineage_hash`、`etl_ast_hash` 四个字段并产出 `BZoneDiffReport`。
* **S07（`07-builds.md`）**：将构建流水线改造为消费 `BZoneDiffReport` 的增量图/向量更新器；修改发布门禁策略，将"存在失效映射即阻断发布指针切换"修改为"L1/L2/L3 分级放行 \+ 绑定状态表局部熔断（`dangling` / `incompatible`）"，同时提供强制全局阻断的可选严格模式开关（`strict_release_gate: false` 默认关闭）。
* **S11（`11-distillation.md`）**：在现有四路在线蒸馏（对话、历史 SQL、用户纠错、知识缺口）基础上，正式加入**第五路供给源——“B 区冷启动与每日增量逆向对齐提案（`origin: b_zone_alignment`）”**，内置“黑名单去噪 \+ 容量阈值 `K` 三档自适应路由 \+ 长尾表热度晋升”机制，支持按批次勾选确认与字段重命名一键自愈。
* **S08 & S09（`08-retrieval-mcp.md` / `09-query.md`）**：`describe_tables` 支持将当前发布快照的静态 `*.ossie.yaml` 与旁路最新 `*.sample.json` 动态拼接返回，并在 `observed_enums` 扩张时增量刷新 `lookup_dim_values`；增加对 `query_policy: lineage_only` 中间过程表的默认隐藏与 `validate_sql` `FROM / JOIN` 硬性拦截；完善局部熔断指标（`dangling` / `incompatible`）的降级返回结构；支持已认证核心表下的未映射普通维度列通过 B1 合法参与查询，并将主动数据库列探查与关联基数验证收敛为仅对晋升 C 区表按需惰性执行。

## **6.2 三阶段实施路线图**

1. **Phase 1（跑通增量底座与局部熔断）**：实现 S05 单表分层哈希与 `BZoneDiffReport`，打通 S07 增量索引更新与 L3 局部降级放行机制，确保数仓每日改表不再卡死全局发布、也不重复全量灌库。
2. **Phase 2（打通自适应冷启动 A+B 联合锚定与热度晋升）**：落地黑名单硬去噪、审校容量阈值 `K` 三档自适应路由（小规模集市 100% 全量锚定、大数仓按分层+B2 血缘中心度+注释完整度截取 Top-K）及线上长尾热度插队晋升，实现 B1 表字段与 A 区 `ontology v3` 批量交叉生成 `mapping v1` 初稿。
3. **Phase 3（深挖 B3 离线 SQL 口径与重命名自愈）**：接入 `sqlglot` 对 `etl_task.sql` 的 `WHERE` 谓词、`SELECT` 聚合公式及列重命名血缘解析，实现隐性业务口径的自动提取与字段改名一键修复闭环。
