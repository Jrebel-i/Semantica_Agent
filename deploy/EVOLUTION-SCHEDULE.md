# 定时采集完整交互和历史 SQL

入口为后端生产镜像的 `python -m semantica_agent.modules.distillation.scheduler`，每次处理一个已授权项目的一种来源。默认不安装定时任务。仅运维人员在批准相应来源后配置，使用与后端相同的运行环境、数据库角色和发布存储。先完成迁移，确认项目已有当前发布、平台补证模型可用、任务派发器和 worker 正在运行。

以下为 crontab 示例。替换项目、授权维护者的用户 ID 和文件路径，只部署获准的行。每轮及入队时复验 `distill:manage` 和 `ask:chat`。禁止把此命令暴露给可任意填写用户 ID 或文件路径的请求。

```cron
*/15 * * * * python -m semantica_agent.modules.distillation.scheduler --project-id proj_dw --user-id usr_maint --authorized --source interaction --days 7 --limit 50
10 * * * * python -m semantica_agent.modules.distillation.scheduler --project-id proj_dw --user-id usr_maint --authorized --source report --feed /feeds/proj_dw/report.json --days 30 --min-frequency 2
40 * * * * python -m semantica_agent.modules.distillation.scheduler --project-id proj_dw --user-id usr_maint --authorized --source dtb_audit --feed /feeds/proj_dw/audit.json --days 30 --min-frequency 2
```

## 完整交互

仅扫描当前发布下尚在保留期内、已完整记录的最新轮次版本。按 Trace ID 去重，重叠时间窗可重跑。补证时读取脱敏后的问题、最终回答、按序 SQL 及状态，Web 轮次可带同一用户本轮最新十条纠错。以上信息发送至已批准的平台补证网关，不作为可引用定义。正文超出模型预算、来源过期或版本被取代时不自动裁剪或据此发布。工作台的自主演化页面默认选中「完整交互」。核对时间窗并确认授权后，点击「提取完整交互」即可手动运行。手动和定时采集按 Trace ID 共同去重。若只需要澄清、纠错等摘要，请改选「摘要线索」并重新确认授权。

## 历史 SQL 投递

仅支持数仓项目。由获授权的报表或 DTB 审计导出端先脱敏，向项目专属只读挂载目录原子替换 UTF-8 JSON 文件。调度器不访问数仓、不使用个人密钥或项目拉取密钥，永不执行导入 SQL。文件不超过 1 MiB，包含 1 到 100 条记录。下例适用于 `report`，审计文件填写 `dtb_audit`。替换为当前时间窗内带时区的时间、项目已发布的三段表名和实际列名。

```json
{
  "project_id": "proj_dw",
  "source": "report",
  "records": [
    {"source_id": "run-1", "occurred_at": "2026-12-27T01:00:00Z", "dialect": "Doris", "sql": "SELECT SUM(net_sales_amt) FROM hive.air_dw.dws_air_ticket_sales_1d"},
    {"source_id": "run-2", "occurred_at": "2026-12-28T01:00:00Z", "dialect": "Doris", "sql": "SELECT SUM(net_sales_amt) FROM hive.air_dw.dws_air_ticket_sales_1d"}
  ]
}
```

每条执行记录使用来源内稳定且唯一的 `source_id`，方言为 `Doris` 或 `Presto`。默认按映射与粒度校验，单批中新出现的同模板记录达到 `--min-frequency` 后送交补证。模型只接收模板摘要、频次、来源标记和独立证据。尚无映射时可额外传 `--discovery`，仅累计 B 区模板频次，供模板列表审查，不触发模型调用。

## 核对与停用

`--days` 为向前回看 1 至 90 天，`--limit` 为每轮上限 1 至 100。检查标准输出的扫描编号和统计、工作台对应通道的扫描记录和待审稿。输入无效、读取失败或部分 SQL 校验失败时退出码非零，已成功入队的记录可安全重放。删除对应定时任务可停止后续扫描。撤销授权时同步核对已派发任务与待审稿。
