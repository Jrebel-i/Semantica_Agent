# 从工作台原型到前后端实现

**前端开发请看[S18 定稿原型](../init/Semantica-S18-Prototype.html)和[设计指引](frontend-design.md)。** 下文原型行号和布局描述对应历史版本 `Semantica_Agent@92c5f8b`，用于追溯评审和查找回归场景。

评审同时参考 [API 与 MCP 契约](../init/Semantica%20Api%20And%20Mcp%20Contracts.md)、[架构图](../init/Semantica%20System%20Architecture.md)、[工程约束](code-standards.md) 和旧实现 `Semantica_DataAgent@299ae82`。下文是评审建议，保留现有 10 个 MCP 工具，未修改正式约束。接入细节见 [旧系统手册](legacy-integrations.md)。

**建议保留对话主界面、就地澄清、引用抽屉与分区工作台。** 开发先打通一次「提问 → 选口径 → 查证据 → 改 SQL → 重验 → 确认 → 下载」，同时验证切换项目和刷新恢复。这个过程可以验证项目权限、消息归属、引用版本和结果完整性。四路蒸馏可共用同一套审校界面与后端流程。

## 开工前要对齐的六处设计

### 1. B 区第三个页签与第三种文件含义不同

| 来源 | B1 | B2 | B3 |
| --- | --- | --- | --- |
| 架构图、契约 §2.5、运行时技能及此前的迁移计划 | Ossie 表结构 | 表与字段加工依赖 | `etl_task.sql` |
| 原型 L8694–8749、L8973–9164 | 表结构、查询关联 | `tasks[].sql_text`、表与字段加工依赖 | `*.samples.json`，高基数维值另有伴随文件 |

建议页面直接使用“结构与关联”“任务与血缘”“数据取样”。底层保留契约三件套，第二页组合 B2 和 B3，SQL 只存一份。第三页由用户主动取样，走与 `sample_table_data` 共用的执行逻辑，按本人权限最多返回 20 行，记录实际分区、时间与行数，少于 20 行也有效。取样结果不写共享 B 区。不要从 20 行样本推断完整维值集，项目维度索引须有独立获准来源。B1 的 JOIN 关系和 B2 的加工依赖分开呈现。

### 2. 项目切换与权限以服务端为准

- 原型 L13913–13940 使用 `document` 和 `sda_vec_<slug>`，契约使用 `knowledge_only` 与 `sda_<project_id>_chunks`。原型把连字符替换成下划线，`a-b` 与 `a_b` 会落到同一名称。服务端定义唯一合法标识并检查物理名称冲突，前端读取项目返回值。
- 浏览器从航空数仓切到 `platform-docs` 后，C 区仍显示航空承运人引用和 B 区绑定说明。原型 L15627 还会给空绑定补入示例表与 `day_num`。纯知识项目应隐藏物理映射、样本、SQL 及冷启动取数入口，服务端同步拒绝不适用操作。数仓项目按项目、catalog、库、表、列和版本检查，不能只匹配表名。
- 原型 L3632、L12083 用全局角色和项目角色推算权限，允许 `iam:grant_users` 看到审计页。契约 §2.10 要求 `admin:platform`。建议返回项目有效权限和可执行动作，菜单、快捷键、命令面板、深链用同一份数据，后端逐请求校验。普通问数用户可看本轮获准的证据摘录，不因打开引用抽屉获得资产管理权限。
- 项目切换时清空旧抽屉、勾选、草稿目标、执行卡与检索结果。取消本地订阅，按请求发起时的用户、项目、会话与轮次丢弃迟到响应。后台任务仍归原项目，切回可恢复。

### 3. SQL 编辑、确认与结果绑定到消息版本

原型 L6140 固定修改 `conv-1`，L6159 用定时器推进执行，L5894 按示例航司生成数据。浏览器选中“出票承运人”后直接重验原 SQL，合法的 SELECT 被拦截。L6117 和 L6121 共含 5 个 U+0008 退格字符，实际匹配不到预期词边界。正式实现走 §2.4 的服务端重验，禁止根据前端正则显示三重校验成功。

- 消息记录区分等待澄清、生成中、待确认和结束。一次消息可有多个计划版本，每次执行拥有独立执行编号。修改口径、SQL 或方言后，旧确认失效，已完成结果留在原执行记录。编辑未重验时禁用执行，失败时保留草稿。
- 为 SSE 补充轮次标识、事件序号、失败和取消终态。刷新先获取已持久化状态，再从指定位置续读。取消生成与取消已提交数仓查询分开显示。原型的进度百分比和扫描估计缺乏实测数据时显示当前阶段或“未知”。
- REST 校验使用 `syntax`，MCP 使用 `syntax_readonly`，结果分别叫 `row_count` 与 `total_rows`。统一内部含义，在各自协议出口映射。图表注明覆盖预览还是完整结果，汇总与下载基于同一次执行的完整文件。无个人 Key 时保留校验和复制功能。

### 4. A 区管理与 C 区发布分开

原型 L15374–15555 允许修改、废弃和删除 A 区文档。§2.5 又约定上传后自动迁移，界面支持选择后批量迁移。建议将原文管理落在外部来源或导入暂存区，已同步 A 区快照只读。明确默认调度方式，按来源版本去重。迁移进度、校验警告、是否废弃独立记录，避免把原型的“已废弃”和契约的 `verify_warning` 强行映射。

原型 L15627–15723 直接修改 C 区，契约的 `PUT zone-c/files` 描述直接提交，工程规范要求人工审校。建议新增、编辑、删除、上传和蒸馏统一进入草稿，批准后提交 Git，构建成功才标为线上生效。重开已批准提案生成新修订。静态预览、待审、已提交、已发布要能区分。

原型的 `model/concepts`、`model/metrics` 与文档的 `c_zone/ontology`、`c_zone/semantic` 需统一。引用使用稳定实体标识和版本，路径由后端返回。表单与 YAML 共用一份经 Schema 校验的草稿，无法无损表示时保留原文并提示。原型 L4718 的正则提取和 L15627 的跨方言复制不适合生产数据。

### 5. 区分拉取完成、构建成功和线上生效

原型 L10831 将 B 区原地覆盖，L10928 的回滚只改变 A+C，还清空待构建差异。契约 §2.6 描述完整发布回滚。建议每次发布同时记录 A 来源版本、B 快照、C 提交、索引版本。页面并列展示“可构建版本”和“当前生效版本”。回滚切换完整发布记录，保留未发布草稿和 Git 历史。若需要保留最新 B 区并恢复旧口径，应作为一次新构建，重新核对 C→B 引用。

### 6. 分享与评测都要控制数据传播

原型 L12869 支持企业范围、有效期和默认包含结果。旧版 `shared_conversation_detail` 每次读取会话当前轮次，复制这段逻辑会使后续消息进入已分享内容。建议首版仅分享给当前项目授权成员，默认只包含审阅过的问答摘要，固定分享时的消息版本。每次访问检查查看者、分享者、项目状态、到期与撤销。克隆不继承凭据、附件、查询授权或结果文件。结果分享待单独明确数据权限后开放。

原型 L11442 将点赞工单直接标成评测通过。建议只生成待审题，业务审定后才进入基准集。评测时排除同源工单及答案，固定知识版本并记录检索证据。真实运行前状态应为“未评测”。

## 九个主视图的旧代码参考

使用下表前先看[参考范围](legacy-integrations.md#参考范围)。优先提取独立解析逻辑和回归用例。涉及权限、状态流转、持久化或对外接口时，按新版契约重新定义输入、输出和失败行为。原型中的模拟数据与旧测试的期望值都需要重新核对。

前端路径相对旧仓库 `web/src/`，后端相对 `backend/src/semantica_dataagent/`。下表按开发时应先读的位置排列。旧页面依赖 Ant Design、旧权限和旧接口模型，建议保留行为与测试样例，按新版 React、TypeScript、Tailwind 设计重建视图。

| 页面 | 前端参考 | 后端参考 | 优先保留的逻辑 |
| --- | --- | --- | --- |
| 问数 | `chat/sse.ts`、`chat/turnEvents.ts`、`chat/useAsk.ts`、`chat/ClarificationList.tsx` | `conversation_api.py`、`clarification.py`、`query_api.py` | 分块解码、工具开始与结束配对、取消后过滤迟到响应、澄清选项身份、计划一次认领。旧事件名与字段需适配 |
| 问数抽屉与结果 | `chat/useCitations.ts`、`chat/ContextDrawer.tsx`、`chat/ResultTable.tsx`、`refs.ts`、`tableDetail.ts` | `knowledge_refs.py`、`retrieval_attribution.py`、`correction_draft.py` | 区分检索命中与最终引用，同名表消歧，引用定位到版本和章节，纠错绑定原消息 |
| 知识 A | `documents/DocumentReader.tsx`、`app/documentMigrationState.ts` | `document_migration.py`、`document_migration_results.py`、`migration_obligations.py` | 文档锚点、迁移批次与逐文档结果。旧七态不能直接套到新五态 |
| 知识 B | `knowledge/KnowledgePageView.tsx`、`ColumnLineage.tsx`、`TaskLineage.tsx` | `table_catalog.py`、`column_lineage.py`、`sample_api.py` | 列详情、上下游方向、最新分区取样。取样与加工任务不共享权限 |
| 知识 C | `app/ontologyGraphModel.ts`、`diffParser.ts`、`app/ModelObjectDetail.tsx` | `ontology_graph.py`、`template_contract.py`、`ossie_export.py` | 图节点合并与展开上限、逐行差异、模板校验。区分单实体导出和整库 Ossie 导出 |
| 构建与同步 | `BuildsPage.tsx`、`PullsPanel.tsx`、`app/PullSnapshotDiff.tsx` | `build_queue.py`、`pull_service.py`、`change_impact_service.py` | 按项目互斥、拉取差异、变更影响。首期只做全量发布与回滚演练 |
| 检索调试 | `SearchPage.tsx` | `knowledge.py` 的 `_search_with_meta`、`retrieval_history.py`、`rerank_client.py` | 调试台和问数共用真实检索，调试额外显示各路命中、重排原因和版本 |
| 对话演化与冷启动 | `EvolutionPage.tsx`、`DiscoveryPanel.tsx` | `evolution_gate.py`、`query_history_miner.py`、`proposal_suppression.py` | 来源证据、历史 SQL 聚合、驳回后按新增证据判断能否重提 |
| 纠错与缺口 | `CorrectionsPage.tsx`、`chat/CorrectionDraftDrawer.tsx`、`DiffViewer.tsx` | `corrections.py`、`gaps.py`、`correction_draft.py` | 同一编辑器服务四个通道，保留原稿和人工稿。批量审批返回逐条结果，冲突项保持选中 |
| 点赞工单 | `HistoricalTicketsPage.tsx` | `historical_tickets.py` | 优先读 `check_ticket_benchmark_leakage`，区分有用反馈、获准召回和已审定评测题 |
| 评测 | `EvaluationsPage.tsx` | `eval_paired.py`、`eval_freeze.py` | 同题对比、版本固定、逐题失败证据和运行状态 |
| 个人与平台设置 | `chat/effort.ts`、`chat/attachments.ts`、`PersonalSettingsPage.tsx`、`AgentRunnersPage.tsx` | `provider_probe.py`、`attachments.py`、`skill_catalog.py`、`agent_runner_api.py` | 模型能力与附件联动，服务端验证技能包，注册与可运行分状态。原型 L13515 的自由命令框建议改成包名、固定版本、协议和可用镜像 |
| 登录与项目管理 | `Login.tsx`、`ProjectSelector.tsx`、`ProjectsPage.tsx`、`UsersPage.tsx` | `auth_api.py`、`permissions.py`、`project_context.py`、`project_deletion.py` | 统一判权、归档恢复、分步删除与故障恢复。沿用旧测试场景，按新版 9 项权限重新定义预期 |

### 优先迁移的测试场景

1. 从 `chat/sse.test.ts`、`chat/project.test.tsx`、`chat/contextDrawerProject.test.tsx` 提取分块和切项目场景。测试两个项目同名表、断流、晚到事件与取消后重开。
2. 从 `refs.test.ts`、`tableDetail.test.ts`、`app/ontologyGraphModel.test.ts` 提取引用与图模型用例。替换旧路径，保留非法引用、歧义与大图上限。
3. 后端先读旧仓库 `backend/tests/` 的 `test_conversation_share.py`、`test_conversation_attachments.py`、`test_query_project_access.py`、`test_project_build_queue.py`、`test_historical_tickets.py`。补充分享后追加消息不可见、授权撤回、改 SQL 后旧确认失效、A+C 回退遇到 B 区删列等新版反例。

## 前后端联调前需要补齐的交互

按契约 §2 的 HTTP 方法和路径计，共 88 项。下列缺口是对既有条目的补充建议，优先补齐请求、返回值与失败状态。复用已有动作能满足的交互无需单开接口。

| 契约范围 | 项数 | UI 还需要明确什么 |
| --- | ---: | --- |
| auth、iam、projects | 13 | 钉钉 start、有效权限、成员单项操作与批量替换的并发冲突。删除项目、用户或角色缺少明确契约，确定前隐藏永久删除 |
| me、admin | 26 | 刷新后读取个人模型绑定和脱敏环境变量、继承默认与主动清空的区别、Agent 可运行状态、项目级审计可见范围 |
| chat | 13 | 附件上传与消息的关联、事件恢复、计划版本、执行进度与失败、分享创建/读取/撤销/克隆、引用摘录权限。分享未就绪前不展示可复制的链接 |
| knowledge | 12 | A 区导入与批次启动、B 区按需取样、C 区文件正文与基准版本、提交审校及冲突。前端不能根据列表自行拼完整 YAML |
| builds、retrieval | 7 | 任务详情、待发布差异、回滚范围。全局命令面板的资产搜索需遵循当前权限，不能借调试台扩大普通用户检索范围 |
| distillation | 9 | 四路草稿共用版本检查，批量部分成功、AI 重生成覆盖人工稿前的差异确认、批准后的提交号及构建状态 |
| eval、tickets | 8 | 评测历史列表、工单送审来源。现有 PUT 可停用题目，首期将“删除题目”改为“停用”，历史报告仍能定位原题 |

建议延用旧仓库 `web/package.json` 中的 `types` 与 `check:types` 工作方式，由新版后端生成接口描述和前端类型。旧 `web/src/api.ts` 是生成物。SSE 帧、消息状态与错误也应有可复验的载荷样例，不能仅靠界面截图联调。

## 布局建议与验证范围

- **问数页**保留中央对话和按需展开的证据抽屉。会话编号、Pod 状态、Git 摘要与工具轨迹默认折叠到详情。示例问题仅在空会话展示。移动端把分享、归档和删除收到更多菜单，状态提示避开输入区。
- **C 区**在 1366 像素宽的桌面上，台账可视宽度约 431 像素，内容约 672 像素。建议默认给台账更多空间，选中后用可展开检查器显示 YAML。390 像素宽时目录、台账和详情分步进入，返回保留筛选、位置与选中项。
- **审校页**默认展示待审差异，流程说明折叠。操作栏固定显示保存状态、冲突与批准动作，防止长表单滚动后看不到重要状态。
- **验证范围**使用本地 Chromium 切换 9 个主视图，查看桌面问数、B/C 区与审校页面，以及 390×844 问数和 C 区。复现 SQL 重验和纯知识项目显示物理绑定的问题。未对所有按钮做端到端测试，未连接实际后端、DTB 或 K8s，未运行旧项目全量套件。
