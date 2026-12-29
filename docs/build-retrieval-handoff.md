# B/C 区构建、定时交付与 MCP 问数 · 设计和实施交接

2026-12-29　适用于数仓项目的后端、桌面工作台、本地 Agent 和联调验收。文中命令从 Semantica_Agent 仓库根目录执行。

> **给接手 Agent 的任务**　先核对分支，再复用已有实现，按第 7 节逐项验收并修复差异。重点证明重复全量不会反复发布，构建期间能继续问数，真实缺列时仍能解释口径，失效 SQL 无法提交。交付时列出合入的提交、失败项、跳过项、未验证的外部依赖和复现证据。

## 1. 先确定起点

构建核心实现位于本地分支 `feat/build-retrieval-review` 的 `ab37dec`。提案集成分支 `feat/knowledge-proposal-v2` 在 `d4d0fee` 已包含 Wave 3A 工作台，**这条基线只需要核心提交**。分支名和提交号用于定位本次交接，执行时以实际检出状态为准。

```bash
git status --short --branch
git log -1 --oneline
git worktree list
git log -1 --oneline -- backend/src/semantica_agent/modules/builds/delivery_identity.py
git grep -n 'b_index_equivalent' -- backend/src web/src
```

| 检查结果 | 下一步 |
| --- | --- |
| 已有 `builds/delivery_identity.py`、`warehouse/build_history.py`、迁移 `0075_derive_build_status`、`BuildSources.tsx` 和 `test_pg_build_delivery.py` | 对照下文检查行为。摘取或压缩合并后提交号可能不同，先跑验收再补缺口 |
| 目标已集成提案工作台，尚无构建改动 | 在干净的集成分支执行 `git cherry-pick ab37dec`。缺少本地提交时，改用交接包里的 `git am -3 /实际路径/build-retrieval.patch`。两条路径任选其一 |
| 需要精确复现旧基线 `c8b27d1` | 仅在这条基线上依次使用 `61a2f09` 与 `ab37dec`。前一个提交只是临时前端契约适配，Wave 3A 已包含相应改动 |
| 主工作区有并行修改、仅有部分实现或迁移号已占用 | 在独立工作区按模块比对，保留已完成的提案工作。检查实际 Alembic head 和迁移内容，确保同一列只删除一次。不要用旧补丁覆盖工作树、手工合并生成类型或清空共享数据库 |

核心补丁附带的 `docs/build-retrieval.md` 供管理员查状态和排障。本篇负责实施顺序与验收。审批分流、七类来源和本人反馈回执见[提案交接](knowledge-proposal-handoff.md)和 [ADR 0006](adr/0006-knowledge-proposal-review.md)。

## 2. 版本如何配合

**一次问数固定一份已发布知识，涉及取数时按最新已交付的物理结构复核。** 数仓项目完成文档迁移且 A 区冻结后，在线证据只来自获准的 B 区和已发布的 C 区。纯知识项目没有 B 区，冻结后仅召回 C 区。

```mermaid
flowchart LR
    DTB["DTB 定时全量"] --> Gate{"完整性、授权、骤降检查"}
    Gate -->|失败| Keep["保留旧交付和发布，显示原因"]
    Gate -->|通过并核验只读交付| B["B_latest"]
    B --> Compare["对照 C_head 和 C_live"]
    Compare -->|存在差异| Review["演进工作台处理"]
    Review -->|批准并提交| C["C_head 与获批证据"]
    B --> Build["核对完整输入，复用或构建"]
    C --> Build
    Build -->|候选回读通过| Live["CurrentRelease"]
    Live -->|首搜固定| Read["MCP 检索与精读"]
    Read --> Check["核验本次涉及的物理表列"]
    B --> Check
    Check -->|有效| SQL["校验 SQL、本人确认、提交前复验"]
    Check -->|缺列| Explain["保留业务定义，提示差异"]
```

| 标识 | 谁推进 | 用途 |
| --- | --- | --- |
| `B_latest` | S05 只读交付核验成功 | 最新获准的物理表列、B-C 对齐、下一次构建输入。采集成功尚不能推进它 |
| `C_head` | S06 将获批修订原子提交到 Git | 下一版语义内容，另核对获批证据摘要。证据单独变化也可能需要发布 |
| `CurrentRelease` | S07 发布或回滚事务 | 新问数上下文的入口。清单固定 `release_id`、`b_version`、`c_commit` 和审批证据。其语义内容称为 `C_live` |
| 会话固定的发布 | Web 按轮次、本地 MCP 按首次成功检索绑定 | 后续检索、引用、表描述保持同版。切换版本使用新上下文。撤权、冻结和访问范围变化实时生效 |

### 例子 · 净销售额引用的退款列消失

假定线上版本 R1 的净销售额引用 `refund_amount`，B 区后续交付均通过授权和完整性核验。

| 时间 | 知识检索和 SQL | 管理员看到的内容 |
| --- | --- | --- |
| 首发 R1，批次 B01 | 会话甲首搜固定 R1，能读净销售额的定义、公式与出处 | 线上批次和最新交付均为 B01 |
| B02 重拉，全部有效输入一致 | 甲和新会话仍读 R1。构建没有新增嵌入请求。按 B01 确认的旧 SQL 计划需按实际 B02 重验和重新确认 | 最新交付 B02，线上 B01，展示「内容一致」及关联发布 R1 |
| B03 缺少退款列，候选尚未发布 | 仍可解释净销售额。对受影响的指标隐藏失效 SQL 提示，说明缺列和可用列，拒绝失效计划。未依赖该列的问题继续工作 | 分别展示待发布修复和线上影响。对齐事项保留缺失依据，不猜测替换字段 |
| B04 恢复原列 | 甲再次检索即可复核恢复，无需等待新发布。取数仍须新校验和本人确认 | 完整对齐扫描后关闭已消失的差异。若 C 已有修订，继续核对发布进度 |
| 新口径经提案发布 R2 | 甲继续读 R1，新会话乙读 R2。两者均按最新交付核对物理结构 | 可对照两版来源和召回结果。回滚只切换线上版本，保留交付、Git 和提案历史 |

若 B03 的缩减触发熔断，则整个 B03 留在采集记录，`B_latest` 仍为 B02。此时服务只能陈述最近一次已核验的交付，不能把失败采集推断为真实删列。

## 3. 交付、构建和提案的分工

### 3.1 B 区定时全量

1. 项目维护者配置授权白名单、项目级 Service Pull Key、Cron、IANA 时区与自动交付开关。调度按项目复核权限，手动与定时触发均保留批次、来源、执行身份及状态。查询提交结果未知时先查网关回执，避免重复提交。
2. 检查业务状态、分页、总数、唯一性、附件和只读清单。按同范围上次成功交付分别检查表数、总列数、单表列数。首次或重新授权后建立新基线。熔断时显示基准批次、前后值、阈值和恢复建议，禁止手动确认绕过。
3. 导入方独立写入快照目录，读端复核清单与表数据才推进 `B_latest`。随后登记构建事件和对齐工作。未交付批次不参与对齐、发布或 SQL 复核。
4. 对齐由代码比较 `B_latest` 与 `C_head`、`C_live` 的实际引用。检查表列、类型、粒度、分区和映射。按项目、目标、侧别与指纹追踪，复用同一修复进度。完整扫描才关闭已消失的差异。自动对齐开启后，调度器按权限和预算补排漏扫。

**业务判断归演进工作台。** 物理快照更新本身无需审批。需改 C 时按对齐来源提案，无可靠修复稿时也保留可找回的待办。其他六类来源和主动补充共用原审批流程。技术异常在拉取或构建任务中恢复。构建不调用 LLM 裁决业务口径，也不直接修改 C。

### 3.2 图和向量如何写入

按 [ADR 0002](adr/0002-pg-hybrid-retrieval.md) 使用 PostgreSQL、pgvector 和词法索引。按 [ADR 0005](adr/0005-pure-index-build-and-live-sql-schema.md) 区分索引完整性和业务治理。每次编译读取一份已核验的 B 快照，各步骤共享该次读取结果。发布前另行复验当前输入。

| 来源 | 入图与检索内容 | 边界 |
| --- | --- | --- |
| B 区 | 可查询表节点、表卡片、字段分块、可用的血缘摘要。按版本查 B2 加工边和 B3 加工依据 | 仅血缘表用于追溯。加工血缘不能推导业务 JOIN，也不能赋予取数资格 |
| C 区 | 已提交的本体、语义模型、Mapping、专题章节，保留依赖、反向引用、词典、定位和审批证据 | 显式废弃资产退出新索引。缺少粒度或 JOIN 证明、物理漂移不应让整条业务定义消失。仍要校验已声明的路径、关联键、分区与查询结构 |
| A 区冻结后 | 后台保留来源版本、引用和核验所需证据。关闭召回后跳过文档向量切块 | 新旧在线会话均不得借旧锚点、相似工单、Trace 或待审提案恢复 A 区召回 |

在 `semantica_search` 中，`knowledge_release_items` 保存版本成员、节点和依赖，`knowledge_search_cards` 保存卡片和词法信息，`knowledge_embeddings` 保存向量，`knowledge_dim_values` 保存维值。按项目执行强制行级安全策略和写检查，每次事务绑定授权范围。图节点数、分块数和实际嵌入请求数分别统计。

### 3.3 什么时候构建

| 条件 | 处理与可核验结果 |
| --- | --- |
| 没有发布基线 | 手动首发全量。空 A、空 C 且满足数仓冷启动条件时可走纯 B 的 R0。R0 只建立索引基线，历史 SQL 蒸馏仍走冷启动提案 |
| 已有基线，单个 B 自动事件，全部有效输入一致 | 校验表清单、附件、授权范围和代次、A/C、审批证据、治理策略、模型与编译配置。只归一化已确认的批次出处和过渡性删除候选。写 `equivalent_to` 回执指向原构建作业，保留原发布号和来源 |
| 真实变化或合并事件 | 编译完整候选，按内容、分词、模型版本、维度、预处理配置复用向量。仅对缺失分块请求嵌入。全部命中仍写完整版本成员、维值并回读核验。配置不兼容转全量 |
| 构建期间又交付 | 同内容重拉需在发布前复验，项目锁内再次核对最新批次与摘要。输入实质变化、权限失效或租约被接管时拒绝旧候选，重新处理最新输入 |
| 发布或执行失败 | 仅临时网络和可重试服务错误执行有上限的重试。向量数量、维度、数值、权限或清单异常保留错误码。失败不切换当前发布，不能把失败作业当成复用依据 |
| 人工回滚 | 先校验目标完整性与授权，再核对预期当前发布。暂停旧自动请求重放，相同交付不能覆盖回滚。新来源仍可触发构建 |

外部模型调用和候选写入在切换事务外完成。回读核验通过后，在同一项目锁下复核当前指针、输入、权限、审批和租约，原子登记发布、分区计数及任务结果。反馈、蒸馏和提案草稿仅在核验同项目、当前发布和等价交付回执后复用原上下文。物理审批和 SQL 复验始终使用实际批次。

## 4. 本地 Agent 如何通过 MCP 问数

入口为 `/mcp/{project_id}`。按[项目 MCP 接入说明](project-mcp.md)完成初始化、工具发现和会话保持。服务通过 `initialize.instructions` 和工具说明传递调用规则。本地 Agent 无需访问 Git、数据库或服务端快照目录。服务端每次复核主体、项目、权限和授权范围。

以“上月各航司净销售额是多少”为例，客户端的首次业务调用可以是以下请求。

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "method": "tools/call",
  "params": {
    "name": "search_knowledge",
    "arguments": {"query": "上月各航司净销售额是多少", "zones": ["C", "B"], "top_k": 8}
  }
}
```

| 步骤 | 服务端和 Agent 的约定 | 完成标志 |
| --- | --- | --- |
| 1. 找口径 | `search_knowledge` 限定项目、固定发布和可见范围，融合精确术语、全文、向量、C 依赖图与维值，去重后按配置重排。C 提供已审业务定义，B 补充物理发现 | 有指标与可追溯出处，或清楚区分空结果、歧义、权限不足、索引不可用。重排降级应可诊断 |
| 2. 读证据 | `read_knowledge_doc` 把命中项的 `source_path` 原样作为 `path`，带 `zone=C` 与已登记 `anchor`。YAML 精读单资产，专题按获准章节读取。图扩展遇到整篇专题时先定位可见首章 | 核对净销售额定义、退款归属日期和可用维度。仅摘要时不猜路径 |
| 3. 解歧与补引 | 口径存在多个有效候选时用 `request_clarification`。完成澄清、补引后，以最终指标、选中维度和方言重新确定所需表列 | 未选择维度的缺列不会误伤当前查询，补引的指标也经过核验 |
| 4. 查物理结构 | `describe_tables` 返回固定发布中的表结构，并在提示里说明最新结构差异和可用列，剔除无法核验的关联建议。按需用 `lookup_dim_values` 核实枚举，用 `trace_lineage` 追加工来源 | 最新交付只核对本次涉及、已授权的表和关联端点。新批次不能把原会话不可见的表带入结果 |
| 5. 决定能否取数 | 缺表、缺列或最新快照无法核实时保留获准定义，说明受影响范围。条件满足后调用 `validate_sql`，按返回流程由本人确认目的和计划，再调用 `execute_query` | 服务端复核只读语法、方言、分区、关联结构、发布摘要、C 提交、真实 B 批次与依赖摘要。确认后换批或依赖变化，旧计划拒绝执行 |
| 6. 处理真正的知识问题 | 成功检索且换词查证后仍缺定义可用 `report_knowledge_gap`。已有定义错误或用户主动补充按提案协议提交 | 返回可跟踪回执。缺口上报后停止当轮取数。索引故障、撤权和单纯缺列分别交技术恢复、权限处理或 B-C 对齐 |

外部 MCP 的实际字段以[工具定义](../backend/src/semantica_agent/modules/mcp/tools.json)为准。Web 调试台的 `channels`、指定发布和调试请求号仅用于复现检索，不能作为 MCP 参数或业务执行授权。

## 5. 管理端与接口

桌面端遵循 [S18](specs/18-workbench-ui.md) 和[前端设计指引](frontend-design.md)。需要重构界面时使用 `ui-ux-pro-max`。工作台最小宽度 1152 px，保留深浅色、键盘焦点、侧栏收起和长表格滚动，无需手机或平板专用布局。

页面路径相对 `/p/{project_id}`。优先让管理员看清“线上用哪版、最新来源到哪步、是否需要我处理”。

| 页面 | 第一屏与操作 | 判定依据 |
| --- | --- | --- |
| `/builds/pipeline` 双轨构建 | 顶部列出生效发布、在途任务和候选阶段。按 B/C 分行对照线上版本、最新来源、图节点及向量分块。下方提供增量、全量、记录、详情与回滚预览 | 区分「版本一致」「内容一致」「批次不同」「提交不同」「尚未发布」。未记录计数显示未知。当前生效由指针确定，不能按最新一行推断 |
| `/builds/dtb-pull` 定时拉取 | 同屏展示项目时区、下次计划、最新已交付批次、最近采集和自动交付开关。批次展开查看完整性、熔断依据、执行任务及关联发布 | 把采集、交付、执行、发布分开。失败给错误码和恢复入口，终止前确认，刷新后恢复持久状态 |
| `/retrieval` 检索调试 | 从构建页带发布号进入，核对问题、来源、通道、重排、排名、路径、降级与调试请求号 | 修改下次请求条件不改写上次结果。冻结 A 时明确说明没有参与召回。切项目丢弃迟到响应 |
| `/distillation/all` 与 `/distillation/alignment` | 按权限跳到提案或 B-C 对齐。差异详情保留 `reconcile_side` 和 `alignment_id`，可回到已提交侧或线上侧 | 提案已批准、已提交待发布、已生效分别展示。管理者可从历史找回未解决事项。无权限时隐藏入口，后端独立鉴权 |

以下路径相对 `/api/v1/builds/{project_id}`。完整请求和响应见 [OpenAPI](../web/contract/openapi.json)。

- `GET /jobs` 同一读视图返回 `current`、`active_job_id`、`latest_b_version`、`latest_c_commit`、`b_index_equivalent`。作业带 `index_zones`、`published_at`、`reused_chunks` 和 `retry_pending`。`POST /jobs` 接收 `mode` 和 `trigger_reason`。同项目并发冲突定位在途作业。
- `GET /dtb-pull` 展示配置与批次。保留 `build_job_id` 定位原始事件，`build_task_id` 定位具体任务，`build_release_id` 和 `build_is_current` 表示关联发布与是否仍生效。按页批量查询，无需逐条加载完整附件和发布清单。
- `build_status` 由事件、任务与发布关系推导。状态覆盖 `not_triggered` 未触发、`pending_dispatch` 待调度、`queued` 已排队、`running` 构建中、`unchanged` 复用、`published` 已发布、`superseded` 已被取代、`paused` 暂停和 `failed` 失败。历史发布另标当前是否生效。
- `GET /snapshots/{snapshot_id}/rollback` 先预览目标。`POST` 同路径携带 `expected_release_id` 确认。调试接口独立使用 `POST /api/v1/retrieval/{project_id}/debug-search`。

## 6. 实施顺序与代码入口

后端路径相对 `backend/src/semantica_agent/modules/`，前端组件相对 `web/src/components/`。按表中顺序核对已有功能，缺哪个环节就补对应实现与回归。

| 顺序 | 首先查看 | 可以进入下一步的条件 |
| --- | --- | --- |
| 1. 交付和对齐 | `warehouse/scheduler.py`、`publication.py`、`delivery.py`、`build_history.py`，`distillation/evolution/verification.py` | 中断能恢复，熔断不推进，重复扫描幂等，两侧差异可定位 |
| 2. 编译和复用 | `builds/sources.py`、`usecases.py`、`delivery_identity.py`、`events.py`、`pg_store.py` | 相同交付不新增发布，单处变化复用无关向量，仅证据变化仍能发布 |
| 3. 切换和消费 | `builds/worker.py`、`index_http.py`、`rollback.py`、`dispatch.py`，`distillation/feedback_worker.py`、`regeneration_sources.py` | 旧租约无法发布，失败保留旧版，重复交付不误判反馈过期，真实变化触发重验 |
| 4. 问数 | `retrieval/catalog.py`、`ranking.py`，`mcp/evidence.py`、`clarifications.py`、`metadata.py`，`chat/grounding.py`，`query/live_schema.py`、`plans.py` | 新旧会话读到各自版本，受损指标仍能解释，旧计划不能越过执行前复核 |
| 5. 管理端 | `BuildPanel.tsx`、`BuildSources.tsx`、`BuildHistoryTable.tsx`、`DtbPullPanel.tsx`、`RetrievalPanel.tsx`、`WorkbenchView.tsx` | 页面与真实任务状态一致，按权限导航，接口类型由契约生成，浏览器可完成交付到检索的复核 |

清理旧逻辑时，移除失真的静态排队状态、重复快照读取与重复卡片写入。迁移 `0075_derive_build_status` 删除 `dtb_pull_batches.build_status`，保留 API 的派生状态字段。无需为旧页面维护两套逻辑。历史发布、审批证据和现有读者仍依赖的索引按保留策略处理。

## 7. 验收与交付

### 可重复的最小回归

在已合入核心改动的代码上执行。依赖准备见[项目说明](../README.md)。真实数据库用例需要可启动隔离 PostgreSQL 的非特权用户、pgvector 和指向 PostgreSQL 工具目录的 `SEMANTICA_TEST_PG_BIN`。检查用例是否被跳过。

```bash
(
  cd backend && uv run pytest -q -rs \
    tests/test_build_delivery_identity.py tests/test_pg_build_delivery.py \
    tests/test_live_schema_validation.py \
    tests/test_project_mcp.py::test_warehouse_projections_preserve_definition_during_drift
)
(
  cd web && pnpm check:contract && pnpm build && \
    pnpm test src/components/{BuildFlow,DtbPullFlow,RetrievalFlow,ColdstartWizardFlow,WorkbenchShell}.test.tsx
)
```

### 按场景补验

| 场景 | 必须观察的结果 |
| --- | --- |
| 首发、重拉、单表变化 | 记录两区节点数与分块数。固定测试样例重拉后新增发布 0、构建嵌入请求 0。只改一张表的注释，新生成 1 个向量，其余复用。真实数据按实际变化分块数判定 |
| 全量与增量等价 | 同一输入分别构建，核对版本成员、引用、可见范围、维值和代表问题的命中。模型版本、授权代次、C 提交或获批证据改变均不能误用旧等价回执 |
| 采集异常 | 分别模拟缺页、附件损坏、三项骤降、重复调度和授权收回。异常批次不覆盖已交付快照。撤权后现有会话也无法读取受限内容 |
| 并发、失败和回滚 | 构建中重拉同内容与不同内容，模拟 worker 接管、向量超时、异常向量、校验失败。记录每次指针与重试次数。回滚后旧自动事件不能反向覆盖 |
| 两个会话和 SQL | 重现第 2 节示例，核对同一指标、专题和表描述。补测确认后换批、补引指标缺列、未使用维度缺列、关联键类型变化、恢复后重查 |
| 提案与隔离 | 对齐差异能在两侧找到，修订提交后显示待发布，实际生效才更新回执。验证同内容重拉后的反馈再生成、跨项目拒绝、冻结 A 的历史锚点拒绝和纯知识项目隔离 |
| 桌面工作台 | 在 1152、1366 和 1920 像素宽度下核对深浅色、键盘跳转、长标识、历史任务焦点、无基线、熔断、权限不足和过期响应 |

### 目标环境还需完成

1. 按[调度手册](../deploy/DTB-SCHEDULE.md)和[运行手册](../deploy/RUNBOOK.md)核对迁移、配套 API 与 worker、Redis、项目权限、只读快照和 Git 挂载。首次发布前核对已交付 B 与已提交 C。
2. 三个模板 `dtb-schedule`、`zone-b-auto-import`、`build-dispatch` 默认暂停。按环境配置分别启用，检查 Celery 消费、项目级定时同步、自动交付和自动对齐开关。仅保存页面计划无法启动集群调度。
3. 在获准的隔离环境用真实 DTB、嵌入和重排服务跑一轮全量、一次无变化重拉、一次真实变更与一次故障恢复。记录表列规模、阶段耗时、队列等待、模型调用量、检索延迟、命中出处和资源峰值。使用脱敏标识和截图，报告中不附凭据、用户原始对话或查询结果行。

**交付清单**　提交号和迁移版本、每个场景的通过或失败证据、未运行项目及原因、脱敏批次与发布号、管理端截图、部署开关现状、失败时保留的版本和恢复步骤。分别说明本地模拟、隔离 PostgreSQL 与真实环境覆盖范围。
