# 给编码 agent 的说明

<!-- 本文件不超过 16KB（16,000 字节）。agy 单文件上限 24,000 字节、Codex 合计上限 32 KiB，超出部分会被悄悄截掉。这里只放路由表和每个任务都需要的规则；状态、进度、历史和子系统细节写进 docs/，在路由表里指过去。 -->

## 开发规范

写代码、写测试或做 review 之前，先读下面三份：

- 通用规则：`~/.claude/dev-standards/rules.md`。
- 本项目规则：[docs/code-standards.md](docs/code-standards.md)，与通用规则冲突时以它为准。
- 教训：[LESSONS.md](LESSONS.md)，记录最近合并的工作里犯过的错，以及能提前拦住它们的规则。

## Agent skills

### Issue tracker

Issue 和 spec 记在 GitHub Issues（`Jrebel-i/Semantica_Agent`），用 `gh` 操作。见 `docs/agents/issue-tracker.md`。

### Triage labels

使用五个默认标签：needs-triage、needs-info、ready-for-agent、ready-for-human、wontfix。见 `docs/agents/triage-labels.md`。

### Domain docs

单一上下文：根目录的 `GLOSSARY.md` 和 `docs/adr/`。见 `docs/agents/domain.md`。

## 子系统

改动有文档的子系统前，先读[子系统参考](docs/subsystems/README.md)，并核对其中链接的源码。

## 领域语言与决策

术语以 [GLOSSARY.md](GLOSSARY.md) 为准。已拍板的决定记录在 [docs/adr/](docs/adr/)；如果改动与其中某条冲突，停下来交给维护者处理。

## 项目特有知识

本项目是 **Semantica DataAgent 平台本身**的工程实现，包含：
- **接入与交互层**：Web 工作台（React / TypeScript / Tailwind）+ 本地 CLI 接入适配
- **API 网关与 IAM 层**：FastAPI REST & SSE 网关，钉钉 SSO + 管理员密码双轨认证，RBAC 9 项权限码，AES-GCM 双轨凭据保险箱
- **K8s 会话隔离运行时层**：Session Sandbox Manager，Pod 生命周期管理，沙箱结果文件区 `/workspace/results/`
- **项目级 MCP 服务层**：Streamable HTTP（JSON-RPC 2.0），路径 `/mcp/{project_id}` 强绑定项目，10 个标准 MCP 工具
- **知识构建与蒸馏层**：Celery/Temporal 异步工作流，GitPython，A/B/C 三区互斥双轨构建流水线
- **底层存储与可观测底座**：Neo4j 5（Multi-DB）、Milvus 2.4、LiteLLM 统一模型网关、Langfuse v3

**双轨凭据安全边界（开发时必须遵守）**：
- 在线问数与取数：透传**个人 LiteLLM SK** 与**个人只读 DTB Dev Key**，计费与权限归属用户本人。
- 后台知识蒸馏与 A 区迁移：统一使用**平台管理员 Platform SK**，DTB 元数据同步使用**项目级 DTB Service Pull Key**。
- 凭据落库必须 AES-GCM 加密，前端永不回显明文；签名链接使用派生子密钥，不直接用存储加密密钥。

**多项目物理隔离**：每个项目拥有独立 Neo4j 数据库（`sda_<project_id>`）与 Milvus 集合（`sda_<project_id>_chunks`）；MCP 服务按 `/mcp/{project_id}` 路径级强绑定，不得跨项目越权。

**A/B/C 三区只读约束**：
- A 区原始业务文档只读，不可被任何蒸馏通道直接修改。
- B 区 DTB 物理表快照（`b_zone/`）只读，仅供构建流水线读取。
- C 区（`c_zone/`）Git 版本化 YAML 是唯一可写的语义层，所有变更须通过人工审校批准入库并生成 Git Commit。

**MCP 工具与前后端 API 契约**：见 `init/Semantica Api And Mcp Contracts.md`（开发阶段参考文档，正式契约后续迁入 `docs/`）。

**系统架构总图**：见 `init/Semantica System Architecture.md`。

**Agent 运行时行为契约（AGENTS.md for end-users）**：见 `init/Agents.md`。用于向工作台内部署的通用 Agent 注入规则，不影响本开发 AGENTS.md。
