# S11 知识蒸馏与人工审校（#11）

2026-12-16。#32、#55、#59、#62、#77、#106 均已合入。以下 44ae364 的回归及专项使用合成身份和数据。未接真实企业、真实数仓日志或外部推理服务。

## S11-A1 与 A2

- test_feedback、test_distillation_scans、test_distillation_review、test_review_batch、test_regeneration 随四路后端回归通过。覆盖会话归属、跨项目拒绝、历史 SQL 去重和脱敏、纯知识项目禁止扫描、重生成超时与人工稿保护、驳回重放 409 DISTILL_DUPLICATE_REJECTED_EVIDENCE 和重开修订。
- 纠错重复提交返回同一回执，单条来源只触发一次。历史 SQL 使用脱敏批次，不执行 SQL，真实入队处理后生成一份草稿，重放不再入队。独立副本另在生成成功后重复报告同一 MCP 缺口，返回原编号。显式会话抽取重放 queued 为 0、deduplicated 为 1。分别按来源查提案，缺口和会话各 1 条。模型调用为替身。
- 在 test_batch_rechecks_each_saved_revision_and_dispatches_once 基础上，用第二位合成管理员修改第一份修订。原审校人批量批准两项，首项 REVISION_CONFLICT 且新稿保留，第二项批准。重放无新成功项，重复扫描只派发一次，重复领取失败，只有一份构建请求。上述批量、缺口、会话共 3 项通过。
- 44ae364 前端 50 文件 612 项通过。#62 的 Chromium 回放在 8f16f08 加当时前端补丁、全部请求拦截的条件下覆盖桌面及 390 × 844 深浅色、跨页批准、冲突项保留、返回焦点、重生成采纳及恢复初稿。实际 PostgreSQL 与浏览器冲突、旧稿对照、批准和生效状态另见 [#76 验收](76-browser.md)。未将模拟服务回放计作真实集群操作。

## S11-A3 从纠错到检索

基于 test_feedback 的预算重试场景，使用本地合成对话和调查结果替身，实际执行审批、Git 提交、构建、发布及调试检索。预跑证据只有文件名，审批返回 409 A_EVIDENCE_STALE。补齐原发布的文档号及版本号后通过。

- 旧发布 c8dbc08fe6594a3780d1d77f22e008aa，纠错 COR-1665eec5e4c84df9b95ea4154c41af41，提案 prop_2bcf200ecbfd。批准前和 Git 更新后、构建生效前，C 区均未命中。
- 提交 aad7fa6d471e86fe22c8852aeefc2f43b343281b，构建 job_bc0a132bcbb1，发布 e8c771b17a274db897d6cf6a8316b2a5。检索“有效订单”首条为 concept:review__order，以发布和引用回读一致。指定旧版仍无该结果。
- 两版对 A、B 版本标识及相应切片按键排序序列化后计算 SHA-256，均为 0f26c508f2e13b510799515809fb7370f0e58d32ff9583825eb0db7d936de3d8。此项目为纯知识项目，没有 B 区数据，不能据此验证数仓刷新。

## S11-A4 集群 worker 中断与恢复

2026-12-16，候选 44ae364，应用镜像 sha256:c4875e57fc8f623be030d7a3ab694e2130ad11ba783043d107f69b6ee3183677。实测通过。预期人工批准后，提交 worker 在 Git 更新与关系库回写之间退出，重启后同一修订只有一次 Git 提交、一个有效构建请求，最终可追到当前发布。

先在本地临时 Unix socket PostgreSQL、回环 Redis、独立 Celery 进程复现。调整时钟判断后，本地 1 项通过，31.71 秒。集群限定 semantica-agent-test，独立库 sem11_resume 从空库迁移至 0058_synthesis_tasks，迁移、运行、构建三种角色分开，均非超级用户且不可绕过 RLS。场景使用六个合成概念、手工起草并执行批准用例，向量由固定夹具提供，未连接真实业务、模型或共享队列。登录会话、问答会话、轮次三表计数均为 0。

验收 Pod sem11-resume-b-trial-5w277，UID 9cc55e86-863b-4642-b5f5-28c0e7b82a18。Git 使用 Pod 内 emptyDir，两个独立 Celery worker 进程先后启动，solo 单并发。回环 Redis 仅绑定 127.0.0.1，使用 Pod 内随机口令和内存临时目录，镜像 sha256:621bf77af3920abd1956aa833809b12297ed53350ac7a698ba4c437f944b38a6。匿名访问得到 NOAUTH，认证后 PONG，AOF 与快照关闭。两容器实际镜像匹配、零重启、退出码 0。覆盖 worker 进程重启，未模拟节点掉电、跨 Pod 卷恢复或常驻服务更新。

|阶段|实测|
|---|---|
|批准与入队|项目 test_sem11_b，提案 prop_76287c274587，修订 1（drev_d5c038648231），裁决 ddec_149d5e8ca39d。提交任务 job_f8640170db84 从 pending_dispatch 到 queued，尚未领取。|
|首次领取与中断|PID 30 在 after_git_commit_hook 向自身发送 SIGKILL。任务 running，attempt 1。Git HEAD 变为 53ceadfd09cf60f71e8162b755d180fbec777888，数据库仍指向父提交 7f0e94d97787c4ed3c38baef54ab27cf00aa23c3。该提案提交记录 0，S07 仅有基线请求。旧发布 f3023bfd6468437a923603a553b69516 仍生效。|
|重启与补记|租约到期前扫描未重派。启动 PID 51，使用应用的 scan_and_recover_jobs 限本项目扫描并经 Redis 投递。9 秒租约自然到期后重派 1 项，同一任务 succeeded，attempt 2。补记 zcr_d7444982461c 的 recovered_from_git 为真，提交记录 zcc_1e738fece56c47，未手动调用补记接口。|
|派发与生效|按项目和 SHA 的 S07 去重键只有 1 项。增量任务 job_198432ac9234 由同一恢复 worker 领取，succeeded，attempt 1。发布 9d1ddaaaf68e4870b5424051afc01e40 与当前指针一致，回读一个场景，提案生效。|
|再次投递|原提交任务返回 not_claimed，Git 提交数和 S07 请求数均仍为 2（各含基线 1），发布号不变，再扫无恢复项。|

结束后以运行身份开启只读事务复核。该项目提案、修订、批准裁决、提交运行各 1 项，含基线共 2 份构建。批准人与修订匹配，审批清单和证据摘要一致，提交 SHA、构建关联及生效发布一致，作业租约均已清空。成功审计分别为批准 aud_a13d812ad7fe、Git 补记 aud_d456515ebb33、发布 aud_b608b7b38555。前两项按提案修订与提交运行号匹配，发布按项目及发布号匹配。

首轮项目 test_sem11 在同一中断点后，脚本等待数据库时钟跨过应用签发的租约，20 秒超时。复验采样时应用时钟约比数据库快 22.6 秒。未改系统时钟或租约，改用和应用派发器一致的 UTC 时钟判断。首轮 Pod 的临时 Git 目录已丢失，保留该项目的失败现场，提交任务 job_a11ba7a5b234 最后观察为 running、attempt 1。新项目限定扫描范围，未重领首轮任务。该隔离库不应接入共享 worker。

Redis 已 shutdown nosave。迁移与两次试验 Job 设置完成后 90 秒自动回收，复查对应 Job 和 Pod 均为 0。未创建 PVC、服务或 Kubernetes Secret，保留独立合成库与脱敏记录。
