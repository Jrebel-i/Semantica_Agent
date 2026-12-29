# 七类知识提案与演进工作台 · 实施交接

2026-12-29　适用于 Semantica_Agent 的后端、桌面 Web、外部 MCP 和联调验收。文中命令均从项目根目录执行。

> **给接手 Agent 的任务**　确认本地是否已有第一版实现，再按第 7 节验收场景找缺口、补实现、跑回归。优先验证迁移缺证据能找回、B 区变更后仍能解释知识、缺口先分诊、完整交互可追溯，以及审批到实际生效的全链路。交付时逐项列出通过、失败和未验证的内容及证据。

## 1. 从哪里开始

交接时主工作区为 `Semantica_Agent`，`feat/pure-index-build` 的 HEAD 为 `20efc9e`。**第一版已经写入工作区，含未跟踪文件。只检查 HEAD 会漏掉这批实现。** 本机另有 `feat/evolution-review` 分支，`79e5ab9` 是当时的代码快照，交接文档在此后补入。分支和提交号用于定位，其他机器可能没有这些本地对象。

在项目根目录检查当前状态。若下列文件缺失，先找已交付的工作区或分支。发现并行改动时按文件核对差异，保留现有工作。

```bash
git status --short --branch
git log -1 --oneline
git worktree list
ls backend/migrations/versions/0072_interaction_traces.py backend/migrations/versions/0073_fixed_review_policy.py
ls backend/src/semantica_agent/modules/distillation/{synthesis_review,interaction_traces,proposal_merge,scheduler}.py
ls web/src/components/{ReviewOverview,EvolutionInboxQueue,InteractionTraceViewer}.tsx
```

| 交接状态 | 范围 |
| --- | --- |
| 已有实现，可直接复验 | 统一待办、迁移裁决、审批策略、手工文件修改、对齐差异、交互记录、反馈分诊、MCP 工具和回执、定时采集入口、桌面工作台 |
| 需在当前分支确认 | 问答分支 Wave 2D 和 SQL 执行分支 Wave 2F 的合入状态。此前在隔离副本做过联合测试，主项目交接时尚未包含两者的全部修改 |
| 有实现，尚未部署验证 | 数据库升级、项目授权、调度器、真实测试模型、报表和 DTB 审计数据接入、前后端与 worker 联调 |
| 明确范围 | 允许清理过时的实现和可重建的开发数据，无旧界面或旧审批策略兼容要求。没有清空现有数据库。保留历史迁移链、审批证据和项目隔离。业务文档撤回或过期无需新增日常演进流程 |

业务规则见 [ADR 0006](adr/0006-knowledge-proposal-review.md)，接口归属见 [S11](specs/11-distillation.md) 和 [契约索引](specs/contracts.md)。B-C 对账遵循 [ADR 0004](adr/0004-declarative-bc-reconciliation.md)，涉及构建、在线检索和执行校验时按 [ADR 0005](adr/0005-pure-index-build-and-live-sql-schema.md) 更新后的规则执行。

## 2. 统一判断与写入边界

**管理员在同一处看到所有需要业务判断的事项。每次写入 C 区都要有经过批准的具体修订。** A 区原文、B 区已交付快照只读。演进工作台汇总待办，迁移、对齐、反馈等模块各自维护证据和操作。

```text
来源登记、查重、固定依据
  ├─ 读取或模型调用失败 → 任务记录中说明原因、恢复或重试
  ├─ 已有定义完全适用 → 记录复用依据，结束
  ├─ 依据不足或主张冲突 → 持久待办 → 补证重验后重新分流 / 有理由地保留现状
  └─ 已有明确变更方案 → 提案初稿
                           ↓
               校验文件、依赖、影响和证据
                           ↓
               冻结修订 → 人工审批或核验通过的首次迁移自动批准
                           ↓
               S06 原子提交 → S07 构建发布 → 核对生效版本与个人回执
```

- **待办身份**　尚无文件差异时，迁移用执行编号、对齐用目标指纹、反馈用反馈编号。工作台通过 `work_kind` 和 `work_id` 定位，可同时保留 `case_id`。成稿后关联 `proposal_id` 和修订号。关联前后可追踪来源，同一问题只计一次待办。没有候选文件时禁止制造空补丁来获得审批按钮。
- **自动批准**　默认只允许纯文档迁移首稿。每条必要依据都有独立核验和归并记录，规则指纹及原文引用一致，无冲突、歧义、依赖阻塞、人工补证、人工排除、跨来源合并、同路径待提交冲突、删除或废弃。无法核验时转人工。`distillation_require_manual_approval=true` 可强制全人工。治理页面只展示生效策略。
- **修订和发布**　审查绑定发布、C 基线、文件清单和证据摘要。修订变化后重新核对，单条和批量审批遵循同一规则。批准、已提交、已发布、复验通过分别记录。仅证据变化也保留审核和发布记录。提交失败、冲突、待核对时回到待办，核对 Git 已有提交后再恢复。构建失败继续使用上个生效版本。
- **来源合并**　先判断是否同一知识问题，再比对项目、对象、文件、基线、范围、有效期和实际差异。同文件的不同指标分开处理。互斥主张并列给管理员裁决。合并生成新修订，保留每个来源、原始证据和个人采纳结论，强制人工审批。当前自动合并只支持迁移与匹配的手工、缺口或纠错单文件初稿。已有人工改动、多文件或专题继续独立审校。扩大组合前要补上相同与相反意见两组测试。

## 3. 七种来源怎么处理

| 来源与内部通道 | 触发及模型职责 | 管理员动作与验收结果 |
| --- | --- | --- |
| 1. 业务文档迁移 `migration` | LLM 提取规则并独立核对原文、已有口径和依赖。按知识点分流 | 满足自动批准条件的先行。证据不足进入待补证，互斥定义进入待裁决。受阻依赖保留原因。关闭页面后仍能从历史和待办找回 |
| 2. 手动变更 `manual` | 从现有 C 区模型文件编辑，或新建文件。明确修改走代码校验，无需 LLM | 预览新旧内容和整树校验结果。指标废弃或删除列出替代项、依赖和下游影响。存在悬空引用时先修复，审批后统一提交 |
| 3. B-C 对齐 `b_zone_alignment` | 定时代码比较 `B_latest` 与已提交 `C_head`、线上 `C_live` 的实际引用。核对表列、映射、粒度和分区，不依赖模型猜测替代列 | 能形成修复稿则送审，无替代项也要展示受影响对象和缺失依据。线上和已提交版本的同一差异共享修复进度。可按指纹记录忽略理由，范围变化重新判断 |
| 4. 自主演化 `conversation` | 定期扫描获授权的完整交互，LLM 结合独立依据提炼可复用知识 | 展示完整问题、用户可见回答、按时间排序的每条 SQL 正文及状态。区分未生成和记录缺失。仅完整轮次进入该模式，人工审批新增或修订 |
| 5. 冷启动 `coldstart` | 只读接收授权报表或 DTB 审计历史 SQL。代码静态解析、脱敏、归并、统计频次，LLM 结合映射和独立依据起草 | 无映射时先核对模板与粒度。禁止执行导入 SQL，频次和执行成功都不能单独证明业务口径。纯知识项目关闭该入口 |
| 6. 用户纠错 `correction` | Web 关联本人消息和引用。本地 Agent 结合上下文，提交原问题、错误所在、用户确认的修正和适用范围 | 核对目标与已有口径，必要时调查补证。逐条记录采纳、部分采纳或驳回，实际发布后才能告知本人建议生效 |
| 7. 知识缺口 `gaps` | Agent 查证后只知道缺什么，登记为 `pending_triage`。此时不触发模型起草 | 管理员判断已有知识能否回答、是否重复。确有缺口时输入自然语言 `expert_hint`，再由 LLM 起草 C 区变更，预览后人工审批 |

**用户主动补充**沿用 `gaps / mcp_supplement`，界面单独显示来源。用户已经明确新定义时直接查重、保留主张并送人工审校，无需管理员重复输入。已有概念或指标要改定义时走纠错。仅提出缺什么才走普通缺口分诊。

### 迁移示例

原文说“GMV 扣除成功退款”，已发布 C 区说“按支付金额汇总”。如果原文缺少退款归属日期，先显示「待补证 · 未明确按支付日还是退款日归属」。若确认同一范围、同一生效期存在两条互斥规则，则显示「待裁决」并列出双方出处。当前线上口径继续可用。

管理员可以填写“零售订单退款回溯至原支付日”并选择补证重验。系统据此重新比对原文，仍缺依据就保留待办，形成修订后交人工审批。也可填写理由选择沿用现状，保留处理记录并关闭本次事项。模型超时、解析失败或预算耗尽应显示任务恢复入口，不能记为无冲突。

## 4. 管理员桌面工作台

入口为 `/p/{project_id}/distillation/all`。按 [S18](specs/18-workbench-ui.md) 和 [桌面设计指引](frontend-design.md) 维护样式，涉及界面重构时使用 `ui-ux-pro-max`。最小布局宽度取 1152 px，较窄窗口横向滚动。移除手机和平板专用分支，保留折叠侧栏、专注模式、深浅色、键盘操作和长内容滚动。

| 区域 | 行为与需要核对的结果 |
| --- | --- |
| 顶部阶段 | 待裁决 `conflict`、待补证 `evidence`、待审批 `approval`、待发布 `delivery`。点击阶段查看匹配事项。完整列表还可显示等待处理和已生效。待发布包含系统处理中的记录 |
| 左侧队列 | 默认进入统一待办，优先显示自己能处理的事项。支持按来源、阶段、关键词、优先级筛选。每行展示业务标题、状态、来源、优先级或下一步。多来源可重叠，来源数不能相加作为待办数 |
| 右侧详情 | 未选中时提供来源概览、手动修改模型和完整交互入口。选中后优先解释问题、现行定义、原始依据、缺失条件、影响和下一步。迁移补证与缺口分诊就地完成。B-C 差异跳到对应版本和目标。已有修订时展示文件差异、证据和逐条采纳结论 |
| 角标与恢复 | 侧栏和铃铛使用同一项目和权限范围的 `actionable_total`。`by_stage`、`by_source` 分别表达阶段和来源分布。统计请求失败显示重试，避免把未知数量显示成零。分页快照过期保留编辑，切项目丢弃旧响应。返回时恢复触发行焦点 |
| 发布异常 | 明示已批准、已提交待发布、已生效。`failed`、`needs_reconcile`、`conflict` 等提交异常提示有权限的维护者处理。业务审批不能替代失败恢复或发布 |

## 5. MCP 与完整交互

本地 Agent 可能读不到项目内的提示文件。服务端通过 `initialize.instructions`、`tools/list` 的工具描述及参数说明传递操作步骤。每次调用重新核对项目、当前用户、本人服务账号和检索上下文。参见 [MCP 接入与请求样例](project-mcp.md)、[工具定义](../backend/src/semantica_agent/modules/mcp/tools.json) 和 [授权决策](adr/0003-mcp-knowledge-contributions.md)。

| 本地 Agent 观察到的情况 | 调用方式 |
| --- | --- |
| 用户指出已有定义错误 | 同会话先 `search_knowledge`。`submit_knowledge_correction` 的 `target_entity_ref` 取实际命中的 `concept:` 或 `metric:` 标识。`question` 保留原问题，`reason` 对照回答与争议，`expected_definition` 只写用户确认的修正，`scope_context` 写范围，有效期明确时一并提供 |
| 用户给出完整的新知识 | 先查 C 区，再 `submit_knowledge_supplement`，写明名称、类别、定义、范围和理由。映射建议带候选 B 表。精确修改已有专题或 Mapping 可走手工提案，当前纠错工具没有任意文件写权限 |
| 仍缺关键定义 | 换词查证，排除检索错误、权限不足和单纯的表列失效。`report_knowledge_gap` 填 `user_question`、`missing_concepts`、`searched_scope`。获得 `gap_id` 后停止本轮取数，同轮不重复上报 |
| 用户查询进度 | `get_feedback_status` 按本人 `receipt_id` 查询，缺口编号按 `item_id` 传入。`topic_updated` 仅表示相关主题有变化。只有 `adopted_effective` 能表示本人的主张已采纳且生效 |
| 本地轮次结束 | 另行取得本轮同意后调用 `submit_completed_interaction`。传 `client_turn_id`、`version`、`question`、`answer`、`sql_attempts`、`completed_at`、`complete`、`consent`。同一 SA、轮次及版本重试返回原编号，正文变化递增版本 |

提交业务意见之前向用户展示脱敏内容并获得确认。纠错与主动补充需要项目 `allow_mcp_knowledge_contributions` 和本人 SA `allow_knowledge_contributions`。新登记后未执行的 SQL 计划要重新校验、确认。传统缺口沿用基础工具权限。外部交互回传独立要求项目和本人 SA 同时开启 `allow_interaction_upload`。在线会话维持 10 项工具，外部按授权最多 14 项。

**正文边界**　Web 将用户问题、完整可见回答和各次 SQL 关联到同一轮。外部未回传的回答保持缺失，不能由检索记录反推。未生成 SQL 传 `[]`，正文缺失传 `null` 并标记 `complete=false`。区分草稿、校验失败、已校验、已确认、已执行和执行失败。客户端自报状态与服务端 `verified_status` 分开。排除凭据、内部推理、附件和原始结果行。受控正文默认保留 30 天，过期停止读取与分析，后续采集或列表查询清理。读取正文核验项目和 `distill:manage` 并记审计。

## 6. 服务端接口与代码入口

下表路径相对 `/api/v1/distillation/{project_id}`。字段、失败信封和方法以 [OpenAPI](../web/contract/openapi.json) 为准。后端文件相对 [distillation 模块](../backend/src/semantica_agent/modules/distillation/)，前端文件相对 [components](../web/src/components/)。

| 工作 | 主要接口 | 首先核对 |
| --- | --- | --- |
| 队列和分诊 | `GET /inbox/summary`、`GET /inbox`、`GET /cases/{case_id}`、`POST /cases/{case_id}/action` | `evolution/inbox.py`、`evolution/review_work.py`、`evolution/clustering.py`、`ReviewOverview.tsx`、`EvolutionInboxQueue.tsx`、`WorkbenchShell.tsx` |
| 迁移裁决 | `POST /synthesis-runs/{synthesis_run_id}/review`。传 `decision`、`reason`、`expected_version`、`idempotency_key`。`keep` 保留现状，`supplement` 重验 | `synthesis_review.py`、`synthesis_control.py`、`semantic_pipeline.py`、`synthesis_draft.py`、`MigrationRun.tsx`。当前按阻塞原因前缀分类，增加原因时同步测试业务与技术分流 |
| 提案、合并与审批 | `POST /proposals`、`PATCH /items/{proposal_id}/draft`、`POST /items/{proposal_id}/decide`、`POST /batch-decision/preview`、`POST /batch-decision` | `usecases.py`、`evolution_policy.py`、`proposal_merge.py`、`DistillationReviewPanel.tsx`、`ReviewImpact.tsx`。Git 提交走 `POST /api/v1/knowledge/{project_id}/zone-c/commits` |
| 对齐与调度 | `GET /alignment`、`POST /alignment/scan`、`GET /governance/auto-alignment`、`GET /governance/policy` | `alignment.py`、`../builds/dispatch.py`、`AlignmentReview.tsx`。按 `alignment_id` 和 `reconcile_side` 定位 |
| 纠错、缺口、补充 | `GET /{channel}/items/{item_id}`、`POST /{channel}/items/{item_id}/retry`。普通缺口传非空 `expert_hint`，留空返回 `GAP_HINT_REQUIRED` | `feedback.py`、`feedback_router.py`、`feedback_worker.py`、`feedback_receipts.py`、`FeedbackPanel.tsx`、`ClaimGroupsBar.tsx` |
| 自主演化与冷启动 | `GET /traces`、`GET /traces/{trace_id}`、`POST /conversation/extract`、`POST /coldstart/scan`、`GET /{channel}/scans` | `interaction_traces.py`、`conversations.py`、`scans.py`、`sql_history.py`、`scheduler.py`、`InteractionTraceViewer.tsx`、`FeedbackScan.tsx` |

**在线读取与执行分开核验。** 迁移覆盖和发布确认后冻结 A 区。Web 和 MCP 的新旧会话，包括显式指定分区和历史锚点，在线只读获准的 B 区与已发布 C 区。工单、原文、Trace 和未发布稿只供授权后台调查。B 区漂移保留 C 区检索和解释。SQL 按本次实际依赖核对最新已交付表列，缺列时说明原因，保护无关查询。字段恢复后重新核对，不依赖人工解除历史禁用。

## 7. 接手顺序与完成条件

下面是接手时的复验任务。先按当前代码核实，已经满足的项目保留证据即可。前两项完成后，采集、客户端和工作台可分开验证。

| 顺序 | 要做的事 | 通过条件 |
| --- | --- | --- |
| 1. 基线和数据库 | 核对第 1 节工作区。使用隔离 PostgreSQL 和 pgvector 演练 [0072](../backend/migrations/versions/0072_interaction_traces.py) 和 [0073](../backend/migrations/versions/0073_fixed_review_policy.py)，核对[角色授权](../deploy/postgres/search-grants.sql) | 新库与已有开发库升级成功，旧项目级自动审批列已移除。跨项目、无访问范围、构建角色均读不到交互正文，撤权后继续访问失败 |
| 2. 问答和执行 | 检查 `chat/choices.py`、`chat/grounding.py`、`mcp/evidence.py`、`query/plans.py` 与 `query/live_schema.py`。核对 Wave 2D、2F 后再补缺口 | B 列改名后能解释 C，历史分享可读，受影响 SQL 在校验、确认和提交执行时均受保护。确认后换批不能静默执行。恢复列后可重验。冻结前开启的会话也无法回读已冻结 A 区 |
| 3. 迁移与写入 | 同批准备无冲突、缺证据、互斥口径、技术失败四项，关闭页面再返回。并发处理同一事项，修改同一文件后重试审批 | 只有满足条件的迁移首稿自动批准。两类业务待办均可找回，技术失败可重试。重复提交幂等，过期版本被拒。手工修订零模型调用。相同内容合并保留双方证据，反向主张不会被覆盖 |
| 4. 采集与调度 | 依[采集手册](../deploy/EVOLUTION-SCHEDULE.md)配置授权测试项目。先手动跑一次，再重跑重叠时间窗。依[对齐手册](../deploy/DTB-SCHEDULE.md)验证每分钟补排 | Web 显式传 `mode=interaction`，省略时接口仍走摘要。测试同轮两条 SQL、一条失败一条成功、无 SQL 及缺正文。授权报表与 DTB 审计导出分别去重，不执行历史 SQL。记录扫描号、跳过数和成稿结果。对齐开关、执行人、限额和重复调度均生效 |
| 5. 本地 Agent | 仅依赖 MCP 返回的说明，分别完成纠错、缺口、补充、回传和查询。用两名用户提交不同主张 | 缺口不提前调用模型，空说明无法起草。主动补充无需重复录入。关闭回传授权仍可正常反馈。相同交互重试可去重。个人采纳结论独立，跨人和跨项目查询被拒 |
| 6. 桌面与恢复 | 在 1152 × 720 和 1366 × 800 的浅深色窗口操作，测试切项目、失权、返回队列、超时、发布失败与重试 | 队列、侧栏与铃铛对同一处理范围计数一致。尚未生成文件补丁的对齐或迁移事项可打开。刷新报错保留请求号和草稿。Git 提交后中断再恢复只有一笔有效提交。实际发布后，Web、MCP 和个人回执与生效版本一致 |

### 定向回归

在项目根目录使用 Bash。真实 PostgreSQL 用例需准备隔离实例所需的 PostgreSQL 工具和扩展，按项目测试环境设置 `SEMANTICA_TEST_PG_BIN`。记录跳过和未执行的场景。

```bash
python3 scripts/check_agents_size.py
(
  cd backend || exit 1
  uv run pytest -q tests/test_{synthesis_review,cross_doc_migration,distillation_auto_approval,review_inbox_sources,alignment,zone_a_policy,zone_c_git_commit}.py
)
(
  cd backend || exit 1
  uv run pytest -q tests/test_{interaction_traces,interaction_traces_pg,evolution_schedule,mcp_knowledge_contributions,feedback_receipts_and_claims,chat_clarifications,query_plans}.py
)
(
  cd web || exit 1
  pnpm vitest run --testTimeout=30000 src/components/{ReviewOverview,EvolutionInboxQueue,MigrationRun,AlignmentReview,FeedbackPanel,FeedbackScan,InteractionTraceViewer,ReviewBatch,GovernanceFunnelFlow,WorkbenchShell}.test.tsx &&
  pnpm check:contract && pnpm build
)
```

### 交接时的验证边界

- 此前已做离线模型、隔离 PostgreSQL、组件和桌面浏览器验证。Wave 2D 与 2F 的隔离合成版本通过 73 项测试。主工作区当时的 `test_chat_clarifications.py` 仍有一条旧断言要求 B 变化后历史分享失效。合入时同时验证历史可读和新 SQL 限制，不要只修改 HTTP 状态码断言。
- 前端全量测试中，`PersonalSettingsFlow` 的个人技能、`ProjectsFlow` 的并发归档和 `DingTalkAuthFlow` 的重新准入第 2、3 页共四项失败，在未改动的 `20efc9e` 上可复现。单列这些结果，另外核查新增失败。
- 交互和冷启动定时任务需要显式配置。现有冷启动入口读取已授权的脱敏 JSON 导出，未接生产 DTB 审计直连。真实模型与数据源只在获准测试环境验证，不能用生产个人 Key、平台 Key 或 DTB 拉取 Key 代替审计授权。
- 交付报告按来源列出测试项目、操作、预期、实测及未验证原因。涉及写入时串起来源编号、待办或提案号、修订号、Git 提交、发布号与个人回执。报告排除交互原文、真实敏感 SQL、用户凭据和查询结果。
