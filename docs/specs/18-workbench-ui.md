# S18 工作台前端重构

[交互原型](../../init/Semantica-S18-Prototype.html) · [页面设计](../frontend-design.md) · [验收 L17](acceptance.md#l17) · [现有接口](../../web/contract/openapi.json)

**状态**　界面原型已确认。以下为实施设计，开发、接口变更与集群验收尚未执行。现状以 `48ed87f` 为核对基线。S18 负责同一套 Web 工作台的界面及跨页交互，原业务模块继续持有数据、授权、审计和状态转换。主 Issue [#134](https://github.com/Jrebel-i/Semantica_Agent/issues/134) 与 8 个子任务已发布，进度以 GitHub 为准。

## 目标与边界

工作台采用桌面双栏布局，支持折叠侧栏与专注审校。验收覆盖 1152 × 720 的最小桌面窗口和 1366 × 800 的常用窗口。窗口更窄时保持桌面结构，可横向滚动。

- 问数用户能在同一会话完成选择 Agent、澄清、核对证据、确认取数和反馈。查看或管理另一条会话不会改写当前轮次。
- 维护者能说明每个条目属于哪个文件、依据哪个契约、从何而来、何时生效。文档迁移、手动编辑、纠错、冷启动和自主演化共用 S17 校验和 S11 审校。
- 管理员能按项目处理准入、角色与后台任务，分清个人、项目和平台配置的作用范围。
- 在现有 React、TypeScript、Tailwind 和 Vite 应用中逐条交付。保留 REST、SSE、MCP、执行沙箱及发布链。禁止把原型脚本、示例数据、身份模拟、固定进度和模拟成功按钮带入正式应用。无旧 C 区文件兼容层，无第二套知识存储。

## 入口与状态

以 [App](../../web/src/App.tsx)、[路由定义](../../web/src/lib/routes.ts)和[权限映射](../../web/src/lib/rbac.ts)为起点。原型 `#...` 仅用于评审定位。正式路径继续由工作台路由生成，项目上下文形如 `/p/{project_id}/knowledge/semantics`。下表是工作台分组与正式视图的对应关系，页面可见不代表可以执行其中全部操作。

| 入口 | 现有视图或子视图 | 入口权限与交互约束 |
| --- | --- | --- |
| 问数、本人会话及分享 | `ask` | `ask:chat`。会话须归本人，分享另校验快照访问权 |
| 知识资产 | `knowledge/semantics`、`documents`、`warehouse` | `knowledge:assets`。`knowledge/mapping` 深链定位映射模型，侧栏不重复列出 |
| 构建与同步 | `builds/pipeline`、`dtb-pull` | `builds:manage`。涉及元数据与审校的操作继续服从所属用例 |
| 检索调试 | `retrieval` | `retrieval:debug`。跳到原始资产另验目标权限 |
| 知识审校 | `distillation/all`、`conversation`、`coldstart`、`correction`、`gaps`、`alignment` | `distill:manage`。跨篇合成同时核对 `knowledge:assets`、`ask:chat` |
| 效果评估与历史工单 | `evaluation`、`tickets` | `eval:manage`。普通用户点赞留在问答内，评测执行核对本人资格 |
| 管理与设置 | `governance`、现有项目管理与文档策略组件 | `iam:grant_users` 或 `admin:platform`。平台配置与审计要求后者。项目设置聚合授权入口，A 区策略另需项目授权管理、知识资产及构建权限 |
| 个人设置 | `settings` | `personal:workspace`。MCP 服务账号的项目和范围取本人实际授权 |

1. 导航、搜索、快捷键、待办和深链共用权限判断。先解析身份与项目，再挂载业务内容。待准入、无项目、未就绪、归档只读、撤权和会话过期各有明确页面。受限入口不能发起写请求。
2. URL 只保留允许公开定位的项目、视图、页码、标签、路径、实体及版本标识。问题、SQL、证据正文、令牌、凭据和草稿不进入 URL。旧业务深链仍定位对应文件或场景，不把旧分类恢复成一级标签。
3. 区分身份会话 `session.session_id` 与问数 `session_id`。前者、用户、项目和有效权限决定缓存作用域。后者与 `run_id`、`message_id` 绑定消息、流事件和计划。切换项目取消本地订阅与轮询，递增请求代次，丢弃过期响应。运行中的任务仍归原项目。
4. 后端持有业务状态。页面只保存折叠、焦点、滚动、打开的分组、未提交表单等交互状态。脏草稿离开前允许取消或放弃。失权立即清空，不继续展示受限内容。查询失败不抹掉同作用域的可编辑输入。写入结果不确定时先回读或按原幂等键核实。
5. `knowledge_only` 项目隐藏语义与映射文件、物理表、取样、方言、DTB 拉取、B-C 对齐、历史 SQL 冷启动和物理导出。模型契约仍可查阅三类规范。冻结 A 区与归档项目分别按文档策略和项目状态控制。

## 分项实施

| 分项 | 任务 | 直接前置 | L17 验收编号 |
| --- | --- | --- | --- |
| S18.1 [#135](https://github.com/Jrebel-i/Semantica_Agent/issues/135) | 双登录、分组折叠、权限导航与项目隔离 | 无 | 01、16 |
| S18.2 [#136](https://github.com/Jrebel-i/Semantica_Agent/issues/136) | 多 Agent 问数和确认取数、依据纠错、持久置顶与链接分享 | [#135](https://github.com/Jrebel-i/Semantica_Agent/issues/135) | 03–07、16 |
| S18.3 [#137](https://github.com/Jrebel-i/Semantica_Agent/issues/137) | 模型偏好、文件导入技能和 MCP 签发、确认与吊销 | [#135](https://github.com/Jrebel-i/Semantica_Agent/issues/135) | 03、14、16 |
| S18.4 [#138](https://github.com/Jrebel-i/Semantica_Agent/issues/138) | 文件与场景定位、统一模型契约、多文件修订与导出 | [#135](https://github.com/Jrebel-i/Semantica_Agent/issues/135) | 08、09、11、16 |
| S18.5 [#139](https://github.com/Jrebel-i/Semantica_Agent/issues/139) | 目录选文档、双模型迁移及多来源审校提交 | [#138](https://github.com/Jrebel-i/Semantica_Agent/issues/138) | 10、11、15、16 |
| S18.6 [#140](https://github.com/Jrebel-i/Semantica_Agent/issues/140) | DTB 与血缘、B-C 对齐、发布回滚和固定版本检索 | [#139](https://github.com/Jrebel-i/Semantica_Agent/issues/139) | 11–13、16 |
| S18.7 [#141](https://github.com/Jrebel-i/Semantica_Agent/issues/141) | 成员撤销与重授、平台运维、工单转题与评测 | [#135](https://github.com/Jrebel-i/Semantica_Agent/issues/135) | 02、15、16 |
| S18.8 [#142](https://github.com/Jrebel-i/Semantica_Agent/issues/142) | 同一候选整站回归、远端隔离集群实测及恢复 | [#136](https://github.com/Jrebel-i/Semantica_Agent/issues/136)、[#137](https://github.com/Jrebel-i/Semantica_Agent/issues/137)、[#140](https://github.com/Jrebel-i/Semantica_Agent/issues/140)、[#141](https://github.com/Jrebel-i/Semantica_Agent/issues/141) | 01–17 |

同一 L17 编号可由多票分段验证。各票负责本段操作及失败处理，S18.8 在正式应用串联复验，逐项留存证据。

下列组件均位于 [web/src/components](../../web/src/components)。路径省略 `/api/v1`。优先复用现有数据请求、守卫、表单和测试，再调整视图层。只有两个以上实际使用方需要相同行为时才提取通用组件。

### S18.1 工作台框架、登录与导航

- [ ] 从 `WorkbenchShell`、`WorkbenchView`、`ThemeProvider`、`AccessibleModal`、`RequestStateView` 抽取共用的颜色、文字、间距、焦点和反馈样式。桌面布局见[设计指引](../frontend-design.md)。工作台分组和整栏独立收起。欢迎页用飞机与酒店插图，标题下取当前项目展示名，定稿使用「机票酒店业务数仓」演示。滚动导航时底部账户持续可达。
- [ ] 保留 `LoginPage` 和 `DingTalkCallbackPage` 的双登录、回调、重新认证及退出。保留版本与就绪状态的诊断入口。不同身份不闪现前一用户的数据。
- [ ] 复用当前路由划分，页面标题和菜单只出现一套。首次加载、筛选无结果、无权、过期和依赖暂不可用能分别重试或返回。桌面和移动共用同一选择状态。

### S18.2 问数、会话管理与结果交付

- [ ] `ChatSessions` 提供列表与当前会话的独立操作。当前 `change/remove` 绑定已打开的 ID，行菜单应显式传入目标 ID，提交及回读均校验作用域。不得先切换当前会话再修改另一行。归档会话由历史页恢复，当前会话被删除后回到新问数。
- [ ] 侧栏在其他工作台页显示本人近期对话时，只加载有权项目的列表。现有 `App` 对会话的启用条件限定在问数页，需分开控制列表查询和消息订阅。切到管理页不得重复启动生成或读入其他会话附件。
- [ ] `ChatPanel`、`AskModelControls`、`useAttachments`、`useChatRuns` 接入运行器、个人模型偏好、思考档位、技能版本和附件。区分继承默认、明确清空和模型不可用。切换检查协议、图片、方言与授权。恢复 SSE 时按轮次和事件序号去重，保留停止、失败及重连。
- [ ] `ChatTranscript`、`EvidenceLocation` 逐轮展开依据。用当轮发布与引用定位摘录，禁止通过管理员文件接口替普通成员补查。`ChatCorrection`、`ChatShares`、`TicketVote` 分别处理纠错、分享预览与链接管理、点赞。原回答与历史依据不随提案或新发布改写。
- [ ] `ClarificationCard`、`QueryCard`、`QueryResultView`、`QueryAnalysis` 依次处理澄清、计划、重验、本人确认、执行和结果。计划变更使旧确认失效，预览、全量分析及下载核对同一执行编号。无个人 DTB 凭据仍保留解释、可用的校验及复制。

#### 分享链接的生成与访问

复用 [ChatShares](../../web/src/components/ChatShares.tsx)、[ChatSessions](../../web/src/components/ChatSessions.tsx) 和 [S10](10-chat.md)。正式链接形如 `https://<工作台域名>/p/{project_id}?share={share_id}`。域名取部署站点，路径由 `buildWorkbenchPath` 生成。分享链接指向工作台只读页，不能把 API 地址、正文、凭据或原会话访问令牌发给接收人。

1. 顶栏或会话菜单直接预览最近一轮可分享问答。多轮时显示轮次选择，从回答下方进入则选中该轮。已有有效链接时进入管理。按 [S10 目标契约](10-chat.md#分享单轮问答) POST `/chat/sessions/{session_id}/share-preview`，展示服务端返回的只读问答、项目、来源发布和排除范围。切换时清空旧预览并忽略迟到响应。无法安全分享时说明原因，加载、失败和无内容时均不可生成。
2. 有效期可选 1、7、30 天，默认 7 天。点击「生成并复制链接」才 PATCH `/chat/sessions/{session_id}`，`share` 仅带 `message_id`、`preview_digest`、`expires_days`。预览发生变化时要求重新核对。成功后从本项目有效 `shares` 唯一定位新快照，再生成工作台地址并尝试复制。仅在剪贴板写入成功后提示已复制。并发创建导致无法唯一定位时列出有效链接供核对，不自动复制。提交结果不确定时重读，避免重复创建。
3. 已生成的链接可从「管理链接」再次复制。复制失败时选中完整地址并提示手动复制。本人确认撤销后 DELETE `/chat/shares/{share_id}?project_id={project_id}`，等待确认后移除该条并恢复焦点。
4. 访问分享时通过 `chatShareId` 解析唯一分享标识，保留登录回跳。缺失值、重复参数、项目冲突或格式错误不得回落到本人私聊。GET `/chat/shares/{share_id}?project_id={project_id}` 成功后核对项目、标识和到期时间，按只读摘要渲染。页面重新可见及聚焦时复核，继续周期核验。失效或核验超时隐藏已显示内容。
5. 接收方主动克隆才会 POST `/chat/shares/{share_id}/clone?project_id={project_id}`。使用接收方自己的 Agent 和模型，成功后进入新会话，地址移除分享参数。切换项目或离开时取消旧请求、轮询和过期计时。

### S18.3 个人空间与本地接入

- [ ] 在 `PersonalSettingsPanel` 中按[六个标签](../../init/Semantica-S18-Prototype.html#settings)分区。`PersonalModelsPanel` 支持同步和按 Agent 恢复默认。模型同步失败保留上次结果。`PersonalEnvVarsPanel` 只展示名称和可见状态。
- [ ] `PersonalSkillsPanel` 复用 `POST /me/skills/upload`。分别提供单文件、目录和 ZIP 入口，目录提交相对路径。浏览器不支持目录时提示使用 ZIP。预览、改名、覆盖、启停、删除按服务端结果更新。失败保留旧版和已挂载轮次。
- [ ] `PersonalMcpSaPanel` 展示项目 MCP 地址、配置模板、连接验证和本人账号。签发与吊销走 `/me/service-accounts`。新密钥只显示一次，模板保留变量占位符。`CliClarifications`、`CliPhysicalRequest` 与 `CliPlans` 区分业务澄清、独立物理声明与计划确认，回到原 MCP 会话执行。
- [ ] 按 [ADR 0003](../adr/0003-mcp-knowledge-contributions.md)，本人签发 SA 时单独勾选「允许知识贡献」`allow_knowledge_contributions`，默认 `false`，旧 SA 显示未授权。列表展示实际能力，提示主动提交可能消耗项目调查预算。接入说明区分在线 10 项与外部最多 14 项，列出项目开关和本人授权各自的状态。

### S18.4 语义资产与统一模型契约

- [ ] `ZoneCSemanticsPanel` 把现有按实体类别平铺的入口改为四类文件和一个统一契约标签。`ScenarioPanel` 承接「… → 按场景浏览」，`MappingLedgerPanel` 保留绑定、关联证明和影响反查。空组隐藏，关系随所属概念展开。并排显示文件列表和内容，条目详情可返回所属文件或搜索结果。
- [ ] `NativeModels`、`KnowledgeTopics`、`ScenarioEditor`、`MappingEditor` 分别处理原生模型、专题、场景和映射。编辑场景只改所属本体的场景分组与引用。未绑定指标保留稳定标识和业务公式，补齐绑定后核对旧引用。已选条目摘录与完整文件源码明确区分。
- [ ] 统一契约页从仓库固定源生成只读资源。完整文件原文、上游规范、项目约束及编辑草稿四者分开。`ZoneCOssieExport` 只导出指定生效发布，展示依赖、损失和不含专题的范围。复制模板不生成草稿，下载源码不等于导出发布包。

**读取与更新顺序**　以下路径相对 `/knowledge/{project_id}/zone-c`，见[正式路由](../../backend/src/semantica_agent/modules/semantics/router.py)。

| 操作 | 请求与数据 | 验收约束 |
| --- | --- | --- |
| 浏览文件 | `GET /files` 携带 `folder`、分页，点文件传 `path` | 列表只含路径、版本等摘要。优先从选中详情取展示名，列表无名称时显示文件名。不能为了补齐中文名逐文件请求正文 |
| 查看文件 | `selected_file.structured_doc`、`yaml_content`、`validation`、`content_sha256` | 同一次响应生成结构化视图和源码。Markdown 按原文阅读。校验失败展示错误路径和原文，不能渲染成空白有效文件 |
| 跨文件定位 | `GET /entities` 使用 `search`、`binding_status`、`entity_ref` 与分页。场景另有 `GET /entities/scenarios` | 按返回的完整路径分组。区分已加载文件名筛选、服务端实体检索与场景搜索，禁止把当前页过滤当成全库命中 |
| 版本与关联 | `GET /mapping-ledger` 按提交、批次及实体查。`GET /published` 按 `release_id` 查 | 当前文件、最新提交、已发布证据分别标识。`/files` 的 `commit_sha` 过滤列表，按路径返回的当前详情不能冒充历史文件 |
| 修订 | `POST /validate`、`/validate-batch`、`/drafts` | 表单与 YAML 经同一校验往返转换。批量叠加完整候选树校验。基准过期保留输入并比较差异，拒绝静默覆盖 |
| 送审和生效 | S11 记录批准修订，S06 提交与核验补记，S07 构建发布 | 只有相应步骤成功才更新状态。仅证据变动按 S17.5 执行，避免伪造文件修改 |

**契约来源**　从[固定清单](../../backend/src/semantica_agent/_vendor/ossie/README.md)及[项目模型](../../backend/src/semantica_agent/modules/semantics/native.py)生成。上游版本 `0.3.0.dev0`，提交 `f215e7758e62353d44f76c88f92343f33fbce4eb`。三个文件均使用 JSON Schema Draft 2020-12。前端构建可消费由仓库脚本生成并校对的静态资源，运行时不访问上游。版本、源文件、摘要、示例和许可一起更新。

| 模型 | 固定 Schema 和最少顶层必填字段 | 项目约束举例 |
| --- | --- | --- |
| 本体 | [ontology.json](../../backend/src/semantica_agent/_vendor/ossie/ontology/ontology.json) · `version, name, ontology` | 概念标识和显示名写入概念的 `annotations.semantica`。文件级 `rules, scenarios, pending_metrics` 位于同名扩展下 |
| 语义 | [ossie-schema.json](../../backend/src/semantica_agent/_vendor/ossie/core-spec/ossie-schema.json) · `version, name, datasets` | 数据集使用三段来源。指标表达式归对应作用域，单位、约束和证据引用等放在规定的 `SEMANTICA` 扩展中 |
| 映射 | [mapping.json](../../backend/src/semantica_agent/_vendor/ossie/ontology/mapping.json) · `version, name, ontology_ref, semantic_model_ref, concept_mappings` | 本项目另要求 `nonportable_extensions`，其中 `vendor_name` 为 `SEMANTICA`，`data` 保存绑定与切片 |

扩展的 `schema_version: 1`、文件响应的 `template_version`、Ossie 的 `version`、C 区提交与知识发布号分别解释。上游 Schema 通过后还要核对项目允许的字段、表达式及跨文件依赖。专题遵循[Markdown 解析规则](../../backend/src/semantica_agent/modules/semantics/topics.py)，由模型中的 `knowledge_refs` 引用。A 区原始取证材料不进入公开专题或问数引用。

### S18.5 业务文档、迁移与统一审校

- [ ] `ZoneADocumentsPanel`、`DocumentBatchProgress` 区分文件夹、原始版本、处理状态、冻结和废弃。单篇核验走 `/knowledge/{project_id}/zone-a/migration-tasks`。跨篇合成复用 `KnowledgeMigration`、`MigrationTasks`、`MigrationRun`，指定单篇的合成任务仍走合成流程。
- [ ] 在 `/distillation/{project_id}` 下先调用 `POST /synthesis-tasks/preview`，按返回的基准、目标、证据范围和预算确认，再用 `preview_digest` 与 `idempotency_key` 发起任务。选择或基准变化重新预览。控制动作按运行详情的 `available_actions` 渲染，保留不确定批次、暂停、继续、取消和重新分析。
- [ ] `MigrationEvidence`、`DistillationReviewPanel`、`DistillationReviewTabs`、`ReviewBatch` 和 `ReviewRegenerate` 共享提案与修订号。未读依据逐条核实或记录允许的排除理由。来源撤回、冲突、专题披露、指标影响和仅证据修订分别覆盖。重开已批准提案生成新修订。
- [ ] `FeedbackPanel`、`FeedbackScan`、`AlignmentReview` 保留各自来源和授权。缺口、用户纠错、自主演化、冷启动及 B-C 对齐进入同一审校界面。直接编辑也需批准。不要为新菜单新增蒸馏渠道。
- [ ] `FeedbackPanel` 在纠错页标识 `mcp_correction`，在缺口页区分 `mcp_gap` 与 `mcp_supplement`。按 `source_kind` 展示来源，按 `contribution_kind` 展示概念、业务规则、指标或映射。列明建议业务域、适用范围、有效期、证据状态、调查额度和人工审校要求。证据或归属不足时展示阻塞项及维护者核对入口。
- [ ] `DistillationReviewPanel` 按冻结来源的 `requires_personal_verification` 逐条展示采纳、部分采纳和驳回。外部纠错与主动补充均为 `manual_all`，普通缺口沿用原流程。同一事项的不同意见分别显示核验结论，区分批准、实际发布、回滚与被替代。

**模型配置**　平台管理员通过 `GET/PUT /admin/platform-sk` 读取和更新 `default_distill_model`、`default_verify_model`。仅改模型时保留现有凭据，校验配置版本。核对模型为空会沿用生成模型。[单篇路径](../../backend/src/semantica_agent/modules/documents/usecases.py)在生成模型留空时回退到 `qwen-plus`。[跨篇合成](../../backend/src/semantica_agent/modules/distillation/semantic_batches.py)依赖[平台模型与预算](../../backend/src/semantica_agent/modules/distillation/investigation.py)，不承诺同样的回退。配置缺失时显示具体阻塞与管理员处理入口。后台只用平台凭据。

### S18.6 数仓、构建与检索

- [ ] `ZoneBWarehousePanel`、`ZoneBLineagePanel`、`ZoneBSamplePanel` 按资产 ID 和批次定位，显示完整三段名。同名异库、缺失字段、血缘环、引用冲突和无权结果不误跳。个人取样走 S09，结果不进入共享快照。
- [ ] `DtbPullPanel`、`BuildPanel`、`DocumentPolicy` 分开展示全量采集、完整性与表数、总列数、单表列数比例熔断、自动只读交付、对账、轻量发布和回滚。保留多范围、维值索引、截断诊断与失败恢复。`confirm-import` 仅在交付异常恢复时提供给有权维护者。元数据只用项目拉取凭据。冻结归档和解除冻结按 S04、S07 单独审批或确认。
- 已移除 `/builds/diff` 快照差异入口和 `BuildDiffEntry`。工作台读取 `GET /builds/{project_id}/jobs` 时不再传 `risk`、`cursor`，按[发布与交付说明](../build-retrieval.md)对照线上检索与最新来源，显示分区图节点和向量分块、复用量、历史发布以及回滚待核对状态。审批和差异处置留在知识审校。
- [ ] [B-C 持续对齐工作台](../snapshot-alignment.md)按根因聚合资产影响，展开去重资产、依赖路径和证据。并列展示 `B_latest` 对 `C_head` 与 `C_live` 的结果，区分已提交修复和线上生效。展示扫描范围、完成状态、忽略指纹与自动关闭依据，支持补扫和转审校。忽略不恢复取数。
- [ ] 分层展示临时视图和物理血缘，标明未知边。显示人工粒度声明的契约复核与 JOIN 质量证明各自的状态。问数区分已审 C 口径与 B 元数据兜底，未建模表命中不提供 SQL 执行入口。
- [ ] `RetrievalPanel`、`SearchBackendStatus` 区分真实后端、当前生效发布与指定版本。选择来源及通道、查看得分与证据，退化和无结果分开。按 [ADR 0002](../adr/0002-pg-hybrid-retrieval.md)处理关闭 A 区召回及历史阅读。

### S18.7 工单、评测与平台治理

- [ ] 维护者在项目治理的演化策略中独立开启 `allow_mcp_knowledge_contributions`，默认 `false`，与 CLI 演化线索授权分开。关闭后停止新的主动纠错和补充，提示有权用户仍可查询本人历史回执。保存后回读项目状态，切项目不沿用上一项目的设置。
- [ ] `TicketPanel`、`CasePanel`、`EvaluationPanel` 及报告组件保留工单审定、题库批量导入、答案或引用金标、SQL 比对、评测确认与历史报告。记录被测 Agent、模型、发布和题目版本。区分失败、未运行与不通过。
- [ ] `RbacManagementPanel` 区分钉钉首次登记的 `user/pending`、在用和已撤销。平台管理员用 `GET /iam/users` 的全局目录查看 `disabled` 账号，`POST /iam/dingtalk-grants` 保存前确认会被替换的项目及角色。重授后重新登录。单项目角色维护不得覆盖其他项目。
- [ ] `ProjectsPanel`、`PlatformAdminPanel`、`AgentRunnersModelsSection`、`PlatformModelBudgets` 保留项目创建及恢复、运行器验证、能力探测与平台配置。事件、任务恢复、审计与导出沿用现有权限及真实状态。平台级配置必须明确作用范围。

## 接口差异与建议

以下是本次核查发现的差异。实现新增契约前由所属模块确认，更新 OpenAPI、生成类型与授权反例。未接通时按下表降级，禁止展示虚构结果。

| 交互 | 当前边界 | 建议实现 |
| --- | --- | --- |
| 本人会话置顶 | [更新模型](../../backend/src/semantica_agent/modules/chat/models.py)仅有配置、标题、归档状态和分享。原型置顶仅在内存有效 | S18.2 [#136](https://github.com/Jrebel-i/Semantica_Agent/issues/136) 由 S10 在 PATCH 增加独立 `pinned` 动作，列表与详情返回置顶状态。仅影响本人本项目，服务端先排序再分页，同组按更新时间和稳定 ID 排序。归档不进入近期，恢复保留偏好。未提供持久化前隐藏正式置顶按钮 |
| 分享对话 | [当前分享](../../backend/src/semantica_agent/modules/chat/shares.py)仅允许项目内已完成问答的手写摘要 | S10 新增自动预览并调整创建入参，S18 去掉手填和二次预览，一次生成并复制链接。沿用项目内只读、克隆及撤销。整段记录、执行结果分享不在本次范围 |
| 迁移模型与历史展示 | [启动参数](../../backend/src/semantica_agent/modules/distillation/synthesis_tasks.py)无模型覆盖字段。预览没有模型对，运行详情没有完整的历史模型配置 | 复用管理员配置。若要对操作员展示名称或保留任务启动记录，由 S16、S13 在预览及详情提供获准的模型名和配置版本。当前配置、发起时配置与实际调用分开标注。无记录时不回填当前值 |
| 文件标题与搜索 | `ZoneCFileSummary` 无中文标题，`/files` 无全库文件名搜索参数 | 先用文件名与实体查询。若要求全部文件中文名和文件名全库匹配，由 S06 补摘要和分页搜索。不要批量下载所有 YAML |
| 模型契约 | 仓库已有固定 Schema 与项目模型。`template_version` 是整数 | 以构建期生成物提供统一规范，无需新增业务路由。展示项目字段约束时提示仍需服务端整树校验 |

## S18.8 整站回归与集群验收

框架完成后，会话、个人空间、语义资产和治理可并行。资产修订交给 S18.5 完成审校提交，S18.6 接续构建、检索与重新问数。S18.8 汇总同一候选的 A1–A3 结果并执行 A4。既有实现按实际差异调整，已通过的能力纳入回归。

- **A1 后端与契约**　复用 S02–S17 对应接口测试。新增字段覆盖归属、权限、并发和分页。用仓库固定摘要校对三份 Schema，模板和 ADP 样例分别跑完整候选树。未知字段、悬空引用、无权证据必须失败。
- **A2 前端**　在 `web/` 运行相关 `pnpm vitest run <测试路径>`、`pnpm typecheck`、`pnpm check:contract` 和 `pnpm build`。路由、引用、路径及返回栈的纯函数做表驱动正反例。覆盖焦点、未保存修改、延迟响应、撤权、跨页会话操作、桌面布局和深色。
- **A3 集成**　从真实登录入口使用隔离测试库，按 [L17](acceptance.md#l17) 逐条完成并记录实测。校对刷新、SSE 续读、任务重试、重复提交保护、历史引用与当前版本。
- **A4 集群**　按 [S14](14-release.md) 和[部署手册](../../deploy/RUNBOOK.md)通过 SSH 在远端构建和部署，使用隔离命名空间。核对浏览器实际加载的 bundle、提交和镜像摘要，重启后复验关键状态，记录恢复及清理结果。原型截图不计作正式验收。
