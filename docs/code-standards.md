# 本项目代码规范

通用规则见 `~/.claude/dev-standards/rules.md`。本文件只写本项目特有的规则，以及从 LESSONS.md 升级来的规则；与通用规则冲突时，以本文件为准。review 时逐条检查。

## 命令

| 用途 | 命令 |
| --- | --- |
| [查看改动关联用例](../scripts/README.md) | `python3 scripts/test_changes.py --plan`，去掉 `--plan` 执行 |
| 运行单个测试文件（后端） | `cd backend && uv run pytest <file> -x` |
| 运行单个测试文件（前端） | `cd web && pnpm vitest run <file>` |
| 格式化与 lint（后端） | `cd backend && uv run ruff check . && uv run ruff format .` |
| 类型检查（前端） | `cd web && pnpm typecheck` |
| 前端全量编译（含跨文件类型检查） | `cd web && pnpm build` |
| 全量套件（只在发布级验收时跑） | `cd backend && uv run pytest && cd ../web && pnpm vitest run` |

前端票验收包含 `pnpm build`。`pnpm typecheck` 使用 `tsc -b` 检查应用和 Node 两个引用项目，两者的配置均启用 `noEmit`。根配置只列项目引用，单独运行 `tsc --noEmit` 会漏检。改动检查命令或项目配置时，运行 `pnpm check:typecheck` 验证两类错误均会被拦截。另用 `pnpm check:contract` 比对 OpenAPI 和生成类型。

## 平台与环境矩阵

- **后端**：Python 3.12+，包管理用 `uv`，依赖声明在 `backend/pyproject.toml`
- **前端**：Node 20+，包管理用 `pnpm`，构建工具 Vite，框架 React + TypeScript + Tailwind CSS
- **数据库**：PostgreSQL（pgvector、pg_trgm、Alembic）。SQLite 仅供开发和逻辑测试，检索隔离和发布以真实 PostgreSQL 验证。
- **队列与异步**：Celery 调度与执行，Redis 作为消息代理，PostgreSQL 持久化任务状态
- **模型网关**：LiteLLM；可观测：Langfuse v3
- **容器**：本地开发直接启动进程，无需安装 Docker。所有 Docker 操作通过 SSH 在获授权的远程构建节点执行。Kubernetes 部署流程见 [S14](specs/14-release.md)。

## 守护测试

- **AGENTS.md 大小守护**：`AGENTS.md` 不得超过 16,000 字节。每张票的测试清单必须带上此项。
- 守护测试文件：`tests/test_agents_size.py`（参照 Semantica_DataAgent 同名文件实现）

## Red check 复验做法

遵循通用做法（`~/.claude/dev-standards/rules.md` §5.3）。在工单 worktree 外的临时目录建副本、反向打回退补丁、只跑点名测试，完成后删除副本，工单 worktree 不动。

后端包以可编辑模式安装时，Red check 副本需重新 `uv pip install -e .` 或设置 `PYTHONPATH=src`，避免导入路径指向原 worktree。

## 真实使用

- **PostgreSQL**　只用隔离测试实例和授权角色。SQLite 仅验证业务逻辑，禁止据此宣布 RLS、向量、并发或性能通过。

- **LiteLLM / DTB**：涉及真实模型调用或数仓取数的 e2e 测试，使用测试账号凭据，不使用生产 `Platform SK` 或个人 DTB Dev Key。
- **禁止碰的生产资源**：生产 Neo4j 数据库（`sda_<project_id>`，非 `test_` 前缀）、生产 Milvus 集合、生产 DTB 数据仓库。
- **凭据**：测试所需的密钥从环境变量或 `.env.test` 读取，不硬编码。上传任何文档进知识库前，先正则扫描凭据并脱敏（参照 DataAgent LESSONS.md 相关条目）。

## 已拍板的决定

见 [ADR 0001](adr/0001-modular-monolith.md) 和 [ADR 0002](adr/0002-pg-hybrid-retrieval.md)。

- **MCP 工具集**：10 个标准 MCP 工具的接口契约见 `init/Semantica Api And Mcp Contracts.md`，接口变更须由维护者批准。
- **双轨凭据隔离**：个人问数凭据（LiteLLM SK、DTB Dev Key）与平台管理员凭据（Platform SK）严格分离，任何代码改动不得混用这两轨凭据。
- **C 区唯一可写**：A 区和 B 区只读，C 区（`c_zone/`）通过人工审校批准入库的 Git Commit 写入，程序代码不得直接写 A/B 区。
- **项目隔离**　PostgreSQL 检索强制 RLS 及写入策略。运行角色非所有者，不得绕过 RLS。项目作用域在事务内授权，当前权限与固定发布同时校验。真实 PG 复验错项目、漏过滤、连接复用及撤权。MCP 路径强绑定。
- **已应用的历史迁移文件不可改**：`migrations/versions/` 目录只允许新增文件，不得修改任何既有 revision 文件（含其中的种子数据）。需要补种子用新迁移幂等合并。

## 存量失败基线

| 测试 | 失败摘要 | issue |
| --- | --- | --- |
| `test_migration_delivery.py::test_delivery[conversation]` | 旧通道准备 `ontology/air.yaml` 被原生路径校验拒绝（基线 `174a7ef`） | [#131](https://github.com/Jrebel-i/Semantica_Agent/issues/131) |
| `test_migration_delivery.py::test_delivery[coldstart]` | 同上 | [#131](https://github.com/Jrebel-i/Semantica_Agent/issues/131) |
| `test_migration_delivery.py::test_delivery[correction]` | 同上 | [#131](https://github.com/Jrebel-i/Semantica_Agent/issues/131) |
| `test_migration_delivery.py::test_delivery[gaps]` | 同上 | [#131](https://github.com/Jrebel-i/Semantica_Agent/issues/131) |
| `test_migration_delivery.py::test_delivery[b_zone_alignment]` | 同上 | [#131](https://github.com/Jrebel-i/Semantica_Agent/issues/131) |
| `test_build_incremental.py::test_import_fences_before_dispatch_strict_blocks_then_isolated_release` | 旧夹具 `ontology/air.yaml` 被原生路径校验拒绝（以下 12 项均复现于 `7dd3e8f`，见 [#126 验证记录](../deploy/verification/126-withdrawal-disable-propagation.md)） | [#132](https://github.com/Jrebel-i/Semantica_Agent/issues/132) |
| `test_mcp_metadata.py::test_dimension_binding_is_dataset_specific_and_sa_revocation_invalidates_it` | 旧夹具路径被拒绝 | [#127](https://github.com/Jrebel-i/Semantica_Agent/issues/127) |
| `test_query_mapping.py::test_derived_metric_needs_exact_dependencies_and_null_semantics` | 旧夹具路径被拒绝 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) |
| `test_query_execution.py::test_after_confirmation_changes_stop_before_gateway[field]` | 旧夹具路径被拒绝 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) |
| `test_query_execution.py::test_after_confirmation_changes_stop_before_gateway[disabled]` | 同上 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) |
| `test_query_execution.py::test_after_confirmation_changes_stop_before_gateway[mapping]` | 同上 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) |
| `test_query_execution.py::test_after_confirmation_changes_stop_before_gateway[permission]` | 同上 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) |
| `test_query_execution.py::test_after_confirmation_changes_stop_before_gateway[release]` | 同上 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) |
| `test_query_execution.py::test_after_confirmation_changes_stop_before_gateway[expire]` | 同上 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) |
| `test_query_execution.py::test_after_confirmation_changes_stop_before_gateway[edit]` | 同上 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) |
| `test_query_execution.py::test_after_confirmation_changes_stop_before_gateway[audit]` | 同上 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) |
| `test_regeneration.py::test_scope_and_provenance_are_rechecked_before_revealing_a_preview` | 再生成夹具 `proposal_id` 为空，拼接路径触发 `TypeError` | [#131](https://github.com/Jrebel-i/Semantica_Agent/issues/131) |

## 从 LESSONS 升级的规则

（暂无。首条升级后在此填入，格式：**规则**（spec id）→ 对应章节。）

## 语言与框架规则

### 后端（Python / FastAPI）

- 所有对外接口统一返回 `{"code": "OK", "message": "...", "request_id": "...", "data": {...}}` 信封，分页列表在 `data` 内包含 `items / page / page_size / total / total_pages`。
- SQL 操作通过 ORM 或参数化查询，禁止字符串拼接。
- 加密存储的凭据（LiteLLM SK、DTB Dev Key）使用 AES-GCM，落库后只返回脱敏前缀，前端永不收到明文。
- 对外签发的签名链接使用派生子密钥，不直接用存储加密密钥；链接中的主机必须是用户浏览器能访问的地址（非集群内部地址）。
- 跨存储或多步写入（如写候选并切换生效指针）必须能在任意步崩溃后恢复，不留悬空状态。
- 同一项目的构建任务使用互斥锁（`BUILD_QUEUE_LOCKED`），防止并发构建污染索引。

### 前端（React / TypeScript）

- 新增的路径解析、引用解析等纯函数须有独立的表驱动正反例单测。
- `vi.stubGlobal` 使用后必须在 `afterEach` 中 `vi.unstubAllGlobals()` 还原，防止跨文件污染。
- 切换项目作用域时，用「代」（generation counter）丢弃迟到响应，避免用旧项目的数据向新项目发请求。

### MCP 服务

- 所有 MCP 工具的 `inputSchema` 和 `outputSchema` 变更须同步更新 `init/Semantica Api And Mcp Contracts.md` 或正式迁入的契约文档，并由维护者批准。
- `validate_sql` 三重护栏（sqlglot 只读语法、三段表/字段存在、分区裁剪）不得简化或绕过。

## 发布

- 版本号遵循 SemVer。
- 发布前在生产库一致性副本上演练 Alembic 迁移，确认无误后再 apply。
- 部署后检查前端 bundle hash，确认实际加载的是本次构建产物。
- 单向门改动（不可逆迁移、删除数据）须维护者批准后才发布。
