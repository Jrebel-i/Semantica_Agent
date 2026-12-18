# #142 · S18.8 整站回归与隔离 K8s 集群 L17 阶段性验收记录（候选 `0.1.0+e903cde`，#142 保持开放）

> **验收结论**：**Automated Whole-Site Regression & Isolated Cluster Checks Passed — S18.8 Cluster Acceptance PARTIAL / OPEN（S18-A1/A2 本地全量回归、远端 SSH 隔离部署、官方冒烟、真实双浏览器 Chromium 131 55/55 多断点双主题矩阵与自动分享/克隆/撤销链路全部通过；依据 [acceptance.md](../../docs/specs/acceptance.md) 第 167 行退出条件，因涉及真人手机钉钉扫码、隔离授权业务表取数、部分细分子项及独立性能/二进制截图归档尚待补齐，整体验收记为阶段性 PARTIAL，#142 保持开放，不宣称最终发布验收全部完成）**。
>
> 基于同一冻结候选 `0.1.0+e903cde`（提交 `e903cdec764bc7fe1360c9fc063fb11857c4869d`，App `sha256:546f047d...`，Runner `sha256:edc1a79a...`，Alembic 单迁移头 `0060_chat_session_pin`，前端静态指纹 `bundle_hash: 22a669c88e0a`），本轮完成 S18-A1/A2 本地全量回归、远端 SSH 不可变镜像构建与 `semantica-agent-test` 升级冒烟、以及隔离临时库 `sem142_l17` 上的真实集群组件 + 真实双独立浏览器（Chromium `131.0.6778.33`）L17-01 至 L17-17 逐项实测与零残留清理。
>
> **验收日期**：2026-12-18
>
> **隔离环境**：Kubernetes 测试命名空间 `semantica-agent-test`、受限会话命名空间 `semantica-agent-test-sessions` 及临时隔离库 `sem142_l17`（测试后已 100% 删除，严守红线，未触碰 `semantica-dataagent*` 旧系统命名空间与既有测试数仓项目）。

---

## 1. 冻结候选制品、回退基线与冒烟存证

所有镜像均仅通过授权 SSH 在远端构建节点（Docker `25.0.14`）基于冻结提交 `e903cde` 构建推送，未使用本地 Docker，未改动任何历史迁移文件（仅包含 S18.2 新增的 `0060_chat_session_pin`）。

| 字段 | 冻结值 / 实测状态 |
| --- | --- |
| 候选分支与提交 | `s18/workbench-ui` @ `e903cdec764bc7fe1360c9fc063fb11857c4869d`（短 SHA `e903cde`） |
| 发布运行编号 | `s142-e903cde` |
| App 镜像摘要 | `semantica-agent@sha256:546f047dba0e860484b204427b8c886c0ffa358b5c08a08ef67d04b388d79c8f` |
| Runner 镜像摘要 | `semantica-agent-runner@sha256:edc1a79ab0a899b4beefca37c20d29c4e8cb652cff2592248e963e359966e61a` |
| 回退基线（S17 候选 `5371318`） | App `sha256:53d520e70ab213a99da7065a885c2c6d6fdfa7546faf59efe35855b33c2c1af7`；Runner `sha256:c25657e025caf848ed6a055128ff4f83d71baed458feb86a952c2da73b512b12`；迁移头 `0059_pg_only` |
| Alembic 迁移头 | `0060_chat_session_pin (head)`（线上 `semantica-migrate-s142-e903cde` 升级成功 + 隔离库 `sem142_l17` 实测 `upgrade head -> downgrade 0059_pg_only -> upgrade head` 闭环通过） |
| 前端静态指纹 | `bundle_hash: 22a669c88e0a`（`build_aligned: true`、`verified_assets: 2`） |
| Runbook 脱敏摘要归档 | [s142-release-record.json](artifacts/s142-release-record.json)、[s142-smoke-result.json](artifacts/s142-smoke-result.json) |

### 1.1 线上发布、冒烟、迁移守卫与基础设施实测

| 验证项 | 状态 | 实测输出与脱敏证据 |
| --- | --- | --- |
| 远端 SSH 预检与构建 | **PASS（真实集群）** | `preflight.sh` 与 `remote-build.sh` 通过（`docker=25.0.14`），产出并校验双方 `@sha256` 不可变摘要 |
| 先迁移后发布 + 运行权限复检 | **PASS（真实集群）** | `job/semantica-migrate-s142-e903cde` 执行 `0059_pg_only -> 0060_chat_session_pin` 成功；`job/semantica-check-s142-e903cde` 校验通过后才更新 `semantica-api`、`semantica-worker`、`cronjob/semantica-build-dispatch` |
| 官方整站冒烟（`deploy/scripts/smoke.sh`） | **PASS（真实集群）** | `status: "passed"`、`build_id: "0.1.0+e903cde"`、`migration_head: "0060_chat_session_pin"`、`bundle_hash: "22a669c88e0a"`、`build_aligned: true`，6 路路由与 2 份静态资源 SHA-256 校验全过 |
| 迁移头不匹配 `/readyz` 保护与回退演练 | **PASS（真实集群）** | 在 `0060_chat_session_pin` 库上直接切回旧镜像 `5371318`（期望 `0059_pg_only`）时，旧镜像 `/readyz` 准确拒绝就绪（`2/3 Running`），K8s 保留健康 `e903cde` 副本不中断服务，验证 [RUNBOOK.md](../RUNBOOK.md) 第 5 节先恢复库快照再切旧镜像的安全约束；随后恢复 `e903cde` 滚动发布成功。隔离库 `sem142_l17` 另完整演练 `0060 -> 0059 -> 0060` 升降级闭环 |
| 集群真实 512d TEI TLS 探活 | **PASS（真实集群）** | Embedding `Xenova/bge-small-zh-v1.5`（512 维，TLS 验签）`healthy`（`46 ms`）；Rerank `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1` `healthy`（`7 ms`） |
| 集群真实双模型网关连通与文档迁移 | **PASS（真实集群）** | 经加密凭据库沿用平台密钥（`secret_action: "keep"`，`req_ac7e12dc0146`），真实调用 `deepseek-v4.1-flash` + `glm-5.3-flash` 完成甲/丙两项目 Zone A 文档迁移并 `import_confirmed`（`req_eb2e2d1dc673`、`req_9245c9240d0b`） |
| 线上钉钉 OAuth 协议核验 | **PASS（协议）/ 人工扫码待补** | 线上 `GET /api/v1/auth/dingtalk/start` 返回 `200 OK`（`req_d004b99d820c`，含绑定 Cookie 及钉钉授权跳转链接）；伪造 `state` 调用回调准确拦截返回 `400 AUTH_DINGTALK_STATE_INVALID`（`req_5af39cdea36f`） |

---

## 2. S18-A1 至 A3 本地全量回归汇总（锚定候选 `e903cde`）

| 回归套件 | 执行命令（摘要） | 实测结果 | 回归发现与修复 |
| --- | --- | --- | --- |
| 后端全量（166 文件，4 互斥分片，SQLite/非 PG） | `uv run pytest -q --tb=short`（4 路互斥分片覆盖全部 166 文件） | **1,672 passed, 0 failed**（58 项 PG 专用在独立 PG 轮次全跑） | 0 失败 |
| PostgreSQL 18.7 实库专项（全部 18 个 PG 文件） | `SEMANTICA_TEST_PG_BIN=... uv run pytest -q tests/*pg*.py tests/test_postgres_projects.py tests/test_synthesis_worker.py` | **67 passed, 0 failed, 0 skipped**（合计去重 **1,730 passed, 0 failed**） | 发现 `test_chat_pg.py` 仍使用 S18.2 前的旧分享入参，已同步改为 `POST /share-preview` + `preview_digest` 并复测 3/3 全绿 |
| 后端代码规范、契约与单迁移头 | `uv run ruff check src tests`、`ruff format --check src tests`、`alembic heads`、`uv run semantica-openapi`、`../tests/test_agents_size.py` | **全部通过**（431 Python 文件格式规范、`0060_chat_session_pin (head)`、`AGENTS.md` 2/2 通过） | 格式化 `test_ossie_contract_templates.py` 与 `test_chat_pg.py` |
| 前端全量 Vitest（55 测试文件） | `cd web && pnpm vitest run` | **55/55 文件、974/974 passed, 0 failed** | 定位并修复 `DingTalkAuthFlow.test.tsx:344` 在单项目重定向前的并发时序竞态 |
| 前端类型检查、双契约校验与生产构建 | `pnpm typecheck`、`pnpm check:contract`、`pnpm build` | **全部通过**（离线 Ossie 0.3.0.dev0 3 Schema / 4 模板 + OpenAPI TS 校验通过；生产构建 `index-B6jVn6is.js` 1,251.56 kB / gzip 359.37 kB） | 0 错误 |

---

## 3. S18-A4 隔离集群 L17-01 至 L17-17 逐项实测矩阵

在隔离临时库 `sem142_l17`（非所有者 `semantica_runtime` / `semantica_builder` + 强制 RLS + 真实 512d TEI + 真实双模型网关 + 隔离临时 Pod `sem142-l17-api`，运行冻结镜像 `sha256:546f047d...`）准备三项目与分权账号：
- **项目**：数仓甲 `s142_dw_a`（`数仓甲 · 机票销售中心长期中文名称验证项目`）、数仓乙 `s142_dw_b`（`数仓乙 · 同名资产隔离项目`，含独立同名 `GMV`）、纯知识丙 `s142_kb_c`（`纯知识丙 · 客服与结算流程专题`）。
- **分权账号**：平台管理员 `s142_admin`、仅管甲的维护者 `s142_maint_a`、仅属甲的成员 `s142_member_a1` 与 `s142_member_a2`、仅属乙的成员 `s142_member_b`、待准入账号 `s142_pending`、甲评测员 `s142_eval`。

> **状态分级约定（遵循 [acceptance.md](../../docs/specs/acceptance.md)）**：
> - **`PASS（真实集群）`**：核心交互与后端不变量已在冻结镜像 + 真实 PG 16 强制 RLS + 真实 Chromium 131 / 集群组件上完整实证。
> - **`Partial（含外部/替身边界）`**：主链路已在真实集群与浏览器实测通过，但涉及真人手机扫码、实时外部 Gov 业务表取数或合成 B 区元数据替身的子分支单独列明缺口、影响与复验条件。

| 编号 | 验证范围（摘要） | 状态 | 实测步骤、结果与脱敏证据（`request_id` / 实体标识） | 边界与复验条件 |
| --- | --- | --- | --- | --- |
| L17-01 | 分权登录、可折叠侧栏、键盘搜索与无权深链隔离 | **PASS（真实集群）** | Chromium 131 实测：`s142_admin` 访未登录深链 `/p/s142_dw_a/knowledge/semantics` 自动跳转 `/login` 填表登录后精确回跳；`s142_member_a1` 登录后侧栏无 `/governance` 入口、收起/展开侧栏正常、访问无权深链 `/p/s142_dw_b/ask` 被拦截且无乙项目内容闪现 | 无 |
| L17-02 | 钉钉准入、授权范围预览、并发冲突与全局目录重授 | **Partial（含物理扫码边界）** | 线上 `/auth/dingtalk/start` `200`（`req_d004b99d820c`）、伪造 `state` 回调 `400 AUTH_DINGTALK_STATE_INVALID`（`req_5af39cdea36f`）；隔离库实测 `s142_pending` 准入（`req_b5fc472adddf`）-> 过期 `expected_memberships` 触发 `409 GRANT_CONFLICT`（`req_de8edc5f2335`）-> 撤销授权（`req_15b222c08350`）后旧会话立即 `401` -> 全局目录检索禁用账号并重授成功（`req_30e96d357a98`） | 真人手机端钉钉扫码首次登记待人工在测试站完成（负责人：发布验收人） |
| L17-03 | 个人空间六栏、技能导入/覆盖与模型同步 | **PASS（真实集群）** | 真实绑定个人密钥并调用集群网关同步模型（`POST /me/litellm/sync-models` `200`）；技能单文件上传（`req_ac99fb5a3a89`）-> 重名冲突拦截 `409 SKILL_NAME_CONFLICT` -> ZIP 覆盖更新成功（`req_05691a2edc00`）；Chromium `/settings` 全视口双主题渲染正常 | 无 |
| L17-04 | 会话跨页持久置顶与刷新保留 | **Partial（核心置顶通过，跨会话操作待补集群实测）** | 为 `s142_member_a1` 创建 13 个会话跨两页（`page_size=10`），将第 2 页会话 `4e890e14dddf40dba4f46aac00223858` 置顶（`req_b26ad79adb46`），服务端分页立刻将其排至第 1 页首位；Chromium 刷新后侧栏顶部稳定显示置顶标记与 `1 / 2` 分页 | 编辑当前输入同时对另一会话依次改名/归档/恢复/删除的集群浏览器实测待补（本地 Vitest `ChatSessionsFlow.test.tsx` 已回归覆盖，负责人：S18 验收人） |
| L17-05 | 问数取数门禁与无个人取数凭据保护 | **Partial（不触碰真实数仓表）** | Chromium 实测未绑定个人 DTB 凭据时界面明确显示 `只读取数未绑定` / `需绑定个人密钥 (412)` 并禁止执行；API 尝试签发 `knowledge_and_query` 凭据拦截 `412 CREDENTIAL_DTB_KEY_MISSING`。取数计划重验、SSE 断流恢复与单次提交不变量另已由 S18-A2 `QueryCard.test.tsx`（88 例）及 `ChatSessionsFlow.test.tsx`（138 例）回归覆盖 | 隔离授权测试表上的真实 Doris/Presto 业务取数、图表切换、三格式下载与在线 SSE 断流恢复待人工带真实个人只读表权限复验（负责人：发布验收人） |
| L17-06 | 多轮依据抽屉、深浅主题切换与纠错 | **Partial（抽屉与双主题通过，纠错与旧版不可用待补集群实测）** | Chromium 131 实测：`1366×800` 桌面端点击依据后右侧并排展开 `本轮引用` 抽屉（核对发布 `ae1b5dbb496044bfa01d99cfcd60a2c5`），`390×844` 与 `1120px` 下自动切为覆盖层无横向溢出；普通成员无管理越权入口 | 在隔离集群浏览器中对多轮问答逐轮核对选中轮次的问题/发布/摘录/回执一致性、验证旧发布不可用时不替换来源，以及打开/关闭旧发布摘录并提交单条引用纠错的端到端演练待补（负责人：S18 验收人） |
| L17-07 | 双独立浏览器自动分享、剪贴板降级、登录回跳、克隆与撤销 | **PASS（真实集群）** | **两套完全独立的 Chromium 131 进程与配置目录实测**：Browser 1（`s142_member_a1`）打开 `ShareDialog` 无手填 `<textarea>`、默认 7 天、自动回显服务端摘要（`req_aa2c16320f2f`，篡改摘要返回 `409`），生成链接 `/p/s142_dw_a?share=cd362322551843c8927e973597723418` 并实测剪贴板拒绝降级为选中输入框手动复制；Browser 2（`s142_member_a2`）直接访问链接跳转 `/login` 登录后只读查看（摘要一致，原提问/附件/SQL 零泄露）并成功克隆独立会话；Browser 1 确认撤销后 Browser 2 刷新链接显示失效且零摘要 | 无 |
| L17-08 | 五栏文件式语义资产、双本体切换与纯知识无物理入口 | **PASS（真实集群）** | Chromium 131 实测 `/p/s142_dw_a/knowledge/semantics` 显示 5 栏（`本体模型`/`语义模型`/`映射模型`/`知识专题`/`模型契约`），同时载入 `air.ontology.yaml` 与 `settlement.ontology.yaml` 及待绑定 `机票利润率`；切至纯知识 `s142_kb_c` 仅见 `返回问数`/`语义资产`/`业务文档`/`检索调试`，0 数仓入口且 DTB 接口不可用 | 无 |
| L17-09 | 离线 Ossie `0.3.0.dev0` 模型契约标签、SHA-256 与模板校验 | **PASS（真实集群）** | Chromium 131 点击最右 `模型契约` 标签，核验展示 `0.3.0.dev0`、本体/语义/映射三类模型切换、64 位 SHA-256 校验值与复制/下载操作；`pnpm check:contract` 与 `test_ossie_contract_templates.py` 验证三份 Schema SHA-256 与四份模板联合整树校验通过 | 无 |
| L17-10 | 业务文档目录树、双模型平台配置与真实双模型迁移 | **PASS（真实集群）** | 平台管理员 `PUT /admin/platform-sk`（`secret_action: "keep"`，`req_ac7e12dc0146`）保留密钥更新双模型；非管理员 `s142_maint_a` 访问返回 `403`（`req_54240e6b3dc1`）；长中文路径 `业务规范/2026机票业务核心口径与长路径归档目录` 及长文件名上传并经真实集群双模型完成迁移确认（`req_eb2e2d1dc673`） | 无 |
| L17-11 | 多文件联动审校、悬空引用阻断与增量发布 | **Partial（悬空引用与多文件构建通过，冲突/驳回/仅证据修订待补集群实测）** | 故意构造悬空指标引用 `metric:air__nonexistent` 提交提案被准确拒绝 `422`（`req_67cccf85f1ee`）；合法五文件（2 本体 + 语义 + 映射 + 带来源绑定专题）审批提交并构建 `rel_a1`，随后专题增量改版提交并增量构建 `rel_a2`（复用 15 片段） | 同文件修订冲突（409）、退回重提与同 Git 提交仅证据变动发布的隔离集群端到端演练待补（本地 `ReviewBatch.test.tsx` 与 `EvidenceRelease.test.tsx` 已回归覆盖，负责人：S18 验收人） |
| L17-12 | B 区同名异库表、全量/增量构建与回滚预览 | **Partial（含合成 B 区元数据替身）** | 在 `s142_dw_a` 通过 `trigger_dtb_pull` + `snapshot_store` 确认包含同名异库表（`hive.air_dw.eligible_orders` 与 `hive.air_staging.eligible_orders`）的只读快照；执行真实 512d TEI 全量构建 `rel_a1`（`a6b94dd5375c405b841152ed5ad4e3c7`，`job_5e7c93673051`）与增量构建 `rel_a2`（`ae1b5dbb496044bfa01d99cfcd60a2c5`，`job_59ca74fbc946`），`GET /snapshots/{rel_a1}/rollback` 回滚预览返回 `200`（`req_5debf50c1d62`） | B 区表元数据使用合规合成替身以严守不触碰既有测试数仓项目红线；真实 Gov 元数据同步、私密取样与受损绑定对齐重验待分配独立授权只读测试库后补验（负责人：发布验收人） |
| L17-13 | 固定发布检索与 A 区召回开关 | **PASS（真实集群）** | `POST /retrieval/s142_dw_a/debug-search` 分别固定 `rel_a1`（`req_6a88150d2e2e`，5 命中）与 `rel_a2` 仅查 C 区且关闭重排（`req_f0500a36c837`，5 命中，返回 `a_recall_enabled` 状态位）；Chromium `/p/s142_dw_a/retrieval` 全视口渲染正常 | 无 |
| L17-14 | 本地接入 MCP SA 签发、协议检索、跨项目拒绝与吊销 | **Partial（SA 签发/MCP 检索/吊销通过，Web CLI 声明确认待补集群实测）** | `s142_member_a1` 签发 `knowledge_read` SA（`sa_05eec95a0d05`，`req_b59c88cfebae`，密钥仅返回一次），完成 MCP `2025-11-25` `initialize` 与 `search_knowledge`（5 命中）；跨项目调用 `/mcp/s142_dw_b` 返回 `403`；吊销 SA（`req_8d9470c4cee9`）后原会话再次调用立即返回 `401` | 在 Web 界面完成 CLI 独立物理核查目的声明与 SQL 计划确认后返回原客户端的集群实测待补（本地 `PersonalMcpSaFlow.test.tsx` 与 `QueryCard.test.tsx` 已覆盖，负责人：S18 验收人） |
| L17-15 | 点赞工单、权限隔离、转题与评测前置冲突校验 | **Partial（工单转题与 409 前置拦截通过，修改重审与评测执行待补集群实测）** | `s142_member_a1` 点赞生成工单 `TKT-ba686341c6694f559f8f1e012eea1116`，验证其访问 `/eval/s142_dw_a/cases` 仍被拒 `403`；`s142_eval` 审定转题 `CASE-9be9c7c3dc2a4880bdafcf2da6f79141` 并批准；携带过期 `expected_case_revisions` 发起评测被原子拦截 `409 EVAL_SNAPSHOT_CHANGED`（`req_a3fcc278ef7f`）且创建运行数为 `0` | 从四类来源（演化/冷启动/纠错/缺口）分别进入统一审校、题目修改与重审、验证未审题禁止执行，以及实际执行一次评测批次并核对报告状态（未运行/执行失败/不通过）的隔离集群实测待补（本地 `EvaluationFlow.test.tsx` 25 例与 `CasePanel.test.tsx` 17 例已覆盖，负责人：S18 验收人） |
| L17-16 | 甲/乙同名资产项目与纯知识丙跨项目隔离 | **Partial（跨项目隔离与切换通过，迟到响应/归档/登录过期集群演练待补）** | `s142_member_b` 访问甲项目 `zone-c/files` 与 `chat/sessions` 均返回 `403`；Chromium 在甲（`机票成交金额`）、乙（`酒店确认总额`）、丙（`纯知识丙`）三项目间连续切换，核验顶栏、资产列表与会话零串读、零跨项目泄露 | 在集群浏览器中注入甲项目迟到响应、验证回到甲时按当前身份重新读取、测试项目归档/运行时撤权/过期登录并验证失效请求不复用新身份写入的并发竞态复验待补（前端单测各组件 `RequestGenerationGuard` 已覆盖，负责人：S18 验收人） |
| L17-17 | 隔离 K8s 构建指纹、深链刷新、Pod 重建恢复与失败/迁移守卫 | **Partial（构建指纹/深链/迁移守卫/Pod 重建通过，进行中任务重启恢复待补）** | `smoke.sh` 核验线上 `bundle_hash: 22a669c88e0a` 与 `0.1.0+e903cde` 一致；Chromium 实测深链刷新登录回跳与 `<meta name="semantica-bundle-hash">` 匹配；完成 `pod/sem142-l17-api` 重建恢复及线上 `e903cde -> 5371318 -> e903cde` 迁移头守卫演练，无重复业务写入 | 在进行中的流式问数与长文迁移任务中途重启 `semantica-api`/`semantica-worker` 并续跑及演练一次真实失败发布后回滚的集群实测待补（负责人：S18 验收人） |

---

## 4. 真实浏览器多断点、双主题与视觉走查结果（55 / 55 PASS）

使用真实 Chromium `131.0.6778.33` 对 10 条重构路由（`/p/s142_dw_a/ask`、`knowledge/semantics`、`knowledge/documents`、`distillation/all`、`builds/pipeline`、`retrieval`、`evaluation`、`tickets`、`/governance`、`/settings`）在 **5 组视口** × **深浅双主题**下共执行 **55 项实测**（另含代表性桌面浅色与手机深色截图目视复核）：

| 视口 / 断点 | 主题覆盖 | 路由数 | 横向溢出数 | 空页数 | 控制台错误 / 异常 / HTTP 5xx | 焦点与长名称表现 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| 桌面 `1366 × 800` | `light` + `dark` | 10 × 2 = 20 | **0** | **0** | **0 / 0 / 0** | `Tab` 焦点落于有效交互元素，长中文项目名/文件名不撑破容器，依据抽屉右侧并排显示 |
| 手机 `390 × 844` | `light` + `dark` | 10 × 2 = 20 | **0** | **0** | **0 / 0 / 0** | 移动端抽屉触发按钮焦点清晰，长项目名 `truncate` 截断优雅，深浅配色对比度正常 |
| 断点 `1120 × 800` | `light` | 5 | **0** | **0** | **0 / 0 / 0** | 依据抽屉切换覆盖模式无溢出 |
| 断点 `920 × 800` | `dark` | 5 | **0** | **0** | **0 / 0 / 0** | 侧栏响应式折叠过渡无溢出 |
| 断点 `720 × 800` | `light` | 5 | **0** | **0** | **0 / 0 / 0** | 窄屏卡片与表格安全折行/内部滚动，页面级零横向溢出 |
| **合计** | **双主题** | **55** | **0** | **0** | **0 / 0 / 0** | **55 / 55 PASS** |

> **截图归档与性能基线说明**：本轮实测已生成并在会话内人工目视复核桌面浅色（含分享管理弹窗与剪贴板降级、右侧依据抽屉、五栏语义资产与模型契约）及手机深色（`390×844` 长中文项目名截断与首页空态）脱敏截图，遵照仓库惯例（同 [133-cluster-acceptance.md](133-cluster-acceptance.md)）未将大体积 PNG 二进制写入 Git 仓库；性能 P50/P95、全量/增量耗时与峰值内存基准本轮未在 `e903cde` 上重复采集，最终签收前若需更新性能基线应按 `e903cde` 单独复跑（L11/L15 历史基线参见 [133-cluster-acceptance.md](133-cluster-acceptance.md) 第 3 节，不代替本候选实测）。

---

## 5. 零残留临时资源清理审计

对照 [RUNBOOK.md](../RUNBOOK.md) 第 4 节步骤 C，验收结束后已执行全量清理并复核：

1. **临时 K8s 工作负载与配置**：`pod/sem142-l17-api`、`secret/sem142-l17-db`、`job/semantica-migrate-s142-e903cde`、`job/semantica-check-s142-e903cde`、`cm/semantica-migrate-s142-e903cde` 均已删除；命名空间 `semantica-agent-test` 检索 `s142` 残留返回 **`0`（`ZERO_S142_K8S_RESIDUE`）**。
2. **临时隔离数据库**：`semantica-postgres` 中 `DROP DATABASE IF EXISTS sem142_l17 WITH (FORCE)` 已执行，`SELECT count(*) FROM pg_database WHERE datname='sem142_l17'` 返回 **`0`**；主库 `semantica` 及既有测试项目完好未污染。
3. **受限会话命名空间**：`semantica-agent-test-sessions` 核查为 **`No resources found`**（0 残留 Pod / Job / PVC）。
4. **远端构建与部署目录**：`/tmp/semantica-remote-build/s142-e903cde`、`/tmp/semantica-remote-deploy/s142-e903cde` 及临时端口转发日志/PID 已全部清理。
5. **旧系统红线与线上健康**：旧系统命名空间 `semantica-dataagent*` 全程未触碰；线上 `semantica-api`（`3/3 Running`）与 `semantica-worker`（`1/1 Running`）稳定运行候选 `0.1.0+e903cde`（`bundle_hash: 22a669c88e0a`、`0060_chat_session_pin`）。
