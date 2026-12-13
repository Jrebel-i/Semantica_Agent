# 模块开发任务与依赖

## 模块与主 Issue

| 模块设计 | GitHub 主 Issue | 子任务数 |
| --- | --- | ---: |
| [S01 工程基础与工作台框架](01-foundation.md) | [#1](https://github.com/Jrebel-i/Semantica_Agent/issues/1) | 3 |
| [S02 登录、准入与项目隔离](02-identity-projects.md) | [#2](https://github.com/Jrebel-i/Semantica_Agent/issues/2) | 4 |
| [S03 个人空间、凭据和本地接入](03-workspace.md) | [#3](https://github.com/Jrebel-i/Semantica_Agent/issues/3) | 4 |
| [S04 业务文档接入与双模型迁移](04-documents.md) | [#4](https://github.com/Jrebel-i/Semantica_Agent/issues/4) | 3 |
| [S05 DTB 元数据同步与任务血缘](05-warehouse.md) | [#5](https://github.com/Jrebel-i/Semantica_Agent/issues/5) | 4 |
| [S06 语义资产、物理映射与 Git 提交](06-semantics.md) | [#6](https://github.com/Jrebel-i/Semantica_Agent/issues/6) | 4 |
| [S07 知识构建、双库发布与回滚](07-builds.md) | [#7](https://github.com/Jrebel-i/Semantica_Agent/issues/7) | 3 |
| [S08 项目检索、证据引用与 MCP](08-retrieval-mcp.md) | [#8](https://github.com/Jrebel-i/Semantica_Agent/issues/8) | 4 |
| [S09 只读 SQL、个人取样与结果交付](09-query.md) | [#9](https://github.com/Jrebel-i/Semantica_Agent/issues/9) | 5 |
| [S10 问数工作台、会话与隔离运行时](10-chat.md) | [#10](https://github.com/Jrebel-i/Semantica_Agent/issues/10) | 6 |
| [S11 知识蒸馏与人工审校](11-distillation.md) | [#11](https://github.com/Jrebel-i/Semantica_Agent/issues/11) | 4 |
| [S12 点赞工单与效果评测](12-evaluation.md) | [#12](https://github.com/Jrebel-i/Semantica_Agent/issues/12) | 3 |
| [S13 平台管理、运行观测与审计](13-operations.md) | [#13](https://github.com/Jrebel-i/Semantica_Agent/issues/13) | 4 |
| [S14 K8s 部署、集群验收与回滚](14-release.md) | [#14](https://github.com/Jrebel-i/Semantica_Agent/issues/14) | 5 |

## 开发顺序

共 56 个子任务，86 条直接依赖。前置任务只列直接阻塞项。每项交付包含对应的接口、界面、失败处理和自动化测试，按[业务链路](acceptance.md)在隔离环境复验。

14 张主 Issue 与 56 张子任务均已发布。任务进度与阻塞状态以 GitHub 为准。

先用空库启动工作台（[#15](https://github.com/Jrebel-i/Semantica_Agent/issues/15)）。随后可并行处理请求状态（[#16](https://github.com/Jrebel-i/Semantica_Agent/issues/16)）、任务恢复（[#17](https://github.com/Jrebel-i/Semantica_Agent/issues/17)）和最小部署（[#18](https://github.com/Jrebel-i/Semantica_Agent/issues/18)）。最后由 [#70](https://github.com/Jrebel-i/Semantica_Agent/issues/70) 汇总同一候选版本的集群验收与回滚证据。

| 序号 | 任务 | 前置任务 | 可验证交付 |
| --- | --- | --- | --- |
| 1 | [#15](https://github.com/Jrebel-i/Semantica_Agent/issues/15) S01.1 从空库启动可识别版本的工作台 | 无 | 用锁定依赖启动工作台并打开深链，核实浏览器和 API 来自同一构建 |
| 2 | [#16](https://github.com/Jrebel-i/Semantica_Agent/issues/16) S01.2 让工作台统一呈现请求状态与分页 | [S01.1](https://github.com/Jrebel-i/Semantica_Agent/issues/15) | 区分加载、空结果、失败和无权限，在请求失败后安全地继续操作 |
| 3 | [#17](https://github.com/Jrebel-i/Semantica_Agent/issues/17) S01.3 恢复中断的后台任务并防止重复执行 | [S01.1](https://github.com/Jrebel-i/Semantica_Agent/issues/15) | 从任务编号查询进度并恢复中断任务，避免重试产生重复业务结果 |
| 4 | [#18](https://github.com/Jrebel-i/Semantica_Agent/issues/18) S14.1 在新命名空间发布最小工作台和运行镜像 | [S01.1](https://github.com/Jrebel-i/Semantica_Agent/issues/15) | 从同一提交构建并在测试域名打开工作台，尽早发现打包和路由问题 |
| 5 | [#19](https://github.com/Jrebel-i/Semantica_Agent/issues/19) S02.1 管理员登录、查询会话与安全退出 | [S01.2](https://github.com/Jrebel-i/Semantica_Agent/issues/16) | 通过本地口令登录并退出工作台，管理初始环境且可撤销旧会话 |
| 6 | [#20](https://github.com/Jrebel-i/Semantica_Agent/issues/20) S14.2 验证独立存储、模型和观测服务 | [S14.1](https://github.com/Jrebel-i/Semantica_Agent/issues/18) | 在新环境核对项目多库、向量和模型服务，保证旧系统停止后仍可运行 |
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
| 22 | [#36](https://github.com/Jrebel-i/Semantica_Agent/issues/36) S06.3 将获批修订幂等提交至 Git | [S11.1](https://github.com/Jrebel-i/Semantica_Agent/issues/32) | 在审批后看到对应提交及冲突状态，让每次知识变更可追溯且可恢复 |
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
| 34 | [#48](https://github.com/Jrebel-i/Semantica_Agent/issues/48) S08.2 用项目 MCP 从 CLI 检索并读取证据 | [S08.1](https://github.com/Jrebel-i/Semantica_Agent/issues/47)、[S03.4](https://github.com/Jrebel-i/Semantica_Agent/issues/29) | 通过本人 SA 检索和打开有版本的原文，在终端复核工作台引用 |
| 35 | [#49](https://github.com/Jrebel-i/Semantica_Agent/issues/49) S08.3 从 MCP 核对物理表、维值和血缘 | [S08.2](https://github.com/Jrebel-i/Semantica_Agent/issues/48)、[S07.2](https://github.com/Jrebel-i/Semantica_Agent/issues/45)、[S06.2](https://github.com/Jrebel-i/Semantica_Agent/issues/38) | 用已发布的表列、枚举和上下游证据核对查询条件，避免猜测物理码值和关联键 |
| 36 | [#50](https://github.com/Jrebel-i/Semantica_Agent/issues/50) S09.1 校验 Doris 和 Presto 查询计划 | [S07.2](https://github.com/Jrebel-i/Semantica_Agent/issues/45)、[S08.2](https://github.com/Jrebel-i/Semantica_Agent/issues/48) | 核对只读语法、表列、映射、关联粒度与分区后复制 SQL，在没有个人取数密钥时也能生成可信查询 |
| 37 | [#51](https://github.com/Jrebel-i/Semantica_Agent/issues/51) S10.2 在隔离 Pod 中完成首轮流式问答 | [S10.1](https://github.com/Jrebel-i/Semantica_Agent/issues/43)、[S08.2](https://github.com/Jrebel-i/Semantica_Agent/issues/48) | 通过 pi 查看流式回答、工具轨迹和出处，刷新后能继续原来的问题 |
| 38 | [#52](https://github.com/Jrebel-i/Semantica_Agent/issues/52) S09.2 用本人权限按最新分区取样 | [S08.3](https://github.com/Jrebel-i/Semantica_Agent/issues/49) | 在表详情或 MCP 主动查看小样本，核对真实值且不写入共享索引 |
| 39 | [#53](https://github.com/Jrebel-i/Semantica_Agent/issues/53) S10.4 将附件和个人技能限定在本轮使用 | [S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51)、[S03.3](https://github.com/Jrebel-i/Semantica_Agent/issues/28) | 选择允许的附件和个人技能并看到挂载状态，让会话使用自己的上下文 |
| 40 | [#54](https://github.com/Jrebel-i/Semantica_Agent/issues/54) S10.6 分享、撤销与克隆固定问答快照 | [S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51) | 把获准摘要分享给同项目成员，让他人继续讨论且保持原消息私有 |
| 41 | [#55](https://github.com/Jrebel-i/Semantica_Agent/issues/55) S11.2 从对话纠错和知识缺口生成待审草稿 | [S11.1](https://github.com/Jrebel-i/Semantica_Agent/issues/32)、[S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51) | 对具体消息提交纠错或登记无证据的术语，让维护者能追踪原始问题 |
| 42 | [#56](https://github.com/Jrebel-i/Semantica_Agent/issues/56) S12.1 将点赞问答审定为可检索的成功工单 | [S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51) | 审阅脱敏案例并控制其是否参与检索，保留高质量经验且避免泄漏 |
| 43 | [#57](https://github.com/Jrebel-i/Semantica_Agent/issues/57) S13.3 接通 Claude Code、Codex 与自定义运行器 | [S10.2](https://github.com/Jrebel-i/Semantica_Agent/issues/51) | 验证不同运行器版本并安全升级，让同一项目支持多种通用 Agent |
| 44 | [#58](https://github.com/Jrebel-i/Semantica_Agent/issues/58) S10.3 处理口径澄清与证据缺口 | [S11.2](https://github.com/Jrebel-i/Semantica_Agent/issues/55) | 从带出处的选项选择口径或收到缺口编号，不让模型在信息不足时猜测 SQL |
| 45 | [#59](https://github.com/Jrebel-i/Semantica_Agent/issues/59) S11.3 按授权范围提取对话演化与历史 SQL 提案 | [S11.2](https://github.com/Jrebel-i/Semantica_Agent/issues/55) | 按时间窗扫描已完成对话或脱敏历史 SQL，补充频繁出现的缺失口径 |
| 46 | [#60](https://github.com/Jrebel-i/Semantica_Agent/issues/60) S12.2 从工单和批量导入建立审定题库 | [S12.1](https://github.com/Jrebel-i/Semantica_Agent/issues/56) | 预览、编辑、启停和修订评测题，让金标可追溯并能持续维护 |
| 47 | [#61](https://github.com/Jrebel-i/Semantica_Agent/issues/61) S09.3 在消息中改写、重验和确认取数 | [S09.1](https://github.com/Jrebel-i/Semantica_Agent/issues/50)、[S10.3](https://github.com/Jrebel-i/Semantica_Agent/issues/58) | 确认看到的那一版 SQL 并追踪执行，避免双击或旧标签页触发错误查询 |
| 48 | [#62](https://github.com/Jrebel-i/Semantica_Agent/issues/62) S11.4 批量审校、重开与追踪发布结果 | [S11.3](https://github.com/Jrebel-i/Semantica_Agent/issues/59)、[S07.2](https://github.com/Jrebel-i/Semantica_Agent/issues/45) | 跨页保存草稿、重生成和逐项批准，追踪每条提案直到线上生效 |
| 49 | [#63](https://github.com/Jrebel-i/Semantica_Agent/issues/63) S09.5 校验完整结果并提供多格式下载 | [S09.3](https://github.com/Jrebel-i/Semantica_Agent/issues/61) | 查看预览、统计和本次查询的完整文件，核对总行数、精度及数据范围 |
| 50 | [#64](https://github.com/Jrebel-i/Semantica_Agent/issues/64) S09.4 让 CLI 获得本人确认并安全取回结果 | [S09.5](https://github.com/Jrebel-i/Semantica_Agent/issues/63) | 在本人工作台授权明确计划并从原会话取回文件，安全完成本地分析 |
| 51 | [#65](https://github.com/Jrebel-i/Semantica_Agent/issues/65) S10.5 从沙箱文件生成可复核的全量统计 | [S09.5](https://github.com/Jrebel-i/Semantica_Agent/issues/63) | 在工作台查看本次执行的汇总与预览图，避免用少量预览代表全量数据 |
| 52 | [#66](https://github.com/Jrebel-i/Semantica_Agent/issues/66) S13.4 查询审计台账并核对脱敏链路 | [S09.5](https://github.com/Jrebel-i/Semantica_Agent/issues/63) | 按请求追溯权限变更、执行和下载，验证授权归属并定位异常 |
| 53 | [#67](https://github.com/Jrebel-i/Semantica_Agent/issues/67) S08.4 对齐 Web 与 CLI 的十项 MCP 工具 | [S09.2](https://github.com/Jrebel-i/Semantica_Agent/issues/52)、[S09.4](https://github.com/Jrebel-i/Semantica_Agent/issues/64) | 在真实客户端验证全工具集的调用与限制，让不同入口遵循同一契约 |
| 54 | [#68](https://github.com/Jrebel-i/Semantica_Agent/issues/68) S12.3 运行固定版本的评测并比较逐题结果 | [S12.2](https://github.com/Jrebel-i/Semantica_Agent/issues/60)、[S10.5](https://github.com/Jrebel-i/Semantica_Agent/issues/65) | 对比两次运行的召回、澄清和结果一致率，用可核查证据判断版本效果 |
| 55 | [#69](https://github.com/Jrebel-i/Semantica_Agent/issues/69) S14.4 验证真实规模构建与故障恢复 | [S07.3](https://github.com/Jrebel-i/Semantica_Agent/issues/46)、[S10.5](https://github.com/Jrebel-i/Semantica_Agent/issues/65)、[S08.4](https://github.com/Jrebel-i/Semantica_Agent/issues/67) | 在隔离集群执行并发、重启和完整版本回滚，掌握容量和恢复边界 |
| 56 | [#70](https://github.com/Jrebel-i/Semantica_Agent/issues/70) S14.5 完成候选版全链路验收和应用回滚 | [S14.4](https://github.com/Jrebel-i/Semantica_Agent/issues/69)、[S02.4](https://github.com/Jrebel-i/Semantica_Agent/issues/24)、[S06.4](https://github.com/Jrebel-i/Semantica_Agent/issues/44)、[S10.4](https://github.com/Jrebel-i/Semantica_Agent/issues/53)、[S10.6](https://github.com/Jrebel-i/Semantica_Agent/issues/54)、[S11.4](https://github.com/Jrebel-i/Semantica_Agent/issues/62)、[S12.3](https://github.com/Jrebel-i/Semantica_Agent/issues/68)、[S13.3](https://github.com/Jrebel-i/Semantica_Agent/issues/57)、[S13.4](https://github.com/Jrebel-i/Semantica_Agent/issues/66) | 核对同一候选版本的全部链路并演练恢复，根据可复查的集群证据决定是否发布 |

## 子任务验收标准

前端以[松绿版工作台](../../init/semantica_dataagent.html)为准，见 [#1](https://github.com/Jrebel-i/Semantica_Agent/issues/1)。[个人设置](../../init/semantica_dataagent.html#settings)与[映射页](../../init/semantica_dataagent.html#mapping)可直接预览。三层结构参照[规范与样例](../../init/c_zone/README.md)。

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

- [ ] 验证 PostgreSQL、Redis、图库、向量库、LiteLLM、Embedding、Rerank、Langfuse 的独立配置。
- [ ] 两项目物理隔离与模型兼容性有实测记录，失败不得改用旧实例。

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
- [ ] 对照 `init/semantica_dataagent.html#settings` 的账号与凭据页。头像可进入设置，展示身份、登录方式、两类个人凭据状态和外观。手机可切换设置页并返回工作台。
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

### 21. S13.2 注册首个 pi 运行器并探测模型能力

对应 L10 平台治理。

- [ ] 镜像通过启动及握手后才可选，显示图像和思考能力及测量时间。
- [ ] 超时标未知，迟到结果不覆盖新配置，探测不改个人选择。

### 22. S06.3 将获批修订幂等提交至 Git

对应 L08 口径演进。

- [ ] 核对审批修订、基准和正文摘要，管理员也不能绕过审批。
- [ ] 提交后中断恢复不重复写入，基准变化退回重审并保留人工内容。
- [ ] 同一修订按路径、操作和内容摘要冻结清单。概念、Mapping 和指标一起提交或一起失败。模拟其中一份变更、基准前移和提交后中断，验证旧批准失效且无部分生效。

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
- [ ] 按 `init/semantica_dataagent.html#mapping` 实现概念绑定、数据集、表关联三个视图。搜索概念、表或字段，查看 YAML、来源表和直接关联指标。手机返回列表保留筛选。
- [ ] 新建绑定可选概念、数据集、字段和可选谓词，预览 YAML 后保存待审草稿。安卓端在销售与终端数据集可各有一条绑定，同一数据集内重复绑定被拒。
- [ ] 按 B1 核对复合键顺序、关联方向、完整键对、基数、唯一默认路径和快照分区。禁止作者自行标记已验证。证据不足显示待核验，不能用于自动拼接 SQL。
- [ ] 对照 `init/c_zone/mappings/air.mapping.yaml`，销售表以 `os_type` 筛选安卓端。出票明细与终端快照按 `terminal_id` 和日期对齐，不向销售汇总表补造 `terminal_id`。
- [ ] 模拟 refund_ticket_cnt 疑似改名。旧绑定仍悬空，补丁仅改 sales 的 fields.refunded.column，列出当期退票张数、净出票量与当期退票张数率，净销售额不受影响。

### 25. S04.3 发布只读文档快照并追溯历史证据

对应 L03 纯知识。

- [ ] 只有导入清单核对成功才显示已同步，区分同步与生效。
- [ ] 旧版缺失明确报错，其他项目按文档编号访问失败，A 区挂载不可写。
- [ ] A 发布提供授权术语和变更锚点。修订、撤回或删除后旧证据不能继续用于批准对齐稿。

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

### 34. S08.2 用项目 MCP 从 CLI 检索并读取证据

对应 L03 纯知识、L06 本地 CLI。

- [ ] 完成初始化、工具枚举、检索、文档定位及关闭，旧轮次保持版本。
- [ ] 撤权后原连接拒绝调用，项目路径与身份不符时不返回数据。

### 35. S08.3 从 MCP 核对物理表、维值和血缘

对应 L04 元数据。

- [ ] 核对描述表、维值和血缘工具的数量限制及字段来源，保留同行编码映射。
- [ ] 纯知识项目拒绝物理参数，概念同义词不伪造物理值。
- [ ] 同一发布内按数据集区分同一概念的多个绑定。展示可用查询关联与 ETL 加工边的区别，不将旧版证明、抽样交集或血缘当作可用关联。
- [ ] lineage_only 可按权限追溯血缘，不返回查询候选、维值或个人样本。权限收回后缓存也不可见。

### 36. S09.1 校验 Doris 和 Presto 查询计划

对应 L05 Web 取数、L06 本地 CLI。

- [ ] 合法 CTE 可校验，返回规范文本、版本与逐项说明。
- [ ] 多语句、写操作、歧义列、恒真分区条件均失败且不提交查询。
- [ ] 在 `catalog_schema` 内检查完整关联键、方向、基数证明、分区对齐及强制谓词。缺少证明、右侧重复键、反向一对多或遗漏条件时拒绝，在原有 `errors` 说明 `fanout_grain_check`，不新增顶层检查或工具。
- [ ] 用两张不同粒度事实表制造直接关联导致的金额翻倍。分别按公共键预聚合后每键最多一行，结果与单表基准一致。覆盖分母为零时返回 NULL。
- [ ] Web、CLI、编辑重验和执行前复核使用同一规则。审批或映射版本不匹配时旧计划不得继续执行。
- [ ] 在既有检查内拦截通过别名、CTE、子查询或星号访问已隔离和仅血缘对象。未映射列无批准策略时拒绝，获准展示也不能用于聚合、分组、过滤和关联。

### 37. S10.2 在隔离 Pod 中完成首轮流式问答

对应 L03 纯知识、L07 会话恢复。

- [ ] 短期授权只允许当前项目，先检索再回答，流式中文分块可恢复。
- [ ] 停止后不再追加帧，重复发送不产生双轮次，两用户工作区互不可读。
- [ ] 按 #1 将运行过程、耗时与工具明细按需展开。引用抽屉保留问题上下文，能定位本轮的原文版本、具体概念、指标或映射。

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

### 56. S14.5 完成候选版全链路验收和应用回滚

对应 L01 至 L12 全部链路。

- [ ] 执行十二条业务链路与各模块集群用例，记录版本基线、失败和未执行项。
- [ ] 恢复上一版后复验登录、引用与取数，清理测试资源并核对旧系统无变化。
- [ ] 按 #1 的 HTML 基准对照同一部署版本，在 1366 × 800 与 390 × 844 复验个人设置、语义资产、问数与审校，并按 #26、#33、#37、#55、#56、#62 核对文档树、同名表血缘、知识缺口和历史工单。记录浅深色、焦点返回、页面溢出和脱敏截图。
- [ ] 串联映射草稿、人工审批、原子提交、发布、检索、取数及回滚。将 L03 纯知识隔离、L04 字段漂移、L05/L06 错误关联拦截、L08 审校和 L12 恢复纳入同版证据。
- [ ] 走通疑似改名、人工审校、原子提交与重验恢复。分别在批准后、提交后、恢复后和回滚后检查 Web 与 CLI 的取数许可，留存版本与拒绝证据。
