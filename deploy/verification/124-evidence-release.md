# #124 同一提交的证据修订与构建恢复

验证对象为 `s17/ossie-native-models` 的未提交工作区，基线 `50e1adf5228484d43764a30feb6a088aa4f495ec`。沿用不可变修订、裁决、提案的 `build_job_id` 和发布清单，不加表、不改迁移。部署时需要应用 `deploy/postgres/search-grants.sql` 新增的构建角色列级读取权限。无新增 MCP 工具。

## 双审返工验证 · B1 至 B6

本轮以返工前的未提交工作区为比较对象。下方“初次交付”保留前一轮历史，涉及白名单以外的测试均未在本轮重跑。

| 问题 | 修复和验证 |
| --- | --- |
| B1 | 既有文件按路径记录 `evidence_parents`，纳入获批摘要。正文和结构化更新分别走创建、PATCH、批准、Git 前核验。并发换证后旧稿批准与已审批稿写入均返回 409，输入仍可回读，临时仓库保持一次提交，后续发布依据 B。 |
| B2、N2、N3 | 目录的 `evidence_base_sha256` 绑定当前发布、Git 与最新纯证据审批集合。固定清单保持原版。用工作台请求在前一任务切换前提交下一修订，旧基准被拒绝，刷新后可送审，旧任务无法切换指针。组件用生成类型校验应答必填字段，验证历史和只读状态无换证入口，409 后刷新基准、保留来源、人工重试。 |
| B3 | 对两种创建请求及两种 PATCH 输入，在校验后、锁前撤掉真实测试角色的 `knowledge:assets`，均返回 403。另在锁前注入同文件的新审批，创建和 PATCH 都返回 409，原修订号保持不变。 |
| B4 | 文档治理使用当前发布 `evidence_coverage` 的提案与修订号判断在途状态。未覆盖时 `pending_reviews=1` 并拒绝冻结，覆盖后计数归零，冻结请求可提交。 |
| B5 | 同专题两段和同 YAML 不同资产分别验证重复提交返回实际拥有审批的提案。跨审批重复送审返回 409 `EVIDENCE_MULTIPLE_OWNERS`。 |
| B6 | 逐列核对部署 SQL 与 `test_postgres_projects.py`，裁决表 9 列、修订表 6 列。守护新增构建角色直接执行 `approvals()`，以及整表读、无授权 UPDATE 必须得到 SQLSTATE `42501` 的断言。仅静态核对及 Ruff，本轮白名单不含该 PostgreSQL 测试文件。 |

### 返工 Red 记录

在隔离副本保留返工前实现，使用临时 HOME、独立 Python 缓存和 `PYTHONPATH=src` 运行 `python -m pytest tests/test_evidence_only_release.py -k 'workbench or preserve_new or duplicate_owned or pending_reviews or revoke_after' -q --tb=short --show-capture=no`。旧实现中二次换证得到 `EVIDENCE_BASE_CHANGED`，正文旧稿获批得到 200，段落重复提交返回另一提案，已发布后治理计数仍为 1，撤权后仍可创建。结构化夹具初次误读 `yaml_content`，修正为 `structured_doc` 后单独重跑 `-k preserve_new`，Markdown 与 YAML 均实测 `200 == 409` 断言失败。夹具错误未计入 Red 证据。

### 返工定向命令

- `cd backend && .venv/bin/python -m pytest tests/test_evidence_only_release.py tests/test_native_knowledge_topics.py tests/test_zone_a_policy.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py -q --tb=short --show-capture=no` 最终 56 passed，136.93 秒。含 16 个换证发布节点。仅有 Starlette 测试客户端弃用提示。中途专题用例比对整个目录时发现 Git 前移后可写基准已失效，已分别核对其变空与其余六个固定字段不变。返工测试副本与临时缓存已清理。

- `cd backend && uv run ruff check .` 通过。
- `cd backend && uv run ruff format --check .` 通过，467 个文件符合格式。
- `cd backend && uv run python -m semantica_agent.openapi_export` 和 `cd web && pnpm types:gen` 已同步。
- `cd web && pnpm vitest run src/components/{EvidenceRelease,ZoneCSemanticsFlow}.test.tsx` 通过 2 文件 14 项。
- `cd web && pnpm check:contract` 通过。
- `cd web && pnpm typecheck` 通过。
- `cd web && pnpm build` 通过。主 JS 1,041.75 kB，gzip 283.67 kB，Vite 报大包提示。
- 根目录 `git diff --check` 通过。

本轮未运行全量测试、真实 PostgreSQL、容器、集群或白名单之外的测试。`test_native_adp.py` 中同类固定发布断言同步为 Git 前移时仅可写基准变空，未运行该文件。文档治理使用仓库中实际存在的 `test_zone_a_policy.py`。原有发布的 `evidence_sha256` 与审批基准不能混用。

## 初次交付 · 范围与证据

| 边界 | 本地实测 | 限制 |
| --- | --- | --- |
| S17-A1 | FastAPI、隔离 SQLite 和临时 Git 仓库验证 GMV 与专题。换证前后 Git 提交相同，专题仓库只有一次提交。两个发布回读原定义、不同获批修订与来源摘要。核验反向引用、无关资产审批不变、前言插入后原段落移到 p2 仍保留换证审批。 | L16-07、16、17 范围。历史目录按发布号读取，导出仍绑定当前版本。 |
| S17-A2 | 组件交互核对双版本审批与清单、替换来源、409 保留输入、专题披露、审批与发布分开展示。切项目迟到响应沿用组件回归。 | 组件使用本地 HTTP 应答。未进行真实浏览器、窄屏与深浅色视觉验收。 |
| S17-A3 | 事务末端注入失败，审批与事件一并回滚。文件修订在 Git 完成前没有构建事件。篡改项目、提案、修订、Git 基准或任一摘要均不派发。切换前批准下一修订、重复派发、写指针后事务提交前中断、提交后回执丢失，最终仅两份已发布记录（初始版与最新修订）。分别撤销三项权限，保留原指针及待处理事件，恢复后发布。读权限和来源撤回立即约束新旧发布。 | 通过本地任务入口和确定性故障注入验证，未模拟分布式租约与数据库并发。复用数来自本地索引夹具。 |
| S17-A4 | Not run | 需隔离 K8s、PostgreSQL 非所有者角色、RLS 与 pgvector、真实队列、授权模型、只读数仓、Web 与 CLI 会话、规模与恢复演练。 |

## Red 与 Break

- Red 在 `git archive 50e1adf` 的隔离副本保留新增测试，`PYTHONPATH=src` 指向副本，`HOME` 与 `PYTHONPYCACHEPREFIX` 使用临时目录。用工作区虚拟环境的 Python 执行 `-m pytest tests/test_evidence_only_release.py::test_metric tests/test_evidence_only_release.py::test_paragraph -q --tb=short`。两项均失败，GMV 得到 `queued`，预期 `evidence_only`，段落换证返回 `TOPIC_NO_CHANGE`。恢复候选实现后两项通过。
- Break 在另一份临时副本注入下列三处变异，使用新缓存执行 `-m pytest tests/test_evidence_only_release.py -k 'race or distill or knowledge or metric' -q --tb=short`。4 failed，3 deselected。正常实现相应用例通过。

| 注入点 | 实测失败 |
| --- | --- |
| `complete_covered` 恢复 `event.created_at <= submitted.created_at` 即确认 | `test_race_crash_and_replay` 得到 `succeeded`，预期 `pending_dispatch` |
| `check_approvals` 只复查 `builds:manage` | `test_revoke_at_switch` 的 `knowledge:assets`、`distill:manage` 两例得到 `succeeded`，预期 `failed` |
| `_progress` 将复用计数清零 | `test_metric` 报 `assert 16 == 0`，16 个未变分片应全部复用 |

复验回退时可在副本中只还原 `backend/src/semantica_agent/modules` 到基线，保留测试和依赖。Red 与 Break 均未改动工作区实现。临时副本、独立缓存与测试数据库已清理。测试输入只使用项目内样例、临时文档和隔离数据库。

## 定向检查

后端在 `backend/` 使用项目虚拟环境。以下 pytest 命令均只列明本票关联节点。临时副本使用同一解释器、独立 HOME、空缓存和 `PYTHONPATH=src`。

- `TZ=America/Los_Angeles python -m pytest tests/test_evidence_only_release.py tests/test_native_knowledge_topics.py tests/test_native_scenarios_pending.py tests/test_build_incremental.py::test_authenticated_delivery_events_coalesce_behind_active_job tests/test_build_incremental.py::test_incremental_add_retains_old_chunks_and_reuses_same_full_result tests/test_builds.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py -q` 通过 67 项。`AGENTS.md` 为 5,599 字节，上限 16,000。
- 最终 UTC 副本执行 `python -m pytest tests/test_evidence_only_release.py tests/test_native_knowledge_topics.py tests/test_native_scenarios_pending.py tests/test_native_adp.py tests/test_build_incremental.py tests/test_build_sources.py tests/test_builds.py tests/test_build_reuse.py tests/test_build_diff.py tests/test_build_rollback.py tests/test_distillation_review.py tests/test_review_batch.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py -q --tb=short --show-capture=no`。213 项中 197 passed、10 failed、6 errors，耗时 214.43 秒。新增 7 项均通过，包含按公开字段重算完整清单摘要。失败和错误节点排序后与下方基线逐项比对无差异。首次副本运行遇到 `/tmp` 空间不足，已切换到 `/var/tmp` 独立测试目录重跑，结果仅计完整一轮。副本中的改动文件与工作区逐一比对一致。
- `uv run ruff check .` 通过。
- `uv run ruff format --check .` 通过，467 个文件符合格式。
- `uv run python -m semantica_agent.openapi_export` 和 `web/` 下 `pnpm types:gen` 已同步快照及类型。
- `pnpm vitest run src/components/{EvidenceRelease,DistillationReviewFlow,ZoneCSemanticsFlow,ScenarioCatalog}.test.tsx` 通过 4 文件 39 项。
- `pnpm check:contract` 通过。
- `pnpm typecheck` 通过。
- `pnpm build` 通过。Vite 提示主 JS 超过 500 kB，压缩前 1,040.73 kB，gzip 283.40 kB。
- 根目录 `git diff --check` 通过。

## 存量对照

`docs/code-standards.md` 存量表为空。额外从任务指定的同分支基线 `50e1adf` 提取源文件与夹具，执行 `python -m pytest tests/test_build_incremental.py tests/test_build_sources.py tests/test_build_diff.py tests/test_build_rollback.py tests/test_distillation_review.py tests/test_review_batch.py -q --tb=short`。基线 19 passed、10 failed、6 errors。按节点与错误类型对照，以下项目仍未通过。

| 文件 | 失败节点与原因 |
| --- | --- |
| `test_build_incremental.py` | `test_import_fences_before_dispatch_strict_blocks_then_isolated_release`、`test_approved_commit_dispatches_only_after_git` 使用已停用的 `ontology/air.yaml` |
| `test_build_sources.py` | `test_physical_proofs_are_bound_to_delivery_and_unverified_join_is_absent` 期望 `relationships`，实际 `relationships[0].from` |
| `test_build_diff.py` | `test_rename_quarantines_three_metrics_without_disabling_unrelated_sales`、`test_partition_and_grain_recheck_bindings_and_derived_metrics`、`test_widening_needs_unchanged_nullability_and_compatible_mapping`、`test_upstream_change_traverses_retired_lineage_without_sql_in_report`、`test_new_mentions_use_term_and_scope_and_withdrawal_retires_reviewed_links`、`test_only_committed_remap_against_exact_snapshot_can_repair_a_removed_column`、`test_unresolved_downstream_cannot_exclude_changed_source` 使用旧路径 |
| `test_review_batch.py` | 全部六个节点在 `manual_revision` 夹具使用旧路径时出错，涉及批量裁决、重置、部分失败、并发、旧任务和摘要损坏 |

本票未放宽路径校验，也未引入旧格式兼容。未被候选完整覆盖的旧事件保留待处理记录。发布目录中的摘要对应完整获批清单，撤回或隔离后只能读取仍可见的子集。旧版缺少清单时需重新构建。

## Not run

任务书禁止全量套件和 Docker，均未执行。未执行提交、推送或集群操作。没有真实 PostgreSQL、队列、模型或数仓的结论。S17-A4 与浏览器视觉矩阵仍待相应环境验证。
