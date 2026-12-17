# #122 · S17.3 本体场景与待绑定指标

验证记录 @ `96d8094`（基线 `96d8094`，分支 `s17/ossie-native-models`，含本票未提交工作树）。未执行仓库提交或推送。

## 第 1 轮双审返工 · 基线 `96d8094`

本轮在原有未提交工作树上修复 6 项阻断与 3 项非阻断反馈。下列结果仅对应本轮清单，后文保留初次开发记录。

| 项目 | 实现与回归证据 |
| --- | --- |
| B1 | PATCH 在重新生成候选前逐文件比对原本体基准。绑定后另一修订修改同文件，提交旧正文和只改说明均返回 409，原修订号不变。 |
| B2 | 保留无目标的文件级来源，以及按目标登记的证据和冲突双方。用测试 A 区文档分别经 `evidence_refs`、冲突一侧登记，场景改名后撤回文档，未变概念仍可追溯，相关绑定被隔离，改名场景不继承旧锚点。 |
| B3 | 在绑定待审、已批准未提交两个阶段重复抽取均返回原提案及原修订，口径不同返回 409。已绑定或批准的冻结内容不因重跑改写。 |
| B4 | 分批删除并发布后再新增同标识，单文件校验、草稿、批量预览和 S11 都拒绝丢失业务依赖。历史定义重新进入转正核验，缺失物理列时审批失败。 |
| B5 | 在差异分析注入转正项禁用，在分批转正的最终隔离后注入节点缺失。两种情况均返回 409 `BUILD_INPUT_INVALID`，当前发布指针不变。 |
| B6 | 使用超过 32 字符的业务范围完成审校、临时项目提交和实体重建。断言 `sub_type` 固定为 `pending_binding` 且长度不超过 32，结构化内容保留完整 `scope`。 |
| N1–N3 | 切换本体前解析当前 YAML，无效输入保留原文和选择，有效输入迁移目标场景。按场景、待绑定项、概念核对交付提示。为 `entries`、`withEntries` 分别覆盖缺省扩展、独立数组、仅待绑定项、多场景共存和源对象不变。 |

| 目录 | 本轮指定命令 | 结果 |
| --- | --- | --- |
| backend | `uv run pytest tests/test_native_scenarios_pending.py -x -q --tb=short` | 20 passed，43.92 s，1 条 Starlette 测试客户端弃用提示 |
| backend | `uv run ruff check .` | 通过 |
| backend | `uv run ruff format --check .` | 461 个文件已格式化 |
| web | `pnpm vitest run src/components/ScenarioCatalog.test.tsx src/components/ScenarioValidation.test.tsx` | 2 个文件，26 passed，36.24 s |
| web | `pnpm typecheck` | 通过，退出码 0 |
| 仓库根 | `git diff --check` | 通过 |

本轮没有修改 OpenAPI，按清单未重复运行契约检查、构建或其他套件。真实使用限于本地隔离 FastAPI、SQLite、临时项目 Git、测试网关和组件模拟请求。数据库长度通过实体结果断言，未在真实 PostgreSQL 上复验。并发用例使用同文件交错提交。故障注入随用例恢复，未额外运行回退补丁。指定范围无新增失败。

## 初次开发运行记录

| 目录 | 命令 | 结果 |
| --- | --- | --- |
| 仓库根 | `python3 scripts/test_changes.py --plan` | 开发前工作树无改动，按任务书指定用例执行 |
| backend | `uv run python -m semantica_agent.openapi_export` | 已导出 `web/contract/openapi.json` |
| web | `pnpm types:gen` | 已生成 `src/api/schema.generated.ts` |
| backend | `uv run pytest tests/test_native_scenarios_pending.py tests/test_native_adp.py tests/test_native_scoped_metrics.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py -x -q --tb=short` | 148 passed，112.76 s，含 AGENTS 大小守护（5,599 字节）。Starlette 测试客户端提示 httpx 弃用 |
| backend | `uv run ruff check .` | 通过 |
| backend | `uv run ruff format --check .` | 460 个文件已格式化 |
| web | `pnpm vitest run src/components/ScenarioCatalog.test.tsx src/components/ScenarioValidation.test.tsx src/components/ZoneCSemanticsFlow.test.tsx` | 3 个文件，21 passed |
| web | `pnpm check:contract` | 通过 |
| web | `pnpm typecheck` | 通过 |
| web | `pnpm build` | 通过，1,697 个模块。JS 主包 1,028.01 kB，gzip 279.33 kB，Vite 提示超过 500 kB |
| 仓库根 | `git diff --check` | 通过 |

## 真实使用和边界

- S17-A1 / A3 使用本地 FastAPI、隔离 SQLite、临时项目 Git 仓库、DTB 测试网关、B1 快照解析及实际审校、构建与固定发布读取代码。仅测试项目产生业务提交。S09 使用同版 Mapping 准入检查，未向外部数仓发起取数。
- L16-03、07 覆盖本体新增场景、删除唯一场景、改名、拒绝夹带概念或其他场景及待绑定项变更、S11 再编辑复验。两份草稿从同一基准获批，首份成功后另一份提交返回 409 和最新基准。比较新旧发布，未变概念、同文件其他场景的审批与 GMV 执行证据相同。
- L16-08 覆盖无文件提案、重复证据幂等、追加证据合并修订、口径冲突、占用拟用标识、无本体拒绝绑定、未发布提案不可引用及绑定真实本体后按原标识送审。
- L16-09、14、15 覆盖跨域引用、成员反查、分组和概览、真实悬空、错类型、依赖环、物理 SQL、重复定义、正式派生依赖待绑定项、缺少 B1 证明或未审批转正。利润转正后利润率和同比仍待绑定，场景定义不变，旧发布仍拒绝该指标取数。
- S17-A2 组件测试通过本地模拟 HTTP 验证键盘编辑、差异预览、409 后保留输入、切换项目、待归属本体选择和送审、待绑定提示与独立浏览 GMV。OpenAPI 已同步，MCP 工具结构未变。
- 存量基线 `docs/code-standards.md` 为空，指定范围无新增失败。首轮回归发现普通本体审批误加编辑权限，已修正并复跑 `test_manual_review_permissions`。类型检查发现绑定请求缺少 `summary_note`，已与服务端字段同步。

## Red / Break check

使用 `mktemp -d` 创建 `/tmp/s173-check.SfaCNbWU`，通过 `git archive 96d8094 backend/src` 解出基线，另复制候选 `backend/src`。保留当前测试，分别令 `PYTHONPATH` 指向上述源目录，设置各自空的 `PYTHONPYCACHEPREFIX`。首次未覆盖 pytest 的 `pythonpath = ["src"]`，实际导入工作树，该轮作废。以下均在 backend 用 `.venv/bin/python -m pytest -o pythonpath=` 覆盖后复验。副本及缓存已删除。

- Red 使用基线运行 `tests/test_native_scenarios_pending.py::test_native_members_and_reverse_refs -q --tb=short`，1 failed，`annotations.semantica.pending_metrics` 返回 `Extra inputs are not permitted`。开发前直接在基线上也得到相同断言失败。
- Break 在候选副本同时移除以下两个独立保护，运行 `tests/test_native_scenarios_pending.py::test_closed_members tests/test_native_scenarios_pending.py::test_catalog_publication_and_local_edit -q --tb=short`，2 failed，9 passed。概览越界返回空错误列表 `assert []`，夹带概念修改错误创建草稿 `assert 201 == 422`。正常工作树上述测试全部通过。

```diff
--- a/backend/src/semantica_agent/modules/semantics/native.py
+++ b/backend/src/semantica_agent/modules/semantics/native.py
@@ -554 +554 @@
-            for key, allowed in [("concept_refs", refs), ("overview_metrics", members)]:
+            for key, allowed in [("concept_refs", refs), ("overview_metrics", refs)]:
--- a/backend/src/semantica_agent/modules/semantics/scenario_drafts.py
+++ b/backend/src/semantica_agent/modules/semantics/scenario_drafts.py
@@ -311 +311 @@
-    if expected != after:
+    if False:
```

## Not run

按任务书未运行无关全量套件。未做实机浏览器浅深色和窄屏检查、完整 MCP / CLI 历史会话、真实外部取数、S17-A4 隔离 K8s、PostgreSQL 非所有者角色、数据库并发压力、真实模型或规模验收。409 用例模拟同基准先后提交。当前环境无并行子代理工具，已按规范和工单验收项自查，独立双审留给后续流程。
