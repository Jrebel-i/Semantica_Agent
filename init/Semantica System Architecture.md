# Semantica DataAgent 系统总体架构与核心数据流设计文档

本文档提供 Semantica DataAgent（智能问数与知识演化工作台）的完整工程架构蓝图，包含**总体五层架构与双轨凭据隔离图**、**在线问数与两步安全取数时序图**，以及**A/B/C 三区知识资产与四路知识蒸馏构建闭环图**（采用标准 Mermaid 语法，可直接粘贴或提交至 GitLab / GitHub / Confluence / Notion 渲染）。

## 1. 总体五层系统架构图（通用 Agent + 项目级 MCP + 三区知识双轨索引）

架构核心设计原则：
1. **不魔改通用 Agent 内核**：在线 K8s 会话沙箱与本地终端直接运行原版主流通用 Agent（`pi` / `claude code` / `codex` 及管理员动态注册的 NPM Agent 包），通过挂载统一的系统级 `AGENTS.md`、项目检索 `SKILL.md` 与标准 Streamable HTTP MCP 服务实现“在线工作台 = 本地 CLI”完全一致的问数体验。
2. **多项目物理级知识隔离**：支持 `warehouse`（A+B+C 数仓项目）与 `knowledge_only`（仅 A+C 业务知识项目）两种空间形态；每个项目拥有独立隔离的 Neo4j 数据库（`sda_<project_id>`）与 Milvus 向量集合（`sda_<project_id>_chunks`）。
3. **双轨凭据严格分权**：在线问数与只读取数透传提问者**个人 `LiteLLM SK`** 与**个人只读 `DTB Dev Key`**（遵循个人数仓表/列权限与计费）；后台 A 区双模型迁移与四路知识蒸馏推理统一使用**平台管理员 `Platform SK`**，DTB 元数据同步使用**项目级 `DTB Service Pull Key`**。

```mermaid
flowchart TB
    subgraph L1["1. 接入与交互层 (Web 工作台 & 本地 CLI)"]
        WEB["Web 智能问数与工程治理工作台"]
        CLI["本地终端 Agent (Claude Code / Codex / pi)"]
    end

    subgraph L2["2. 网关、认证与双轨凭据管控层 (API Gateway & IAM)"]
        AUTH["双模认证中心 (钉钉 SSO + 管理员本地密码)"]
        RBAC["RBAC 权限引擎 (9 项模块权限码 + 项目空间授权)"]
        VAULT["AES-GCM 双轨凭据保险箱 (个人 SK / 个人 DTB Key / 平台 SK / 自助 SA)"]
        REST["REST & SSE 流式业务网关 (/api/v1/*)"]
    end

    subgraph L3["3. 通用 Agent 隔离运行时层 (K8s Sandbox Runtime)"]
        POD["K8s 会话级隔离沙箱 Pod (原版 pi / claude code / codex)"]
        MOUNT["运行时上下文注入 (系统 AGENTS.md + 项目 SKILL.md + 个人 Skill)"]
        FS["沙箱结果文件区 (/workspace/results/*.csv & *.parquet)"]
    end

    subgraph L4["4. 项目级 Streamable HTTP MCP 服务层 (/mcp/{project_id})"]
        MCP_RET["混合检索与维度工具 (search_knowledge / read_knowledge_doc / describe_tables / lookup_dim_values)"]
        MCP_LIN["血缘与样本工具 (trace_lineage / sample_table_data)"]
        MCP_HITL["交互澄清与缺口工具 (request_clarification / report_knowledge_gap)"]
        MCP_SQL["SQL 护栏与两步取数工具 (validate_sql 三重校验 / execute_query 流式落盘)"]
    end

    subgraph L5["5. A/B/C 三区知识治理与四路蒸馏引擎层"]
        ZONE_A["A 区：只读业务规范文档 (双模型生成+校验结构化切片)"]
        ZONE_B["B 区：DTB 物理表三件套 (B1 *.ossie.yaml / B2 lineage.json / B3 etl_task.sql)"]
        ZONE_C["C 区：Git 版本化本体、物理映射与指标 (ontology / mappings / semantic / overrides)"]
        DISTILL["四路知识蒸馏与双模编辑审校台 (对话演化 / 历史 SQL / 就地纠错 / 缺口上报)"]
        BUILDER["互斥双轨构建流水线 (源目录哈希增量构建 / 全量重灌 / 快照回滚)"]
    end

    subgraph L6["6. 底层数据、模型与可观测基础设施层"]
        LITELLM["LiteLLM 统一模型网关 (协议适配与视觉/思考能力探测)"]
        NEO4J["Neo4j 图数据库 (sda_{project} 本体图谱 + 血缘 + CJK BM25 索引)"]
        MILVUS["Milvus 向量库 + Embedding & Cross-Encoder Rerank 服务"]
        DTB["DTB 数仓计算引擎 (Apache Doris / Presto 只读查询 + 元数据中心)"]
        LANGFUSE["Langfuse v3 全链路 Trace + 取数与权限合规审计台账"]
    end

    WEB -->|"JWT + SSE 流式帧"| REST
    REST --- AUTH
    REST --- RBAC
    REST --- VAULT
    REST -->|"调度与流式代理"| POD
    MOUNT --> POD
    POD <-->|"沙箱 Pandas 聚合读取"| FS

    POD -->|"Streamable HTTP"| MCP_RET
    POD -->|"Streamable HTTP"| MCP_LIN
    POD -->|"Streamable HTTP"| MCP_HITL
    POD -->|"Streamable HTTP"| MCP_SQL
    CLI -->|"Bearer sda_sa_* 直连"| MCP_RET
    CLI -->|"Bearer sda_sa_* 直连"| MCP_SQL

    POD -->|"个人 LiteLLM SK"| LITELLM
    MCP_RET -->|"四路召回 + Rerank"| NEO4J
    MCP_RET -->|"向量检索"| MILVUS
    MCP_LIN -->|"多跳字段血缘"| NEO4J
    MCP_SQL -->|"同一发布的映射、过滤与关联粒度"| ZONE_C
    MCP_SQL -->|"sqlglot + B1 元数据校验"| ZONE_B
    MCP_SQL -->|"个人 DTB Dev Key 只读取数"| DTB
    MCP_SQL -->|"全量结果直写落盘"| FS
    MCP_HITL -->|"自动登记待审缺口"| DISTILL

    DISTILL -->|"平台管理员 Platform SK"| LITELLM
    DISTILL -->|"表单/YAML 编辑批准入库"| ZONE_C
    ZONE_A --> BUILDER
    ZONE_B --> BUILDER
    ZONE_C --> BUILDER
    BUILDER -->|"原子索引写入"| NEO4J
    BUILDER -->|"原子向量写入"| MILVUS
    DTB -->|"项目级 Pull Key 定时拉取"| ZONE_B

    POD -.->|"Session Trace"| LANGFUSE
    MCP_SQL -.->|"合规审计记录"| LANGFUSE
```

## 2. 在线问数、多口径澄清与全量文件化取数时序图

以下时序图展示一次典型高复杂度问数请求（含多口径歧义挂起、用户内联微调或确认 SQL、全量结果文件落盘防上下文爆炸、点赞收录成功工单）的端到端交互闭环：

```mermaid
sequenceDiagram
    autonumber
    actor User as 业务用户 (Web 工作台)
    participant API as REST / SSE 网关
    participant Pod as K8s 通用 Agent Pod
    participant MCP as 项目 MCP Server
    participant KB as Neo4j + Milvus (C/A/B)
    participant DTB as DTB 数仓 (Doris / Presto)

    User->>API: POST /chat/sessions/{id}/messages (SSE 提问)
    API->>Pod: 注入个人 SK + AGENTS.md + SKILL.md 启动推理
    Pod->>MCP: search_knowledge(query)
    MCP->>KB: 四路融合检索 (C 区图谱 + BM25 + 向量 + 金标工单) + Rerank
    KB-->>MCP: 返回命中证据 (C 优先于 A 优先于 B) 与多口径候选
    MCP-->>Pod: 检测到“承运人”存在 plating_carrier 与 main_carrier 双口径
    Pod->>MCP: describe_tables + lookup_dim_values("安卓" -> "android")
    MCP-->>Pod: 返回精确表粒度、day_num 分区键与物理枚举值

    alt 存在多口径歧义
        Pod->>MCP: request_clarification(候选口径卡片 + A/C 区行号出处)
        MCP-->>User: SSE hitl.clarification 渲染可点选澄清卡片并挂起
        User->>API: POST /clarifications/{cid}/resolve (点选 plating_carrier)
        API->>Pod: 注入本轮用户选定口径恢复执行
    else 关键指标口径缺失
        Pod->>MCP: report_knowledge_gap(严禁盲猜编造 SQL)
        MCP-->>User: SSE gap.reported 返回缺口单号 GAP-xx 并推送通道四待审
    end

    Pod->>MCP: validate_sql(sql, dialect="Doris")
    MCP-->>Pod: 三重护栏通过 (1.sqlglot 只读语法 2.表列、映射与粒度 3.分区过滤已裁剪)
    Pod-->>User: SSE sql.validated 展示三重绿标 SQL 与两步取数确认卡片

    opt 用户在线微调 SQL
        User->>API: POST /revalidate-sql (微调时间区间或 LIMIT)
        API->>MCP: validate_sql 重新执行三重校验并更新执行计划
    end

    User->>API: POST /execute-query (确认执行只读取数)
    API->>MCP: execute_query (解密透传用户个人 DTB Dev Key)
    MCP->>DTB: 执行只读 SELECT 查询并记入取数合规审计台账
    DTB-->>MCP: 流式返回全量结果行
    MCP->>Pod: 直接流式落盘 /workspace/results/{exec_id}.csv & .parquet
    MCP-->>Pod: 仅返回文件路径 + 总行数 + 前 20 行极简样本
    Pod->>Pod: 运行沙箱 Pandas 脚本读取本地文件计算总额、CR3 集中度与票均价
    Pod-->>User: 返回高密度业务洞察 + 数据表/双指标图/份额分布视图 + 全量 Excel/CSV 下载
    User->>API: POST /upvote-ticket (可选：点赞收录至历史成功工单库)
```

## 3. A/B/C 三区知识资产与四路知识蒸馏演进闭环图

[快照差异与双向对齐](../docs/snapshot-alignment.md)通过现有模块传递清单、证据与修订。B 全量采集后按影响范围增量构建，A/C 与 B 互找候选，复用 S11 审校。全局条件通过后一次发布完整读视图和隔离清单，执行前仍复核真实仓库。

以下数据流图展示平台如何在**绝不污染或篡改 A 区原始业务规范文档**与 **B 区底层物理数仓快照**的前提下，将日常对话、历史 SQL、用户纠错与知识缺口全部收敛为 **C 区 Git 版本化 YAML 资产**，实现知识的持续自我进化：

```mermaid
flowchart LR
    subgraph Sources["三区原始知识源与四路蒸馏触发信号"]
        A_DOC["A 区：业务部门 Markdown / PDF 规范文档"]
        B_DTB["B 区：DTB 定时拉取元数据与 39,266+ 字段血缘"]
        CH1["蒸馏通道 ①：对话自主演化 (澄清与追问修正 Trace)"]
        CH2["蒸馏通道 ②：冷启动发现 (历史高频查询 SQL 批次)"]
        CH3["蒸馏通道 ③：用户就地纠错 (问数流右侧抽屉提案)"]
        CH4["蒸馏通道 ④：知识缺口上报 (MCP report_knowledge_gap)"]
    end

    subgraph Engine["平台管理员 SK 处理与人工双模审校层"]
        DUAL_LLM["A 区双模型迁移器 (生成模型切片 + 校验模型交叉核对)"]
        PLAT_SK["平台 SK 上下文推理引擎 (结合 B/C 区基线合成补丁初稿)"]
        EDITOR["四路统一在线编辑审校台 (表单字段编辑 <-> YAML 源码双向同步 + 草稿保存 + AI 提示重生成)"]
        FINGERPRINT["防重提语义指纹库 (记录已驳回提案)"]
    end

    subgraph Storage["版本化三区落盘层 (C > A > B 权威优先级)"]
        A_STORE["a_zone/ 只读原文档 + 行号锚点切块"]
        B_STORE["b_zone/ 三件套 (B1 ossie.yaml / B2 lineage.json / B3 etl_task.sql)"]
        C_STORE["c_zone/ Git 仓库 (ontology/ + mappings/ + semantic/ + overrides/)"]
    end

    subgraph Index["互斥双轨索引构建与在线服务"]
        QUEUE["项目级互斥构建队列 (源目录文件哈希增量检测 + 历史快照一键回滚)"]
        GRAPH_VEC["Neo4j (sda_{project}) + Milvus (sda_{project}_chunks)"]
    end

    A_DOC --> DUAL_LLM --> A_STORE
    B_DTB -->|"完整授权清单"| B_STORE
    A_STORE -.->|"术语及证据变更"| PLAT_SK
    B_STORE -.->|"字段差异与脱敏投影"| PLAT_SK

    CH1 --> PLAT_SK
    CH2 --> PLAT_SK
    CH3 --> PLAT_SK
    CH4 --> PLAT_SK
    C_STORE -.->|"提供变更前 Before 基线"| PLAT_SK

    DUAL_LLM -.->|"结构化候选需人工批准"| EDITOR
    PLAT_SK --> EDITOR
    EDITOR -->|"驳回"| FINGERPRINT
    EDITOR -->|"按编辑内容批准入库 (生成 Git Commit)"| C_STORE

    A_STORE --> QUEUE
    B_STORE -->|"对比生效 B，重验依赖与隔离范围"| QUEUE
    C_STORE --> QUEUE
    QUEUE --> GRAPH_VEC
```

## 4. 核心架构分层职责与生产部署映射表

| 架构分层 | 核心组件 | 生产技术栈选型 | 关键隔离与高可用机制 |
| :--- | :--- | :--- | :--- |
| 前端与终端接入层 | Web 工作台、本地 CLI Agent | React / TypeScript / Tailwind + Claude Code / Codex / pi | 按 RBAC 权限码动态裁剪侧边栏工程模块与设置子页签 |
| 网关与认证凭据层 | API Gateway、IAM、Credential Vault | FastAPI / Go Gateway + DingTalk OAuth2 + KMS / AES-GCM | 个人 SK 与 DTB Dev Key 落库强加密、前端永不回显明文 |
| 会话隔离运行时层 | Session Sandbox Manager | Kubernetes Pod / Kata 轻量沙箱 + 只读根文件系统 + 独立 `/workspace` | 热会话保活、空闲归档自动回收 Pod 并持久化会话与审计记录 |
| MCP 协议服务层 | Semantica MCP Server | Streamable HTTP (JSON-RPC 2.0) + `sqlglot` AST 解析器 | URL 路径级 `/mcp/{project_id}` 强绑定项目数据库，拦截跨项目越权 |
| 知识构建与蒸馏层 | Dual-Track Builder & Distill Worker | Celery / Temporal 异步工作流 + GitPython + 平台 SK | 同项目构建互斥锁（`BUILD_QUEUE_LOCKED`）+ 双库快照原子指针切换 |
| 存储与可观测底座 | 图库、向量库、模型网关、审计追踪 | Neo4j 5 (Multi-DB) + Milvus 2.4 + LiteLLM + Langfuse v3 | `sda_<project>` 库级物理隔离 + 取数 SQL 与权限变更双台账留痕 |
