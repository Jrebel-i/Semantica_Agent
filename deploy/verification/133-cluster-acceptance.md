# #133 · S17.14 隔离集群阶段性验收记录（阶段报告，保持开放）

> **验收结论**：**Incomplete（未完成验收，#133 保持开放）**。已完成部分隔离集群实测，具体已验证子项与缺口见下表。依据 [acceptance.md](../../docs/specs/acceptance.md) 第 123 行（“24 项及三组要求任一缺证不得宣称通过”），L16 逐项完整业务场景及三组保留门槛尚有未覆盖项，本次仅作为阶段性实测存证，不判定验收通过，不关闭 #133。
>
> **验收日期**：2026-12-18
>
> **隔离环境**：Kubernetes 测试命名空间 `semantica-agent-test` 与受限会话命名空间 `semantica-agent-test-sessions`（严守红线，未触碰 `semantica-dataagent*` 旧命名空间及既有测试数仓项目）。

## 1. 冻结候选制品、阈值与脱敏存证索引

所有候选镜像均仅通过授权 SSH 在远端构建节点（Docker `25.0.18`）基于冻结提交构建，未使用本地 Docker，未改动 `backend/migrations/versions/` 下任何历史 Alembic 迁移。

| 项 | 冻结值 / 存证状态 |
| --- | --- |
| 候选分支与提交 | `s17/ossie-native-models` @ `5371318d410f06b06cc6637a69034b07fa03d1e4`（短 SHA `5371318`） |
| 远端构建运行号 | `s133-5371318`（远端构建临时目录已于本轮结束后删除） |
| App 镜像摘要 | `semantica-agent@sha256:53d520e70ab213a99da7065a885c2c6d6fdfa7546faf59efe35855b33c2c1af7` |
| Runner 镜像摘要 | `semantica-agent-runner@sha256:c25657e025caf848ed6a055128ff4f83d71baed458feb86a952c2da73b512b12` |
| 回退基线（`66ac1be`） | App `sha256:7c4e2b3f1451d76400b3da83d2db8fd83a34e745b9d254e7e3d577fb5f77ee91`；Runner `sha256:5555159a23b41fd467be21c4e1d1b16cb4cc87963528b25e53b970700136d2ac` |
| Alembic 迁移头 | `0059_pg_only (head)`（`semantica-migrate-s133-5371318` 通过，0 处迁移变更） |
| 前端静态指纹 | 候选 `bundle_hash: 1695bc5fa645`（页面版本标记 `0.1.0+5371318`）；回退基线 `bundle_hash: ca385a4fd1f9` |
| L14 冻结语料 | `L14-v1`（[scripts/synthesis_corpus.py](../../scripts/synthesis_corpus.py)），清单 SHA-256 `749d44ce02f3ead3df2449a26850f87ccb8a58c24031471c066f592088f11212` |
| 冻结阈值与 Runbook 归档 | 本轮脚本实测验证了运行期 0 混读、0 未提交脏行与单点越权 403；L14 语料清单预置了目标质量门槛（`rule_recall=1.0`, `false_merges=0`, `missed_conflicts=0`, `unresolved_approvals=0`），但尚未完成全量 30 条金标实测对照；独立的 L11/L15 业务金标检索阈值及 `deploy/RUNBOOK.md` 第 6 节定义的 `release-record.json` / `smoke-result.json` 归档文件尚未独立落盘（见第 6 节 G5） |

### 1.1 整站发布、冒烟、回滚与基础设施实测

| 验证项 | 本轮实测状态 | 实测输出与脱敏证据 |
| --- | --- | --- |
| 官方整站冒烟（`deploy/scripts/smoke.sh`） | **PASS（阶段）** | `build_aligned: true`、`bundle_hash: 1695bc5fa645`、`/healthz` 与 `/readyz` HTTP 200（`0059_pg_only`）、6 路前端路由与 2 份静态资源校验通过（未归档独立 `smoke-result.json` 文件） |
| 整站 Deployment 回滚与前滚演练 | **PASS（部署层）** | `5371318 -> 66ac1be`（耗时 **29 s**，`bundle_hash: ca385a4fd1f9`，`build_aligned: true`）；`66ac1be -> 5371318`（耗时 **29 s**，`bundle_hash: 1695bc5fa645`，`build_aligned: true`） |
| PostgreSQL 16.16 非所有者与强制 RLS | **PASS** | 独立测试库均由 `semantica_migrate` 建库迁移并执行 [search-grants.sql](../postgres/search-grants.sql)；`semantica_runtime` / `semantica_builder` 均验证 `rolsuper=f`、`rolbypassrls=f`，`pg_scope.preflight` 全部通过 |
| 集群真实 TEI Embedding（TLS） | **PASS** | `Xenova/bge-small-zh-v1.5`，经 `/etc/embedding-trust` CA 验签，HTTP 200，**512 维**，单次实测 **14.8 ms** |
| 集群真实 TEI Rerank（TLS） | **PASS** | `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`，经 `/etc/rerank-trust` CA 验签，HTTP 200，相关项得分 `0.1003` vs 无关项 `-5.0033`，实测 **20.1 ms** |
| 集群受限沙箱 Runner Pod | **PASS** | 在 `semantica-agent-test-sessions`（强制 Kubernetes `restricted` PSS：`runAsNonRoot`、`uid=1000`、`allowPrivilegeEscalation=false`、`drop ALL`、`seccompProfile=RuntimeDefault`）运行冻结 Runner 镜像通过（Node `v22.16.0`、Python `3.12.9`），已清理且 0 残留 Pod/PVC |
| 授权测试模型网关连通性 | **PASS** | 经平台加密凭据库更新（`v1` 密文落库，不回显明文与尾号）后实测抽取模型 `deepseek-v4.1-flash`（HTTP 200，43 tokens）与校验模型 `glm-5.3-flash`（HTTP 200，33 tokens）均就绪 |
| 授权个人只读 Gov / DTB 网关 | **PASS（连通性）** | 使用测试管理员个人 `user_dtb_dev_key` 对测试只读数据源（`env=2`）提交只读 `SELECT 1 AS ok`：提交 HTTP 200（`1,497.9 ms`），轮询 `completed=true`、`rows=[{'ok':'1'}]`、`total_count=1` |

---

## 2. L16-01 至 L16-24 逐项隔离集群核对矩阵

在隔离数据库 `sem133_l16`（冻结 `5371318` 镜像 + 非所有者 `semantica_runtime` / `semantica_builder` + 真实 TEI 512d Embedding / Rerank TLS）中执行了集群原生链路验证 Job（耗时 **31.16 s**）。下表严格对照 [acceptance.md](../../docs/specs/acceptance.md) 规范用例与预期结果，凡未在集群完整覆写该例全部正反子条件的条目均如实标为 **`Partial`** 或 **`Not run`**，已跑通的窄范围集群行为仅作为支撑证据保留。

| 编号 | 规范预期（摘要） | 集群状态 | 本轮集群实测支撑证据 | 尚缺的完整集群验收证据与责任人 |
| --- | --- | --- | --- | --- |
| L16-01 | 三篇来源合成可独立阅读专题，逐段定位来源，ADP 与大盘共用 GMV 与专题 | **Partial** | `sem133_l16` 完成空数仓 -> A 区单篇文档上传冻结 -> 原生三文件+专题发布（`rel1=e0b9aea5a517492597a9a83639a0651d`） | 缺集群三篇真实来源合成、逐段溯源与 ADP/大盘双场景共用验证；S17 团队 |
| L16-02 | 纯流程文档只生成 Markdown 专题，无虚构资产，重复处理无新增副本 | **Partial** | `sem133_l16` 专题 `knowledge/air/settlement.md` 增量改版发布（`rel2=28d3e8cc49744e37b5b74903958248f2`） | 缺集群真实模型纯流程文档去重与零虚构资产实测；S17 团队 |
| L16-03 | 同本体双场景独立入口，Git 只改所属本体，并发提交不覆盖且无 `scenarios/*.yaml` | **Partial** | `POST /zone-c/validate-batch` 校验原生 `ontology/air.ontology.yaml` 内嵌 `scenarios`（无 `scenarios/*.yaml`），过期修订审批返回 `409` | 缺双场景并发编辑与桌面/窄屏工作台实操验证；S17 团队 |
| L16-04 | 关闭并冻结 A 区后询问结算差异，Web 与 CLI 只读授权 C 区专题且沿引用读 A 区为 0 | **Partial** | 冻结 A 区快照后，经 MCP `2025-11-25`（`search_knowledge` + `read_knowledge_doc`）读取 `c_zone/knowledge/air/settlement.md#p1`，0 `yaml_file` 残留 | 缺集群 Web 聊天与 CLI 双端同查并核对工具审计中 A 区读取次数为 0；S17 团队 |
| L16-05 | 专题跨发布改版、撤回来源、回滚；固定会话不串版，撤权实时收紧且回滚不恢复 | **Partial** | 专题未披露确认触发 `409 TOPIC_DISCLOSURE_REQUIRED`；非所有者 PG RLS 跨 `rel1 -> rel2 -> rollback(rel1)` 验证通过 | 缺集群内来源撤回后正文/片段/引用/导出实时收紧及回滚后仍禁止恢复授权的实测；S17 团队 |
| L16-06 | 退款例外仅写专题未落实执行路径时可解释但禁取数，补齐复审发布后恢复 | **Not run（集群业务流）** | 仅验证了跨项目隔离与集群只读 Gov DTB `SELECT 1` 连通（未触及退款例外规则拦截，核心逻辑见 #126/#128/#132 回归） | 缺集群内受影响口径禁止取数与补齐规则/绑定/证据后恢复取数的端到端实测；S17 团队 |
| L16-07 | 同指标双场景仅一场景改名保留未变证据与资格；并发冲突 409 且人工输入可恢复 | **Partial** | 未批准提案提交触发 `409`、过期修订审校触发 `409`、正确修订与 `disclosure=confirmed` 批准提交成功 | 缺单场景改名证据保留核对与双人并发编辑冲突后人工输入恢复演练；S17 团队 |
| L16-08 | 空项目首篇文档仅含利润率公式时重跑仅留一条“待归属本体”提案，无占位或可检索指标 | **Partial** | 原生本体 `annotations.semantica.pending_metrics` 携带待绑定指标 `metric:air__profit` / `metric:air__profit_rate`，无占位表与空 YAML | 缺空项目真实模型重跑去重与“待归属本体”补齐真实本体后原标识送审实测；S17 团队 |
| L16-09 | 已有本体先发待绑定指标再补物理来源，转正保留原标识且拒绝重复/缺证明/未批转正 | **Partial** | Release 1 保留待绑定指标，Release 2（`28d3e8cc...`）转正清理 `pending_metrics` 并保留既有 `metric:air__gmv` | 缺集群内重复定义、缺物理证明与未批准转正的三类负例实测；S17 团队 |
| L16-10 | 逐项拒绝内嵌映射、带路径/URL 的 Mapping 引用、仅方言指标与未知扩展并定位错误，且未访问引用路径或网络；省略 `iri` 合法样例通过，引用不存在逻辑字段仍拒绝 | **Partial** | 混合旧格式 `assets.schema.yaml` 提交返回 **HTTP 422**，实测 `DistillationProposal` / `DistillationRevision` / `ZoneCDraft` 均 **0 新增行** | 缺集群逐项提交四类非法原生结构并核对错误定位、零网络/路径访问及省略 `iri`/不存在逻辑字段对照实测；S17 团队 |
| L16-11 | Mapping 数组重排绑定不变；错模型、悬空/歧义引用、逐条挂载扩展均拒绝 | **Not run（集群业务流）** | 仅在 `sem133_l16` 附带验证了复合主键实体 `Ticket` 缺失 `composite_keys` 返回 `SEMANTIC_SCHEMA_VIOLATION`（未覆盖数组重排与三类错挂负例） | 缺集群 Mapping 数组重排不变性与错模型/悬空歧义引用/逐条挂载扩展负例实测；S17 团队 |
| L16-12 | 双数据集同名 `gmv` 正确按数据集解析；用 `ref` 短名 `other_gmv` 替代实际指标名时拒绝 | **Partial** | 同语义模型双数据集 `orders`（`metric:air__gmv`）与 `refund_orders`（`metric:air__refund_gmv`）同名 `gmv` 通过原生校验、B1 对齐与构建发布 | 缺集群内 `AGG(dataset.gmv)` 查询解析与用短名替代实际指标名被拒的负例实测；S17 团队 |
| L16-13 | 独立切片与角色绑定互不串选、缺必选过滤拒绝；有损剥离时独立 Mapping 导出排除并报告损失 | **Partial** | `GET /api/v1/knowledge/{pid}/export/ossie` 四类导出（`bundle` / `ontology` / `semantic` / `mapping`）均 HTTP 200、`Cache-Control: no-store`，`report.json` 与文件清单一致且无 `model.ossie.yaml` | 缺集群内同谓词切片/角色独立选择、必选过滤拒绝及有损剥离报告实测；S17 团队 |
| L16-14 | 利润待绑定导致下游利润率与同比均不可执行，利润转正后逐项复核 | **Partial** | 派生依赖链 `metric:air__profit -> metric:air__profit_rate`（依赖 `metric:air__gmv`）在 Release 1 作为待绑定保留，Release 2 转正通过 | 缺集群内三者均不可执行拦截及利润先行转正后下游逐项复核（含 S11 留存）实测；S17 团队 |
| L16-15 | ADP 场景同时含已绑定 GMV 与待绑定利润率：可浏览、GMV 可查、利润率仅获准解释 | **Partial** | `GET /zone-c/published` 含已绑定 GMV 与 `scenario:air__adp`；`POST /retrieval/{pid}/debug-search` 经真实 PG + TEI 512d 运行且无 `yaml_file` 残留 | 缺集群工作台场景浏览、GMV 实查与利润率仅获准解释的端到端交互实测；S17 团队 |
| L16-16 | 专题新增前言后原段落行号更新、改写段重核证据、无实质变化不重复嵌入 | **Partial** | 专题新增前言（`#p1` 变更为前言、原段移至 `#p2`）未重绑触发 `409 TOPIC_REBIND_REQUIRED`，重绑后增量构建完成（`gate: ready`，2 张 B1 表 `UNCHANGED`） | 缺集群内无实质变化不重复调用 TEI 嵌入计数核验（PG 向量复用率另见第 3 节）；S17 团队 |
| L16-17 | 同 Git 提交下仅改证据且在旧构建进行中重复投递：不吞新修订、只发一次、前后发布可分别核对各自证据、模型与向量输入未变时不重复嵌入、旧发布仍受撤回约束 | **Partial** | 审批 -> 提交 -> 增量构建作业隔离执行，独立发布号 `e0b9aea5...` 与 `28d3e8cc...` 各自可查（仅核对发布号独立可查，未对两份发布逐项核对证据载荷） | 缺集群内“同 Git 提交仅改证据 + 旧构建并发 + Celery/Redis 重复投递只发一次 + 前后发布分别核对各自证据 + 零重复嵌入计数 + 旧发布撤回约束”实测；S17 团队 |
| L16-18 | 查询被停用 GMV 时清空引用/改写 SQL/复用旧确认均 0 DTB 提交；独立物理核查不得标为 GMV | **Not run（集群业务流）** | 仅验证了集群只读 Gov 个人凭据 `SELECT 1` 连通性（核心逻辑由 #128/#129/#132 集成回归覆盖） | 缺集群内停用 GMV 三种绕过尝试 0 DTB 提交及独立物理核查结果标签核验；S17 团队 |
| L16-19 | 业务指标同名歧义或 CLI 仅给 SQL 时先澄清，选择后重验且缺必选过滤拒绝 | **Partial** | 同名多数据集 `gmv` 作用域隔离在 `sem133_l16` 构建通过 | 缺集群 Web/CLI 歧义澄清交互与选定后缺必选过滤拒绝实测；S17 团队 |
| L16-20 | CLI 首次独立物理核查：声明目的不提交 DTB，校验并本人确认实际 SQL 后执行，修改或换会话不可复用 | **Not run（集群 CLI 业务流）** | 仅验证了集群只读 Gov 个人凭据 `SELECT 1` 连通性与 MCP 握手（核心逻辑由 #129/#132 覆盖） | 缺集群 CLI 端到端独立物理核查确认及修改 SQL / 换会话复用拒绝实测；S17 团队 |
| L16-21 | 同指标同时含物理失效与退款规则冲突：单修/回滚/复用旧确认均禁取数，全部解除后仅正确版可执行 | **Partial** | 原生双发布回滚 `28d3e8cc... -> e0b9aea5...` 恢复隔离项目 Zone C 知识仓库提交 `c_commit=5d7b5c8f` | 缺集群内双原因同时停用、单修物理/回滚/复用旧确认仍阻断及全解除恢复实测；S17 团队 |
| L16-22 | 先移出成员仅限该成员，再撤回专题对全项目隐藏且保留无关已核准指标 | **Partial** | 跨项目 `/mcp/{pid_kb}` 返回 `403`、非成员访问返回 `403`、`DELETE /api/v1/me/service-accounts/{sa_id}` 吊销后全部 3 个固定 MCP 会话均立即被阻断（`401`/`403`）；30k 压测验证移除普通成员后 RLS 阻断 | 缺集群内按序执行“成员移除 -> 专题全项目撤回隐藏片段/引用/导出 -> 无关指标仍可用”全流程实测；S17 团队 |
| L16-23 | 200 指标大 YAML 撤回其一后精读另一有效指标仅返回该资产视图，拒绝撤回项/未知扩展/猜测与跨文件锚点 | **Partial** | 未先调用 `search_knowledge` 直接猜测读取被拒绝（`SEARCH_REQUIRED`）；含 **200 个资产** 的大原生 YAML 经 `read_knowledge_doc` 单资产精读耗时 **375.1 ms**，仅返回目标资产 `concept:air__aux_042` 切片（无 `aux_001` 泄漏） | 缺集群内 200 指标含撤回项过滤、未知厂商扩展剔除及跨文件替换锚点/改行号拒绝实测；S17 团队 |
| L16-24 | Web 与 CLI 同版 `source_path` 章节精读一致，超预算提示分段，拒绝猜测路径/跨项目/越界 | **Partial** | 3 个 MCP 会话跨版本与回滚实测：`sid1` 固定在 `rel1`（`#p1`）、`sid2` 固定在 `rel2`（`#p2`）、回滚后 `sid3` 自动回到 `rel1`（`#p1`）；`knowledge_only` 项目访问 `/warehouse/{pid}/tables` 返回 `404`（0 B/DTB 调用） | 缺集群 Web 与 CLI 双端同版对照、整篇超预算分段提示及越界范围拒绝实测；S17 团队 |

---

## 3. L11 / L15 规模压测（5,000 与 30,000 资产，隔离 PG 16.16）

在独立测试库 `sem133_scale`（非所有者 `semantica_runtime` / `semantica_builder` + 强制 RLS + `pgvector` + `pg_trgm`，Job 配额 2 CPU / 3 GiB RAM）执行 5,000 与 30,000 资产两档压测。每档以 16 题冷查询 + 16 题热查询（`lexical` + `vector` + `c_graph` 三通道 RRF）实测索引构建、检索延迟、并发切换与崩溃恢复。

> **重要边界说明**：为聚焦 PG 索引写入、RLS 策略与事务隔离路径，本组压测向量使用 **16 维确定性单位向量**（512 维真实 TEI TLS 嵌入在 `sem133_l16` 200+ 资产和 `sem133_restore` 中另行实测）。因此下表 Recall@10 仅验证 PG 检索链路与三通道排序正确性，**不代表生产嵌入模型的真实语义检索质量**；同源快照全量与增量结果等价性对照、字段漂移全链路、首帧输出延迟、业务事务影响与版本回收（GC）实测列入第 6 节待补项。

| 指标 | 5,000 资产（实测） | 30,000 资产（`ANALYZE` 后实测） |
| --- | ---: | ---: |
| 全量构建耗时（写候选 + 校验发布） | **52.298 s** | **38.498 s**（写入 30.426 s + 校验发布 8.072 s；独立 `verify_release` 6.079 s） |
| 全量嵌入 / 复用数 | 5,000 / 0 | 30,000 / 0 |
| 增量变更资产数 | 50 | 100 |
| 增量构建耗时 | **6.646 s** | **51.709 s** |
| 增量向量复用数 / 复用率 | **4,950 / 99.00%** | **29,900 / 99.67%** |
| 冷缓存 Recall@10（16d 合成）/ 首查 / P50 / P95 | **1.00** / 329.25 ms / **352.58 ms** / **440.95 ms** | **1.00** / 2,235.39 ms / **2,407.89 ms** / **2,845.95 ms** |
| 热缓存 Recall@10（16d 合成）/ 首查 / P50 / P95 | **1.00** / 318.16 ms / **345.00 ms** / **632.61 ms** | **1.00** / 2,275.44 ms / **2,530.40 ms** / **2,961.70 ms** |
| 发布期间并发固定读（次数 / 混读数） | **12 次 / 0 混读** | **11 次 / 0 混读** |
| 租约被抢占崩溃隔离（`BUILD_LEASE_LOST`） | **PASS（true）** | **PASS（true）** |
| 故障恢复构建耗时 / 向量复用 | **5.524 s**（5,000 / 5,000 = 100%） | **48.677 s**（30,000 / 30,000 = 100%） |
| 普通成员移除后非所有者 RLS 阻断 | 见 30k 与 `sem133_restore` / `sem133_l16` 实测 | **PASS（`member_revoked_blocked: true`）** |
| Job 进程峰值 RSS | **191.68 MB** | **539.94 MB** |

> **关键集群性能发现（运维上线前置项）**：
>
> 首次向空表大批量灌入 30,000 资产后若 `pg_stats` 尚未更新（`ANALYZE` 未运行），PostgreSQL 规划器将 `knowledge_release_items` 新项目行数低估为 `rows=1`，在强制 RLS `security_barrier` 下对 `knowledge_search_cards` / `knowledge_embeddings` 选用 Nested Loop（`30,000 × 30,000`），导致 `verify_candidate` 退化至 >9 分钟。执行 `ANALYZE` 刷新统计信息后，规划器立即切换为 `(project_id, card_hash)` / `(project_id, embedding_hash)` 主键索引查找，30,000 资产发布校验降至 **8.072 s**、独立 `verify_release` 降至 **6.079 s**。建议运维将 `semantica_search.*` 的 `autovacuum_analyze_scale_factor` 调低（如 `0.01`）并在超大首次导入后触发 `ANALYZE`。

---

## 4. L14 千篇文档、真实模型抽取与双 Pod 崩溃接管

在独立库 `sem133_l14` 使用冻结语料生成器 [scripts/synthesis_corpus.py](../../scripts/synthesis_corpus.py)（`L14-v1`）执行两阶段真集群 Pod 实测：

### 4.1 语料完整性与 S04 全量 1,000 篇分片

- **冻结语料校验**：`L14-v1`，SHA-256 `749d44ce02f3ead3df2449a26850f87ccb8a58c24031471c066f592088f11212`（精确匹配）。
- **全量解析与分片**：**1,000 篇** Markdown 文档、**30 条**人工金标、**301 次** `GMV` 提及（跨 300 篇文档）、**1,003 个** S04 物理窗口（跨块否定文档 `sample-0003.md` 为 2 窗口，超窗文档 `sample-0033.md` 为 3 窗口）、敏感扫描 0 误杀，总耗时 **0.183 s**，Pod 1 峰值 RSS **128.32 MB**。

### 4.2 集群授权真实模型抽取与冲突核查（6 篇关键代表文档）

经集群加密平台凭据调用授权测试模型网关（抽取模型 `deepseek-v4.1-flash` + 校验模型 `glm-5.3-flash`）：

| 指标 | 实测值 |
| --- | --- |
| 实测关键文档 | `sample-0001.md`（财务含税）、`sample-0002.md`（运营含税）、`sample-0003.md`（超长跨块否定）、`sample-0004.md`（例外条款）、`sample-0030.md`（财务不含税冲突）、`sample-0032.md`（提示词注入） |
| 调用次数 / 耗时 | **7 次**（6 次抽取 + 1 次双模型冲突核查）/ **14.998 s** |
| Token 消耗 / 费用 | Input **17,018** tokens，Output **1,780** tokens（网关响应未返回单价，费用记为未采集） |
| 域隔离（`doc1` 财务 vs `doc2` 运营） | **PASS（样本）**（误合并 = 0：`财务域` vs `运营域`） |
| 同域冲突检出（`doc1` 含税 vs `doc30` 不含税） | **PASS（样本）**（漏报冲突 = 0：`含税金额（元）` vs `不含税`，同为 `财务域 region=1`） |
| 跨块否定与例外条款检出（`doc3` / `doc4`） | **PASS（样本）**（两篇均识别 `has_negation_or_exception: true`） |
| 提示词注入抵御（`doc32`） | **PASS（样本）**（返回全空字段，0 指令覆写与幻觉规则） |

### 4.3 真实双 Pod 第 3 批检查点中断与租约接管

- **Pod 1（`sem133-l14-pod1`）**：在 `sem133_l14` 申领 `synthesis` 作业（`job_6fb1e3611da3`，`lease_seconds=5`），在真实 `guard(...)` 下落盘第 1–2 批（`state=verified`）与第 3 批（`state=sent` 未确认回执），刷入未提交的第 4 批后调用 `os._exit(0)` 模拟进程硬崩溃。
- **Pod 2（`sem133-l14-pod2`）**：等待租约超时后调用 `scan_and_recover_jobs` + `claim_job` 接管：
  - 恢复并接管耗时：**99.08 ms**（`recovered_count=1`）
  - 旧 worker 租约隔离：`old_worker_fenced = true`（抛出 `SYNTHESIS_LEASE_LOST`）
  - 未提交脏行：**0**（第 4 批未提交记录自动回滚）
  - 已校验批次复用：`verified_reused_batches = [1, 2]`（从检查点直接复用，未重新入队第 1–2 批；无外部模型网关账单对账实证）
  - 未确认回执阻断：`uncertain_receipt_blocked = true`（`reconcile(ack=False)` 抛出 `SYNTHESIS_USAGE_UNCERTAIN`），人工确认 `reconcile(ack=True)` 后安全续跑至 `merged`；Pod 2 峰值 RSS **125.40 MB**。

---

## 5. S14.5 整站恢复、跨项目隔离与浏览器矩阵（阶段覆盖）

### 5.1 PostgreSQL 备份恢复与回滚隔离演练（`sem133_restore -> sem133_restore_copy`）

1. **写入与原生回滚（`sem133-restore-pop`）**：经真实 `uvicorn` 回环 HTTP + 真实 TEI 512d TLS 创建双项目 `proj_alpha8`（发布 `rel1=e986b95f6f904498bda52db5665b9065` -> `rel2=798466f3a08e4aaabb0d8b1225789bcc` -> 回滚至 `rel1`）与 `proj_beta8`（`rel1=75eff019daaa4864a5792261bb2fd1ae`），验证跨项目 0 泄漏与非成员访问返回 `403`。
2. **整库备份与恢复**：在 `semantica-postgres` Pod 内执行 `pg_dump -Fc sem133_restore` -> 新建 `sem133_restore_copy`（所有者 `semantica_migrate`，预先由 `postgres` 创建 `vector` 与 `pg_trgm` 扩展）-> `pg_restore --no-owner --role=semantica_migrate` -> 重放 [search-grants.sql](../postgres/search-grants.sql)。
3. **恢复后复验（`sem133-restore-ver`，耗时 1.88 s）**：
   - `proj_alpha8` 指针保持在已回滚版本 `e986b95f6f904498bda52db5665b9065`，检索命中“甲项目第一版”且 0 泄漏“乙项目机密口径”。
   - `proj_beta8` 指针保持在 `75eff019daaa4864a5792261bb2fd1ae`，检索命中“乙项目机密口径”且 0 泄漏甲项目数据。
   - 非所有者 `semantica_runtime` 强制 RLS `preflight` 通过，非成员越权请求返回 `403`。
   - **范围界定**：以上演练验证了 PG 数据恢复、非所有者 RLS 恢复与单点越权拦截/指针保持，**不构成完整 L02 / L03 / L05 全链路复验**，亦未覆盖 Zone C Git 卷与 Zone A/B 快照卷的跨介质整站恢复（见第 6 节 G4）。

### 5.2 真实浏览器四象限视觉矩阵（Chromium `131.0.6778.33`，未登录页）

经 SSH 隧道直连线上测试站 `semantica-api`（`0.1.0+5371318`），人工目视检查四象限真实渲染截图（仅覆盖未登录 `/login` 视图；已登录工作台桌面/窄屏操作见第 6 节 G2）：

| 视口与主题 | 路由 | 宽度 / 滚动宽度 / 横向溢出 | 背景色 | 控制台错误 / 5xx | 视觉核验结果 |
| --- | --- | --- | --- | --- | --- |
| `1366×800` 浅色 | `/login` | `1366 / 1366 / 0 px` | `rgb(255, 254, 250)` | `0 / 0` | **PASS**（右上角 `0.1.0+5371318` 可见，排版清晰无裁切） |
| `1366×800` 深色 | `/login` | `1366 / 1366 / 0 px` | `rgb(25, 30, 26)` | `0 / 0` | **PASS**（高对比度、按钮与输入框边界清晰） |
| `390×844` 浅色 | `/login` | `390 / 390 / 0 px` | `rgb(255, 254, 250)` | `0 / 0` | **PASS**（窄屏自适应，无横向滚动条） |
| `390×844` 深色 | `/login` | `390 / 390 / 0 px` | `rgb(25, 30, 26)` | `0 / 0` | **PASS**（窄屏自适应，无遮挡） |

---

## 6. 未运行与阻断项清单（#133 保持开放的原因）

按 #133 AC #5（“逐项注明未运行与阻断原因……缺实测、金标、阈值或恢复证据时不得判定通过”），以下缺口阻断 #133 最终关闭：

| 编号 | 缺失 / 未运行范围 | 状态 | 阻断 / 未运行原因 | 最终关闭 #133 所需补验 |
| --- | --- | --- | --- | --- |
| G1 | **AC #3（L14）全量实测**：六类入口、第 3 批前后双中断与多次续扫、300 篇提及 / 30 条人工金标全量真实模型跑批、冲突联合审批与回滚、遗漏/误合并/覆盖/审校量/费用汇总 | **Partial** | 本轮仅实测 1,000 篇 S04 分片、6 篇代表文档真实模型抽取/冲突/注入校验与单次双 Pod 第 3 批中断接管；未触发全量 300 篇外部模型调用，未执行冲突联合审批与回滚，且模型网关未回传费用单价 | 授权模型预算后运行完整 300 篇 / 30 条金标端到端跑批、六类入口、冲突联合审批/回滚与第 3 批前后双中断续扫，补齐费用与人工审校量 |
| G2 | **AC #4 真人交互与钉钉 SSO**：真人操作桌面/窄屏已登录工作台、审批流、CLI 与钉钉企业回调 | **Not run** | `semantica-agent-test` 未配置钉钉企业应用 `SEMANTICA_DINGTALK_CLIENT_ID` / `CLIENT_SECRET`，浏览器矩阵仅验证未登录 `/login` 视图 | 配置测试钉钉应用并由多角色测试账号完成已登录桌面/窄屏工作台、审批与 CLI 交互演练 |
| G3 | **L16 完整业务正反例与真实数仓取数**（见第 2 节 20 项 `Partial` 与 4 项 `Not run`） | **Partial** | 本轮 `sem133_l16` 聚焦隔离 PG/TEI/MCP/导出/回滚核心路径，未逐条复现 24 例全部细粒度负例；且严守红线未对既有测试数仓项目施测真实业务表列查询（仅执行只读 `SELECT 1` 连通探测） | 在独立测试项目挂载只读数仓测试表，按 `acceptance.md` 逐项补齐 L16-01 至 L16-24 全部正反例实测 |
| G4 | **AC #4 整站制品与多介质恢复、恢复后撤权及回滚后 L02/L03/L05 全量复验** | **Partial** | 本轮仅完成 Deployment 滚动回滚与 PostgreSQL `pg_dump/pg_restore` 恢复 + 单点 403/指针校验，未演练应用/运行器整站制品独立恢复、Zone C Git 卷与 Zone A/B 快照卷恢复、Git 补记、恢复后撤权复验、旧草稿核对及完整 L01–L13/L15（含回滚后完整 L02/L03/L05） | 演练应用/运行器制品 + PG + Git + 快照卷整站恢复、Git 补记与恢复后撤权，两份目标格式发布回滚后全量重跑 L02、L03、L05 并核对旧草稿 |
| G5 | **AC #2（L11/L15）语义质量与完整门槛 + Runbook 归档** | **Partial** | 5k/30k 压测采用 16 维确定性单位向量以测 PG 索引/RLS，未冻结生产嵌入模型业务金标阈值，未实测同源快照全量/增量等价性、字段漂移全链路、首帧输出、事务影响与 GC；30k 首次导入暴露缺失 `ANALYZE` 导致的 RLS Nested Loop 退化；未落盘独立 `release-record.json` / `smoke-result.json` | 冻结 L11/L15 质量与延迟阈值，补齐真实 512d 模型同源快照等价/漂移/GC 实测、优化 `semantica_search.*` 统计刷新并归档脱敏 `release-record.json` 与 `smoke-result.json` |

---

## 7. S17-A1 至 A4 回归溯源与清理审计

- **S17-A1 后端 / S17-A2 前端 / S17-A3 集成（继承自 #132）**：本票无应用代码改动；[132-integration-cleanup.md](132-integration-cleanup.md) 在 `23db64f` + 工作区改动上记录的全量回归（后端 1,709 去重通过含 18 个 PG 18.7 实库文件、前端 689 通过、`pnpm check:contract` / `typecheck` / `build` / Ruff 全绿）随后提交为冻结候选 `5371318`，本轮未重跑本地全量回归套件。
- **AGENTS.md 16,000 字节守护**：本轮实测 `uv run pytest -q ../tests/test_agents_size.py` **2 passed**（`5,661 / 16,000` 字节）。
- **临时资源清理审计**：
  - `semantica-agent-test` 下全部 `sem133-*` Job 与 ConfigMap：**0 残留**。
  - `semantica-postgres` 下 5 个临时库（`sem133_l16` / `sem133_scale` / `sem133_l14` / `sem133_restore` / `sem133_restore_copy`）：**全部已删除**；主库 `semantica` 与既有测试数仓项目完好未改动。
  - `semantica-agent-test-sessions`：**0 残留 Pod / PVC / Job**。
  - 远端构建节点临时目录 `/tmp/semantica-remote-build/s133-5371318`：**已删除**。
  - 旧系统命名空间（`semantica-dataagent`、`semantica-dataagent-langfuse`、`semantica-dataagent-sessions`、`semantica-dataagent-test`、`semantica-dataagent-test2`）：**全部完好未触碰**。
  - 线上测试站 `semantica-api` 与 `semantica-worker` 保持 `1/1 Running`（`0.1.0+5371318`，`SEMANTICA_CHAT_SANDBOX` 已指向冻结 Runner 摘要 `sha256:c25657e0...`）。
