# #131 · S17.12 治理入口复用跨篇审校

验证基线为 `s17/ossie-native-models` 的 `9e74d4b`，结果来自该基线上的未提交工作区。测试使用临时 HOME、本地 SQLite、隔离文件目录、临时 C 区 Git 仓库和测试网关。任务书指定只做定向验证。

## 双审返工 · B1–B4、N1–N3

### 修复和反例

- B1 将引用的 A 区原文按项目、文档、版本和摘要在行锁前读入事务内缓存。锁内核对快照、事件与版本，缓存未命中拒绝使用。读写共享项目、提案、执行、任务的锁顺序。原实现的读锁探针在 `read_snapshot` 处捕获 `['distillation_synthesis_runs']`。修复后执行、执行证据、任务详情、提案预览、审校台账和采纳均通过探针。
- B1 本机无常驻 PostgreSQL。使用已有 PostgreSQL 18.7、pgvector 和仓库 `test_postgres_projects.py` 隔离夹具，创建临时 Unix socket 数据库，运行身份为 `semantica_runtime`。并发用例用事件让取消请求持有项目锁，证据 GET 从项目共享锁开始等待，再依次锁提案和执行。取消和读取均成功，读取版本为 2。该用例替换发布与来源校验以单独验证真实锁等待，来源与存储时序另由本地 HTTP 测试覆盖。夹具已停止临时服务。
- B2 原实现保存人工说明后预览为 `None`，同文件冲突仍是 `merged`。修复后从已核验陈述重建预览，保留人工说明、拒绝旧预览，采用新修订后批准成功。驳回再重开也可恢复。人工同文件差异保留并阻断，核对后重新分析复用父执行中输入与配置一致、校验和有效的成功批次，实测新增模型请求为 0。变更发布或提示词重新取证，不复用过期结果。
- B3 未改写的纠错、缺口和演化稿原来有 4 个概念却只有 3 个名称。现按名称定位、逐字定义与类型核实，保留草稿本体和稳定标识，补规则和专题引用。四种反馈入口均检查规则引用，独立 Mapping 继续引用原草稿概念。改为相反的出票条件后保留原稿、阻止采纳。
- B4 原先 R2 发布后重分析返回 `REGENERATION_STALE`。现在先查原始关联和当前权限，再冻结最新发布。旧执行、预览和审批仍被拒绝，R2 子执行核对三处来源并显式采纳。解除原反馈关联后也不能通过重分析获取数据。
- N1、N3 变更前 `pnpm vitest run src/components/{MigrationReview,ReviewBatch}.test.tsx -t '按阻断原因|跨篇归并沿用'` 得到 8 failed。五入口预览继承原稿冲突、待核实项，显式列表优先。人工稿差异、业务分歧、预算未完分别给出操作，按执行 ID 直接打开原执行详情。相关用例已通过。
- N2 六个通道均以「有效订单」检索，按命中 `ref` 核对业务规则、标题、原文内容和新发布。用发布 `evidence_manifest` 验证提案、修订及证据摘要，用受限审校记录校验同一规则的文档、版本及起止行。原文位置未向公开目录扩展。首次测试错误地使用 `source` 作为标识并从目录 `items` 查规则，已按实际返回的 `ref`、规则检索命中与证据清单修正。

### 返工定向命令

后端在 `backend/` 使用临时 HOME、`UV_OFFLINE=1` 和已锁定依赖。首轮并行复验遇到 `/tmp` 空间耗尽，SQLite 报 `database or disk is full`。以下有效复验改用独立的 `/var/tmp` 目录作为 `TMPDIR`。PG 组通过 `SEMANTICA_TEST_PG_BIN` 及 `LD_LIBRARY_PATH` 指向本地隔离工具及依赖，无外部 DSN。

- `uv run pytest -q tests/test_synthesis_pg.py tests/test_synthesis_worker.py tests/test_synthesis_router.py tests/test_synthesis_control.py tests/test_synthesis_checkpoints.py tests/test_synthesis_tasks.py --tb=short --show-capture=no` 通过 43 项，含真实 PostgreSQL 并发读写与租约恢复。
- `uv run pytest -q tests/test_cross_doc_migration.py tests/test_synthesis_draft.py tests/test_synthesis_preview.py tests/test_regeneration.py tests/test_native_knowledge_topics.py::test_relocation --tb=short --show-capture=no` 通过 62 项。
- `uv run pytest -q tests/test_governance_rework.py tests/test_reuse_cross_doc_review.py tests/test_migration_delivery.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py --tb=short --show-capture=no` 最终通过 26 项，含新增返工回归 11 项、六通道交付、OpenAPI 快照和 AGENTS 守护。`AGENTS.md` 为 5,599 字节。早期 Red 命令 `uv run pytest -q tests/test_governance_rework.py 'tests/test_migration_delivery.py::test_delivery[migration]' --tb=short --show-capture=no` 得到 8 failed、1 passed，其中 7 项是 B1–B4 行为断言，1 项是 N2 测试字段误用。
- `uv run pytest -q tests/test_governance_rework.py::test_reopen_replans_without_billing_after_rejection tests/test_migration_delivery.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync tests/test_feedback.py tests/test_conversation_sources.py --tb=short --show-capture=no` 通过 18 项。与交付组重复的 8 项不另计。
- 四组后端去重后共 141 项通过。另在隔离副本使用 `PYTHONPATH=src` 和独立空 `PYTHONPYCACHEPREFIX`，禁用父批次复用并移除定义正文相等检查，执行 `python -m pytest -q tests/test_governance_rework.py -k 'conflicting_edit or preserves_mapping' --tb=short --show-capture=no` 得到 2 failed、9 deselected。前者捕获额外模型调用，后者捕获错误状态 `merged`，期望 `blocked`。正常实现两项通过，临时副本和缓存已清理。
- `cd web && pnpm vitest run --maxWorkers=4 --minWorkers=1 src/components/{ReviewBatch,MigrationReview,KnowledgeMigration,DistillationReviewFlow,DistillationMultifileFreezeFlow}.test.tsx` 通过 5 个文件的 57 项。
- `pnpm check:contract`、`pnpm typecheck`、`pnpm build` 通过。Vite 提示主包超过 500 kB。返工无 REST 或 MCP Schema 变化，无迁移改动。
- `uv run ruff check .`、`uv run ruff format --check .` 和根目录 `git diff --check` 通过，格式检查覆盖 488 个文件。未运行全量套件、Docker、集群负载或真实网关计费验证。
- 二轮复审补充 5 处边界修复并定向复验：手工编辑对非 `manual` 提案统一在锁前预载证据，消除与 worker 完成竞态下的锁内存储读取；排队重分析期间编辑人工稿仍保留并无模型重建父预览；`statement_identity.asset_identity` 补充概念定义/类型核对，批准前 `check_routes` 复核规则所引概念语义，同时支持更新现有本体文件的新增概念对账；`conversations._events`/`still_valid` 与 `check_origin` 分离历史来源归属与当前发布校验，验证 `conversation`/`coldstart` 在 R1→R2 重分析、采纳、批准和提交全链路通过；`regeneration_worker` 失败落库前在作业锁下复核租约。`tests/test_governance_rework.py` 17 项（含新增 6 项边界回归）全通过，`tests/test_regeneration.py` 与 `tests/test_conversation_sources.py` 均通过。

## 初次交付 · 设计与适用边界

五个入口保留各自的反馈、授权扫描和原稿。审校人在原提案选择「跨篇归并」和目标，沿用 S16 任务、双阶段取证、检查点与预算。发起、模型调用、续扫、证据读取、预览及审批复核当前身份和冻结来源。反馈取初始修订对应的记录，对齐取扫描记录，人工编辑的出处不能代替原记录。A/B 只读，后台模型使用平台凭据。

`NativePlan` 在冻结基准上规划，独立文件并入预览，同文件不同内容阻断并保留原稿。主动迁移与治理稿共用逐条去向、规则身份、专题段落和原文证据检查。采纳后仍需处理原稿的冲突和待核实项。审批、提交、发布分别核对。`SynthesisEvidencePage.runs` 承载本页关联执行的覆盖、预算与进度，发布回读按提案和修订过滤可见清单。现有表和 JSON 足够承载，无新增迁移。未增加旧格式兼容或修改 MCP 工具。

| 范围 | 本地正例 | 负例和边界 |
| --- | --- | --- |
| S17-A1 · L16-01、02、06、07 | 六通道分别从 HTTP 发起、后台分析、审校、批准、临时 Git 提交到构建检索。两处来源逐项核对，三个原生文件合为一次提交。原始对齐稿可保留 Mapping 并新增独立专题。主动迁移覆盖三篇合一、复用、待归属、待绑定和单独跳过。 | 未采纳时单项和批量批准均阻断。未解决冲突、规则范围被改写返回 409，引用不存在的语义模型返回 422。同文件过期修订返回 409，驳回及审批前在线发布不变。退款计入与排除各保留文档锚点，缺少否定不能以摘要通过。 |
| S17-A2 · L16-07、16 | 组件从六种来源按修订读取去向、跳过理由、预算、技术阻断和续扫位置，核对双方出处与已发布对照。当前发布只展示命中提案和获批修订的清单行。 | 组件覆盖切项目迟到响应、冲突保留输入、键盘返回和多文件切换。专题增加前言后原段落移至第 5 行，改写、拆分或重复后须重新绑定，批准返回 409。真实浏览器视觉矩阵未运行。 |
| S17-A3 · L16-06、16、17 | 从会话纠错、授权对话提取、MCP 缺口、脱敏 SQL 和对齐扫描进入提案。相同请求复用任务，13 处来源经过两次续扫累计完成 6、12、13 批，模型请求累计 12、24、26 次。复用成功检查点，未确认回执须显式核对。新发布检索 `metric:air__gmv` 命中新定义，发布清单核对提案及修订。同提交换证和构建期间的新审批分别验证。 | 同提案换幂等键重复发起返回 409。反馈关联失效后预览、执行详情、证据页、任务详情和采纳均返回 409。伪造来源标签不产生合法关联。预算中断后保留原稿，构建崩溃和重放保留发布隔离。未向真实模型或数仓提交请求。 |
| S17-A4 | Not run | 缺少获授权的隔离 K8s、非所有者 PostgreSQL、真实测试模型及只读数仓环境。未验证 RLS、pgvector、真实并发和计费、分布式队列、24 场景、规模与全站恢复。 |

## Red 和 Break

- 基线执行 `cd backend && uv run pytest -q tests/test_migration_delivery.py tests/test_regeneration.py --tb=short` 得到 5 failed、1 passed、7 errors。五个旧通道在准备旧文件时失败，重生成七个节点共享缺失 `proposal_id` 的夹具。这些初始化错误只用于定位。
- 保留原生夹具及测试，仓库外副本以 `PYTHONPATH=src` 指向副本，使用独立空 `PYTHONPYCACHEPREFIX`。以 `git diff 9e74d4b -- backend/src/semantica_agent/modules/distillation/{semantic_pipeline,evidence_ledger}.py` 生成回退补丁，在副本 `git apply -R`。执行 `python -m pytest -q 'tests/test_migration_delivery.py::test_delivery[gaps]' --tb=short --show-capture=no` 得到 1 failed，断言输出 `Extra items in the right set: 'ontology/air.ontology.yaml'`。旧路径只刷新证据，遗漏原生规划生成的本体。副本恢复补丁、更换空缓存后同节点 1 passed，12.63 秒。Red 和 Break 副本及其缓存已删除。
- 前端在接入前运行 `cd web && pnpm vitest run src/components/ReviewBatch.test.tsx -t '续扫进度'`，6 failed。五个治理来源找不到「核对迁移去向与出处」，迁移稿找不到 `已用 6 批`。恢复后六项通过。发布回读用例首次失败源于测试桩把知识 API 也按蒸馏前缀截断，已改为匹配完整路径并复测。
- 另一隔离副本对三个独立保证注入变异，执行 `python -m pytest -q tests/test_reuse_cross_doc_review.py --tb=short --show-capture=no`，当时三个节点均失败。跳过 `checked_preview` 的来源检查，失效预览 `200 == 409`。只对主动迁移调用 `check_routes`，改写规则后批准 `200 == 409`。把 `Journal` 每轮额度从六批改为七批，第一轮 `7 == 6`。候选实现三项通过。

## 定向验证

以下命令分别在 `backend/`、`web/` 和根目录运行。后端使用锁定依赖离线运行，仅出现 Starlette 测试客户端弃用提示。

- `uv run pytest -q tests/test_migration_delivery.py tests/test_reuse_cross_doc_review.py tests/test_synthesis_tasks.py tests/test_synthesis_checkpoints.py tests/test_cross_doc_migration.py --tb=short --show-capture=no` 通过 62 项，315.17 秒。该次收集时复用文件含来源、跨文件校验、连续续扫三个节点。随后新增未编辑对齐稿三个参数节点并单独验证。四组后端定向检查共 119 项，未重复计入 Red 恢复和开发中的复跑。
- `uv run pytest -q tests/test_feedback.py tests/test_regeneration.py tests/test_conversation_sources.py tests/test_alignment.py tests/test_sql_history.py tests/test_investigation.py tests/test_system_events.py::test_openapi_contract_snapshot_is_in_sync ../tests/test_agents_size.py --tb=short --show-capture=no` 通过 50 项。`AGENTS.md` 实测 5,599 字节，上限 16,000。
- `uv run pytest -q tests/test_reuse_cross_doc_review.py -k unedited --tb=short --show-capture=no` 通过 3 项，另外三个节点已在交付组运行。
- `uv run pytest -q tests/test_native_knowledge_topics.py::test_relocation tests/test_evidence_only_release.py::test_workbench_refresh_during_build tests/test_evidence_only_release.py::test_race_crash_and_replay tests/test_evidence_only_release.py::test_metric --tb=short --show-capture=no` 通过 4 项。
- `uv run ruff check .` 通过。`uv run ruff format --check .` 通过，486 个文件格式一致。
- `uv run semantica-openapi` 与 `pnpm types:gen` 更新快照和消费端类型。`pnpm check:contract`、`pnpm typecheck`、`pnpm build` 通过。Vite 提示主包超过 500 kB。
- `pnpm vitest run --maxWorkers=4 --minWorkers=1 src/components/{ReviewBatch,FeedbackPanel,FeedbackScan,MigrationReview,KnowledgeMigration,DistillationReviewFlow,EvidenceRelease,DistillationMultifileFreezeFlow}.test.tsx` 通过 8 个文件的 77 项。
- `git diff --check` 通过。

## 变更文件清单

| 目录 | 文件 |
| --- | --- |
| `backend/src/semantica_agent/modules/distillation/` | `alignment_candidates.py`、`evidence_ledger.py`、`investigation.py`、`native_plan.py`、`regeneration_sources.py`、`semantic_batches.py`、`semantic_pipeline.py`、`synthesis_control.py`、`synthesis_draft.py`、`synthesis_preview.py`、`synthesis_records.py`、`synthesis_router.py`、`synthesis_task_router.py`、`synthesis_tasks.py` |
| `backend/src/semantica_agent/modules/distillation/`（返工新增范围） | `feedback.py`、`regeneration.py`、`regeneration_worker.py`、`router.py`、`synthesis_candidate.py`、`synthesis_locks.py`、`synthesis_worker.py`、`topic_evidence.py`、`usecases.py` |
| `backend/src/semantica_agent/modules/documents/` | `snapshots.py` |
| `backend/src/semantica_agent/modules/semantics/` | `ledger.py` |
| `backend/tests/` | `native_governance_helpers.py`、`test_alignment.py`、`test_feedback.py`、`test_investigation.py`、`test_migration_delivery.py`、`test_governance_rework.py`、`test_synthesis_pg.py`、`test_reuse_cross_doc_review.py`、`test_sql_history.py`、`test_synthesis_tasks.py` |
| `web/src/components/` | `DistillationReviewPanel.tsx`、`EvidenceRelease.tsx`、`MigrationProgress.tsx`、`MigrationReview.tsx`、`MigrationReview.test.tsx`、`MigrationRun.tsx`、`ReviewBatch.test.tsx`、`ReviewRegenerate.tsx`、`useMigration.ts` |
| `web/` | `contract/openapi.json`、`src/api/schema.generated.ts` |
| `docs/` | `code-standards.md`、`specs/contracts.md` |
| `deploy/verification/` | `131-reuse-cross-doc-review.md` |

## 存量和未运行项

本票五个交付失败节点与重生成来源校验节点均已通过，移除基线表内六条记录。#132 的增量构建旧夹具保留，未执行。按任务书未跑前后端全量套件、Docker 和集群验证。纯本地结果不证明真实网关费用、向量复用次数或生产发布表现。未修改历史迁移，未对工作仓库提交或推送。
