# Semantica DataAgent 前后端 API 与 MCP 工具完整契约清单

本文档基于 Semantica DataAgent（智能问数与知识演化工作台）前端架构与工程闭环规范整理，覆盖全局鉴权与 RBAC 权限矩阵、统一响应与错误码规范、10 大业务域前后端 REST / SSE 接口契约，以及面向主流通用 Agent（`pi` / `claude code` / `codex`）的 Streamable HTTP MCP 工具集完整 Schema。

## 1. 全局通信、双轨凭据与 RBAC 权限契约

### 1.1 基础协议与请求头规范

| 配置项 | 契约约定 | 说明 |
| :--- | :--- | :--- |
| REST API Base URL | `https://dataagent.internal.corp/api/v1` | 统一 UTF-8 JSON 编码，时间字段采用 ISO-8601 UTC（`YYYY-MM-DDTHH:mm:ssZ`） |
| 流式对话协议 | `POST /api/v1/chat/sessions/{session_id}/messages` | `Accept: text/event-stream`，服务端推送标准 SSE 事件帧 |
| MCP Server 端点 | `https://dataagent.internal.corp/mcp/{project_id}` | 遵循 MCP Streamable HTTP（JSON-RPC 2.0），按项目授权、固定发布与数据库策略隔离知识域 |
| Web 会话鉴权头 | `Authorization: Bearer <jwt_access_token>` | 支持管理员本地密码登录签发与钉钉 SSO OAuth2 换签 |
| MCP 服务账号鉴权头 | `Authorization: Bearer sda_sa_<client_secret>` | 用户在个人空间自助签发项目级 Service Account（SA），绑定个人权限 |
| 项目上下文头 | `X-Semantica-Project: <project_id>` | 非路径绑定型接口（如审计检索）用于声明当前激活项目空间 |
| 链路追踪头 | `X-Request-Id` / `X-Langfuse-Trace-Id` | 自动贯通前端、API 网关、K8s Agent Pod 与 Langfuse v3 Trace |

### 1.2 双轨凭据安全边界（个人凭据 vs 平台凭据）

| 场景分类 | LLM 模型调用凭据 | 数仓物理查询与元数据凭据 | 计费与权限归属 |
| :--- | :--- | :--- | :--- |
| 在线问数对话与流式推理 | 用户个人 `LiteLLM SK` | 用户个人 `DTB Dev Key`（仅只读查询/取样） | 归属提问用户个人额度与个人 DTB 表/列级 IAM 权限 |
| 本地 CLI 接入项目 MCP | 本地终端自有 LLM Key | SA 绑定的用户个人 `DTB Dev Key` | MCP 服务端解密关联用户的 `DTB Dev Key` 透传只读查询 |
| DTB 元数据与血缘定时拉取 | 不涉及 LLM | 项目级 `DTB Service Pull Key` | 仅拉取 B1 表结构、B2 血缘与 B3 任务 SQL，不开放业务取数 |
| A 区双模型结构化迁移 | 平台管理员 `Platform SK` | 不涉及物理数仓查询 | 后台异步使用生成模型 + 校验模型提取章节锚点与口径规则 |
| 四路知识蒸馏推理与重生成 | 平台管理员 `Platform SK` | 只读挂载 B/C 区构建快照 | 对话演化、历史 SQL 冷启动、纠错提案、知识缺口统一由平台 SK 推理 |

### 1.3 RBAC 权限码与后端路由映射矩阵

| 权限码 (`permission_code`) | 对应前端模块 | 绑定 API 路由前缀 | 默认内置角色授权 |
| :--- | :--- | :--- | :--- |
| `ask:chat` | 在线问数与取数对话、会话生命周期管理 | `/api/v1/chat/*` | `admin`, `maintainer`, `user`, `eval_auditor` |
| `personal:workspace` | 个人 SK、模型勾选、环境变量、个人 Skill、自助 SA | `/api/v1/me/*` | `admin`, `maintainer`, `user`, `eval_auditor` |
| `knowledge:assets` | A/B/C 三区知识资产浏览、上传迁移、C 区 YAML 编辑 | `/api/v1/knowledge/*` | `admin`, `maintainer` |
| `builds:manage` | 双轨知识构建流水线、快照回滚、DTB 定时拉取 | `/api/v1/builds/*` | `admin`, `maintainer` |
| `retrieval:debug` | 按版本调试全文、向量、精确词及关联补充 | `/api/v1/retrieval/*` | `admin`, `maintainer` |
| `distill:manage` | 四路知识蒸馏审校、在线表单/YAML 编辑、批量批准入库 | `/api/v1/distillation/*` | `admin`, `maintainer` |
| `eval:manage` | 人工问答评测题集、准确率验收、点赞成功工单库 | `/api/v1/eval/*`, `/api/v1/tickets/*` | `admin`, `maintainer`, `eval_auditor` |
| `iam:grant_users` | 钉钉用户准入审批、角色分配与项目空间授权 | `/api/v1/iam/*` | `admin`, `maintainer` |
| `admin:platform` | 全局自定义角色、NPM Agent 注册、底层基础设施地址、改密 | `/api/v1/admin/*` | `admin` |

### 1.4 统一响应信封与标准错误码

所有非文件流与非 SSE 的 REST 接口统一返回如下 JSON 信封：

```json
{
  "code": "OK",
  "message": "success",
  "request_id": "req_01jfk9x2m8q4",
  "trace_id": "lf_tr_8829104a",
  "data": {}
}
```

分页列表统一在 `data` 内采用如下结构：

```json
{
  "items": [],
  "page": 1,
  "page_size": 10,
  "total": 128,
  "total_pages": 13
}
```

核心业务错误码定义如下：

| HTTP 状态码 | 业务 `code` | 触发场景与前端处理行为 |
| :--- | :--- | :--- |
| `401` | `AUTH_TOKEN_EXPIRED` | 登录态失效，前端跳转登录弹窗（钉钉 SSO 或管理员密码登录） |
| `403` | `IAM_PERMISSION_DENIED` | 当前角色缺少目标模块权限码或未被授予目标 `project_id` 访问权 |
| `403` | `IAM_USER_PENDING_GRANT` | 钉钉首次扫码用户处于待授权态，展示申请说明与管理员/维护者联系指引 |
| `409` | `BUILD_QUEUE_LOCKED` | 同一项目已有正在运行的构建或快照回滚任务（互斥队列保护） |
| `409` | `SKILL_NAME_CONFLICT` | 上传个人 `SKILL.md` 或 `.zip` 技能包同名冲突，前端弹出覆盖或改名确认框 |
| `412` | `CREDENTIAL_LLM_SK_MISSING` | 用户尚未在个人空间绑定 `LiteLLM SK`，拦截发送并引导打开个人 SK 配置弹窗 |
| `412` | `CREDENTIAL_DTB_KEY_MISSING` | 数仓项目执行在线取数时未绑定个人 `DTB Dev Key`（仅允许生成校验 SQL，禁用执行取数） |
| `422` | `SQL_VALIDATION_FAILED` | `validate_sql` 三重校验未通过（非只读 `SELECT`、三段表/字段不存在或缺失必选分区过滤） |
| `422` | `PROJECT_NO_WAREHOUSE_ZONE` | 在 `knowledge_only`（仅 A+C）项目上调用物理表取样或 DTB SQL 执行接口 |

## 2. 前后端 REST / SSE API 完整契约清单

### 2.1 认证、角色与钉钉准入模块 (`/api/v1/auth` & `/api/v1/iam`)

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/v1/auth/admin/login` | 公开 | 管理员账号密码登录。入参：`{ username, password }`；出参：`{ access_token, expires_in, user }` |
| `POST` | `/api/v1/auth/dingtalk/callback` | 公开 | 钉钉 SSO 授权码换签。入参：`{ auth_code, state }`；若未授权返回 `status: "pending"` |
| `POST` | `/api/v1/auth/logout` | 已登录 | 注销当前 JWT 会话并清理服务端在线凭证缓存 |
| `GET` | `/api/v1/auth/session` | 已登录 | 拉取当前登录用户资料、角色权限集合、已授权项目列表与凭据绑定状态（脱敏前缀） |
| `GET` | `/api/v1/iam/users` | `iam:grant_users` | 分页检索平台用户与待准入钉钉账号。查询参数：`status`, `role`, `project_id`, `search`, `page`, `page_size` |
| `POST` | `/api/v1/iam/dingtalk-grants` | `iam:grant_users` | 批准钉钉待准入用户或调整成员项目范围。入参：`{ user_id, role_id, authorized_projects[], status }` |
| `GET` | `/api/v1/iam/roles` | `iam:grant_users` | 获取内置角色与自定义角色列表及 `permissionCatalog` 权限目录 |
| `POST` | `/api/v1/iam/roles` | `admin:platform` | 创建自定义角色。入参：`{ id, name, description, permissions[] }` |
| `PUT` | `/api/v1/iam/roles/{role_id}` | `admin:platform` | 更新自定义角色名称、启停状态或权限码勾选（内置 `admin` 角色禁止移除 `admin:platform`） |

### 2.2 多项目空间与生命周期管理 (`/api/v1/projects`)

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/projects` | 已登录 | 返回当前用户有权访问的项目空间列表（含 `type: "warehouse" \| "knowledge_only"`, `neo4j_db`, `milvus_collection`, `git_head`, `b_table_count`） |
| `POST` | `/api/v1/projects` | `admin:platform` | 新建隔离项目空间。入参：`{ id, name, type, default_dialect, git_repo_url, dtb_pull_secret?, initial_members[] }`；由服务端按检索后端开通项目。PostgreSQL 校验扩展、角色及强制行级安全策略，过渡期兼容旧项目的独立图库与向量集合 |
| `PATCH` | `/api/v1/projects/{project_id}` | `admin:platform` | 修改项目名称、描述、默认方言（`Doris` / `Presto`）、归档/恢复状态或项目级 DTB 拉取密钥 |
| `PUT` | `/api/v1/projects/{project_id}/members` | `iam:grant_users` | 批量更新项目空间授权成员名单 |

### 2.3 个人工作空间、模型池、个人 Skill 与自助 SA (`/api/v1/me`)

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `PUT` | `/api/v1/me/credentials/litellm-sk` | `personal:workspace` | 加密绑定或更新个人 `LiteLLM SK` 与网关地址。入参：`{ base_url, api_key }`（落库 AES-GCM 加密，仅返回 `masked_key`） |
| `DELETE` | `/api/v1/me/credentials/litellm-sk` | `personal:workspace` | 解绑个人 `LiteLLM SK` |
| `PUT` | `/api/v1/me/credentials/dtb-dev-key` | `personal:workspace` | 加密绑定个人只读 `DTB Dev Key`。入参：`{ dev_key }` |
| `DELETE` | `/api/v1/me/credentials/dtb-dev-key` | `personal:workspace` | 解绑个人 `DTB Dev Key`（问数工作台自动降级为“仅生成校验 SQL”模式） |
| `POST` | `/api/v1/me/litellm/sync-models` | `personal:workspace` | 使用个人 `LiteLLM SK` 从网关拉取最新可用模型列表与协议兼容标签（`#claude` / `#codex` / 通用 OpenAI 协议） |
| `PUT` | `/api/v1/me/agent-model-bindings` | `personal:workspace` | 按单个 Agent 独立保存用户在问数框中勾选的模型池。入参：`{ agent_id, model_ids[] \| null }`（传 `null` 恢复继承管理员默认勾选） |
| `PUT` | `/api/v1/me/env-vars` | `personal:workspace` | 更新注入个人会话沙箱的环境变量列表。入参：`{ env_vars: [{ key, value, secret }] }` |
| `GET` | `/api/v1/me/skills` | `personal:workspace` | 获取个人 Skill 列表（含启停状态、文件树清单、`SKILL.md` 正文） |
| `POST` | `/api/v1/me/skills` | `personal:workspace` | 在线新建或表单创建个人 Skill。入参：`{ name, description, content, enabled }` |
| `POST` | `/api/v1/me/skills/upload` | `personal:workspace` | `multipart/form-data` 上传单文件 `SKILL.md`、多文件目录或 `.zip` 技能包。入参：`files[]`, `conflict_strategy: "error" \| "overwrite" \| "rename"`, `custom_name?` |
| `PATCH` | `/api/v1/me/skills/{skill_id}` | `personal:workspace` | 编辑个人 Skill 的 `SKILL.md` 内容、描述或切换 `enabled` 挂载开关 |
| `DELETE` | `/api/v1/me/skills/{skill_id}` | `personal:workspace` | 删除指定个人 Skill |
| `GET` | `/api/v1/me/service-accounts` | `personal:workspace` | 分页查看本人签发的项目级 MCP Service Account 列表（含 `allow_knowledge_contributions` 布尔能力标识） |
| `POST` | `/api/v1/me/service-accounts` | `personal:workspace` | 自助签发绑定项目的 MCP SA。入参：`{ project_id, name_suffix, scope, expires_days, allow_knowledge_contributions? }`（`allow_knowledge_contributions` 为可选严格布尔值，默认 `false`，已有旧 SA 不自动提权）；**仅创建响应一次性返回明文 `client_secret`** |
| `DELETE` | `/api/v1/me/service-accounts/{sa_id}` | `personal:workspace` | 吊销指定 MCP SA 凭据 |

### 2.4 智能问数对话、澄清挂起、SQL 微调与全量文件导出 (`/api/v1/chat`)

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/chat/sessions` | `ask:chat` | 分页查询当前项目下的问数会话列表。查询参数：`project_id`, `lifecycle: "active" \| "archived"`, `search`, `page`, `page_size` |
| `POST` | `/api/v1/chat/sessions` | `ask:chat` | 创建问数会话并按需预热 K8s 隔离 Agent Pod（自动挂载系统 `AGENTS.md`、项目检索 `SKILL.md` 与已启用的个人 Skill）。入参：`{ project_id, title?, agent_runner, model_id, dialect }` |
| `GET` | `/api/v1/chat/sessions/{session_id}` | `ask:chat` | 获取会话完整消息流、工具调用轨迹胶囊、挂起的澄清卡片、校验 SQL 与已执行查询结果元数据 |
| `PATCH` | `/api/v1/chat/sessions/{session_id}` | `ask:chat` | 会话重命名、归档（释放热 Pod 并持久化历史）、恢复激活或生成只读分享链接 |
| `DELETE` | `/api/v1/chat/sessions/{session_id}` | `ask:chat` | 永久删除会话及其沙箱临时结果文件 |
| `POST` | `/api/v1/chat/sessions/{session_id}/messages` | `ask:chat` | **SSE 流式对话主入口**。入参：`{ content, agent_runner, model_id, thinking_level: "off"\|"low"\|"medium"\|"high", dialect: "Doris"\|"Presto", attachments[], active_personal_skill_ids[] }` |
| `POST` | `/api/v1/chat/sessions/{session_id}/stop` | `ask:chat` | 中断当前正在流式生成的 Agent 推理轮次（保留已完成的检索轨迹并记录取消状态） |
| `POST` | `/api/v1/chat/sessions/{session_id}/clarifications/{clarification_id}/resolve` | `ask:chat` | 用户点选多口径澄清卡片后恢复 Agent 执行（SSE 流式返回校验 SQL 与取数确认卡片）。入参：`{ selected_option_key, custom_note? }` |
| `POST` | `/api/v1/chat/sessions/{session_id}/messages/{message_id}/revalidate-sql` | `ask:chat` | 用户在前端内联微调 SQL 后触发三重校验并更新待执行查询计划。入参：`{ sql, dialect }`；出参：`{ valid, checks: { syntax, catalog_schema, partition_filter }, normalized_sql, plan_summary }` |
| `POST` | `/api/v1/chat/sessions/{session_id}/messages/{message_id}/execute-query` | `ask:chat` | 用户点击“确认执行只读取数”后触发两步取数：使用个人 `DTB Dev Key` 执行查询并将全量结果落盘至工作区，由沙箱脚本生成统计摘要与前 N 行预览。出参：`{ query_exec_id, row_count, elapsed_ms, ai_summary, columns[], preview_rows[], export_formats: ["xlsx","csv","json"] }` |
| `GET` | `/api/v1/chat/queries/{query_exec_id}/export` | `ask:chat` | 下载工作区落盘的全量查询结果文件。查询参数：`format=xlsx\|csv\|json`；自动写入取数合规审计台账 |
| `POST` | `/api/v1/chat/sessions/{session_id}/corrections` | `ask:chat` | 会话内就地提交口径纠错提案（进入蒸馏通道 ③ 待审队列，并触发平台 SK 生成 C 区 YAML 补丁初稿）。入参：`{ message_id, target_entity_ref?, reason, expected_definition }` |
| `POST` | `/api/v1/chat/sessions/{session_id}/messages/{message_id}/upvote-ticket` | `ask:chat` | 一键点赞收录本轮“问题 + 审定口径 + 校验 SQL”至历史成功工单库 |

#### SSE 事件流帧结构约定 (`/api/v1/chat/sessions/{session_id}/messages`)

```text
event: session.ready
data: {"session_id":"sess_01jf8m2k9x7q","pod_status":"ready","langfuse_trace_id":"lf_tr_991a"}

event: tool.call
data: {"call_id":"tc_01","tool":"search_knowledge","args":{"query":"安卓端 承运人 净出票量 净销售额"}}

event: tool.result
data: {"call_id":"tc_01","tool":"search_knowledge","elapsed_ms":164,"summary":"C/A/B 联合命中 4 条高置信证据","citations":[{"id":"cite-c-sales","zone":"C","ref":"metric:air__net_sales_amt"}]}

event: hitl.clarification
data: {"clarification_id":"clar_01","question":"物理表中存在两个“承运人”字段，请点选本次统计口径","scope":"current_turn_only","options":[{"key":"plating_carrier","title":"出票承运人 plating_carrier","badge":"财务/销售审定默认","description":"按机票票证签发航司归属统计","evidence_ref":"quick_base/air/航空出票与销售额口径规范.md#L15"},{"key":"main_carrier","title":"主飞承运人 main_carrier","badge":"航线运力口径","description":"按实际执飞航司归属统计","evidence_ref":"quick_base/air/航空出票与销售额口径规范.md#L16"}]}

event: sql.validated
data: {"message_id":"msg_09","dialect":"Doris","sql":"SELECT ...","checks":{"syntax":true,"catalog_schema":true,"partition_filter":true},"ready_to_execute":true}

event: gap.reported
data: {"gap_id":"GAP-24","missing_terms":["代码共享航段联运分摊毛利"],"message":"A/B/C 区缺少对应计算公式，已自动登记缺口，拒绝猜测编造 SQL"}

event: message.delta
data: {"delta":"根据 A 区《航空出票与销售额口径规范》与 C 区审定指标..."}

event: run.completed
data: {"message_id":"msg_09","token_usage":{"input":3420,"output":618}}
```

### 2.5 A/B/C 三区知识资产与血缘中心 (`/api/v1/knowledge`)

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/knowledge/{project_id}/zone-a/tree` | `knowledge:assets` | 获取 A 区多级业务文档目录树与五态统计（`synced`, `migrating`, `verify_warning`, `pending`, `failed`） |
| `POST` | `/api/v1/knowledge/{project_id}/zone-a/documents` | `knowledge:assets` | 上传或更新 A 区 Markdown/PDF/Word 业务规范文档，自动入队双模型（生成+校验）结构化切片任务 |
| `GET` | `/api/v1/knowledge/{project_id}/zone-a/documents/{doc_id}` | `knowledge:assets` | 读取 A 区文档原文（带行号与章节锚点）与右侧双模型提取的结构化规则对照视图 |
| `GET` | `/api/v1/knowledge/{project_id}/zone-a/migration-tasks` | `knowledge:assets` | 分页查看 A 区双模型结构化迁移任务流水与校验差异详情 |
| `POST` | `/api/v1/knowledge/{project_id}/zone-a/migration-tasks/{task_id}/retry` | `knowledge:assets` | 重新触发指定文档的双模型生成与交叉校验 |
| `GET` | `/api/v1/knowledge/{project_id}/zone-b/catalog-tree` | `knowledge:assets` | 获取 B 区 `catalog.database.table` 三段式物理表目录树及分层标签（DWS/DWD/DIM/ADS） |
| `GET` | `/api/v1/knowledge/{project_id}/zone-b/tables/{table_fqn}` | `knowledge:assets` | 获取单表 B1（`*.ossie.yaml` 表结构与低基数枚举内联）、B2（`lineage.json` 上下游表与字段级血缘）、B3（`etl_task.sql` 调度加工逻辑）三件套详情 |
| `GET` | `/api/v1/knowledge/{project_id}/zone-b/tables/{table_fqn}/lineage-graph` | `knowledge:assets` | 查询指定表或具体字段的上游/下游多跳字段级血缘拓扑节点与边集 |
| `GET` | `/api/v1/knowledge/{project_id}/zone-c/files` | `knowledge:assets` | 获取 C 区 Git 多目录 YAML 文件树（`ontology/`, `semantic/`, `mappings/`, `overrides/`, 规范模板 `templates/`） |
| `GET` | `/api/v1/knowledge/{project_id}/zone-c/entities` | `knowledge:assets` | 分页检索[本体、映射与指标](c_zone/README.md)台账，按稳定引用定位绑定、数据集与关联，纯知识项目无物理映射 |
| `PUT` | `/api/v1/knowledge/{project_id}/zone-c/files` | `knowledge:assets` | 在线保存或新建 C 区 YAML 文件（执行 Schema 与跨文件校验，仅按服务端已批准的内容提交 Git）。入参：`{ file_path, yaml_content, commit_message }` |
| `GET` | `/api/v1/knowledge/{project_id}/export/ossie` | `knowledge:assets` | 按固定的 Apache Ossie 目标版本校验并导出当前发布，报告无法表示的内容 |

### 2.6 双轨知识构建与 DTB 定时拉取 (`/api/v1/builds`)

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/builds/{project_id}/jobs` | `builds:manage` | 分页获取构建任务历史、当前互斥锁状态以及生效中的快照版本号 |
| `POST` | `/api/v1/builds/{project_id}/jobs` | `builds:manage` | 触发知识构建流水线（源目录文件哈希增量构建或全量重建候选索引）。入参：`{ mode: "incremental" \| "full", trigger_reason }` |
| `POST` | `/api/v1/builds/{project_id}/snapshots/{snapshot_id}/rollback` | `builds:manage` | 核验历史版本及当前禁用策略后，原子切回当前项目的发布指针 |
| `GET` | `/api/v1/builds/{project_id}/dtb-pull` | `builds:manage` | 获取 B 区 DTB 元数据/血缘定时拉取 Cron 配置与历史拉取批次记录 |
| `PUT` | `/api/v1/builds/{project_id}/dtb-pull/config` | `builds:manage` | 更新 DTB 定时同步配置。入参：`{ enabled, cron_expr, catalog_whitelist[], include_lineage, sync_dim_index }` |
| `POST` | `/api/v1/builds/{project_id}/dtb-pull/trigger` | `builds:manage` | 立即手动触发一次 DTB 元数据快照拉取（拉取变更后按配置自动串接增量构建） |

**差异读视图设计**　`dtb-pull` 区分采集结果、完整性和候选批次。`jobs` 可按作业定位 [BZoneDiffReport](../docs/snapshot-alignment.md)，建议通过可选的 `job_id / risk / cursor` 读取报告摘要与分页条目。只有完整、可比的批次才有删除差异。隔离与执行准入按当前权限、绑定证明及即时禁用集复核，回滚也适用。S11 在修订证据中记录对齐来源，不改工具签名。

### 2.7 版本化混合检索调试台 (`/api/v1/retrieval`)

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/v1/retrieval/{project_id}/debug-search` | `retrieval:debug` | 在线调试四路融合检索并输出分路召回得分与 Rerank 重排明细。入参：`{ query, channels: ["c_graph","neo4j_bm25","milvus_vector","dim_values"], top_k, rerank_enabled }`；出参包含每条命中项的原始路得分、Rerank 分、图谱一跳关联路径及原文片段 |

**ADR 0002 过渡约定**　上表通道名为已合入基线。#102 兼容旧请求，新增 lexical、vector、exact 等后端无关通道，真实算法与降级原因在 REST 调试台展示。项目旧存储字段按历史后端兼容。目标契约见[接口归属表](../docs/specs/contracts.md)。MCP 输入输出保持不变，历史证据按固定发布、真实路径与获准锚点回读。

### 2.8 四路知识蒸馏审校与在线编辑模块 (`/api/v1/distillation`)

下表是按 `{channel}` 分流的目标契约。#32 已合入的统一审校队列使用 `source` 筛选和 `items/{proposal_id}` 子路由，实际路径见[接口归属表](../docs/specs/contracts.md)。通道入口与队列共用修订和裁决，未实施的入口以开发时 OpenAPI 评审为准。四路来源如下。
- `conversation`：通道 ① 对话自主演化沉淀
- `coldstart`：通道 ② 历史 SQL 冷启动发现
- `correction`：通道 ③ 用户就地纠错提案
- `gaps`：通道 ④ 在线问数 MCP 自动上报知识缺口

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/distillation/{project_id}/{channel}/items` | `distill:manage` | 分页查询指定通道的提案/缺口列表。查询参数：`status: "all"\|"pending"\|"open"\|"approved"\|"rejected"`, `layer: "concept"\|"metric"`, `search`, `page`, `page_size` |
| `POST` | `/api/v1/distillation/{project_id}/coldstart/scan` | `distill:manage` | 上传或抽取历史高频查询 SQL 批次，使用平台 SK 聚类挖掘高频隐式概念与派生指标草案 |
| `POST` | `/api/v1/distillation/{project_id}/conversation/extract` | `distill:manage` | 对近期完成澄清或追问修正的对话 Trace 执行平台 SK 增量蒸馏扫描 |
| `PATCH` | `/api/v1/distillation/{project_id}/{channel}/items/{item_id}/draft` | `distill:manage` | 保存同一份多文件修订，表单和 YAML 共用下方输入。分页后可恢复 |
| `POST` | `/api/v1/distillation/{project_id}/{channel}/items/{item_id}/re-reason` | `distill:manage` | 携带 `expert_hint` 和预期修订，平台凭据按固定版本补证。返回预览，采纳后创建新修订 |
| `POST` | `/api/v1/distillation/{project_id}/{channel}/items/{item_id}/reset-draft` | `distill:manage` | 按预期修订恢复初稿内容，创建新修订并保留历史 |
| `POST` | `/api/v1/distillation/{project_id}/{channel}/items/{item_id}/decision` | `distill:manage` | 对已保存的整份修订裁决。核对预期修订，批准还须核对清单摘要。禁止在批准请求中临时替换文件 |
| `POST` | `/api/v1/distillation/{project_id}/{channel}/batch-decision` | `distill:manage` | 每项携带标识和单条裁决所需的版本条件，逐项返回成功、冲突或阻塞原因 |
| `POST` | `/api/v1/distillation/{project_id}/{channel}/items/{item_id}/reopen` | `distill:manage` | 重开后产生待审新修订，保留历史裁决 |

#### 多文件草稿与批准条件

按 [S11 输入模型](../backend/src/semantica_agent/modules/distillation/usecases.py)核对。旧单文件示意中的物理表列应归 Mapping，不能嵌在指标中。

| 输入 | 校验 |
| --- | --- |
| `PatchDraftRequest.expected_revision` | 必填。更新文件时 `files[]` 提供本修订完整变更集，省略时沿用已有文件。修改澄清也递增修订 |
| `files[]` 每项 | `file_path`、`operation`（现有 `create` 或 `update`）、`yaml_content` 或 `structured_doc`。两种表示同时提供时必须一致。服务端核对基线并计算摘要 |
| `DecideProposalRequest` | `action` 取 `approve` 或 `reject`，携带 `expected_revision`、可选 `comment`。批准必须带 `expected_manifest_sha256`。旧修订或摘要冲突返回 409 |

按[跨文件设计](cross_file_knowledge_and_distillation_design.md)补齐修订级依据与待核对项。必要项未决时服务端拒绝批准。批准后由 S06 异步提交 Git，S11 记录提交并登记 S07 构建。仅发布成功后在线可见。删除、冲突详情和批量参数扩展随实施同步 OpenAPI 和前端类型。

### 2.9 效果评估题集与点赞历史成功工单库 (`/api/v1/eval` & `/api/v1/tickets`)

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/eval/{project_id}/cases` | `eval:manage` | 分页查询人工问答评测基准题集（含标准问题、期望命中 A/B/C 证据、金标 SQL 及预期结果特征） |
| `POST` | `/api/v1/eval/{project_id}/cases` | `eval:manage` | 新增或批量导入评测用例 |
| `PUT` | `/api/v1/eval/{project_id}/cases/{case_id}` | `eval:manage` | 编辑评测用例金标口径或启停状态 |
| `POST` | `/api/v1/eval/{project_id}/runs` | `eval:manage` | 发起批量回归评测任务。入参：`{ agent_runner, model_id, case_ids[]? }`；输出证据召回率（Recall@K）、口径澄清准确率与 SQL 结果一致率 |
| `GET` | `/api/v1/eval/{project_id}/runs/{run_id}` | `eval:manage` | 查看单次评测报告明细与失败用例逐题对比 Diff |
| `GET` | `/api/v1/tickets/{project_id}` | `eval:manage` | 分页检索用户点赞收录的历史成功工单库（支持作为 Few-Shot 相似案例被 `search_knowledge` 召回） |
| `POST` | `/api/v1/tickets/{project_id}/{ticket_id}/promote-to-eval` | `eval:manage` | 将高质量点赞工单一键转化为正式评测基准题 |
| `DELETE` | `/api/v1/tickets/{project_id}/{ticket_id}` | `eval:manage` | 从成功工单库移除过期口径工单 |

### 2.10 平台全局管理、基础设施与合规审计台账 (`/api/v1/admin`)

| 方法 | 路径 | 权限码 | 功能描述与核心入参/出参 |
| :--- | :--- | :--- | :--- |
| `PUT` | `/api/v1/admin/password` | `admin:platform` | 修改系统管理员本地登录密码。入参：`{ old_password, new_password }` |
| `PUT` | `/api/v1/admin/platform-sk` | `admin:platform` | 配置后台蒸馏与 A 区双模型迁移专用的平台管理员 `Platform SK`、网关地址与默认蒸馏/校验模型 |
| `GET` | `/api/v1/admin/agent-runners` | `admin:platform` | 获取平台注册的通用 Agent 运行器列表（内置 `pi`, `claude code`, `codex` 及动态注册的自定义 NPM Agent 包） |
| `POST` | `/api/v1/admin/agent-runners` | `admin:platform` | 动态注册新的 NPM Agent CLI 包并指定协议兼容族与默认勾选模型池 |
| `PATCH` | `/api/v1/admin/agent-runners/{agent_id}` | `admin:platform` | 升级 Agent NPM 版本号、启停状态或修改管理员默认推荐模型勾选集 |
| `POST` | `/api/v1/admin/litellm/models/{model_id}/probe` | `admin:platform` | 向网关发送轻量实测探测请求，自动校准模型视觉输入（Vision）与思考强度档位支持能力 |
| `GET` | `/api/v1/admin/infra/services` | `admin:platform` | 获取底层基础设施列表（`Embedding`, `Rerank`, `Langfuse` 及按后端启用的检索健康项）地址、参数摘要、脱敏凭据与健康延迟状态（对应设置页 Tab ⑤） |
| `PUT` | `/api/v1/admin/infra/services/{service_id}` | `admin:platform` | 修改指定基础设施的连接 Endpoint、索引参数与访问密钥 |
| `POST` | `/api/v1/admin/infra/services/{service_id}/healthcheck` | `admin:platform` | 触发单个底层服务连通性与读写延迟实测探测 |
| `GET` | `/api/v1/admin/audit-logs` | `admin:platform` | 分页检索全平台「在线取数执行/下载」与「IAM 权限变更」双类合规审计台账（对应设置页 Tab ⑥）。查询参数：`category: "all"\|"query"\|"iam"`, `project_id`, `actor`, `search`, `page`, `page_size` |
| `GET` | `/api/v1/admin/audit-logs/export` | `admin:platform` | 导出合规审计台账 CSV 报表 |

## 3. MCP Server 工具集完整契约清单 (`/mcp/{project_id}`)

Semantica DataAgent 不定制魔改通用 Agent 内核，而是将全部数仓知识检索、血缘追踪、口径澄清、SQL 语法/元数据/分区三重校验、安全只读取数与缺口上报能力封装为标准 **MCP (Model Context Protocol) Streamable HTTP 服务**。在线 `TurnSession` 与外部 `McpSession` 共用工具 1–10，名称、入参和行为保持兼容。按 [ADR 0003](../docs/adr/0003-mcp-knowledge-contributions.md)，外部反馈扩展至第 13 项，另设单独授权的第 14 项交互回传。`tools/list` 按授权展示，`tools/call` 逐次独立判权。在线调用工具 11–14 返回 `TOOL_UNAVAILABLE`。

### 3.1 MCP 工具全景与项目类型可用性矩阵

| 序号 | MCP 工具名 (`name`) | 职责分类 | `warehouse` (A+B+C 数仓项目) | `knowledge_only` (仅 A+C 知识项目) | 幂等/副作用属性 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `search_knowledge` | 四路融合知识检索 | 支持（C + A + B + 成功工单） | 支持（仅 C + A + 成功工单） | 只读幂等 |
| 2 | `read_knowledge_doc` | 读取 A 区章节或 C 区单资产和专题章节 | 支持 | 支持 | 只读幂等 |
| 3 | `describe_tables` | 读取 B1 物理表 Schema、分区键与 C 区映射 | 支持 | 禁用（返回 `PROJECT_NO_WAREHOUSE_ZONE`） | 只读幂等 |
| 4 | `lookup_dim_values` | 检索维度枚举值及业务词转物理码值 | 支持（B1 内联 + 同版授权维值索引） | 仅检索 C 区概念同义词表 | 只读幂等 |
| 5 | `trace_lineage` | 查询 B2/B3 表级与字段级上下游加工血缘 | 支持 | 禁用 | 只读幂等 |
| 6 | `sample_table_data` | 最新分区小样本数据探查（`LIMIT <= 20`） | 支持（透传个人 `DTB Dev Key`） | 禁用 | 只读（记入审计） |
| 7 | `request_clarification` | 多口径歧义挂起并发起用户点选澄清卡片 | 支持 | 支持 | 会话挂起交互 |
| 8 | `validate_sql` | `sqlglot` 语法 + 三段表字段 + 分区过滤三重校验 | 支持（`Doris` / `Presto`） | 禁用 | 只读幂等 |
| 9 | `execute_query` | 执行已校验只读 SQL 并将全量结果落盘至工作区文件 | 支持（需用户确认 + 个人 `DTB Dev Key`） | 禁用 | 只读取数（记入合规台账） |
| 10 | `report_knowledge_gap` | 确认缺失项并登记待补证缺口 | 支持（入通道 ④ 待审队列） | 支持（入通道 ④ 待审队列） | 写入待审缺口记录 |
| 11 | `submit_knowledge_correction` | 纠正已发布概念或指标 | 支持 | 禁传候选表 | 登记至 `correction`，人工审校 |
| 12 | `submit_knowledge_supplement` | 主动补充知识 | 支持 | 禁止映射和候选表 | 登记至 `gaps`，人工审校 |
| 13 | `get_feedback_status` | 查询本人 MCP 回执 | 支持 | 支持 | 纯只读，无需首搜 |
| 14 | `submit_completed_interaction` | 回传本轮交互 | 支持 | 支持 | 单独授权，按轮次和版本去重 |

扩展项要求有效的本人项目 SA、当前项目授权和 `ask:chat`。工具 11、12 另须用户签发 SA 时勾选 `allow_knowledge_contributions`，且维护者在项目治理中开启演化策略 `allow_mcp_knowledge_contributions`。两项均为布尔值，默认 `false`，旧 SA 无新增写权限。任一关闭时隐藏并拒绝两项提交，不影响工具 10。工具 13 仅要求有效项目 SA 与当前 `ask:chat` 权限（不要求勾选 `allow_knowledge_contributions`），因此旧 SA 与项目关闭主动贡献后仍可查询本人历史缺口与反馈回执。

外部会话从 `initialize.result.instructions` 读取协作指引，再按 `tools/list` 选择工具。A 区冻结后，工具 1 仅检索获准的 B、C 区证据，工具 2 仅精读已发布的 C 区知识，禁止通过显式分区、旧锚点或工单恢复已冻结内容。

用户须在签发本人项目 SA 时开启 `allow_interaction_upload`，维护者也须在项目演化策略中开启同名开关。两处均默认关闭。该权限与主动贡献相互独立。仅在本地轮次结束、告知用途并取得用户对本轮的明确同意后，由获授权客户端调用 `submit_completed_interaction`。回传前去除凭据、会话令牌、敏感标识、内部推理和原始结果表。未授权或工具缺失时跳过，不影响问答和反馈，不得把对话或 SQL 塞入建议字段。

### 3.2 各 MCP 工具 JSON Schema 详细契约

#### 工具 1：`search_knowledge`（四路混合知识与案例检索）

- **用途**：收到任何业务指标、口径、表结构或取数提问时的**首调必选工具**。在本轮固定发布中检索已发布 C 区知识和获准 B 区表摘要。仅在 A 区冻结前，才可能附带获准的 A 区原文或历史工单。
- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["query"],
  "properties": {
    "query": {
      "type": "string",
      "description": "提炼后的核心检索词，建议同时包含业务指标名、筛选维度与统计主体，例如：'安卓端 承运人 净出票量 净销售额'"
    },
    "zones": {
      "type": "array",
      "items": { "type": "string", "enum": ["C", "A", "B", "TICKETS"] },
      "default": ["C", "A", "B", "TICKETS"],
      "description": "限定检索的知识分区；仅 A+C 项目会自动忽略 B 区"
    },
    "top_k": {
      "type": "integer",
      "minimum": 1,
      "maximum": 20,
      "default": 8
    }
  }
}
```

- **`outputSchema` 核心结构**：

```json
{
  "project_id": "default",
  "project_type": "warehouse",
  "c_zone_hits": [
    {
      "entity_ref": "metric:air__net_sales_amt",
      "entity_kind": "MetricDefinition",
      "display_name": "净销售额",
      "description": "出票票面金额扣除退票金额，不含机场建设费与燃油附加费",
      "source_path": "c_zone/semantic_models/air_sales.semantic_model.yaml",
      "anchor": "metric:air__net_sales_amt",
      "start_line": null,
      "end_line": null,
      "dialect_expressions": { "doris": "ROUND(SUM(net_sales_amt), 2)" },
      "required_filters": ["day_num 分区必选"],
      "base_table_refs": ["hive.air_dw.dws_air_ticket_sales_1d"],
      "rerank_score": 0.97
    }
  ],
  "ambiguity_candidates": [
    {
      "term": "承运人",
      "candidates": [
        { "entity_ref": "concept:air__plating_carrier", "column": "plating_carrier", "display_name": "出票承运人", "is_default_for": "财务/销售结算口径" },
        { "entity_ref": "concept:air__main_carrier", "column": "main_carrier", "display_name": "主飞承运人", "is_default_for": "航线实际执飞运力口径" }
      ]
    }
  ],
  "a_zone_chunks": [
    {
      "doc_id": "adoc-1",
      "file_path": "quick_base/air/航空出票与销售额口径规范.md",
      "anchor": "s1",
      "line_range": "L12-L24",
      "snippet": "第十五条：财务及销售看板统计承运人默认采用出票承运人(plating_carrier)；航线运力分析采用主飞承运人(main_carrier)。",
      "rerank_score": 0.94
    }
  ],
  "b_zone_tables": [
    {
      "table_fqn": "hive.air_dw.dws_air_ticket_sales_1d",
      "layer": "DWS",
      "grain": "每日·承运人·终端类型·舱位汇总",
      "partition_columns": ["day_num"],
      "score": 0.91
    }
  ],
  "similar_tickets": [
    {
      "ticket_id": "TKT-108",
      "question": "上月 iOS 端前十大出票航司净销售额",
      "verified_dialect": "Doris",
      "verified_sql": "SELECT plating_carrier, ROUND(SUM(net_sales_amt), 2) ..."
    }
  ]
}
```

#### 工具 2：`read_knowledge_doc`（精读 A 区章节、C 区单资产和专题）

- **用途**：传入当前固定发布已登记的路径和锚点。C 区将 `source_path` 原样传给 `path`。YAML 仅返回单资产，唯一目标可以省略锚点，禁止行号。专题按章节锚点和章内行号精读，行号从 1 开始含首尾。省略锚点和范围只读整篇可见且未超预算的全文。服务端在 `references` 中返回新登记的目标。整篇专题引用仅列首章定位和 `section_count`，获准后可按需读取 `p1` 至 `pN`（N 为本版章节数）。单章搜索仅登记该章锚点。仅摘要的命中四项定位字段均为空。Web 每轮和 CLI 每会话各累计 32768 个 C 区字符，搜索不重置。详见[公共契约](../docs/specs/contracts.md)。
- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["zone", "path"],
  "properties": {
    "zone": { "type": "string", "enum": ["A", "C"] },
    "path": { "type": "string", "description": "例如 'quick_base/air/航空出票与销售额口径规范.md' 或 'c_zone/semantic_models/air_order.semantic_model.yaml'" },
    "anchor": { "type": "string", "description": "资产稳定 ref 或章节锚点，如 'metric:air__gmv'、'p1'、's1'" },
    "start_line": { "type": "integer", "minimum": 1 },
    "end_line": { "type": "integer", "minimum": 1 }
  }
}
```

#### 工具 3：`describe_tables`（读取 B1 物理表精确定义与 C 区语义绑定）

- **用途**：编写任何 SQL 前，核实三段式表名（`catalog.database.table`）的完整字段列表、数据类型、分区列约束、表粒度（防关联膨胀）及低基数内联枚举值。
- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["table_fqns"],
  "properties": {
    "table_fqns": {
      "type": "array",
      "minItems": 1,
      "maxItems": 10,
      "items": { "type": "string" },
      "description": "三段式物理表全限定名数组，如 ['hive.air_dw.dws_air_ticket_sales_1d']"
    }
  }
}
```

- **`outputSchema` 核心字段**：每张表返回 `table_fqn`、`comment`、`grain`、`partition_columns[]`（含格式说明如 `YYYYMMDD` 与必选标记）、`columns[{ name, data_type, comment, inline_enum_values?, mapped_c_refs[] }]` 以及 `recommended_join_keys[]`。

#### 工具 4：`lookup_dim_values`（维度枚举值归一化映射）

- **用途**：严禁凭猜测在 SQL `WHERE` 子句硬编码中文或大小写不明的字符串（如把“安卓”猜成 `'Android'` 或 `'安卓'`）。调用本工具检索 B1 内联低基数枚举或同版授权维值索引，获取精确物理码值。
- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["keyword"],
  "properties": {
    "keyword": { "type": "string", "description": "用户提问中的自然语言维度词，如 '安卓'、'国航'、'国际航线'" },
    "table_fqn": { "type": "string", "description": "可选限定物理事实表或维表名" },
    "column_name": { "type": "string", "description": "可选限定字段名，如 'os_type' 或 'plating_carrier'" },
    "top_k": { "type": "integer", "default": 10 }
  }
}
```

- **`outputSchema` 示例**：

```json
{
  "matches": [
    {
      "table_fqn": "hive.air_dw.dws_air_ticket_sales_1d",
      "column_name": "os_type",
      "physical_value": "android",
      "display_label": "安卓客户端 (Android App)",
      "source": "b1_inline_enum",
      "confidence": 1.0
    }
  ]
}
```

#### 工具 5：`trace_lineage`（B2/B3 表级与字段级加工血缘追踪）

- **用途**：回答“某指标/字段是怎么加工出来的”“上游依赖哪张 DWD/ODS 表”“每天几点产出”或排查数据异常时调用。
- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["table_fqn"],
  "properties": {
    "table_fqn": { "type": "string" },
    "column_name": { "type": "string", "description": "可选：指定具体字段名以精确追踪字段级转换表达式" },
    "direction": { "type": "string", "enum": ["upstream", "downstream", "both"], "default": "upstream" },
    "depth": { "type": "integer", "minimum": 1, "maximum": 5, "default": 2 },
    "include_etl_sql": { "type": "boolean", "default": true, "description": "是否附带 B3 etl_task.sql 中的核心加工 SQL 片段与调度 Cron" }
  }
}
```

#### 工具 6：`sample_table_data`（最新分区安全只读探查取样）

- **用途**：当字段格式（如日期字符串格式、复合 JSON 字段结构）在元数据中不够直观时，自动附加最新分区过滤执行 `LIMIT <= 20` 的只读探查。
- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["table_fqn"],
  "properties": {
    "table_fqn": { "type": "string" },
    "columns": { "type": "array", "items": { "type": "string" }, "maxItems": 15 },
    "limit": { "type": "integer", "minimum": 1, "maximum": 20, "default": 5 }
  }
}
```

#### 工具 7：`request_clarification`（多口径歧义挂起与结构化澄清卡片）

- **用途**：当检索发现同一业务词映射多个互斥物理字段/指标（例如“承运人”同时对应 `plating_carrier` 与 `main_carrier`，“销售额”同时对应含税 GMV 与剔税净销售额）且用户未明确指定时，**必须调用此工具挂起当前轮次**，向前端渲染可点选的证据澄清卡片。
- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["question", "options"],
  "properties": {
    "question": { "type": "string", "description": "简明扼要的口径澄清问题标题" },
    "options": {
      "type": "array",
      "minItems": 2,
      "maxItems": 5,
      "items": {
        "type": "object",
        "required": ["key", "title", "description", "evidence_ref"],
        "properties": {
          "key": { "type": "string", "description": "选项唯一标识，如字段名或实体 ref" },
          "title": { "type": "string", "description": "展示标题，如 '出票承运人 plating_carrier'" },
          "badge": { "type": "string", "description": "可选业务场景标签，如 '财务/销售审定默认'" },
          "description": { "type": "string", "description": "该口径的计算边界说明" },
          "evidence_ref": { "type": "string", "description": "A 区或 C 区出处引用，如 '航空出票与销售额口径规范.md#L15'" }
        }
      }
    }
  }
}
```

#### 工具 8：`validate_sql`（三重静态与元数据护栏校验）

- **用途**：在向用户展示 SQL 或发起 `execute_query` 前**强制调用**。任何未经 `validate_sql` 返回 `valid: true` 的 SQL 严禁输出为定稿或执行。
- **三重校验机制**：
  1. `syntax_readonly`：基于 `sqlglot` 按目标方言（`Doris` / `Presto`）解析 AST，拦截一切 `INSERT/UPDATE/DELETE/DROP/ALTER` 等非只读语句及方言不兼容函数。
  2. `catalog_schema`：逐一核对 AST 中引用的三段式表名（`catalog.db.table`）与所有字段名在当前项目 B1 元数据中真实存在。按同一发布的 Mapping 核对必要条件、完整关联键、分区对齐、基数证明和聚合粒度。粒度失败在既有 `errors` 说明 `fanout_grain_check`，该项不通过。
  3. `partition_filter`：核对分区大表（如含 `day_num` / `month_num` / `dt` 的事实表）是否在 `WHERE` 子句中包含有效的分区裁剪谓词，防止全表扫描事故。
- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["sql", "dialect"],
  "properties": {
    "sql": { "type": "string" },
    "dialect": { "type": "string", "enum": ["Doris", "Presto"] }
  }
}
```

- **`outputSchema`**：

```json
{
  "valid": true,
  "dialect": "Doris",
  "normalized_sql": "SELECT ...",
  "checks": {
    "syntax_readonly": { "passed": true, "detail": "sqlglot Doris AST 解析通过，纯只读 SELECT" },
    "catalog_schema": { "passed": true, "tables_verified": ["hive.air_dw.dws_air_ticket_sales_1d"], "missing_objects": [] },
    "partition_filter": { "passed": true, "partitions_pruned": ["day_num BETWEEN '20261101' AND '20261130'"] }
  },
  "errors": []
}
```

#### 工具 9：`execute_query`（两步确认只读取数与全量结果文件落盘）

- **用途**：仅在 `validate_sql` 通过且获得用户确认（或处于已授权取数流）后调用。使用调用者绑定的个人 `DTB Dev Key` 执行只读查询。
- **核心架构约束（防上下文爆炸）**：完整查询结果集由 MCP 执行网关**直接流式落盘至会话沙箱工作区文件**（`/workspace/results/<query_exec_id>.csv` 与 `.parquet`，同时支持前端一键下载完整 `.xlsx` / `.csv` / `.json`）。工具返回值仅包含落盘文件路径、总行数、列类型与前 20 行极简样本，Agent 如需对数千/数万行全量结果做统计分组、集中度（如 CR3）或异常检测，必须在沙箱中运行 Python 分析脚本读取该本地结果文件，严禁把全量原始行塞入 LLM 上下文。
- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["sql", "dialect"],
  "properties": {
    "sql": { "type": "string", "description": "必须已通过 validate_sql 校验的只读 SQL" },
    "dialect": { "type": "string", "enum": ["Doris", "Presto"] },
    "export_filename_stem": { "type": "string", "description": "用于生成用户下载文件名的语义前缀，如 'android_top5_carriers_nov'" }
  }
}
```

- **`outputSchema`**：

```json
{
  "query_exec_id": "qexec_20261212_8841a",
  "status": "succeeded",
  "elapsed_ms": 412,
  "total_rows": 5,
  "workspace_result_csv": "/workspace/results/qexec_20261212_8841a.csv",
  "workspace_result_parquet": "/workspace/results/qexec_20261212_8841a.parquet",
  "columns": [
    { "name": "carrier_code", "type": "VARCHAR" },
    { "name": "net_ticket_cnt", "type": "BIGINT" },
    { "name": "net_sales_amt", "type": "DECIMAL(18,2)" }
  ],
  "preview_rows": [
    { "carrier_code": "CA (中国国航)", "net_ticket_cnt": 1352700, "net_sales_amt": 1148620400.00 }
  ],
  "audit_log_id": "aud_q_90214"
}
```

#### 工具 10：`report_knowledge_gap`（确认后登记缺失项）

核对检索、原文和必要的表结构后仍缺少必要定义或物理映射时，展示脱敏后的原问题、缺失条件和已查范围，经用户确认后再提交。单次无命中、权限不足、检索失败和仅不可取数均不足以证明缺失。仅登记缺口，不自动起草文件。收到 `gap_id` 或 `gap.reported` 后禁止重复提交，停止本轮 SQL 编写、校验和执行。本人凭 `item_id=gap_id` 查询进度。

- **`inputSchema`**：

```json
{
  "type": "object",
  "required": ["user_question", "missing_concepts", "searched_scope"],
  "properties": {
    "user_question": { "type": "string", "description": "触发缺口的原始用户问题" },
    "missing_concepts": {
      "type": "array",
      "minItems": 1,
      "items": { "type": "string" },
      "description": "缺失口径定义或物理映射的具体术语/指标列表"
    },
    "searched_scope": {
      "type": "string",
      "description": "已检索过的表名、文档与关键词摘要，便于数据工程师复核"
    },
    "candidate_b_tables": {
      "type": "array",
      "items": { "type": "string" },
      "description": "可选：已检索到可能相关但无法确认口径的候选 B 区物理表"
    }
  }
}
```

- **`outputSchema`**：

```json
{
  "gap_id": "GAP-25",
  "channel": "gaps",
  "status": "pending_triage",
  "auto_draft_triggered": false,
  "user_facing_notice": "已登记至知识缺口队列 GAP-25，待知识维护者审校。请新建 MCP 会话继续后续问题。"
}
```

#### 工具 11：`submit_knowledge_correction`

```json
{
  "name": "submit_knowledge_correction",
  "description": "用户明确修正已发布概念或指标时，先 search_knowledge，将本次命中的 concept: 或 metric: 标识原样填入 target_entity_ref。用 question 记录触发问题，reason 对照原回答、已发布口径和用户指出的错误，expected_definition 仅写用户确认的修正，scope_context 写适用范围。缺少关键条件先追问。展示脱敏建议并获用户明确确认后提交。返回本人 receipt_id 和状态，须经人工审校。新登记后取数须重验 SQL 并重新确认。",
  "inputSchema": {
    "type": "object",
    "additionalProperties": false,
    "required": [
      "target_entity_ref",
      "reason",
      "expected_definition"
    ],
    "properties": {
      "target_entity_ref": {
        "type": "string",
        "minLength": 1,
        "maxLength": 160,
        "pattern": "^(concept|metric):[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$",
        "description": "本次知识检索实际返回的稳定资产标识。"
      },
      "reason": {
        "type": "string",
        "minLength": 1,
        "maxLength": 400,
        "description": "概述原回答、已发布口径和用户指出的错误，不附完整对话、SQL 或结果行。"
      },
      "expected_definition": {
        "type": "string",
        "minLength": 1,
        "maxLength": 512,
        "description": "仅记录用户明确确认的定义、公式、规则或映射，禁止补入猜测。"
      },
      "question": {
        "type": "string",
        "minLength": 1,
        "maxLength": 512,
        "description": "触发本建议的原始问题，去除敏感信息。"
      },
      "domain_key": {
        "type": "string",
        "minLength": 1,
        "maxLength": 128
      },
      "scope_context": {
        "type": "string",
        "minLength": 1,
        "maxLength": 256,
        "description": "用户确认的适用业务范围、时间口径和例外条件。"
      },
      "effective_from": {
        "type": "string",
        "format": "date",
        "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
        "description": "用户确认的生效日期。"
      },
      "effective_to": {
        "type": "string",
        "format": "date",
        "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
        "description": "用户确认的失效日期。"
      },
      "candidate_b_tables": {
        "type": "array",
        "minItems": 1,
        "maxItems": 12,
        "uniqueItems": true,
        "items": {
          "type": "string",
          "maxLength": 160,
          "pattern": "^[A-Za-z_][A-Za-z0-9_]*(\\.[A-Za-z_][A-Za-z0-9_]*){2}$"
        },
        "description": "可复核的 B 区候选表三段名，映射建议必填。"
      }
    }
  }
}
```

先调用 `search_knowledge`。服务端只接受当前检索上下文实际返回的 `target_entity_ref`，复核固定发布、当前可见性及澄清选择。首版限 `concept:` 和 `metric:`，历史轮次命中或仅在发布清单中存在均不足以登记。按 `channel=correction`、`source_kind=mcp_correction` 受理。

#### 工具 12：`submit_knowledge_supplement`

```json
{
  "name": "submit_knowledge_supplement",
  "description": "用户提供完整新知识时，先 search_knowledge 覆盖 C 区查重。修改已有概念或指标用 submit_knowledge_correction，只有缺失项用 report_knowledge_gap。新建议填写 concept_name、contribution_kind、scope_context、reason 和用户确认的 expected_definition，映射须附 candidate_b_tables。展示脱敏建议并获用户明确确认后提交。返回本人 receipt_id 和状态，须经人工审校。新登记后取数须重验 SQL 并重新确认。",
  "inputSchema": {
    "type": "object",
    "additionalProperties": false,
    "required": [
      "concept_name",
      "contribution_kind",
      "reason",
      "expected_definition"
    ],
    "properties": {
      "concept_name": {
        "type": "string",
        "minLength": 1,
        "maxLength": 120,
        "description": "希望补充的术语、业务规则或指标名称。"
      },
      "contribution_kind": {
        "type": "string",
        "enum": [
          "concept",
          "business_rule",
          "metric",
          "mapping"
        ],
        "description": "按用户提供的新知识选择术语、业务规则、指标或映射。"
      },
      "reason": {
        "type": "string",
        "minLength": 1,
        "maxLength": 400,
        "description": "补充该知识的业务背景和必要性。"
      },
      "expected_definition": {
        "type": "string",
        "minLength": 1,
        "maxLength": 512,
        "description": "仅记录用户明确确认的定义、公式、规则或映射，禁止补入猜测。"
      },
      "question": {
        "type": "string",
        "minLength": 1,
        "maxLength": 512,
        "description": "触发本建议的原始问题，去除敏感信息。"
      },
      "domain_key": {
        "type": "string",
        "minLength": 1,
        "maxLength": 128
      },
      "scope_context": {
        "type": "string",
        "minLength": 1,
        "maxLength": 256,
        "description": "用户确认的适用业务范围、时间口径和例外条件。"
      },
      "effective_from": {
        "type": "string",
        "format": "date",
        "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
        "description": "用户确认的生效日期。"
      },
      "effective_to": {
        "type": "string",
        "format": "date",
        "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
        "description": "用户确认的失效日期。"
      },
      "candidate_b_tables": {
        "type": "array",
        "minItems": 1,
        "maxItems": 12,
        "uniqueItems": true,
        "items": {
          "type": "string",
          "maxLength": 160,
          "pattern": "^[A-Za-z_][A-Za-z0-9_]*(\\.[A-Za-z_][A-Za-z0-9_]*){2}$"
        },
        "description": "可复核的 B 区候选表三段名，映射建议必填。"
      }
    },
    "allOf": [
      {
        "if": {
          "properties": {
            "contribution_kind": {
              "const": "mapping"
            }
          }
        },
        "then": {
          "required": [
            "candidate_b_tables"
          ]
        }
      }
    ]
  }
}
```

先调用 `search_knowledge` 查重，由服务端记录实际覆盖 C 区的检索范围。有效检索零命中可提交，故障、未授权或无有效发布不能充当零命中。修改已命中资产的定义优先用工具 11。按 `channel=gaps`、`source_kind=mcp_supplement` 受理，`concept_name` 记入缺失概念，保留 `contribution_kind`。

##### 两项提交工具的共同校验与输出

提交前向用户展示脱敏后的目标或名称、原因、期望定义及适用条件，说明用途并取得明确确认。拒绝未知参数，规范化文本后检查非空和长度，按真实日历校验日期及起止顺序。`domain_key` 仅为待核实建议。仅数仓项目可提供候选表，逐表核对固定发布的 B 区快照，`mapping` 必须提供候选表。用户、项目、发布、来源和审批要求均由服务端确定。

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": [
    "item_id",
    "receipt_id",
    "channel",
    "source_kind",
    "registration_kind",
    "status",
    "auto_draft_triggered",
    "requires_manual_review",
    "release_id",
    "query_plan_invalidated",
    "user_facing_notice"
  ],
  "properties": {
    "item_id": {
      "type": "string",
      "pattern": "^(COR|GAP)-[0-9a-f]{32}$"
    },
    "receipt_id": {
      "type": "string",
      "pattern": "^[0-9a-f]{32}$"
    },
    "channel": {
      "enum": ["correction", "gaps"]
    },
    "source_kind": {
      "enum": ["mcp_correction", "mcp_supplement"]
    },
    "registration_kind": {
      "enum": ["created", "merged", "replayed"]
    },
    "status": {
      "enum": [
        "open",
        "RESOLVED",
        "UNRESOLVED",
        "CONFLICTED",
        "BUDGET_EXHAUSTED",
        "SOURCE_UNAVAILABLE"
      ]
    },
    "auto_draft_triggered": {
      "type": "boolean"
    },
    "requires_manual_review": {
      "const": true
    },
    "release_id": {
      "type": "string"
    },
    "query_plan_invalidated": {
      "type": "boolean"
    },
    "user_facing_notice": {
      "type": "string"
    }
  }
}
```

- `created` 新建事项，`merged` 将新意见并入已有事项。两者均保留会话和当前检索上下文，使本会话未执行的 SQL 计划失效，包括已确认计划。`query_plan_invalidated` 表明本次是否使计划失效。继续取数须重新校验并由本人确认。
- 同会话、同检索上下文、相同规范化请求返回 `replayed` 和原回执，不重复派发任务。重放、失败和状态查询均不改变计划。工具 10 仍按原逻辑终止本轮业务并支持原请求重放。
- `auto_draft_triggered` 只表示本次新触发调查。已受理但调查预算不足时仍返回成功回执和 `BUDGET_EXHAUSTED`。两种来源均强制 `manual_all`，逐条核验个人采纳。登记不保证成稿，不改变当前发布或取数资格。

#### 工具 13：`get_feedback_status`

```json
{
  "name": "get_feedback_status",
  "description": "只查当前项目本人反馈，无需首搜。单传 receipt_id 查纠错或补充，用 item_id 传事项编号或 gap_id，无编号查最近提交。区分已登记、待补证、已采纳待发布和已生效。topic_updated 仅表示关联知识更新，仅当回执为 adopted_effective 才能告知本人建议已生效。",
  "inputSchema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "receipt_id": {
        "type": "string",
        "pattern": "^([0-9a-f]{32}|[0-9a-f]{64})$"
      },
      "item_id": {
        "type": "string",
        "pattern": "^(COR|GAP)-[0-9a-f]{32}$"
      },
      "limit": {
        "type": "integer",
        "minimum": 1,
        "maximum": 50,
        "default": 10
      }
    },
    "allOf": [
      {
        "not": {
          "required": [
            "receipt_id",
            "item_id"
          ]
        }
      },
      {
        "not": {
          "required": [
            "receipt_id",
            "limit"
          ]
        }
      }
    ]
  }
}
```

在首搜检查前处理，无需绑定新发布。优先以 `receipt_id` 查本人单条（兼容历史 64 位回执），不得同时传 `item_id` 或 `limit`。以 `item_id` 查该事项下本人回执，无编号查本人最近反馈。列表默认 10 条、最多 50 条，按 `created_at DESC, fingerprint DESC` 排序。指定编号无可见记录统一返回 `FEEDBACK_NOT_FOUND`，无编号时允许空列表。

##### 本人回执输出

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["items", "has_more"],
  "properties": {
    "has_more": {
      "type": "boolean"
    },
    "items": {
      "type": "array",
      "maxItems": 50,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": [
          "receipt_id",
          "item_id",
          "channel",
          "source_kind",
          "target_entity_ref",
          "investigation_status",
          "proposal_created",
          "status",
          "adoption",
          "adopted_release_id",
          "created_at",
          "updated_at"
        ],
        "properties": {
          "receipt_id": {
            "type": "string"
          },
          "item_id": {
            "type": "string"
          },
          "channel": {
            "enum": ["correction", "gaps"]
          },
          "source_kind": {
            "enum": [
              "mcp_gap",
              "mcp_correction",
              "mcp_supplement"
            ]
          },
          "target_entity_ref": {
            "type": ["string", "null"]
          },
          "investigation_status": {
            "enum": [
              "pending_triage",
              "closed",
              "open",
              "RESOLVED",
              "UNRESOLVED",
              "CONFLICTED",
              "BUDGET_EXHAUSTED",
              "SOURCE_UNAVAILABLE"
            ]
          },
          "proposal_created": {
            "type": "boolean"
          },
          "status": {
            "enum": [
              "submitted",
              "in_review",
              "adopted_effective",
              "topic_updated",
              "not_adopted",
              "rolled_back",
              "superseded"
            ]
          },
          "adoption": {
            "enum": [
              "undecided",
              "accepted",
              "partially_accepted",
              "rejected",
              "unrelated"
            ]
          },
          "adopted_release_id": {
            "type": ["string", "null"]
          },
          "created_at": {
            "type": "string",
            "format": "date-time"
          },
          "updated_at": {
            "type": "string",
            "format": "date-time"
          }
        }
      }
    }
  }
}
```

仅返回当前项目本人可核实的外部 MCP 反馈，含可识别的历史 `mcp_gap`。禁止披露其他人的意见、内部来源标识、证据原文、调查过程、任务和审校详情。`investigation_status=pending_triage` 表示仍待补证，`closed` 表示缺口已关闭。本人 `adoption` 为 `accepted` 或 `partially_accepted` 时仍须查看实际生效状态。查询不回填发布快照，不写反馈、提案或任务，不改变检索上下文和 SQL 计划。已登记缺口的有效会话仍可查回执。`topic_updated` 只表示关联知识更新，只有本人获采纳的修订实际生效才返回 `adopted_effective`。

#### 工具 14：`submit_completed_interaction`

```json
{
  "name": "submit_completed_interaction",
  "description": "仅限单独获授权的本地客户端在轮次结束后回传。向用户说明用途，获得本轮明确同意后才传 consent=true。提交脱敏后的完整提问、最终可见回答和有序 SQL 版本，排除凭据、隐私、内部推理及原始结果表。未生成 SQL 传 []，内容缺失标记 complete=false。重试沿用 client_turn_id 和 version。客户端状态不能证明实际执行。回传与知识反馈相互独立，未授权时跳过。",
  "inputSchema": {
    "type": "object",
    "additionalProperties": false,
    "required": [
      "client_turn_id",
      "version",
      "completed_at",
      "complete",
      "consent"
    ],
    "properties": {
      "client_turn_id": {
        "type": "string",
        "pattern": "^[a-zA-Z0-9_.-]{1,96}$",
        "description": "客户端稳定轮次编号，重试保持不变。"
      },
      "version": {
        "type": "integer",
        "minimum": 1,
        "maximum": 2147483647,
        "description": "轮次版本，内容变更时递增。"
      },
      "question": {
        "type": [
          "string",
          "null"
        ],
        "maxLength": 32768,
        "description": "本轮用户的完整提问，缺失传 null。"
      },
      "answer": {
        "type": [
          "string",
          "null"
        ],
        "maxLength": 131072,
        "description": "用户看到的完整最终回答，缺失传 null。"
      },
      "sql_attempts": {
        "type": [
          "array",
          "null"
        ],
        "maxItems": 50,
        "description": "按产生顺序列出每版 SQL 及客户端观察到的状态，未生成传 []，缺失传 null。",
        "items": {
          "type": "object",
          "additionalProperties": false,
          "required": [
            "sql",
            "status"
          ],
          "properties": {
            "sql": {
              "type": "string",
              "minLength": 1,
              "maxLength": 100000
            },
            "status": {
              "type": "string",
              "enum": [
                "draft",
                "validation_failed",
                "validated",
                "confirmed",
                "executed",
                "execution_failed"
              ]
            }
          }
        }
      },
      "completed_at": {
        "type": "string",
        "format": "date-time",
        "description": "含时区的轮次完成时间。"
      },
      "complete": {
        "type": "boolean",
        "description": "提问、回答或 SQL 记录缺失时必须为 false。"
      },
      "consent": {
        "type": "boolean",
        "const": true,
        "description": "仅在用户明确同意回传本轮脱敏交互后传 true。"
      }
    }
  }
}
```

单次 JSON 请求最多 1 MiB，其他工具保留 64 KiB 上限。仅返回 `trace_id`、`duplicate`、`complete`。项目和用户由会话确定。重试使用同一轮次编号和版本，不把客户端声明当作执行证据。

##### 外部扩展工具的业务错误

沿用 MCP 工具结果信封，结构化结果与脱敏文本一致。业务失败设置 `result.isError`。

| 错误码 | 含义 |
| --- | --- |
| `TOOL_UNAVAILABLE` | 当前会话身份不支持该工具 |
| `MCP_UPLOAD_DISABLED` | SA 或项目未授权交互回传 |
| `TRACE_CONSENT_REQUIRED` | 写入前复核授权或本轮确认失败 |
| `INVALID_TRACE` | 交互正文或轮次信息未通过核验 |
| `TRACE_VERSION_CONFLICT` | 已登记的轮次版本与本次内容不符 |
| `MCP_CONTRIBUTIONS_DISABLED` | SA 或项目未开启主动贡献 |
| `SEARCH_REQUIRED` | 提交前缺少有效检索 |
| `MCP_SESSION_CHANGED` | 检索上下文已变化，须重新核对 |
| `FEEDBACK_TARGET_NOT_VERIFIED` | 无法核对本轮纠错目标 |
| `FEEDBACK_TARGET_UNSUPPORTED` | 资产类型不支持纠错 |
| `CLARIFICATION_REQUIRED` | 需先澄清业务目标 |
| `PROJECT_NO_WAREHOUSE_ZONE` | 纯知识项目不支持物理映射或候选表 |
| `INVALID_TOOL_ARGUMENTS` | 参数未通过校验 |
| `FEEDBACK_RATE_LIMITED` | 请求或登记超限，未受理 |
| `FEEDBACK_NOT_FOUND` | 指定编号没有可访问的本人回执 |
