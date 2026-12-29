# 0005 纯索引构建与问数实时物理校验

**已采纳。** 本决策在 [ADR 0004](0004-declarative-bc-reconciliation.md) 的基础上进一步明确 S07 构建边界，替代原 [ADR 0002](0002-pg-hybrid-retrieval.md) 与 ADR 0004 中要求 S07 持久化维护 `knowledge_disables` 负面证据账本、在构建期因缺少 D2 粒度证明/JOIN 证明/B-C 漂移将 C 区资产移出图和向量索引、在构建期执行跨版本 `diff.compare` 策略阻断，以及在问数期对缺失 D2/JOIN 证明执行硬阻断的条款。

完整保留：不可变发布清单与 PostgreSQL 索引完整性校验、项目级 RLS 与权限授权、A 区文档撤回与 CLI 线索撤权、显式废弃（`deprecated`）资产排除、S05 全量拉取三项骤降熔断（表数/总列数/单表列数）、B-C 持续对齐工作台与 S06/S11 治理审校，以及 S09 只读 SQL 语法、方言、分区裁剪、可查询表范围与执行确认锁。

## 背景与定位

S07 构建的核心职责是**将已审核提交的 A/B/C 知识编译入图、入向量化、校验索引完整并原子切换生效版本（支持历史回滚）**，而不是充当治理审批拦截器或永久负面黑名单账本。

此前构建期和读取期叠加了多层治理门禁（`RuntimeDisable` 历史账本、`evidence_damaged` 跨版本锁定、构建期 `ledger.analyze` 强隔离、双轨构建页「根因故障」大看板），导致：
1. 历史上短暂的快照异常一旦写入 `knowledge_disables`，即便实测证据已完好也无法自动恢复，大面积锁死线上指标与专题；
2. 缺少 D2 粒度声明或 JOIN 证明会把整张表的语义资产踢出图和向量索引，问数甚至无法检索到业务口径；
3. B-C 差异治理职责与「B-C 持续对齐工作台」重复，增加维护心智负担。

## 决定

1. **构建只做知识入图与向量化（Pure Index Build）**
   - `builds/sources.py` 将当前有效 A 区文档、B 区最新已交付快照卡片、C 区已提交资产（仅排除显式 `deprecated`）全部按结构编译为图节点、证据与向量分块，写入 PostgreSQL 索引后原子切换 `CurrentRelease`。
   - 构建契约升级为 `build_contract_version = "s18.0"`、`parser_versions["compiler"] = 2`，确保重新全量构建时不会因旧摘要去重跳过重索引。
   - 移除构建期的跨版本 `diff.compare` 阻断、`publication_blocked`、`report_json` 写入与 `RuntimeDisable`（`knowledge_disables`）所有读写；双轨构建前端页面移除 `AssetImpacts`（「根因故障」）与旧影响范围报告，仅保留来源快照、入图/向量化进度、生效发布与历史回滚，并保留跳转「B-C 持续对齐工作台」入口。
   - 兼容性演进：本阶段**不删除**历史数据库表 `knowledge_disables` 和列 `knowledge_builds.report_json`（仅停止 ORM 映射与应用读写，待新全量构建稳定并度过回滚窗口后再通过独立迁移清理）；通过 `builds/release_projection.py` 对存量旧版 `manifest` 提供只读兼容投影（不改写原 `manifest` 字节，保留 `published_digest` 完整可核验）。

2. **1.A · 取消 D2 粒度证明与 JOIN 证明的构建与问数硬阻断**
   - 缺失、过期或撤销的 D2 粒度声明与 JOIN 质量证明不再阻止资产入图/入向量化，也不再阻断问数生成与校验 SQL。
   - `query/grain.py` 保留基于已提交模型与 SQL AST 的结构性安全校验（唯一明确已声明 JOIN 路径、等值键完整、分区对齐、允许的 JOIN 语法、可检测的跨事实表扇出防护），移除 `join_proofs` 审批/有效期/唯一性报告及 D2 强一致校验，缺失证明仅作为可选治理提示；D2 与 JOIN 治理评估继续留在 S06/S11 与 B-C 对齐工作台。

3. **2.A · 问数期按 `B_latest` 执行轻量物理表列核对与安全兜底**
   - 构建与检索阶段不做 B-C 阻断；仅在问数上下文构建、SQL 校验、确认复核与提交执行（`query/live_schema.py`）时，按本次涉及的物理表集合定向查询最新已交付快照 `B_latest`（仅 `query_policy = "queryable"` 表，走 `(project_id, batch_id, table_fqn)` 索引，不扫描全仓、不触发全量表差异）。
   - 若 C 区引用的表或列已在 `B_latest` 中消失，保留 C 区业务定义解释并明确告知缺失列名与最新物理表结构兜底信息，阻止提交必报错的 SQL；一旦后续交付恢复该列，无需重跑构建或人工解除账本即可自动恢复。
   - 执行计划将知识发布身份（`release_id`、`published_digest`、`c_commit`）与实时物理校验身份（`B_latest` 的 `batch_id` 与涉及表列结构摘要）绑定进 `dependency_digest`，防止确认与执行之间发生静默 schema 漂移。
