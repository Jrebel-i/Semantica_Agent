# 模块开发任务与依赖

[S18 工作台前端重构](18-workbench-ui.md) 已发布主 Issue [#134](https://github.com/Jrebel-i/Semantica_Agent/issues/134) 及 8 个子任务。下表统计已发布的 S01–S18，前端参考以[新版工作台](../../init/Semantica-S18-Prototype.html)为准。

## 模块与主 Issue

| 模块设计 | GitHub 主 Issue | 子任务数 |
| --- | --- | ---: |
| [S01 工程基础与工作台框架](01-foundation.md) | [#1](https://github.com/Jrebel-i/Semantica_Agent/issues/1) | 3 |
| [S02 登录、准入与项目隔离](02-identity-projects.md) | [#2](https://github.com/Jrebel-i/Semantica_Agent/issues/2) | 5 |
| [S03 个人空间、凭据和本地接入](03-workspace.md) | [#3](https://github.com/Jrebel-i/Semantica_Agent/issues/3) | 4 |
| [S04 业务文档接入与双模型迁移](04-documents.md) | [#4](https://github.com/Jrebel-i/Semantica_Agent/issues/4) | 5 |
| [S05 DTB 元数据同步与任务血缘](05-warehouse.md) | [#5](https://github.com/Jrebel-i/Semantica_Agent/issues/5) | 4 |
| [S06 语义资产、物理映射与 Git 提交](06-semantics.md) | [#6](https://github.com/Jrebel-i/Semantica_Agent/issues/6) | 6 |
| [S07 知识构建、版本化发布与回滚](07-builds.md) | [#7](https://github.com/Jrebel-i/Semantica_Agent/issues/7) | 4 |
| [S08 项目检索、证据引用与 MCP](08-retrieval-mcp.md) | [#8](https://github.com/Jrebel-i/Semantica_Agent/issues/8) | 5 |
| [S09 只读 SQL、个人取样与结果交付](09-query.md) | [#9](https://github.com/Jrebel-i/Semantica_Agent/issues/9) | 5 |
| [S10 问数工作台、会话与隔离运行时](10-chat.md) | [#10](https://github.com/Jrebel-i/Semantica_Agent/issues/10) | 6 |
| [S11 知识蒸馏与人工审校](11-distillation.md) | [#11](https://github.com/Jrebel-i/Semantica_Agent/issues/11) | 6 |
| [S12 点赞工单与效果评测](12-evaluation.md) | [#12](https://github.com/Jrebel-i/Semantica_Agent/issues/12) | 3 |
| [S13 平台管理、运行观测与审计](13-operations.md) | [#13](https://github.com/Jrebel-i/Semantica_Agent/issues/13) | 5 |
| [S14 K8s 部署、集群验收与回滚](14-release.md) | [#14](https://github.com/Jrebel-i/Semantica_Agent/issues/14) | 7 |
| [S15 业务场景与语义资产组织](15-business-scenarios.md) | [#71](https://github.com/Jrebel-i/Semantica_Agent/issues/71) | 5 |
| [S16 大规模文档跨篇知识聚合与可控预算蒸馏](16-scalable-knowledge-synthesis.md) | [#79](https://github.com/Jrebel-i/Semantica_Agent/issues/79) | 6 |
| [S17 数仓项目 Ossie 原生模型、C 区专题与问数验收](17-ossie-native-models.md) | [#119](https://github.com/Jrebel-i/Semantica_Agent/issues/119) | 14 |
| [S18 工作台前端重构](18-workbench-ui.md) | [#134](https://github.com/Jrebel-i/Semantica_Agent/issues/134) | 8 |

## 开发顺序

共 101 个子任务，GitHub 保留 187 条直接依赖（含已取消任务的历史关系）。前置任务只列直接阻塞项。每项交付包含对应的接口、界面、失败处理和自动化测试，按[业务链路](acceptance.md)在隔离环境复验。

18 张主 Issue 与 101 张子任务均已发布。任务进度与阻塞状态以 GitHub 为准。序号沿用发布顺序。[跨文件取证与审校](../../init/cross_file_knowledge_and_distillation_design.md)增补的 #77 在 #32 后、#36 与 #55 前执行。

**独立后续任务**　[#71 业务场景 Step 1 · 组织与审校（前后端）](https://github.com/Jrebel-i/Semantica_Agent/issues/71) 在 S06（#27、#38、#36、#44）与 S07（#42、#45、#46）全部合入 `master` 后启动。开工前核对合并记录。详见[业务场景设计](../business-scenarios.md)。S15.1 直接受上述七项阻塞，后续四项顺序交付。主 Issue 的同组阻塞关系不重复计入子任务依赖数。

**规模化扩展**　#78 承接 #34。[#79](https://github.com/Jrebel-i/Semantica_Agent/issues/79) 与 #80 同受以下表中 15 项前置阻塞，主票的依赖不重复计数。#80 至 #85 顺序交付，由 #85 汇总 [L14](acceptance.md)。S15 保持独立。

**[ADR 0002](../adr/0002-pg-hybrid-retrieval.md)**　#100–#109 为独立增量。已合入任务保留原交付与验收描述，包含 #22、#42、#45 的旧存储记录。现行要求见新任务和 L15。#48 等待 #102，#50 等待 #105，#62 等待 #106，#67 等待 #107，#108 已取消，#70 等待 #109。S15、S16 沿用原前置清单。

**[S17](17-ossie-native-models.md)**　[#119](https://github.com/Jrebel-i/Semantica_Agent/issues/119) 下的 [#120](https://github.com/Jrebel-i/Semantica_Agent/issues/120) 至 [#133](https://github.com/Jrebel-i/Semantica_Agent/issues/133) 有 21 条直接依赖。首票无阻塞，集成和集群验收依次由 [#132](https://github.com/Jrebel-i/Semantica_Agent/issues/132)、[#133](https://github.com/Jrebel-i/Semantica_Agent/issues/133) 承担。数仓新候选按 [L16](acceptance.md#l16) 执行，原 #69、#70、#85 不作为 S17 前置。#108 已取消，涉及它的历史依赖仅用于核对 GitHub 记录。

**[S18](18-workbench-ui.md)**　[#134](https://github.com/Jrebel-i/Semantica_Agent/issues/134) 下有 8 个子任务和 10 条直接依赖。[#135](https://github.com/Jrebel-i/Semantica_Agent/issues/135) 可先开始，随后 [#136](https://github.com/Jrebel-i/Semantica_Agent/issues/136)、[#137](https://github.com/Jrebel-i/Semantica_Agent/issues/137)、[#138](https://github.com/Jrebel-i/Semantica_Agent/issues/138)、[#141](https://github.com/Jrebel-i/Semantica_Agent/issues/141) 可并行。[#138](https://github.com/Jrebel-i/Semantica_Agent/issues/138) → [#139](https://github.com/Jrebel-i/Semantica_Agent/issues/139) → [#140](https://github.com/Jrebel-i/Semantica_Agent/issues/140) 依次交付资产、审校和发布。[#142](https://github.com/Jrebel-i/Semantica_Agent/issues/142) 汇总整站回归与 [L17](acceptance.md#l17) 集群验收。

先用空库启动工作台（[#15](https://github.com/Jrebel-i/Semantica_Agent/issues/15)）。随后可并行处理请求状态（[#16](https://github.com/Jrebel-i/Semantica_Agent/issues/16)）、任务恢复（[#17](https://github.com/Jrebel-i/Semantica_Agent/issues/17)）和最小部署（[#18](https://github.com/Jrebel-i/Semantica_Agent/issues/18)）。S01–S14 由 [#70](https://github.com/Jrebel-i/Semantica_Agent/issues/70) 汇总同一候选版本的集群验收与回滚证据。S15 独立执行 L13，由 [#76](https://github.com/Jrebel-i/Semantica_Agent/issues/76) 汇总。

| 序号 | 任务 | 前置任务 | 可验证交付 |
| --- | --- | --- | --- |
| 1 | [#15](https://github.com/Jrebel-i/Semantica_Agent/issues/15) S01.1 从空库启动可识别版本的工作台 | 无 | 用锁定依赖启动工作台并打开深链，核实浏览器和 API 来自同一构建 |
| 2 | [#16](https://github.com/Jrebel-i/Semantica_Agent/issues/16) S01.2 让工作台统一呈现请求状态与分页 | [S01.1](https://github.com/Jrebel-i/Semantica_Agent/issues/15) | 区分加载、空结果、失败和无权限，在请求失败后安全地继续操作 |
| 3 | [#17](https://github.com/Jrebel-i/Semantica_Agent/issues/17) S01.3 恢复中断的后台任务并防止重复执行 | [S01.1](https://github.com/Jrebel-i/Semantica_Agent/issues/15) | 从任务编号查询进度并恢复中断任务，避免重试产生重复业务结果 |
| 4 | [#18](https://github.com/Jrebel-i/Semantica_Agent/issues/18) S14.1 在新命名空间发布最小工作台和运行镜像 | [S01.1](https://github.com/Jrebel-i/Semantica_Agent/issues/15) | 从同一提交构建并在测试域名打开工作台，尽早发现打包和路由问题 |
| 5 | [#19](https://github.com/Jrebel-i/Semantica_Agent/issues/19) S02.1 管理员登录、查询会话与安全退出 | [S01.2](https://github.com/Jrebel-i/Semantica_Agent/issues/16) | 通过本地口令登录并退出工作台，管理初始环境且可撤销旧会话 |
| 6 | [#20](https://github.com/Jrebel-i/Semantica_Agent/issues/20) S14.2 验证独立存储、模型和观测服务 | [S14.1](https://github.com/Jrebel-i/Semantica_Agent/issues/18) | 在新环境核对 PostgreSQL 检索隔离、向量和模型服务，保证旧系统停止后仍可运行 |
| 7 | [#21](https://github.com/Jrebel-i/Semantica_Agent/issues/21) S14.3 交付只读快照与隔离会话的集群运行条件 | [S14.1](https://github.com/Jrebel-i/Semantica_Agent/issues/18) | 将暂存清单发布成可核验快照并启动受限会话，隔离原始知识、会话和应用权限 |
| 8 | [#22](https://github.com/Jrebel-i/Semantica_Agent/issues/22) S02.2 创建、隔离与归档两类项目 | [S02.1](https://github.com/Jrebel-i/Semantica_Agent/issues/19)、[S01.3](https://github.com/Jrebel-i/Semantica_Agent/issues/17)、[S14.2](https://github.com/Jrebel-i/Semantica_Agent/issues/20) | 创建数仓和纯知识项目并查看初始化状态，保证不同项目的数据互不影响 |
| 9 | [#23](https://github.com/Jrebel-i/Semantica_Agent/issues/23) S02.3 按角色和项目成员资格控制工作台 | [S02.2](https://github.com/Jrebel-i/Semantica_Agent/issues/22) | 配置九项权限和项目成员并切换工作空间，让用户只看到获准的项目操作 |
| 10 | [#24](https://github.com/Jrebel-i/Semantica_Agent/issues/24) S02.4 打通钉钉首次登录与待准入审批 | [S02.3](https://github.com/Jrebel-i/Semantica_Agent/issues/23) | 用钉钉登录并在获批后进入指定项目，沿用企业身份且保持项目隔离 |
| 11 | [#25](https://github.com/Jrebel-i/Semantica_Agent/issues/25) S03.1 分用途绑定、解绑和轮换凭据 | [S02.3](https://github.com/Jrebel-i/Semantica_Agent/issues/23) | 安全更新个人和受权配置的密钥，准确控制每次调用的身份与计费 |
| 12 | [#26](https://github.com/Jrebel-i/Semantica_Agent/issues/26) S04.1 导入文档并浏览版本化原文 | [S02.3](https://github.com/Jrebel-i/Semantica_Agent/issues/23) | 批量导入 Markdown、PDF 和 Word 并定位原文，为后续引用提供可追溯的出处 |
| 13 | [#27](https://github.com/Jrebel-i/Semantica_Agent/issues/27) S06.1 浏览语义目录并校验实体草稿 | [S02.3](https://github.com/Jrebel-i/Semantica_Agent/issues/23) | 在表单与 YAML 间编辑概念、映射和指标，保存可核对的草稿而不污染线上口径 |
| 14 | [#28](https://github.com/Jrebel-i/Semantica_Agent/issues/28) S03.3 管理个人 Skill、压缩包和环境变量 | [S03.1](https://github.com/Jrebel-i/Semantica_Agent/issues/25) | 上传、编辑、启停技能并维护环境变量，让新会话使用本人的有效配置 |
| 15 | [#29](https://github.com/Jrebel-i/Semantica_Agent/issues/29) S03.4 签发及撤销项目 MCP 服务账号 | [S03.1](https://github.com/Jrebel-i/Semantica_Agent/issues/25) | 创建限定项目和期限的 SA，从本地接入且随时收回授权 |
| 16 | [#30](https://github.com/Jrebel-i/Semantica_Agent/issues/30) S05.1 在授权范围内手动拉取 DTB 元数据 | [S03.1](https://github.com/Jrebel-i/Semantica_Agent/issues/25) | 触发一次项目级元数据拉取并看到批次结果，验证私有网关协议和访问范围 |
| 17 | [#31](https://github.com/Jrebel-i/Semantica_Agent/issues/31) S13.1 配置后台模型和独立基础设施并检查健康 | [S03.1](https://github.com/Jrebel-i/Semantica_Agent/issues/25) | 管理后台凭据、管理员改密与服务配置，让后台任务在正确环境运行 |
| 18 | [#32](https://github.com/Jrebel-i/Semantica_Agent/issues/32) S11.1 为手工语义变更建立审校记录 | [S06.1](https://github.com/Jrebel-i/Semantica_Agent/issues/27) | 对照原稿与草稿决定批准或驳回，保证管理员编辑也经过人工检查 |
| 19 | [#33](https://github.com/Jrebel-i/Semantica_Agent/issues/33) S05.2 查看单表结构、分区与解析诊断 | [S05.1](https://github.com/Jrebel-i/Semantica_Agent/issues/30) | 从表目录查看可信的三段式字段定义，为取样和校验提供可靠结构 |
| 20 | [#34](https://github.com/Jrebel-i/Semantica_Agent/issues/34) S04.2 执行双模型迁移并处理校验差异 | [S04.1](https://github.com/Jrebel-i/Semantica_Agent/issues/26)、[S13.1](https://github.com/Jrebel-i/Semantica_Agent/issues/31) | 对照原文查看切片与校验警告，只让经过核实的证据进入候选快照 |
| 21 | [#35](https://github.com/Jrebel-i/Semantica_Agent/issues/35) S13.2 注册首个 pi 运行器并探测模型能力 | [S13.1](https://github.com/Jrebel-i/Semantica_Agent/issues/31) | 查看运行器就绪状态、默认模型和协议能力，让用户只选择已验证的组合 |
| 22 | [#36](https://github.com/Jrebel-i/Semantica_Agent/issues/36) S06.3 将获批修订幂等提交至 Git | [S11.1](https://github.com/Jrebel-i/Semantica_Agent/issues/32)、[S11.5](https://github.com/Jrebel-i/Semantica_Agent/issues/77) | 在审批后看到对应提交及冲突状态，让每次知识变更可追溯且可恢复 |
| 23 | [#37](https://github.com/Jrebel-i/Semantica_Agent/issues/37) S05.3 从字段上游追溯到脱敏加工 SQL | [S05.2](https://github.com/Jrebel-i/Semantica_Agent/issues/33) | 查询任务、表和字段的加工依赖，区分加工来源与查询关联键 |
| 24 | [#38](https://github.com/Jrebel-i/Semantica_Agent/issues/38) S06.2 核查物理映射和模板变更影响 | [S06.1](https://github.com/Jrebel-i/Semantica_Agent/issues/27)、[S05.2](https://github.com/Jrebel-i/Semantica_Agent/issues/33) | 在映射台账中维护概念绑定、数据集和关联，并追踪悬空列与反向引用，在更新定义前发现受影响对象 |
| 25 | [#39](https://github.com/Jrebel-i/Semantica_Agent/issues/39) S04.3 发布只读文档快照并追溯历史证据 | [S04.2](https://github.com/Jrebel-i/Semantica_Agent/issues/34)、[S14.3](https://github.com/Jrebel-i/Semantica_Agent/issues/21) | 核验新文档版本并查看旧版行号，让历史回答指向原来的证据 |
| 26 | [#40](https://github.com/Jrebel-i/Semantica_Agent/issues/40) S03.2 同步个人模型池与运行器默认选择 | [S13.2](https://github.com/Jrebel-i/Semantica_Agent/issues/35) | 按 Agent 选择模型并恢复默认设置，只使用有权调用的兼容模型 |
| 27 | [#41](https://github.com/Jrebel-i/Semantica_Agent/issues/41) S05.4 定时发布完整 B 区快照 | [S05.3](https://github.com/Jrebel-i/Semantica_Agent/issues/37)、[S14.3](https://github.com/Jrebel-i/Semantica_Agent/issues/21) | 设置同步范围与时间并查看变更表，稳定地向构建提供可重放的输入 |
| 28 | [#42](https://github.com/Jrebel-i/Semantica_Agent/issues/42) S07.1 完成首次全量构建和双库发布 | [S04.3](https://github.com/Jrebel-i/Semantica_Agent/issues/39)、[S06.1](https://github.com/Jrebel-i/Semantica_Agent/issues/27) | 从已核对的来源生成首个可查询版本，让用户始终读到完整知识 |
| 29 | [#43](https://github.com/Jrebel-i/Semantica_Agent/issues/43) S10.1 创建和恢复带模型配置的问数会话 | [S03.2](https://github.com/Jrebel-i/Semantica_Agent/issues/40) | 新建、切换、搜索和归档自己的会话，保留每个项目的输入偏好和历史 |
| 30 | [#44](https://github.com/Jrebel-i/Semantica_Agent/issues/44) S06.4 导出当前发布的 Ossie 语义归档 | [S07.1](https://github.com/Jrebel-i/Semantica_Agent/issues/42)、[S06.3](https://github.com/Jrebel-i/Semantica_Agent/issues/36) | 选择已生效的项目版本并导出模型，让下游系统使用可验证的定义 |
| 31 | [#45](https://github.com/Jrebel-i/Semantica_Agent/issues/45) S07.2 让数仓快照和获批提交触发增量构建 | [S07.1](https://github.com/Jrebel-i/Semantica_Agent/issues/42)、[S05.4](https://github.com/Jrebel-i/Semantica_Agent/issues/41)、[S06.3](https://github.com/Jrebel-i/Semantica_Agent/issues/36) | 查看受影响实体并发布最新变更，避免每次全量重建 |
| 32 | [#46](https://github.com/Jrebel-i/Semantica_Agent/issues/46) S07.3 对照差异并回滚完整发布版本 | [S07.1](https://github.com/Jrebel-i/Semantica_Agent/issues/42) | 在回滚前看到来源和索引变化，恢复上一版本而保留后续草稿 |
| 33 | [#47](https://github.com/Jrebel-i/Semantica_Agent/issues/47) S08.1 在检索调试台核对召回与版本 | [S07.1](https://github.com/Jrebel-i/Semantica_Agent/issues/42) | 查看各路召回、重排分数与出处，判断结果是否符合审定口径 |
| 34 | [#48](https://github.com/Jrebel-i/Semantica_Agent/issues/48) S08.2 用项目 MCP 从 CLI 检索并读取证据 | [S08.1](https://github.com/Jrebel-i/Semantica_Agent/issues/47)、[S03.4](https://github.com/Jrebel-i/Semantica_Agent/issues/29)、[S08.5](https://github.com/Jrebel-i/Semantica_Agent/issues/102) | 通过本人 SA 检索和打开有版本的原文，在终端复核工作台引用 |
| 35 | [#49](https://github.com/Jrebel-i/Semantica_Agent/issues/49) S08.3 从 MCP 核对物理表、维值和血缘 | [S08.2](https://github.com/Jrebel-i/Semantica_Agent/issues/48)、[S07.2](https://github.com/Jrebel-i/Semantica_Agent/issues/45)、[S06.2](https://github.com/Jrebel-i/Semantica_Agent/issues/38) | 用已发布的表列、枚举和上下游证据核对查询条件，避免猜测物理码值和关联键 |
| 36 | [#50](https://github.com/Jrebel-i/Semantica_Agent/issues/50) S09.1 校验 Doris 和 Presto 查询计划 | [S07.2](https://github.com/Jrebel-i/Semantica_Agent/issues/45)、[S08.2](https://github.com/Jrebel-i/Semantica_Agent/issues/48)、[S06.6](https://github.com/Jrebel-i/Semantica_Agent/issues/105) | 核对只读语法、表列、映射、关联粒度与分区后复制 SQL，在没有个人取数密钥时也能生成可信查询 |
| 37 | [#51](https://github.com/Jrebel-i/Semantica_Agent/issues/51) S10.2 在隔离 Pod 中完成首轮流式问答 | [S10.1](https://github.com/Jrebel-i/Semantica_Agent/issues/43)、[S08.2](https://github.com/Jrebel-i/Semantica_Agent/issues/48) | 通过 pi 查看流式回答、工具轨迹和出处，刷新后能继续原来的问题 |
| 38 | [#52](https://github.com/Jrebel-i/Semantica_Agent/issues/52) S09.2 用本人权限按最新分区取样 | [S08.3](https://github.com/Jrebel-i/Semantica_Agent/issues/49) | 在表详情或 MCP 主动查看小样本，核对真实值且不写入共享索引 |
| 39 | [#53](https://github.com/Jrebel-i/Semantica_Agent/issues/53) S10.4 将附件和个人技能限定在本轮使用 | [S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51)、[S03.3](https://github.com/Jrebel-i/Semantica_Agent/issues/28) | 选择允许的附件和个人技能并看到挂载状态，让会话使用自己的上下文 |
| 40 | [#54](https://github.com/Jrebel-i/Semantica_Agent/issues/54) S10.6 分享、撤销与克隆固定问答快照 | [S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51) | 把获准摘要分享给同项目成员，让他人继续讨论且保持原消息私有 |
| 41 | [#55](https://github.com/Jrebel-i/Semantica_Agent/issues/55) S11.2 从对话纠错和知识缺口生成待审草稿 | [S11.1](https://github.com/Jrebel-i/Semantica_Agent/issues/32)、[S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51)、[S11.5](https://github.com/Jrebel-i/Semantica_Agent/issues/77) | 对具体消息提交纠错或登记无证据的术语，让维护者能追踪原始问题 |
| 42 | [#56](https://github.com/Jrebel-i/Semantica_Agent/issues/56) S12.1 将点赞问答审定为可检索的成功工单 | [S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51) | 审阅脱敏案例并控制其是否参与检索，保留高质量经验且避免泄漏 |
| 43 | [#57](https://github.com/Jrebel-i/Semantica_Agent/issues/57) S13.3 接通 Claude Code、Codex 与自定义运行器 | [S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51) | 验证不同运行器版本并安全升级，让同一项目支持多种通用 Agent |
| 44 | [#58](https://github.com/Jrebel-i/Semantica_Agent/issues/58) S10.3 处理口径澄清与证据缺口 | [S11.2](https://github.com/Jrebel-i/Semantica_Agent/issues/55) | 从带出处的选项选择口径或收到缺口编号，不让模型在信息不足时猜测 SQL |
| 45 | [#59](https://github.com/Jrebel-i/Semantica_Agent/issues/59) S11.3 按授权范围提取对话演化与历史 SQL 提案 | [S11.2](https://github.com/Jrebel-i/Semantica_Agent/issues/55) | 按时间窗扫描已完成对话或脱敏历史 SQL，补充频繁出现的缺失口径 |
| 46 | [#60](https://github.com/Jrebel-i/Semantica_Agent/issues/60) S12.2 从工单和批量导入建立审定题库 | [S12.1](https://github.com/Jrebel-i/Semantica_Agent/issues/56) | 预览、编辑、启停和修订评测题，让金标可追溯并能持续维护 |
| 47 | [#61](https://github.com/Jrebel-i/Semantica_Agent/issues/61) S09.3 在消息中改写、重验和确认取数 | [S09.1](https://github.com/Jrebel-i/Semantica_Agent/issues/50)、[S10.3](https://github.com/Jrebel-i/Semantica_Agent/issues/58) | 确认看到的那一版 SQL 并追踪执行，避免双击或旧标签页触发错误查询 |
| 48 | [#62](https://github.com/Jrebel-i/Semantica_Agent/issues/62) S11.4 批量审校、重开与追踪发布结果 | [S11.3](https://github.com/Jrebel-i/Semantica_Agent/issues/59)、[S07.2](https://github.com/Jrebel-i/Semantica_Agent/issues/45)、[S11.6](https://github.com/Jrebel-i/Semantica_Agent/issues/106) | 跨页保存草稿、重生成和逐项批准，追踪每条提案直到线上生效 |
| 49 | [#63](https://github.com/Jrebel-i/Semantica_Agent/issues/63) S09.5 校验完整结果并提供多格式下载 | [S09.3](https://github.com/Jrebel-i/Semantica_Agent/issues/61) | 查看预览、统计和本次查询的完整文件，核对总行数、精度及数据范围 |
| 50 | [#64](https://github.com/Jrebel-i/Semantica_Agent/issues/64) S09.4 让 CLI 获得本人确认并安全取回结果 | [S09.5](https://github.com/Jrebel-i/Semantica_Agent/issues/63) | 在本人工作台授权明确计划并从原会话取回文件，安全完成本地分析 |
| 51 | [#65](https://github.com/Jrebel-i/Semantica_Agent/issues/65) S10.5 从沙箱文件生成可复核的全量统计 | [S09.5](https://github.com/Jrebel-i/Semantica_Agent/issues/63) | 在工作台查看本次执行的汇总与预览图，避免用少量预览代表全量数据 |
| 52 | [#66](https://github.com/Jrebel-i/Semantica_Agent/issues/66) S13.4 查询审计台账并核对脱敏链路 | [S09.5](https://github.com/Jrebel-i/Semantica_Agent/issues/63) | 按请求追溯权限变更、执行和下载，验证授权归属并定位异常 |
| 53 | [#67](https://github.com/Jrebel-i/Semantica_Agent/issues/67) S08.4 对齐 Web 与 CLI 的十项 MCP 工具 | [S09.2](https://github.com/Jrebel-i/Semantica_Agent/issues/52)、[S09.4](https://github.com/Jrebel-i/Semantica_Agent/issues/64)、[S04.5](https://github.com/Jrebel-i/Semantica_Agent/issues/107) | 在真实客户端验证全工具集的调用与限制，让不同入口遵循同一契约 |
| 54 | [#68](https://github.com/Jrebel-i/Semantica_Agent/issues/68) S12.3 运行固定版本的评测并比较逐题结果 | [S12.2](https://github.com/Jrebel-i/Semantica_Agent/issues/60)、[S10.5](https://github.com/Jrebel-i/Semantica_Agent/issues/65) | 对比两次运行的召回、澄清和结果一致率，用可核查证据判断版本效果 |
| 55 | [#69](https://github.com/Jrebel-i/Semantica_Agent/issues/69) S14.4 验证真实规模构建与故障恢复 | [#46](https://github.com/Jrebel-i/Semantica_Agent/issues/46)、[#65](https://github.com/Jrebel-i/Semantica_Agent/issues/65)、[#67](https://github.com/Jrebel-i/Semantica_Agent/issues/67)、[#108](https://github.com/Jrebel-i/Semantica_Agent/issues/108) | 在隔离集群执行并发、重启和完整版本回滚，掌握容量和恢复边界 |
| 56 | [#70](https://github.com/Jrebel-i/Semantica_Agent/issues/70) S14.5 完成候选版全链路验收和应用回滚 | [S14.4](https://github.com/Jrebel-i/Semantica_Agent/issues/69)、[S02.4](https://github.com/Jrebel-i/Semantica_Agent/issues/24)、[S06.4](https://github.com/Jrebel-i/Semantica_Agent/issues/44)、[S10.4](https://github.com/Jrebel-i/Semantica_Agent/issues/53)、[S10.6](https://github.com/Jrebel-i/Semantica_Agent/issues/54)、[S11.4](https://github.com/Jrebel-i/Semantica_Agent/issues/62)、[S12.3](https://github.com/Jrebel-i/Semantica_Agent/issues/68)、[S13.3](https://github.com/Jrebel-i/Semantica_Agent/issues/57)、[S13.4](https://github.com/Jrebel-i/Semantica_Agent/issues/66)、[S14.7](https://github.com/Jrebel-i/Semantica_Agent/issues/109) | 核对同一候选版本的全部链路并演练恢复，根据可复查的集群证据决定是否发布 |
| 57 | [#72](https://github.com/Jrebel-i/Semantica_Agent/issues/72) S15.1 校验业务场景清单并定位引用错误 | [S06.1](https://github.com/Jrebel-i/Semantica_Agent/issues/27)、[S06.2](https://github.com/Jrebel-i/Semantica_Agent/issues/38)、[S06.3](https://github.com/Jrebel-i/Semantica_Agent/issues/36)、[S06.4](https://github.com/Jrebel-i/Semantica_Agent/issues/44)、[S07.1](https://github.com/Jrebel-i/Semantica_Agent/issues/42)、[S07.2](https://github.com/Jrebel-i/Semantica_Agent/issues/45)、[S07.3](https://github.com/Jrebel-i/Semantica_Agent/issues/46) | 校验 ADP 清单并在编辑器定位无效引用 |
| 58 | [#73](https://github.com/Jrebel-i/Semantica_Agent/issues/73) S15.2 浏览业务场景并反查文档、概念与指标 | [S15.1](https://github.com/Jrebel-i/Semantica_Agent/issues/72) | 从场景逐级查看口径与出处并从指标反查所属场景 |
| 59 | [#74](https://github.com/Jrebel-i/Semantica_Agent/issues/74) S15.3 编辑场景分组、概览顺序并保存可恢复草稿 | [S15.2](https://github.com/Jrebel-i/Semantica_Agent/issues/73) | 选择已有资产并通过表单或 YAML 安全保存同一份修订 |
| 60 | [#75](https://github.com/Jrebel-i/Semantica_Agent/issues/75) S15.4 审校场景修订并核对原子提交与构建结果 | [S15.3](https://github.com/Jrebel-i/Semantica_Agent/issues/74) | 核查影响范围并追踪同一修订从人工裁决到发布回滚的结果 |
| 61 | [#76](https://github.com/Jrebel-i/Semantica_Agent/issues/76) S15.5 在隔离集群验收场景管理及旧项目兼容性 | [S15.4](https://github.com/Jrebel-i/Semantica_Agent/issues/75) | 在同一候选版复验场景前后端闭环和旧项目恢复 |
| 62 | [#77](https://github.com/Jrebel-i/Semantica_Agent/issues/77) S11.5 冻结多文件修订的证据并校验反向引用 | [S11.1](https://github.com/Jrebel-i/Semantica_Agent/issues/32) | 在同一修订复核跨文件证据并阻止过期批准 |
| 63 | [#78](https://github.com/Jrebel-i/Semantica_Agent/issues/78) S04.4 分批解析并独立核验超长文档 | [S04.2](https://github.com/Jrebel-i/Semantica_Agent/issues/34) | 上传一篇超长指标文档后能逐段查看核验进度、恢复失败批次并定位原文 |
| 64 | [#80](https://github.com/Jrebel-i/Semantica_Agent/issues/80) S16.1 按模型窗口控制推理预算与工具分页 | [S04.1](https://github.com/Jrebel-i/Semantica_Agent/issues/26)、[S04.2](https://github.com/Jrebel-i/Semantica_Agent/issues/34)、[S04.3](https://github.com/Jrebel-i/Semantica_Agent/issues/39)、[S06.1](https://github.com/Jrebel-i/Semantica_Agent/issues/27)、[S11.1](https://github.com/Jrebel-i/Semantica_Agent/issues/32)、[S11.5](https://github.com/Jrebel-i/Semantica_Agent/issues/77)、[S06.3](https://github.com/Jrebel-i/Semantica_Agent/issues/36)、[S11.2](https://github.com/Jrebel-i/Semantica_Agent/issues/55)、[S11.3](https://github.com/Jrebel-i/Semantica_Agent/issues/59)、[S11.4](https://github.com/Jrebel-i/Semantica_Agent/issues/62)、[S07.1](https://github.com/Jrebel-i/Semantica_Agent/issues/42)、[S07.2](https://github.com/Jrebel-i/Semantica_Agent/issues/45)、[S08.1](https://github.com/Jrebel-i/Semantica_Agent/issues/47)、[S08.2](https://github.com/Jrebel-i/Semantica_Agent/issues/48)、[S04.4](https://github.com/Jrebel-i/Semantica_Agent/issues/78) | 在不同模型和连续调用工具时都能看到预算与停止原因 |
| 65 | [#81](https://github.com/Jrebel-i/Semantica_Agent/issues/81) S16.2 区分证据出处与规则去重并核算覆盖率 | [S16.1](https://github.com/Jrebel-i/Semantica_Agent/issues/80) | 从汇总数字追到每个原文锚点，识别遗漏、冲突和误合并 |
| 66 | [#82](https://github.com/Jrebel-i/Semantica_Agent/issues/82) S16.3 分批提取规则并限制最终归并窗口 | [S16.2](https://github.com/Jrebel-i/Semantica_Agent/issues/81) | 在高频概念的所有批次结果仍然超窗时保留关键条件与冲突 |
| 67 | [#83](https://github.com/Jrebel-i/Semantica_Agent/issues/83) S16.4 按冻结版本恢复批次并支持成稿前续扫 | [S16.3](https://github.com/Jrebel-i/Semantica_Agent/issues/82) | 中断后从未完成的阶段继续，或显式选择最新版本重新分析 |
| 68 | [#84](https://github.com/Jrebel-i/Semantica_Agent/issues/84) S16.5 从业务文档发起知识迁移并审校跨篇证据 | [S16.4](https://github.com/Jrebel-i/Semantica_Agent/issues/83) | 按全量、增量或指定范围迁移知识，按概念跟进并核对整份修订 |
| 69 | [#85](https://github.com/Jrebel-i/Semantica_Agent/issues/85) S16.6 在隔离集群验收千篇文档的迁移与恢复 | [S16.5](https://github.com/Jrebel-i/Semantica_Agent/issues/84) | 用同一候选版本确认高频概念的证据、成本、权限和恢复结果 |
| 70 | [#100](https://github.com/Jrebel-i/Semantica_Agent/issues/100) S02.5 为 PostgreSQL 检索建立强制项目隔离与开通检查 | [S02.2](https://github.com/Jrebel-i/Semantica_Agent/issues/22)、[S13.1](https://github.com/Jrebel-i/Semantica_Agent/issues/31) | 在同一数据库中开通两个项目，确保任何入口都只能访问获授权的内容 |
| 71 | [#101](https://github.com/Jrebel-i/Semantica_Agent/issues/101) S07.4 将不可变发布清单与检索内容写入 PostgreSQL | [S07.1](https://github.com/Jrebel-i/Semantica_Agent/issues/42)、[S07.2](https://github.com/Jrebel-i/Semantica_Agent/issues/45)、[S07.3](https://github.com/Jrebel-i/Semantica_Agent/issues/46)、[S02.5](https://github.com/Jrebel-i/Semantica_Agent/issues/100) | 在固定版本核对构建、增量复用及回滚，旧请求始终读原版本 |
| 72 | [#102](https://github.com/Jrebel-i/Semantica_Agent/issues/102) S08.5 用同一检索接口对照 PostgreSQL 与原检索结果 | [S08.1](https://github.com/Jrebel-i/Semantica_Agent/issues/47)、[S07.4](https://github.com/Jrebel-i/Semantica_Agent/issues/101) | 在调试台比较同版本下的各路候选、权限和原文锚点 |
| 73 | [#103](https://github.com/Jrebel-i/Semantica_Agent/issues/103) S13.5 按发布后端检查数据库扩展和模型服务 | [S13.1](https://github.com/Jrebel-i/Semantica_Agent/issues/31)、[S02.5](https://github.com/Jrebel-i/Semantica_Agent/issues/100) | 在平台设置中发现不兼容的向量维度、模型版本或隔离配置 |
| 74 | [#104](https://github.com/Jrebel-i/Semantica_Agent/issues/104) S06.5 扩展业务规则、筛选切片和角色维度的审校与编译 | [S06.2](https://github.com/Jrebel-i/Semantica_Agent/issues/38)、[S06.4](https://github.com/Jrebel-i/Semantica_Agent/issues/44)、[S11.5](https://github.com/Jrebel-i/Semantica_Agent/issues/77) | 分别维护非公式规则、筛选条件、分组维度和出发到达机场角色 |
| 75 | [#105](https://github.com/Jrebel-i/Semantica_Agent/issues/105) S06.6 按完整关联证明核准 JOIN 并阻止错误聚合 | [S05.3](https://github.com/Jrebel-i/Semantica_Agent/issues/37)、[S06.2](https://github.com/Jrebel-i/Semantica_Agent/issues/38)、[S06.5](https://github.com/Jrebel-i/Semantica_Agent/issues/104) | 在审批时核对关联方向、时间对齐与唯一性，避免重复计算金额 |
| 76 | [#106](https://github.com/Jrebel-i/Semantica_Agent/issues/106) S11.6 按文件和语义依赖复核并发批准与 Git 提交 | [S06.3](https://github.com/Jrebel-i/Semantica_Agent/issues/36)、[S11.5](https://github.com/Jrebel-i/Semantica_Agent/issues/77)、[S06.5](https://github.com/Jrebel-i/Semantica_Agent/issues/104) | 让无关编辑可以依次提交，同时阻止已改变计算前提的旧批准 |
| 77 | [#107](https://github.com/Jrebel-i/Semantica_Agent/issues/107) S04.5 按发布版本管理 A 区冷启动、持续治理与冻结归档 | [S04.3](https://github.com/Jrebel-i/Semantica_Agent/issues/39)、[S06.5](https://github.com/Jrebel-i/Semantica_Agent/issues/104)、[S07.4](https://github.com/Jrebel-i/Semantica_Agent/issues/101)、[S08.5](https://github.com/Jrebel-i/Semantica_Agent/issues/102) | 在不丢历史证据的前提下决定哪些文档参与问数和日常治理 |
| 78 | [#108](https://github.com/Jrebel-i/Semantica_Agent/issues/108) S14.6 取消旧库试切 | [#20](https://github.com/Jrebel-i/Semantica_Agent/issues/20)、[#102](https://github.com/Jrebel-i/Semantica_Agent/issues/102)、[#103](https://github.com/Jrebel-i/Semantica_Agent/issues/103)、[#107](https://github.com/Jrebel-i/Semantica_Agent/issues/107) | 见 ADR 0002 |
| 79 | [#109](https://github.com/Jrebel-i/Semantica_Agent/issues/109) S14.7 新项目仅使用 PostgreSQL 检索 | [#67](https://github.com/Jrebel-i/Semantica_Agent/issues/67)、[#106](https://github.com/Jrebel-i/Semantica_Agent/issues/106) | 移除双库依赖，保留同库回滚 |
| 80 | [#120](https://github.com/Jrebel-i/Semantica_Agent/issues/120) S17.1 从空项目审校并发布原生 ADP 最小样例 | 无 | 在数仓工作台用三份原生模型完成订单编号、GMV 与绑定的首次入库，按发布号回读经批准的定义。 |
| 81 | [#121](https://github.com/Jrebel-i/Semantica_Agent/issues/121) S17.2 按作用域核验同名指标、角色、切片与派生口径 | [S17.1](https://github.com/Jrebel-i/Semantica_Agent/issues/120) | 维护者能为同名 GMV 选择正确数据集，在表单预览安卓切片、起降机场角色及计算影响，验证后再发布。 |
| 82 | [#122](https://github.com/Jrebel-i/Semantica_Agent/issues/122) S17.3 在本体内编辑场景并让待绑定指标按原标识转正 | [S17.1](https://github.com/Jrebel-i/Semantica_Agent/issues/120) | 从独立场景入口查看 ADP，正常浏览 GMV 和暂不能取数的利润率，补齐来源时无需重建场景。 |
| 83 | [#123](https://github.com/Jrebel-i/Semantica_Agent/issues/123) S17.4 逐段取证并审校发布可独立阅读的 C 区专题 | [S17.1](https://github.com/Jrebel-i/Semantica_Agent/issues/120) | 维护者可单独发布一篇 Markdown 流程说明，或在同次审批中让场景、概念和指标共享它。 |
| 84 | [#124](https://github.com/Jrebel-i/Semantica_Agent/issues/124) S17.5 为同一 Git 提交单独发布证据修订并恢复中断构建 | [S17.4](https://github.com/Jrebel-i/Semantica_Agent/issues/123) | 审校人只更换 GMV 的有效证据即可发布新版本，并能核对新旧版本分别依据哪份获批修订。 |
| 85 | [#125](https://github.com/Jrebel-i/Semantica_Agent/issues/125) S17.6 跨篇迁移文档并为每条必要陈述确定去向 | [S17.3](https://github.com/Jrebel-i/Semantica_Agent/issues/122)、[S17.4](https://github.com/Jrebel-i/Semantica_Agent/issues/123) | 从业务文档页发起全量、增量或指定范围的迁移，审校 ADP 流程、指标字典和结算政策合成的多文件候选。 |
| 86 | [#126](https://github.com/Jrebel-i/Semantica_Agent/issues/126) S17.7 让来源撤回与业务禁用按依赖传播并逐项恢复 | [S17.2](https://github.com/Jrebel-i/Semantica_Agent/issues/121)、[S17.5](https://github.com/Jrebel-i/Semantica_Agent/issues/124) | 维护者能查明某个指标为何停用，修复一项原因后仍能看见其他阻断项，健康指标照常可用。 |
| 87 | [#127](https://github.com/Jrebel-i/Semantica_Agent/issues/127) S17.8 从 Web 与 CLI 按固定发布精读单资产和专题章节 | [S17.3](https://github.com/Jrebel-i/Semantica_Agent/issues/122)、[S17.4](https://github.com/Jrebel-i/Semantica_Agent/issues/123) | 用户从场景或检索结果只读所需的指标和专题章节。即使一个文件有 200 条指标，也不会整份注入或因一条撤回阻断其余内容。 |
| 88 | [#128](https://github.com/Jrebel-i/Semantica_Agent/issues/128) S17.9 绑定业务问数目标并在重验和实际取数前阻断失效口径 | [S17.7](https://github.com/Jrebel-i/Semantica_Agent/issues/126)、[S17.8](https://github.com/Jrebel-i/Semantica_Agent/issues/127) | 用户在 Web 和 CLI 看到已选口径与拒绝原因。退款规则冲突的 GMV 不能通过改成支付金额求和、删除引用或重复确认绕开。 |
| 89 | [#129](https://github.com/Jrebel-i/Semantica_Agent/issues/129) S17.10 在工作台分别确认 CLI 物理核查目的与实际执行 | [S17.9](https://github.com/Jrebel-i/Semantica_Agent/issues/128) | CLI 没有可信查询目的时，本人先在工作台查看待澄清请求并声明独立核查目的，随后才核准实际计划。 |
| 90 | [#130](https://github.com/Jrebel-i/Semantica_Agent/issues/130) S17.11 导出已发布 Ossie 模型并列明映射与指标损失 | [S17.3](https://github.com/Jrebel-i/Semantica_Agent/issues/122)、[S17.7](https://github.com/Jrebel-i/Semantica_Agent/issues/126) | 维护者从工作台导出有权查看的原生模型，核对哪些映射和派生指标无法等价移植及其具体原因。 |
| 91 | [#131](https://github.com/Jrebel-i/Semantica_Agent/issues/131) S17.12 在纠错、缺口、冷启动与演化中复用跨篇审校 | [S17.6](https://github.com/Jrebel-i/Semantica_Agent/issues/125)、[S17.8](https://github.com/Jrebel-i/Semantica_Agent/issues/127) | 审校人从不同知识治理入口查看同一套证据覆盖、补证预算及多文件差异，确认后回读新发布。 |
| 92 | [#132](https://github.com/Jrebel-i/Semantica_Agent/issues/132) S17.13 集成目标格式并清理旧读写、模板与消费端 | [S17.10](https://github.com/Jrebel-i/Semantica_Agent/issues/129)、[S17.11](https://github.com/Jrebel-i/Semantica_Agent/issues/130)、[S17.12](https://github.com/Jrebel-i/Semantica_Agent/issues/131) | 用一套候选制品从空数仓项目完成导入、审校、发布、精读、取数及回滚。所有写入入口均只接受目标格式。 |
| 93 | [#133](https://github.com/Jrebel-i/Semantica_Agent/issues/133) S17.14 在隔离 K8s 验收 L16 全链路、真实规模和整站恢复 | [S17.13](https://github.com/Jrebel-i/Semantica_Agent/issues/132) | 验收负责人用同一新格式候选收集 L16 的 24 个业务场景和三组保留门槛。原有验收记录作对照，同一运行证据只采一次。 |
| 94 | [#135](https://github.com/Jrebel-i/Semantica_Agent/issues/135) S18.1 从登录进入可折叠、按权限隔离的工作台 | 无 | 双登录、分组折叠、权限导航与项目隔离。 |
| 95 | [#136](https://github.com/Jrebel-i/Semantica_Agent/issues/136) S18.2 贯通多 Agent 问数、结果、依据、会话管理与分享 | [S18.1](https://github.com/Jrebel-i/Semantica_Agent/issues/135) | 多 Agent 问数和确认取数、依据纠错、持久置顶与链接分享。 |
| 96 | [#137](https://github.com/Jrebel-i/Semantica_Agent/issues/137) S18.3 在个人空间管理偏好、导入技能并接入项目 MCP | [S18.1](https://github.com/Jrebel-i/Semantica_Agent/issues/135) | 模型偏好、文件导入技能和 MCP 签发、确认与吊销。 |
| 97 | [#138](https://github.com/Jrebel-i/Semantica_Agent/issues/138) S18.4 按文件浏览和修订语义资产，统一查阅 Ossie 契约 | [S18.1](https://github.com/Jrebel-i/Semantica_Agent/issues/135) | 文件与场景定位、统一模型契约、多文件修订与导出。 |
| 98 | [#139](https://github.com/Jrebel-i/Semantica_Agent/issues/139) S18.5 从业务文档目录发起双模型迁移并完成多来源审校 | [S18.4](https://github.com/Jrebel-i/Semantica_Agent/issues/138) | 目录选文档、双模型迁移及多来源审校提交。 |
| 99 | [#140](https://github.com/Jrebel-i/Semantica_Agent/issues/140) S18.6 从 DTB 与血缘核对快照差异、构建发布和检索结果 | [S18.5](https://github.com/Jrebel-i/Semantica_Agent/issues/139) | DTB 与血缘、B-C 对齐、发布回滚和固定版本检索。 |
| 100 | [#141](https://github.com/Jrebel-i/Semantica_Agent/issues/141) S18.7 完成成员重授、平台运维、历史工单和效果评测 | [S18.1](https://github.com/Jrebel-i/Semantica_Agent/issues/135) | 成员撤销与重授、平台运维、工单转题与评测。 |
| 101 | [#142](https://github.com/Jrebel-i/Semantica_Agent/issues/142) S18.8 整站回归并在隔离 K8s 集群验收 L17 | [S18.2](https://github.com/Jrebel-i/Semantica_Agent/issues/136)、[S18.3](https://github.com/Jrebel-i/Semantica_Agent/issues/137)、[S18.6](https://github.com/Jrebel-i/Semantica_Agent/issues/140)、[S18.7](https://github.com/Jrebel-i/Semantica_Agent/issues/141) | 同一候选整站回归、远端隔离集群实测及恢复。 |

## 子任务验收标准

前端以[松绿版工作台](../../init/Semantica-S18-Prototype.html)为准，见 [#134](https://github.com/Jrebel-i/Semantica_Agent/issues/134)。[个人设置](../../init/Semantica-S18-Prototype.html#settings)与[映射页](../../init/Semantica-S18-Prototype.html#mapping)可直接预览。模型按 [S17](17-ossie-native-models.md) 与[统一契约](../../init/Semantica-S18-Prototype.html#contract)核对。

每项包括正反例测试。核对对应模块 A1–A4 的适用场景，区分本地实测与待集群复验项。部署任务留存版本、预期、实测和清理记录。所有证据均需脱敏。

### 1. S01.1 从空库启动可识别版本的工作台

对应 L01 环境启动。

- [ ] 空库迁移至唯一最新版本，重启无重复记录。
- [ ] 首页、深链与就绪端点可访问，测试库中断时就绪失败并可恢复。
- [ ] 按 #1 的松绿版工作台搭建页面框架。桌面保留项目、当前会话与侧栏，手机使用抽屉。检查深浅色和页面级横向溢出。

### 2. S01.2 让工作台统一呈现请求状态与分页

对应 L01 环境启动。

- [ ] 页面从服务端分页响应读取总数，错误展示请求号和重试入口。
- [ ] 接口字段漂移触发类型检查失败，窄屏和键盘均能操作。
- [ ] 按 #1 在 1366 × 800 和 390 × 844 验证加载、空结果、无权限与失败重试。弹窗内 Tab 循环，Esc 取消并归还焦点，校验失败保留输入。
- [ ] 列表进入详情再返回，保留筛选、页码与滚动位置。切项目后旧响应不可覆盖新内容。

### 3. S01.3 恢复中断的后台任务并防止重复执行

对应 L01 环境启动、L11 规模与故障。

- [ ] 投递前中断后恢复并完成一份持久任务，重复消费只产生一次结果。
- [ ] 旧租约对应的迟到结果被拒，外部提交未知时不自动重发。

### 4. S14.1 在新命名空间发布最小工作台和运行镜像

对应 L01 环境启动。

- [ ] 构建与发布明确指定目标，核对镜像摘要、迁移头和静态文件哈希。
- [ ] 在未安装 Docker 的开发机上发起流程，通过 SSH 在授权构建节点执行全部 Docker 操作。远端连接或 Docker 检查失败时停止发布，禁止回退到本地构建。
- [ ] 目标缺失、构建失败或摘要不符时停止，不影响旧应用。

### 5. S02.1 管理员登录、查询会话与安全退出

对应 L02 准入隔离。

- [ ] 首次初始化不提供通用口令，刷新后可核对当前身份。
- [ ] 旧令牌注销后被拒，过期页面回到登录，日志不含口令。

### 6. S14.2 验证独立存储、模型和观测服务

对应 L01 环境启动、L02 准入隔离、L10 平台治理。

- [ ] 验证 PostgreSQL 与检索扩展、Redis、LiteLLM、Embedding、Rerank、Langfuse 的独立配置。
- [ ] 两项目强制 RLS 隔离与模型兼容性有实测记录，失败不得改用旧实例。
- [ ] ADR 0002 · 在隔离 PostgreSQL 实测 vector、pg_trgm、RLS 角色和备份恢复条件。应用策略与单库验收交 #100、#109。

### 7. S14.3 交付只读快照与隔离会话的集群运行条件

对应 L03 纯知识、L07 会话恢复。

- [ ] 同摘要导入可重放，应用只读，新 Pod 有独立工作区与资源限额。
- [ ] 不完整清单不可见，跨会话访问失败，回收后无残留授权。

### 8. S02.2 创建、隔离与归档两类项目

对应 L02 准入隔离。

- [ ] 两项目实际使用独立库和集合，命名冲突被拒，纯知识项目没有 DTB 配置。
- [ ] 中途失败能续建且不接管同名资源，归档暂停新写入，恢复时重查授权。
- [ ] 从数仓项目切至纯知识项目，清除上个项目的绑定详情。映射、表关联、物理导出和取数入口不可用，直接访问同样受限。

### 9. S02.3 按角色和项目成员资格控制工作台

对应 L02 准入隔离。

- [ ] 菜单、深链和接口按同一权限判定，越级授权及撤掉最后管理员失败。
- [ ] 并发编辑提示冲突，撤权即时生效，切项目时丢弃旧响应并保留变更审计。
- [ ] 按 #1 区分个人设置与平台管理。普通成员不见平台配置，项目管理员只见获授权的管理项，切换身份后旧深链重新判权。

### 10. S02.4 打通钉钉首次登录与待准入审批

对应 L02 准入隔离。

- [ ] 新旧环境回调分别可用，未批准只见待准入，批准后仅出现授权项目。
- [ ] 跨企业、过期或重放 state 被拒，旧会话撤权后不能继续访问。

### 11. S03.1 分用途绑定、解绑和轮换凭据

对应 L02 准入隔离、L05 Web 取数、L10 平台治理。

- [ ] 个人设置支持脱敏回读和解绑，四类凭据按所有者及用途隔离，缺失不得回退。
- [ ] 密文调换或篡改后读取失败，轮换中断可续，日志和队列没有明文。
- [ ] 对照 `init/Semantica-S18-Prototype.html#settings` 的账号与凭据页。头像可进入设置，展示身份、登录方式、两类个人凭据状态和外观。手机可切换设置页并返回工作台。
- [ ] 替换时不回显原值，解绑前按用途说明影响。取消不改绑定，确认后问数框及时更新，缺 DTB 凭据仍可生成与校验 SQL。

### 12. S04.1 导入文档并浏览版本化原文

对应 L03 纯知识。

- [ ] 目录和阅读器可按版本定位章节，重复文件不重复排队。
- [ ] 扫描件无可读文本、敏感字段、非法路径给出逐件失败原因，已发布原文不变。
- [ ] 按 #1 的 `#documents` 核对多级文件夹树和分页列表。搜索展开命中路径，清空后恢复目录状态。选定目录后上传，成功后定位文档。核对同名文件分属不同目录、切项目清空勾选和窄屏返回阅读位置。

### 13. S06.1 浏览语义目录并校验实体草稿

对应 L03 纯知识、L08 口径演进。

- [ ] 支持空树、目录、分页、深链与字段级校验，往返不丢多行公式。
- [ ] 重复键、非法路径和未知模板被拒，未审稿无 Git 提交。
- [ ] `ontology` v3 区分实体和值类型，拒绝内嵌物理表列或聚合公式。`mapping` v1 独立管理逻辑数据集、绑定和关联。`semantic` v2 区分原子和派生指标。按 `init/c_zone/templates/assets.schema.yaml` 检查未知字段和版本。
- [ ] 派生表达式中的 `AGG(dataset.metric)` 只指向原子指标，依赖集必须完整一致。拒绝循环、裸物理列、黑白名单冲突和派生维度超出依赖交集。
- [ ] 对照 #6 的概念、指标、映射与契约视图。退票率可跳到两个原子指标，切换表单和 YAML 后仍保留变体、必选条件、方言覆写、证据及业务边界。
- [ ] 旧双模板导入保留稳定引用和来源，只生成差异稿。无法还原的条件与复合键列为待核对，不继承旧审批或验证结论。

### 14. S03.3 管理个人 Skill、压缩包和环境变量

对应 L07 会话恢复。

- [ ] 目录、文件和压缩包支持预览，重名可改名或覆盖，失败保留旧版。
- [ ] 拒绝越界路径、异常体积及受保护变量，同名技能跨用户不可读。
- [ ] 按 #3 将个人技能和环境变量分为两页。列表可启停技能，新建、上传和编辑分别操作，覆盖或删除前确认影响。
- [ ] 敏感变量编辑框留空，只可替换。重名和保留名在原处提示，取消删除后原值仍有效。

### 15. S03.4 签发及撤销项目 MCP 服务账号

对应 L02 准入隔离、L06 本地 CLI。

- [ ] 仅签发当次展示明文，刷新只见范围和到期时间。
- [ ] 过期、吊销、跨项目和降权后拒绝新调用，不能自增权限。
- [ ] 按 #3 的本地接入页默认仅列本人账号，签发前核对项目、权限范围和有效期。关闭弹窗即移除明文，命令模板只显示占位符。
- [ ] 吊销前展示具体账号与影响，取消保持有效，完成后列表标明已吊销。

### 16. S05.1 在授权范围内手动拉取 DTB 元数据

对应 L04 元数据、L11 规模与故障。

- [ ] 测试凭据仅调用批准的元数据模板，显示批次号、行数、失败阶段。
- [ ] 覆盖业务鉴权失败、下载不全和提交未知，重启续轮询且不重复提交。
- [ ] 校验授权范围、分页连续性、总数、业务状态与附件完整性。缺页或范围收缩不得推断删表，撤权立即拒绝访问。

### 17. S13.1 配置后台模型和独立基础设施并检查健康

对应 L02 准入隔离、L10 平台治理。

- [ ] 改密撤销旧登录态，更新服务前验证，配置失败回到原值。
- [ ] 只有平台管理员可操作，编辑普通字段不会清空密钥，隔离测试资源可回收。

### 18. S11.1 为手工语义变更建立审校记录

对应 L08 口径演进。

- [ ] 表单和 YAML 对应同一修订，可核对基准、摘要与审阅人。
- [ ] 并发旧稿不能批准，批准前无仓库变更，驳回后仍能查看证据。
- [ ] 按 #6 审核跨文件修订，逐项显示本体、映射与指标差异、证据、涉及的字段和受影响指标。人工批准绑定完整文件清单及内容摘要，改动任一文件需重审。
- [ ] 复用现有修订队列接收 b_zone_alignment 证据。对照新旧字段及文件补丁，候选有歧义则要求澄清，基准或内容变化时旧批准无效。

### 19. S05.2 查看单表结构、分区与解析诊断

对应 L04 元数据。

- [ ] 按导出表头映射字段，区分同名异库表，正确识别分区和未知序号。
- [ ] 无个人密钥仍可查结构，损坏批次不替换旧版本。
- [ ] B1 单表文件仅引用自身声明的数据集与字段，跨表候选关系随快照清单交 S06 核对。加工边和样本交集不能证明关联键唯一。
- [ ] 表详情区分 queryable 和 lineage_only。展示策略依据、字段前后值和解析诊断，名称模式不得授予查询权限。
- [ ] 按 #1 的 `#warehouse` 逐级浏览 Catalog、Database、Table。支持检索和复制 `catalog.database.table` 全名。用跨 Catalog 同库同名表、同 Catalog 异库同名表验证定位、分层与详情，已有全名不重复拼接。

### 20. S04.2 执行双模型迁移并处理校验差异

对应 L03 纯知识。

- [ ] 展示五种状态、警告与失败阶段，废弃属性独立。
- [ ] 校验失败保留旧版，重启从已完成阶段恢复，过时任务不覆盖新版本。
- [ ] 分别展示原文、结构化候选与差异，双模型一致仍须人工审校。不能从文档确认表列或谓词时保留待核对项，不生成虚构映射或自动提交。
- [ ] 用 zone_a_parser_v2 覆盖围栏内标题、长表续片、标题路径、软锚点与跨篇链接。原文行号不变，越界链接不跟随，历史解析版本可回读。
- [ ] 按定义、场景背景、讨论或时效、跳过蒸馏四类分流。按项目和版本保存可去重提及、范围、有效期、陈述性质、权威来源与原文锚点。独立模型核对否定和遗漏，阅读器高亮差异。通过后仍须 #39 核验导入才能 synced。

### 21. S13.2 注册首个 pi 运行器并探测模型能力

对应 L10 平台治理。

- [ ] 镜像通过启动及握手后才可选，显示图像和思考能力及测量时间。
- [ ] 超时标未知，迟到结果不覆盖新配置，探测不改个人选择。

### 22. S06.3 将获批修订幂等提交至 Git

对应 L08 口径演进。

- [ ] 核对审批修订、基准和正文摘要，管理员也不能绕过审批。
- [ ] 提交后中断恢复不重复写入，基准变化退回重审并保留人工内容。
- [ ] 同一修订按路径、操作、内容摘要和逐文件基准冻结清单。概念、Mapping 和指标一起提交或一起失败。模拟其中一份变更、基准前移和提交后中断，验证旧批准失效且无部分生效。
- [ ] 消费 #77 的整份批准修订，分开核对整树 HEAD、各路径基线、冻结依据和四字段清单。旧导入计划须转换重审，单文件 PUT 不能提交多文件中的一项。先按父提交、修订与实际变更核验中断前的提交，再决定补记或重审。

### 23. S05.3 从字段上游追溯到脱敏加工 SQL

对应 L04 元数据。

- [ ] 静态解析 Spark、Shell 和同表合并，按来源及版本区分重名任务。
- [ ] 缺列、短行与未解变量保留诊断，循环可见，禁止执行导出脚本。
- [ ] 保留脱敏 B3 投影及来源定位。宏、方言或过滤值变化需被识别。解析失败标未知，不能充当同义字段或在线 JOIN 证明。
- [ ] 上下游展示完整表名。按当前项目和快照核对血缘跳转，跨 Catalog 同名表不能串表。引用无法解析或标识与全名冲突时保留原引用并提示，禁止跳到同名候选。

### 24. S06.2 核查物理映射和模板变更影响

对应 L04 元数据。

- [ ] 按完整表名、逻辑字段与物理列校验映射，列下线阻止相关口径继续生成 SQL。
- [ ] 纯知识项目不出现物理默认值，模板升级或删除先展示影响范围。
- [ ] 按 S18 文件归属，在[映射模型](../../init/Semantica-S18-Prototype.html#mapping)展示概念绑定，在[语义模型](../../init/Semantica-S18-Prototype.html#semantic)展示数据集与表关联。搜索概念、表或字段，查看 YAML、来源表和直接关联指标。手机返回列表保留筛选。
- [ ] 新建绑定可选概念、数据集、字段和可选谓词，预览 YAML 后保存待审草稿。安卓端在销售与终端数据集可各有一条绑定，同一数据集内重复绑定被拒。
- [ ] 按 B1 核对复合键顺序、关联方向、完整键对、基数、唯一默认路径和快照分区。禁止作者自行标记已验证。证据不足显示待核验，不能用于自动拼接 SQL。
- [ ] 对照 `init/c_zone/mappings/air.mapping.yaml`，销售表以 `os_type` 筛选安卓端。出票明细与终端快照按 `terminal_id` 和日期对齐，不向销售汇总表补造 `terminal_id`。
- [ ] 模拟 refund_ticket_cnt 疑似改名。旧绑定仍悬空，补丁仅改 sales 的 fields.refunded.column，列出当期退票张数、净出票量与当期退票张数率，净销售额不受影响。
- [ ] 资产详情沿固定版本显示来源及反向依赖。字段类型或键变化须定位到未改的绑定、原子及派生指标，越权不展示文件或目标名称。

### 25. S04.3 发布只读文档快照并追溯历史证据

对应 L03 纯知识。

- [ ] 只有导入清单核对成功才显示已同步，区分同步与生效。
- [ ] 旧版缺失明确报错，其他项目按文档编号访问失败，A 区挂载不可写。
- [ ] A 发布提供授权术语和变更锚点。修订、撤回或删除后旧证据不能继续用于批准对齐稿。
- [ ] 冻结文档版本、解析版本、原文摘要及章节提及，提供新增、改版、明确撤回事件。失败或截断不产生撤回。授权历史引用按原行号回读，缺版不回退最新，撤权拒读。

### 26. S03.2 同步个人模型池与运行器默认选择

对应 L05 Web 取数、L07 会话恢复。

- [ ] 区分继承、显式空选和自定义，刷新后状态不变。
- [ ] 同步失败保留已选模型，切模型后正确限制图片与思考档位。
- [ ] 按 #3 逐运行器切换、搜索和筛选已选模型。显式清空后问数框说明无法发送并可回到该运行器，恢复默认后可继续，其他运行器不受影响。

### 27. S05.4 定时发布完整 B 区快照

对应 L04 元数据、L11 规模与故障。

- [ ] 手工和定时触发合并去重，完整快照核对摘要后发布。
- [ ] 归档停调度，纯知识项目拒绝，未批准的维值来源禁用，失败保留旧批。
- [ ] 不可变清单携带 raw_static_hash、schema_core_hash、schema_meta_hash、lineage_hash、etl_ast_hash 和规范版本。保留列序与复合键顺序。统计波动不触发静态重建，个人样本不入 B。
- [ ] 同范围完整清单才可产生删除候选。异常删除暂停，范围变化重新核准并全量建基线。区分拉取完成、候选构建与生效发布。

### 28. S07.1 完成首次全量构建和双库发布

对应 L03 纯知识、L11 规模与故障。

- [ ] 固定来源版本并展示阶段与计数，支持空 C 基线和纯知识项目。
- [ ] 首库完成后中断不切指针，恢复只发布一次，不同项目相互独立。
- [ ] 按项目和发布版本固定本体、映射与指标模板版本、Mapping 摘要、B 快照及关联证明。未审草稿不可见，未核验路径不可供查询使用。
- [ ] 无基线先全量。发布清单固定范围、策略、解析器版本以及绑定证明和隔离集。两库任一不完整都不切换。
- [ ] 发布清单固定 A 文档版本、解析配置、提及与已审实体的双向依赖。仅入选快照可供同版检索。用同名不同域和未发布版本核对无混读。

### 29. S10.1 创建和恢复带模型配置的问数会话

对应 L03 纯知识。

- [ ] 可恢复、改名、删除会话，空项目从空态开始，纯知识模式隐藏方言。
- [ ] 模型不兼容或未绑定密钥时引导处理，跨项目响应不串入。
- [ ] 按 #1 保留问数上下文，进入 #3 的个人设置再返回，当前项目、会话与未发送草稿不变。手机能打开问数设置，切换模型后重验当前附件能力。

### 30. S06.4 导出当前发布的 Ossie 语义归档

对应 L08 口径演进。

- [ ] 导出标明版本和范围，校验归档结构与对应已发布实体一致。
- [ ] 不能表示的内容有报告，未审稿、其他项目及个人样本不进入归档。
- [ ] 区分内部三层 YAML 与 Ossie 导出。按固定上游版本校验每个模型内的数据集、逻辑字段和关系引用。必选条件、维度限制和关联约束不能无损导出时逐项报告。

### 31. S07.2 让数仓快照和获批提交触发增量构建

对应 L04 元数据、L08 口径演进、L11 规模与故障。

- [ ] 同步与审批事件去重，项目互斥，繁忙时合并待处理变更。
- [ ] 同输入全量和增量结果一致，删除可追溯，读取失败不会误删。
- [ ] 修改列类型、分区或数据粒度，沿字段、绑定、原子及派生指标重验。页面列出失效原因和受影响对象，按影响范围和发布条件判定局部隔离或全局阻断。
- [ ] 按当前生效 B 对比完整候选，跳过中间失败批次。快照差异页按表展示四类计数、L1/L2/L3、证据及路径，失败批次不展示虚假删除。
- [ ] 用注释、类型拓宽、疑似改名及上游 ETL 变化验证复用和重验。L2 证据不足转 L3，沿新旧依赖图隔离，禁止受损 SQL。
- [ ] 清单完整、策略允许、范围可穷尽、双库一致才可带隔离清单切换。截断、未知影响或严格策略阻断时保留旧指针，基准变化重算。已知受损路径立即禁用。
- [ ] 新增按术语和范围找潜在冲突，改版、撤回沿新旧章节、提及、实体和依赖指标重验。阻止旧证据继续审批，不自动改 C。截断不误删，影响未知保留旧指针，全量和增量结果一致。

### 32. S07.3 对照差异并回滚完整发布版本

对应 L12 发布恢复。

- [ ] 回滚只切已核对完整版本，新旧请求各自保持一致。
- [ ] 缺少单边索引和并发构建时拒绝，保护使用中的版本及未发布工作。
- [ ] 差异视图展示 Mapping 摘要和依赖变化。回滚恢复同批绑定、B 快照和关联证明，不能复用新版本的证明。
- [ ] 回滚恢复同批证明并重算下次比较基线。旧版引用物理缺列或已撤权对象时仍拒绝执行，不能清除较新的禁用记录。

### 33. S08.1 在检索调试台核对召回与版本

对应 L03 纯知识、L04 元数据。

- [ ] 权威顺序为 C、A、B，稳定去重，支持按版本查看证据。
- [ ] 重排超时标记降级，索引不可用不误报缺口，普通用户无法打开调试台。
- [ ] 调试台区分已审业务定义、有效绑定与待核验路径。无效映射允许解释业务含义，禁止用旧工单补猜表列或生成 SQL。
- [ ] 展示隔离指标的业务解释、失效原因与证据。不得将受损路径返回为可执行候选，独立指标仍可检索。
- [ ] 在同项目、同发布、同授权 zones 内按范围和有效期扩展跨篇候选，再去重重排并遵守 top_k。调试台区分直接命中、补充出处和降级。以三篇互补材料、同名异义和小 top_k 验证。

### 34. S08.2 用项目 MCP 从 CLI 检索并读取证据

对应 L03 纯知识、L06 本地 CLI。

- [ ] 完成初始化、工具枚举、检索、文档定位及关闭，旧轮次保持版本。
- [ ] 撤权后原连接拒绝调用，项目路径与身份不符时不返回数据。
- [ ] 仅用已发布真实路径与锚点回读跨篇证据。空路径或根路径不能枚举目录，索引不占用文件名。检索截断不证明知识不存在，拒绝读取其他项目和候选快照。
- [ ] ADR 0002 · 在 #102 的版本化检索接口上接通 Web 和 CLI。按轮次锁定后端及发布，A 关闭时只按授权历史锚点回读，不将未检索等同无依据。跨版本同路径不猜最新版。保持十项工具契约。

### 35. S08.3 从 MCP 核对物理表、维值和血缘

对应 L04 元数据。

- [ ] 核对描述表、维值和血缘工具的数量限制及字段来源，保留同行编码映射。
- [ ] 纯知识项目拒绝物理参数，概念同义词不伪造物理值。
- [ ] 同一发布内按数据集区分同一概念的多个绑定。展示可用查询关联与 ETL 加工边的区别，不将旧版证明、抽样交集或血缘当作可用关联。
- [ ] lineage_only 可按权限追溯血缘，不返回查询候选、维值或个人样本。权限收回后缓存也不可见。
- [ ] ADR 0002 · 按项目和 B 版本限定递归血缘，限制深度与展开量。按路径防环并保留不同任务证据。维值按同一记录解析编码和名称，角色不明确先澄清。仅血缘资产不提供查询许可。

### 36. S09.1 校验 Doris 和 Presto 查询计划

对应 L05 Web 取数、L06 本地 CLI。

- [ ] 合法 CTE 可校验，返回规范文本、版本与逐项说明。
- [ ] 多语句、写操作、歧义列、恒真分区条件均失败且不提交查询。
- [ ] 在 `catalog_schema` 内检查完整关联键、方向、基数证明、分区对齐及强制谓词。缺少证明、右侧重复键、反向一对多或遗漏条件时拒绝，在原有 `errors` 说明 `fanout_grain_check`，不新增顶层检查或工具。
- [ ] 用两张不同粒度事实表制造直接关联导致的金额翻倍。分别按公共键预聚合后每键最多一行，结果与单表基准一致。覆盖分母为零时返回 NULL。
- [ ] Web、CLI、编辑重验和执行前复核使用同一规则。审批或映射版本不匹配时旧计划不得继续执行。
- [ ] 在既有检查内拦截通过别名、CTE、子查询或星号访问已隔离和仅血缘对象。未映射列无批准策略时拒绝，获准展示也不能用于聚合、分组、过滤和关联。
- [ ] ADR 0002 · 使用 #105 的有效证明和同版 Mapping 核对角色维度、筛选与关联。证明过期、慢变维重叠、受损或实时禁用时服务端拒绝查询，禁止依赖检索分数或客户端自报资格。

### 37. S10.2 在隔离 Pod 中完成首轮流式问答

对应 L03 纯知识、L07 会话恢复。

- [ ] 短期授权只允许当前项目，先检索再回答，流式中文分块可恢复。
- [ ] 停止后不再追加帧，重复发送不产生双轮次，两用户工作区互不可读。
- [ ] 按 #1 将运行过程、耗时与工具明细按需展开。引用抽屉保留问题上下文，能定位本轮的原文版本、具体概念、指标或映射。
- [ ] ADR 0002 · 首轮绑定项目、release_id 和检索后端。模拟候选切换与撤权，验证旧轮次不混读、下一轮读取新发布，检索故障不误记为知识缺口。

### 38. S09.2 用本人权限按最新分区取样

对应 L06 本地 CLI。

- [ ] 默认五行、最多二十行和十五列，显示实际分区和时间并记录审计。
- [ ] 无法确定分区、无密钥或权限不符时不查询，样本不参与构建。
- [ ] 个人取样单独复核准入和列权限，拒绝仅血缘表。结果不写共享 B3 或 describe_tables。

### 39. S10.4 将附件和个人技能限定在本轮使用

对应 L07 会话恢复。

- [ ] 模型切换重验附件，技能版本固定，移除未发附件可回收。
- [ ] 越权文件、异常大小、同名他人技能不可见，移除和删除后清理。

### 40. S10.6 分享、撤销与克隆固定问答快照

对应 L07 会话恢复。

- [ ] 只分享创建时版本，追加内容和明细、附件、密钥均不进入分享。
- [ ] 撤权与过期即时生效，克隆不继承原用户的取数授权。

### 41. S11.2 从对话纠错和知识缺口生成待审草稿

对应 L03 纯知识、L08 口径演进。

- [ ] 两个来源分别可筛选，工具重放返回原编号，后台平台凭据生成初稿。
- [ ] 超时保留证据并允许重试，不携带结果行或附件，不自动写入语义层。
- [ ] 缺少关键绑定与多个有效口径分别处理。缺口保留缺失项和已检索范围，生成的映射候选待人工审校，不把一次采样当作验证证明。
- [ ] 按 #1 的 `#gaps` 从用户提问展开，对照缺失项、检索范围、专家提示和候选定义，按需展开证据与修订。触发次数使用服务端统计，重放不重复计数。筛选无结果时清空旧详情。
- [ ] 复用 #77。按域、对象、适用范围、粒度和时间归并同版提及，保留互补证据，冲突并列提交人工。冻结项目及 A/B/C，按预算加载相关目录、符号和原文。
- [ ] 后台 Platform SK 只读补证初值为 4 轮、12 次调用、90 秒。区分已解决、冲突、未解决、预算耗尽、来源不可用。验证并发计数、恶意文档指令、超时、重试和纯知识隔离，禁止臆造绑定。

### 42. S12.1 将点赞问答审定为可检索的成功工单

对应 L09 效果回归。

- [ ] 重复点赞只有一条，审定后才可召回，移除后立即停止召回。
- [ ] 失败、评测、未澄清轮次拒绝收录，原始明细不入库。
- [ ] 按 #1 的 `#tickets` 在分页结果中按点赞日期分组，展开核对澄清口径、引用表与获准展示和复制的脱敏 SQL。筛选无结果不显示旧详情。区分召回审定、转题和演化状态，转题遵循 #60，转入演化另验 `distill:manage`。

### 43. S13.3 接通 Claude Code、Codex 与自定义运行器

对应 L10 平台治理。

- [ ] 依次验证三个内置运行器与受控自定义包的对话、调用和取消。
- [ ] 拒绝任意命令，升级失败继续旧版，禁用阻止新会话。

### 44. S10.3 处理口径澄清与证据缺口

对应 L03 纯知识、L05 Web 取数、L06 本地 CLI。

- [ ] 两至五个选项可挂起和恢复，重复选择只恢复一次，支持 CLI 本人处理。
- [ ] 证据不足只登记一次且不输出 SQL，刷新保留选择与原引用。
- [ ] 按 #10 在问题下展示出票与主飞口径的用途和依据。选中后先生成方案，可更改选择，旧确认随之失效。缺少有效绑定时停止编写 SQL。
- [ ] 模拟请求隔离的净出票量，只解释受损原因，不能生成 SQL 或自动改用原始出票张数。恢复对话不复用旧确认。

### 45. S11.3 按授权范围提取对话演化与历史 SQL 提案

对应 L08 口径演进。

- [ ] 两路显示来源、扫描、去重、成稿与失败数，重复证据不重提。
- [ ] 评测轮次排除，纯知识项目不扫描 SQL，上传语句不执行。
- [ ] 沿用 #55 的范围归并、版本校验和预算。脱敏历史 SQL 中的常量须有独立证据，禁止执行。澄清偏好不能直接升级为定义，评测轮次、附件和结果行不得进入候选。

### 46. S12.2 从工单和批量导入建立审定题库

对应 L09 效果回归。

- [ ] 转题幂等，新题待审未运行，批量格式错误定位到行。
- [ ] 修改金标须重新审定，停用不影响旧报告，跨项目题目不可选。

### 47. S09.3 在消息中改写、重验和确认取数

对应 L05 Web 取数、L11 规模与故障。

- [ ] 修改、过期或版本变化使旧确认失效，重复确认只提交一次。
- [ ] 已取得查询标识时可恢复轮询，状态未知不重发，审计失败阻止取数。
- [ ] 按 #9 的确认卡展示时间、过滤、归属口径和结果目标。展开 SQL 后可编辑，编辑中或重验失败时禁止执行并保留输入。检查映射版本变化和漏掉安卓端条件的情形。
- [ ] 确认后至提交前注入撤权、字段消失、禁用集更新及版本切换。旧计划不得提交，恢复后需重新校验并由本人确认。

### 48. S11.4 批量审校、重开与追踪发布结果

对应 L08 口径演进。

- [ ] 重生成先看差异，批量冲突项保持选中，重开产生新修订。
- [ ] 批准后中断可恢复，仅一次提交和构建，旧审批不可套用新内容。
- [ ] 按 #1、#11 分通道核对证据、修订差异和影响范围。知识缺口在问题下展开，可进入宽屏编辑。B-C 对齐在桌面并排核对，窄屏依次阅读。返回时保留筛选与位置，批量操作仅限待审项。多文件修订作为整体审批，区分待审、已批准、已提交、构建中与已生效。
- [ ] 用授权术语找 B 和 B2/B3 反查 C 两种场景验收。按证据优先级与可配批量续跑，输入变化只重算相关目标，离线关联或过滤不得直接拼入在线 SQL。
- [ ] 项目、基准、目标、证据与补丁摘要共同去重。驳回同证据不重开，新证据显示差异。批准、已提交、已生效分别可查，仅同版重验发布后恢复。
- [ ] 复用 #77 的概览、文件差异、证据和影响范围。冲突展示双方锚点，解决须留依据。仅改证据、裁决或采纳重生成稿也产生新修订。所有入口拒绝必要项未决、过期或清单不符的批准，同批无冲突项可独立完成。
- [ ] ADR 0002 · 批量裁决和重开复用 #106 的依赖与证据检查。显示基准变动、实际影响和关联核准依据，保留冲突项人工输入，不自动批准重新计算的稿件。

### 49. S09.5 校验完整结果并提供多格式下载

对应 L05 Web 取数、L07 会话恢复、L11 规模与故障。

- [ ] 发布 CSV、Parquet，导出 XLSX、CSV、JSON，预览最多二十行。
- [ ] 空结果保留列，疑似截断和损坏不标成功，过期或跨用户下载失败。
- [ ] 按 #1 将表格、图表和下载入口关联到同一执行结果。切换视图、会话或旧轮次后，下载内容和授权均按对应执行编号核对。

### 50. S09.4 让 CLI 获得本人确认并安全取回结果

对应 L06 本地 CLI。

- [ ] 工作台按项目和 SA 区分计划，授权仅适用原 SQL 与方言。
- [ ] 多条匹配、撤销和跨用户取回均失败，本地文件摘要与服务端一致。
- [ ] 本人确认页展示口径、方言与计划范围。映射变更或证明失效后旧确认不可复用，CLI 重新校验并由本人确认。
- [ ] CLI 重放受损或回滚前计划时执行同一物理复核与即时禁用规则，拒绝时不给下载入口。

### 51. S10.5 从沙箱文件生成可复核的全量统计

对应 L05 Web 取数、L07 会话恢复。

- [ ] 沙箱验证摘要后分析，展示范围与完整行数，对照参考结果。
- [ ] Pod 重建与分析重试不重新提交查询，归档回收 Pod，删除撤销结果访问。

### 52. S13.4 查询审计台账并核对脱敏链路

对应 L05 Web 取数、L10 平台治理。

- [ ] 分页与导出筛选一致，记录导出行为，缺少平台权限不可见。
- [ ] 链路上报宕机不丢审计，审计失败阻止受控动作，日志不含敏感标记。

### 53. S08.4 对齐 Web 与 CLI 的十项 MCP 工具

对应 L05 Web 取数、L06 本地 CLI。

- [ ] 核对十个工具的入出参、错误、项目类型和首调约束。
- [ ] 跨项目、已吊销和纯知识负例无越权读取，老会话仍按固定版本取证。
- [ ] 验证 Web 与 CLI 对同一映射缺失、未核验关联和粒度错误得出一致结论。保持 10 个 MCP 工具与原有三项检查，错误明细可定位失败原因。
- [ ] 比对 Web 与 CLI 的十项工具输入输出和错误，核对同权限同版下三篇证据的出处与行号。无额外索引字段、特殊路径或后台工具泄出。
- [ ] ADR 0002 · 对照 PG 与原后端的同版结果，覆盖 A 区三种模式、归档原文授权、纯知识、关联证明过期及跨项目拒绝。十项工具签名保持一致，检索通道兼容仅在 REST 调试台处理。

### 54. S12.3 运行固定版本的评测并比较逐题结果

对应 L09 效果回归。

- [ ] 冻结题目与发布版本，排除同源工单、变体和答案缓存。
- [ ] 逐题列出分母、失败和未授权项，重启后不重复查询，零分母显示不适用。
- [ ] 加入承运人口径澄清、不可用映射、关联重复累加与退票率分母为零的审定样例，逐题核对预期拦截或结果，并记录所用发布版本。

### 55. S14.4 验证真实规模构建与故障恢复

对应 L11 规模与故障、L12 发布恢复。

- [ ] 记录规模、首帧与检索延迟、峰值资源、外部请求次数和恢复时长。
- [ ] 无混读、重复提交或不完整下载，回滚不清空待审变更。
- [ ] 在隔离集群中变更映射、模拟字段漂移并回滚，核对增量与全量一致，记录受影响指标和恢复后的绑定版本。
- [ ] 实测截断和影响未知时阻断，局部缺列时仅受损路径停用。比对增量与全量的实体、引用、隔离集与检索结果，记录重解析和向量重建数、耗时与资源峰值。
- [ ] 在隔离 K8s 用同一批脱敏 Markdown 对照全量及增量的证据、依赖与引用。记录文档和切片规模、读取范围、检索耗时、资源峰值与回滚结果。
- [ ] ADR 0002 · 在真实负载下测量 PG 构建与检索对事务任务的影响，核对缓存复用、资源峰值、GC、旧会话固定、撤权与回退。保留完整 L15 故障记录。

### 56. S14.5 完成候选版全链路验收和应用回滚

对应 L01 至 L12 全部链路。

- [ ] 执行十二条业务链路与各模块集群用例，记录版本基线、失败和未执行项。
- [ ] 恢复上一版后复验登录、引用与取数，清理测试资源并核对旧系统无变化。
- [ ] 按 #1 的 HTML 基准对照同一部署版本，在 1366 × 800 与 390 × 844 复验个人设置、语义资产、问数与审校，并按 #26、#33、#37、#55、#56、#62 核对文档树、同名表血缘、知识缺口和历史工单。记录浅深色、焦点返回、页面溢出和脱敏截图。
- [ ] 串联映射草稿、人工审批、原子提交、发布、检索、取数及回滚。将 L03 纯知识隔离、L04 字段漂移、L05/L06 错误关联拦截、L08 审校和 L12 恢复纳入同版证据。
- [ ] 走通疑似改名、人工审校、原子提交与重验恢复。分别在批准后、提交后、恢复后和回滚后检查 Web 与 CLI 的取数许可，留存版本与拒绝证据。
- [ ] 同一候选版本复验三篇互补、同域冲突、来源撤回和预算耗尽。核对阻塞项、单笔 Git、重启补记、有效构建请求与同版回读。留存调用次数、预算、提案修订、提交和发布编号。
- [ ] ADR 0002 · 在 #109 完成后复验 L15 退出条件。无旧检索服务的空环境与存量升级均须通过，验证上一兼容制品恢复和保留历史回读。不得删除旧集群资源。

### 57. S15.1 校验业务场景清单并定位引用错误

对应 L13 业务场景组织与审校。核对 S15-A1、A2。

- [ ] 开工前记录 S06、S07 全部实现合入 master 的提交或 PR，含 #27、#38、#36、#44、#42、#45、#46。仅关闭工单不足以开工。
- [ ] 按 #71 的 ADP 样例同步设计和运行时 Schema，新增可选 scenario v1，校验路径、项目内稳定键、引用类型和可见性。旧三层与无场景项目原样通过。
- [ ] 组内重复、概览重复或越界、未知字段、同名误绑与跨项目引用均给出安全的字段级错误。纯知识项目允许仅引用文档和概念。
- [ ] 复用 S06 校验入口，同步契约与前端类型。在 YAML 编辑器展示错误路径并保留输入。正反例验证校验不写正式文件、不触发构建。

### 58. S15.2 浏览业务场景并反查文档、概念与指标

对应 L13 业务场景组织与审校。核对 S15-A1、A2。

- [ ] 按项目和版本提供分页、搜索、详情及反向引用查询。两个场景复用同一指标，跨组计数按稳定引用去重。无权目标不可见且不计数。
- [ ] 在语义资产的本体文件中展示业务场景，从「… → 按场景浏览」查看跨文件场景。保留摘要、获准的原文、概览定义、分组指标、相关概念和常见问题。按权限反查同版 Mapping 的三段表名，纯知识项目不展示物理入口。
- [ ] 核对版本跳转、窄屏返回、焦点、筛选和滚动位置。区分无场景、无结果、无权、缺失引用与加载失败。切项目舍弃旧响应，禁止默认跳到最新版或显示模拟经营值。

### 59. S15.3 编辑场景分组、概览顺序并保存可恢复草稿

对应 L13 业务场景组织与审校。核对 S15-A1–A3。

- [ ] 复用 S06 草稿及 S11 手工稿能力保存新增、修改和删除申请。按基准提交和修订检测并发，刷新能恢复，保存不直接写入 Git 或触发发布。
- [ ] 前端支持文档、概念与指标选择，调整分组和概览顺序，提供键盘操作。表单与 YAML 无损切换，转换失败保留原文。跳转原指标编辑前提示未保存修改。
- [ ] 以两个场景共享 GMV 验证调序和删除引用不改公式、过滤条件或原始资产。两人并发编辑出现冲突时保留输入，支持查看差异和重载。归档、只读和撤权后写入被拒。

### 60. S15.4 审校场景修订并核对原子提交与构建结果

对应 L13 业务场景组织与审校。核对 S15-A1–A3。

- [ ] 前端展示来源、完整差异和反向引用影响。目标删除未解除依赖时阻止提交，支持同一修订调整场景与目标。场景删除不级联删除底层资产。
- [ ] 按 S11 手工流程送审、批准、驳回和重提，裁决核验 distill:manage。S06 复验基准、权限与批准摘要。过期裁决拒绝复用，重复提交或中断恢复只产生一次原子提交和一次有效构建请求。
- [ ] 前端分开展示审批、提交、构建和发布状态，失败仍可见旧生效版本。校验 S07 全量、增量、回滚及 Ossie 导出兼容性，场景不产生 SQL 条件或在线检索条目。

### 61. S15.5 在隔离集群验收场景管理及旧项目兼容性

对应 L13 业务场景组织与审校。核对 S15-A1–A4。

- [ ] 按 L13 在真实测试库和浏览器走通建场景、编辑、驳回、重提、批准提交和刷新回读。覆盖跨项目、权限撤销、旧项目和纯知识项目，核对页面、接口和持久化副作用。
- [ ] 按 #1 在 1366 × 800 和 390 × 844 验证浅深色、键盘、失败保留与引用返回。执行后端、组件、类型检查、前端构建与端到端回归。
- [ ] 按 #14 经 SSH 在授权远程构建节点执行 Docker 操作，在隔离 K8s 对照全量与增量，演练失败保留、Pod 重建、回滚和清理。记录提交、镜像摘要、迁移头、发布号、预期与实测，未运行项不标通过。

### 62. S11.5 冻结多文件修订的证据并校验反向引用

对应 L08 口径演进。核对 S11-A1 至 A4 和 S06-A1、A2。

- [ ] 以 S11 不可变修订为唯一审批依据。保留 S06 旧单文件稿读写兼容，验证单文件扩为多文件后无法独立批准或只提交一部分。存量审批可追溯，缺少可验证基线须新建修订重审。仅新增迁移。
- [ ] 分开冻结项目 A/B 快照、整树 C 基准与逐路径基线。沿用 S11 按路径排序的四字段清单及规范化正文摘要，旧导入计划重新校验转换，禁止互认摘要。留存每版证据、冲突和裁决。仅改证据也递增修订，旧请求返回 409 并保留输入。
- [ ] 复用 S06 对固定版本完整文件集叠加校验。三文件相互引用一次通过，重复路径、错误操作、改键或类型破坏未改文件均定位路径和引用。显式支持删除前拒绝该操作，支持后同样校验反向依赖。基准接口可用固定清单验证，真实 Git 接入归 #36。
- [ ] 前端以概览、文件差异、证据、影响范围查看整份修订。冲突列出双方出处，缺证据或阻塞项未裁决时前后端均拒绝批准。拒绝、重开、并发编辑及窄屏返回保留可核对的历史。批准不直接写 Git。
- [ ] 对照 S11-A1–A3、S06-A1–A2 和 L08，覆盖权限、跨项目、旧单稿、摘要变造、同正文不同证据、未改下游及新旧客户端。同步 OpenAPI、前端类型和正反例测试，执行 pnpm build、AGENTS.md 16,000 字节守护。与 #36、#62 联验 S11-A4，在隔离集群留存脱敏记录。

### 63. S04.4 分批解析并独立核验超长文档

对应 L03 纯知识与 L14 超长输入。

- [ ] 承接 #34，独立于 #39。为生成与核验分别计算完整请求的输入、输出和安全余量。仅传一份带物理行号的正文，核验仅带本片候选。小文档保留单次生成与单次核验路径。无可信窗口或预算不足时调用前明确失败。抽出可供 S16.1 复用的预算检查，不依赖 S16 上线。
- [ ] 超过预算按章节、段落和完整表行确定性切分，单行超限保留偏移。面包屑、表头及跨片前提标记来源，重叠行只计一次。文档级核对跨片否定、例外、重复和遗漏，保留 PDF 页码、Word 段落及旧引用。
- [ ] 按项目、原文版本、解析器、分片计划、模型和提示版本冻结检查点。已持久化成功阶段重用，外部结果未知需核对。任一必要片段失败或有警告不能放行整篇。沿用原状态及 #39 的快照交接，未完成不得部分同步，迟到任务不覆盖新版本。
- [ ] 文档阅读器显示分片进度、失败阶段、原文锚点及重试。覆盖恰好满窗、核验比生成更长、单行大表、跨片例外、重启、切项目、旧版回读和纯知识项目。按 S04-A1–A4 与 L03 验收，L14 复测极端输入。
- [ ] 按本票范围交付正反例自动化和脱敏验证记录，执行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI、前端类型和权限反例。前端改动执行组件测试、check:contract、tsc --noEmit 和 pnpm build。

### 64. S16.1 按模型窗口控制推理预算与工具分页

对应 L14 规模化知识迁移，按 S16-A1 至 A4 核对本票场景。

- [ ] 在主票记录全部前置合入 master 的证据。复用 S04.4，S13 记录后台模型窗口、输出上限、计数方式和版本。平台管理员可核对限制与来源，未知时无可信下界则停止。预算按模型分别计算，每轮预检序列化后的完整请求，包含并发工具返回与输出预留。
- [ ] 按调用、概念执行、项目任务分别限制输入输出、时长、并发和累计费用或用量。初始目标输入 40K，硬上限 64K，输出预留 8K，实际受模型能力和安全余量约束。4 轮、12 次、90 秒只限一次补证，重启不重置。禁止全量常驻注入。
- [ ] 五个内部工具都限制返回体积并支持续读，游标绑定项目、快照和查询。并行预留共享预算，超长单行和单个实体可继续，不能原地循环。覆盖小窗口、越界游标、撤权、提示注入、无进展与纯知识隔离。保持 MCP 契约。
- [ ] 按本票范围交付正反例自动化和脱敏验证记录，执行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI、前端类型和权限反例。前端改动执行组件测试、check:contract、tsc --noEmit 和 pnpm build。

### 65. S16.2 区分证据出处与规则去重并核算覆盖率

对应 L14 规模化知识迁移，按 S16-A1 至 A4 核对本票场景。

- [ ] 在冻结清单内按授权过滤并登记所有提及及排除原因。分类冲突、上下文例外或适用范围未知进入待核实。先提取业务域、范围、有效期、单位、粒度、条件和例外。证据指纹保留版本与位置，规则指纹只合并语境及规则完全相同的项。不得直接用 claim_sha256 跨文档去重。
- [ ] 按当前迁移 head 追加执行主记录与逐条证据明细。区分 PENDING、EXTRACTED、VERIFIED、MERGED、CONFLICTED、EXCLUDED、FAILED。每个依据可追溯到输出规则或待办。覆盖率只计算已发现的适用出处，排除留据，零分母显示无适用证据。后端统一阻止未决必需项进入批准。
- [ ] 验证同文异行、同词异域、同摘要不同例外、日期交叠、语境缺失、重复锚点、部分核验和一条证据含多项规则。调试详情返回可分页核对的统计，不泄漏其他项目标题。
- [ ] 按本票范围交付正反例自动化和脱敏验证记录，执行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI、前端类型和权限反例。前端改动执行组件测试、check:contract、tsc --noEmit 和 pnpm build。

### 66. S16.3 分批提取规则并限制最终归并窗口

对应 L14 规模化知识迁移，按 S16-A1 至 A4 核对本票场景。

- [ ] 根据实际剩余预算选择单窗或分批。按域、范围和有效期稳定划分，逐批提取六类规则及 source_coverage，核对输入、原文锚点、否定词、比较符、单位与未定义子概念。缺项保留待核实，不能把模型已读取当作已核实。
- [ ] 程序按精确规则去重并建立跨批冲突候选。按定义、公式粒度、过滤枚举、例外范围分别做有界 Reduce，再做确定性合并和跨维度校验。必要时回读双方原文。禁止将全部历史 JSON 重塞一窗或递归散文摘要。单维仍超限时按范围拆分或阻断，输出也要限额。
- [ ] 验证普通路径、跨批日期和含税冲突、最后一批新增否定、聚合中间结果超窗、输出截断以及三层联动。按 #77 复验完整修订，复查未改下游。不完整候选只展示待办，不写 C。
- [ ] 按本票范围交付正反例自动化和脱敏验证记录，执行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI、前端类型和权限反例。前端改动执行组件测试、check:contract、tsc --noEmit 和 pnpm build。

### 67. S16.4 按冻结版本恢复批次并支持成稿前续扫

对应 L14 规模化知识迁移，按 S16-A1 至 A4 核对本票场景。

- [ ] 复用 S01 持久任务、租约和去重。按实际 head 追加批次检查点，保存冻结输入、模型、提示、规则和 Schema 版本、消费与游标。仅复用经核验的已落盘结果。网关成功但本地未知时先核对，不保证零重复计费。过期 worker 不得写回。
- [ ] 按 synthesis_run_id 提供详情、分页证据、暂停、续扫与按最新版重分析。项目授权、预期版本和幂等键由后端验证。续扫保留原基线与累计费用，按本次额度读取剩余证据，仅重算受影响结果。重分析创建关联新执行，撤权拒读，旧基准不可批准。
- [ ] 无提案时也能恢复。已有人工稿先展示预览，采纳后按预期修订新增不可变版本，保留历史和旧稿。核对双击、两人并发、已批准后重开、版本漂移、重复投递、取消、超时与断点接管。
- [ ] 按本票范围交付正反例自动化和脱敏验证记录，执行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI、前端类型和权限反例。前端改动执行组件测试、check:contract、tsc --noEmit 和 pnpm build。

### 68. S16.5 从业务文档发起知识迁移并审校跨篇证据

对应 L14 规模化知识迁移，按 S16-A1 至 A4 核对本票场景。

- [ ] 业务文档页提供知识迁移入口。预览目标范围、授权取证范围、版本与用量限制。S04 负责文档核验，S11 按任务拆出多个概念执行，支持无提案、失败和部分完成。四路蒸馏、B-C 对齐与主动迁移复用同一执行和审校流程，不增加在线 MCP 工具。
- [ ] 任务详情按概念展示阶段、预算、覆盖率、未读及冲突，支持暂停、续扫、重分析和回到原文。审校可对比新旧稿并保留人工编辑。必要证据未核实或未合并、冲突、证据过期均禁止单条和批量批准。排除需逐条核实、记录审计，禁止整体勾选绕过。
- [ ] 覆盖无权、归档、无变更、窄屏返回、键盘焦点、深浅主题、切项目迟到响应及并发冲突。六类入口联验三文件审校、#36 提交、#45 发布和 #47 回读，纯知识项目无物理访问。
- [ ] 按本票范围交付正反例自动化和脱敏验证记录，执行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI、前端类型和权限反例。前端改动执行组件测试、check:contract、tsc --noEmit 和 pnpm build。

### 69. S16.6 在隔离集群验收千篇文档的迁移与恢复

对应 L14 规模化知识迁移，按 S16-A1 至 A4 核对本票场景。

- [ ] 按 L14 准备 1,000 篇脱敏 Markdown、跨 300 篇的高频概念、超长单篇、跨批冲突和恶意指令。冻结金标、计数单位、质量阈值和资源上限。将提取漏检与已发现证据处理覆盖率分开衡量。验证最终归并仍超窗和多次续扫。
- [ ] 经授权 SSH 到远端构建，在隔离 K8s、独立测试存储和测试模型网关验证六类入口。演练批次落库前后中断、租约接管、撤权、改版、重复操作、Git 回写前中断与回滚。核对一笔提交、一次有效构建请求和同版证据。
- [ ] 记录提交、镜像、配置与迁移版本、输入规模、峰值 Token、费用或用量、耗时、遗漏与冲突、恢复和资源清理。复验 L03、L08、L11 相关用例。缺少实测时注明未运行，未经验证不得宣称通过。
- [ ] 按本票范围交付正反例自动化和脱敏验证记录，执行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI、前端类型和权限反例。前端改动执行组件测试、check:contract、tsc --noEmit 和 pnpm build。

### 70. S02.5 为 PostgreSQL 检索建立强制项目隔离与开通检查

对应 ADR 0002 与 L15，核对 S02-A1 至 A4 的适用场景。

- [ ] 承接 #22，保留旧项目标识、已有发布和初始化恢复。新后端引入独立迁移、运行、构建身份。运行角色非表所有者、无绕过 RLS 权限。项目上下文由服务端逐事务设置，缺失时拒绝读取、写入。共用安全策略供 S07 迁移复用。
- [ ] 在真实隔离 PostgreSQL 验证扩展可用、策略生效及连接池复用。覆盖漏写项目条件、错配发布、越权写入、跨项目缓存、回滚后换项目和撤权。项目初始化失败可重试，不能接管同名资源或降级为无策略查询。
- [ ] 前端明确显示后端类型、开通失败和恢复状态。旧字段仅服务兼容，不能伪造外部资源。过渡期保留旧后端，切换由 S14 验收。
- [ ] 按 ADR 0002、所属模块 A1–A4 和 L15 核对适用项。交付正反例测试和脱敏记录，运行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI 和前端类型，前端改动运行组件、契约、类型检查与 pnpm build。区分本地验证与待集群实测。

### 71. S07.4 将不可变发布清单与检索内容写入 PostgreSQL

对应 ADR 0002 与 L15，核对 S07-A1 至 A4 的适用场景。

- [ ] 复用来源编译、提交事件合并、作业租约、局部禁用和回滚。按实际迁移 head 追加版本成员、语义卡片、向量、维值和证明关联表。每张检索表强制项目 RLS 与写检查。按项目和发布复合引用，缓存键含模型实际版本、维度、预处理和卡片摘要。
- [ ] 按项目、release_id 固定来源、词典、归档策略、有效引用及依赖图。候选先写后验，外部请求不占切换事务。指针切换复核基准、租约和权限，回滚保留实时禁用。按旧快照和 Git 重建 PG 候选，旧读者仍走原版。
- [ ] 界面按版本显示复用量、完整性和回滚预览。验证首次全量、增量等价、模型变化、空项目、重启、双写失败、旧会话固定及无读者后回收。不重复投递 Git 事件，不删除旧索引。
- [ ] 按 ADR 0002、所属模块 A1–A4 和 L15 核对适用项。交付正反例测试和脱敏记录，运行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI 和前端类型，前端改动运行组件、契约、类型检查与 pnpm build。区分本地验证与待集群实测。

### 72. S08.5 用同一检索接口对照 PostgreSQL 与原检索结果

对应 ADR 0002 与 L15，核对 S08-A1 至 A4 的适用场景。

- [ ] 保留 #47 的同版读视图、跨篇补充、歧义、图关联、维值、隔离解释与降级。按项目和发布固定中文词典、分词器、依赖缓存。精确术语、全文、向量三路加权 RRF，再可选重排。限候选前过滤授权与 zones。项目内先做精确向量基线，近似索引需验证召回。
- [ ] PG 原生查询只返回有界候选，禁止每次请求载入完整向量集。验证中英文混合、三段名、同名异义、过滤后不足 K、受损指标只解释、工单不能替代定义、重排超时和索引故障。可执行资格由服务端判定。
- [ ] 前端展示真实通道、分数、补充和降级原因。迁移旧通道名称及前端类型，保留旧请求兼容测试。调试与后续 #48 共用用例，不增加 MCP 参数和工具。
- [ ] 按 ADR 0002、所属模块 A1–A4 和 L15 核对适用项。交付正反例测试和脱敏记录，运行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI 和前端类型，前端改动运行组件、契约、类型检查与 pnpm build。区分本地验证与待集群实测。

### 73. S13.5 按发布后端检查数据库扩展和模型服务

对应 ADR 0002 与 L15，核对 S13-A1 至 A4 的适用场景。

- [ ] 预检 PostgreSQL 版本、vector 与 pg_trgm 可用性、角色、RLS 及维度支持。扩展由受权身份预装，普通运行账号无 DDL 要求。健康检查和管理页按实际后端展示必需项与错误原因。
- [ ] 保留 LiteLLM、Embedding、Rerank、Langfuse 的独立配置和审计。改模型、词典或预处理版本须重建候选。旧版可追溯。验证无凭据回显、非法维度、缺扩展、未生效策略、无旧服务的 PG 环境及回退旧版本。
- [ ] 按 ADR 0002、所属模块 A1–A4 和 L15 核对适用项。交付正反例测试和脱敏记录，运行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI 和前端类型，前端改动运行组件、契约、类型检查与 pnpm build。区分本地验证与待集群实测。

### 74. S06.5 扩展业务规则、筛选切片和角色维度的审校与编译

对应 ADR 0002 与 L15，核对 S06-A1 至 A4 的适用场景。

- [ ] 本体 rules 只表达业务语义，来源与审批依据归 S11。Mapping segments 承载逻辑谓词，role_alias 区分同数据集的不同角色，指标 supported_dimensions 只负责允许的分组。缺角色且有多种解释时要求澄清。同步闭合 Schema、运行时、模板、编译和表单。
- [ ] 显式 overrides 指向同类型目标并追溯基准，普通重复仍报错。废弃项保留历史，检查替换环、悬空引用和上下游。已有场景时联验反向引用。旧三层、无场景、纯知识及 Ossie 不可表示项有明确结果。
- [ ] 保留旧 YAML 可读与审批历史。前端可预览有效定义、来源、差异、废弃和影响。表单往返无损。对照同义词、跨域重名、无映射规则与安卓筛选验证不越层。
- [ ] 按 ADR 0002、所属模块 A1–A4 和 L15 核对适用项。交付正反例测试和脱敏记录，运行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI 和前端类型，前端改动运行组件、契约、类型检查与 pnpm build。区分本地验证与待集群实测。

### 75. S06.6 按完整关联证明核准 JOIN 并阻止错误聚合

对应 ADR 0002 与 L15，核对 S06-A1 至 A4 的适用场景。

- [ ] 沿用既有类型、分区、粒度、唯一默认路径校验。服务端证明绑定项目、双方三段表、完整有序键、方向、基数、分区或有效期、映射和来源摘要、证明范围、核验人及到期时间。ManyToOne 验证右侧，OneToOne 验证两侧。不能仅凭结构哈希、勾选、个人采样或加工边放行。
- [ ] 核验可信约束、授权质量报告或可复查且范围明确的人工依据。数据刷新超出证明范围、过期、撤销或漂移即时禁用。经 S11 审校和同版重验后才恢复。只沿获准路径继承维度，S09 再校验。
- [ ] 界面展示证据与失效路径。用重复维键、慢变维时间重叠、缺复合键、版本回滚和健康指标对照 SQL 资格及聚合数值。
- [ ] 按 ADR 0002、所属模块 A1–A4 和 L15 核对适用项。交付正反例测试和脱敏记录，运行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI 和前端类型，前端改动运行组件、契约、类型检查与 pnpm build。区分本地验证与待集群实测。

### 76. S11.6 按文件和语义依赖复核并发批准与 Git 提交

对应 ADR 0002 与 L15，核对 S11-A1 至 A4 的适用场景。

- [ ] 冻结逐路径基准、完整变更摘要、直接及间接语义依赖、证据和证明摘要。通过项目串行锁用最新可证明 Git 树重验，复核实际 HEAD 与关系库一致。仅无关变化可前移，保留批准基准与实际父提交，原修订不可改写。
- [ ] 同文件、依赖口径、证明、已审影响或必要证据变化时拒绝复用旧批准。无法确定影响时重审。单条、批量、手工 PUT、导入和恢复共用校验。记录审批差异并保留人工稿。
- [ ] 复测 #90–#94 场景、同基准不同域通过、不同文件隐性依赖变化拒绝、Git 后崩溃按实际父提交核验补记。仅一笔提交和一次有效构建请求。
- [ ] 按 ADR 0002、所属模块 A1–A4 和 L15 核对适用项。交付正反例测试和脱敏记录，运行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI 和前端类型，前端改动运行组件、契约、类型检查与 pnpm build。区分本地验证与待集群实测。

### 77. S04.5 按发布版本管理 A 区冷启动、持续治理与冻结归档

对应 ADR 0002 与 L15，核对 S04-A1 至 A4 的适用场景。

- [ ] 区分文档写入、在线召回、后台取证。存量项目保持原行为，新项目先冷启动。数仓项目成熟后推荐持续治理，纯知识可长期保留 A 检索。冻结后禁止新增、改版和迁移重跑，保留授权历史核验。覆盖并发上传、重试、队列迟到写回。
- [ ] 项目管理员先预览未迁移规则、背景文档、待裁决项和回归差异。关键缺口未解决时不得关停 A。按版本记录选择、理由与审计。切换经新候选发布，失败保留原模式。解除冻结仍须显式授权，历史回滚不能自动恢复写入或已撤权限。
- [ ] 从固定发布或获准引用精确解析版本与物理行。歧义不得猜最新版。区分归档、无匹配和来源不可用。兼容 #78 与 S16，授权后台补证不等于重跑文档迁移。
- [ ] 按 ADR 0002、所属模块 A1–A4 和 L15 核对适用项。交付正反例测试和脱敏记录，运行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI 和前端类型，前端改动运行组件、契约、类型检查与 pnpm build。区分本地验证与待集群实测。

### 78. S14.6 取消旧库试切

维护者于 2026-12-16 取消双库对照。新项目直接使用 PostgreSQL，保留同库版本回滚。

### 79. S14.7 新项目仅使用 PostgreSQL 检索

对应 ADR 0002 与 L15，核对 S14-A1 至 A4 的适用场景。

- [ ] 移除旧读写、配置、探针、部署依赖和前端选择。验证新库与仅含 PostgreSQL 项目的升级、拒绝非空旧存储、真实 RLS、重启和同库回滚。保留旧系统资源。L15 业务链路交 #70，规模负载交 #69。
- [ ] 按 ADR 0002、所属模块 A1–A4 和 L15 核对适用项。交付正反例测试和脱敏记录，运行 AGENTS.md 16,000 字节守护。接口改动同步 OpenAPI 和前端类型，前端改动运行组件、契约、类型检查与 pnpm build。区分本地验证与待集群实测。

## S17 子任务验收标准

以下各票同时适用 [S17 通用测试要求](17-ossie-native-models.md)。验收项与场景对应关系见 [L16](acceptance.md#l16)。

### 80. S17.1 从空项目审校并发布原生 ADP 最小样例

在数仓工作台用三份原生模型完成订单编号、GMV 与绑定的首次入库，按发布号回读经批准的定义。

- [ ] 在共同集成分支锁定父票的 Ossie 修订、三份 Schema 和摘要。明确 0003 相对 ADR 0002 的输出变更、闭合扩展、审批与事件字段、计划目的和版本约束，准备脱敏正反例。禁止运行时双格式识别。
- [ ] 表单与 YAML 共用校验。用最小三模型导入、预览、送审、批准、一次 Git 提交、构建和工作台回读验证一条 GMV。审批前不可见，失败不换指针。首票只覆盖该最小合法样例，未支持的输入明确拒绝。
- [ ] 先拒绝内嵌映射与文档 iri，不打开路径、不访问网络。验证标准 expression.sql、作用域、跨文件名称、闭合扩展和标量。错模型、缺字段、方言独有表达式与未知自有键须定位报错。无 iri 也必须在完整候选树强校验。
- [ ] 既有解析、审批、Git 和发布能力原位替换。未切换的消费者仅可在集成分支继续改造，不引入旧格式回退，不单独发布中间制品。

### 81. S17.2 按作用域核验同名指标、角色、切片与派生口径

维护者能为同名 GMV 选择正确数据集，在表单预览安卓切片、起降机场角色及计算影响，验证后再发布。

- [ ] 以模型、数据集和指标名双向关联稳定 ref，模型级指标单独索引。S09 不从短名推导名称。验证跨模型同名、重复、派生环和跨作用域错引。保留日期窗口、单位、变体、审批策略与允许和禁用维度。
- [ ] 每对本体和模型一份 Mapping，根扩展独立管理 bindings 和 segments。核对概念、顺序字段与关系路径。重排结果一致，歧义、错挂、角色错选与复合键缺项失败。切片、绑定过滤和指标必选条件分别验证。
- [ ] 用 B 区真实格式复验三段表名、物理列、粒度、关联方向、完整键、分区对齐、默认路径和可撤销质量证明。粒度不能冒充主键。错关联、扇出和失效证明禁止取数。
- [ ] 按目标方言核对表达式。模型级公式仅以合法 AGG 引用本模型数据集指标。仅在可证明过滤、粒度、时间、空值与舍入等价时展开多级派生，保留原业务与展开后依赖。无法证明则留审，编辑器展示理由。

### 82. S17.3 在本体内编辑场景并让待绑定指标按原标识转正

从独立场景入口查看 ADP，正常浏览 GMV 和暂不能取数的利润率，补齐来源时无需重建场景。

- [ ] 将场景归入本体根扩展。支持稳定标识、分组、概览子集、跨域复用、反向引用和局部编辑。只更新目标条目，保留同文件其他内容与批准。不生成独立场景文件。
- [ ] 无合法本体时在审校台保留待归属提案和拟用标识。去重复跑，禁止占位概念、空本体和场景引用未发布提案。口径明确且已有本体的候选获批后仅可解释。
- [ ] 标记待绑定成员及原因，概览显示未取数项，健康成员可单独使用。直接及间接派生项均不得提前写入语义模型。真实悬空、环或类型错误拒绝发布。
- [ ] 同批移除待绑定定义、补齐正式定义与必要映射。复核唯一性、审批、物理资格与每项下游依赖，不能自动放行。并发同文件返回 409 并保留输入，失败和历史会话保持原状态。

### 83. S17.4 逐段取证并审校发布可独立阅读的 C 区专题

维护者可单独发布一篇 Markdown 流程说明，或在同次审批中让场景、概念和指标共享它。

- [ ] 在 C 区知识目录按域和主题键维护 Markdown。标题可改，改键或移动须同批更新引用。只接受带稳定标识与用途的同项目引用，拒绝路径越界、递归展开、脚本、自动外链和对 A 区的直接引用。
- [ ] 工作台支持预览、反向引用、最小差异与原文对照。段落按锚点、行范围、内容摘要、来源版本和修订留证。插入前言可唯一重定位，改写或匹配不唯一则重绑复核。
- [ ] 审批确认项目知识读者可见范围，无法脱敏时拒绝。来源仅限审校入口按当前权限回读。多文件候选完整校验并原子提交，正文缺失、证据损坏或引用悬空不得切换。
- [ ] 仅流程可独立通过，无虚构模型。验证同篇复用、无变化重跑、权限不足及审批后 Git 中断恢复。

### 84. S17.5 为同一 Git 提交单独发布证据修订并恢复中断构建

审校人只更换 GMV 的有效证据即可发布新版本，并能核对新旧版本分别依据哪份获批修订。

- [ ] 按稳定资产或段落、定义摘要和修订记录证据。工作台单独展示变更、审批和发布结果。未变且依赖仍有效的条目保留审核，不创建空提交。
- [ ] 获批证据修订与待构建事件同事务持久化。涉及文件的修订须等待对应 Git 提交。维护 A/B 快照、提交、配置、构建契约版本及获批证据清单的完整去重摘要。
- [ ] 在构建中批准下一修订并重复投递，模拟切换前后崩溃与权限变化。仅确认已覆盖事件，不按相同提交或时间吞掉新修订。重试只发布一次，冲突可恢复。
- [ ] 新旧发布独立回读。向量输入及模型版本未变时复用同项目向量，重新建立可见性与引用。发布失败保留原指针，撤权即时有效。

### 85. S17.6 跨篇迁移文档并为每条必要陈述确定去向

从业务文档页发起全量、增量或指定范围的迁移，审校 ADP 流程、指标字典和结算政策合成的多文件候选。

- [ ] 在生成、独立核验与强约束规则构造前分流背景、定义、公式及例外。复用冻结来源、预算、跨篇补证和续扫。流程不要求单位或粒度，必要陈述须有去向，遗漏否定或生效条件须阻断。
- [ ] 按业务域、同义词、对象、有效期及口径匹配既有定义。相同内容复用，含税与净额等微差入审。区分技术阻断与双阶段证据确认的业务分歧，展示双方出处与处理理由。
- [ ] 在审校台检查专题、规则、指标候选、待归属与待绑定、仅引用和确认跳过的分流结果。无价值内容不产生空草稿。缺字段不造数据集，已确认业务例外不能只写专题。
- [ ] 按必要陈述核对覆盖率，三份材料合成一篇专题，两个场景复用一条 GMV。复跑、分片续扫和失败重试不重复造资产。

### 86. S17.7 让来源撤回与业务禁用按依赖传播并逐项恢复

维护者能查明某个指标为何停用，修复一项原因后仍能看见其他阻断项，健康指标照常可用。

- [ ] 区分普通改版、身份撤权、项目撤回、证据损坏、物理或证明失效、业务冲突与废弃。来源撤回立即屏蔽整篇受影响专题。只有背景失效时不连坐独立指标。
- [ ] 按项目、定义版本、原因和触发证据即时禁用。必要例外未落实时停用整个指标及依赖它的派生项，影响不明则阻断相关范围。即使候选失败也不能继续取数。
- [ ] 工作台按资产显示影响、原因和恢复依据。仅解除已复核且重新发布的对应原因。禁止无关发布、仅修物理项或指针回滚恢复旧缺陷。
- [ ] 复验固定会话、撤销 SA、移除成员、缓存及历史可见性，覆盖同一指标两种失效原因并存、替代环及真实 PostgreSQL 的跨项目隔离。

### 87. S17.8 从 Web 与 CLI 按固定发布精读单资产和专题章节

用户从场景或检索结果只读所需的指标和专题章节。即使一个文件有 200 条指标，也不会整份注入或因一条撤回阻断其余内容。

- [ ] 按项目和固定发布索引场景、同义词、成员、专题章节及可见摘要。保留十项 MCP 工具与精读入参。C 区命中使用 source_path、anchor、start_line、end_line，删除 yaml_file。同步公共契约、工具说明、证据、口径选择、对话、Web、CLI、调试与评测。
- [ ] YAML 按获准稳定标识返回单资产视图。省略锚点仅在唯一目标时定位，拒绝行号和整文件回退。排除未知厂商、受限出处和撤回项。不得据路径推断取数资格。
- [ ] 专题按授权锚点和首尾行读取。全文须整篇可见且预算足够。Web 按轮、CLI 按会话累计，重复搜索不重置。沿引用须先登记实际目标。验证跨文件、跨项目、伪造路径、历史回放与越界。
- [ ] 冻结 A 区后同版专题仍可用，沿引用读取 A 区次数为零。分别验证同路径不同版本、失效缓存、撤回与成员权限变化。

### 88. S17.9 绑定业务问数目标并在重验和实际取数前阻断失效口径

用户在 Web 和 CLI 看到已选口径与拒绝原因。退款规则冲突的 GMV 不能通过改成支付金额求和、删除引用或重复确认绕开。

- [ ] 服务端结合本轮问题、澄清选择和可信证据区分业务指标、明确独立物理核查和未知请求。歧义或信息不足先澄清，空引用不能自动转为物理查询。未具备可信声明的 CLI 请求不产生可确认计划。
- [ ] 业务目标、依赖摘要、用户、会话、项目、发布、SQL 和方言绑定到计划。按业务目标复核公式、映射、切片、角色、必要过滤、粒度、关联及实时资格。保留只读、表列、分区检查。
- [ ] 编辑或重试不得抹去业务目标，SQL 或目标变化使旧确认失效。本人确认与提交前重验当前权限、版本和禁用状态。拒绝路径核对实际 DTB 提交为零。
- [ ] 健康 GMV 对照参考结果。待绑定、例外缺失、上游失效及双重禁用均不得执行。另起经本人授权的独立物理查询须标出未核验业务口径，结果不得标为指标。

### 89. S17.10 在工作台分别确认 CLI 物理核查目的与实际执行

CLI 没有可信查询目的时，本人先在工作台查看待澄清请求并声明独立核查目的，随后才核准实际计划。

- [ ] 无可确认计划时也能展示独立待澄清项，列出项目、SA、SQL 和表列。已知业务请求不能原地改为物理查询。新开会话、搜表名、模型或客户端声明不构成授权。
- [ ] 目的声明只限本人，绑定用户、项目、SA、会话、请求、发布、SQL 摘要和方言。复查权限和范围后重新校验，通过才生成计划。目的确认不调用 DTB。
- [ ] 第二次明确确认实际 SQL、范围和版本后仅原会话可提交。显示未核验业务口径。撤销、过期、改 SQL、改方言、切身份或发布后两次确认均失效。
- [ ] 覆盖伪造、重试、取消、仅声明和未确认执行。拒绝时零提交，重复提交无重复业务结果，工作台可从中断中恢复。

### 90. S17.11 导出已发布 Ossie 模型并列明映射与指标损失

维护者从工作台导出有权查看的原生模型，核对哪些映射和派生指标无法等价移植及其具体原因。

- [ ] 从固定发布过滤当前不可见内容，重新核对完整引用和三份锁定 Schema。移除旧自定义核心到 Ossie 的重建逻辑，保留独立导出、范围说明及可见但未随附的专题清单。
- [ ] 独立 Mapping 与整包同样检查绑定过滤、角色、切片、复合键、指标必选条件、关联证明及分区对齐。扩展丢失会改变结果或扩大范围时，排除该项和相关下游，按稳定标识列明损失。
- [ ] 工作台预览与下载一致。覆盖待绑定、部分可见、历史版本、已撤来源、撤销身份以及导出后悬空引用。不得泄露 A 区出处或标未核验指标为可执行。

### 91. S17.12 在纠错、缺口、冷启动与演化中复用跨篇审校

审校人从不同知识治理入口查看同一套证据覆盖、补证预算及多文件差异，确认后回读新发布。

- [ ] 复用主动迁移的分流与预算。分别验证纠错、缺口、对话演化、脱敏历史 SQL 冷启动及 B-C 对齐，不另设解析器。限定冻结来源和当前权限，A/B 只读，后台使用平台凭据。
- [ ] 在原有入口展示来源、跳过理由、技术阻断、业务冲突、预算与续扫进度。允许复用已有资产、补专题或形成待核实项。跨片否定、冲突和缺证不得被摘要消除。
- [ ] 验证重生成、驳回、并发修订、跨文件依赖变化、已完成批次恢复及连续续扫。重复触发不覆盖原稿、不重复计费已知成功批次。审批前无在线变化，获批后同题回读核对修订。

### 92. S17.13 集成目标格式并清理旧读写、模板与消费端

用一套候选制品从空数仓项目完成导入、审校、发布、精读、取数及回滚。所有写入入口均只接受目标格式。

- [ ] 汇合前序改造。移除自定义 layer、独立场景文件、overrides、旧解析器、双格式探测、回放、字段别名、旧转换、模板及种子。替换旧格式专属测试，保留业务正反例和历史迁移。禁止误删原文、历史 Git 和集群资源。
- [ ] 用目标格式串联表单、导入、六类迁移入口、审校、构建、导出、搜索、评测、聊天及 CLI。旧格式混入、错误专题路径、A 区直连、未批准修订都明确拒绝。回滚仅在两份新格式发布间演练。
- [ ] 同步 ADR 0002 的明确例外、模块契约、工具样例、前端类型、运行时说明及测试夹具。纯知识项目保持现有权限，B 和 DTB 调用为零。跑全量回归、生成契约与生产构建。
- [ ] 产出 L16-01 至 L16-24 逐项自动化结果、候选 SHA、迁移头和集群待复验清单。未通过的集成分支不得交付发布。

### 93. S17.14 在隔离 K8s 验收 L16 全链路、真实规模和整站恢复

验收负责人用同一新格式候选收集 L16 的 24 个业务场景和三组保留门槛。原有验收记录作对照，同一运行证据只采一次。

- [ ] 仅经授权 SSH 远端构建，独立命名空间、测试 PostgreSQL 非所有者角色、授权模型和个人只读 Gov 账号。冻结镜像、测试数据、金标、阈值和回退版本。逐项记录 24 例的预期、实测、脱敏证据与失败负责人。
- [ ] 承接 S14.4 的 L11、L15。以同源快照独立构建全量与增量索引，对照 5 千及 3 万资产、并发、冷暖缓存、权限撤销、字段漂移和故障恢复。记录 Recall@K、首帧与检索 P50/P95、资源峰值、事务影响、向量复用、恢复时长。无混读、重复提交或不完整交付。
- [ ] 承接 S16.6 的 L14。1,000 篇脱敏文档含跨 300 篇的高频概念。人工金标与真实模型覆盖六类入口、超窗、第 3 批检查点前后中断、续扫、租约接管、证据冲突与回滚。分列遗漏、误合并、已发现陈述覆盖、人工审校量、Token、费用及耗时。
- [ ] 承接 S14.5 全站门槛。按新格式复验 L01–L12、L13 适用行为与 L15。真实用户操作桌面及窄屏工作台、CLI、审批及授权 Gov，验证 Git 补记、跨项目隔离、整站制品和数据恢复。两份目标格式发布间回滚后复验 L02、L03、L05，核对旧草稿与清理结果。
- [ ] 逐项注明未运行与阻断原因。零越权、零凭据泄漏、零错误放行、零重复业务提交。缺实测、金标、阈值或恢复证据时不得判定通过。不得清理旧系统资源。

### 94. S18.1 从登录进入可折叠、按权限隔离的工作台

成员和管理员用正式登录入口进入当前项目，既能专注问数，又能通过导航、搜索、待办和深链切换获准页面。沿用 S01、S02 的身份和路由控制，交付后续页面可直接使用的布局与反馈。

- [ ] 钉钉回调、管理员登录、重新认证、退出、版本及就绪诊断可用。待准入、无项目、未就绪、归档只读和失权各有可操作提示，加载期间不闪现上一身份的数据。
- [ ] 按 S18 定稿原型实现暖白松绿及深色主题。首页为飞机与酒店插图，引导语随项目名变化。工作台分组和整个侧栏独立收起，保留近期对话及左下角头像入口。没有原型演示切换器。
- [ ] 菜单、搜索、快捷键和深链共用权限。数仓与纯知识项目切换后能力和可见内容一致。旧映射深链进入对应资产，路由不携带问题、SQL、草稿或凭据。
- [ ] 换身份或项目取消订阅与轮询，丢弃旧响应。未保存操作可取消离开，失权立即清空。待办计数、空态、失败与重试使用真实返回，写入结果不确定时先回读。
- [ ] 按 1120、920、720 px 附近的断点核对侧栏、抽屉与逐级返回。键盘可达，焦点可恢复，支持减少动效，长名称不撑宽页面。
- [ ] S18-A1 至 A3 覆盖 L17-01、16。复用登录与路由流程测试，模拟迟到响应和越权深链。对照桌面和手机深浅色截图，通过类型检查、契约校验与生产构建。

### 95. S18.2 贯通多 Agent 问数、结果、依据、会话管理与分享

用户在同一对话完成澄清、核对计划、取数和逐轮反馈，能在侧栏管理其他会话，并把自动预览过的一轮问答分享给有权成员。复用 S08–S12，S10 同步补齐持久置顶和安全预览。

- [ ] 会话列表与当前消息订阅独立。按目标 ID 置顶、取消置顶、改名、分享、归档、恢复和确认删除，其他会话的草稿与运行不受影响。本人本项目持久化置顶，服务端排序后分页，验证跨页、刷新和归档恢复。
- [ ] 按轮次选择 Agent、模型、思考档位、方言、技能和附件。校验模型能力、授权和凭据，保留历史配置。停止、重连、刷新及 SSE 重放不会重复生成或取数。
- [ ] 以机票 GMV 验证口径改选、SQL 编辑、重新校验和本人确认。旧计划失效，无个人取数凭据或口径受损时禁止执行。趋势、表格、SQL、完整分析和下载来自同一次执行，显示单位、空结果、截断与过期。
- [ ] 右侧依据面板按轮次、发布与引用定位，窄屏覆盖展开。历史不可读时说明原因。普通成员可针对整轮或引用纠错、查看回执、点赞生成待审工单，不获取管理权限。
- [ ] 列表、顶栏、回答下方直接进入单轮预览，支持切换。S10 按已完成本人非评测问答的获准字段生成问题与回答，预览不创建链接。禁止复制私人原文、SQL、结果、附件、工具轨迹、链接和凭据。独立物理核查及无安全内容时阻断。
- [ ] 确认仅提交消息 ID、预览校验值与期限，服务端重验内容、版本、权限和归属，拒收自拟摘要与跨轮复用。期限 1、7、30 天，默认 7 天。一次生成并复制项目链接，失败可手动复制。结果不明先回读，不能误复制并发创建的链接。
- [ ] 接收方独立登录回跳，只读内容与预览一致，后续追问不追加。克隆使用本人配置。复制、撤销、过期、失权、删除原会话、跨项目和错误链接均复验，已克隆会话独立保留。
- [ ] S18-A1 至 A3 覆盖 L17-03 至 07、16。同步迁移、OpenAPI 与生成类型。复用会话流程和分享授权测试，补并发、重试、隐私、两用户及移动端反例，通过类型、契约和生产构建检查。

### 96. S18.3 在个人空间管理偏好、导入技能并接入项目 MCP

从头像管理问数配置，把文件中的技能用于下一轮，并使用个人服务账号连接项目 MCP。复用 S03、S08、S09、S10 的现有上传和授权流程。

- [ ] 按账户与外观、个人凭据、模型偏好、个人技能、环境变量、本地接入六栏组织。返回同项目保留未发送内容。已保存密钥及变量值不回显，区分个人模型与平台模型。
- [ ] 按 Agent 同步模型、恢复默认并区分继承和清空。同步失败保留上次可用结果，不兼容图片或技能时给修复入口。
- [ ] 支持单个 SKILL.md、目录相对路径、ZIP 和在线编辑。预览文件、改名或确认覆盖、启停、删除和版本选择可用。不支持目录时提供 ZIP。失败保留旧版，历史轮次不跟随覆盖。
- [ ] 选择项目展示 MCP 地址、Streamable HTTP 配置占位模板及验证方法。按本人获准范围签发限期账号，仅签发时显示一次新密钥。验证后吊销，再次调用被拒。
- [ ] 区分 CLI 业务澄清、独立物理核查目的声明与执行计划确认，确认后回原 MCP 会话执行。纯知识项目无物理入口。跨项目与过期计划不可使用。
- [ ] S18-A1 至 A3 覆盖 L17-03、14、16。复用个人空间和 MCP 流程测试，核对导入冲突、越权、吊销和刷新，验证手机返回、键盘、类型、契约与生产构建。

### 97. S18.4 按文件浏览和修订语义资产，统一查阅 Ossie 契约

维护者能从文件或业务场景定位一条定义，对照源码与统一规范，联动修改模型和专题，生成可供 S18.5 审校的完整草稿。复用 S06、S15 和 S17。

- [ ] 语义资产按本体模型、语义模型、映射模型、知识专题和最右侧的模型契约组织。场景浏览从更多菜单进入。关系归入概念，空组隐藏。纯知识项目仅开放适用内容，契约仍可查三类规范。
- [ ] 结构视图与原文取自同一选中文件响应。展示完整路径，区分条目摘录、完整源码、草稿、当前提交与指定发布。校验失败保留原文和字段路径。列表缺标题用文件名，不逐个下载正文。
- [ ] 用机票 ADP 验证跨文件检索、同名消歧、指标归属、映射角色与筛选、关联证明和影响反查。文件名过滤、全库实体检索和场景检索标明范围。窄屏逐级返回保留筛选、页码、滚动和焦点。
- [ ] 统一契约使用仓库固定的 Ossie 0.3.0.dev0 及锁定修订，核对三份 Schema 的 SHA-256、示例和许可。区分上游与项目必填、扩展版本与文件版本。允许复制或下载模板及 Schema，运行时不请求上游。
- [ ] 表单与 YAML 往返后多文件按候选树校验。场景更新所属本体，利润率待绑定时保留公式与标识，补齐绑定后旧引用仍有效。冲突保留人工输入，悬空引用、无权证据和不适用文件拒绝送审。
- [ ] 仅导出指定生效发布的 Ossie 模型并说明依赖、损失及专题排除范围。复制模板和下载源码不生成草稿或发布。
- [ ] S18-A1 至 A3 覆盖 L17-08、09、11 的草稿阶段和 16。复用语义资产、映射和导出测试，校验模板整树、错版和返回栈，完成桌面与手机对照、类型、契约和生产构建检查。

### 98. S18.5 从业务文档目录发起双模型迁移并完成多来源审校

维护者选择文件或目录，在发起前核对推理、核对模型及证据预算。审校人从迁移、手工修订、纠错、缺口、自主演化或冷启动进入同一修订流程，直至批准与提交。沿用 S04、S06、S11、S13、S16 和 S17。

- [ ] 文件夹树按完整路径区分同名文档，支持空目录上传、搜索定位及清空恢复。原文、版本、章节、行号、迁移对照与冻结、废弃状态可查。区分单篇核验和指定单篇的合成任务。
- [ ] 管理员查看或修改平台推理模型和核对模型，说明作用范围、沿用与缺配置行为，保留已选文档并重新预览。普通操作员不请求平台管理接口。区分当前配置、任务启动记录与实际调用，缺记录显示未知。后台不使用个人密钥。
- [ ] 增量与全量预览列出目标、补读范围、基准和预算。范围或基准变化重新预览，凭预览校验值和幂等标识发起。按任务真实动作暂停、继续、取消和重分析，解释覆盖率、无适用证据、失败分片和不确定批次。
- [ ] 多文件差异、未读依据、冲突双方、影响和专题披露可核对。阻塞未解禁止批准，退回有理由，重提和重开产生受控修订。批量操作保留失败项，重分析不覆盖人工稿。
- [ ] 纠错、缺口、演化、冷启动与 B-C 对齐保留来源及权限。冷启动只静态分析获准历史 SQL。直接编辑同样经人审。批准、Git 提交、排队、生效分开显示，仅证据修订不伪造文件变化。
- [ ] S18-A1 至 A3 覆盖 L17-10、11 的审校提交、15 的审校来源和 16。复用迁移、审校、提交及冻结流程测试，覆盖撤权、长文续跑、重复提交和版本冲突，验证窄屏、类型、契约及生产构建。

### 99. S18.6 从 DTB 与血缘核对快照差异、构建发布和检索结果

维护者从元数据采集定位变更，沿血缘找到受影响的语义资产，经审校和重验恢复可用性，最终从固定发布检索并重新问数。沿用 S04–S09、S11、S17 与 ADR 0002。

- [ ] 按 Catalog、Database、Table 逐级浏览，显示可复制三段名、批次、字段、任务和上下游。按资产 ID 和批次定位同名异库表。区分加工血缘与表关联证明，处理环、缺字段和冲突。
- [ ] 项目拉取凭据用于定时和手动同步，Cron、多范围、范围变更确认、截断、超额删除及失败恢复有真实反馈。个人取样经 S09 授权，注明分区及实际行数，最多 20 行，不进入共享快照。
- [ ] 对照生效和候选 B 批次，沿 B-C 影响链查看受损定义和证据，复用审校入口。缺证明、已撤回或未重新验证时不可取数。确认、提交、重验及恢复结果逐步回读。
- [ ] 全量与增量构建可核对版本、索引阶段、维值、向量复用及回退。分别显示候选、构建和生效。仅证据修订能发布。失败保留原发布，刷新不重复触发，回滚预览和执行后复验实际版本。
- [ ] 检索调试固定发布核对通道、得分、出处及降级。A 区召回开关、冻结归档与解冻按权限确认，区分预览和实际效果。历史按原版及当前权限读取。纯知识项目禁止 B 区和 DTB 操作。
- [ ] S18-A1 至 A3 覆盖 L17-11 的发布、12、13、16。复用 DTB、血缘、构建和检索流程测试，真实 PostgreSQL 验证隔离与撤权。问数复核同版依据，核对长表名、移动端、类型、契约和生产构建。

### 100. S18.7 完成成员重授、平台运维、历史工单和效果评测

管理员可分清用户准入、项目角色与平台配置的作用范围，评测人员能把获准的历史工单转成可重现的评测。复用 S02、S12 和 S13，用既有工单及后台任务独立验证。

- [ ] 钉钉首次登记为普通角色且待准入。管理员批准后重新登录。全局目录包含已撤销用户。替换授权前明确受影响的项目及角色，撤销使旧会话失效，重授需重选并重新登录。单项目角色变更不影响其他项目。
- [ ] 项目创建、归档恢复、管理员改密、运行器校验、能力探测、平台模型与预算可按实际权限操作。平台默认和个人配置分开，缺授权不请求受限详情。
- [ ] 运行事件、后台任务恢复、审计和导出展示实际作用域与状态。失败保留可修订输入和请求号。重试先核对任务，避免重复操作。敏感字段不回显。
- [ ] 历史工单支持审定、移除、分别转入演化或评测。保留题库批量导入、答案和引用金标、SQL 比对。未审题不可执行，修改后重新审定。普通成员点赞不获得题库权限。
- [ ] 确认执行后核对被测 Agent、模型、发布、题目版本及历史报告。区分未运行、执行失败与不通过。旧报告不随题目修订改写。
- [ ] S18-A1 至 A3 覆盖 L17-02、15 的工单评测及 16。复用权限、项目、运维、工单和评测流程测试。验证跨项目拒绝、撤销后重授、窄屏操作、类型、契约及生产构建。

### 101. S18.8 整站回归并在隔离 K8s 集群验收 L17

验收人从真实登录入口操作同一候选工作台，逐条对照 S18 定稿原型和 L17 全部 17 项，核对跨模块状态、重启及失败恢复。沿用 S14 远端构建与隔离流程，出具可复验的脱敏报告。

- [ ] 汇总 S18-A1 至 A3 证据，运行前后端全量回归、迁移链、OpenAPI、生成类型、类型检查和生产构建。固定提交、镜像摘要、runner、前端制品、测试数据、权限矩阵和回退版本。
- [ ] 仅经 SSH 在远端执行 Docker 构建与部署，使用独立 K8s 测试命名空间和隔离数据。核对实际加载的前端制品和提交，刷新深链验证路由与登录回跳。不操作旧系统资源。
- [ ] S18-A4 执行 L17-01 至 07、14。分权账号复验登录与重授、跨页置顶、技能版本、切 Agent、SSE 恢复、本人确认取数、逐轮依据纠错和 MCP 吊销。用两个独立浏览器验证预览与接收内容一致、克隆与撤销。
- [ ] 执行 L17-08 至 13、15。串联 Ossie 文件和模板、双模型迁移、多文件修订、审校、仅证据发布、DTB 差异与重验、归档检索、工单转题及评测，按同一发布复核新旧依据。
- [ ] 执行 L17-16、17。甲乙同名资产项目及纯知识丙项目验证迟到响应、项目切换、撤权和归档。重启后恢复问数与迁移，演练失败发布和回滚。无越权、凭据泄漏、重复提交或错误放行。
- [ ] 桌面 1366 × 800、手机 390 × 844、深浅色及 720、920、1120 px 断点检查真实页面。记录长名称、焦点、返回栈、页面横向溢出和空态。逐项附预期、实测、脱敏截图、请求号、任务或发布标识及清理结果。
- [ ] 相同候选的已有证据可引用。明确区分未执行、阻塞与失败，列出影响、负责人和复验条件。原型截图、旧候选验收或模拟响应不得代替正式实证。
