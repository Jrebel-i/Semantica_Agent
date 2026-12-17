# #125 · S17.6 跨篇文档迁移验证

验证记录 @ `174a7efbb2cf15393e23849ba226265c36db3caa` 工作区，基线 `174a7ef`，分支 `s17/ossie-native-models`。未提交或推送。复用现有任务、检查点、预算、证据、决策与修订表，没有修改 Alembic 历史或增加 MCP 工具。

## 双审返工验证 · B1–B9、N4、N5

本轮基线为 `174a7ef` 上尚未提交的 #125 初次实现。以下结果来自本轮独立运行。下文“初次交付”保留此前实测，不计入本轮。使用 Linux 临时副本、锁文件离线依赖、隔离 HOME 和 TMPDIR，后端 `PYTHONPATH=src`。使用本地 SQLite、临时 Git 和确定性网关应答，未连接生产服务。

| 项目 | 验证结果 |
| --- | --- |
| B1、B2 | 返工前副本 `pytest -q --tb=short tests/test_cross_doc_migration.py -k 'restricted_statements or same_anchor'` 有 7 项失败。六条中英文否定、条件、时效陈述均曾被接受，同锚点核验少一条也没有 `MISSING_STATEMENT`。修复后 S04 与 S16 对六条均阻断，少一条或用另一条重复顶替均阻断，完整倒序核验通过。 |
| B3、B4 | 冻结结构化语义摘要，审批从修订覆盖树重算。规则概念、范围，派生依赖、单位，场景成员和专题原文替换这六种篡改在返工前均返回 200，修复后均为 409 且审批决策数为零。另验证正式指标 SQL、单位、过滤及所属数据集任一被改均返回 409。专题按段落正文唯一摘要核对，必须仍包含相同文档、版本和起止行。 |
| B5、B6 | 返工前同名分期公式未产出候选，人工规则、场景和正式指标均误判分歧。修复后两个不交叠期间各自登记、复跑复用，交叠且口径不同保留对照。人工稳定标识不变。缺 `pay_amount` 的聚合在返工前抛出“业务公式不能包含 SQL 或物理表列”，修复后返回 `blocked` 和物理核实提示，未新增数据集或提案。 |
| B7、B8 | 返工前重分析场景提示“场景须有真实归属本体”，重分析流程时预览冲突，历史执行 `blocker` 为空。修复后单独重分析场景或流程均保留整批清单、全部段落和证据标识，明确采纳后审批通过。历史记录先拒绝审批，按下方路径重分析后可审批。回归中发现人工关联预览被误判为历史迁移，已按提案来源区分并复验。 |
| B9 | 初次交付复现的五个旧通道失败已登记到 `docs/code-standards.md` 的 [#131](https://github.com/Jrebel-i/Semantica_Agent/issues/131) 基线。本轮未运行 `test_migration_delivery.py`。 |
| N4、N5 | 审校接口具备三项权限时返回 200 和 `Cache-Control: no-store`，逐一移除权限均为 403，跨项目与非迁移提案拒绝且无数据。前端冲突样例的出处和规则均为 `CONFLICTED`。 |

### 历史数据恢复

未修改历史迁移或批量改写旧台账。缺 `destination`、应有 `target_ref` 或结构化摘要的历史迁移不能按已完成审批。`coverage.recovery` 和 `blocker` 提示重新分析，审批返回 `409 SYNTHESIS_REANALYSIS_REQUIRED`。在业务文档的迁移任务中打开对应执行，选择“用最新版重新分析”。核对同一提案的全部目标、文件与证据后，在审校台采纳预览，再按新修订审批。多目标提案中缺失去向的目标须分别恢复。旧文件格式无法通过原生校验、来源不再授权或其他目标的冻结发布已改变时，先恢复授权和有效来源，按当前发布重建完整迁移任务，旧提案保持阻断。人工关联预览沿用其原有证据检查。

### 本轮定向命令

| 目录 | 命令 | 实测 |
| --- | --- | --- |
| `backend` | `pytest -q --tb=short tests/test_cross_doc_migration.py` | 38 passed |
| `backend` | `pytest -q --tb=short tests/test_{document_migration,semantic_pipeline,evidence_ledger,synthesis_draft,synthesis_preview,synthesis_recovery,synthesis_router}.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py` | 42 passed，两个后端分组各有相同的 Starlette TestClient 弃用警告 |
| `backend` | `uv run ruff check .` | 通过 |
| `backend` | `uv run ruff format --check .` | 471 个文件通过 |
| `backend`、`web` | `uv run --offline python -m semantica_agent.openapi_export`、`pnpm types:gen` | 已同步 `coverage.recovery` |
| `web` | `pnpm vitest run src/components/MigrationReview.test.tsx --minWorkers=1 --maxWorkers=2` | 10 passed |
| `web` | `pnpm check:contract` | 通过 |
| `web` | `pnpm typecheck` | 通过 |
| `web` | `pnpm build` | 通过，有 chunk 大小警告 |
| 根目录 | `git diff --check` | 通过 |

本轮 Red 使用返工前源码副本保留新增测试。Break 使用同一套公开入口对草稿和来源绑定做单项篡改，审批结果见 B3、B4。Not run 包括任务书清单以外的测试、全量套件、真实浏览器、集群、真实 PostgreSQL、模型和数仓。未提交、推送或运行 Docker。

## 初次交付 · 验收边界

| 入口 | 本地正例 | 反例和限制 |
| --- | --- | --- |
| S17-A1 | 使用上传、确认、发布、任务预览与启动、领取任务、迁移和审校 API。ADP 流程、指标字典和结算政策产生一篇专题及一个本体。五条陈述逐段可定位，两个场景引用同一 GMV。首次和重跑共一份提案，审批提交并发布后再次迁移全部复用。另以已存在的模型、映射和 B 快照验证三类原生 YAML 与专题联动，原首项和顺序保留。 | L16-01、02、06、08、09、14、16。纯流程只生成 Markdown。确认跳过零提案。仅引用指向唯一已审专题。无本体的公式两次处理仍为一个无文件提案。利润、利润率及同比只保留直接依赖，均无可执行模型项。删除结构化退款例外后审批返回 409，决策数为零。L16-16 本票验证同文复用、绑定和重分析，未单独测量向量生成次数。 |
| S17-A2 | 组件测试覆盖全量、增量、指定文档和目录、预览失效、空增量、续扫、权限和迟到响应。新组件核对专题、规则、两个待处理状态、引用、跳过、场景、正式候选和复用，以及字典与政策双方原文和已发布对照项。 | 过期修订请求返回 409，未登录返回 401。前端切换修订清空旧展示。采用本地 HTTP 应答及 jsdom，未验收真实浏览器视觉矩阵。 |
| S17-A3 | 七份重复材料在六批上限停止，第七批注入空响应后保留前六份，续扫后一个段落绑定七处来源。主动迁移交付用例验证本地临时 Git 恰好新增一次提交、构建和检索。恢复用例覆盖写回中断、重复领取与确认。 | 含税与净额、退款计入与排除分别保留两个文档锚点，均无新提案。已发布 GMV 同义词命中不同口径时展示原始陈述与已发布路径、ref、定义。遗漏否定产生 `MISSING_QUALIFIER`。模型和数仓由测试夹具提供，真实外部调用为零。 |
| S17-A4 | Not run | 无授权隔离集群、真实模型与只读数仓环境。未验证非所有者 RLS、pgvector、分布式队列、真实会话、24 个场景、规模和全站恢复。 |

## 设计与复核

- 每个目标仍使用冻结发布和同一套双阶段取证。最后一个成功的目标在项目锁内检查同批结果，按业务域组织专题，按完整语境保留规则。已有 YAML 仅追加必要条目，沿用 `sort_keys=False` 规范序列化。项目已提交文件按规范文本比较，不保证导入前的外部注释逐字保留。
- 未确定的口径不会覆盖发布树。名称及已声明同义词用于召回，确定复用还要核对业务对象、范围、时效及口径。正式生成限于可证明的单字段聚合和明确的逻辑字段声明，需已有数据集及映射且通过 B 快照校验。原生受限子集无法表达的内容保留阻断。未生成占位数据集。已确认跳过以经确认的 A 区快照及双阶段一致判断为依据。
- `coverage` 分开统计出处和必要陈述。审校查看接口重查项目、发布、授权及当前修订。审批另核对结构化去向和段落正文。迁移、归并、审校与取数资格各自独立。
- 规范复核发现多个条目共享列表会生成禁用的 YAML 别名，已逐项复制。新增分类提示曾令 5500 窗口无法规划长表，压缩提示后按原阈值通过。当前会话未提供并行子代理工具，规范和验收条件由开发者在同一会话分别核对。

## Red 与 Break

在基线先运行 `pytest -q tests/test_cross_doc_migration.py::test_flow_without_unit_or_grain_is_a_verified_statement`，实测 `AssertionError: 纯流程被强制要求提供量纲`。旧草稿用例另复现 `SEMANTIC_INVALID_PATH`，目标为 `ontology/migration_….yaml`。修复后通过。可在隔离副本用下列最小反向补丁重现纯流程被拒绝，保留测试和符号。

```diff
--- a/backend/src/semantica_agent/modules/distillation/semantic_extract.py
+++ b/backend/src/semantica_agent/modules/distillation/semantic_extract.py
@@ -11 +11 @@
-from .evidence_identity import Narrative, Statement, conflicts, evidence_fingerprint
+from .evidence_identity import Narrative, Rule, Statement, conflicts, evidence_fingerprint
@@ -25 +25 @@
-    rule: Statement
+    rule: Rule
```

临时副本设置 `PYTHONPATH=src`、隔离 HOME 和空 `PYTHONPYCACHEPREFIX`。两次独立破坏均为行为断言失败，恢复后通过。

| 破坏方式 | 定向用例与实测 |
| --- | --- |
| 在 `NativePlan.topic` 无条件返回 | `pytest -q tests/test_cross_doc_migration.py -k 'single_destination and process'`，`assert 'blocked' == 'merged'` |
| 在 `NativePlan.business` 将 `exceptions=r.exceptions` 改为空数组 | `pytest -q tests/test_cross_doc_migration.py -k three_documents`，`assert [] == ['退款排除']` |

## 定向命令与结果

后端在 `backend/` 运行。为减少 WSL 共享盘等待，复验使用当前源码和样例的 Linux 临时副本、`uv sync --offline --frozen` 的隔离环境、`PYTHONPATH=src` 及临时 HOME 和 TMPDIR。以下命令中的 `pytest` 使用该环境的可执行文件。SQLite 和本地临时仓库只验证业务行为。测试中出现 Starlette TestClient 的依赖弃用警告。

| 命令 | 结果 |
| --- | --- |
| `pytest -q --tb=short -rs tests/test_{document_migration,document_batches,document_snapshots,snapshot_approval,evidence_sources,evidence_identity,evidence_ledger,semantic_pipeline,semantic_extract,semantic_reduce}.py` | 197 passed |
| `pytest -q --tb=short -rs tests/test_{synthesis_candidate,synthesis_preview,synthesis_router,synthesis_tasks,synthesis_draft,synthesis_checkpoints,synthesis_worker,synthesis_budget,synthesis_control,synthesis_recovery}.py` | 65 passed，1 skipped，缺隔离 PostgreSQL 工具 |
| `pytest -q --tb=short -rs tests/test_cross_doc_migration.py 'tests/test_migration_delivery.py::test_delivery[migration]' tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py` | 18 passed，AGENTS.md 5,599 字节 |
| `uv run ruff check .` | 通过 |
| `uv run ruff format --check .` | 469 个文件通过 |
| `uv run python -m semantica_agent.openapi_export` 和 `cd ../web && pnpm types:gen` | 已生成快照和类型 |
| `cd web && pnpm vitest run src/components/{MigrationReview,KnowledgeMigration,ZoneAMigrationFlow,DistillationReviewFlow,ReviewBatch}.test.tsx --minWorkers=1 --maxWorkers=4` | 5 files，48 passed。初次仅设置最大并发与默认最小并发冲突，补齐上下限后执行。 |
| `cd web && pnpm check:contract` | 通过 |
| `cd web && pnpm typecheck` | 通过 |
| `cd web && pnpm build` | 通过，有 chunk 大小警告 |
| 根目录 `git diff --check` | 通过 |

## 存量对照与 Not run

`pytest -q --tb=short tests/test_migration_delivery.py` 在 `git archive 174a7ef` 隔离副本实测六项均因旧 `ontology/air.yaml` 路径被拒。在工作区源码副本中复跑，主动迁移 `migration` 已通过。其余 `conversation`、`coldstart`、`correction`、`gaps`、`b_zone_alignment` 五项在旧基线准备处仍失败。它们不计入上述通过数。没有为这些通道添加旧格式兼容。这五项已在双审返工时登记到 `docs/code-standards.md`，归属 #131。早期临时副本缺少配置、样例或大小检查脚本的结果已在补齐文件后复验。

Not run 包括任务书禁止的全量后端和前端测试、Docker、集群操作，以及 `test_synthesis_worker.py` 的隔离 PostgreSQL 用例（未设置 `SEMANTICA_TEST_PG_BIN`）。没有真实数据库并发、模型效果或取数资格结论。未执行工作区提交或推送。
