import { expect, it } from 'vitest';
import {
  CASE_ACTION_LABELS, COMMIT_STATUS_LABELS, CONTRIBUTION_KIND_LABELS, INBOX_ACTION_LABELS,
  PENDING_STATUS_META, PRIORITY_META, PROPOSAL_STATUS_LABELS, RISK_FLAG_LABELS,
  SEMANTIC_CHANGE_LABELS, SEMANTIC_KIND_LABELS, SOURCE_CHANNEL_LABELS, SOURCE_KIND_LABELS,
  VERDICT_OPTIONS, formatShortTime, labelOf,
} from './reviewLabels';

it.each([
  [PROPOSAL_STATUS_LABELS, 'pending_review approved rejected', '待审校 已批准 已驳回'],
  [COMMIT_STATUS_LABELS, 'not_committed queued committing committed conflict needs_reconcile failed evidence_only',
    '待提交 提交已排队 提交中 已提交 基线冲突 待人工对账 提交失败 仅证据'],
  [SOURCE_CHANNEL_LABELS, 'migration manual b_zone_alignment conversation coldstart correction gaps',
    ['知识迁移', '手工变更', 'B-C 对齐', '自主演化', '冷启动', '用户纠错', '知识缺口']],
  [SOURCE_KIND_LABELS, 'interaction clarification correction ticket sql web_correction mcp_gap mcp_correction mcp_supplement',
    ['完整交互', '已完成澄清', '用户纠错', '审定工单', '脱敏历史 SQL', 'Web 用户纠错', '外部 MCP · 知识缺口', '外部 MCP · 结构化纠错', '外部 MCP · 主动补充']],
  [CONTRIBUTION_KIND_LABELS, 'concept business_rule metric mapping', '业务概念 业务规则 指标口径 物理映射'],
  [SEMANTIC_KIND_LABELS, 'concept rule scenario metric pending_metric dataset_field dataset field binding mapping segment join knowledge evidence_only',
    '概念 规则 场景 指标 待绑定指标 数据集与字段 数据集 字段 映射 映射 切片 表关联 知识专题 仅证据'],
  [SEMANTIC_CHANGE_LABELS, 'added removed modified promoted evidence_only', '新增 移除 修订 转正 更新证据'],
  [RISK_FLAG_LABELS, 'asset_removed join_changed removed_required_filters promotion_equivalence_unverified formula_changed physical_column_remapped grain_changed binding_filter_changed segment_filter_changed effective_window_changed downstream_metrics_affected',
    '移除资产 表关联变更 移除必要筛选 转正等价性未核验 公式变更 物理列重新映射 数据粒度变更 映射筛选变更 切片筛选变更 适用条件或有效期变更 影响下游指标'],
  [INBOX_ACTION_LABELS, 'wait_owner wait_system resolve_conflict review_proposal triage none', '等待他人 等待系统 裁决分歧 核对提案 分派事项 已验证闭环'],
  [CASE_ACTION_LABELS, 'merge supplement answered_by_existing defer assign_domain_owner close_duplicate', '合并 补证 已有口径可答 暂缓 指派域负责人 关闭重复'],
] as const)('中文词典覆盖 %s', (map, keys, expected) => {
  expect(keys.split(' ').map(key => labelOf(map, key))).toEqual(typeof expected === 'string' ? expected.split(' ') : expected);
});

it.each(['new_status', '', null, undefined, 0, {}, 'constructor', 'toString', '__proto__'])('未知值 %s 安全回退', value => {
  expect(labelOf(PROPOSAL_STATUS_LABELS, value)).toBe('状态待确认');
  expect(labelOf(PROPOSAL_STATUS_LABELS, value, '未知')).toBe('未知');
});

it.each([
  ['RESOLVED', '已解决', 'green'], ['CONFLICTED', '存在冲突', 'danger'], ['UNRESOLVED', '待补充', 'amber'],
  ['BUDGET_EXHAUSTED', '预算耗尽', 'amber'], ['QUARANTINED', '已隔离', 'neutral'], ['SOURCE_UNAVAILABLE', '来源不可用', 'danger'],
] as const)('%s 有中文下一步', (key, label, tone) => {
  expect(PENDING_STATUS_META[key]).toMatchObject({ label, tone, hint: expect.stringMatching(/[\u4e00-\u9fff]/) });
});

it.each([['P0', '高优先', 'danger'], ['P1', '中优先', 'amber'], ['P2', '常规', 'neutral'], ['P3', '低优先', 'neutral']] as const)(
  '%s 优先级', (key, label, tone) => expect(PRIORITY_META[key]).toEqual({ label, tone }),
);

it('核验结论保留提交值与顺序', () => {
  expect(VERDICT_OPTIONS.map(({ value, label }) => [value, label])).toEqual([
    ['accepted', '采纳'], ['partially_accepted', '部分采纳'], ['rejected', '不采纳'], ['unrelated', '无关'],
  ]);
});

it.each([null, undefined, '', '无效时间', '0', '2026-13-01', '2026-02-30T12:00:00Z'])('忽略无效时间 %s', iso => expect(formatShortTime(iso)).toBe(''));
it('按本地时间显示月日和时分', () => expect(formatShortTime('2026-02-03T04:05:06')).toBe('02-03 04:05'));
