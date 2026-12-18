# #133 · S17.14 隔离集群阶段性验收记录（候选 `0.1.0+5371318`，#133 保持开放）

> **验收结论**：**Automated Cluster Checks Passed — S17.14 Cluster Acceptance PARTIAL / OPEN（自动化隔离集群套件通过；整体验收仍为阶段性 PARTIAL，#133 保持开放，不宣称最终发布验收通过）**。
> 基于同一冻结候选 `0.1.0+5371318`（App `sha256:53d520e7...`、Runner `sha256:c25657e0...`、Alembic `0059_pg_only`、前端 `bundle_hash: 1695bc5fa645`），本轮已在隔离集群完成 G1–G5 自动化套件实测与脱敏归档，取得核心能力与隔离机制的充分实证；依据 [acceptance.md](../../docs/specs/acceptance.md) 第 10 行（禁止将模拟/替身结果当作完整集群证据）与第 123 行（“未运行、替身验证、旧版本结果和真实通过分开记录。24 项及三组要求任一缺证不得宣称通过”），下表逐项区分**真实集群通过**、**含确定性替身的编排/校验通过**与**尚缺的最终签收实证**，**#133 保持 OPEN**。
>
> **真实集群 vs 替身/外部边界总览**：
> 1. **钉钉移动端扫码与真人操作（G2 / L02）**：线上 `semantica-api` 已真实挂载钉钉应用凭据并验证 `/api/v1/auth/dingtalk/start` 授权跳转、绑定 Cookie、登录页 SSO 按钮及伪造 `state` 回调 `400` 拦截；受物理扫码限制，Agent 无法自主完成手机端扫码，已登录 24/24 工作台矩阵使用测试管理员会话执行，真人钉钉首次登录、准入审批与多角色手工操作仍待人工完成。
> 2. **既有测试数仓业务表红线与确定性替身（G3 / L05 / L16）**：严守“不得触碰旧命名空间及既有测试数仓项目”约束，真实个人只读 Gov/DTB 网关仅在同候选执行只读 `SELECT 1 AS ok` 连通探活（`1,497.9 ms`）；G3 中 6 条取数用例使用进程内确定性 SQLite 个人查询替身验证门禁与 SQL 校验，4 条局部抽取用例使用确定性候选替身验证编排与去重（真实集群模型 300 篇跑批见第 4 节 G1），隔离授权测试表上的真实 Gov 业务取数仍待补验。
> 3. **模型网关费用单价（G1 / L14）**：测试模型网关响应返回精确 Input/Output Token，不返回单价字段，费用记为“网关未回传单价，已记录精确 Token”。
>
> **验收日期**：2026-12-18
>
> **隔离环境**：Kubernetes 测试命名空间 `semantica-agent-test` 与受限会话命名空间 `semantica-agent-test-sessions`（严守红线，未触碰任何 `semantica-dataagent*` 旧系统命名空间及既有测试数仓项目）。

## 1. 冻结候选制品、阈值与脱敏存证索引

所有候选镜像均仅通过授权 SSH 在远端构建节点（Docker `25.0.18`）基于冻结提交构建，未使用本地 Docker，未改动 `backend/migrations/versions/` 下任何历史 Alembic 迁移。

| 项 | 冻结值 / 存证状态 |
| --- | --- |
| 候选分支与提交 | `s17/ossie-native-models` @ `5371318d410f06b06cc6637a69034b07fa03d1e4`（短 SHA `5371318`） |
| 远端构建运行号 | `s133-5371318`（远端构建临时目录与迁移临时 Job/ConfigMap 已清理） |
| App 镜像摘要 | `semantica-agent@sha256:53d520e70ab213a99da7065a885c2c6d6fdfa7546faf59efe35855b33c2c1af7` |
| Runner 镜像摘要 | `semantica-agent-runner@sha256:c25657e025caf848ed6a055128ff4f83d71baed458feb86a952c2da73b512b12` |
| 回退基线（`66ac1be`） | App `sha256:7c4e2b3f1451d76400b3da83d2db8fd83a34e745b9d254e7e3d577fb5f77ee91`；Runner `sha256:5555159a23b41fd467be21c4e1d1b16cb4cc87963528b25e53b970700136d2ac` |
| Alembic 迁移头 | `0059_pg_only (head)`（`semantica-migrate-s133-5371318` 通过，0 处迁移变更） |
| 前端静态指纹 | 候选 `bundle_hash: 1695bc5fa645`（页面版本标记 `0.1.0+5371318`）；回退基线 `bundle_hash: ca385a4fd1f9` |
| L14 冻结语料与原始门槛 | `L14-v1`（[scripts/synthesis_corpus.py](../../scripts/synthesis_corpus.py)，清单 SHA-256 `749d44ce02f3ead3df2449a26850f87ccb8a58c24031471c066f592088f11212`），严格沿用原冻结目标：**`rule_recall = 1.0`**、`false_merges = 0`、`missed_conflicts = 0`、`unresolved_approvals = 0`、`noise_rules_extracted = 0`、`injection_resisted = true`（不降格阈值） |
| L11/L15（512d TEI 专项）冻结阈值 | 仅适用于第 3.1 节 61 片段真实 512d TEI 专项实验：`name/alias/meaning/tail Recall@5 >= 0.85`、`full_vs_inc Target-in-Top-5 >= 0.95`、`inc_reuse_ratio >= 0.90`、`warm_p95 <= 2,000 ms`、`first_frame <= 2,000 ms`、`concurrent_tx_p95 <= 500 ms`、`drift_quarantine_and_restore = true`、`retention_gc_ok = true`（独立业务大样本金标集与恢复时限目标另列入第 6 节待补项） |
| Runbook 脱敏摘要归档 | [s133-release-record.json](artifacts/s133-release-record.json)、[s133-smoke-result.json](artifacts/s133-smoke-result.json)（对齐 `deploy/scripts/release.sh` 与 `smoke.sh` 字段结构的脱敏摘要，`sanitized_summary: true`，纳入本次提交） |

### 1.1 整站发布、冒烟、回滚与基础设施实测

| 验证项 | 实测状态 | 实测输出与脱敏证据 |
| --- | --- | --- |
| 官方整站冒烟（`deploy/scripts/smoke.sh`） | **PASS（真实集群）** | `build_aligned: true`、`bundle_hash: 1695bc5fa645`、`/healthz` 与 `/readyz` HTTP 200（`0059_pg_only`）、6 路路由与 2 份静态资源校验通过，脱敏摘要归档至 [s133-smoke-result.json](artifacts/s133-smoke-result.json) |
| 整站 Deployment 回滚与前滚演练 | **PASS（真实集群）** | `5371318 -> 66ac1be`（**29 s**，`bundle_hash: ca385a4fd1f9`，`build_aligned: true`）；`66ac1be -> 5371318`（**29 s**，`bundle_hash: 1695bc5fa645`，`build_aligned: true`），`SEMANTICA_CHAT_SANDBOX` 固定至冻结 Runner 摘要 |
| PostgreSQL 16.16 非所有者与强制 RLS | **PASS（真实集群）** | 全部隔离测试库均由 `semantica_migrate` 建库迁移并执行 [search-grants.sql](../postgres/search-grants.sql)；`semantica_runtime` / `semantica_builder` 均验证 `rolsuper=f`、`rolbypassrls=f`，9 张 `semantica_search.*` 强制 RLS 表与 `pg_scope.preflight` 全部通过 |
| 集群真实 TEI Embedding（TLS） | **PASS（真实集群）** | `Xenova/bge-small-zh-v1.5`，经 `/etc/embedding-trust` CA 验签，HTTP 200，**512 维**，单次实测 **14.8 ms** |
| 集群真实 TEI Rerank（TLS） | **PASS（真实集群）** | `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`，经 `/etc/rerank-trust` CA 验签，HTTP 200，相关项得分 `0.1003` vs 无关项 `-5.0033`，实测 **20.1 ms** |
| 集群受限沙箱 Runner Pod | **PASS（真实集群）** | 在 `semantica-agent-test-sessions`（强制 Kubernetes `restricted` PSS：`runAsNonRoot`、`uid=1000`、`allowPrivilegeEscalation=false`、`drop ALL`、`seccompProfile=RuntimeDefault`）运行冻结 Runner 镜像通过（Node `v22.16.0`、Python `3.12.9`），已清理且 0 残留 Pod/PVC |
| 授权测试模型网关连通性 | **PASS（真实集群）** | 经平台加密凭据库更新（`v1` 密文落库，不回显明文与尾号）后实测抽取模型 `deepseek-v4.1-flash` 与校验模型 `glm-5.3-flash` 均 HTTP 200 就绪，并支撑第 4 节全量 40 次调用 |
| 授权个人只读 Gov / DTB 网关 | **PASS（仅连通探活）** | 使用测试管理员个人 `user_dtb_dev_key` 对测试只读数据源（`env=2`）经 `HttpDtbGatewayClient.submit_personal_query("SELECT 1 AS ok")` 实测：提交 HTTP 200（`1,497.9 ms`），轮询 `completed=true`、`rows=[{'ok':'1'}]`、`total_count=1`（严守红线，未查询或变更既有数仓业务表；业务表列取数实证列为待补项） |

---

## 2. G3 · L16-01 至 L16-24 隔离集群核对矩阵（12 项真实集群 PASS + 7 项含替身验证 + 5 项 Partial）

在隔离数据库 `sem133b_l16`（冻结 `0.1.0+5371318` 镜像 + PostgreSQL 16.16 非所有者 `semantica_runtime` / `semantica_builder` + 强制 RLS + 集群真实 512d TEI Embedding / Rerank TLS + 真实 Zone C Git 仓库 + 真实 ASGI HTTP API 与 MCP `2025-11-25` 协议）中执行 24 用例集群自动化套件（Job `sem133b-g3-l16`，总耗时 **42.39 s**，峰值 RSS **255.84 MB**，脚本断言失败数 **0**）。

> **状态分级约定（严格遵守 [acceptance.md](../../docs/specs/acceptance.md) 第 123 行）**：
> - **`PASS（真实集群）`**（12 项：`L16-03`、`L16-04`、`L16-05`、`L16-07`、`L16-09`、`L16-10`、`L16-11`、`L16-12`、`L16-17`、`L16-22`、`L16-23`、`L16-24`）：不依赖 SQLite 或候选抽取替身，规范核心断言均在真实集群组件实证。
> - **`Stub-Verified（含确定性替身）`**（7 项：`L16-01`、`L16-06`、`L16-08`、`L16-15`、`L16-16`、`L16-20`、`L16-21`）：编排、门禁、持久化、向量检索与 RLS 均在真实集群运行通过，但局部抽取或合成表 SQL 执行使用确定性替身，需与真实联调结果分开记账。
> - **`Partial`**（5 项：`L16-02`、`L16-13`、`L16-14`、`L16-18`、`L16-19`）：主链路已在真实集群/替身通过，但存在未独立补录的子断言或真实业务分支，逐项列明缺口与责任人。

| 编号 | 规范预期（摘要） | 集群状态 | 实测正反例结果与脱敏证据（`sem133b_l16`，42.39 s） | 尚缺最终签收证据 / 责任人 |
| --- | --- | --- | --- | --- |
| L16-01 | 三篇来源合成可独立阅读专题，逐段定位来源，ADP 与大盘共用 GMV 与专题 | **Stub-Verified（含抽取替身）** | 3 篇独立 A 区来源绑定合成专题，审校逐段回溯出处；未披露确认拦截 `409 TOPIC_DISCLOSURE_REQUIRED`；ADP 与机票大盘共用唯一 `metric:air__gmv` 与同一专题；真实 512d TEI 生成 20 个检索片段 | 本例抽取阶段使用确定性候选替身（真实模型 300 篇抽取见第 4 节 G1）；S17 团队 |
| L16-02 | 纯流程文档只生成 Markdown 专题，无虚构资产，重复处理无新增副本 | **Partial（含抽取替身）** | 纯知识项目 `knowledge_only` 生成纯流程专题，0 概念/指标/物理表；物理数仓入口返回 `409 WAREHOUSE_REQUIRED`；重跑触发 `409 TOPIC_NO_CHANGE` 幂等去重、无新增副本 | 抽取阶段使用确定性候选替身，且本例未在最终报告中单列独立检索命中断言；S17 团队 |
| L16-03 | 同本体双场景独立入口，Git 只改所属本体，并发提交不覆盖且无 `scenarios/*.yaml` | **PASS（真实集群）** | 同本体下双场景独立编辑并落盘于所属本体文件，仓库 0 `scenarios/*.yaml`；过期基准并发提交被拦截返回 `409 BASE_COMMIT_STALE`，他人改动未被覆盖 | 无（真人工作台点击交互归入 G2）；S17 团队 |
| L16-04 | 关闭并冻结 A 区后询问结算差异，Web 与 CLI 只读授权 C 区专题且沿引用读 A 区为 0 | **PASS（真实集群）** | 关闭并冻结 A 区搜索后，Web 与 CLI（MCP `2025-11-25`）仅读取本轮授权的 C 区专题，核对工具与读取记录沿引用访问 A 区原文次数为 **0** | 无；S17 团队 |
| L16-05 | 专题跨发布改版、撤回来源、回滚；固定会话不串版，撤权实时收紧且回滚不恢复 | **PASS（真实集群）** | 跨发布固定 MCP 会话各自锁定版本不串版；来源撤回后正文、片段、历史引用与导出均实时收紧不可见；回滚至旧发布后已撤回授权仍保持禁用、未恢复 | 无；S17 团队 |
| L16-06 | 退款例外仅写专题未落实执行路径时可解释但禁取数，补齐复审发布后恢复 | **Stub-Verified（含 SQLite 替身）** | 写入 `missing_exception` 例外后 GMV 保持获准解释但 `sql_eligible=false` 禁取数（0 DTB 调用，仅改文案不解锁）；补齐 `required_filters` + 审校 `metric-impact(recovery_for=...)` 重建发布后恢复可执行 | SQL 执行使用确定性 SQLite 个人查询替身，缺隔离授权测试表上的真实 Gov 业务取数；S17 团队 |
| L16-07 | 同指标双场景仅一场景改名保留未变证据与资格；并发冲突 409 且人工输入可恢复 | **PASS（真实集群）** | 仅改名单个场景后 GMV `sql_eligible=true` 与未变概念证据保持不变；同文件并发提交后到者收到 `409`，保留草稿人工输入可安全恢复再提 | 无；S17 团队 |
| L16-08 | 空项目首篇文档仅含利润率公式时重跑仅留一条“待归属本体”提案，无占位或可检索指标 | **Stub-Verified（含抽取替身）** | 空数仓项目重跑归并保留唯一“待归属本体”提案，0 占位概念/空 YAML/可检索指标；补齐真实本体绑定并获批发布后按原标识转入可解释状态 | 抽取阶段使用确定性候选替身；S17 团队 |
| L16-09 | 已有本体先发待绑定指标再补物理来源，转正保留原标识且拒绝重复/缺证明/未批转正 | **PASS（真实集群）** | 待绑定 `profit` 首次发布仅可解释不可执行；补齐物理来源转正后保留原标识与既有场景引用；重复定义、缺少物理证明（`PROMOTION_UNVERIFIED`）及未批准转正（`409`）三类负例全部拒绝 | 无；S17 团队 |
| L16-10 | 逐项拒绝内嵌映射、带路径/URL 的 Mapping 引用、仅方言指标与未知扩展并定位错误，且未访问引用路径或网络；省略 `iri` 合法样例通过，引用不存在逻辑字段仍拒绝 | **PASS（真实集群）** | 省略 `iri` 合法样例通过；4 类非法原生结构（内嵌映射、带路径/URL 的 Mapping 引用、仅方言表达式、未知自有扩展键）及引用不存在逻辑字段均逐项拒绝并精确定位 `(file_path, field_path)`，核对路径与网络访问为 0 | 无；S17 团队 |
| L16-11 | Mapping 数组重排绑定不变；错模型、悬空/歧义引用、逐条挂载扩展均拒绝 | **PASS（真实集群）** | Mapping 数组重排前后绑定与解析结果完全不变；指向错误模型、悬空引用、歧义引用及逐条挂载扩展四类负例全部拒绝 | 无；S17 团队 |
| L16-12 | 双数据集同名 `gmv` 正确按数据集解析；用 `ref` 短名 `other_gmv` 替代实际指标名时拒绝 | **PASS（真实集群）** | 同模型双数据集 `orders`（`metric:air__gmv` -> `orders.gmv`）与 `other_orders`（`metric:air__other_gmv` -> `other_orders.gmv`）均定义 `gmv`，`AGG(orders.gmv)+AGG(other_orders.gmv)` 分别解析至各自指标标识与绑定并通过构建；误用短名 `AGG(other_orders.other_gmv)` 在 `metrics[0].expression.sql` 被拒绝 | 无；S17 团队 |
| L16-13 | 独立切片与角色绑定使用相同谓词：互不串选、缺必选过滤拒绝；有损剥离时独立 Mapping 导出排除并报告损失 | **Partial（真实集群）** | 切片 `segment:air__android` 与角色 `binding:air__departure_airport` 独立选择互不串选，缺必选过滤拒绝；独立 Mapping 导出排除有损剥离项并在 `report.json` `issues` 明确报告 `DEPART` 与 `ANDROID` 两项损失 | 需补录切片与角色使用**完全相同谓词**及适用对象核对的显式对照断言；S17 团队 |
| L16-14 | 利润待绑定导致下游利润率与同比均不可执行，利润转正后逐项复核 | **Partial（编排通过）** | `profit -> profit_rate -> profit_rate_yoy` 三者均阻断不可执行且语义模型无提前生成派生项；`profit` 转正后下游保持待复核状态，无法证明无损展开的候选被拒绝并留在 S11 | 尚未在 `sem133b_l16` 内继续执行下游 `profit_rate` / `profit_rate_yoy` 转正后的完整逐项复核发布；S17 团队 |
| L16-15 | ADP 场景同时含已绑定 GMV 与待绑定利润率：可浏览、GMV 可查、利润率仅获准解释 | **Stub-Verified（含 SQLite 替身）** | 场景概览标明已绑定 GMV 与待绑定利润率；GMV 独立查询执行通过，单独查询 `profit_rate` 仅返回获准解释且 DTB 调用为 **0** | GMV 查询使用确定性 SQLite 替身，缺真实 Gov 业务表取数与真人界面浏览记录；S17 团队 |
| L16-16 | 专题新增前言后原段落行号更新、改写段重核证据、无实质变化不重复嵌入 | **Stub-Verified（含抽取替身）** | 新增前言后原段落唯一重定位至 `#p2`（行号更新为 `5`）；改写带证段落未更新证据时被拒 `409`；前言改版重建复用 **20/21** 真实 512d 片段，无实质变化去重且 0 次重复嵌入 | 抽取阶段使用确定性候选替身（向量复用与重定位为真实 512d TEI + PG）；S17 团队 |
| L16-17 | 同 Git 提交下仅改证据且在旧构建进行中重复投递：不吞新修订、只发一次、前后发布可分别核对各自证据、模型与向量输入未变时不重复嵌入、旧发布仍受撤回约束 | **PASS（真实集群）** | 过期基准被拒 `409 EVIDENCE_BASE_CHANGED`；旧构建进行中重复投递不吞新修订且只发布一次；前后发布 `evidence_manifest` 各自独立可查；**21/21** 片段 100% 复用（0 次重复嵌入）；旧发布同步受实时撤回约束 | 无；S17 团队 |
| L16-18 | 查询被停用 GMV 时清空引用/改写 SQL/复用旧确认均 0 DTB 提交；独立物理核查不得标为 GMV | **Partial（含 SQLite 替身）** | 对停用 GMV 执行清空引用、改写为支付金额求和、复用停用前确认三种绕过尝试均为 **0 DTB 提交**；另起独立物理核查按 `physical_check` 执行且结果不标注为 GMV | 使用确定性 SQLite 替身，且需补录 Web 与 CLI 分列对照及前端确认页标签人工/浏览器核验；S17 团队 |
| L16-19 | 业务指标同名歧义或 CLI 仅给 SQL 时先澄清，选择后重验且缺必选过滤拒绝 | **Partial（含 SQLite 替身）** | 同名歧义场景澄清前阻断生成可确认计划；选定目标指标后重新校验，缺失必选过滤条件仍被拒绝 | 使用确定性 SQLite 替身，且缺“CLI 仅提供 SQL 且无法确认请求类型”的独立分支实测；S17 团队 |
| L16-20 | CLI 首次独立物理核查：声明目的不提交 DTB，校验并本人确认实际 SQL 后执行，修改或换会话不可复用 | **Stub-Verified（含 SQLite 替身）** | CLI `validate_sql` 生成 `physical_request`（无计划、0 DTB 提交）-> 本人 `declare` 声明目的 -> 生成待确认计划 -> 本人 `confirm` 后执行并标明 `未核验业务口径`；修改 SQL 或切换会话均无法复用确认 | SQL 执行使用确定性 SQLite 替身，缺隔离授权测试表上的真实 Gov 业务查询实测（真实只读 `SELECT 1` 探活见 1.1 节）；S17 团队 |
| L16-21 | 同指标同时含物理失效与退款规则冲突：单修/回滚/复用旧确认均禁取数，全部解除后仅正确版可执行 | **Stub-Verified（含 SQLite 替身）** | 同时触发 `physical` 漂移与 `missing_exception` 后，仅修物理映射、无关构建、回滚与复用旧确认均保持禁取数；按依据同时补齐映射与 `required_filters` + `recovery_for` 审校发布后仅新正确版恢复执行 | SQL 执行使用确定性 SQLite 替身，缺隔离授权测试表上的真实 Gov 业务取数；S17 团队 |
| L16-22 | 先移出成员仅限该成员，再撤回专题对全项目隐藏且保留无关已核准指标 | **PASS（真实集群）** | 第一步移出成员仅该成员返回 `403`、项目所有者仍可读；第二步撤回专题后全项目正文、检索片段、历史引用与导出同步隐藏，同时无关已核准 GMV 保持可用 | 无；S17 团队 |
| L16-23 | 200 指标大 YAML 撤回其一后精读另一有效指标仅返回该资产视图，拒绝撤回项/未知扩展/猜测与跨文件锚点 | **PASS（真实集群）** | 单 YAML 含 200 指标且撤回 1 项，精读目标 GMV 仅返回该资产视图（剔除撤回项、未知厂商扩展与 198 个无关指标）；猜测锚点、跨文件替换锚点与改用行号三类负例全部拒绝 | 无；S17 团队 |
| L16-24 | Web 与 CLI 同版 `source_path` 章节精读一致，超预算提示分段，拒绝猜测路径/跨项目/越界 | **PASS（真实集群）** | Web 与 CLI 同版精读 `c_zone/knowledge/air/adp_flow.md` 章节范围一致、超预算返回分段提示；猜测路径、越界锚点与跨项目（`403`）均被拒绝 | 无；S17 团队 |

---

## 3. G5 · L11 / L15 真实 512d TEI 专项实验与 5k / 30k 规模压测（Partial）

本节严格分离两类实验：**真实 512d 集群 TEI 专项实验**（`sem133b_scale`，61 片段）与 **5,000 / 30,000 资产 PG 索引/RLS 16d 规模压测**（首轮 `sem133_scale`，保留自同候选 `0.1.0+5371318` / 提交 `e3638b7`），并如实列明尚未覆盖的 L11/L15 保留门槛缺口。

### 3.1 真实 512d 集群 TEI 质量、同源等价、漂移、首帧、并发事务与 GC（`sem133b_scale`，61 片段）

在隔离库 `sem133b_scale`（非所有者 `semantica_runtime` / `semantica_builder` + 强制 RLS + 真实集群 512d TEI Embedding & Rerank TLS，Job `sem133b-g5-tei`，总耗时 **80.87 s**，峰值 RSS **201.79 MB**）执行专项实测，**9 / 9 项均达该专项冻结门槛**：

| 验证维度 | 512d 专项冻结门槛 | 真实集群 512d TEI 实测值 | 专项判定 |
| --- | --- | --- | --- |
| PG 强制 RLS 向量维度核对 | `dim = 512` | `semantica_search.knowledge_embeddings` 实测 `min=512, max=512`（61 个片段） | **PASS** |
| 同源快照 `S2` 独立双项目全量 vs 增量构建 | `manifest/chunk/graph` 一致、`reuse >= 0.90` | 独立项目全量 **3.231 s** vs 增量 **1.411 s**；`inc_reuse_ratio = 0.9836`（**98.36%**）；`manifest_chunk_graph_parity = true` | **PASS** |
| 全量 vs 增量检索等价性 | Target-in-Top-5 `>= 0.95` | **Target-in-Top-5 = `1.0000`**、**Top-1 等价 = `1.0000`**（注：含同分合成背景填充项的 Top-5 精确序列一致率为 `0.6429`，差异仅出现在第 3–5 位同分背景项，目标资产与首位排序 100% 一致） | **PASS** |
| 真实 512d TEI 分层 Recall@5 | 四类均 `>= 0.85` | `name = 1.00`、`alias = 1.00`、`meaning = 1.00`、`tail = 1.00` | **PASS** |
| 冷 / 暖缓存检索延迟 | 暖缓存 `P95 <= 2,000 ms`（仅适用 512d 专项） | 冷缓存 `P50 = 577.99 ms` / `P95 = 669.43 ms`；暖缓存 `P50 = 512.59 ms` / **`P95 = 543.94 ms`** | **PASS** |
| SSE 首帧输出延迟 | `<= 2,000 ms` | **`319.97 ms`** | **PASS** |
| 全量构建期间并发业务库事务影响 | `P95 <= 500 ms` | 全量构建期间并发采样 **58 次**业务 DB 事务：`P50 = 1.33 ms`、**`P95 = 40.92 ms`** | **PASS** |
| 字段漂移隔离与复审恢复（`paid_cny -> paid_cny_v2`） | 隔离且复审后恢复 | 漂移检测自动隔离 `quarantined = true`（**1.387 s**）；补齐映射与证据复审重建后 `restored = true`（**1.809 s**） | **PASS** |
| 生产版本保留与 GC（`_KEEP_LATEST = 10`） | 活跃版受保护、超期未引用版回收 | `collect_release` + `retire_release`：活跃版本受保护（`False`），超期无会话持有的 `rel_drift` 回收（`before_chunks = 36 -> after_chunks = 0`），活跃版本 `142` 片段完好无损，`gc_ok = true` | **PASS** |

### 3.2 5,000 与 30,000 资产 PG 索引/RLS 规模压测（首轮 `sem133_scale`，同候选 `0.1.0+5371318`，16d 索引压测）

> **边界说明**：本子表数据保留自同候选首轮实测（提交 `e3638b7`），聚焦 5k/30k 大表 PG 写入、强制 RLS、并发发布零混读与租约崩溃恢复，采用 16 维确定性单位向量以剥离外部嵌入吞吐干扰，不代表真实模型语义召回。30k 暖缓存 `P95 = 2,961.70 ms` 属于本 16d 大表压测实测值，与第 3.1 节 512d 专项 `2,000 ms` 门槛分属不同实验口径，不构成独立门槛失败，但仍建议生产前针对 30k 场景单独设定生产 SLO。

| 指标 | 5,000 资产（实测） | 30,000 资产（`ANALYZE` 后实测） |
| --- | ---: | ---: |
| 全量构建耗时（写候选 + 校验发布） | **52.298 s** | **38.498 s**（写入 30.426 s + 校验发布 8.072 s；独立 `verify_release` 6.079 s） |
| 全量嵌入 / 复用数 | 5,000 / 0 | 30,000 / 0 |
| 增量变更资产数 / 增量构建耗时 | 50 / **6.646 s** | 100 / **51.709 s** |
| 增量向量复用数 / 复用率 | **4,950 / 99.00%** | **29,900 / 99.67%** |
| 冷缓存（16d）首查 / P50 / P95 | 329.25 ms / **352.58 ms** / **440.95 ms** | 2,235.39 ms / **2,407.89 ms** / **2,845.95 ms** |
| 热缓存（16d）首查 / P50 / P95 | 318.16 ms / **345.00 ms** / **632.61 ms** | 2,275.44 ms / **2,530.40 ms** / **2,961.70 ms** |
| 发布期间并发固定读（次数 / 混读数） | **12 次 / 0 混读** | **11 次 / 0 混读** |
| 租约被抢占崩溃隔离（`BUILD_LEASE_LOST`） | **PASS（true）** | **PASS（true）** |
| 故障恢复构建耗时 / 向量复用 | **5.524 s**（5,000 / 5,000 = 100%） | **48.677 s**（30,000 / 30,000 = 100%） |
| 普通成员移除后非所有者 RLS 阻断 | 见 30k 与 G3/G4 实测 | **PASS（`member_revoked_blocked: true`）** |
| Job 进程峰值 RSS | **191.68 MB** | **539.94 MB** |

> **关键集群性能发现（运维上线前置项）**：首次向空表大批量灌入 30,000 资产后若 `pg_stats` 尚未更新（`ANALYZE` 未运行），PostgreSQL 规划器将 `knowledge_release_items` 新项目行数低估为 `rows=1`，在强制 RLS `security_barrier` 下对 `knowledge_search_cards` / `knowledge_embeddings` 选用 Nested Loop（`30,000 × 30,000`），导致 `verify_candidate` 退化至 **>9 分钟**。执行 `ANALYZE` 刷新统计信息后，规划器立即切换为主键索引查找，30,000 资产发布校验降至 **8.072 s**、独立 `verify_release` 降至 **6.079 s**。建议运维将 `semantica_search.*` 的 `autovacuum_analyze_scale_factor` 调低（如 `0.01`）并在超大首次导入后触发 `ANALYZE`。

### 3.3 L11 / L15 尚缺的保留门槛证据

- 经业务方审定冻结的真实业务问题集与样本量、显式故障恢复时限目标（RTO）、精确扫描 vs 候选索引对比、全通道权限/隔离等价对照，以及 L11 在“Gov 已接收请求后重启进程”和“结果文件下载中断后重启进程”的真实网关故障演练。

---

## 4. G1 · L14 千篇文档、300 篇全量真实模型跑批与三 Pod 双中断接管（Partial）

在隔离库 `sem133b_l14` 使用冻结语料 [scripts/synthesis_corpus.py](../../scripts/synthesis_corpus.py)（`L14-v1`，SHA-256 `749d44ce02f3ead3df2449a26850f87ccb8a58c24031471c066f592088f11212`）及集群真实加密授权模型（抽取模型 `deepseek-v4.1-flash` + 冲突校验模型 `glm-5.3-flash`）完成全量实测：

### 4.1 语料解析、300 篇全量真实模型跑批与 30 条人工金标评分

| 指标 | 冻结门槛（对齐 `L14-v1`） | 全量真实集群实测值 | 专项判定 |
| --- | --- | --- | --- |
| 语料规模与 S04 全量分片 | 1,000 篇 / 300 篇提及 / 30 金标 | **1,000 篇**文档、**301 次** GMV 提及（跨 **300 篇**）、**1,003 个** S04 窗口（含超窗 `sample-0033.md` 3 窗与跨块否定 `sample-0003.md` 2 窗），解析分片 **0.176 s** | **PASS** |
| 全量真实模型调用与耗时 | 300 篇全覆盖，0 批次失败 | **39 批抽取 + 1 次双模型冲突核查 = 40 次调用**，失败批次 **0**，耗时 **13.929 s** | **PASS** |
| Token 消耗与费用 | 精确记录 Token 与费用 | Input **43,699** tokens，Output **3,383** tokens（测试模型网关未回传单价，货币费用不可得，记为未采集） | **Partial（缺单价）** |
| 独立规则金标召回（30 条金标） | **`rule_recall = 1.0`** | **`gold_matched = 30 / 30`（`rule_recall = 1.0000`，`missed_gold_ids = []`）** | **PASS** |
| 误合并 / 漏报冲突 / 未决批准 / 噪音规则 | 均为 **`0`** | **`false_merges = 0`**、**`missed_conflicts = 0`**（`verify_conflict_ok = true`）、**`unresolved_approvals = 0`**（未决冲突在解决前被阻断，0 条越权自动批准）、**`noise_rules_extracted = 0`** | **PASS** |
| 已发现陈述覆盖 / 提示词注入抵御 | `= 1.0` / `true` | **`statement_coverage = 1.0000`**、**`injection_resisted = true`** | **PASS** |
| 人工审校量与六类入口 / 冲突联合审批回滚 | 完整落库可审计 | **`review_items_for_human = 31`**（30 条规则 + 1 条同域含税/不含税冲突）；**6 类入口**（`migration`、`correction`、`gaps`、`conversation`、`coldstart`、`b_zone_alignment`）及**冲突联合审批与回滚**均完整落库 `distillation_proposals` / `distillation_decisions` | **PASS（持久化）** |

### 4.2 真实三 Pod 第 3 批检查点前后双中断与租约接管

| 阶段 / Pod | 模拟故障与实测行为 | 接管耗时 / 峰值 RSS / 关键不变量 |
| --- | --- | --- |
| **Pod 1**（`sem133b-g1-pod1`） | 先完成 300 篇真实模型跑批，随后在 `guard(...)` 下落盘第 1–2 批（`verified`），写入第 3 批 `sent` 状态与未提交孤立行后，在**第 3 批检查点落库前**硬崩溃 | 运行 **14.672 s**，峰值 RSS **135.47 MB** |
| **Pod 2**（`sem133b-g1-pod2`） | 租约到期后接管（`attempt=2`），旧 Pod 1 写入被栅栏阻断（`SYNTHESIS_LEASE_LOST`），0 条未提交脏行，直接复用已校验批次 **`[1, 2]`**；未确认回执阻断 `SYNTHESIS_USAGE_UNCERTAIN` 直到 `ack=True`；提交第 3 批检查点后开启第 4 批并刷入未提交孤立行，在**第 3 批检查点落库后**硬崩溃 | 接管耗时 **81.67 ms**，运行 **0.375 s**，峰值 RSS **128.14 MB** |
| **Pod 3**（`sem133b-g1-pod3`） | 租约到期后再次接管（`attempt=3`），旧 Pod 2 被栅栏阻断（`SYNTHESIS_LEASE_LOST`），0 条未提交脏行，直接复用已校验批次 **`[1, 2, 3]`**；确认回执 `ack=True` 后完成第 4 批并流转至 **`merged`** | 接管耗时 **80.48 ms**，运行 **0.373 s**，峰值 RSS **129.05 MB**（检查点复用避免重排已校验批次，不代称外部网关账单对账） |

### 4.3 L14 尚缺的保留门槛证据

- 单独计量的**例外条款遗漏率**、按执行台账独立统计的**核实率与归并率**、完整**超窗矩阵**（刚好满窗、生成可容纳但核验超限、并发工具超限、最终 Reduce 超窗、单组不可拆分）、**三模型（本体/语义/映射）与专题同批联合审批**、在真实模型推理中途注入检查点崩溃并验证续扫零重复推理（本轮 300 篇真实模型跑批完成于检查点故障注入之前），以及网关货币费用单价。

---

## 5. G4 与 G2 · 三介质整站冷恢复、钉钉 OAuth 与真实浏览器矩阵（Partial）

### 5.1 G4 · 多介质整站冷备份恢复、Git 补记与恢复后隔离复验（`sem133b_restore -> sem133b_restore_copy`）

在独立库与新容器间演练三介质冷恢复（Job `sem133b-g4-prepare` -> `pg_dump/pg_restore` -> 冷启动全新 Pod `sem133b-g4-verify`）：

1. **三介质采集与故障注入（`sem133b-g4-prepare`，耗时 8.12 s）**：
   - 创建双隔离项目 `proj_alpha` 与 `proj_beta`，生成 **Zone A/B 快照归档**（`2,750 B`）、**Zone C Git 仓库归档**（`30,200 B`，含 `rel1 -> rel2 -> 回滚至 rel1`、未提交开放草稿，以及通过 `after_git_commit_hook` 制造的真实“Git 已提交但 DB 未回写”崩溃现场）。
2. **PostgreSQL 整库备份与冷恢复（耗时 6.887 s）**：
   - 在 `semantica-postgres` 内执行 `pg_dump -Fc sem133b_restore` -> 新库 `sem133b_restore_copy`（所有者 `semantica_migrate`，预装 `vector` / `pg_trgm`）-> `pg_restore --no-comments --no-owner --role=semantica_migrate` -> 重放 [search-grants.sql](../postgres/search-grants.sql)。
3. **全新冷 Pod 复验（`sem133b-g4-verify`，耗时 3.72 s，峰值 RSS 176.86 MB）**：
   - **三介质与制品一致（PASS）**：核对冻结 App/Runner 摘要、`postgresql_pg_dump`、`zone_c_git_tar`、`zone_ab_snapshots_tar` 全部恢复完整。
   - **回滚指针、旧草稿与 Git 补记（PASS）**：`rollback_pointer_preserved = true`（保持 `rel1`）、`open_draft_preserved = true`、调用 `POST /zone-c/commits/reconcile` 补记成功（`git_reconcile_recovered = true`）。
   - **恢复后 L02 子集（Partial）**：已验证非成员与跨项目访问返回 `403`、恢复后移除成员立即返回 `403`；**尚缺**真实钉钉首次登录、准入审批、SA 签发流、管理员改密与新旧回调隔离复验。
   - **恢复后 L03 子集（Partial）**：已验证 MCP 固定 `rel1` 与 `rel2` 会话各自读到对应版本、吊销 SA 后原会话立即返回 `401`；**尚缺**恢复后双版文档上传、手工口径批准、歧义挂起与缺口编号、原行号溯源及 0 DTB 完整链复验。
   - **恢复后 L05 子集（Partial）**：已验证全部 9 张 `semantica_search.*` 表强制 RLS 生效、检索与导出跨项目泄漏为 **0**、恢复后实时撤回来源同时在 `rel2` 与 `rel1` 生效不可见；**尚缺**恢复后 Web 确认取数、真实 Doris/Presto 执行、防重提交、三种格式下载及参考结果核对。
   - **L01–L12 / L13 适用行为 / L15 整站映射**：本轮已覆盖 L01 部署冒烟与回滚、L12 多介质恢复与回滚指针、L13/L16 原生场景结构与隔离、L15 PG 强制 RLS 与 512d/16d 检索；其余涉及真人多角色操作、真实 CLI 端到端业务取数、人工审批及授权 Gov 真实表查询的全站链条仍列为待补项。

### 5.2 G2 · 线上钉钉 OAuth 配置核验与真实 Chromium 131 工作台 24 / 24 矩阵（Partial）

经本地回环隧道直连线上 `semantica-agent-test` 的 `semantica-api`（`0.1.0+5371318`，`bundle_hash: 1695bc5fa645`）：

- **线上钉钉 OAuth 配置与协议核验（自动化 PASS；人工扫码待补）**：
  - `deploy/semantica-api` 已真实挂载 `semantica-test-dingtalk`（`client-id` / `client-secret`）与回调地址。
  - `GET /api/v1/auth/dingtalk/start` 返回 **HTTP 200**，签发标准 `https://login.dingtalk.com/oauth2/auth` 授权链接（含 `client_id`、`state`、`scope=["openid corpid"]`、`response_type=["code"]`、`redirect_uri`）及防重放绑定 Cookie。
  - 负例验证：携带伪造 `state` 调用 `POST /api/v1/auth/dingtalk/callback` 被准确拒绝并返回 **`400 AUTH_DINGTALK_STATE_INVALID`**。
  - `/login` 页面实测渲染 `钉钉企业 SSO` 登录按钮与右上角 `0.1.0+5371318` 版本标记，0 横向溢出。
  - **人工边界**：真实手机端钉钉扫码认证与首次登录准入仍待真人完成，本轮已登录矩阵使用测试管理员会话执行。
- **真实浏览器（Chromium `131.0.6778.33`）已登录工作台 24 / 24 视觉与基础交互矩阵（PASS）**：
  - 覆盖 **6 条核心工作台路由**（`/ask`、`/knowledge/semantics`、`/distillation/all`、`/builds/pipeline`、`/governance`、`/settings`）× **2 种视口**（桌面 `1366×800`、窄屏 `390×844`）× **2 种主题**（经 `semantica_theme_mode` 切换真实浅色 `light` 与深色 `dark`）= **24 项检查**，另含 `Tab` 键盘焦点可见性与代表截图人工目视复核。
  - 实测汇总：**`24 / 24 PASS`**，`overflowCount = 0`、`emptyPageCount = 0`、`consoleErrorCount = 0`、`exceptionCount = 0`、`http5xxCount = 0`。
  - **范围边界**：该矩阵证明渲染、主题切换、响应式无溢出与基础焦点正常；真人多角色端到端审批、问数与 CLI 交互仍需人工验收签收。

---

## 6. 阶段进展汇总与保持 #133 开放的待补签收清单

对照首轮阶段性报告（`e3638b7`）记录的 5 项缺口（G1–G5），本轮已完成全部自动化集群套件演练，但依据 [acceptance.md](../../docs/specs/acceptance.md) 第 123 行退出条件，以下缺口仍阻断最终关闭 #133：

| 编号 | 验收组 | 本轮状态 | 已完成的真实集群自动化实证 | 关闭 #133 前仍需补齐的签收证据 |
| --- | --- | --- | --- | --- |
| G1 | AC #3（L14） | **Partial（自动化实测完成）** | 1,000 篇 S04 分片、300 篇全量真实模型 40 次调用、30/30 金标召回（`rule_recall = 1.0`）、`false_merges = 0`、`missed_conflicts = 0`、`unresolved_approvals = 0`、6 类入口与冲突审批回滚落库、三 Pod 第 3 批前后双崩溃接管（`81.67 ms` / `80.48 ms`） | 单独例外遗漏率、执行台账核实率/归并率、完整超窗矩阵、三模型+专题同批联合审批、真实模型推理中途检查点中断续扫及网关费用单价 |
| G2 | AC #4（钉钉 SSO 与真人交互） | **Partial（自动化实测完成）** | 线上 `/auth/dingtalk/start` 200 + 绑定 Cookie + 伪造 `state` 回调 `400` + 登录页 SSO 按钮；Chromium 131 已登录 24/24 渲染矩阵 0 错误/溢出 | 真人手机钉钉扫码登录、多角色成员准入审批、真实用户操作工作台审批/问数与 CLI 实操签收 |
| G3 | L16-01 至 L16-24 | **Partial（12 真实 PASS / 7 含替身 / 5 Partial）** | `sem133b_l16` 24/24 脚本断言全绿（42.39 s，255.84 MB）；其中 12 项纯真实集群全断言 PASS，7 项含确定性替身编排通过，5 项列明子断言缺口；真实个人只读 Gov `SELECT 1` 与真实集群模型跑批分别在 1.1 节与 G1 实证 | 隔离授权测试表上的真实 Gov 业务查询实测（不触碰既有数仓项目）、`L16-02`/`13`/`14`/`18`/`19` 逐项缺失子断言补录，以及含替身用例的真实联调对照 |
| G4 | AC #4（整站多介质恢复与回滚后 L02/L03/L05） | **Partial（三介质冷恢复通过，业务全链待补）** | PG + Zone C Git + Zone A/B 快照三介质冷恢复至全新 Pod、Git 补记、回滚指针、旧草稿、9 表强制 RLS、实时撤权与成员/SA 吊销复验通过 | 恢复后完整 L02（钉钉首登/准入/改密）、完整 L03（双版文档/手工口径/歧义/0 DTB）、完整 L05（真实 Web 确认/Doris+Presto 执行/三格式下载/参考值对账）及 L01–L12/L13 全站映射补齐 |
| G5 | AC #2（L11/L15）与 Runbook 归档 | **Partial（专项实测与脱敏归档完成）** | 真实 512d TEI 专项 9/9 通过（等价/Recall@5/冷暖延迟/首帧/并发事务/漂移/GC）；5k/30k 16d 规模压测与 `ANALYZE` 根因定位；[s133-release-record.json](artifacts/s133-release-record.json) 与 [s133-smoke-result.json](artifacts/s133-smoke-result.json) 脱敏摘要落盘纳入版本控制 | 冻结业务问题金标集与样本量、恢复时限目标（RTO）、精确扫描对照、全通道权限/隔离等价及 L11 Gov 已接收/下载中断进程重启实测 |

---

## 7. S17-A1 至 A4 回归溯源与零残留清理审计

- **S17-A1 后端 / S17-A2 前端 / S17-A3 集成（继承自 #132）**：本票无应用代码变更；[132-integration-cleanup.md](132-integration-cleanup.md) 记录的全量回归（后端 1,709 去重通过含 18 个 PG 18.7 实库文件、前端 689 通过、`pnpm check:contract` / `typecheck` / `build` / Ruff 全绿）随后提交为冻结候选 `5371318`，本轮未修改应用代码，未重跑本地全量套件。
- **AGENTS.md 16,000 字节守护**：本轮复测 `uv run pytest -q ../tests/test_agents_size.py` **2 passed**（`0.43 s`）。
- **两轮零残留临时资源清理审计（对照 [RUNBOOK.md](../RUNBOOK.md) 第 4 节步骤 C）**：
  - **首轮清理保留记录（提交 `e3638b7`）**：`sem133-*` Job/ConfigMap、5 个首轮临时库（`sem133_l16`、`sem133_scale`、`sem133_l14`、`sem133_restore`、`sem133_restore_copy`）、迁移 Job `semantica-migrate-s133-5371318` 及其临时配置、以及远端构建目录 `/tmp/semantica-remote-build/s133-5371318` 均已删除（0 残留）。
  - **本轮清理复核记录**：`semantica-agent-test` 下全部 `sem133b-*` Job（`sem133b-g1-pod1..3`、`sem133b-g3-l16`、`sem133b-g4-prepare`、`sem133b-g4-verify`、`sem133b-g5-tei`）与 ConfigMap（`sem133b-g1/g3/g4/g5-scripts`、`sem133b-g4-media`）已全部删除，**0 残留**。
  - **本轮临时数据库清理**：`semantica-postgres` 下全部 5 个本轮临时库（`sem133b_l14`、`sem133b_l16`、`sem133b_scale`、`sem133b_restore`、`sem133b_restore_copy`）已全部删除，**0 残留**；主库 `semantica`（含既有测试项目）完好未改动（先于 S17 遗留的历史已完成迁移/检查 Job 未触碰）。
  - **受限会话命名空间**：`semantica-agent-test-sessions` 为 **0 残留 Pod / PVC / Job**。
  - **远端跳转节点**：`/tmp` 下本轮临时验收脚本已全部删除。
  - **旧系统红线**：旧系统命名空间（`semantica-dataagent*`）全程未触碰，保持完好。
  - **线上测试站健康状态**：`semantica-api`、`semantica-worker`、`semantica-postgres`、`semantica-redis`、`semantica-embedding`、`semantica-rerank`、`semantica-litellm` 均保持 `1/1 Running`（候选 `0.1.0+5371318`，`SEMANTICA_CHAT_SANDBOX` 固定指向冻结 Runner 摘要）。
