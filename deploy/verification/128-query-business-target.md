# #128 · S17.9 业务目标与提交前重验

验证对象为 `s17/ossie-native-models` 上基于 `a9eea57` 的工作区改动。未提交、未推送。复用 `query_plans.selected_refs`、`validation`、`cli_request` 与执行快照，不改迁移。接口见 [S17.9 契约](../../docs/specs/contracts.md#s179-查询目的与本人确认)。

## S17-A1 · 审批、发布与查询

本地用原生本体、语义模型和独立映射，经测试库的 B 区导入、人工审校接口、临时 Git 存储和构建任务生成固定发布。新用例见 [业务目标测试](../../backend/tests/test_query_business_target.py)。个人提交计数挂在 Worker 所调用的 `submit_personal_query`，与 B 区元数据拉取分开。下表按每个操作的新增提交计数。

| 验收 | 输入与观察 | 个人提交 |
| --- | --- | ---: |
| L16-15 | 健康 GMV，逻辑 `SUM(pay_amount)` 对应 `SUM(paid_cny)`。取提交的 SQL 去掉测试库不支持的三段前缀，用 SQLite 对 19、21、NULL 求和，结果预览为 40 | 1 |
| L16-06、14、15 | 利润、利润率、利润率同比均显示待绑定。必要例外未落实时，重验拒绝。派生指标上游失效后，已排队任务失败 | 0 |
| L16-18 | GMV 冲突后重放旧确认、删除引用、提交原始支付汇总、重验和重试均未取数。CLI 已确认的跨数据集指标亦受上游 GMV 禁用约束 | 0 |
| L16-19 | 同名 GMV 先澄清，未选时没有可编辑计划，选后缺少必选过滤仍拒绝。仅搜表、仅搜指标、伪造工具入参均不产生可确认计划 | 0 |
| L16-21 | 先记录必要例外缺失，再撤销物理支付列，旧确认与排队任务仍被阻断。恢复流程由 S17.7 负责，本次未重跑完整恢复链路 | 0 |
| L16-18 | 另发 `独立物理核查 hive.air_dw.eligible_orders paid_cny`，超出列集合或以 GMV 为输出别名时拒绝。合法请求经本人确认后单独执行，结果无业务目标 | 拒绝 0，合法 1 |

## S17-A2 · 工作台

组件验证独立核查入口、业务指标名、拒绝原因、确认弹窗、旧执行、键盘退出、变更后重验、迟到响应与 CLI 确认。物理确认与结果标注「仅核对物理数据，未核验业务口径」。导出读取实际响应字节，验证 CSV 首行、XLSX 首行及 JSON 的 `notice`。物理 JSON 的数据位于 `rows`，业务导出格式保持原样。未进行真实浏览器浅深色和窄屏目测。

## S17-A3 · 会话与异步执行

Web 以本人消息为目的依据，CLI 仅接受工作台本人解决的业务澄清。CLI 物理声明界面留给 #129。检查通过不授予执行权限。编辑、切换方言及目的变化均需新确认。拒绝路径包括撤权、发布切换、凭据轮换、计划过期、审计失败、跨会话、映射变化、双重禁用与提交意图落库时失效。已有提交结果未知时禁止再次提交。旧计划缺少新绑定时不得直接确认。

### 初轮 Red 与 Break（返工前）

仓库外副本用基线归档和工作区改动生成。反向补丁来源为 `git diff a9eea57 -- backend/src`，保留新测试。各次独立设置临时 HOME、`PYTHONPATH=src` 和空 `PYTHONPYCACHEPREFIX`，先确认导入位置再运行相应节点。副本及缓存已清理。

| 破坏方式 | `tests/test_query_business_target.py` 实测失败 | 恢复 |
| --- | --- | --- |
| Red，撤回实现，保留裸表搜索测试 | `test_cli_table_search_does_not_authorize_physical_execution` 得到 `valid=True` 且包含 `plan_summary` | 通过 |
| Break，重验与提交范围比较同时忽略 `dependency_digest` | `test_dependency_digest_is_recomputed_before_owner_confirmation` 得到 `assert (200 == 409)` | 通过 |
| Break，仅撤回 `query/worker.py`，去掉提交意图落库后的复核 | `test_durable_intent_does_not_freeze_eligibility` 得到 `'succeeded' == 'failed'` | 通过 |
| Break，去掉物理投影别名限制 | `test_healthy_reference_pending_and_independent_physical_export` 的 `AS GMV` 未出现「取数已阻断」 | 通过，另覆盖嵌套别名 |

## 双审返工验证 · B1–B5 与 N1–N3

同一工作区，基线 `a9eea57`。本节仅记录返工任务书允许的命令。下文初轮记录保留历史结果，未计入本轮通过数。

| 问题 | 复验方法与结果 |
| --- | --- |
| B1、N1 | `test_revocation_between_durable_intent_and_dispatch` 在 `submitting` 提交后用事件暂停 Worker，另一事务分别提交业务禁用、用户停用和发布指针撤销，恢复后均为 `failed`，测试网关 `submit_personal_query` 调用数为 0。`test_inflight_disable_blocks_result` 进入 HTTP 客户端时用第二个 SQLite 写事务验证锁仍有效，网络替身中可写入禁用。提交返回时失效只调用提交一次，轮询在途失效调用一次提交、一次轮询，均无结果清单。提交前不足 5 秒及提交意图落库后租期不足均不进入提交未知状态。 |
| B2 | `test_casefolded_ambiguity_web_and_cli` 使用两个数据集的 `GMV`、`gmv` 及大小写不同的同义词。Web 保留原始标题，CLI `top_k=1` 仍给出两项候选，选择前零提交。 |
| B3 | `test_single_asset_topic_read.py` 10 项通过。`test_approved_meaning_survives_execution_refusal` 核对利润率精读的 `business_formula`、禁用 GMV 的公开定义、对话解释、引用和执行提示。额外返回的 SQL 被丢弃，无知识缺口、无计划、无个人提交。禁用定义不恢复物理表达式读取权。 |
| B4 | 正例使用真实消息生成接口和 `sql.validated` 事件。删除来源后 `evaluate` 不给摘要，重验返回 409。另覆盖重验进行中删除来源，保存前再次核对原事件。 |
| B5 | Web、MCP、CLI 列表、历史和 SSE 共用显式 `PlanSummary` 投影，`physical_scope` 也限制字段。测试向内部快照和旧事件加入 `internal-canary`，确认公开摘要不含该值、`manifest`、内部 SQL 或检查快照。 |
| N2、N3 | 两类确认保留个人查询工作区。独立核查提示分别在确认对话框和指定执行记录中断言。解析 UTF-8 BOM CSV、XLSX 工作表 XML 和 JSON，核对前两者首行提示、第二行 `amount`、第三行 `40`，以及 JSON 的完整 `notice` 和 `rows`。 |

### 返工 Red 与可复用回退补丁

修复前运行 `uv run --offline pytest -q --tb=short tests/test_single_asset_topic_read.py::test_public_concept_binding_segment_and_pending_explanation` 得到 `assert not decision.can_generate_sql and not decision.reason` 失败。`uv run --offline pytest -q --tb=short tests/test_query_worker.py -k 'inflight or short_lease'` 有 3 项失败，提交和轮询在途禁用仍返回 `succeeded`，未提交的短租约返回 `needs_reconcile`。修复后同一行为通过。

以下最小补丁可在仓库外的工作区副本用 `patch -p1` 复现 B3 的错误分类。保留新测试，用空 `PYTHONPYCACHEPREFIX` 和 `PYTHONPATH=src` 运行上述单节点。

```diff
--- a/backend/src/semantica_agent/modules/chat/choices.py
+++ b/backend/src/semantica_agent/modules/chat/choices.py
@@ -169,5 +169,5 @@
             return Decision(
                 selected_refs=[node["id"]],
-                execution_notice=f"“{node['payload']['display_name']}”待绑定，不能取数。",
+                reason=f"“{node['payload']['display_name']}”待绑定，不能取数。",
                 can_generate_sql=False,
             )
```

### 返工命令

后端使用独立临时 HOME 和 TMPDIR，在 `backend/` 运行。并行组使用不同临时目录。本轮合计 **72 项后端定向测试通过**。以下五条命令依次通过 13、10、29、18、7 项，最后一组含重复的 5 项计划测试，新增来源在重验期间丢失和落库前短租约两项。唯一警告为 Starlette TestClient 的 httpx 弃用提示。

```sh
uv run --offline pytest -q --tb=short tests/test_query_business_target.py
uv run --offline pytest -q --tb=short tests/test_single_asset_topic_read.py
uv run --offline pytest -q --tb=short tests/test_query_worker.py tests/test_query_execution.py
uv run --offline pytest -q --tb=short tests/test_cli_execution.py tests/test_query_plans.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py
uv run --offline pytest -q --tb=short tests/test_query_plans.py tests/test_query_worker.py::test_lease_budget_is_checked_before_marking_submitting
```

- `uv run semantica-openapi` 与 `web/` 下 `pnpm types:gen` 完成，显式生成摘要与物理范围类型。
- `uv run ruff check .` 通过。`uv run ruff format --check .` 通过，482 个文件。
- `web/` 下 `pnpm vitest run src/components/QueryCard.test.tsx src/components/ChatSessionsFlow.test.tsx` 通过 170 项。没有独立的 `CliPlans.test.tsx`，CLI 组件用例在 `QueryCard.test.tsx`。
- `pnpm check:contract`、`pnpm typecheck`、`pnpm build` 均通过。Vite 主 JS 1,049.58 kB，gzip 285.97 kB，有默认 500 kB 包体警告。
- 根目录 `git diff --check` 通过。本轮未跑全量套件或清单外测试。同步调整了 `test_native_scoped_metrics.py` 的来源夹具，该文件未在本轮运行。集群边界同下文 S17-A4。

## 初轮定向命令与结果（返工前）

后端在 `backend/` 下运行，使用独立的临时 HOME 和 TMPDIR。第一组 129 项通过，第二组 30 项通过。第二组启动后新增的同名歧义与必选过滤用例单独运行，1 项通过，合计 160 项。以上为初轮统计，返工后的用例数量已变化。唯一警告为 Starlette TestClient 的 httpx 弃用提示。

```sh
uv run --offline pytest --tb=short -q tests/test_query_execution.py tests/test_query_worker.py tests/test_query_results.py tests/test_query_plans.py tests/test_query_syntax.py tests/test_query_mapping.py::test_derived_metric_needs_exact_dependencies_and_null_semantics tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py
uv run --offline pytest --tb=short -q tests/test_query_business_target.py tests/test_cli_execution.py tests/test_chat_clarifications.py tests/test_cli_clarifications.py::test_warehouse_requires_the_selected_binding_and_invalidates_the_old_plan tests/test_mcp_validation_parity.py::test_native_binding_read_does_not_enable_sql tests/test_native_scoped_metrics.py::test_separate_selection_and_date_window tests/test_native_scoped_metrics.py::test_release_and_revocable_proof tests/test_native_scoped_metrics.py::test_multilevel_review_and_revalidation
uv run --offline pytest --tb=short -q tests/test_query_business_target.py::test_ambiguous_metric_cannot_execute_before_choice_or_without_filters
```

- `uv run ruff check .` 通过。
- `uv run ruff format --check .` 通过，481 个文件已格式化。
- `uv run semantica-openapi` 完成快照生成，与上方快照测试一致。
- `wc -c AGENTS.md` 在根目录得到 5,599 字节，低于 16,000 字节。大小守护两项通过。
- 存量基线中本票原有的 1 项派生指标和 8 项确认后变更用例均改用原生夹具并通过，已从存量表移除。定向范围无新增失败，未对其他票的存量项作结论。

前端在 `web/` 下运行。

- `pnpm types:gen` 完成类型生成。
- `pnpm vitest run src/components/QueryCard.test.tsx src/components/ChatSessionsFlow.test.tsx src/lib/queryPlan.test.ts src/lib/chatRun.test.ts` 通过 4 个文件共 214 项。
- `pnpm check:contract` 通过。
- `pnpm typecheck` 通过。
- `pnpm build` 通过。Vite 提示主 JS 压缩前 1,049.57 kB，gzip 285.97 kB，超出默认 500 kB 提示阈值。
- 根目录 `git diff --check` 通过。

## 变更文件清单

以下按目录列出工作区文件，后端模块目录均相对 `backend/src/semantica_agent/modules/`。

| 目录 | 文件 |
| --- | --- |
| `chat/` | `choices.py`、`clarifications.py`、`producer.py`、`journal.py` |
| `warehouse/` | `gateway.py` |
| `mcp/` | `clarifications.py`、`evidence.py`、`router.py`、`tools.json` |
| `query/` | `summary.py`、`targets.py`、`validation.py`、`plans.py`、`web.py`、`execution.py`、`cli_plans.py`、`cli_execution.py`、`worker.py`、`result_export.py` |
| `backend/tests/` | `native_query_helpers.py`、`test_query_business_target.py`、`test_native_scoped_metrics.py`、`test_query_mapping.py`、`test_query_plans.py`、`test_query_execution.py`、`test_query_worker.py`、`test_cli_execution.py`、`test_cli_clarifications.py`、`test_chat_clarifications.py` |
| `web/` | `contract/openapi.json`、`src/api/schema.generated.ts` |
| `web/src/components/` | `ChatPanel.tsx`、`ChatTranscript.tsx`、`CliPlans.tsx`、`QueryCard.tsx`、`QueryCard.test.tsx`、`QueryResultView.tsx`、`useMessageQuery.ts` |
| `web/src/lib/` | `queryPlan.ts`、`queryPlan.test.ts` |
| 文档 | `docs/specs/contracts.md`、`docs/code-standards.md`、`deploy/verification/128-query-business-target.md` |

## S17-A4 · Not run

未连接隔离集群、真实 PostgreSQL 非所有者角色、外部模型或数仓，未实测 RLS、真实并发、网络时序、规模、迁移及全站恢复。未提供本票的隔离集群与测试账号。SQLite、假网关、工作台组件和本地任务仅证明上述本地行为。按任务书未运行 Docker、后端或前端全量套件，未执行发布操作。
