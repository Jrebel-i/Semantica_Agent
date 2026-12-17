# #132 · S17.13 集成目标格式、旧读写清理与全量回归验收

验证基线为 `s17/ossie-native-models` 的 `23db64f`，候选改动位于该基线之上的工作区。数据库迁移头保持 `0059_pg_only (head)`，未修改 `backend/migrations/versions/` 下任何历史迁移，未增删或修改 10 项公共 MCP 工具的名称和输入结构。

## 清理与同步摘要

- 移除旧 C 区闭合 Schema `backend/src/semantica_agent/modules/semantics/assets.schema.yaml`、旧导入转换器 `legacy_importer.py`、旧端点 `POST /zone-c/import-legacy` 与 `POST /proposals/from-legacy-import`、`lifecycle.py` 中整条 `overrides/` 解析、废弃前端组件 `web/src/components/SemanticFields.tsx` 以及旧自定义 `layer` / `template_version` / 独立 `scenarios/*.yaml` / `yaml_file` 消费残留。
- 保留 `init/` 历史设计文档、历史 Git 仓库和全部已应用 Alembic 迁移；数据库 `layer` / `template_version` 列仅作索引元数据。
- 补齐 `BusinessRule.non_formula` 对 `display_name` / `description` / `scope` / `conditions` / `exceptions` 全文本字段拦截、复合键顺序校验、纯知识项目 `ontology` + `knowledge` 路径许可与审校表单多数据集指标查找。
- 同步 [ADR 0002](../../docs/adr/0002-pg-hybrid-retrieval.md) 的 S17 明确例外、[contracts.md](../../docs/specs/contracts.md)、[project-mcp.md](../../docs/project-mcp.md)、[business-scenarios.md](../../docs/business-scenarios.md)、[06/07/09/15 规范](../../docs/specs/)、OpenAPI 快照、`web/src/api/schema.generated.ts` 及前端测试夹具。
- [docs/code-standards.md](../../docs/code-standards.md) 存量失败基线已清零（0 项）。

## L16-01 至 L16-24 逐项自动化验证矩阵

| 编号 | 自动化覆盖入口 | 本地自动化结果 | 集群待复验项（#133） |
| --- | --- | --- | --- |
| L16-01 | `test_cross_doc_migration.py`、`test_native_knowledge_topics.py`、`test_migration_delivery.py`、`test_s17_integration.py::test_cross_document_delivery` | PASS | 真实千篇文档与测试模型召回/合并质量 |
| L16-02 | `test_native_knowledge_topics.py`、`test_cross_doc_migration.py`、`test_reuse_cross_doc_review.py` | PASS | 真实模型纯流程文档去重与向量复用 |
| L16-03 | `test_native_scenarios_pending.py`、`test_scenario_drafts.py`、`test_pg_scenario_drafts.py` | PASS | 真实多用户并发提交与桌面/窄屏操作 |
| L16-04 | `test_single_asset_topic_read.py`、`test_s17_integration.py::test_empty_warehouse_to_pinned_native_rollback` | PASS | 隔离集群冻结 A 区后 Web/CLI 实测 |
| L16-05 | `test_withdrawal_disable_propagation.py`、`test_single_asset_topic_read.py`、`test_ossie_export.py`、`test_s17_integration.py` | PASS | 非所有者 PG RLS 跨发布与回滚权限复验 |
| L16-06 | `test_cross_doc_migration.py`、`test_withdrawal_disable_propagation.py`、`test_query_business_target.py`、`test_reuse_cross_doc_review.py` | PASS | 真实只读 Gov / DTB 拦截与恢复验证 |
| L16-07 | `test_native_scenarios_pending.py`、`test_evidence_only_release.py`、`test_governance_rework.py`、`ReviewBatch.test.tsx` | PASS | 真实双人并发审校与冲突恢复 |
| L16-08 | `test_native_scenarios_pending.py`、`test_cross_doc_migration.py` | PASS | 真实模型空项目无归属公式识别 |
| L16-09 | `test_native_scenarios_pending.py`、`test_cross_doc_migration.py` | PASS | 真实表列补齐与转正发布 |
| L16-10 | `test_native_adp.py`、`test_s17_integration.py::test_mixed_input_rejected_atomically` | PASS | 生产构建容器与网关入参边界复验 |
| L16-11 | `test_native_scoped_metrics.py`、`test_mapping_physical.py`、`test_semantic_extensions.py` | PASS | 真实 B1 快照复合键与角色校验 |
| L16-12 | `test_native_scoped_metrics.py`、`test_query_mapping.py` | PASS | 真实多数据集同名指标查询 |
| L16-13 | `test_native_scoped_metrics.py`、`test_ossie_export.py`、`ZoneCOssieExport.test.tsx` | PASS | 真实导出包校验与离线消费验证 |
| L16-14 | `test_native_scoped_metrics.py`、`test_native_scenarios_pending.py`、`test_query_business_target.py` | PASS | 真实派生依赖链逐项转正演练 |
| L16-15 | `test_native_scenarios_pending.py`、`test_single_asset_topic_read.py`、`test_query_business_target.py`、`ScenarioCatalog.test.tsx` | PASS | 真实工作台场景浏览与取数交互 |
| L16-16 | `test_native_knowledge_topics.py`、`test_evidence_only_release.py`、`test_cross_doc_migration.py`、`test_s17_integration.py` | PASS | 真实 pgvector 增量向量复用率实测 |
| L16-17 | `test_evidence_only_release.py`、`test_migration_delivery.py`、`EvidenceRelease.test.tsx` | PASS | 分布式 Celery/Redis 重放与构建隔离 |
| L16-18 | `test_query_business_target.py`、`test_cli_physical_confirmation.py`、`test_s17_integration.py` | PASS | 真实个人 DTB 凭证下零误提交复验 |
| L16-19 | `test_query_business_target.py`、`test_cli_clarifications.py`、`test_cli_physical_confirmation.py` | PASS | 真实 Web/CLI 歧义澄清交互 |
| L16-20 | `test_cli_physical_confirmation.py`、`test_s17_integration.py::test_empty_warehouse_to_pinned_native_rollback`、`QueryCard.test.tsx` | PASS | 真实 CLI 独立物理核查端到端验证 |
| L16-21 | `test_withdrawal_disable_propagation.py`、`test_query_business_target.py`、`test_postgres_projects.py` | PASS | 多原因停用与真实发布回滚阻断 |
| L16-22 | `test_withdrawal_disable_propagation.py`、`test_single_asset_topic_read.py`、`test_ossie_export.py`、`test_pg_mcp.py` | PASS | 成员移出与专题撤回非所有者 RLS 实测 |
| L16-23 | `test_single_asset_topic_read.py`、`test_pg_mcp.py` | PASS | 大型 YAML 单资产精读延迟与裁剪复验 |
| L16-24 | `test_single_asset_topic_read.py`、`test_s17_integration.py`、`ChatSessionsFlow.test.tsx` | PASS | 桌面/窄屏与 CLI 同版章节精读复验 |

## 全量回归与门禁结果

| 检查项 | 命令摘要 | 结果 |
| --- | --- | --- |
| Alembic 迁移头 | `cd backend && uv run alembic heads` | `0059_pg_only (head)`，0 处历史迁移改动 |
| 后端全量（165 文件，6 互斥分片，SQLite/非 PG） | `TMPDIR=/var/tmp UV_OFFLINE=1 uv run pytest -q --tb=short --show-capture=no -rfE` | **1,651 passed, 0 failed**（58 项 PG 专用在独立 PG 轮次全跑；含修复后的 `test_review_batch.py` 6/6、`test_semantic_extensions.py` 22/22、`test_s17_integration.py` 10/10） |
| PostgreSQL 18.7 专项（全部 18 个 PG 文件） | `SEMANTICA_TEST_PG_BIN=... LD_LIBRARY_PATH=... uv run pytest -q tests/*pg*.py tests/test_postgres_projects.py tests/test_synthesis_worker.py` | **67 passed, 0 failed, 0 skipped**（私有 Unix socket、pgvector、pg_trgm、非所有者运行/构建角色分离；其中 58 项为非 PG 轮次跳过的 PG 专用用例，9 项为 `test_synthesis_worker.py` 共享非 PG 用例） |
| 后端去重总计 | 165 个后端测试文件 + `../tests/test_agents_size.py` | **1,709 去重通过（1,651 非 PG + 58 PG 专用）+ 2 项 AGENTS 守护，0 failed** |
| 前端全量 Vitest（53 文件） | `cd web && pnpm vitest run --maxWorkers=4 --minWorkers=1` + B1/N1 修复后 `DistillationReviewFlow.test.tsx` 6/6 | **53/53 文件，689/689 passed, 0 failed** |
| Ruff  lint 与格式 | `cd backend && uv run ruff format --check . && uv run ruff check .` | 通过（489 文件） |
| 契约与类型检查 | `test_openapi_contract_snapshot_is_in_sync`、`pnpm check:contract`、`pnpm typecheck` | 通过 |
| 前端生产构建 | `cd web && pnpm build` | 通过（Vite 主包 > 500 kB 既有提示） |
| AGENTS.md 大小守护 | `uv run pytest -q ../tests/test_agents_size.py` | 通过（5,661 / 16,000 字节） |
| 卫生与旧格式残留 | `git diff --check`、敏感词扫描、旧导入/Schema/`yaml_file` 扫描 | 全部 0 命中 |

## S17-A1 至 S17-A4 适用范围与集群待复验清单（#133）

| 范围 | 状态 | 说明 |
| --- | --- | --- |
| S17-A1 后端 | PASS（本地） | 全量 165 个后端测试文件（含 18 个 PG 18.7 隔离实库文件）通过，覆盖空数仓全链路、六通道治理、原生双发布回滚、混合旧格式原子拒绝、纯知识零 B/DTB 调用。 |
| S17-A2 前端 | PASS（本地） | 全量 53 个前端测试文件（689 项）、契约校验、`tsc -b` 与 `vite build` 通过；真实浏览器桌面/窄屏与深浅色视觉矩阵留待 #133。 |
| S17-A3 集成 | PASS（本地） | `test_s17_integration.py` 串联表单/YAML 导入、六类迁移通道、审校、提交、构建、四类 Ossie 导出、MCP 检索/精读、评测、Web 聊天、CLI 指标查询与独立物理核查、两份新格式发布间回滚（含旧发布未用确认 `QUERY_RELEASE_CHANGED` 拦截）及纯知识项目隔离。 |
| S17-A4 隔离集群 | **Not run** | 本机环境未配置远端 SSH 构建节点、`kubectl`/`helm`、隔离 K8s 命名空间、测试 PostgreSQL 非所有者集群实例、授权测试模型网关与个人只读 Gov 账号；留待 #133 执行 L16 24 场景集群实测、L11/L15 5k/30k 资产规模与并发、L14 1,000 篇/300 篇高频概念真实模型与中断恢复、L01–L13/L15 全站恢复与双发布回滚演练。 |

## #133 交接清单

- 候选分支：`s17/ossie-native-models`（待本票提交后以实际提交 SHA 作为 `#133` 冻结候选 SHA）
- 数据库迁移头：`0059_pg_only`（无新增迁移）
- 必须实测项：远端授权 SSH 构建冻结镜像、隔离 K8s 命名空间、非所有者 PostgreSQL + pgvector + RLS、授权测试模型与个人只读 Gov 账号、L16-01 至 L16-24 逐项脱敏证据、L11/L15（5,000 与 30,000 资产规模/Recall@K/P50/P95/向量复用）、L14（1,000 篇文档/300 篇高频概念/第 3 批前后中断与租约接管）、L01–L12/L13/L15 整站与回滚恢复。
