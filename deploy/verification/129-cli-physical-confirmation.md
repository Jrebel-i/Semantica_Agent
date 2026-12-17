# #129 · S17.10 在工作台分别确认 CLI 物理核查目的与实际执行

验证对象为 `s17/ossie-native-models` 上基于 `43148f4` 的未提交工作区。复用 `query_plans` 的 MCP 会话槽位、JSON 与乐观版本，不新增或改写迁移。待澄清阶段只有 `cli_request`，`validation` 为空，不能确认或入队。先读[查询契约](../../docs/specs/contracts.md#s179-查询目的与本人确认)和[本人操作步骤](../../docs/project-mcp.md#cli-独立物理核查的两次确认)。

## S17-A1 · 从发布到实际查询

[定向测试](../../backend/tests/test_cli_physical_confirmation.py)复用原生模型、B 区快照、审批接口、临时 Git 和构建任务。通过项目 MCP、Web 登录与实际执行任务检查返回值。计数位置为 Worker 调用的测试网关 `submit_personal_query`，不计 B 区元数据同步。下面是脱敏输入和结果，未记录会话令牌、个人密钥和真实查询数据。

| 验收 | 操作及结果 | 个人查询提交次数 |
| --- | --- | ---: |
| L16-18 | 已知 GMV、禁用 GMV、待绑定利润率，改搜表名、改写支付求和、伪造 `physical_check` 或尝试重放原请求均无物理入口。`AS GMV`、写 SQL 和不存在的列也无法生成请求 | 0 |
| L16-18 | 禁用 GMV 后另起核查，用 Presto 计算 `SUM(paid_cny)` 并限定 `order_no IS NOT NULL`。第一步和第二步均显示 `order_no`、`paid_cny`，旧会话无法消费新计划 | 0 |
| L16-19 | 同名歧义先澄清，改搜物理表不能改选。回归用例验证选定业务指标后缺少必选过滤仍拒绝 | 0 |
| L16-20 | 搜表后以 Doris 校验 `SELECT SUM(paid_cny) FROM hive.air_dw.eligible_orders`，返回 `unknown` 及 `physical_request_id`，无 `plan_summary`，计划列表为空。原请求可重读，目的声明后仅有一个未确认计划，直接执行被拒绝 | 0 |
| L16-20 | 本人按实际版本和摘要确认后，原会话对相同 SQL 重试。回执为 `physical_check`，无业务目标，带「仅核对物理数据，未核验业务口径」。执行号相同，数据库中仅一条执行记录 | 1 |

## S17-A2 · 工作台及契约

`QueryCard.test.tsx` 经应用入口操作「确认 CLI 取数」，覆盖无计划时独立列表、键盘声明、两阶段 Esc 关闭重开、版本及表列核对、显式执行授权、取消、过期和冲突。拒绝错误项目、空范围、改动 SQL 和相同 SQL 下的其他请求回执。关闭弹窗或切换项目时由请求代次和组件卸载终止旧响应。测试运行在组件环境，未作真实浏览器视觉验收。

`uv run semantica-openapi` 与 `pnpm types:gen` 已重生成快照和 TS 类型。解析基线与工作区 `backend/src/semantica_agent/modules/mcp/tools.json`，逐项去掉顶层 `description` 后深比较，十项工具完全相同。仅 `validate_sql` 和 `execute_query` 的说明更新。

## S17-A3 · 会话和失效

- 请求标识绑定本人、项目、SA、MCP 会话、检索轮次、授权版本、固定发布及回滚标记、随机值、SQL、方言、表列、依赖摘要和到期时间。声明再绑定本人 Web 登录。第一步重跑 S09，写入前在锁内重验身份、权限、SA、请求及物理依据。第二步及原会话提交沿用 S09 的版本、个人凭据与提交前检查。
- 两条相同 SQL 在同一 SA 的两个会话中产生不同请求。并发声明与取消只允许一方成功，另一方得到 409。跨用户、跨项目、跨 SA、跨会话、伪造请求和摘要、撤销或过期 SA、缩小范围、撤权、登录撤销、计划或请求过期、变更 SQL 或方言、切发布、回滚、篡改范围、撤回映射和重验途中撤销 SA 均未提交个人查询。
- 初轮发布测试只编译候选快照，当前发布未变，原确认仍返回 200。补上实际构建并断言发布 ID 已切换后复验通过。旧前端夹具误将独立列表请求路由到消息查询，修正夹具后复验通过。

### Red 与 Break

在仓库外复制后端源码和测试，使用仓库锁定依赖、临时 HOME 和 TMPDIR、`PYTHONPATH=src`、每轮空的 `PYTHONPYCACHEPREFIX`。初次副本运行遇到临时盘空间不足和原生本体夹具缺失，迁至有空间的文件系统并接入只读测试输入后重跑。环境失败不作为 Red 证据。

| 验证 | 故障注入 | 失败断言 |
| --- | --- | --- |
| Red | 对副本反向应用 `git diff 43148f4 -- backend/src/semantica_agent/modules/query/plans.py`，保留测试与路由 | `test_owner_resumes_both_steps_and_replays_one_execution` 得到 `valid=True` 但 `assert 'physical_request_id' in checked` 失败 |
| Break 1 | 在声明返回前错误地写入凭据摘要和执行批准 | 同一用例 `assert not plan['confirmed']` 得到 `not True` |
| Break 2 | 从物理请求判定移除 `business_context` | `test_business_context_and_client_flags_never_offer_physical_fallback` 在改搜表后发现非空待澄清列表 |

未破坏副本运行 `python -m pytest -q --tb=short tests/test_cli_physical_confirmation.py -k 'release or owner_resumes or business_context'`，3 项通过。以上临时副本及缓存已清理。

## 定向命令

后端共 47 项定向测试通过，前端 88 项通过。后端唯一警告为 Starlette TestClient 的 httpx 弃用提示。后端在 `backend/` 运行，前端在 `web/` 运行。使用临时 HOME，后端依赖离线复用。已知失败基线见 `docs/code-standards.md`，本次选测不含基线中的迁移和构建失败项。

- `uv run pytest -q --tb=short tests/test_cli_physical_confirmation.py tests/test_cli_execution.py tests/test_cli_clarifications.py tests/test_query_business_target.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py` 通过 46 项，用时 292.70 秒。
- `uv run pytest -q --tb=short tests/test_cli_physical_confirmation.py::test_new_session_after_disabled_metric_needs_fresh_scope_and_two_steps` 在上述命令启动后追加，1 项通过。
- `uv run ruff check .` 通过。
- `uv run ruff format --check .` 通过，484 个文件符合格式。
- `pnpm vitest run src/components/QueryCard.test.tsx` 通过 88 项。
- `pnpm check:contract` 通过。
- `pnpm typecheck` 通过。
- `pnpm build` 通过，Vite 提示主 JS 压缩前约 1,054 kB，超过 500 kB 分块提示阈值。
- 根目录 `git diff --check` 通过。`AGENTS.md` 实测 5,599 字节，上限 16,000 字节。

## S17-A4 · Not run

- 未运行全量测试、Docker、集群部署、全站恢复、迁移或规模验收。任务书仅允许指定定向测试。
- 未接入隔离 K8s、真实 PostgreSQL 非所有者角色、外部 CLI、真实测试模型及只读 DTB。SQLite、TestClient、组件和测试网关的结果不证明生产 RLS、跨进程锁或真实数仓行为。
- 未做浅深色、窄屏及切项目迟到响应的真实浏览器验收。
