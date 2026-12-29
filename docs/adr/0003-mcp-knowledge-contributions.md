# 0003 外部 MCP 知识贡献与个人回执

**已采纳。** 外部 Agent 可以代用户提出知识建议，沿用 Web 的调查、审校和发布流程。本决策仅放宽 [ADR 0002](0002-pg-hybrid-retrieval.md) 第 5 条对外部工具总数的限制。原十项的名称、入参和行为全部兼容，S17 定位与取数规则、固定发布、实时授权和项目隔离继续有效。

## 会话和显式委托（选项 1）

在线 `TurnSession` 仍为 10 项。外部 `McpSession` 在原目录末尾增加三项，原决策完整授权时共 13 项。后续 [ADR 0006](0006-knowledge-proposal-review.md) 增加独立授权的交互回传工具，现为最多 14 项。`tools/list` 按当前能力展示，`tools/call` 独立复核会话、项目、用户 `ask:chat` 和本人 SA 的有效授权。在线调用扩展项返回 `TOOL_UNAVAILABLE`。

主动提交会持久化用户意见，可能消耗项目调查预算。用户签发 SA 时须显式勾选布尔能力 `allow_knowledge_contributions`，维护者须在项目治理的演化策略中独立开启 `allow_mcp_knowledge_contributions`。两者默认均为 `false`，旧 SA 不自动获得授权。任一关闭就隐藏并拒绝两项提交。保留九项 RBAC，不从检索、取数或 CLI 演化线索授权推导贡献权。项目关闭主动贡献后，当前仍有权的本人可继续查历史回执。

| 外部工具 | 前置条件与结果 |
| --- | --- |
| 11 `submit_knowledge_correction` | 先 `search_knowledge`。必填 `target_entity_ref`，仅接受当前检索上下文实际返回、符合澄清选择且在固定发布中仍获准的 `concept:` 或 `metric:` 资产 |
| 12 `submit_knowledge_supplement` | 先 `search_knowledge` 查重，范围覆盖 C 区。成功零命中可提交，检索失败、无有效发布或无权不能按零命中处理 |
| 13 `get_feedback_status` | 纯只读，无需首搜或绑定新发布。优先用 `receipt_id` 查个人单条，兼容 `item_id` 查事项下本人各条，无编号查最近记录 |

两项提交前向用户展示脱敏建议并取得明确确认。新登记成功时保留当前检索上下文和会话，使本会话未执行的 SQL 计划失效，包括已确认的计划。重放、失败和查回执均不改变计划。原 `report_knowledge_gap` 仍按原授权登记、重放并终止本轮业务，查回执不会恢复取数。

## 复用四个通道（增强版方案 A）

`channel` 决定处理流程，保留 `correction`、`gaps`、`conversation`、`coldstart`。补充与缺口共用补证流程，无需第五个通道。服务端在归并前冻结 `source_kind`，区分 `correction` 下的 `mcp_correction` 和 `gaps` 下的 `mcp_supplement`、`mcp_gap`。补充另以 `contribution_kind` 区分 `concept`、`business_rule`、`metric`、`mapping`。

`mcp_correction` 和 `mcp_supplement` 始终执行 `manual_all`。共享提案、重生成、批量及仅证据修订均继承人工审校要求。逐条核验个人主张并关联批准修订与实际发布，传统缺口保留线索语义。事项更新不能证明本人意见获采纳。提交不修改当前发布，也不授予取数、审校或直接写入 C 区的权限。

[工具契约 §3](../../init/Semantica%20Api%20And%20Mcp%20Contracts.md)规定输入输出。[S08](../specs/08-retrieval-mcp.md)负责会话与证据，[S11](../specs/11-distillation.md)负责登记、调查、核验与回执，[S18](../specs/18-workbench-ui.md)负责授权和审校交互。
