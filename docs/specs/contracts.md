# 路由与验收归属

基于[契约 §2–3](../../init/Semantica%20Api%20And%20Mcp%20Contracts.md)的分工快照。REST 路径均省略 `/api/v1`，共 88 条，含流式与文件响应。每条只指定一个对外入口负责人，跨模块业务写入交数据所有者。建议新增的操作见[总览](README.md)，不计入本表。S01 和 S14 负责工程与部署，不新增业务路由。

[快照差异](../snapshot-alignment.md)沿用 S05 的批次信息、S07 的构建读视图和 S11 的修订记录。BZoneDiffReport 是内部协作契约，S08 和 S09 共享查询准入与禁用判定。

## MCP 工具与 SSE 事件

S08 持有项目 MCP 传输及工具注册，以下模块提供用例。工具参数、样例和项目类型以契约 §3 为准。

| 工具 | 业务归属 | 验收 |
| --- | --- | --- |
| `search_knowledge` | S08 | S08-A3 / S08-A4 |
| `read_knowledge_doc` | S08、S04、S06 | S08-A3 / S08-A4 |
| `describe_tables` | S08、S05 | S08-A3 / S08-A4 |
| `lookup_dim_values` | S08、S05 | S08-A3 / S08-A4 |
| `trace_lineage` | S08、S05 | S08-A3 / S08-A4 |
| `sample_table_data` | S09 | S09-A3 / S09-A4 |
| `request_clarification` | S10 | S10-A3 / S10-A4 |
| `validate_sql` | S09 | S09-A3 / S09-A4 |
| `execute_query` | S09 | S09-A3 / S09-A4 |
| `report_knowledge_gap` | S11 | S11-A3 / S11-A4 |

S10 负责按轮次持久化、推送和恢复下列 8 种事件。S08 关联工具调用，S09 产生校验明细，S11 提供缺口编号。验收见 S10-A1 至 S10-A4。

`session.ready`、`tool.call`、`tool.result`、`hitl.clarification`、`sql.validated`、`gap.reported`、`message.delta`、`run.completed`。

## [S02](02-identity-projects.md) · 13 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/auth/admin/login` | 公开 |
| POST | `/auth/dingtalk/callback` | 公开 |
| POST | `/auth/logout` | 已登录 |
| GET | `/auth/session` | 已登录 |
| GET | `/iam/users` | `iam:grant_users` |
| POST | `/iam/dingtalk-grants` | `iam:grant_users` |
| GET | `/iam/roles` | `iam:grant_users` |
| POST | `/iam/roles` | `admin:platform` |
| PUT | `/iam/roles/{role_id}` | `admin:platform` |
| GET | `/projects` | 已登录 |
| POST | `/projects` | `admin:platform` |
| PATCH | `/projects/{project_id}` | `admin:platform` |
| PUT | `/projects/{project_id}/members` | `iam:grant_users` |

## [S03](03-workspace.md) · 15 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| PUT | `/me/credentials/litellm-sk` | `personal:workspace` |
| DELETE | `/me/credentials/litellm-sk` | `personal:workspace` |
| PUT | `/me/credentials/dtb-dev-key` | `personal:workspace` |
| DELETE | `/me/credentials/dtb-dev-key` | `personal:workspace` |
| POST | `/me/litellm/sync-models` | `personal:workspace` |
| PUT | `/me/agent-model-bindings` | `personal:workspace` |
| PUT | `/me/env-vars` | `personal:workspace` |
| GET | `/me/skills` | `personal:workspace` |
| POST | `/me/skills` | `personal:workspace` |
| POST | `/me/skills/upload` | `personal:workspace` |
| PATCH | `/me/skills/{skill_id}` | `personal:workspace` |
| DELETE | `/me/skills/{skill_id}` | `personal:workspace` |
| GET | `/me/service-accounts` | `personal:workspace` |
| POST | `/me/service-accounts` | `personal:workspace` |
| DELETE | `/me/service-accounts/{sa_id}` | `personal:workspace` |

## [S04](04-documents.md) · 5 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| GET | `/knowledge/{project_id}/zone-a/tree` | `knowledge:assets` |
| POST | `/knowledge/{project_id}/zone-a/documents` | `knowledge:assets` |
| GET | `/knowledge/{project_id}/zone-a/documents/{doc_id}` | `knowledge:assets` |
| GET | `/knowledge/{project_id}/zone-a/migration-tasks` | `knowledge:assets` |
| POST | `/knowledge/{project_id}/zone-a/migration-tasks/{task_id}/retry` | `knowledge:assets` |

## [S05](05-warehouse.md) · 6 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| GET | `/knowledge/{project_id}/zone-b/catalog-tree` | `knowledge:assets` |
| GET | `/knowledge/{project_id}/zone-b/tables/{table_fqn}` | `knowledge:assets` |
| GET | `/knowledge/{project_id}/zone-b/tables/{table_fqn}/lineage-graph` | `knowledge:assets` |
| GET | `/builds/{project_id}/dtb-pull` | `builds:manage` |
| PUT | `/builds/{project_id}/dtb-pull/config` | `builds:manage` |
| POST | `/builds/{project_id}/dtb-pull/trigger` | `builds:manage` |

## [S06](06-semantics.md) · 4 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| GET | `/knowledge/{project_id}/zone-c/files` | `knowledge:assets` |
| GET | `/knowledge/{project_id}/zone-c/entities` | `knowledge:assets` |
| PUT | `/knowledge/{project_id}/zone-c/files` | `knowledge:assets` |
| GET | `/knowledge/{project_id}/export/ossie` | `knowledge:assets` |

## [S07](07-builds.md) · 3 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| GET | `/builds/{project_id}/jobs` | `builds:manage` |
| POST | `/builds/{project_id}/jobs` | `builds:manage` |
| POST | `/builds/{project_id}/snapshots/{snapshot_id}/rollback` | `builds:manage` |

## [S08](08-retrieval-mcp.md) · 1 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/retrieval/{project_id}/debug-search` | `retrieval:debug` |

## [S09](09-query.md) · 3 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/chat/sessions/{session_id}/messages/{message_id}/revalidate-sql` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/messages/{message_id}/execute-query` | `ask:chat` |
| GET | `/chat/queries/{query_exec_id}/export` | `ask:chat` |

## [S10](10-chat.md) · 8 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| GET | `/chat/sessions` | `ask:chat` |
| POST | `/chat/sessions` | `ask:chat` |
| GET | `/chat/sessions/{session_id}` | `ask:chat` |
| PATCH | `/chat/sessions/{session_id}` | `ask:chat` |
| DELETE | `/chat/sessions/{session_id}` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/messages` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/stop` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/clarifications/{clarification_id}/resolve` | `ask:chat` |

## [S11](11-distillation.md) · 10 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/chat/sessions/{session_id}/corrections` | `ask:chat` |
| GET | `/distillation/{project_id}/{channel}/items` | `distill:manage` |
| POST | `/distillation/{project_id}/coldstart/scan` | `distill:manage` |
| POST | `/distillation/{project_id}/conversation/extract` | `distill:manage` |
| PATCH | `/distillation/{project_id}/{channel}/items/{item_id}/draft` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/items/{item_id}/re-reason` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/items/{item_id}/reset-draft` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/items/{item_id}/decision` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/batch-decision` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/items/{item_id}/reopen` | `distill:manage` |

## [S12](12-evaluation.md) · 9 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/chat/sessions/{session_id}/messages/{message_id}/upvote-ticket` | `ask:chat` |
| GET | `/eval/{project_id}/cases` | `eval:manage` |
| POST | `/eval/{project_id}/cases` | `eval:manage` |
| PUT | `/eval/{project_id}/cases/{case_id}` | `eval:manage` |
| POST | `/eval/{project_id}/runs` | `eval:manage` |
| GET | `/eval/{project_id}/runs/{run_id}` | `eval:manage` |
| GET | `/tickets/{project_id}` | `eval:manage` |
| POST | `/tickets/{project_id}/{ticket_id}/promote-to-eval` | `eval:manage` |
| DELETE | `/tickets/{project_id}/{ticket_id}` | `eval:manage` |

## [S13](13-operations.md) · 11 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| PUT | `/admin/password` | `admin:platform` |
| PUT | `/admin/platform-sk` | `admin:platform` |
| GET | `/admin/agent-runners` | `admin:platform` |
| POST | `/admin/agent-runners` | `admin:platform` |
| PATCH | `/admin/agent-runners/{agent_id}` | `admin:platform` |
| POST | `/admin/litellm/models/{model_id}/probe` | `admin:platform` |
| GET | `/admin/infra/services` | `admin:platform` |
| PUT | `/admin/infra/services/{service_id}` | `admin:platform` |
| POST | `/admin/infra/services/{service_id}/healthcheck` | `admin:platform` |
| GET | `/admin/audit-logs` | `admin:platform` |
| GET | `/admin/audit-logs/export` | `admin:platform` |
