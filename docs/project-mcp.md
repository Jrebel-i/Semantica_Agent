# 从本地 CLI 核对项目证据

在个人工作空间为目标项目签发本人 SA，选择仅知识检索权限。复制一次性密钥到客户端的凭据保管功能。使用工作空间提供的接入模板替换站点和项目标识，按客户端说明注入密钥。请勿把密钥写入项目仓库、命令历史或工单。

| 客户端设置 | 值 |
| --- | --- |
| 服务地址 | `https://<工作台域名>/mcp/<project_id>` |
| 传输 | Streamable HTTP，POST 返回 JSON，服务端不主动发事件 |
| 每次请求的认证头 | `Authorization: Bearer <本人项目 SA>` |
| POST 内容协商 | `Content-Type: application/json` 与 `Accept: application/json, text/event-stream` |

## 一次会话

1. 通过 POST 发送下文的 `initialize`。保存响应头 `Mcp-Session-Id`。自下一次请求起发送该头及 `MCP-Protocol-Version`，版本值取返回的 `result.protocolVersion`。支持 [2025-11-25 会话协议](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) 及 2025-06-18、2025-03-26。CLI 入口拒绝携带浏览器 Origin 的请求。单次 POST 最多 64 KiB。
2. 发送初始化通知，成功返回 202。通过 `tools/list` 核对工具列表。以下各行均为独立请求。将示例中的文档路径和锚点替换成此次搜索返回的同一项 `file_path` 和 `anchor`。
3. 用 `tools/call` 调用 `search_knowledge`。第一次成功检索固定发布和存储后端。A 区用已发布的真实路径与版本化章节标识回读，行号从 1 开始且包含首尾。C 区传 `zone=C` 和命中的 `yaml_file`，整份文件须仍可见。空路径、根目录和未在本会话命中的文件不可读。没有可核实路径的旧发布需要重新构建。检索结果有数量上限，未命中不能证明知识缺失。A 在线召回关闭时只可按先前已授权的锚点复核。
4. 对同一地址发送 DELETE，成功返回 204。切换项目或发布需重新初始化。撤销 SA 或项目权限后，即使保留会话标识也无法继续访问。404 表示原会话不可用。GET 返回 405。

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"local-reader","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_knowledge","arguments":{"query":"有效订单","top_k":8}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"read_knowledge_doc","arguments":{"zone":"A","path":"quick_base/orders.md","anchor":"<搜索返回的锚点>"}}}
```

## 工具范围与部署

十项工具沿用[契约 §3](../init/Semantica%20Api%20And%20Mcp%20Contracts.md)。#48 开放检索与原文阅读，#49 开放表描述、维值查找和加工血缘，#50 开放只读 SQL 校验，#52 开放个人取样。已审工单可随检索返回。支持 `report_knowledge_gap` 与 `request_clarification`。未开放的工具返回 `TOOL_UNAVAILABLE`，纯知识项目的五项物理工具返回 `PROJECT_NO_WAREHOUSE_ZONE`。会话工具错误在 `result.isError` 及其文本中说明。来源不可用时应检查授权、发布保留与快照完整性。

先应用 0033 迁移，再按[权限脚本](../deploy/postgres/search-grants.sql)配置 PostgreSQL 运行和维护角色。会话表只保存会话标识摘要、主体与项目、协商版本、发布和已返回引用，不保存密钥与文档正文。维护任务在回收前检查活跃 SA 的会话。关闭会话会删除相应记录。


## 从同一发布核对物理定义

同一会话的三个工具与检索共用发布及后端。中途发布新版本时，打开新会话再对照。权限、范围与关联证明每次复核。表或字段请使用返回的完整名称。

- `describe_tables` 一次查 1 至 10 张表。返回的 `tables` 保留请求顺序。分区按必选处理，未提供格式时返回空值。只沿 `recommended_join_keys` 指定的方向核对已审关联。粒度提示、ETL、未映射列都不能用作关联证明。
- `lookup_dim_values` 默认 10 项，正整数，最多展示 20 项，截断另行提示。先核对表和角色。若存在多个角色，先请用户澄清，再限定表列重新查找。没有获准记录就没有物理码值。已审 Mapping 必须是绑定字段自身的直接等值条件，名称取该绑定对应的概念。纯知识项目禁止传入表列，只返回概念与同义词。
- `trace_lineage` 按项目与发布绑定的 B 批次追溯，默认向上 2 跳，允许 1 至 5 跳。每次最多展开 100 条边，遇到环停止沿该路径继续，保留各任务及语句的证据。查看 `truncated` 识别展开受限或端点无法解析。只展示可核对来源的脱敏 SQL，每任务最多 2048 字符。`include_etl_sql=false` 同时隐藏 SQL、字段表达式及调度。仅血缘表可在此工具追溯，不能据此选表、查码值或取样。

纯知识项目以“安卓端”为关键词的维值示例如下。

```json
{"matches":[{"concept_ref":"concept:channel__android_native_client","display_label":"安卓原生客户端","synonym":"安卓端","source":"c_synonym"}]}
```

### 已批准的枚举来源

标准 DTB 元数据模板不请求业务行。若获准的元数据交付包含内联枚举，项目须启用 `sync_dim_index`，该列元数据的 `dim_index_source` 须匹配项目配置且仍在服务批准名单内。`inline_enum_values` 每项须以同一记录提供非空字符串编码和名称，如 `[{"physical_value":"01","display_label":"华东"}]`。每列最多 100 项，每值最多 192 字符。缺字段、同码冲突或超过限制时整列忽略枚举。普通注释、个人样本及未授权来源不参与编码推断。未提供上述元数据时，数仓项目仍可查同版已审 Mapping 的直接等值绑定。

## 核对查询计划

数仓项目可用本人 SA 调用 `validate_sql`，只传 `sql` 和 `dialect`（Doris 或 Presto）。无需个人取数密钥。检查 `valid` 及 `errors`，通过后可复制 `normalized_sql`。三项检查覆盖单条只读语法、同版表列与关联依据、各物理扫描的分区过滤。物理表须写三段名称。对分区键使用本层 WHERE 中的具体日期、有限集合或完整区间。

工具仅核验当前发布，已固定旧版的会话需重新初始化。命中检索结果不会自动选择指标，纯 SQL 校验通过也不能据此认定业务口径。会话只保留最近一次计划，重验失败会清除旧校验。计划有效期为 15 分钟，正式取数前仍须本人确认、核对权限并重新检查同版映射和质量报告。本工具不发起取数。

## 在授权范围内查看样本

数仓项目需先绑定本人的 DTB Dev Key，再签发「知识检索与只读取数」范围的 SA。仅知识检索的 SA 无法取样。主动调用 `sample_table_data` 并指定 `table_fqn`，可选 `columns` 和 `limit`。默认返回前 15 个已映射可见列中的最多 5 行。调用者最多选择 15 列和 20 行。结果的 `columns` 给出 `rows` 各值的顺序，空值保留为 null，其他值按文本展示。

取样只读当前授权发布。检查返回的 `batch_id`、`release_id`、`partitions` 和 `sampled_at`。分区表先通过本人凭据读取分区元数据，仅接受按字段顺序排列的定宽数字或 ISO 日期分区。无法确认最新完整分区时停止。非分区表返回空分区对象。样本不写入知识库、检索索引或共享引用，不能作为关联或指标的审批依据。


## 本人选择与重放

遇到互斥口径，按 `search_knowledge` 返回的候选键和依据在当前 MCP 会话发起 `request_clarification`。每项提供 key、title、description 和 evidence_ref，可附 badge。只有本轮检索可核验的 A 区原文或 C 区定义可用，服务端复核依据。请勿把凭据、查询结果或账号数据写入问题。

本人登录工作台，进入同一项目处理 CLI 澄清。在终端原会话重发同一问法和选项，核对返回的选择和修订。挂起期间禁止 SQL 校验。改选后旧校验失效，应按所选口径重写并重新校验。已登记缺口时停止生成 SQL。更换用户、项目、已撤销身份或失效会话均不能沿用原选择。