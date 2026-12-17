# #127 · S17.8 单资产与专题精读验证

分支 `s17/ossie-native-models`，基线和工作区 HEAD 均为 `e0f743a`。以下记录对应未提交的工作区。所有示例均使用测试夹具，未记录令牌、外部模型配置、原始出处或真实业务数据。

## 实现与发布边界

- S07 在核对 Git 内容与文件摘要后，把摘要写入不可变发布清单。C 区检索使用公开字段、场景同义词及可见成员。专题用 `ref#章节` 排名，PostgreSQL 在通道截断前区分章节，同章长切块合并。MCP 保留稳定 `entity_ref` 并另发 `anchor`。隔离项仅有解释，四个定位值为空。
- S08 每次精读重新核对用户、项目、固定发布、登记路径、文件摘要与实时屏蔽。YAML 按允许字段生成单资产视图，`references` 只登记当前可读目标。专题按正文 1 起算，首尾均包含。当前来源策略按整篇撤回，任一段证据损坏会隐藏专题。正文来自已发布清单。
- 任务未指定限额，采用每轮 Web 或每个 CLI 会话 32768 个 Unicode 字符。按实际返回的 YAML 或 Markdown 文本计量，含引用列表。失败不追加授权或用量。Web 网关从当前相关命中沿已登记的指标和专题引用继续阅读，MCP 沿用轮次用量，关闭并重连也不能重置。复用已有 JSON 存储和乐观版本锁，无 Alembic 变更。
- 切换前需用本版构建发布并验证。旧清单缺少 `c_file_sha256` 时不能签发新的 C 区读取授权。已验证同格式 V1/V2 隔离，未验证跨格式在途会话。没有从草稿或原始 YAML 回退的通道。

## 正反例与证据

| 范围 | 实测 | 结果 |
| --- | --- | --- |
| S17-A1 · L16-15、23 | 通过现有审批、构建和项目 MCP 接口发布 200 条同文件指标。禁用其中一条，再读取独立 GMV。额外向已解析资产注入厂商扩展和受限证据，覆盖原生入口会拒绝的输入 | 返回单条公式，未出现旁项、受限出处或未知扩展。隔离目标的四项定位为空。猜测锚点、跨文件替换、YAML 行号、失效清单摘要均被拒绝。验证概念规则、角色、切片、依赖及待绑定解释 |
| S17-A2 · L16-24 | Web 轮次、SSE 历史、引用抽屉、纠错、检索调试和评测组件 | 章节独立定位。历史只展示对应发布。纠错使用稳定标识，撤回后拒绝原目标。评测章节计入所属专题，不计入其他章节，撤回后报告不再显示其路径 |
| S17-A3 · L16-04、05、22、24 | 关闭在线召回并冻结，更新 B 区批次，沿场景和指标读取同版专题。保留冻结前会话并分别打开 Web 和 CLI。替换快照读取入口为计数并立即抛错的守卫 | A 区快照调用 0 次。V1 `p1` 第 3 行与 V2 `p2` 第 5 行互不串版。未登记章节、跨项目、伪造路径及越界均失败。移除成员仅阻断本人，撤销 SA 返回 401，项目撤回后旧会话与新会话都不能读取。拒绝前后测试网关提交增量 0 |
| S17-A3 · 预算与撤回 | 使用小额度验证 YAML 与章节相加恰好用尽、全文超额、再次检索、同轮重连及网关首读 | 超额明确提示分段。重复搜索、重新连接未恢复额度。撤回后重新读取仍可见场景和独立指标，不再列出该专题 |
| S17-A4 · 本机可验证部分 | 私有 Unix socket 上的临时 PostgreSQL 18.7、pgvector、pg_trgm，迁移和运行角色分离，使用项目运行角色和构建角色、固定测试向量 | 6 项通过。含候选发布前不可见、旧版保留与回收、场景同义词与成员、同文件两章独立排名、精读、撤回先于通道截断、索引和成员失效。未据此推断集群性能 |

## 双审返工验证 · B1–B6 与 N2

本轮基于上述未提交工作区，沿用同一基线。下方“初次交付”各组数据仅用于追溯，未在返工期间重跑任务书外的项目。

| 问题 | 修复与本轮复验 |
| --- | --- |
| B1 | 通过消息 POST、真实 `PodSandbox.stream` 和 SSE 回放验证。仅在集群命令与执行边界使用本地替身，无手调 MCP。场景本身没有专题链接，测试回答必须同时收到 GMV 公式及经 GMV 引用的章节。把额度收紧至仅够场景与 GMV 后，章节停止并提示分段。网关按问题中点名的成员或场景概览选择目标，优先命中章节，否则读首章。每轮自动展开最多 8 个不同目标，逐次复核轮次授权与剩余字符，登记时在轮次锁下再核对并发消耗。沿引用补充的详情不改变检索原始排名和 SQL 选中集合。 |
| B2 | V1 在线、V2 冻结后损坏专题审批记录。V1 首次重验仍能读取独立 GMV，恢复审批字段后 V1 的专题仍被屏蔽，证明损坏已持久化。实时策略单独传递，签名清单原值保留。 |
| B3 | 冻结后在 `verified_payload` 安装调用即失败的守卫，核对旧会话详情、SSE、点赞、纠错、评测报告及 B 区变更后的回放，快照调用 0 次。评测撤回用例先按正式流程解冻，再改来源标记，避免在冻结期修改 A 区。 |
| B4 | GMV 引用 300 段专题，视图小于 2048 字符，只有一条专题定位，含首章与 `section_count=300`。登记前拒绝 `p300`，登记后第 601 行读取成功。`p301`、跨段行号及 YAML 行号均拒绝。 |
| B5 | 历史与实时共用 `runtime_impacts`。持久化结构化 `detail_refs`，返回前移除内部字段。将展示文案换成不含稳定标识的文字，再移除物理列，原指标与依赖它的场景详情均收紧。旧记录没有依赖清单时，存在受限项就保守隐藏无法证明独立的详情。 |
| B6 | 历史 `tool.result` 中只有专题级 `ref`，点赞完成并登记成功工单，引用保持原值，未附加猜测的章节。 |
| N2 | `docs/project-mcp.md`、公共契约和工具说明同步定位、紧凑专题引用与累计预算。移除上一轮已通过的 #127 维值测试基线。本轮未重复执行该测试。 |

### 本轮 Red 与 Break

- 修复前在 `backend/` 执行 `.venv/bin/python -m pytest -q tests/test_single_asset_topic_read.py tests/test_tickets.py -k 'web_scenario or three_hundred or first_damage or evaluation_projects or legacy_topic'`，5 failed。分别出现回答缺少引用详情、`READ_BUDGET_EXCEEDED`、无关 GMV 被拒、`evaluation reopened A`、历史点赞 HTTP 500。
- 在独立源码副本取消 `blocked.isdisjoint(dependencies)` 的交集判定，指定空缓存及副本 `PYTHONPATH`，执行 `python -m pytest -o pythonpath="$PYTHONPATH" tests/test_single_asset_topic_read.py::test_web_scenario_follows_metric_and_topic_then_rechecks_history`。1 failed，物理列变化后仍显示“按已审成交额计算”。副本已清理。

### 本轮定向命令

临时 HOME 和 TMPDIR，使用 `backend/` 已锁定虚拟环境。以下合并运行 36 passed，包含 OpenAPI 快照与 AGENTS 大小守护。

```bash
.venv/bin/python -m pytest -q --tb=short --show-capture=no \
  tests/test_single_asset_topic_read.py tests/test_withdrawal_disable_propagation.py \
  tests/test_chat_runs.py::test_persist_before_push_and_replay_only_new_frames \
  tests/test_chat_runs.py::test_release_changes_between_turns_keep_historical_citation \
  tests/test_chat_runs.py::test_revocation_after_search_rejects_late_frames \
  tests/test_chat_runs.py::test_cancel_blocks_late_output_and_cross_owner_replay \
  tests/test_tickets.py tests/test_eval_runs.py::test_freeze_history_and_exclusion \
  tests/test_eval_runs.py::test_failed_inference_retry_preserves_batch \
  tests/test_eval_runs.py::test_promoted_ticket_not_in_evaluation_and_two_pinned_releases \
  tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py
```

补充已有用量复核和关联证明回放断言后，以下两组分别为 20 passed 和 1 passed，均为上组用例的复验，不重复计数。关联证明过期和撤销后，原发布的合计指标引用从回放中移除。

```bash
.venv/bin/python -m pytest -q --tb=short --show-capture=no \
  tests/test_single_asset_topic_read.py \
  tests/test_withdrawal_disable_propagation.py::test_pure_knowledge_history_retains_issued_anchor \
  tests/test_withdrawal_disable_propagation.py::test_member_then_project_withdrawal \
  tests/test_tickets.py tests/test_chat_runs.py::test_persist_before_push_and_replay_only_new_frames \
  tests/test_eval_runs.py::test_freeze_history_and_exclusion \
  tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py
.venv/bin/python -m pytest -q --tb=short --show-capture=no \
  tests/test_withdrawal_disable_propagation.py::test_join_expiry_revocation_and_reviewed_replacement
```

`uv run ruff check .`、`uv run ruff format --check .` 和根目录 `git diff --check` 均通过。仅见 Starlette 测试客户端弃用警告。没有新增存量失败。返工未修改前端、REST Schema 或 MCP 入参，`references` 位于单资产 YAML 文本内，`detail_refs` 仅作内部持久化。本轮未跑前端、PG 单独套件、全量测试、Docker 或集群项，未执行提交和推送。

## 初次交付定向命令与结果

后端在 `backend/` 使用锁定虚拟环境及临时 HOME。以下第一组先跑 67 项，增加评测定位及 Web/CLI 绑定用例后又定向复验。各组有交集，按用例去重共 69 项，另有 6 项隔离 PostgreSQL。

```bash
.venv/bin/python -m pytest -q --tb=short --show-capture=no \
  tests/test_single_asset_topic_read.py tests/test_mcp_turn.py \
  tests/test_mcp_metadata.py::test_dimension_binding_is_dataset_specific_and_sa_revocation_invalidates_it \
  tests/test_project_mcp.py tests/test_retrieval.py tests/test_retrieval_withdrawal.py \
  tests/test_withdrawal_disable_propagation.py::test_member_then_project_withdrawal \
  tests/test_withdrawal_disable_propagation.py::test_damaged_evidence_suppresses_all_paragraphs \
  tests/test_chat_runs.py::test_persist_before_push_and_replay_only_new_frames \
  tests/test_chat_runs.py::test_release_changes_between_turns_keep_historical_citation \
  tests/test_chat_runs.py::test_revocation_after_search_rejects_late_frames \
  tests/test_chat_choices.py::test_only_active_visible_document_definitions_can_offer_two_to_five_scopes \
  tests/test_chat_clarifications.py::test_scoped_document_prompt_excludes_rejected_source_and_examples \
  tests/test_eval_scoring.py tests/test_eval_runs.py::test_freeze_history_and_exclusion \
  tests/test_eval_runs.py::test_promoted_ticket_not_in_evaluation_and_two_pinned_releases \
  tests/test_ticket_recall.py tests/test_tickets.py tests/test_feedback.py::test_correction_is_bound_to_owner_and_release \
  tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py
# 67 passed，随后新增的评测用例见下组
.venv/bin/python -m pytest -q tests/test_mcp_validation_parity.py::test_native_binding_read_does_not_enable_sql \
  tests/test_single_asset_topic_read.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py
# 11 passed，含全部 7 个本票主用例和 5599 字节的 AGENTS.md 守护
.venv/bin/python -m pytest -q tests/test_single_asset_topic_read.py::test_frozen_topic_and_old_session_never_open_a \
  tests/test_mcp_validation_parity.py::test_native_binding_read_does_not_enable_sql \
  tests/test_project_mcp.py::test_warehouse_projections_and_runtime_quarantine \
  tests/test_retrieval.py::test_quarantine_explains_without_execution_and_rerank_degrades
# 更新 B 区后复验，4 passed
# 设置 SEMANTICA_TEST_PG_BIN、匹配的 LD_LIBRARY_PATH 和独立 TMPDIR 后运行
.venv/bin/python -m pytest -q tests/test_pg_mcp.py::test_published_only_and_retained_through_delete \
  tests/test_pg_mcp.py::test_native_candidate_chapters_and_scenario_members tests/test_pg_retrieval.py tests/test_pg_withdrawal.py
# 6 passed
uv run semantica-openapi
uv run ruff check .
uv run ruff format --check .
```

OpenAPI 导出成功，Ruff 两项通过。后端有 Starlette 测试客户端弃用提示。第一次合并运行 PostgreSQL 时 `/tmp` 可用空间不足导致 WAL 写失败，已改用本机独立磁盘目录重跑，测试私有实例已停止。原生夹具补齐了数据集粒度和测试模型窗口。对照 `docs/code-standards.md`，本次选测无新增失败，#127 所列维值与 SA 撤权用例通过。

在 `web/` 执行以下命令，均通过。Vitest 首次只指定最大并发与默认最小值冲突，明确上下限后 3 文件 115 项通过。构建提示主 JS 包超过 500 kB，压缩后约 285 kB。

```bash
pnpm types:gen
pnpm vitest run src/components/{RetrievalFlow,ChatSessionsFlow,EvaluationFlow}.test.tsx --minWorkers=1 --maxWorkers=3
pnpm check:contract
pnpm typecheck
pnpm build
```

根目录 `git diff --check` 通过。`rg -n yaml_file backend/src web/src` 无命中。未执行工作区提交或推送。

## Red / Break

用工作区外的后端源码副本，测试保持当前用例。回退补丁可由 `git diff e0f743a -- backend/src` 生成，在副本根目录用 `git apply -R` 反向应用。每次设独立空 `PYTHONPYCACHEPREFIX`，同时设置 `PYTHONPATH` 和 `pytest -o pythonpath="$PYTHONPATH"` 指向副本的绝对 `backend/src`。只设环境变量会被项目的 pytest 配置覆盖，首次结果作废。副本与回退补丁已删除。

- Red 使用 `tests/test_single_asset_topic_read.py -k 'pinned_sections or registered_dependencies'`，2 failed。专题路径断言得到 `None`，成员精确搜索只命中 `metric:air__profit_rate`，未出现所属场景。另在接入 Web 详情前验证 `test_web_turn_reads_one_chapter_and_filters_replay`，实际只有专题标题与标识。恢复实现后均通过。
- Break 在副本的 `mcp/evidence.py` 分别改坏三个独立分支，用 `-k 'pinned_sections or two_hundred or web_turn'` 一次运行，3 failed。将章节边界放宽到整篇，越界请求的 `isError` 变为 `False`。把累计用量固定为零，同轮超额又返回了正文。用原始 `payload` 替换允许字段投影，200 指标用例捕获厂商和受限内容。工作区正常实现复验通过。

## Not run

- 按任务书禁止全量套件、Docker、工作区 commit 和 push。没有执行其他票的旧格式 SQL、迁移和导出套件。
- 未运行隔离 K8s、真实模型和外部只读数仓、真实 CLI 进程、浏览器双主题及窄屏人工验收、全站恢复、规模和延迟验收。本地使用项目 MCP HTTP、测试运行器、脱敏夹具和组件测试，集群结果待 S17-A4。
