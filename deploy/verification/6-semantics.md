# S06 语义资产、物理映射与 Git 提交（#6）

2026-12-16。覆盖 #27、#36、#38、#44、#104、#105。浏览器与本地集成使用 44ae364，集群复核使用此前已完成的 7c279f8 演练，两个版本的证据分列。

## S06-A1 后端与 A3 集成

- 样例取自 init/c_zone 的三层脱敏 YAML。以 test_semantics、test_semantic_extensions、test_join_proofs、test_mapping_dependencies、test_mapping_physical、test_mapping_ledger、test_zone_c_git_commit、test_ossie_export、test_multifile_revision_freeze 为核对范围。四路回归中上述 9 个文件的 108 项均通过。覆盖多文件引用、派生环、物理边界、同名异库字段、关联条件、冻结修订、越权、路径及导出。
- 双人冲突在独立 SQLite 与真实 Git 运行。基于 test_concurrent_baseline_drift_conflict_preserves_draft_and_allows_rebase，另建第二位合成管理员，分别用两个身份提交对 semantic/air.yaml 同一机票净销售额指标的两份改名提案，均先获批。甲提案 prop_0d28c9420a09 先写入 7d80107ec037c3093ec75896c42552b368cc5c12。乙提案 prop_6b571b162e6a 收到 409 BASE_COMMIT_STALE，Git 仍为 4 个提交。乙稿保留，审批作废，回到 pending_review。基于甲的新提交合并改名，送审修订 2 后提交 a59ecfc17cb4049f624c685483ae71c6009b114d，Git 共 5 个提交。此副本共 20 项通过，验证两份先后到达的请求，没有同时启动两个进程。
- 导出另用 test_portable_metric_appears_only_after_release 对照。保留未批准草稿并推进工作树，发布前预览和归档模型不变。发布后仅新增可表达指标，旧发布参数冲突，逐文件检查不含未审稿及内部示例。浏览器另下载核对待审修改，见下。

## S06-A2 浏览器与双向定位

2026-12-16，独立 git archive 44ae3649b0e425de87d8982eca3ba7005ecce65c。生产构建 c986b843a846，Chromium 131.0.6778.33，1366×800。PostgreSQL 18.7 私有 Unix socket，运行、构建分设身份，迁移至 0058_synthesis_tasks，真实临时 Git 仓库。复用 test_pg_store.pg_warehouse、prepare_warehouse 及 init/c_zone 下 ontology/air.yaml、mappings/air.mapping.yaml、semantic/air.yaml。DTB 元数据和向量服务使用本地替身；实际生成、确认 B1，执行全量构建并发布。以合成管理员登录本地回环 Uvicorn，浏览器外联请求及脚本错误均为 0，未操作真实数仓或集群。

- 验收发布 fc16e9a56af84577904e8acb277e301f、C 提交 6070c3952ee5488c1e837923cd64a2aa8292123f、B1 dtb_d6f788bd9de2。按 concept:channel__android_native_client 深链打开，显示两条物理绑定。分别进入销售 sales.os_type 和终端 terminals.os，核对三段表、物理列 os_type 与 os_platform_code 以及各自 android 谓词。两次跳转均带原 C 提交和 B1，刷新仍为所选绑定。分别经数据集、字段、反向引用返回绑定及安卓概念。
- metric:air__refund_ticket_ratio 显示两项依赖。分别点击退票张数 refund_ticket_cnt 和出票张数 raw_issue_ticket_cnt，经 sales 到 refunded 与 issued，核对物理列 refund_ticket_cnt 与 issue_ticket_cnt，再从字段反查原子指标并返回退票率。
- 重复同一销售绑定时提示已绑定且预览禁用。删除出票承运人的标识键后切换表单被阻止，页面在 concept_mappings[1].composite_keys 显示 SEMANTIC_COMPOSITE_KEYS_MISMATCH，原始 YAML 未变。tickets 到 terminals 的关联显示待核验，原因是缺右侧关联键唯一性证明，提示不可用于自动生成 SQL。
- 机票净销售额保留 day_num BETWEEN :start_day AND :end_day，追加 net_amount > 3，表单 → YAML → 表单 → YAML，两次解析整份文档与预期结构一致。保存待审返回 201，提案 prop_891b2afc1b0d。浏览器下载原发布 Ossie ZIP，逐文件无新增过滤条件；模型 SHA256 76dea552ea7dbe9e727c5d6942091354feeb88d080251d23fd7487c151f95784 与保存前后预览均一致。本样例有 Ossie 不可表示项，未声称无损导出所有指标。
- 在另一份编辑器草稿打开期间，通过测试夹具将同一文件基线推进至 1f0da45a2785b7b1356330049dcb2bb1be141c4f。旧稿保存返回 409 SEMANTIC_BASE_COMMIT_CONFLICT，页面显示冲突，源码逐字未变。原提交及 B1 的固定深链仍显示旧名、只读；当前工作树实体深链显示新名。此步用于制造竞争，不替代双人审校验收。
- 纯知识项目仅预置本体，同概念显示无物理绑定说明，无映射页签或绑定列表；表单转源码不含 table_ref。直接打开 /p/proj_kb/knowledge/mapping 显示纯知识限制。

浏览器回放 39.09 秒，ZoneCSemanticsFlow、MappingLedgerFlow、SemanticExtensions、ZoneCOssieExport 共 18 项通过。

## S06-A4 跨 Pod 恢复


应用 7c279f8，镜像 sha256:d55a34554eedbde2b531a590e36cc3ade198761b07492470a51810b216f858c5。命名空间 semantica-agent-test，独立合成库 sem76_resume，迁移 0058_synthesis_tasks，项目 test_sem76，独立 Git 卷 256 MiB、RWO。预期 Git 更新后、关系库补记及 S07 登记前退出，恢复和重复提交均只产生一个新提交及一个有效构建，能按审批修订追到最终发布和审计。

既有证据见 deploy/verification/76-browser.md 的“同版跨 Pod 恢复和联合变更”。原始 write.log、read.log、status.log、runner.py、job.py 均与原校验清单相符。此次仅在授权合成库以 semantica_runtime 执行 REPEATABLE READ、READ ONLY 事务，确认 transaction_read_only 为 on，查询结束回滚。没有新建或重启 Pod，未重新挂载卷。

### 中断与恢复

|时点（UTC）|实测|
|---|---|
|04:29:46 至 04:29:52|sem76-resume-write-gmb2k（96b11382-3629-4748-9c88-8ab6a9b7c0b9）先发布无场景基线。审批修订 1 后调用提交用例，after_git_commit_hook 在 Git 提交后以 os._exit(0) 直接退出，跳过记账。Git 提交总数从 1 变为 2。|
|04:30:04 起|sem76-resume-read-r9r5x（db3ba634-5082-475b-8233-194b4aedf5be）重新打开共享 Git 目录。HEAD 已前移，父提交与数据库旧头同为 58850358510068ecdbac6a422b768d30859ff4e0。S07 请求总数仍为 1，旧发布 eb6543a3a01844aaa7918b692363f243 仍然生效。|
|04:30:10 前|显式调用 reconcile_zone_c_commit，再重放 commit_approved_revision。两次返回相同提交号和构建号，Git 提交总数仍为 2，S07 请求总数由 1 增至 2。领取该增量构建并成功发布，回滚后再恢复。场景数依次为 1、0、1，提案生效状态同步为真、假、真。|

### 持久化链条

|检查项|只读核对结果|
|---|---|
|提案与批准|prop_83a302636867 的当前、批准及已提交修订均为 1。仅一条修订 drev_1b510e457acd、一条 approve 裁决 ddec_f722ec3eaab3，审批人标识匹配。|
|提交|唯一提交运行 zcr_4692dfa599c8 为 committed，recovered_from_git 为真。唯一提交记录 zcc_fbf664da099742，Git SHA 为 a92dab1f28ee25e32f9c3ed1975c2a570f14d620。修订、裁决、提交运行与提交记录的清单摘要均相等，前三者证据摘要亦相等。|
|有效请求|提案和提交运行指向同一 S07 请求 job_ec299527f9d0。按项目和提交号组成的去重键精确计数为 1。任务 succeeded，attempt 为 1。含基线共两个 S07 请求。|
|生效发布|该 SHA 对应一份 incremental 构建，状态 published，发布号 2ea7092ae2f5435fbfe6d1f5f39295fb 与 knowledge_current 一致。提案、提交运行、提交记录与构建的 Git SHA 一致。|

|审计动作|审计号|UTC 时间|结果|
|---|---|---|---|
|distillation_proposal_approved|aud_b005fc1919f3|04:29:52.074869|success|
|zone_c_revision_reconciled|aud_74b62a3a8035|04:30:08.525464|success|
|build_published|aud_18bb7e1674fd|04:30:09.229466|success|

审批和补记审计的 project_id 为空，单按该列过滤会漏掉前两条。核对时分别用 reason_code 等于 test_sem76:prop_83a302636867:rev1 和 zcr_4692dfa599c8 关联，再按项目及发布号匹配发布审计。

### 尚未验证的条件

两次均为顺序执行的 Job Pod，镜像一致，容器重启计数为 0。首个 Pod 直接调用提交用例，第二个 Pod 显式补记。对应 zone_c_commit 作业 job_1608877e4afa 已记为 succeeded，attempt 为 0。未验证经队列实际领取提交任务、在该中断点重启 worker 后自动恢复的路径。S11-A4 的 worker 重启由 #11 在 44ae364 独立复验。证据仅对应 7c279f8，不推断其他镜像、节点掉电或跨节点调度。
