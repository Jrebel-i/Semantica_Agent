# #126 · S17.7 来源撤回、禁用传播与逐项恢复

验证记录 @ `7dd3e8f33e5a25d1d636cdd4b38d33f2d4661496` 上的未提交工作区，分支 `s17/ossie-native-models`。本票复用 `knowledge_disables.reasons`，未修改数据库结构、授权、迁移或 MCP Schema。历史字符串原因保守解释为待复核。`source_job_id` 仍指向项目构建，逐条原因另保留触发依据。恢复依据写入发布清单，切换指针不删除负面记录。接口见 [S17.7 契约](../../docs/specs/contracts.md)。

## 双审返工验证

本轮仍以 `7dd3e8f` 上的未提交工作区为准。下文「首轮」的 PG、旧格式用例与破坏试验均为首轮实测，本轮严格限定于返工任务书白名单。未运行全量测试、Docker、数据库迁移、集群、真实模型或 DTB。未提交或推送。

| 审查项 | 修复及定向回归 |
| --- | --- |
| B1 | 按 `commit_sha` 遍历所读提交的全部已发布清单。同一提交换证 A → B 后撤回 A，`mapping-ledger` 不返回正文、payload 或专题引用，`entities/scenarios` 隐藏专题。后续提交改变正文后再次按旧 SHA 查询仍隐藏，按新发布号可读 B。无法由已发布清单核验的专题在上述按提交读取中隐藏。 |
| B2 | 损坏审批内容或替换测试库快照文件，分别通过固定检索和映射台账触发持久化。还原字节后再次请求，旧审批仍隐藏，构建页有 `evidence_damaged`。更换两段的审批依据并发布，仅新版本可读。 |
| B3、B6 | 使用原生双数据集和全量质量报告。推进报告校验时钟模拟自然过期，另将测试报告临时移走。实时门禁和构建页均阻断。撤销后经过一次中间发布，仅存在 `join_proof`，换新报告并审校发布后新版本恢复，旧版仍阻断。 |
| B4 | 同时移除 `paid_cny`、`cost_cny`，分两个发布重绑。第一批只产生第一列恢复依据，指标继续隔离。第二批保留旧依据，补齐第二列后恢复。 |
| B5 | V2 公式变化后确认分歧，V2 的 profit 和 total 受阻，V1 保持可用。反向验证 V2 发布修复不会复活原有缺陷的 V1。部分裁决发布继续保留本次未解的其他原因。 |
| B7 | 当前清单被改写后 `impacts_verified=false`。`AssetImpacts` 与 `BuildFlow` 都断言「当前发布清单摘要无法核验，影响状态未知」。 |
| B8 | 首轮 12 项按 #127、#128、#131、#132 归属逐项登记到 [存量失败基线](../../docs/code-standards.md#存量失败基线)。 |
| N1、N2 | 指标修复确认后另提交本体说明，再次确认与发布仍识别原指标文件提交。历史引用以发布中的项目类型为准，纯知识项目保留已签发锚点，数仓剔除撤回专题与来源。 |

返工前在 `backend/` 运行 `uv run --offline pytest -q tests/test_withdrawal_disable_propagation.py -k 'commit_reads or damaged or unverified or new_conflict or missing_columns'`，5 项未通过。历史台账仍返回原段落，恢复损坏字节后专题重新可见，健康 V1 得到 `False is True`，第一列恢复状态混有 `{False, True}`。摘要损坏用例最初缺少响应字段，单独记录为契约缺失，不计入行为断言 Red。复验使用本轮代码与同名测试。

返工命令在 `backend/` 执行，测试使用临时 HOME 和本地依赖。

```sh
uv run --offline pytest -q tests/test_withdrawal_disable_propagation.py
uv run --offline pytest -q tests/test_evidence_only_release.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py
uv run --offline pytest -q tests/test_cross_doc_migration.py
uv run ruff check .
uv run ruff format --check .
uv run --offline semantica-openapi
```

后端最终三组依次为 12 passed、20 passed、39 passed，合计 71 passed，无跳过。每组有同一条 FastAPI TestClient 依赖弃用提示。首次换证测试在初版发布后才增加替换来源，导致复用检查出现 `4 == 3`，已将两份来源都放在初版发布前。快照原文件为只读，损坏测试改为在测试目录临时替换文件并在 `finally` 中还原。两项均已复跑通过。

在 `web/` 运行 `pnpm types:gen`、`pnpm check:contract`、`pnpm vitest run src/components/AssetImpacts.test.tsx src/components/BuildFlow.test.tsx`、`pnpm typecheck` 和 `pnpm build`。两个文件 31 passed，契约检查、类型检查与生产构建均通过。首次类型检查发现构建页测试夹具未提供 `impacts_verified`，补齐后复验通过。Vite 仍提示部分分包大于 500 kB。后端 Ruff 通过，475 个文件格式一致。根目录 `git diff --check` 通过。

## 首轮取证边界

| 范围 | 本地正反例与实测边界 |
| --- | --- |
| S17-A1 · L16-06、21 | 原生模型审批和构建、已审修订确认、无提案的 S16 分歧、拒绝旧执行版本。`profit → rate → total` 与同文件 GMV 对照。B 列改名后在构建前就有物理与业务两因，严格候选失败仍阻断。重绑后只解除缺列，另一次批次注释改动不解除例外。复核并发布新公式后 V2 通过、V1 及回滚仍阻断。直接检查查询校验结果，未向外部数仓提交。依赖环与替代环用读视图故障输入核对有限终止和范围。 |
| S17-A2 | 构建页按资产展开，键盘 Enter 查看上游、触发和恢复依据，保留未解原因，刷新为空时清除旧项。组件测试与生产构建覆盖消费端。未做浏览器深浅色与窄屏走查。 |
| S17-A3 · L16-05、22 | 本地 HTTP 客户端、工作进程用例及固定读视图。撤销 SA 后原会话返回 401，移除成员后其目录请求返回 403，其他身份仍可读。专题改版新旧标题各自固定。项目撤回后再次读取无正文、分片和目录项，历史引用过滤保留 GMV，导出读视图和回滚仍隐藏。损坏审批摘要隐藏整篇两段。纯知识项目历史锚点保留原约定。历史引用以真实发布搭配构造的事件验证，另跑聊天回放。未验证未来的单资产 MCP 精读或原生整包下载。 |
| S17-A4 | 本机 PostgreSQL 18、pgvector、私有 Unix socket，无 TCP，迁移角色和非所有者运行角色分离。单连接交替读 B、A、B，同名指标和同文档事件只影响 A。另跑真实检索 RLS、缓存、撤权与发布边界。业务表通过项目限定验证，未声称业务表新增 RLS。集群验收未运行。 |

## 首轮定向命令

在临时 HOME 下运行，复用本地锁定依赖。PostgreSQL 用 `SEMANTICA_TEST_PG_BIN` 指向本地隔离工具目录，`LD_LIBRARY_PATH` 指向配套动态库，数据库由测试夹具创建并停止。以下命令在 `backend/` 中运行。

```sh
uv run --offline pytest -q tests/test_withdrawal_disable_propagation.py tests/test_cross_doc_migration.py::test_published_synonym_is_reviewed_when_basis_changes tests/test_postgres_projects.py::test_pg_runtime_causes_and_withdrawals_are_project_local tests/test_postgres_projects.py::test_real_rls_pooled_scope_cache_revocation_and_release_boundary tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py
uv run --offline pytest -q tests/test_build_rollback.py tests/test_native_scoped_metrics.py::test_release_and_revocable_proof tests/test_native_scoped_metrics.py::test_multilevel_review_and_revalidation tests/test_native_scenarios_pending.py::test_withdrawal_after_scene_rename tests/test_native_scenarios_pending.py::test_catalog_publication_and_local_edit tests/test_native_knowledge_topics.py::test_flow_only tests/test_evidence_only_release.py::test_paragraph tests/test_evidence_only_release.py::test_metric tests/test_retrieval_withdrawal.py tests/test_chat_runs.py::test_release_changes_between_turns_keep_historical_citation tests/test_project_mcp.py::test_negotiated_cli_tools_revocation_and_close tests/test_project_mcp.py::test_real_user_loses_access_while_context_is_open tests/test_zone_b_publication.py::test_only_verified_delivery_can_queue_a_candidate tests/test_native_adp.py::test_reviewed_second_snapshot
uv run ruff check .
uv run ruff format --check .
uv run --offline semantica-openapi
```

核心组 11 passed，含真实 PG 2 项、OpenAPI 快照和 AGENTS.md 大小守护。回滚、证据、查询门禁及权限回归组 21 passed。Ruff 检查与格式检查通过。OpenAPI 成功导出。

在 `web/` 中运行以下命令。

```sh
pnpm types:gen
pnpm vitest run src/components/AssetImpacts.test.tsx src/components/BuildFlow.test.tsx
pnpm check:contract
pnpm typecheck
pnpm build
```

生成成功，组件 2 个文件 29 passed。契约和类型检查通过，Vite 构建成功，有大分包提示。根目录 `git diff --check` 通过。

## 首轮 Red / Break

在仓库外以 `git archive 7dd3e8f` 创建副本，加入本次定向测试。用原虚拟环境的 Python、`PYTHONPATH=src` 和每轮独立空 `PYTHONPYCACHEPREFIX` 运行。Break 在另一份覆盖本票实现的副本中操作。复验时只需在各副本 `backend/` 下执行 `python -m pytest -q tests/test_withdrawal_disable_propagation.py::<用例名>`。

- Red 以基线 `builds/views.py` 回退读取行为，`test_member_then_project_withdrawal` 在 `assert view['evidence'][GMV]['sql_eligible']` 得到 `assert False`。恢复后通过。基线复现使用该用例最初的单发布版本，最终用例增加了跨发布和回滚断言。保留新签名的最小回退补丁如下，反向应用即移除独立 B 批次快速路径和专题编译失败时的隔离处理。

```diff
--- a/backend/src/semantica_agent/modules/builds/views.py
+++ b/backend/src/semantica_agent/modules/builds/views.py
@@ -275,10 +275,10 @@
                 merge(ref, cause(inputs, join, "join_proof", report, f"{join} · {reason}"))
-        if False:
+        if latest == inputs["b_version"] and comparable(session, inputs, inputs):
             return blocked
         try:
             candidate = compile_sources(
                 session, settings, session.get(Project, pid), allow_stale=True
             )
         except (AppError, ValueError, OSError, KeyError, TypeError):
-            raise
+            # A draft or stale topic must not prevent checking the live B snapshot.
             from .sources import _warehouse
```

- 最终用例在隔离副本反向应用上述行为补丁，同样在 GMV 资格断言得到 `assert False`。文档内补丁通过 `git apply --check -R`。所有 Red / Break 副本和独立缓存均已清理。
- Break 将 `impacts()` 的 `targets = _walk(edges, [root])` 改成 `targets = {root}`。`test_two_causes_and_derived_recovery` 只剩 profit，缺 rate、total，断言失败。
- Break 将 `source_failures()` 中的 `verify_review_evidence(rev)` 换成 `pass`。`test_damaged_evidence_suppresses_all_paragraphs` 仍在 topics 中看到 `knowledge:air__adp_flow`，断言失败。
- Break 在 `active_blocks()` 推导式增加 `if not any(i['recovery_basis'] for i in items)`。双因测试在仅修复物理项后得到 `assert not True`，证明能检测误解禁。未改坏的工作区三项均通过。

## 额外定向回归及基线差异

首轮在工作区和 `7dd3e8f` 独立副本分别运行以下用例，两边错误一致，不能算作通过。返工时已将 12 项补录到项目规范，构建 1 项归 #132，MCP 1 项归 #127，查询 9 项归 #128，再生成 1 项归 #131。

```sh
uv run --offline pytest -q tests/test_build_incremental.py::test_import_fences_before_dispatch_strict_blocks_then_isolated_release tests/test_mcp_metadata.py::test_dimension_binding_is_dataset_specific_and_sa_revocation_invalidates_it tests/test_query_execution.py::test_after_confirmation_changes_stop_before_gateway tests/test_query_mapping.py::test_derived_metric_needs_exact_dependencies_and_null_semantics
uv run --offline pytest -q tests/test_regeneration.py::test_scope_and_provenance_are_rechecked_before_revealing_a_preview
```

- 第一组 2 failed、9 setup errors。旧夹具准备 `ontology/air.yaml` 被原生路径校验拒绝，未进入业务断言。未添加旧格式兼容。改用本票原生发布、SQL 校验、SA 和严格失败路径作独立验证，不能替代全部旧查询确认场景。
- 第二组 1 setup error。夹具的 `proposal_id` 为空，拼接路径得到 `TypeError`，未进入再生成验证。
- 开发中另发现纯知识项目锚点读取受影响，修正数仓过滤范围后 `test_retrieval_withdrawal.py` 通过。前端首次原生折叠元素的键盘测试失败，改用带 `aria-expanded` 的按钮后通过。

## Not run 与残余风险

按任务书未跑任何全量套件、Docker 或集群操作。无真实 K8s、真实模型、DTB、跨主机缓存、规模性能或故障恢复实测。未作实际数仓提交次数的集群证明。S17.8、S17.9、S17.11 的精读、完整业务意图及导出制品仍需在相应票联调。审批表复核和物理批次比较增加了读取成本，未压测。未提交或推送工作区。
