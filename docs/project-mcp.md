# 从本地 CLI 核对项目证据

在个人工作空间为目标项目签发本人 SA。仅查证据时选择知识检索权限，取样或执行查询时选择「知识检索与只读取数」。复制一次性密钥到客户端的凭据保管功能。使用工作空间提供的接入模板替换站点和项目标识，按客户端说明注入密钥。请勿把密钥写入项目仓库、命令历史或工单。

| 客户端设置 | 值 |
| --- | --- |
| 服务地址 | `https://<工作台域名>/mcp/<project_id>` |
| 传输 | Streamable HTTP，POST 返回 JSON，服务端不主动发事件 |
| 每次请求的认证头 | `Authorization: Bearer <本人项目 SA>` |
| POST 内容协商 | `Content-Type: application/json` 与 `Accept: application/json, text/event-stream` |

## 外部客户端能力矩阵

先按客户端版本核对下表。能枚举工具只验证连接。澄清和执行还要求跨调用保持原 MCP 会话，下载另需可信客户端能安全传递会话头和原始成功回执。

| 客户端 | 连接与凭据配置 | 会话和结果交付检查 |
| --- | --- | --- |
| Claude Code | 选择远程 HTTP MCP（如 `.mcp.json` 中使用环境变量展开的 `Authorization` 头配置工作台模板） | 确认等待本人操作期间连接可恢复到原会话。若无法安全取得会话头和回执，停在预览。 |
| Codex | 在 `[mcp_servers.<name>]` 中设置项目 `url`，用 `bearer_token_env_var = "SEMANTICA_MCP_TOKEN"` | 执行前确认仍在原会话。下载需要客户端另行向助手提供原会话信息。 |
| Cursor | 在支持远程 HTTP 的 MCP 配置中设置 `url` 和 `headers`（支持版本可用 `${env:SEMANTICA_MCP_TOKEN}`，若未展开请核对版本文档） | 若编辑器重连后另建会话，须重新首搜和确认，不能沿用旧计划。 |
| pi | 使用内置 MCP 支持或支持 Streamable HTTP、Bearer 头和会话保持的扩展/适配器（按所用版本核对配置方式） | 由客户端/扩展管理会话。核实其能否把成功回执及原会话标识直接交给本地助手。 |
| 通用 Streamable HTTP 客户端 | 首次 `initialize` 不带会话头，收到响应后在后续请求逐次发送认证头、`Mcp-Session-Id` 与协商版本头 | 客户端保存原会话标识并将 JSON 回执送入助手，下载完成后再 DELETE。 |

工作台模板以 `SEMANTICA_MCP_TOKEN` 引用本人项目 SA 密钥。变量值只含令牌，认证头由客户端加 `Bearer ` 前缀。模板中的 `${SEMANTICA_MCP_TOKEN}` 需要客户端支持变量展开，不能原样发送。下载助手兼容旧变量 `SEMANTICA_SA_TOKEN`，空字符串视为未设置。任一非空即可，两者非空须完全相同，否则助手报冲突且不发请求。旧变量的兼容仅限助手。不要把凭据、会话头或完整回执粘贴到对话中。

## 一次会话

1. 通过 POST 发送下文的 `initialize`。保存响应头 `Mcp-Session-Id`。自下一次请求起发送该头及 `MCP-Protocol-Version`，版本值取返回的 `result.protocolVersion`。支持 [2025-11-25 会话协议](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) 及 2025-06-18、2025-03-26。CLI 入口拒绝携带浏览器 Origin 的请求。普通 POST 最多 64 KiB，单独授权的交互回传最多 1 MiB。
2. 发送初始化通知，成功返回 202。读取初始化结果中的 `instructions`，通过 `tools/list` 核对当前工具和参数说明。以下各行均为独立请求。A 区示例使用本次检索同一项的 `file_path` 和 `anchor`。
3. 查本人反馈进度时可直接调用 `get_feedback_status`（若已开放）。查证或提交建议时，用 `tools/call` 调用 `search_knowledge`。第一次成功检索固定发布和存储后端。A 区用已发布的真实路径与版本化章节标识回读，行号从 1 开始且包含首尾。C 区传 `zone=C`，将命中或已登记引用的 `source_path` 原样传入 `path`。空路径、根目录和未在本会话获准的目标不可读。没有可核实路径的旧发布需要重新构建。检索结果有数量上限，未命中不能证明知识缺失。A 区冻结后，历史锚点也不能回读。在线仅使用已发布 C 区和获准 B 区证据，工单、Trace 和未发布提案不参与回答。
4. 完成操作并取回需要的文件后，对同一地址发送 DELETE，成功返回 204。切换项目或发布需重新初始化。撤销 SA 或项目权限后，即使保留会话标识也无法继续访问。404 表示原会话不可用。GET 返回 405。

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"local-reader","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_knowledge","arguments":{"query":"有效订单","top_k":8}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"read_knowledge_doc","arguments":{"zone":"A","path":"quick_base/orders.md","anchor":"<搜索返回的锚点>"}}}
```

## 精读 C 区资产与专题

`search_knowledge` 的 `c_zone_hits[]` 使用以下定位字段。每次读取都会核对固定发布、文件摘要、身份、已登记目标及实时可见性。路径和锚点不授予 SQL 取数资格。

| 命中类型 | `source_path` | `anchor` | `start_line`、`end_line` |
| --- | --- | --- | --- |
| 单资产 | `c_zone/` 下的 YAML 路径 | 稳定 `ref` | 均为空，调用时不要传行号 |
| 专题章节 | `c_zone/knowledge/` 下的 Markdown 路径 | 本版章节，如 `p1` | 从 1 开始，包含首尾 |
| 仅摘要 | 空 | 空 | 均为空 |

例如，若本轮返回的章节位于 `c_zone/knowledge/air/adp_flow.md` 第 3 行，可以按原路径和锚点精读。不得自行拼接路径或回查 A 区。十项工具的名称及输入结构沿用原契约。

```json
{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"read_knowledge_doc","arguments":{"zone":"C","path":"c_zone/knowledge/air/adp_flow.md","anchor":"p1","start_line":3,"end_line":3}}}
```

YAML 只返回一条资产的获准字段。同一路径只有一个获准目标时可省略锚点，多个目标须明确选择。传入行号会返回 `YAML_LINES_FORBIDDEN`。沿 `references` 继续读取时使用返回的路径和锚点。已核验的整篇专题引用只列首章定位和 `section_count`，可按需指定 `p1` 至 `pN`，其中 N 是本版章节数。单独搜索命中某章不会登记其他章节锚点。

专题可在已授权章节内缩小行范围。省略锚点和范围时，只有整篇可见且剩余额度足够才能读取全文。YAML 与专题共用 32,768 字符预算，CLI 按 MCP 会话、Web 按轮次累计。重复检索不重置，超限返回 `READ_BUDGET_EXCEEDED`，请在剩余额度内分段读取。

## 工具范围与部署

基础十项工具沿用[契约 §3](../init/Semantica%20Api%20And%20Mcp%20Contracts.md)。#48 开放检索与原文阅读，#49 开放表描述、维值查找和加工血缘，#50 开放只读 SQL 校验，#52 开放个人取样，#64 开放本人确认后的 `execute_query`。冻结前已审工单可随检索返回。支持 `report_knowledge_gap` 与 `request_clarification`。未开放的工具返回 `TOOL_UNAVAILABLE`，纯知识项目的五项物理工具返回 `PROJECT_NO_WAREHOUSE_ZONE`。会话工具错误在 `result.isError` 及其文本中说明。来源不可用时应检查授权、发布保留与快照完整性。

先应用 0033 迁移，再按[权限脚本](../deploy/postgres/search-grants.sql)配置 PostgreSQL 运行和维护角色。会话表只保存会话标识摘要、主体与项目、协商版本、发布、已返回引用与累计精读用量，不保存密钥与文档正文。维护任务在回收前检查活跃 SA 的会话。关闭会话会删除相应记录。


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

## CLI 业务指标目的与执行确认

业务取数使用本人 `knowledge_and_query` 范围的 SA 和已绑定的个人 DTB Dev Key。多口径先按下文「本人选择与重放」澄清，再在原会话按选定指标校验。禁止虚构第二个澄清选项或将业务指标改走独立物理核查。

1. 唯一直接命中已发布的正式业务指标且 `validate_sql` 通过后，若 `reason` 提示顶栏铃铛，请打开工作台顶栏铃铛，选择「CLI 业务目的确认」。此时 `request_type` 仍为 `unknown`，不返回请求编号或 `plan_summary`。本人在「确认 CLI 业务目的」核对指标定义、方言公式、上游公式、必选条件、维度和分群。第一步不授权执行。若返回 `unknown` 且无业务目的请求或可确认业务计划，停止取数并说明原因。
2. 本人确认目的后，在「确认 CLI 取数计划」独立核对项目、SA、规范 SQL、表列、分区、方言、发布版本和有效期，确认该计划一次。通过澄清建立目的的计划也须单独确认。随后仅在原 MCP 会话以相同 SQL 和方言调用 `execute_query`。取消请求或重跑 `validate_sql` 均使旧确认失效。即使 SQL 完全相同，重验也会使原文件入口失效。

## CLI 独立物理核查的两次确认

1. 使用本人有「知识检索与只读取数」范围的 SA，在首搜后的原会话调用 `validate_sql`。若 `request_type` 为 `unknown` 且有 `physical_request_id`，请打开顶栏铃铛「CLI 物理核查声明」或项目问答区的「确认 CLI 取数」。即使计划列表为空，也可看到独立待澄清请求。核对项目、SA 名称与编号、实际 SQL、方言、发布、全部表列及有效期。若确为独立核查，选择「独立物理核查（未核验业务口径）」。也可取消请求。声明只触发服务端重验，取消和声明都不会取数。
2. 重验通过后，核对「第二步 · 执行计划确认」中的实际 SQL、范围、方言和计划版本，点击「确认执行此计划一次」。请留意「仅核对物理数据，未核验业务口径」。返回原 CLI 会话，以相同 SQL 和方言调用 `execute_query`。成功回执的 `request_type` 为 `physical_check`，`target_refs` 为空，`notice` 提醒本次未核验业务口径。重试只取回同一执行结果。

中断时在原登录态重开弹窗，继续处理待澄清项或待确认计划。请勿为恢复状态重复校验。重新校验会替换原请求，修改 SQL、切换方言、登录失效、SA 失效、撤权、切换发布或回滚后原确认失效。两步共用最初的 15 分钟期限。发生冲突请重新加载，必要时从 CLI 重新校验。

业务指标须按业务口径处理。歧义先由本人选择，待绑定或禁用时停止。改搜表名、清空引用或把指标改写成支付金额求和均不能在原会话改选物理核查。确需另起独立核查时，新会话仍要完成两步确认。客户端和模型不能代替本人声明目的，工具入参保持不变。

## 在授权范围内查看样本

数仓项目需先绑定本人的 DTB Dev Key，再签发「知识检索与只读取数」范围的 SA。仅知识检索的 SA 无法取样。主动调用 `sample_table_data` 并指定 `table_fqn`，可选 `columns` 和 `limit`。默认返回前 15 个已映射可见列中的最多 5 行。调用者最多选择 15 列和 20 行。结果的 `columns` 给出 `rows` 各值的顺序，空值保留为 null，其他值按文本展示。

取样只读当前授权发布。检查返回的 `batch_id`、`release_id`、`partitions` 和 `sampled_at`。分区表先通过本人凭据读取分区元数据，仅接受按字段顺序排列的定宽数字或 ISO 日期分区。无法确认最新完整分区时停止。非分区表返回空分区对象。样本不写入知识库、检索索引或共享引用，不能作为关联或指标的审批依据。


## 本人选择与重放

遇到互斥口径，同时读取 `search_knowledge` 返回的 `structuredContent` 与附加 `result.content` 文本（部分限制提示与候选键对位于附加文本中），按候选键和依据在当前 MCP 会话发起 `request_clarification`。每项提供 key、title、description 和 evidence_ref，可附 badge。只有本轮检索可核验的 A 区原文或 C 区定义可用，服务端复核依据。请勿把凭据、查询结果或账号数据写入问题。

本人登录工作台，进入同一项目处理 CLI 澄清。在终端原会话重发同一问法和选项，核对返回的选择和修订。挂起期间禁止 SQL 校验。改选后旧校验失效，应按所选口径重写并重新校验。已登记缺口时停止生成 SQL。更换用户、项目、已撤销身份或失效会话均不能沿用原选择。

## 通过外部 MCP 提交建议和查进度

[ADR 0003](adr/0003-mcp-knowledge-contributions.md) 规定在线 `TurnSession` 保持 10 项，外部 `McpSession` 按该决策提供至多 13 项，另有单独授权的第 14 项交互回传。扩展按部署版本和 `tools/list` 核对。主动提交需要当前项目的 `ask:chat`，还需本人签发 SA 时勾选 `allow_knowledge_contributions`，维护者在项目治理中开启 `allow_mcp_knowledge_contributions`。两项默认 `false`，旧 SA 不自动获得贡献权限。缺少授权时说明限制，禁止借缺口工具绕过授权。

1. 先 `search_knowledge` 查相关术语。若已发布定义有误，用 `submit_knowledge_correction`，把当前检索实际返回的 `concept:` 或 `metric:` 标识原样填入 `target_entity_ref`。用 `question` 保留触发问题，在 `reason` 对照原回答、已发布口径和用户指出的错误。`expected_definition` 仅写用户确认的修正。`scope_context` 记录适用范围，有效期明确时填写 `effective_from` 和 `effective_to`。缺少关键条件先追问。
2. 若要增加知识，用 `submit_knowledge_supplement`。查重须覆盖 C 区，成功零命中也可提交。填写 `concept_name` 和 `contribution_kind`（`concept`、`business_rule`、`metric` 或 `mapping`）。映射须提供 `candidate_b_tables`，纯知识项目禁止映射及候选表。
3. 两种建议都要填写 `reason` 和 `expected_definition`。提交前展示脱敏内容和适用范围，说明可能使用项目调查预算，取得用户明确确认。收到成功回执后保留个人编号 `receipt_id` 和事项编号 `item_id`。预算耗尽但已有回执时无需重报。两种建议都须逐条人工审校，登记后仍按已发布口径问数。
4. 会话可以继续。新登记（含并入已有事项）使未执行的 SQL 计划失效，即使已确认也须重验并重新确认。原会话同一检索上下文重放相同请求返回原回执。重放、失败和查进度不改变计划。

`get_feedback_status` 只读查询当前项目本人通过 MCP 提交的反馈。新会话也无需首搜。优先单传 `receipt_id`，也可传 `item_id` 查看该事项下本人各次提交，空参数默认查最近 10 条。项目关闭主动贡献后，仍有有效授权的本人可继续查询。`topic_updated` 表示相关知识有更新，`adopted_effective` 才表示本人意见获采纳并已生效。

以下是不同场景中的 `tools/call` 参数示例。提交前须核实检索结果并取得确认，示例标识应替换为本次检索返回的实际值。

```jsonl
{"name":"submit_knowledge_correction","arguments":{"target_entity_ref":"metric:retail__gmv","question":"昨天零售 GMV 是多少？","reason":"原回答按发布口径汇总支付金额。用户指出遗漏成功退款。","expected_definition":"从支付金额中扣除成功退款，退款归属原支付日。","scope_context":"零售业务，按支付日统计。"}}
{"name":"submit_knowledge_supplement","arguments":{"concept_name":"高价值客户","contribution_kind":"concept","reason":"统一零售分层口径。","expected_definition":"近 90 天有效订单不少于 3 笔，且累计实付超过 5000 元。","scope_context":"零售业务，按客户去重。"}}
{"name":"report_knowledge_gap","arguments":{"user_question":"本月高价值客户有多少人？","missing_concepts":["客户分层的金额门槛和统计周期"],"searched_scope":"已查 C 区客户分层和 B 区订单字段，未找到分层规则。"}}
{"name":"get_feedback_status","arguments":{"limit":5}}
```

## 授权回传本地完成轮次

用户须在签发本人项目 SA 时开启 `allow_interaction_upload`，维护者也须在项目演化策略中开启同名开关。两处均默认关闭。该权限与主动贡献相互独立。仅在本地轮次结束、告知用途并取得用户对本轮的明确同意后，由获授权客户端调用 `submit_completed_interaction`。回传前去除凭据、会话令牌、敏感标识、内部推理和原始结果表。未授权或工具缺失时跳过，不影响问答和反馈，不得把对话或 SQL 塞入建议字段。

`sql_attempts` 按时间排列。未生成 SQL 用 `[]`，缺失用 `null` 并设 `complete=false`。客户端上报的成功状态仍需服务端证据核实。收到 `trace_id` 表示记录已接收，检查 `complete` 确认完整性。重试沿用同一 SA、`client_turn_id` 和 `version`，相同内容返回原编号和 `duplicate=true`，内容变化须递增版本。授权审校人员可查看受控正文，保留期为 30 天。

```json
{"name":"submit_completed_interaction","arguments":{"client_turn_id":"local-18","version":1,"question":"GMV 如何统计？","answer":"按支付金额减成功退款计算。","sql_attempts":[],"completed_at":"2026-12-29T09:12:00+08:00","complete":true,"consent":true}}
```

## 登记缺口后新建会话

核实项目证据后仍缺定义、计算规则或物理映射，且用户没有提供完整新定义时，先展示脱敏问题、争议点和检索范围，告知将作为待核实线索提交。经用户确认后调用 `report_knowledge_gap`，向用户返回实际 `gap_id` 和状态。按 `get_feedback_status` 的 `item_id` 传入该编号查看进度。收到编号后不要再次上报。单次空命中先换词或调整区域，检索故障、权限不足或已有定义但不可取数时不直接登记。

上报成功后停止本轮 SQL 编写、校验和执行。后续独立问题请新建 MCP 会话，重新 `initialize`、发送初始化通知并首搜。在原会话换关键词不会清除缺口状态。

## 取回本人执行的完整结果

1. 按上文业务指标或独立物理核查流程完成目的确认与实际计划确认，核对项目、SA 名称与编号及有效期。
2. 在原会话以相同 SQL 和方言调用 execute_query。未确认、计划过期、发布切换、授权撤销或依赖受损时停止。成功回执的 total_rows 为全量行数，preview_rows 最多 20 行。数值以文本保留精度。workspace_result_csv 和 workspace_result_parquet 描述工作区内的目标路径。
3. 远端路径只供已获交付的内置 Pod 使用。外部客户端收到成功回执后立即向助手注入原 SA 的 `SEMANTICA_MCP_TOKEN` 和 `SEMANTICA_MCP_SESSION_ID`（原初始化响应的 `Mcp-Session-Id`）。不要交给模型，勿将值写入命令、历史或日志。将成功的 JSON-RPC 回包或其中 structuredContent 经标准输入传给以下助手。站点和项目由用户配置，禁止从工具输出中读取站点。将 csv 替换为 parquet 可取回另一格式。

```sh
python3 -I scripts/fetch_query_workspace.py --origin https://workbench.example.org --project-id PROJECT_ID --format csv --workspace ./results
```

在支持 POSIX 目录描述符、权限和硬链接的文件系统上运行助手（如 Linux，Windows 可用 WSL 的 Linux 文件系统，原生 Windows 不适用）。专用目录权限 0700，文件权限 0600，拒绝符号链接、重定向和覆盖。按原执行号核对响应头、实际长度与成功回执的 SHA-256，校验完成后原子发布，只输出本地文件路径。请在重新校验、关闭会话、会话或计划到期以及结果保留期结束之前取回。关闭会话时清理服务器文件，已取回的私有副本由本人管理。

CSV 会在公式样式文本前加单引号。精确分析请使用保留原始值的 Parquet。执行回执和两次下载授权均核对本人当前凭据，签发回执前检查两份文件摘要。

## 首搜与 Web 轮次

原十项工具的签名在 Web 与 CLI 两种入口保持一致。除外部 `get_feedback_status` 外，业务操作先调用 `search_knowledge`。未成功首搜就调用依赖检索的工具会收到 `SEARCH_REQUIRED`。空命中允许继续查证，不能代替可执行的口径依据。无效参数、未知工具和纯知识项目禁用项仍按各自原因拒绝。

Web 运行器可在同一项目路径附带 `X-Semantica-Run-Id` 和本轮 MCP 专用短期 Bearer 授权。服务端逐次核对原登录态、活动轮次、项目、权限、授权用途、有效期、发布与后端。独立的会话标识不能与 CLI 互换。暂停澄清、轮次结束或授权轮换后，原授权失效。浏览器与模型不接收这些授权。默认工作台仍由服务端编排首搜、澄清、SQL 卡片及本人确认。

Web 工具校验只返回原问题对应的静态检查，改搜其他问题后须重新检索原问题。Web 登记缺口会结束本轮，重放原消息可取回同一回执，运行中的授权不能批准执行。由本人在已完成消息的 SQL 卡上确认后交给 S09。CLI 按原会话和已确认计划执行。两端个人取样均有单独的授权和审计，Web 还需 `knowledge:assets`。

本机装有 Python MCP SDK 1.30.0 离线缓存时，在 backend 目录运行 `SEMANTICA_TEST_MCP_SDK=1 uv run --offline pytest tests/test_mcp_sdk.py`，使用临时项目与回环地址校验真实客户端。其余测试不依赖客户端 SDK。
