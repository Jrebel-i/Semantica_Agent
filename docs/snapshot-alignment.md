# B 区快照差异与 B-C 双向对齐 · v1.1

本页整理 [v1.0 讨论稿](../init/Semantica%20DataAgent：B%20区快照增量%20Diff%20与%20B-C%20双向语义对齐设计文档.md) 的实施建议。沿用 [ADR 0001](adr/0001-modular-monolith.md) 和[原生编译规则](specs/contracts.md)。在已有增量构建、查询校验和人工审校中实现，保持十项 MCP 工具和三层文件格式。下文是待开发和验收的设计。

## 1. 从授权清单到变更报告

1. S05 对项目授权范围做全量元数据拉取，按来源、项目、批次和完整三段表名暂存。保存授权范围摘要、清单总数、分页完成标志、附件校验和、解析诊断。先验证分页连续、标识唯一、业务成功、未截断且范围一致。任一无法核实，批次失败，显示原因和重拉入口，不发删除事件、不触发候选构建。
2. 权限收缩立即失效对应访问，范围变化单独审计，按新范围重新核准并全量建基线。只有可比且完整的清单差集才是删除候选。异常删除量按项目配置拦截，需复核来源后重拉。首次接入无基线，先全量。纯知识项目跳过本流程。
3. S05 发布不可变只读输入。S07 从**当前生效发布**取基准 B，与候选 B 比较。采集成功不等于发布成功。排队合并或回滚后重算差异，不能取上一次拉取作基准。未变表复用产物，新版仍包含完整读视图。即使 B 不变，也要处理 A、C、规则及上游依赖变化。

| 比较项 | 规范化与失效范围 |
| --- | --- |
| `raw_static_hash` | 静态原始输入的内容摘要。原文、解析环境和依赖均可复用才跳过解析。格式变化可复用等价产物，单独保留新证据定位 |
| `schema_core_hash` | B1 表名、列及位置、类型与精度、可空性、粒度、分区、键及约束。集合排序，保留有意义的列序和复合键顺序。重验物理引用与关联 |
| `schema_meta_hash` | 表列说明、别名和标签。刷新检索与候选，敏感级别或准入变动另走策略重验 |
| `lineage_hash` | B2 有向依赖、表达式映射、证据来源与置信状态。重算新旧图并集的下游闭包，删除的旧边也参与传播 |
| `etl_ast_hash` | B3 脱敏语句的规范语法树。保留方言、宏语义、投影顺序、过滤常量变化和关联条件。敏感字面量只留受控等值指纹。解析失败标为未知，禁用相关复用和推断 |

摘要使用 SHA-256 和版本化规范序列化。快照另锁定解析器、方言、脱敏、授权策略、模型和模板版本。不兼容时重算，无法可靠增量时做全量验证。拉取时刻、行数与最新分区统计独立存储。枚举索引仅来自已授权版本化来源，需同步删除及撤权。B3 是脱敏 `etl_task.sql`。个人取样经 S09 鉴权，禁止 Pull Key 探查业务行或将样本写入快照、向量及共享描述。

### BZoneDiffReport

S05 提供清单，S07 生成项目内不可变报告。构建详情按 `builds:manage` 展示汇总与分页条目。以下为字段约定，实际路由由模块契约维护。

- 报告标识含 `project_id / report_id / base_release_id / base_snapshot_id / target_snapshot_id / a_snapshot / c_commit / rules_version / scope_hash`。另存完整性检查、策略版本、诊断、门禁结论及生成时间。报告过期时禁用发布。
- `UNCHANGED / ADDED / MODIFIED / REMOVED` 按表互斥。基准数等于未变、修改、删除之和，候选数等于未变、修改、新增之和。失败批次不填虚假零值。条目含表名、变化维度、字段前后值、证据引用、查询策略、最高风险和原因。影响清单按稳定引用去重，保留每条依赖路径和绑定状态。风险统计与表变化统计分开。
- 提交发布前在同一事务复核项目、作业所有权、基准指针、冻结输入及当前策略版本。过期中止重算。图、向量、绑定状态、证明和隔离清单均就绪且一致，才一次切换 `release_id`。重试以项目、基准、输入摘要和规则版本去重。

### 可复验的报告示例

以下为[快照差异页](../init/semantica_dataagent.html#diff)的脱敏示例。沿用 v1.0 的快照标识及四类计数。未变项由清单索引定位，示例仅列五张变化表。`scope_hash` 为演示占位，真实记录保存完整摘要。

```yaml
project_id: default
report_id: diff-209-210
base_release_id: R-108
base_snapshot_id: B-209
target_snapshot_id: B-210
a_snapshot: A-018
c_commit: example-c-11
rules_version: v1
policy_version: p3
scope_hash: example-same-scope
generated_at: '2026-12-13T02:15:00Z'
checks: {complete: true, scope_equal: true, impact_known: true, indexes_ready: true}
gate: publish_with_isolation
summary: {unchanged_tables: 1790, added_tables: 1, modified_tables: 3, removed_tables: 1}
events:
  - table_ref: hive.air_dw.dws_air_ticket_sales_1d
    diff_type: MODIFIED
    sub_types: [COLUMN_REMOVED, COLUMN_ADDED, ETL_ALIAS_CHANGED]
    removed_columns: [refund_ticket_cnt]
    added_columns: [refunded_ticket_cnt]
    query_policy: queryable
    risk: L3
    binding: {dataset: sales, field: refunded, state: dangling}
    evidence: [B2/dwd_air_order_refund_di/refund_cnt, B3/task_dws_air_ticket_sales_1d]
    affected_metrics:
      - metric:air__refund_ticket_cnt
      - metric:air__net_ticket_cnt
      - metric:air__refund_ticket_ratio
  - table_ref: hive.air_dw.dwd_air_order_issue_di
    diff_type: MODIFIED
    query_policy: queryable
    risk: L2
    type_changed_columns: [{column: ticket_cnt, before: INT, after: BIGINT}]
    evidence: [checks/ticket_cnt/compatible]
  - table_ref: hive.air_dw.dim_client_terminal
    diff_type: MODIFIED
    query_policy: queryable
    risk: L1
    comment_change: {column: os_platform_code, before: 操作系统, after: 终端操作系统编码}
    evidence: [B1/dim_client_terminal/os_platform_code]
  - table_ref: hive.air_dw.tmp_air_refund_di
    diff_type: ADDED
    query_policy: lineage_only
    risk: L1
    evidence: [policy/p3/tmp_air_refund_di]
  - table_ref: hive.air_dw.dim_channel_legacy
    diff_type: REMOVED
    previous_query_policy: queryable
    risk: L1
    evidence: [checks/retired/confirmed, checks/dependencies/none]
```

基准和候选均为 1,794 张表。表仍可查询不代表每个指标都能执行，隔离按绑定及依赖路径生效。若只收到 8 / 9 页，S05 仅记录批次失败和重试入口，不生成上述报告。

## 2. 先判发布条件，再看受影响路径

| 等级 | 证据与动作 |
| --- | --- |
| L1 无损 | 注释或无依赖的新增列，确认不改变展开投影、策略及契约。只刷新相关索引 |
| L2 需重验 | 类型拓宽、ETL 或血缘变化，复核方言、精度、空值、粒度、分区、过滤及关联证明。证明通过才继续取数，未通过按 L3 隔离 |
| L3 失效 | 缺列、删表、键或粒度破坏、证明不足。标记 `dangling / incompatible / unverified`，沿字段、绑定、关联、必需谓词、原子和派生指标传播。保留获准业务解释，停用依赖路径的 SQL |

完整来源、可穷尽的影响集合、有效的全局权限与发布完整性校验全部通过时，允许带隔离清单发布。其余已验证路径照常使用。来源不完整、依赖范围未知、全局约束破坏、严格策略禁止受损发布、基准过期或必要索引缺失，均阻止整个切换。这是发布条件，独立于漂移等级。

已确认损坏、撤权或安全性未知的路径立即进入项目运行时禁用集，记录原因、证据版本和解除条件。范围不明时暂停相应范围取数。保留旧指针、缓存命中、读取历史或回滚均不能清除此限制。修复后仅对新证明覆盖的相同损坏记录解除，避免并发覆盖后续撤权。回滚恢复的是完整知识版本，物理仓库仍须重验。

S08 只按用户当前权限展示固定版本证据。`query_policy` 是项目快照策略。`lineage_only` 只可查看获准血缘，不进入 SQL 选表、维值和取样。名称规则只能降权。`queryable` 还须校验用户表列权限和有效 Mapping。未映射列默认仅发现，若另有已批准的展示策略，只能在同版有效数据集及必要过滤内投影，禁止借此引入关联、聚合、分组或筛选。缺策略即拒绝。

S09 对 Web、CLI、取样及历史 SQL 重用统一检查，解析别名、CTE、嵌套查询和通配列，无法解析即拒绝。执行前复查当前发布、物理结构、权限、禁用集、粒度和关联证明。版本变化或无法核实则停止，重建计划并由本人重新确认。旧回答可按权限追溯，不继承可执行性。

## 3. 双向对齐只产出提案

- **A/C 找 B**。从已批准术语、定义、未绑定概念和失效引用检索授权 B1。结合粒度、类型、实体键和分区排除冲突。**B 找 C**。从新增或变化的表列和 B2/B3 提取投影、去重、聚合、过滤与键，反查已有概念、映射和指标。优先修复已有绑定。离线 JOIN 不证明在线基数，源端过滤可能已在目标生效，不可机械追加。
- 由任一 A/B/C 输入变化触发受影响部分的比对。冷启动按证据强度、关键资产和未绑定需求排序，分批处理，可从每批 60 个目标试验。保存游标、预算和失败项。多候选、弱证据或类型冲突保留待澄清，不能按分数直接选定。热度晋升、全库剖析和固定规模阈值待实测再定。
- S11 沿用提案和修订队列，`b_zone_alignment` 只作来源元数据，不增设蒸馏通道、不写入 C 模板。按项目、基准 A/B/C、目标、证据与规范补丁摘要去重。驳回保留理由，同证据不重开。有新证据显示差异。旧基准不得批准。审批锁定文件与摘要，S06 原子提交，S07 同版重验发布后才恢复。审校和构建权限分别验证。
- B2 上游一致、B3 投影等价、类型兼容且候选唯一只支持“疑似改名”。旧引用仍属 L3。业务含义改变时需连同本体或指标一并送审，不能悄悄改写原定义。

## 4. 同一条链路验收到集群

使用[现有样例](../backend/tests/air/air.semantic_model.yaml)的独立副本。让 `dws_air_ticket_sales_1d.refund_ticket_cnt` 消失并新增 `refunded_ticket_cnt`。预期 `air.sales.refunded` 悬空，当期退票张数、净出票量、当期退票张数率只可解释，净销售额可独立取数。确认对齐提案仅替换 `fields.refunded.column`。先驳回并重放，再用新证据批准。批准后、Git 提交后都应继续隔离，重验发布后才恢复。

复跑截断、收权、回滚、旧确认、解析失败与切换前基准改变。分别对照全量及增量的表、引用、隔离集和检索结果，记录重解析量、向量重建量、耗时、资源峰值和失败恢复时间。验收目标先登记，不能预设节省比例。详见[业务链路](specs/acceptance.md) L04、L05、L06、L08、L11、L12。
