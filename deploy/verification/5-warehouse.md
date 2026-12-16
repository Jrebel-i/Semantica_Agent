# S05 元数据与血缘（#5）

## S05-A1 与 A3

2026-12-16，c4df3bc，test_dtb_pull、test_dtb_schedule、test_zone_b_* 和 test_lineage_regressions 共 57 项通过。覆盖元数据模板范围、同名表、分区序号、歧义血缘、HTTP 成功但业务失败、空附件、截断及缺失文件。损坏批次不能替换旧目录，发布须核验文件及清单。已知查询恢复轮询，提交结果未知时不自动重发。

test_zone_b_lineage 回放短行、同版本任务冲突和未解析变量，分别得到 SHORT_ROW_DETECTED、TASK_VERSION_TIE 与 UNRESOLVED_VARIABLE，重复解析的血缘摘要和 B3 一致。另在临时副本扩展 test_only_verified_delivery_can_queue_a_candidate。重复发布后 7 个文件的 SHA-256 均不变。直接写入被只读权限拒绝，在本地夹具内注入损坏的 manifest.json 并恢复原权限后，确认返回 409，S07 作业数为 0。恢复原字节后确认成功。

## S05-A2 与补充验收

2026-12-16，44ae364 独立归档，生产前端 c986b843a846，Chromium 131.0.6778.33，1366×800 浅色。使用 test_zone_b_lineage 的合成元数据与任务网关，SQLite 迁移至 0058_synthesis_tasks，本地回环 Uvicorn。只配合成项目拉取凭据，浏览器合成管理员未绑定个人开发密钥。拉取、解析、目录与血缘 API 实际执行，批次 dtb_555bffbd4555。记录的网关 SQL 均指向元数据，未发起业务查询。

- 目录检索 orders，依次选 doris.air_dw.orders 与 hive.air_dw.orders。前者 lineage_only，后者 queryable。同名 net_amt 可依三段表区分，Hive 表显示 net_amt 为普通列，dt 序号 10001 为分区列。跨表候选 1 项，页面要求 S06 人工核对，提示 ETL 与样本交集不能证明键唯一。
- 从 hive.air_dws.sales_summary 选择 total_amt 查上游，依次核对 hive.air_dw.orders.net_amt 和 hive.air_ods.raw_orders.raw_amt。B3 展示任务 8001 v1 L2、8002 v3 L1 及来源，令牌与设置值以 REDACTED 代替。页面说明加工关系不能充当在线 JOIN 证明，无“关联已核验”。
- 在浏览器延迟已成功的血缘刷新响应并忽略取消信号，切纯知识 proj_kb 自动进入业务文档，放行后无数仓详情和旧列。另直访纯知识项目数仓深链显示限制。浏览器外联尝试、页面异常为 0。

DtbPullFlow、ZoneBWarehouseFlow 和 ZoneBLineageFlow 共 19 项通过。

## S05-A4 测试网关与只读交付

44ae364，semantica-agent-test，独立库 sem5_dtb。迁移 Pod sem5-dtb-migrate-dfsv6，验收 Pod sem5-dtb-write-nkwr4，镜像 sha256:c4875e57fc8f623be030d7a3ab694e2130ad11ba783043d107f69b6ee3183677。生产 HttpDtbGatewayClient 连接 Pod 内回环 HTTP 协议替身。使用合成身份和限定的元数据模板，未读取业务行。首次本地预跑缺分页信息被拒，补全测试响应后通过。

- 预期一个批次、两表各一列和一个来源任务。输入为 hive.air_dw.dws_air_ticket_sales_1d.net_sales_amt 和 hive.hotel_dw.dwd_hotel_order_di.room_nights，任务 5001 v9 来自 air_dw。
- 首次轮询时强制结束定时扫描进程，原批 dtb_c13de36df846 保持 polling。分别按调度时间加 2 和 3 分钟重新启动扫描，未修改库中状态。trial_tables、trial_tasks 各提交和下载一次，前者轮询两次，后者一次。仅一批 succeeded，表元数据两行、任务一行，表快照两份。
- 未交付时确认返回 409。单 Pod 的 emptyDir 对应用只读，写探针得到 EROFS。独立导入容器两次发布，应用核验文件成功，摘要均为 7b9d3ac991c908ad739f5b3ee52b45f5166e5f3704fc898ac2aae9949b384e94。重复确认仅返回同一构建任务 job_81a4397cf1ae，未运行后续构建。登录已注销，两容器退出码均为 0。

覆盖进程级中断和恢复。未连接外部 DTB，未验证跨 Pod 存储或真实账号授权。
