# 路由与验收归属

基于[契约 §2–3](../../init/Semantica%20Api%20And%20Mcp%20Contracts.md)的分工快照。REST 路径均省略 `/api/v1`，基线 88 条，含本表扩展共 116 条，含流式与文件响应。每条只指定一个对外入口负责人，跨模块业务写入交数据所有者。建议新增的操作见[总览](README.md)，不计入本表。S01 和 S14 负责工程与部署，不新增业务路由。

[B-C 持续对齐](../snapshot-alignment.md)沿用 S05 的批次信息、S07 的构建读视图和 S11 的修订记录。S08 和 S09 共享查询准入与禁用判定。

S01 运维入口沿用工作台平台管理权限。系统事件和任务的列表、详情、创建及任务恢复（`/system/events`、`/system/jobs` 及其子路径）每次校验有效会话和 `admin:platform`。未登录或会话失效返回 401，普通成员返回 403。项目参数仅用于缩小范围，不能代替授权。空库演练先初始化管理员，存活、就绪及版本探针保持公开。

## [ADR 0002](../adr/0002-pg-hybrid-retrieval.md) 兼容计划

原十项公共 MCP 工具名称、输入结构和行为保持兼容，既有输出调整见 S17.8 至 S17.10。按 [ADR 0003](../adr/0003-mcp-knowledge-contributions.md)，在线 `TurnSession` 保持 10 项，外部 `McpSession` 按授权最多 14 项。Web 按轮、外部首次成功检索时固定发布，逐次复核授权。本人回执查询无需首搜或绑定新发布。

| 入口 | 归属与升级约束 |
| --- | --- |
| 项目列表、创建、恢复 | S02 开通 PostgreSQL 项目。storage_backend 默认为 postgresql 且仅允许此值。返回开通状态，移除外部图数据库和集合名 |
| `GET /builds/{project_id}/zone-a-policy` 和同路径 POST | S04 #107 同时检查项目内 `iam:grant_users`、`knowledge:assets`、`builds:manage`。GET 返回当前发布、预览摘要、逐版本依据和阻塞项。POST 提交预期发布、摘要、模式、召回选择与理由。关闭召回还须逐版本确认承接或背景，并填写人工金标题回归依据和差异数。预览变化、存在缺口或未单独授权解冻时返回 409。作业成功发布后生效，回滚不可跨模式或切换召回 |
| 构建、回滚和调试 | S07 在同一项目内按发布回滚。S08 支持 exact、lexical、vector、c_graph、dim_values，返回 postgresql、分路与降级说明。证据请求固定 release_id，拒绝 backend 和旧通道别名，必要来源不可用返回 503 |
| 关联证明 | S06 台账展示证明，S11 审批前复验，`POST /distillation/{project_id}/items/{proposal_id}/revoke-join` 需要 `distill:manage`，详见[授权报告与撤销](../join-proofs.md) |
| 平台健康与 MCP | S13 #103 检查实际后端。S08 #48 由真实路径、锚点及本轮清单解析历史证据。S09 #50 独立复核可执行资格，MCP 既有响应不扩充调试字段 |

## [S17 数仓目标契约](17-ossie-native-models.md) · [#119](https://github.com/Jrebel-i/Semantica_Agent/issues/119)

本节为当前运行契约，取代下文历史基线中的冲突条目。路由与类型见 [OpenAPI](../../web/contract/openapi.json)。移除 `POST /knowledge/{project_id}/zone-c/import-legacy` 和 `POST /distillation/{project_id}/proposals/from-legacy-import`，请求返回 404。所有入口共同校验原生文件，不转换旧格式。纯知识项目沿用原有权限，可审校本体和 Markdown 专题，禁用数仓模型、B 区、DTB、物理目录和导出。

| 责任入口 | 目标契约与失败行为 |
| --- | --- |
| S06、S15 资产、场景和导出 | 三类原生模型及 C 区专题共用文件入口。场景按本体与稳定标识局部编辑。按成员显示待绑定状态。独立切片归 Mapping 根扩展。语义损失逐项排除，导出前重验引用及权限 |
| S04、S16 迁移与 S11 审校 | 先分流再核验，逐条记录去向。无归属本体的提案不发布。审校对照仅授权者可见。并发修改同文件返回 409 并保留输入。正文与证据均未变化时不重复提交 |
| S11 → S07 发布 | 文件改动等对应 Git 提交，纯证据审批与待构建事件同事务。相同提交、不同审批修订区分发布。事件按实际覆盖确认，实时禁用独立于发布指针 |
| S08 搜索与精读、S10 引用、S12 评测 | 保留十项工具。数仓 C 区命中仅返回 source_path、anchor、start_line、end_line 四项定位字段。YAML 锚点是稳定标识，行号为空，禁止原文件和行号回退。专题锚点是本版章节，行号从 1 开始且含首尾。仅摘要时四项均为空。精读入参不变，复核本轮授权、固定发布和累计预算 |
| S09、S10 查询和 CLI 澄清 | 绑定业务目标、依赖、身份和实际 SQL。无可信目的时先由本人在工作台澄清独立物理核查，再重新校验并另行确认执行。旧确认不可跨版本或会话复用。禁用、歧义、未授权或编辑未经重验时零提交 |

同一票交付对应的 OpenAPI、生成类型、MCP 样例、错误及权限反例。用 [L16](acceptance.md#l16) 验证新消费者，禁止双发旧字段。

### S17.1 数仓候选 · #120

[固定修订和三份摘要](../../backend/src/semantica_agent/_vendor/ossie/README.md)与[项目闭合模型](../../backend/src/semantica_agent/modules/semantics/native.py)共同定义准入。三种文档的 `version` 均为字符串 `0.3.0.dev0`。数据库的 layer、template_version 仅作索引元数据。文件内不接受旧模板或覆盖。示例见 [ADP 三文件](../../web/src/components/adp)，[正反例与故障注入](../../backend/tests/test_native_adp.py)使用同一批输入。

| 所在对象 | 唯一可用的扩展容器 | v1 数据中除必填整数 schema_version=1 外的键 |
| --- | --- | --- |
| 本体根、概念 | annotations.semantica | 根可选，承载 scenarios、pending_metrics、rules。概念须有 ref、display_name，可引用专题 |
| 语义模型根、数据集、关系、指标 | nonportable_extensions 中唯一 vendor_name=SEMANTICA 的 data | 根可省略。数据集声明粒度，关系声明稳定键和证明，指标须有 ref。详见 S17.2 |
| 独立 Mapping 根 | 同上 | bindings、segments。按概念、模型与有序逻辑字段核对标准映射、标识关系和角色 |

YAML 路径限 `ontology/*.ontology.yaml`、`semantic_models/*.semantic_model.yaml`、`mappings/*.mapping.yaml` 各一层。专题路径为 `knowledge/<domain>/<slug>.md`。拒绝内嵌映射、两处文档 `iri` 和非 JSON 标量。按 Schema 与整树名称验证。数据集内部标识为 `model.dataset`，字段再加 `.field`。公式名称按数据集与实际指标名解析，禁止从 `ref` 推断。

单文件 validate 和批量 validate-batch 使用相同校验。批量 files_summary 回传 structured_doc、normalized_yaml 与 diff_text。传入 baseline_files 时必须与本项目当前完整基线的路径、提交及 YAML 逐一一致，重复、缺漏或内容变化均返回 valid=false 和 SEMANTIC_BASE_COMMIT_CONFLICT。手工 proposals 核验 knowledge:assets，可带 preview_manifest_sha256，重新校验不一致返回 409。其他来源、审校队列和裁决核验 distill:manage。在审校队列中改动手工稿文件还要核验 knowledge:assets。批准绑定 project_id、proposal_id、revision、base_c_commit、base_commits、manifest_sha256、evidence_sha256 和审批人。Git 完成后才由提交事件交付 commit_sha。构建复查批准记录和每个文件的摘要。GET `/api/v1/knowledge/{project_id}/zone-c/published` 要求 knowledge:assets，返回 release_id、commit_sha 和 items 中的 entity_ref、file_path、display_name、definition。省略 release_id 读取当前发布，指定时必须命中该发布。未发布不从 Git 或提案补读。共享发布读取与回滚目标须具有匹配的 ossie_revision，缺失或不匹配返回 409 OSSIE_REVISION_MISMATCH。

指标 ai_context 只接受 synonyms、examples、instructions。所有公开字符串（含对象名、说明、展示名及上下文）均不接收 A 区路径、文档标识或原文链接。拒绝这些位置的 HTTP(S) 和 file 链接，所有键值禁止 NUL。概念名保留锁定版 BUILT_IN_CONCEPTS 以及项目额外保留的 Timestamp、Double、Binary、Time。数据集和字段归语义模型。以 dataset:<模型名>.<数据集名> 区分各自获批的 B1 快照。即使引用同一物理表，也分别按所属语义模型文件的审批修订核对。

S17.8 采用 0003 对 ADR 0002 第 5 条的输出调整。`search_knowledge.c_zone_hits[]` 和 Web 引用保留稳定资产标识。精读原样传 `source_path` 到 `path`。服务端逐次核验身份、项目、固定发布、文件摘要、实时撤回及已登记目标。YAML 省略锚点须恰有一个可读目标，多项返回 `ANCHOR_REQUIRED`，传行号返回 `YAML_LINES_FORBIDDEN`。单资产视图的 `references` 只列新核验并登记的目标。对整篇可见的专题只返回一条 `ref`、`source_path`、首章 `anchor`、`start_line`、`end_line` 和 `section_count`，可按需读取 `p1` 至 `pN`（N 为本版章节数）。单独搜索某章不会授予其他章的锚点权限。专题锚点如 `p1`，可选范围须在章内，无锚点且无行号只在整篇可见时读全文。两类共用 32768 字符，Web 按轮、CLI 按会话累计，重复搜索不重置，超限返回 `READ_BUDGET_EXCEEDED`。检索调试的 `ref` 与评测排名用 `knowledge:…#p1` 区分章节，命中章节也计入所属专题。纠错目标使用稳定 `ref`。定位信息不授予 SQL 资格。

Web 从命中项沿已登记的指标及专题引用按需精读，每次重验授权、固定发布与剩余额度，同一轮去重。历史引用按结构化依赖、实时物理变化、关联证明和撤回状态收紧详情，内部依赖不进入 SSE。冻结策略取固定版与当前版的交集，不改写签名清单。旧专题引用缺少锚点时，成功工单只记录专题标识。

S17.5 的证据事件与固定发布回读见下文。

### S17.9 查询目的与本人确认

- `business_metric` 由 S10 在本轮原问题、同版可见证据和本人澄清结果中确定。目标必须包含指标，维度、切片、表名、可读路径或 SQL 本身均不足以取得执行资格。显示名与同义词匹配、同名分组统一按 `casefold()` 比较，候选显示保留原文。Web 和 CLI 有同名歧义时须先澄清。
- `can_generate_sql=false` 表示本轮不可取数。已发布待绑定指标按原授权精读业务公式，只有业务冲突或必要例外未落实的禁用指标只展示同版获准的定义和引用，不恢复原始映射读取权。执行限制用 `execution_notice` 传递，在对话正文及 MCP 提示中展示。能解释的请求不因取数限制登记知识缺口。
- Web 问答的 `physical_check` 仅接受有 `ask:chat` 权限的本人在数仓工作台另发完整问题 `独立物理核查 catalog.schema.table 列名,列名`。仅限该表和列集合，列包含筛选与分区列，输出不得另起别名。沿用三重校验、同版映射与个人凭据。编辑原业务 SQL 无法更换目的。确认页和结果显示「仅核对物理数据，未核验业务口径」。物理 CSV 和 XLSX 首行为此提示，JSON 为 `{notice, rows}`，业务导出保持原格式。
- 原十项 MCP 工具及输入保持不变。`validate_sql` 的 `valid` 仅表示检查结果，另返回 `request_type`、`target_refs` 和 `errors`。无本人目的依据时返回 `unknown` 和 `reason`，不含 `plan_summary`。SA 搜索不能代替本人声明。CLI 本人可在工作台解决服务端签发的业务歧义，按选定指标重验，再确认版本。`execute_query` 成功回执包含 `request_type` 和 `target_refs`，物理核查另有 `notice`。
- S17.10 CLI 在 `knowledge_and_query` 范围内提交可核查的未知目的 SQL 时，`validate_sql` 另返回 `physical_request_id`。仅请求存在时才有澄清入口。已知业务口径、歧义、待绑定和禁用请求不能通过改搜表名改选。新会话与客户端参数均不授予目的或执行权限。
- `GET /chat/physical-requests?project_id=…` 返回 `items[]`，含 `request_id`、`project_id`、`sa_id`、`sa_name`、`release_id`、规范化 `sql`、`sql_sha256`、`dialect`、`scope[]`（`table` 与 `columns[]`）及 `expires_at`（Unix 秒）。无可执行版本，独立于 `/chat/plans`。本人以 `{sha256: sql_sha256}` POST 至 `/chat/physical-requests/{request_id}/{action}?project_id=…`。`cancel` 消耗请求并返回空数据。`declare` 锁内复查登录、成员授权、SA、请求和发布，重验三重护栏、映射和关联，不允许输出改名。成功返回带原 `physical_request_id` 且 `confirmed=false` 的 `CliPlan`，不提交 DTB。过期、被替换或已处理的请求返回 409，重新读取两份列表恢复状态。
- CLI 的 `physical_check` 使用 `plan_summary.physical_scope` 数组列出各表和全部引用列，Web 问答沿用单表对象。原登录会话核对实际 SQL、表列、方言与版本，以 `{version, sha256}` 单独确认计划。仅原 MCP 会话可用原始或规范化 SQL 与同一方言执行，重试返回同一执行号。请求、发布及回滚标记、用户、登录态、SA、MCP 会话、检索轮次、SQL 摘要、方言和范围绑定在一起。重验、变更、撤权或到期后须重新声明并确认，计划不延长请求的 15 分钟期限。
- Web `sql.validated`、重验、历史回放、MCP 校验与 CLI 确认列表共用 [PlanSummary](../../backend/src/semantica_agent/modules/query/summary.py) 的公开字段允许列表。`plan_summary` 仅含 `request_type`、`target_refs`、`target_names`、`dependency_digest`、`origin_digest`、`physical_scope`、`version`、`sha256`、`dialect`、`release_id`、`mapping_commit`、`batch`、`selected_refs`、`refs`、`preview_limit`、`expires_at`、`time_filters`、`filters`、`row_limit`、`tables`、`partitions` 和 `result_target`。`physical_scope` 在业务查询时为 `null`，Web 物理核查时为单表对象（含 `table`、`columns`），CLI 物理核查时为表列对象数组。两类查询的 `result_target` 均为「本次会话的个人查询工作区」，物理提示根据 `request_type` 单独展示。内部 `manifest` 与将来新增的内部字段不进入摘要。
- 依赖摘要覆盖同版证据、递归业务与表达式依赖、映射及关联证明。来源摘要绑定用户、项目、会话、消息或 SA、问题或澄清、发布与回滚记录。普通 Web 重验要求原 `ChatRun` 的项目、用户、会话、消息、发布均匹配且已完成，并保有原 `sql.validated` 事件。缺失时不签发新摘要。服务端持有规范 SQL 和完整计划。执行记录按本次版本返回目的和指标名，旧记录目的为 `unknown`。
- Worker 在持久化提交意图前检查剩余租期，进入网关方法时仍持有最终判权事务的锁。网关在网络 I/O 前同步释放事务。进入网关前已生效的禁用、撤权或发布切换阻断提交。确认没有提交的短租约失败记为 `QUERY_LEASE_END`。网关返回后、轮询、下载及结果发布前均按原确认版本复核。请求在途期间资格失效时不放行结果，已发出的请求无法撤回。
- 提交编辑或重验即废止旧确认，失败也不恢复。本人确认、同版重放及实际提交前重验权限、发布、目标、依赖和实时禁用。失效返回 `QUERY_PLAN_STALE`、`QUERY_RELEASE_CHANGED` 或带具体原因的 `QUERY_TARGET_INVALID`。无新绑定字段的旧计划不可确认。

### S17.2 作用域和执行证据 · #121

沿用 S17.1 的文档版本、闭合容器和审批流程，以下内容取代首票的单数据集、单字段和 SUM 限制。只读旧发布缺少指标索引时不能用于指标取数，需从已审原生文件重新构建。OpenAPI 和 MCP 字段结构不变。

| 对象 | S17.2 约束 |
| --- | --- |
| 本体 | ValueType 继承 String、Integer、Decimal、Date、Timestamp、Boolean 之一。EntityType 的 identify_by 按顺序列出指向值类型的单目标 relationships。关系 annotations.semantica.type 可为 identified-by、related-to 或 mutually-exclusive，标识关系须与 identify_by 一致。 |
| 数据集与关联 | 数据集扩展 grain 为有序逻辑字段名，不能声明 primary_key。模型 relationships 用 from、to、from_columns、to_columns、cardinality，扩展含 ref、is_default_join，可选 partition_alignment（from、to 逻辑字段）和 quality_report_sha256。执行只接受唯一默认、完整对齐的 ManyToOne 或 OneToOne，核对两端粒度、B1、当前授权报告及语义模型文件审批，撤销时沿依赖禁用。 |
| 指标 | 数据集和模型指标的扩展均需 ref。支持 supported_dimensions、unsupported_dimensions、dimension_roles（概念 ref 到角色）、unit、approval_policy（manual_required）。数据集指标可声明 required_filters，日期参数使用 `day_num BETWEEN :start_day AND :end_day`。metric_variants 每项为 name、sql，未明确变体时阻断。expression.sql 必填，Doris 和 Presto 补充表达式须与标准 AST 等价，无法证明时禁用该方言。 |
| 模型级派生 | 只用 `AGG(dataset.name)` 访问本模型数据集指标。depends_on_metrics 保留原业务依赖，省略时按表达式解析。多级候选提交已展开标准式，校验同数据集、过滤、窗口、维度角色及完整上游子树。依赖缺失、成环、作用域错引或结构非法直接拒绝。结构合法但无法证明等价时，仅允许批量预览和 S11 手工草稿留审。发布将 expression_dependencies 和业务依赖都纳入影响传播。 |
| 独立 Mapping | 每对本体和模型唯一。根扩展 bindings 用 ref、concept_ref、有序 fields（dataset.field）定位 object_mappings，可附 relationship_path、role_alias、filter_predicate。复合标识用有序 referent_mappings，composite_keys 为同序字段短名。独立 segments 每项为 ref、display_name、dataset、filter_predicate，可单独使用并保留空 concept_mappings。 |

批量预览的 `impact_summary.scoped_assets` 按 ref 输出受影响项的 scope、detail，`affected_metrics` 覆盖未编辑下游。S07 固定 `metric_index.dataset[model.dataset.name]`、`metric_index.model[model.name]` 和反向 `by_ref[ref] = [作用域类别, 限定名称]`。S09 从同版有效证据核对索引、所选角色及物理列。成功时 `catalog_schema.detail` 分别列出切片和绑定的 `ref.filter_predicate` 以及指标的 `ref.required_filters[i]`，相同谓词保留各自的依据。

`impact_summary.pending_expansions` 在有待核实候选时列出 `ref`、`depends_on_metrics` 和 `reason`。S11 每次保存手工稿时根据完整候选树重算对应的 `pending_items`，记录 `target_ref`、`depends_on_metrics` 和 `description`，强制 `required=true`、`status=UNRESOLVED`。手动改状态不能解除阻断。修订通过等价核验后移除相应的自动核验项。审批、提交和构建使用严格校验。

选择绑定必须实际使用其全部物理字段，只有切片或绑定时，分组及额外过滤也须受所选绑定约束。复合键的物理来源必须互异。关联证明摘要保留原始表达式，排除运行时派生的 `blocked_dialects`。方言补充在 AST 等价对比前按 S09 白名单检查原始函数名。

### S17.3 本体场景与待绑定指标 · #122

本节取代 S17.1 的本体根限制及 S15 独立场景文件和原文引用约定。仅在 `ontology/*.ontology.yaml` 根 `annotations.semantica` 内增设下列可选数组，`schema_version` 仍为整数 1。项目内按稳定标识唯一，跨域引用只在同项目完整候选树内解析。

| 数组 | 条目契约 |
| --- | --- |
| `scenarios` | `ref` 为 `scenario:<domain>__<key>`，必填 `display_name`、`description`、非空 `metric_groups`。每组含 `name`、非空 `metrics`。可选 `concept_refs`、`ai_context`（`synonyms`、`examples`、`instructions`）、`overview_metrics`。概览须为分组成员子集。 |
| `pending_metrics` | `ref` 与正式指标共用 `metric:<domain>__<key>`，必填 `display_name`、`business_formula` 和 `pending_reason`，可选 `scope`、`unit`、`depends_on_metrics`。业务公式禁止物理 SQL 和表列。直接依赖须存在且无环，正式指标禁止依赖待绑定项。 |

- `GET /api/v1/knowledge/{project_id}/zone-c/scenario-editor` 无选择时返回 `ontologies`，以本体路径为键。传 `scenario_ref` 或 `proposal_id` 加载整份本体。`POST .../zone-c/drafts` 使用 `file_path`、`scenario_ref`、`base_commit`、`a_snapshot_ref`、`expected_revision`，修订时附 `proposal_id`。`operation` 针对场景，新增时追加到末尾，删除时省略正文。预览与 S11 文件操作均为本体 `update`。保存冲突返回 409，基准冲突在 `data.current` 返回最新基准及正文。保留当前输入，手动重载后复核。
- `GET .../zone-c/entities/scenarios` 支持 `target_ref` 反查，详情含 `file_path`。分组与概览逐成员返回 `binding_status`、`pending_reason`、`sql_eligible`。`pending_binding` 保留业务说明，永不授予 SQL 资格。`bound` 仍需核对当前发布和执行资格。`GET .../zone-c/entities?entity_kind=metric&binding_status=pending_binding` 可筛选待绑定项。
- `POST /api/v1/distillation/{project_id}/proposals` 可用 `source=manual`、`title`、`unassigned_metric`（同待绑定条目）和 `evidence_items` 或 `evidence_refs` 单独登记待归属本体，须有 `knowledge:assets` 与 `distill:manage`。无文件、不可批准，详情在 `impact_summary.unassigned_metric` 保存口径。同项目同标识重复证据复用原修订，新证据合入同提案的新修订。不同口径或标识已占用返回 409。`PATCH .../items/{proposal_id}/draft` 提交 `expected_revision`、`ontology_path` 和可选 `summary_note`，服务端用原标识和证据生成本体修订，再走人工审批。
- 待归属提案绑定本体后至提交前，同口径重跑关联原提案，保留已冻结文件与修订。不同口径或绑定时与其他活跃提案冲突返回 409。PATCH 逐一比对原修订涉及的本体文件提交号，变更后须重载复核，不能用旧正文刷新基准。
- 转正批次同时移除待绑定条目并补齐正式指标与必要映射，`impact_summary.promotions` 记录原定义。先移除再新增同标识时，仍从本项目已提交的本体历史恢复最近的待绑定定义，重验业务依赖和 B1 物理资格。S07 完成隔离后复查转正节点和执行证据，缺失、被隔离或失去资格均阻断发布。场景和待绑定项写入发布图与 `zone-c/published`，待绑定项不进入执行索引。S09 在所选发布内拒绝取数。MCP 工具输入输出结构未变。

### S17.4 专题、段落取证与披露 · #123

- 数仓项目在同一文件入口接收 `knowledge/<domain>/<topic_key>.md`。域和主题键各自匹配 `^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$`，按 `knowledge:<domain>__<topic_key>` 定位。首个 `#` 标题供展示。沿用 `yaml_content` 传递 Markdown 原文，`normalized_yaml` 原样返回，`structured_doc` 只作服务端派生的预览。删除旧路径用 `operation=delete`，同批新增新路径并更新全部引用。
- 概念的 `annotations.semantica`、场景、待绑定指标及正式指标的 SEMANTICA 扩展支持 `knowledge_refs[]`。仅允许 `ref` 和 `purpose`（`background` 或 `explanation`）。整树核对存在性及条目内唯一性。`entities` 支持 `entity_kind=knowledge`，详情列出反向引用。场景列表支持按专题 `target_ref` 过滤。阅读引用不授予 SQL 执行资格。
- S11 创建提案和修订草稿可传 `topic_bindings[]`。每项传 `knowledge_ref`、`section_anchor`、`content_sha256`，以及非空 `source_evidence_refs[]`，每处填写 `doc_id`、`version_id`、`start_line`、`end_line`。服务端从项目已确认快照核对版本、解析器、章节、原文行和摘要。行号从 1 开始，含首尾。`impact_summary.topic_evidence` 按修订保存证据。仅原有证据与标题路径、段落摘要唯一对应时自动迁移。缺证或有歧义的段落标记 `needs_rebind`，须重绑后送审。
- 绑定与 `GET /api/v1/distillation/{project_id}/items/{proposal_id}/revisions/{revision}/topic-sources` 需要当前项目 `distill:manage` 与 `knowledge:assets`，原文对照仅返回该版引用的行。含专题的 `decide` 批准须传 `disclosure=confirmed`，缺失或 `cannot_redact` 返回 409。Git 与 S07 复验获批摘要。发布清单 `topics` 固定路径、提交、正文摘要、章节范围和获批提案修订，`zone-c/published?release_id=...` 仅返回固定发布中的公开专题定义。仅专题项目可以没有 B 区快照。MCP 章节精读见 S17.8。配置自动审批时，符合全部证据、依赖和权限校验的生成提案可按策略确认专题披露并原子进入获批与提交队列，人工入口仍要求明确确认。

### S17.5 同一 Git 提交的证据发布 · #124

- 数仓项目沿用 `POST /api/v1/distillation/{project_id}/proposals`。工作台手工换证传 `title`、`evidence_release_id`、`evidence_base_sha256` 与非空 `evidence_items` 或 `topic_bindings`，省略 `files`。也允许传逐字相同的 `update` 文件与替换依据，此时省略发布号和基准摘要。两种换证入口都需要 `knowledge:assets` 和 `distill:manage`。按目标提交替换后的完整证据集合，未指定目标保留仍有效的审批。结构化条目须有 `target_ref` 和 `source_type=zone_a`，来源按 `doc_id`、`version_id`、`start_line`、`end_line` 核验。专题沿用 S17.4 段落绑定。
- 发布目录另返回可空的 `evidence_base_sha256`。仅当前发布、Git HEAD 与发布提交一致且具备换证权限时提供。该摘要绑定项目、发布号、当前提交与按提案排序的最新获批换证记录，包括正在等待构建的审批。固定发布的 `evidence_manifest` 和 `evidence_sha256` 保持原值。前一构建尚未结束时可按最新基准继续换证。发布号路径缺少基准或基准过期返回 409 `EVIDENCE_BASE_CHANGED`。工作台保留输入，刷新当前目录并复核目标标识、锚点与定义摘要后才允许人工重试。
- 文件修订与纯证据修订在 `impact_summary.evidence_parents` 按已有文件路径冻结所继承的审批修订 ID。创建与 PATCH 在项目锁内重验换证权限和父修订。批准和首次写 Git 前再次核对，冲突返回 409 并保留原修订。Git 已写入的中断恢复沿用原提交核验。重复送审同一证据时按指定资产或段落实际归属返回原审批提案。目标分属多份审批时返回 409 `EVIDENCE_MULTIPLE_OWNERS`，需分别核对。
- 文档治理预览的 `pending_reviews` 计入待审校提案、尚待提交的文件修订和当前发布未覆盖的获批纯证据修订。当前发布清单已完整覆盖该提案及修订号时，不再因其没有 Git 提交而阻塞关闭在线召回或冻结归档。
- 详情 `impact_summary.evidence_only=true` 时，`evidence_changes[]` 按 `entity_ref`、可空 `section_anchor` 展示 `definition_sha256`、`previous_proposal_id`、`previous_revision`、`added` 和 `removed`。批准须核对 `expected_revision`、`expected_manifest_sha256`、`expected_evidence_sha256`，专题仍须确认披露。已批准的纯证据提案保持不可变，后续换证重新送审。`commit_status=evidence_only`，不创建 Git 提交任务。`build_job_id` 为待构建事件，`delivery` 另列执行任务、失败、`published_release`、`current_release` 和 `effective`。
- 审批和 `s07_build` 的 `pending_dispatch` 事件同事务写入。载荷为 `project_id`、`proposal_id`、`revision`、`base_commit_sha`（修订的 `base_c_commit`）、`manifest_sha256`、`evidence_sha256`（审批证据摘要）。文件变更仍只由成功的 `ZoneCCommitRun` 产生提交事件。首次发布沿用全量构建。增量消费与发布切换复核基准、事件归属和当前权限，待发布换证还须有 `builds:manage`。发布事务仅确认实际覆盖的批次、提交或完整修订。失败保留原指针和待处理换证事件，已被后续修订替换的事件保留待处理记录。
- S07 以确定性完整清单去重，包含项目、A 快照、B 批次、C 提交、索引配置、`build_contract_version` 和 `evidence_sha256`（按稳定标识、段落排序的获批清单摘要）。`GET /api/v1/knowledge/{project_id}/zone-c/published?release_id=...` 可固定读取本项目已发布历史版本。仍需当前 `knowledge:assets`，撤回即时过滤。未指定版本读当前。未命中、跨项目发布或缺少本版清单返回 409。导出和目录均可固定历史发布，均按当前授权和证据复查。
- 发布目录新增 `build_contract_version`、`evidence_sha256` 与 `evidence_manifest[]`。可见条目包含 `entity_ref`、可空 `section_anchor`、`definition_sha256`（段落为正文摘要）、`proposal_id`、`revision`、`source_evidence_sha256` 和该修订的 `evidence_sha256`。原文定位留在受限审校侧。MCP 十项工具与输入输出不变。

### S17.6 跨篇迁移与逐条审校 · #125

业务文档沿用 S16 的 `full`、`incremental`、`selected` 预览及发起接口。目标范围决定要迁移的术语，取证仍限同一项目的授权冻结发布。数仓任务保留逐目标的预算、检查点和独立核验，最后一个完成的目标在项目锁内归并同批候选。单篇确认、迁移、审批、发布与获得取数资格分别判断。

- S04 和 S16 新任务默认且必须使用 `semantic_v2`。每阶段配置一个推理模型和两个独立核验模型，三个槽位互不重复，逐来源按 `all_required` 双票通过（`quorum_required=2`）。S04 使用 `stage1-semantic-v3`。两位核验者先各自盲读，再按自己的清单审计覆盖和语义等价，多片另作整篇审计。技术缺陷与 `business_questions` 分列，未决项禁止同步。
- S04 按连续来源和容量分片，不按文档格式、标题、领域词汇或业务样例定制提示、分片或核验；在纯语法层检测到合法 Markdown 表格或合法 fenced SQL 时，可消费只读临时结构索引提供的完整行/语句边界偏好、原表头/标题路径只读上下文与输出密度预估（非结构化文档、Word/PDF、破损表格或伪代码 SQL 严格原样直通、零回归）。只读上下文不计入覆盖。程序按来源和行区间或预登记指针恢复冻结原文，确定性生成提及、候选、问题和义务编号，逐来源登记去向。每条提及恰有一个覆盖关联，义务逐项处置，别名仅限请求内的当前来源。
- S04 协议优先取冻结锚点的内部版本，再查历史语义和旧版检查点，未冻结任务才取当前策略。历史 v2 已完成成果原样可读。未完成的 v2 任务须先对账未知调用，再显式重新规划为 v3。不得补发 v2 请求或按 v3 解释 v2 回执。显式配置 `legacy` 时，启动新任务或重试未冻结任务返回 HTTP 412 `MODEL_POLICY_INVALID`。仅 `app_env=test` 且未显式覆盖策略的遗留夹具保留兼容行为。成功回执除清除未证实物理映射回显并同步更新约束摘要（不改变节点、计划与请求身份）外不可改写，仅按匹配的计划及请求身份复用。
- S16 显式选用 `legacy` 时禁止新建、启动未冻结执行和重新分析，返回 HTTP 412 `MODEL_POLICY_INVALID`。新执行使用 `verify-v3` 和 `semantic-v15`，行为版本为 `stage2-ossie-v1`。发起与 `reanalyze` 均冻结 `pinned_policy_digest` 和三模型预算快照 `pinned_models`。人工补证按 `supplement_id` 重跑受影响执行的提取、审计和归并，`inv_1`、`inv_2` 盲读不接收补证提示。
- `target` 保留冻结身份，公开名称优先采用经安全检查且由两位核验者共同确认的 `display_label`。`source_evidence_refs` 只引用本来源的私有原文，不替代业务陈述或授权绑定。`physical_evidence` 仅限公式陈述，每条至多一份；省略的物理公式或筛选引用仅从原文内可独立回证的物理 SQL 片段收集限制，不以周边散文污染运行级限制。每个必核来源由所有指定核验模型先独立盲读（含来源派生已登记字面量 `literals`、不含候选或提及），再按各自清单逐项核查，修复后仍需全员复核。任务发现阶段按授权冻结证据确定性分诊靶点（过滤纯物理/纯导航项并审计留痕，保留需安全展示名的实质语义靶点）。提示、取证和核验不依赖文档格式、标题、领域词表或来源风险关键词。不同单位的关系交给独立核验或人工审校。
- S16 只按冻结来源内的行区间或预登记指针恢复引文、公式和筛选依据。程序确定性生成规则及义务编号、分组和覆盖关系。`u`、`r`、`o` 别名分别指向提及、规则和义务，仅在本次请求的当前来源内有效。历史 `verify-v2` 成果保留原有显式关联，可照常读取和审批。配置不兼容的未完成执行须先对账未知请求，再走重新分析流程。对于 Markdown 冻结文档，S16 可向提取、盲读清单、审计与修复透传同文档纯语法只读结构上下文 `readonly_context`（受限字节上限的 `heading_path` 与完整 `table_header`，为空则省略）；该上下文仅辅助理解继承范围与表头列义，不计入证据所有权、指针解析、已登记字面量或覆盖率统计，不改变独立归并（`reduce`）提示。
- S04 持久化来源局部细分决定及子请求身份，恢复时沿原树复用成功回执。新计划按 `obligation-patch-v1` 修复，已冻结的 `replacement-v1` 按原协议恢复。同片阻断、核验不完整或物理安全拒绝仅冻结相应来源，其他可修复来源仍可独立修复。全部修复子请求共享首轮目标、原提取、清单、初始票及依赖摘要和唯一一轮额度。只允许修改明确授权的记录，合并保留原阻断及失败单元。所有原核验模型按各自原盲读清单复核实际变更及必要依赖（含变更问题的双方），未受影响的票保持不变。复核不再触发修复，未决阻断禁止整篇暂存和同步。
- 逐请求冻结模型、角色、阶段、输入摘要及调用编号，恢复仅复用匹配的成功回执。单篇每次尝试至多重试一次已确认的无效 JSON，未知结果先对账再传 `reconciled_call_id`。跨篇按配置的批次额度与续扫上限调度，自动续扫不得绕过对账或权限复核。
- S04 生成和核验按 `statement_type` 区分 `process`、`definition`、`formula`、`exception` / `boundary`、`reference`、`skip`，明确的场景成员关系用 `scenario`。S16 对说明类只核对原文、范围和类别。否定、条件、公式不能借跳过或仅引用消失。确认跳过须有已确认来源和两阶段一致结果，无需生成资产。
- `GET /distillation/{project_id}/synthesis-runs/{synthesis_run_id}` 和任务执行列表的 `coverage` 新增 `required_statements`、`routed_statements` 与 `destinations`。原分母和核实率按出处统计。一处多条陈述分别计数，同一条陈述在不同原文出现时保留每处依据。
- 原 `GET .../synthesis-runs/{synthesis_run_id}/evidence` 和新增 `GET /distillation/{project_id}/synthesis-reviews/{proposal_id}?expected_revision=1&page=1&page_size=20` 均返回 `SynthesisEvidencePage`。前者按执行版本读取，后者只查当前审校修订，`version` 为修订号，过期返回 409。需要当前项目 `distill:manage`、`knowledge:assets`、`ask:chat` 和冻结来源授权，响应 `no-store`。未成稿的分歧在执行证据中核对。
- `rules[]` 保留指纹、状态和理由，增加 `destination`、`target_ref`、`paragraph`、`proposal_id`、`scope`、`effective_from`、`effective_to`、`conflict_quote` 与 `alternatives[]`。仅业务分歧返回冲突陈述，双方按 `anchor` 追溯。已发布对照项含 `ref`、`path`、`definition`。缺证、格式、调用或预算失败不作为双方口径。`process`、`metric_candidate` 为归并中间状态。终态包括 `topic`、`rule`、`concept`、`scenario`、`metric`、`pending_metrics`、`unassigned`、`reuse`、`reference`、`skip`，`conflict` 需审校。待归属提案单独保存，沿用 S17.3，待绑定标明不能取数。
- `SynthesisRuleLink` 的 `display_name` 为可空业务名称，`mapping_refs` 和 `topic_owners` 分别列出绑定标识和专题引用方。普通定义或独立专题允许空数组。
- `coverage.recovery` 为可空的恢复提示。历史迁移 `MERGED` 链接缺少去向、应有的目标标识或结构化语义摘要时，`blocked=true`，执行详情 `blocker` 同步提示。审批返回 HTTP 409 和 `SYNTHESIS_REANALYSIS_REQUIRED`。按执行版本调用 `reanalyze` 后，需在原提案显式采纳新预览。原生候选无法恢复或其他目标的冻结发布已变时，重新发起完整迁移。旧记录不自动补造去向。
- 在 `semantic_v2` 策略下，独立核验允许等价表述和拆合，不要求规范化陈述出现次数或规则指纹相同。冻结的 `legacy` 任务沿用原规则。审批仍精确复验冻结内容、指纹、证据和清单。否定、条件、例外和生效限定不可归为背景或跳过。有效期按闭区间比较，不交叠的同名口径可分别登记。匹配规则和场景时采用业务内容及成员集合，复用人工标识。正式指标核对表达式、单位、适用范围、过滤及变体。已核验业务口径仅因物理源未指明或仅含逻辑表名、缺少来源表/公式或固定筛选所需物理列/粒度列/B 区粒度候选、包含未编译的强制条件/例外/生效期/精度约束或超出当前可执行单表算术/比率语法的公式时，可保留为无执行资格的待绑定指标（`pending_metrics`，`sql_eligible=false`），保留可安全披露的业务公式和 `pending_reason`。新发现的强制例外若影响既有已发布可执行指标，仍须经 `metric-impact` 阻断复核。真实业务冲突、显式粒度矛盾、权限/快照策略拒绝与归属不明仍留在阻断项，客户可见内容不得泄露敏感凭据或未授权内部路径。
- 人工、自动和批量批准均复验 `expected_revision`、`expected_manifest_sha256`、`expected_evidence_sha256`，逐条核对结构化目标的冻结语义摘要、已交付事实、专题段落内容、原文版本行范围和引用方。篡改或仅剩分类标签返回 HTTP 409，不产生批准决定和提交任务。首次自动批准还须回查每份 S04 快照的 `semantic_audit_receipt_sha256`、关联的 `batch_plan_sha256`、逐调用回执和适用的跨片票 `doc_cross_piece*`，以及 S16 冻结计划和实际批次的双核验记录。缺票、身份不符或人工干预均不得自动批准。
- 单目标重新分析使用同修订、同冻结发布的其他有效目标共同规划，采纳预览时同步推进其余目标的修订号。未采纳前保留原稿和原依据。
- 本体根 `annotations.semantica.rules[]` 为闭合的非公式规则。必填 `ref=rule:<domain>__<key>`、`display_name`、`description`、`scope`、非空 `concept_refs`，可选 `conditions`、`exceptions`、ISO 日期 `effective_from`、`effective_to`。整树检查标识、概念引用和日期顺序。专题按 S17.4 绑定段落，来源位置不写入 C 区。十项 MCP 核心工具的输入输出保持不变。
- 定义的逻辑字段或显式表列经冻结 B 区证明后，可新建最小数据集和首份独立 Mapping。同表同粒度复用模型，按 `(ontology, semantic_model)` 复用 Mapping，标准 `concept_mappings` 与 `SEMANTICA` 扩展 `bindings` 严格一致。下游规划与校验已支持角色别名和有序复合键的原文依据复核与阻断（S04 单篇提取线协议尚未自动输出 `proposed_role_alias` / `proposed_columns`）。同批维度绑定和可执行指标在同一候选树解析，失败原子回滚相关变更。
- 缺少显式表列候选且有绑定需求的定义或公式可按项目、发布和清单摘要受限召回 B 区候选；下游已提供受限召回索引与候选确认复验能力，当前主链路台账尚未将 `recalled_candidates` 贯通至自动写入 Mapping（仅用于受限核对与审校提示），同名或相似度不能作为绑定依据。
- 逐行保留筛选对象、条件、比较符、取值、用途、例外及出处。`required_filters` 仅编入已证明的必选或已确认固定的约束，不强制可选条件或示例。成稿从结构化字段和 `knowledge_refs` 可达的 Markdown 段落逐条核实交付。流程与专题按业务域、目标和范围路由，跨文档关联逐来源核实明确引用，不按整域拼接或批量挂接。
- 维护者批准的 Plan B P0 例外仅适用于经固定 B 区快照证明的单源 SQL 变体（含经方言与除零语义证明的单表算术、比率与取整聚合表达式）。C 区为空时可直接生成 `semantic_models/` 候选，不虚构本体或映射。成稿和审批均须通过 `analyze()` 的 `sql_eligible` 校验。证明不足且属于安全/冲突/归属不明阻断时仅生成无文件的只审阻断提案，禁止批准或执行。Wave G 降级准入：在快照有效且业务口径已独立核验、不存在真实业务冲突、显式粒度冲突或来源拒收的前提下，因缺失物理源/表/列/粒度、存在未编译强制约束（条件/例外/生效期/精度）或暂不可执行公式导致无法编译为可执行指标时，生成本体 `pending_metrics`（`sql_eligible=false`）。仅当 Ossie 无法完整表达业务含义时关联 `c_zone/knowledge/<domain>/<slug>.md` 解释专题，不为纯技术诊断生成专题。该指标不生成语义模型、映射或物理绑定，晋升为可执行指标前须核验全部未编译义务已落实，且公开内容保持业务安全。数据集未声明粒度仍无取数资格；显式粒度冲突、非法粒度与来源策略拒收始终进入只审阻断。

#### 迁移可读性投影契约

以下为迁移任务与审校接口的可读性只读扩展（随可读性 API 集成同步写入 OpenAPI 与前端类型）。沿用项目及冻结来源授权，缺失的投影不能推断为零项或核验通过。

- `MigrationTaskSummary.asset_summary` 可空，按完整任务跨分页统计。`ontology`、`semantic_models`、`mapping_files`、`bindings`、`topics` 各以 `_created`、`_reused` 后缀区分新增与复用。`pending_metrics_count`、`evidence_blocked_count`、`conflict_blocked_count` 分别统计待绑定指标、待补证和待裁决数。`complete=false` 表示统计不完整。
- `SynthesisRunDetail.verification_receipt` 可空。依据冻结计划、真实 `BatchRecord` 和 S04 快照回执返回 `protocol`、`rules_version`、`primary_model`、`verifier_1_model`、`verifier_2_model`、`stage1_status`、`stage2_status` 和两位核验者各自的通过票数与总数（`verifier_1_passed`、`verifier_1_total`、`verifier_2_passed`、`verifier_2_total`）。`auto_approval_eligible` 可空，`auto_approval_blockers` 列出脱敏原因。历史状态无法核实时为 `unknown`，不得按当前平台配置反推。
- `SynthesisRuleLink.target_display_name` 为可空目标名称。`mapping_status` 可空，取值为 `bound`、`reused`、`not_required`、`missing_evidence`、`candidate_pending` 或 `unknown`。`mapping_details[]` 按权限解析绑定、概念、模型、逻辑字段、角色、筛选、来源表和复用状态。`topic_details` 为可空对象，含专题标识、标题、段落锚点、写入理由、引用方名称和独立专题标记。
- `SynthesisRuleLink.filter_facts[]` 按 `fact_id` 返回 `kind`、`purpose_label`、`public_text` 和可披露的 `predicate`。`structured_target` 标明结构化去向，`topic_paragraph` 定位专题及段落锚点，`issues` 列出缺少取值、仅剩分类、未找到段落或引用方等问题。`source_lines` 与完整来源坐标用于反查文档、版本和起止行。

### S17.7 来源撤回与逐项恢复 · #126

数仓当前身份按请求重新判权。移除成员、撤销权限或 SA 只限制对应身份。普通原文改版保留已审发布，待新修订复核。项目撤回、审批失效或取证损坏按固定发布逐篇过滤专题、分片、历史引用、目录和导出。背景引用不提供 SQL 资格。即使回滚，旧发布仍须复查授权与运行时禁用。

- 审校人确认影响当前口径时，调用 `POST /api/v1/distillation/{project_id}/items/{proposal_id}/metric-impact`。请求包含 `release_id`、`ref`、`revision`、`evidence_sha256` 和 `cause_code`，可选 `recovery_for`。须同时具备 `distill:manage` 和 `knowledge:assets`。支持 `business_conflict`、`missing_exception`、`deprecated`、`unknown`。无法穷尽时按模型及其下游阻断，交人工复核。
- 未形成提案的覆盖分歧可由审校人调用 `POST /api/v1/distillation/{project_id}/synthesis-runs/{synthesis_run_id}/metric-impact`，提交 `release_id`、`ref`、执行 `version`、规则 `fingerprint` 及 `cause_code`。沿用 S16 冻结来源授权，另需 `ask:chat`。冲突须匹配原规则的目标或对照项，必要例外或范围不明须指向必要陈述。未确认的分歧沿用原候选阻断流程。两个接口均返回信封内的原因 ID 字符串。发布、证据或执行版本冲突返回 409，拒绝以 Markdown 推断执行资格。
- 运行时账本按项目、稳定引用、定义摘要、原因码和触发证据去重。物理批次、关联报告、来源事件和证据核验另产生 `physical`、`join_proof`、`source_withdrawn`、`evidence_damaged`。固定发布展开公式和声明依赖，环及其下游隔离。禁用时 `sql_eligible=false`。历史负面记录独立于生效指针。
- 解除业务原因时，在修复提案审批并提交后，用该提案的修订和证据摘要调用第一条接口，`recovery_for` 指定原原因 ID，`ref` 和 `cause_code` 必须一致。此操作只登记待发布复核。构建复查目标审批、提交、定义、执行条件及资格，成功发布才封存对应 `recovery_proofs`。按 [ADR 0004](../adr/0004-declarative-bc-reconciliation.md)，B 区物理缺列/漂移改为实时契约核验，不再跨批次累计持久化恢复依据；关联仍须重新取得有效质量证明。其他未解的非 B 治理原因（`evidence_damaged`、`source_withdrawn`、`business_conflict`、`missing_exception`、`deprecated`、人工确认的业务 `unknown`）仍然阻断，旧版不继承新证明。
- 按 [ADR 0005](../adr/0005-pure-index-build-and-live-sql-schema.md)，构建与影响核验解耦：`GET /api/v1/builds/{project_id}/jobs` 在同一读视图返回 `current`、`active_job_id`、`latest_b_version`、`b_index_equivalent`、`latest_c_commit`、`latest_c_evidence_pending`，并支持可选 `job_id` 参数返回同项目 `focused_job`；作业项携带 `index_zones`、`published_at`、`reused_chunks`、`retry_pending`。`GET /api/v1/builds/{project_id}/dtb-pull` 批量派生 9 态 `build_status`，返回页无关 `latest_collection_batch`、统一解析的 `current_batch_id` 与结构化 `circuit_breaker_detail`。物理漂移与取数资格按最新已交付 `B_latest` 实时核验。十个 MCP 工具及其 Schema 保持不变。

- `mapping-ledger` 和 `entities/scenarios` 只指定 `commit_sha` 时，专题须在该提交的每份已发布证据清单中都可见。缺少可核验发布时不输出专题。`published?release_id=…` 则按指定发布的审批修订判定。发现快照或审批损坏时持久化 `evidence_damaged`，即使还原底层数据，原审批仍被隔离。后续版本需通过替换受损依据的审校和发布。历史引用按项目类型处理，数仓过滤撤回来源和不可见专题，纯知识项目保留已签发的历史锚点。
- 关联质量证明按关联引用和报告摘要归类，过期、撤销、报告不可核验均为 `join_proof` 且独立生效。B 区物理缺列或类型漂移改为基于 `B_latest` 实时核验（存量账本按单条原因 ID 剥离历史 B 物理原因，不误删同一资产上的非 B 治理限制），不再逐批累计物理恢复依据；缺失物理依赖的路径仅可解释、不可生成 SQL，待 B 恢复或 C 修复发布后自动恢复。业务冲突、必要例外、废弃和范围不明按所读定义摘要判定。部分裁决发布把尚未解除的同指标原因绑定到该次发布的定义，不反向污染其他历史定义。恢复可匹配目标文件实际提交或候选树提交，仍须核对目标审批修订。

### S17.11 原生 Ossie 导出 · #130

`GET /api/v1/knowledge/{project_id}/export/ossie` 要求活跃数仓项目和当前 `knowledge:assets`。省略 `release_id` 读取当前发布，指定时只读取本项目已发布的该版本。每次预览和下载复查成员、权限、B 区授权范围、撤回、证据损坏、关联证明与运行时禁用。无当前发布返回 404，指定版本不可用或跨项目返回 409，权限撤销返回 403。固定 Git 树或锁定校验器不可核验返回 503，输出引用或 Schema 校验失败返回 409。

| `scope` | 随附文件 |
| --- | --- |
| `bundle`（默认） | 可移植的 `ontology/*.ontology.yaml`、`semantic_models/*.semantic_model.yaml`、`mappings/*.mapping.yaml` |
| `ontology` | 仅本体 |
| `semantic` | 仅语义模型 |
| `mapping` | 独立 Mapping 及其按名称引用的本体和语义模型。没有可移植绑定时仅提供报告 |

`preview=true` 返回信封内的 `OssieReport`。默认下载 ZIP，其中 `report.json` 与预览 data 相同。`export_scope` 和 `scope_description` 描述选择的范围，`scope` 和 `scope_hash` 记录 B 区目录范围。`files[]` 列出每份原生 YAML 的 `file_path` 和字节级 `sha256`。`concepts`、`bindings`、`datasets`、`fields`、`metrics`、`relationships` 仅统计随附的概念、绑定、数据集、字段、指标和数据集关联。`compatible` 表示存在已通过校验的文件，空清单仍可下载报告。

`issues[]` 按稳定 `ref` 和 `reason` 列出该发布的损失。整包和 Mapping 共用绑定、切片、指标约束、方言、关联证明及分区检查，剔除受影响项及下游，重新校验引用和三份锁定 Schema。场景、规则、待绑定指标和受限证据不写入原生文件。`unattached_topics[]` 仅含本版当前可见专题的 `ref`、`display_name`、`file_path`，不含正文或 A 区出处。

两种响应均为 `Cache-Control: no-store`，`X-Archive-SHA256` 是完整 ZIP 的 SHA-256。工作台下载传回预览的 `release_id`、同一 `scope` 和 `expected_sha256`。服务端重新生成归档，摘要变化返回 409 `EXPORT_CHANGED`，浏览器再次比对响应头和实际字节后保存。直接调用可省略 `expected_sha256`。十项 MCP 工具无变化。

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
| `submit_knowledge_correction` | S08 核对本轮已返回的概念或指标，S11 登记 `correction/mcp_correction` | S08-A5 / S11-A5 |
| `submit_knowledge_supplement` | S08 核对防重检索，S11 登记 `gaps/mcp_supplement` 和 `contribution_kind` | S08-A5 / S11-A5 |
| `submit_completed_interaction` | S08 核对会话、项目、本人 SA 和本轮同意，S11 保存完整交互，按轮次版本去重 | ADR 0006 |
| `get_feedback_status` | S11 只读查询当前项目本人 MCP 回执，优先 `receipt_id`，兼容 `item_id` | S08-A5 / S11-A5 |

后三项仅供外部会话。S02 核对当前 `ask:chat` 和项目授权。S03 的 SA 签发与列表使用布尔能力 `allow_knowledge_contributions`，由本人签发时勾选。S11 的项目演化策略由维护者在治理配置中独立开启 `allow_mcp_knowledge_contributions`。两项默认 `false`，旧 SA 不提权。两项提交同时要求这两个开关，项目关闭后有效授权仍可读本人回执。

S08 与 S09 在新登记成功时使未执行计划失效，保留会话。S11 对两种新贡献强制 `manual_all`，向 S18 提供 `source_kind`、补充类型、建议业务域、范围、有效期和冻结来源的 `requires_personal_verification`。传统 `gaps/mcp_gap` 保留原上报和终止行为，不强制逐条核验。

S10 负责按轮次持久化、推送和恢复下列 12 种事件。S08 关联工具调用，S09 产生校验明细，S11 提供缺口编号。验收见 S10-A1 至 S10-A4。

`session.ready`、`tool.call`、`tool.result`、`hitl.clarification`、`plan.proposed`、`clarification.resumed`、`sql.validated`、`gap.reported`、`message.delta`、`run.completed`、`run.failed`、`run.cancelled`。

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
| GET | `/knowledge/{project_id}/zone-a/migration-tasks` | `knowledge:assets`，返回分片进度、锚点、失败阶段及待核对的 `outstanding_call_id` |
| POST | `/knowledge/{project_id}/zone-a/migration-tasks/{task_id}/retry` | `knowledge:assets`，结果未知时核对后通过查询参数 `reconciled_call_id` 指定本次调用，失配或活跃时返回 409 |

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

### S06.5 语义扩展

沿用 `knowledge:assets` 与人工审校。`zone-c/entities` 支持 `rule`、`segment`，详情返回 `definition_sha256`。`POST zone-c/mapping-ledger/preview` 使用模型限定的数据集名。`remap` 只调整语义模型字段的 `expression.sql`。`bind` 要求对应本体和模型已有唯一 Mapping，同时追加标准映射和根扩展绑定，可提供 `role_alias`、`filter_predicate` 和有序 `composite_keys`。保存时按原项目、批次和提交重验单项差异。

### [S15 场景组织与审校](15-business-scenarios.md) · Step 1 复用与扩展

S15 沿用原入口的权限和数据归属。下表描述新增的交互需求，不增加上方 88 条基线契约的计数。开工时按 S06、S07 已合并版本核对实现，对新增请求和返回字段同步评审 OpenAPI、前端类型与授权反例。

| 交互 | 入口与责任 | 验收 |
| --- | --- | --- |
| 场景校验、目录、详情、反向引用 | S06 `validate`、`validate-batch` 按本体和完整候选树验证。`GET /knowledge/{project_id}/zone-c/entities/scenarios` 要求 `knowledge:assets`，支持 `commit_sha`、`a_snapshot_ref`、`page`、`page_size`、`search`、`scenario_ref` 和 `target_ref`。只按资产或专题反查，返回 `knowledge_refs` | S15-A1 至 A3、L16 |
| 编辑、送审、裁决 | S06 场景草稿复用 S11 手工稿。编辑核对 `knowledge:assets`，裁决另验 `distill:manage`，按修订返回冲突与裁决结果。沿用手工入口，不增加蒸馏通道 | S15-A1 至 A3 |
| 原子提交、状态与兼容性 | S06 核验获批内容并提交，S11 跟踪构建请求，S07 提供实际发布与回滚状态。沿用 S06 导出约束 | S15-A3、A4 |

## [S07](07-builds.md) · 纯索引构建与发布

已移除旧 `/builds/diff`、`BuildDiff` 报告与 `dtb_pull_batches.build_status` 静态存储列（迁移 `0075_derive_build_status`），完整请求与响应定义以 `web/contract/openapi.json` 为准。

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| GET | `/builds/{project_id}/jobs` | `builds:manage`。按 `page`、`page_size` 分页，支持可选 `job_id` 精确定位同项目 `focused_job`，返回 `current`、来源比对与 `latest_c_evidence_pending` |
| POST | `/builds/{project_id}/jobs` | `builds:manage`。提交 `full` 或 `incremental` 与 `trigger_reason`，不接受影子发布参数 |
| POST | `/builds/{project_id}/coldstart` | `builds:manage`。空 A、空 C 的活跃数仓项目首次 R0 纯 B 冷启动构建 |
| GET | `/builds/{project_id}/snapshots/{snapshot_id}/rollback` | `builds:manage`。只读预览回滚目标与当前发布差异 |
| POST | `/builds/{project_id}/snapshots/{snapshot_id}/rollback` | `builds:manage`。携带 `expected_release_id` 确认切换生效发布 |
| GET / POST | `/builds/{project_id}/zone-a-policy` | `builds:manage` + `knowledge:assets` + `iam:grant_users`。预览或提交 A 区治理策略切换 |

## [S08](08-retrieval-mcp.md) · 1 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/retrieval/{project_id}/debug-search` | `retrieval:debug` |

## [S09](09-query.md) · 7 项

#52 扩展入口 `POST /knowledge/{project_id}/zone-b/tables/{table_fqn}/sample` 同时要求 `knowledge:assets` 和 `ask:chat`。请求必须带表详情的 `batch_id`，与当前发布不符返回 409。可选列和行数及结果与 [MCP 个人取样](../project-mcp.md) 一致。只使用本人 Dev Key，无凭据返回 412。

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/chat/sessions/{session_id}/messages/{message_id}/revalidate-sql` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/messages/{message_id}/execute-query` | `ask:chat` |
| GET | `/chat/sessions/{session_id}/messages/{message_id}/queries` | `ask:chat` |
| GET | `/chat/queries/{query_exec_id}/export` | `ask:chat`，本人执行，format 为 xlsx、csv 或 json，见 [S09](09-query.md) |
| GET | `/chat/physical-requests` | 本人 Web 登录、项目 `ask:chat`、有效本人 `knowledge_and_query` SA |
| POST | `/chat/physical-requests/{request_id}/{action}` | 同上，`declare` 声明目的或 `cancel` 取消请求 |
| GET | `/chat/plans` | 本人 Web 登录与项目 `ask:chat` |
| POST | `/chat/plans/{plan_id}/confirm` | 本人 Web 登录、项目 `ask:chat` 与有效个人凭据 |
| GET | `/chat/queries/{query_exec_id}/workspace` | 原项目 SA、原 MCP 会话与本人问数权限，仅 CSV、Parquet |

## [S10](10-chat.md) · 19 项

[S18.2](18-workbench-ui.md#分项实施) [#136](https://github.com/Jrebel-i/Semantica_Agent/issues/136) 的会话变更由 S10 负责。既有会话 PATCH、列表与详情补充[本人置顶状态](10-chat.md#本人会话置顶)。[分享改造](10-chat.md#分享单轮问答)沿用单轮快照。计划增加 `POST /chat/sessions/{session_id}/share-preview`，按本人已完成轮次返回只读预览与 `preview_digest`。创建时沿用会话 PATCH，`share` 仅提交 `message_id`、`preview_digest`、`expires_days`。读取、撤销、克隆沿用下表。预览接口尚未实现，未计入当前路由数。

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/chat/queries/{query_exec_id}/analyze` | `ask:chat`，本人活动会话的有效 Web 结果 |
| GET | `/chat/sessions` | `ask:chat` |
| POST | `/chat/sessions` | `ask:chat` |
| GET | `/chat/sessions/{session_id}` | `ask:chat` |
| PATCH | `/chat/sessions/{session_id}` | `ask:chat` |
| GET | `/chat/shares/{share_id}` | `ask:chat` |
| DELETE | `/chat/shares/{share_id}` | `ask:chat`，仅分享人 |
| POST | `/chat/shares/{share_id}/clone` | `ask:chat`，使用本人配置 |
| DELETE | `/chat/sessions/{session_id}` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/attachments` | `ask:chat` |
| GET | `/chat/sessions/{session_id}/attachments` | `ask:chat` |
| DELETE | `/chat/sessions/{session_id}/attachments/{attachment_id}` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/messages` | `ask:chat` |
| GET | `/chat/sessions/{session_id}/runs/{run_id}/events?after={seq}` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/stop` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/clarifications/{clarification_id}/resolve` | `ask:chat` |
| POST | `/chat/sessions/{session_id}/clarifications/{clarification_id}/continue` | `ask:chat` |
| GET | `/chat/clarifications?project_id={project_id}` | `ask:chat`，仅本人 CLI 会话 |
| POST | `/chat/clarifications/{clarification_id}/resolve?project_id={project_id}` | `ask:chat`，仅本人 CLI 会话 |

#58 澄清时，Web 和 CLI 本人选择都提交 `selected_option_key` 和 `expected_revision`。Web 返回同轮 SSE，`plan.proposed` 带出所选用途、引用、能否生成 SQL 和新修订号。改选后使用旧修订号继续会返回 409。向 `continue` 提交所见的 `expected_revision` 即可恢复回答。该操作不授权执行 SQL。两个 POST 从首帧回放，按轮次和序号去重。CLI 的选择返回本人的卡片，终端以原会话和原请求重读。

发送正文和配置时携带会话内唯一的 `client_request_id`，同编号同内容重发只回放。响应头 `X-Chat-Run-Id` 和 `X-Chat-Message-Id` 可在首帧前识别轮次。停止请求指定 `run_id`。详情的 `runs` 按时间排列，事件为 `{event,data}`，每帧数据携带会话、轮次、消息编号及从 1 开始的 `seq`。续读只返回大于游标的事件。归档保留历史引用，删除时级联移除轮次。运行器不可用时不在 API 进程执行模型。首轮授权有效期五分钟。

附件以带 Content-Length 的 multipart 单字段 `file` 上传，单件不超过 256 KiB，最多暂存 5 件、合计 512 KiB。支持 UTF-8 的 TXT、CSV、Markdown，以及宽高不超过 2048 像素的 8 位非隔行灰度或 RGB PNG（可带透明通道）。图片发送时和模型代理转发时均复核视觉能力。GET 仅列出本会话未发附件的元数据，DELETE 移除草稿，删除会话时一并清除。

发送时使用 `attachments` 传附件编号、`active_personal_skill_ids` 传本人启用的技能编号。Web 同时提交编号到版本号的映射 `active_personal_skill_versions`，版本变化时返回 409 `CHAT_SKILL_CHANGED`，保留未发送附件。会话详情中的 `client_request_id` 可核对断线前提交的轮次。技能另需 `personal:workspace`，最多 5 个，限合计 256 KiB 的 UTF-8 文本包。旧技能包的附属文件若只留有截断预览，需要重新上传。受理时一次性消费所选附件并固定技能版本，失败重发同一请求号只回放已受理的轮次。文件只读挂载到本轮 Pod，历史仅保留挂载元数据和回答。

## [S11](11-distillation.md) · 18 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/chat/sessions/{session_id}/corrections` | `ask:chat` |
| GET | `/distillation/{project_id}/synthesis-runs/{synthesis_run_id}` | `distill:manage` + `knowledge:assets` + `ask:chat` |
| POST | `/distillation/{project_id}/synthesis-tasks/preview` | 同上 |
| POST | `/distillation/{project_id}/synthesis-tasks` | 同上，预览摘要与幂等键必填 |
| GET | `/distillation/{project_id}/synthesis-tasks` | 同上 |
| GET | `/distillation/{project_id}/synthesis-tasks/{task_id}` | 同上 |
| GET | `/distillation/{project_id}/synthesis-tasks/{task_id}/references` | 同上，仅执行 ID 和版本 |
| POST | `/distillation/{project_id}/synthesis-runs/{synthesis_run_id}/evidence/{fingerprint}/exclude` | 同上，版本、单条理由与幂等键必填 |
| GET | `/distillation/{project_id}/synthesis-runs/{synthesis_run_id}/evidence` | 同上 |
| GET | `/distillation/{project_id}/synthesis-reviews/{proposal_id}` | 同上，必填 `expected_revision`，按页核对当前审校修订的陈述去向和执行预算 |
| POST | `/distillation/{project_id}/synthesis-runs/{synthesis_run_id}/{pause,resume,reanalyze,cancel}` | 同上，执行版本与幂等键必填 |
| GET | `/distillation/{project_id}/{channel}/items` | `distill:manage` |
| GET | `/distillation/{project_id}/{channel}/items/{item_id}` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/items/{item_id}/retry` | `distill:manage` |
| POST | `/distillation/{project_id}/coldstart/scan` | `distill:manage` + `ask:chat` |
| POST | `/distillation/{project_id}/conversation/extract` | `distill:manage` + `ask:chat` |
| GET | `/distillation/{project_id}/{channel}/scans` | `distill:manage` |
| PATCH | `/distillation/{project_id}/{channel}/items/{item_id}/draft` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/items/{item_id}/re-reason` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/items/{item_id}/reset-draft` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/items/{item_id}/decision` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/batch-decision` | `distill:manage` |
| POST | `/distillation/{project_id}/{channel}/items/{item_id}/reopen` | `distill:manage` |
| GET | `/distillation/{project_id}/items/{proposal_id}/re-reason` | `distill:manage` 和 `ask:chat` |
| GET | `/distillation/{project_id}/alignment` | `distill:manage` 和 `knowledge:assets`。查询参数 `reconcile_side` 可选 `c_head`（默认）或 `c_live`。`state` 可选 `open`、`in_review`、`pending_publish`、`ignored`、`resolved`，省略时排除 `resolved` |
| GET | `/distillation/{project_id}/alignment/ignores` | `distill:manage` 和 `knowledge:assets`。列出当前范围内有效的忽略记录 |
| POST | `/distillation/{project_id}/alignment/ignores` | `distill:manage` 和 `knowledge:assets`。提交 `reconcile_side`、`target_ref`、`diff_fingerprint`、`reason` 和必填的 `expected_scope_epoch`。与当前范围代次不符时返回 409 `ALIGNMENT_SCOPE_EPOCH_MISMATCH` |
| DELETE | `/distillation/{project_id}/alignment/ignores/{ignore_id}` | `distill:manage` 和 `knowledge:assets`。撤销指定忽略记录 |
| POST | `/distillation/{project_id}/alignment/scan` | `distill:manage` 和 `knowledge:assets` |

### S11 审校队列与基线的关系

#62 沿用统一队列。项目下 `POST /batch-decision` 逐项核验修订、清单与证据摘要。`/items/{proposal_id}` 下提供 `POST /reset-draft`、`POST /re-reason` 与同路径 GET。重生成还需问数权限，采纳经 `PATCH /draft` 提交修订号与 preview_id。

#55 中 `channel` 为 `correction` 或 `gaps`。来源列表以 `keyword`、`status` 筛选，`offset`、`limit` 分页。详情返回服务端触发次数、缺失概念、已检索范围、候选表、专家提示、证据引用和补证状态。重试提交 `expert_hint`，适用于待分诊的知识缺口或已结束且尚无草稿的任务。成稿后按 `proposal_id` 进入原有审校和修订接口。

上表保留 §2.8 的通道设计基线。#32 已合入的[队列路由](../../backend/src/semantica_agent/modules/distillation/router.py)在 `/distillation/{project_id}` 下提供 `GET /items`、`POST /proposals`、`GET /items/{proposal_id}` 及同一提案的 `PATCH /draft`、`POST /decide`、`POST /reopen`。按 `source` 区分来源。通道适配复用同一授权与修订用例。客户端以当前 OpenAPI 为准，基线计数不代表已实现的路由数。

按 [ADR 0006](../adr/0006-knowledge-proposal-review.md)，`SEMANTICA_DISTILLATION_REQUIRE_MANUAL_APPROVAL` 默认关闭。默认策略 `verified_migration` 只允许完整核验通过且从未人工干预的纯迁移首稿自动批准并登记提交任务。开启后为 `manual_all`。审批模式只读，项目层不再提供分级自动审批开关。

- `GET /inbox` 支持按来源、阶段和可处理范围筛选。无文件事项通过 `work_kind` 与 `work_id` 定位。无正文的 `GET /inbox/summary` 使用相同统计口径，返回 `actionable_total`、`outstanding_total`、`by_stage` 和 `by_source`。
- `POST /synthesis-runs/{id}/review` 要求执行版本、幂等键和理由。选择 `keep` 时保留现状，选择 `supplement` 后重验并转人工审核。
- 缺口登记后为 `pending_triage`，由管理员填写非空 `expert_hint` 后通过原重试入口发起调查。用户已给出明确补充时使用独立的 `mcp_supplement` 标识。
- `GET /traces` 和 `GET /traces/{id}` 分别返回交互目录与授权正文。按项目授权并审计。模型只分析保留期内、完整且属于当前发布的交互。

[跨文件取证与多文件审校](../../init/cross_file_knowledge_and_distillation_design.md)由 S04 提供原文锚点，S11 维护不可变修订与裁决，S06 做整批校验和 Git 写入，S07 固定发布内的依赖，S08 按发布检索。#77、#62 同步核对保存和批准的并发字段、证据与冲突详情、前端类型和错误响应。内部工具与提及索引不改变 §3 的 MCP 输入输出。

#106 保留审批时的 `base_c_commit`，提交记录中的 `parent_commit_sha` 表示实际父提交。项目 HEAD 前移时，仅在逐路径基准、依赖及反向影响、必要证据与物理快照均可复核且未变时允许提交。发生冲突返回 409，保留原修订。旧版未提交的审批缺少依赖摘要，需保存新修订并重新审校。旧版已经写入 Git 的中断提交仍可在原父提交、签审摘要与完整文件树一致时补记。

### S17.12 治理入口跨篇审校 · #131

纠错、知识缺口、对话演化、脱敏历史 SQL 冷启动和 B-C 对齐沿用原入口创建待审稿。审校人在「跨篇归并」提交 `mode=selected`、`target`、`proposal_id` 和 `expected_revision`，先预览范围，再携带 `preview_digest` 和 `idempotency_key` 发起。服务端按初始反馈或对齐扫描记录核对来源、当前修订和冻结发布。重复请求返回原任务，已关联提案换键重复发起返回 409。继续原任务沿用检查点和额度，重新分析创建独立执行。

- `SynthesisEvidencePage.runs[]` 返回本页出处所属的 `SynthesisRunDetail`，包括来源、冻结发布、执行版本、覆盖、用量、阻断和可用操作。没有出处的执行仍可核对其阻断。按执行读取 `/evidence` 时该数组为空。按提案读取 `synthesis-reviews` 时，未关联的治理稿返回空页。手工稿、修订不符或来源失效拒绝读取。执行和审校详情都要求当前项目三项权限与冻结来源授权。
- 五个入口共用主动迁移的双阶段取证和原生候选规划。原稿与新候选的同文件差异阻止自动拼接。通过 `GET /items/{proposal_id}/re-reason` 查看预览，显式 `PATCH /items/{proposal_id}/draft` 传 `preview_id` 和 `expected_revision` 才产生新修订。保留未决冲突与待核实项。批准前复核整树、逐条去向和证据，未采纳、缺证或语义不符时拒绝批准。
- 原生反馈稿的同名概念仅在定义、值类型及归属均可核实时沿用原概念与本体，关联规则引用同一 `ref`。同名异义、归属不唯一或同文件改动冲突时保留人工稿并阻断。保存无关修改后，已完成且未采纳的预览从已核验台账重新生成，旧预览不可采纳。预览未提供冲突或待核实项时继承本次审校稿中的相应列表。
- `resume` 仍校验原冻结发布。`reanalyze` 校验原提案与反馈或扫描的真实关联、待审状态及当前权限，再冻结并复核最新发布。仅在父执行的项目、提案、目标、来源、冻结发布、输入锚点、模型配置、提示词、Schema、请求摘要和结果校验均一致时复用成功批次。原费用留在父执行。过期预览和旧发布依据仍不能采纳或批准。
- 获批并发布后从 `GET /knowledge/{project_id}/zone-c/published` 的 `evidence_manifest[]` 按 `proposal_id` 和 `revision` 核对当前可见资产。十项 MCP 工具不变，A/B 只读，后台模型调用仅用平台凭据。

### [S16](16-scalable-knowledge-synthesis.md) · 主动迁移与续扫

Wave F 沿用发起参数。范围预检与文档鉴权（F5）、分块归并（F1）、安全同名标签（F4）和数仓终态聚合（F3）默认生效。取消后由工作进程聚合已归并目标。隔离开关仅由部署配置，默认关闭（3B）。A 区返回 `partial_quarantine`、`quarantined_count` 和 `quarantined_sources`，虚构映射阻断整篇（2A）。Stage 2（F2-B）支持按 `QUARANTINED` 筛选，`coverage.quarantined_count` 计入分母，核实和归并分子不变。提案保留 `required=false`、`status=QUARANTINED` 的只读来源项，参与去重并要求人工批准（1B）。

以下 REST 扩展已纳入 OpenAPI 和前端类型，保留原 88 条基线及十项 MCP。相对路径以 `/distillation/{project_id}` 为根。S11 负责业务执行，S01 调度，S04 负责授权原文，S13 管理后台模型能力。

| 操作 | 输入与结果 |
| --- | --- |
| `POST /synthesis-tasks/preview`、`POST /synthesis-tasks` | 模式 full、incremental 或 selected，目标文件夹、文档或概念，增量基准。服务端给出预算上限。服务端解析目标与取证范围，返回版本、预计规模或未知。发起核对预览版本及幂等键，返回任务 ID |
| `GET /synthesis-tasks`、`GET /synthesis-tasks/{task_id}` | 按项目分页查看任务、概念执行、部分失败、累计消耗和剩余额度。无变更时明确显示零目标 |
| `GET /synthesis-runs/{synthesis_run_id}`、同路径下 `GET /evidence` | 返回执行版本、阶段、统计、可用操作、可空提案及修订。按 status、page、page_size 分页获取授权锚点、规则指纹及阻塞原因。可带 expected_version，版本不符返回 409 |
| `POST /synthesis-runs/{synthesis_run_id}/pause`、同级 `resume`、`reanalyze`、`cancel` | 预期执行版本和幂等键。未确认回执须按请求 ID 对账，确认重试可能重复计费后传 `retry_uncertain=true`。暂停或继续原执行，按最新版重分析返回新执行 ID，取消停止调度。没有提案也能操作。重复请求幂等，并发冲突返回 409 |
| 采纳与裁决 | 复用 S11 修订入口。核验执行、提案、预期修订和清单，拒绝过期、未核实与未解决冲突。采纳预览不表示批准 |

执行与审校要求 `distill:manage`。从业务文档选择范围、主动发起迁移或打开原文还核对 `knowledge:assets` 与来源授权。无权时不泄露名称、路径和计数。每次请求及恢复复查当前权限，归档项目禁写。A → C 用独立任务来源标识，接入现有队列时显式扩展来源校验及筛选，保持原四个通道。

## [S12](12-evaluation.md) · 14 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| POST | `/chat/sessions/{session_id}/messages/{message_id}/upvote-ticket` | `ask:chat` |
| GET | `/eval/{project_id}/cases` | `eval:manage` |
| POST | `/eval/{project_id}/cases` | `eval:manage` |
| PUT | `/eval/{project_id}/cases/{case_id}` | `eval:manage` |
| GET | `/eval/{project_id}/runs` | `eval:manage` |
| POST | `/eval/{project_id}/runs` | `eval:manage` |
| GET | `/eval/{project_id}/runs/{run_id}` | `eval:manage` |
| POST | `/eval/{project_id}/runs/{run_id}/cases/{case_id}/confirm` | `eval:manage` 和 `ask:chat` |
| POST | `/eval/{project_id}/runs/{run_id}/cases/{case_id}/retry` | `eval:manage` 和 `ask:chat` |
| GET | `/tickets/{project_id}` | `eval:manage` |
| POST | `/tickets/{project_id}/{ticket_id}/approve` | `eval:manage` |
| POST | `/tickets/{project_id}/{ticket_id}/send-to-evolution` | `eval:manage` 和 `distill:manage` |
| POST | `/tickets/{project_id}/{ticket_id}/promote-to-eval` | `eval:manage` |
| DELETE | `/tickets/{project_id}/{ticket_id}` | `eval:manage` |

## [S13](13-operations.md) · 11 项

| 方法 | 路径 | 入口权限 |
| --- | --- | --- |
| PUT | `/admin/password` | `admin:platform` |
| GET、PUT | `/admin/platform-sk` | `admin:platform`，三个模型槽位为 `default_distill_model`、`default_verify_model`、`secondary_verify_model`。第二核验槽依赖第一槽，非空槽互异。PUT 按 `expected_version` 更新，凭据按 `secret_action` 处理。两者均返回 `verification_policy`，含两阶段协议、主模型、核验模型列表、独立数量、所需通过数、就绪状态、阻断原因和策略摘要，不回显明文密钥 |
| GET | `/admin/agent-runners` | `admin:platform` |
| POST | `/admin/agent-runners` | `admin:platform` |
| PATCH | `/admin/agent-runners/{agent_id}` | `admin:platform` |
| POST | `/admin/litellm/models/{model_id}/probe` | `admin:platform` |
| GET | `/admin/infra/services` | `admin:platform` |
| PUT | `/admin/infra/services/{service_id}` | `admin:platform` |
| POST | `/admin/infra/services/{service_id}/healthcheck` | `admin:platform` |
| GET | `/admin/audit-logs` | `admin:platform` |
| GET | `/admin/audit-logs/export` | `admin:platform` |

部署可通过 `SEMANTICA_LLM_ESCALATION_*` 可选配置按阶段限额的二级升级主模型（支持多协议按需回退，且在限额允许时修复轮优先直连升级模型），并在模型预算中通过可选 `omit_temperature` 适配不接受 `temperature=0` 的网关模型，配置纳入冻结策略与计划摘要；未配置时保持既有行为，且任何情况下均不替代独立核验模型的 `all_required` 裁决。业务规则与公开内容仅拦截敏感凭据、A 区内部路径/链接及 NUL，不再拦截原文中真实出现的物理表名、列名或 SQL 表达式。

审计列表和导出共享精确筛选 `request_id`、`category`（`query` 或 `iam`）、`actor_user_id`、`project_id`、`action`、`outcome`、`target_id`。可选 `keyword` 匹配编号、动作、类别与结果。翻页和导出沿用首页返回的 `cutoff`，记录数变化时返回 409 和 `AUDIT_SNAPSHOT_CHANGED`。列表 `page` 从 1 开始，`page_size` 默认 20，最多 100。响应附本实例的 `traces_dropped`。导出为 UTF-8 CSV，包含筛选后的全部行，超过 10,000 行返回 422 和 `AUDIT_EXPORT_LIMIT`。两端均禁止缓存，均不返回会话号、原因原文及用户名。

### #75 手工场景审校与提交

- S06 的 `validate-batch` 返回 `files_summary[].diff_text`，`impact_summary` 包含受影响场景。联合编辑时 PATCH 草稿传 `preview_manifest_sha256`，与服务器重验的摘要不一致返回 409。
- 单场景删除只更新本体成员。整份删除仅限已有 Markdown 专题，`operation=delete` 不带正文。含文件删除的批次使用清单 v2，摘要为 ASCII 串 `v2:` 拼接 v1 四字段摘要小写十六进制串的 SHA-256。恢复核验父提交、批准摘要和删除后的完整树。
- `delivery` 展示 S07 实际发布、提交、合并任务或重试编号、阶段及失败码。场景随本体索引，按成员分别核验取数资格。
