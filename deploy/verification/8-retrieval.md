# S08 项目检索、证据引用与 MCP（#8）

2026-12-16，候选 44ae364，覆盖 #47、#48、#49、#67、#102。合成数据，线上问答入口保持关闭。本模块验证项目与发布隔离，双后端规模和退役另见 #108。

## S08-A1 与历史工单限制

- 项目 MCP 协商返回 10 项工具。test_project_mcp、test_mcp_validation_parity 等覆盖输入限制、越域拒绝、撤销后原连接失效、纯知识项目无表列、旧锚点、失权及归档。test_python_sdk_project_session 使用 NoWarehouse 断言纯知识项目 DTB 零调用。四路后端回归 1283 项通过，两项 SDK 用例因临时 HOME 无缓存失败。显式指定已准备的离线缓存后，两项均通过，未修改代码。
- test_validated_sql_uses_persisted_answer_slot 先移除真实验证引用，点赞建单被拒。恢复后批准的工单仅有脱敏展示 SQL，无可执行标记。撤销 JOIN 证明后，同一 MCP 客户端重新检索不再返回旧工单。test_withdrawn_a_source_blocks_ticket_only_search 另核对文档撤回。两者均随四路回归通过。

## S08-A2/A3 本地 PostgreSQL 联合回放

2026-12-16，独立 git archive 44ae3649b0e425de87d8982eca3ba7005ecce65c，生产前端 c986b843a846、Chromium 131.0.6778.33，1366×800 浅色。PostgreSQL 18.7 私有 Unix socket，运行与构建使用各自受限身份，迁移至 0058_synthesis_tasks。临时 Git、A 区快照和两次构建发布真实执行。回环 Uvicorn 工作台以本地合成管理员登录，同一用户新建项目 SA，独立命令行进程使用官方 Python MCP SDK 1.30.0 连接 /mcp/proj_kb，工具枚举为 10 项。结束后关闭连接、撤销 SA。迁移双模型、个人模型网关、运行器和嵌入服务用确定性替身，重排故意抛 TimeoutError。Pi 替身发起真实检索后给定测试回答，不评估模型质量。仅本机合成会话，未接真实 CLI 产品、外部网关、集群、Pod 或外部索引。浏览器外联尝试和脚本错误均为 0。

### S08-A3 同题与版本隔离

- 同问“订单口径”，使用纯知识项目 proj_kb，调试台默认五路、A/C、top_k 8。初版 0dd932cd3ecc49519e0f6f65d3277bbc，调试请求 req_6bdc79e0b94c，Web 轮次 06cb38c3c4d74f4bbf7d73861b29e05f。第二版 d4ed56cf9f924305aea5f9900fec316a，调试请求 req_c55728fad952，Web 轮次 55eb287274f7413cb848a5874bf291bb。
- 两版调试台均为 C 区 concept:order__valid 在首，随后三篇 A 区文档补充、例外、orders，均 sec_1、L1–3。逐项比对 C 引用、A 分组顺序、文档标识、版本锚点、行号、片段和降级后的实际分值，全部匹配。Web 交给运行器的证据与 SDK structuredContent 各键一致，B 区为空，SDK 调 describe_tables 得 PROJECT_NO_WAREHOUSE_ZONE。三端均收到“重排不可用，已保留初排”，Web 在运行器 notice、SDK 在文本块、调试台在可见降级提示。MCP 按来源分组，工作台引用抽屉按 A 后 C 排列，未当作跨区得分排序。两个抽屉分别核对发布号、C 实体、三条 A 的路径、行号、文档号、原文版本、锚点及片段。
- 首轮 SSE 200，检索后在替身中暂停完成帧，期间修改 orders.md 第 2 行并发布增量。以首轮短期授权在切版后经 MCP 复查，同旧 SDK 上下文均仍返回原结果，按 ver_a4ca186b818a40:sec_1 读取第 2 行均为“初版”。新 SDK 上下文拒绝旧锚点 EVIDENCE_UNAVAILABLE。恢复首轮后同会话再次提问 SSE 200，与新 SDK、调试台均命中 doc_80ff24e48c3e4d 的 ver_ba3ecc6dea3544:sec_1，第 2 行“第二版”。其余两篇原文版本不变。

### S08-A2 错误恢复及迟到响应

- 新版四张卡分别点击“查看来源”，按当前发布及每条 ref 回读 200，浏览器展示与接口 evidence 一致。只在单次回读将 evidence_ref 换成上版真实锚点，发送至新版，后端返回 404 EVIDENCE_UNAVAILABLE（req_be7ccd117e88）。面板清空旧卡、提示失效，“重新检索”不带旧发布号或锚点，恢复四张卡。
- 仅全文检索无关串 req_b307aeb572cb，真实 200、空 hits、无降级，面板显示未命中且无卡。随后对原项目再次检索，在浏览器延迟已取得的真实成功响应并忽略取消信号，经项目菜单切到 proj_hotel。同题命中该项目“同名异义酒店版”唯一文档，发布 ff790ae2abed488f858b3aaa02006975，请求 req_963a28a3e5d7。放行旧响应后仍只有酒店卡，页面不含原项目发布号或第二版片段。
- 另有 #67 历史证据，基线 f97d85b 和当时补丁，SQLite 抓取响应再拦截回放，在 1366×800、390×844 各深浅主题验证同名跨篇补充 L1–3、L1–4、L1–5 及迟到原文。该记录与本次真实 PG 单视口分列。

### 复验边界

浏览器与 SDK 联合回放 16.59 秒，RetrievalFlow 14 项通过。预跑缺模型窗口配置，补齐合成配置后通过。另选测 test_retrieval、test_project_mcp、test_pg_retrieval 共 20 项通过。数仓夹具覆盖有效绑定、字段更名后指标仅供解释、重排超时保留初排和 PG 缺索引或发布切片丢失时拒绝，项目撤权另由 MCP 用例覆盖。未在浏览器执行 SQL。

## S08-A4 同名实体与越域拒绝

2026-12-16，44ae364，应用镜像 `sha256:c4875e57fc8f623be030d7a3ab694e2130ad11ba783043d107f69b6ee3183677`。本地 PostgreSQL、Uvicorn 和独立命令行进程先行通过，再在 semantica-agent-test 新建独立库 sem8_evidence，PostgreSQL 16.16，迁移头 0058_synthesis_tasks。预期在同名项目资产中只返回 SA 所属项目的实体、行号和原文，两端请求均可追溯，跨项目请求被拒。

|Pod|UID|容器运行时长|
|---|---|---|
|sem8-evidence-migrate-rq7tg|4f2e9d7c-f955-45d9-9c86-28a7613f6e2b|7 秒|
|sem8-evidence-trial-mkxrm|19eff95b-0950-4e1e-bcd5-077a66fc8664|44 秒|

两个 Pod 的实际 imageID 均与候选相符，零重启，退出码 0。分离迁移与运行、构建身份，未挂载 Kubernetes 令牌，Job 配置完成 900 秒后回收。两项目使用同一合成管理员分别签发一天的 knowledge_read SA，从而单独检验 SA 项目边界。Pod 内和集群外 Python 命令行客户端各自组装 MCP 2025-11-25 JSON-RPC 请求，独立协商连接并调用检索和文档读取。外部客户端经 SSH 和限定验收 Pod 的 exec 标准流传输加密帧，Pod 内转发到回环 HTTP。SA 只在内存交接，未新增外部监听、Service 或 Ingress。CLI 退出码 0。未验证公开网络入口、第三方客户端或常驻部署。

|项目|当前发布|A 区文档与锚点|口径|
|---|---|---|---|
|test_sem8_a|6e29e57bf07646929da46bac43549d13|doc_7ee7346287de4c，ver_61df30a885ee4a:sec_1|按出票日统计票款，扣当日退款。|
|test_sem8_b|b0cf6b775e1c4fda9900bad1f4e0f304|doc_4122f13620fd43，ver_92436874af4a4a:sec_1|按乘机日统计票款，扣已飞客票退款。|

两端分别以 `metric:air__net_sales_amt` 检索 C 区，首项均为同名指标“机票净销售额”。实体类型、引用、名称、描述和来源路径逐项匹配。用该引用回读 `c_zone/semantic/air.yaml` 指定的 L4–L6，依次匹配引用、名称和本项目口径。再以“机票净销售额”检索 A 区，同路径 `quick_base/orders.md` 返回上表文档、版本锚点与 L1–L3。按锚点回读 L2，逐字匹配“机票净销售额。”及本项目口径，均未命中对方口径。每组另用原连接请求对方项目检索，并用同一 SA 对对方路径发起初始化，全部为 403 MCP_SA_PROJECT_MISMATCH。

下表为响应的 X-Request-Id。32 个请求号唯一，逐项对上服务端请求追踪。24 个成功请求另与 HTTP 事件状态码逐项核对，8 个 403 对应 rejected 追踪。追踪在应用观测出口用内存收集，未接入外部追踪平台。

|端|SA 所属项目|初始化 200|已初始化 202|C 检索 200|C 读取 200|A 检索 200|A 读取 200|越域检索 403|越域初始化 403|
|---|---|---|---|---|---|---|---|---|---|
|pod|test_sem8_a|req_7bd6ba1cfe21|req_2ac64e42a508|req_cd2aa03dcf15|req_be9f3818bf4a|req_9a9289fb0312|req_13cb3458d6d2|req_5c24a92e2452|req_6cc8663a562b|
|pod|test_sem8_b|req_a53c81a12bac|req_054083dceadf|req_689bd0b11350|req_ebab882697c4|req_bcd84db2445d|req_d8739f1f5866|req_4783f8d20963|req_bd85bfd561f4|
|cli|test_sem8_a|req_b561d8ff319f|req_577fe78c1528|req_7b59668e76ce|req_54964895da88|req_703404e28816|req_68c96f68e0ee|req_c3de4e7ce30e|req_47839aeeacc2|
|cli|test_sem8_b|req_cd24ba9de801|req_193258ed15ab|req_a0f196c5ae2b|req_15ea4d3db853|req_d59266df1290|req_796864585753|req_0dc0eb150978|req_f6b3e0f365c4|

真实执行 Git、PostgreSQL、发布和 MCP 服务。数仓元数据、文档双模型迁移和向量使用合成夹具。文档迁移手动调用运行和确认接口，库中两条 zone_a.migrate 后台记录仍为 pending_dispatch，未启动消费此库的常驻 Worker。只读回查两个项目各有两条 MCP 连接记录，发布号均与本项目一致。两枚 SA 最终均已吊销，原凭据复验 401，管理员已注销。无活跃 SA 或登录，问答会话与轮次均为 0。保留独立合成库，未改动既有库和卷。
