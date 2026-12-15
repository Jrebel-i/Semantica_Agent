# 关联质量证明

S06 只支持有序等值键和模板规定的分区等值对齐。维度只沿已核准的唯一直接默认路径继承。额外的有效期谓词和多跳推断不在支持范围内。未获准时保留解释，停用关联和依赖它的指标。

## 授权来源

由独立质量发布方维护 `<resolved_zone_a_snapshot_root>/join_quality/<project_id>/`。在 API 与构建进程上将该子目录单独挂载为只读，禁止项目成员、应用和提案提交人写入。目录不经过用户文档上传。授权依赖挂载和写入权限，SHA-256 只校验内容。不能保障隔离时请保持目录为空。

1. 从项目 Mapping 台账复制关联的完整 `join_scope` 到报告的 `scope`。以下示例中的摘要、批次和时间均为演示。映射摘要覆盖去掉证明指针后的关联定义和按方向排列的两端数据集定义。
2. 在授权质量环境按同版 B 批次覆盖的全部数据核验，按有序完整键和分区联合去重，任一键为空计入空键数。统计同键有效期相交数，无有效期填 0。ManyToOne 必填 right，OneToOne 额外填同结构 left。被核验侧必须非空、无重复、无空键、无时间重叠。禁止以血缘、抽样或人工勾选代替全量核验。
3. 将 UTF-8 JSON 原始字节的 SHA-256 小写十六进制值记作 H。先发布不可变的 `<H>.json`（最多 64 KiB），再原子替换 `<关联名>.active`，内容为 H。示例名为 `air__ticket_terminal.active`。使用普通文件。刷新数据或发现异常前先撤下指针，旧指针不得复用。每次重验发布带新核验时间的新报告。仅有汇总结果，严禁写入原始行或密钥。

```json
{
  "kind": "full_snapshot",
  "scope": {
    "project_id": "proj_dw",
    "batch_id": "example_batch",
    "source_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "mapping_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "ref": "join:air__ticket_terminal",
    "direction": ["tickets", "terminals"],
    "tables": ["hive.air_dw.dwd_air_order_issue_di", "hive.air_dw.dim_client_terminal"],
    "keys": [["terminal_id", "terminal_id"]],
    "alignment": ["day_num", "day_num"],
    "cardinality": "ManyToOne"
  },
  "verified_by": "quality-team",
  "verified_at": "2026-12-15T00:00:00+00:00",
  "expires_at": "2026-12-16T00:00:00+00:00",
  "right": {"rows": 2, "distinct_keys": 2, "null_keys": 0, "overlapping_intervals": 0}
}
```

## 审批与失效

把 H 写入对应 `joins[].quality_report_sha256`，走 S11 修订审批和 Git 提交流程。在审批页核对方向、时间范围、计数和核验人。审批和提交前都会复验，失效时返回 409。S07 将证明连同审批号、修订、人员、证据及文件摘要、Git 提交固定到发布，PG 同时保存到受项目权限保护的证明表。

有 `distill:manage` 权限的成员可在台账撤销，或向 `POST /api/v1/distillation/{project_id}/items/{proposal_id}/revoke-join` 提交 `revision`、`ref`、`report_sha256` 和非空 `reason`。成功返回 `data=true`，与已批证明不符返回 409。撤销按项目和报告摘要永久生效。恢复须重新核验、审批、提交和发布。

读发布时检查来源批次、当前映射、报告、时效和撤销。固定历史版本和回滚都不能绕过禁用。S09 执行前须再取同版本 `read_release`，检查路径与指标资格，检索命中不能作为执行许可。
