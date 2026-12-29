# 给编码 agent 的说明

<!-- 本文件不超过 16KB（16,000 字节）。agy 单文件上限 24,000 字节、Codex 合计上限 32 KiB，超出部分会被悄悄截掉。这里只放路由表和每个任务都需要的规则；状态、进度、历史和子系统细节写进 docs/，在路由表里指过去。 -->

## 开发规范

写代码、写测试或做 review 之前，先读下面三份：

- 通用规则：`~/.claude/dev-standards/rules.md`。
- 本项目规则：[docs/code-standards.md](docs/code-standards.md)，与通用规则冲突时以它为准。
- 教训：[LESSONS.md](LESSONS.md)，记录最近合并的工作里犯过的错，以及能提前拦住它们的规则。

## Agent skills

### Issue tracker

模块 spec 保存在仓库 `docs/specs/`，开发任务、进度和验收记在 GitHub Issues（`Jrebel-i/Semantica_Agent`），用 `gh` 操作。见 `docs/agents/issue-tracker.md`。

已确认的方案见 [ADR 0001](docs/adr/0001-modular-monolith.md) 和 [ADR 0002](docs/adr/0002-pg-hybrid-retrieval.md)。外部知识贡献按 [ADR 0003](docs/adr/0003-mcp-knowledge-contributions.md) 核对 SA 显式委托、项目开关、人工审校和本人回执。接手七类知识提案、演进工作台或 MCP 交互回传时，先看[设计与实施交接](docs/knowledge-proposal-handoff.md)，按 [ADR 0006](docs/adr/0006-knowledge-proposal-review.md) 核对审批边界。设计任务见[模块 spec 总览](docs/specs/README.md)。开发前按[接口归属表](docs/specs/contracts.md)找到负责模块，核对对应任务与[业务链路验收](docs/specs/acceptance.md)。文档中的建议项不代表已经批准或完成验收。

### Triage labels

使用五个默认标签：needs-triage、needs-info、ready-for-agent、ready-for-human、wontfix。见 `docs/agents/triage-labels.md`。

### Domain docs

单一上下文：根目录的 `GLOSSARY.md` 和 `docs/adr/`。见 `docs/agents/domain.md`。

## 子系统

改动有文档的子系统前，先读[子系统参考](docs/subsystems/README.md)，并核对其中链接的源码。

## 前端设计

前端开发和评审先看[S18 定稿工作台](init/Semantica-S18-Prototype.html)、[前端设计指引](docs/frontend-design.md)与 [S18 实现和验收](docs/specs/18-workbench-ui.md)。个人设置从左下角头像进入。以当前原型为布局、视觉和交互参考，权限、数据归属、接口及验收按架构、契约和模块 spec 核对。不要移植原型的模拟数据或单文件实现。

改动 C 区模型、场景、专题或消费端时核对 [S17](docs/specs/17-ossie-native-models.md)、[接口契约](docs/specs/contracts.md)与 [ADP 原生样例](web/src/components/adp)。

## 重构时参考旧项目

先核对本仓库最新架构、接口契约和已拍板的决定，再按需查同级 `../Semantica_DataAgent/`。旧实现只用于核实私有协议、业务细节和测试场景。遇到冲突以新版为准。新版资料彼此不一致时，标出分歧，未经确认不拿旧行为补定契约。保持新项目可独立构建、测试和运行。

- [旧系统接入手册](docs/legacy-integrations.md) 标明各模块可参考的内容和不能沿用的做法，含 DTB、AI Gov、钉钉和 K8s。
- [工作台评审与源码索引](docs/ui-implementation-review.md) 按界面查找旧前后端实现和回归场景。
- [重构建议与实施顺序](docs/refactor-plan.md) 记录设计取舍。评审和计划中的建议不替代已批准的架构与契约。

## 领域语言与决策

术语以 [GLOSSARY.md](GLOSSARY.md) 为准。已拍板的决定记录在 [docs/adr/](docs/adr/)；如果改动与其中某条冲突，停下来交给维护者处理。

## 项目特有知识

本项目是 **Semantica DataAgent 平台本身**的工程实现，包含：
- **接入与交互层**：Web 工作台（React / TypeScript / Tailwind）+ 本地 CLI 接入适配
- **API 网关与 IAM 层**：FastAPI REST & SSE 网关，钉钉 SSO + 管理员密码双轨认证，RBAC 9 项权限码，AES-GCM 双轨凭据保险箱
- **K8s 会话隔离运行时层**：Session Sandbox Manager，Pod 生命周期管理，沙箱结果文件区 `/workspace/results/`
- **项目级 MCP 服务层**：Streamable HTTP（JSON-RPC 2.0），路径 `/mcp/{project_id}` 强绑定项目，在线 `TurnSession` 保持原 10 项工具，外部 `McpSession` 按授权最多 14 项。原 10 项名称、入参与行为保持兼容
- **知识构建与蒸馏层**：Celery + Redis 异步任务，GitPython，A/B/C 三区互斥双轨构建流水线
- **底层存储与可观测底座**：PostgreSQL 混合检索、LiteLLM、Langfuse v3。检索只用 PostgreSQL + pgvector，支持同库发布回滚

**双轨凭据安全边界（开发时必须遵守）**：
- 在线问数与取数：透传**个人 LiteLLM SK** 与**个人只读 DTB Dev Key**，计费与权限归属用户本人。
- 后台知识蒸馏与 A 区迁移：统一使用**平台管理员 Platform SK**，DTB 元数据同步使用**项目级 DTB Service Pull Key**。
- 凭据落库必须 AES-GCM 加密，前端永不回显明文；签名链接使用派生子密钥，不直接用存储加密密钥。

**多项目隔离**　按 ADR 0002，PostgreSQL 检索强制项目 RLS、写检查、事务级授权上下文及固定发布读视图。禁止只靠查询过滤。MCP 按 `/mcp/{project_id}` 路径强绑定，跨项目拒绝。

**A/B/C 三区只读约束**：
- A 区原始业务文档只读，不可被任何蒸馏通道直接修改。
- B 区 DTB 物理表快照（`b_zone/`）只读，仅供构建流水线读取。
- C 区（`c_zone/`）是唯一可写的语义层。本体、语义模型、独立 Mapping 和 Markdown 专题的文件变更须经提案审批后原子提交 Git。仅证据完整、无冲突且未经人工干预的首次文档迁移允许按策略自动批准。仅证据变化按 S17.5 审批并触发发布。

**MCP 工具与前后端 API 契约**　见 [接口归属表](docs/specs/contracts.md) 和 [OpenAPI](web/contract/openapi.json)。

**系统架构总图**：见 `init/Semantica System Architecture.md`。

**Agent 运行时行为契约（AGENTS.md for end-users）**：见 `init/Agents.md`。用于向工作台内部署的通用 Agent 注入规则，不影响本开发 AGENTS.md。
