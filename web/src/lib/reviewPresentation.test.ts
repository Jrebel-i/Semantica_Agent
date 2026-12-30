import { describe, expect, it } from 'vitest';
import { waitingLabels } from './reviewLabels';
import {
  formatProposerText, formatReviewerText, getLayerSummary, groupFilesByLayer, resolveApproveAction,
  resolvePrimaryStatus, resolveSourcePresentation, summarizeBusinessRisks,
} from './reviewPresentation';

describe('审校来源和责任链', () => {
  it('详情和列表按来源去重，MCP 主动补充不会降级为缺口', () => {
    expect(resolveSourcePresentation({ source: 'gaps', revision_sources: [{ source_kind: 'mcp_supplement' }] }))
      .toEqual({ primaryLabel: 'MCP 主动补充', allLabels: ['MCP 主动补充'], extraCount: 0 });
    expect(resolveSourcePresentation({ source_kinds: ['mcp_correction', 'web_correction', 'ticket'],
      revision_sources: [{ source_kind: 'web_correction' }, { source_kind: 'clarification' }, { source_kind: 'sql' }, { source_kind: 'mcp_gap' }] }))
      .toEqual({ primaryLabel: 'MCP 纠错', extraCount: 5, allLabels: ['MCP 纠错', '用户纠错', '工单演化', '对话澄清', '冷启动', '知识缺口'] });
  });
  it.each([['manual', '手工变更'], ['b_zone_alignment', 'B-C 对齐'], ['migration', '知识迁移'], ['conversation', '对话演化'],
    ['coldstart', '冷启动'], ['correction', '用户纠错'], ['gaps', '知识缺口'], ['constructor', '其他来源']])('回退渠道 %s', (source, expected) => {
    expect(resolveSourcePresentation({ source }).primaryLabel).toBe(expected);
  });
  it('区分起草方式、来源和参与人数，系统无真实贡献人时不伪造账号', () => {
    expect(formatProposerText({ proposer_summary: { display_name: '张三', draft_origin: 'ai_generated' } })).toBe('张三提出（AI 生成初稿）');
    expect(formatProposerText({ source_kinds: ['mcp_supplement'], proposer_summary: { display_name: '林晓', contributor_count: 2 } })).toBe('林晓等 2 人通过 MCP 提出');
    expect(formatProposerText({ source: 'migration', created_by_username: '王五' })).toBe('王五发起文档迁移');
    expect(formatProposerText({ source: 'manual', created_by_username: '李四' })).toBe('李四创建');
    expect(formatProposerText({ source: 'coldstart' })).toBe('系统冷启动发现');
    expect(formatProposerText({ source: 'b_zone_alignment' })).toContain('对齐');
    expect(formatProposerText({ created_by_username: 'worker_bot', proposer_summary: { display_name: null, contributor_count: 0, origin: 'system', draft_origin: 'ai_generated' } }))
      .toBe('系统生成（AI 生成初稿）');
  });
  it('按裁决选择对应人和本地时间', () => {
    expect(formatReviewerText({ status: 'approved', approved_by_username: '王五', approved_at: '2026-12-27T15:30:00' })).toBe('王五批准 · 12-27 15:30');
    expect(formatReviewerText({ status: 'rejected', rejected_by_username: '赵琳', rejected_at: '2026-12-27T17:40:00' })).toBe('赵琳驳回 · 12-27 17:40');
    expect(formatReviewerText({ status: 'pending_review' })).toBe('等待审批');
    expect(formatReviewerText({ status: 'pending_review' }, { canApprove: true })).toBe('等待你审批');
  });
});

describe('单一主状态', () => {
  const approved = { status: 'approved' };
  const pending = { status: 'pending_review' };
  const cases = [
    ['已回滚', 'danger', ['release_rolled_back']],
    ['已被替代', 'neutral', ['release_superseded', 'event_superseded']],
    ['需重新审批', 'danger', ['build_input_changed']],
    ['发布异常', 'danger', ['commit_failed', 'build_failed', 'group_aborted', 'group_needs_reconcile', 'commit_reconcile_required',
      'recovery_incomplete', 'build_policy_blocked', 'build_permission_missing', 'source_revoked', 'source_stale', 'evidence_superseded', 'grain_proof_invalid', 'join_report_invalid']],
    ['构建中', 'amber', ['build_running']],
    ['待构建', 'amber', ['build_queued', 'initial_full_build_required', 'build_queue_locked']],
    ['提交中', 'amber', ['commit_queued', 'dispatch_pending', 'group_committing']],
    ['已批准 · 待提交', 'green', ['group_open', 'group_sealed', 'publish_required', 'approval_required', 'handoff_required', 'evidence_pending']],
  ] as const;
  it('穷尽交付组件中的 30 种原因', () => {
    const reasons = cases.flatMap(([, , values]) => [...values]);
    expect(reasons).toHaveLength(30);
    expect(new Set(Object.values(waitingLabels)).size).toBe(30);
    expect(reasons.sort()).toEqual(Object.keys(waitingLabels).sort());
  });
  for (const [label, tone, reasons] of cases) {
    for (const waiting_reason of reasons) it(`${waiting_reason} → ${label}`, () => {
      const result = resolvePrimaryStatus({ ...approved, delivery_summary: { waiting_reason } });
      expect(result).toMatchObject({ label, tone });
      if (label === '发布异常') expect(result.hint).toBe(waitingLabels[waiting_reason]);
    });
  }
  it('仅证据修订不误报为提交中或待提交 Git', () => {
    expect(resolvePrimaryStatus({ ...approved, commit_status: 'evidence_only', delivery_summary: { waiting_reason: 'dispatch_pending' } }))
      .toMatchObject({ label: '待构建', tone: 'amber', step: 'committed' });
    expect(resolvePrimaryStatus({ ...approved, commit_status: 'evidence_only' }))
      .toMatchObject({ label: '已批准 · 待发布', tone: 'green', step: 'approved' });
    expect(resolvePrimaryStatus({ ...approved, evidence_only: true, delivery_summary: { waiting_reason: 'evidence_pending' } }))
      .toMatchObject({ label: '已批准 · 待发布', tone: 'green', step: 'approved' });
  });
  it.each([['failed', '发布异常'], ['needs_reconcile', '发布异常'], ['committed', '待构建'], ['conflict', '需重新审批'],
    ['queued', '提交中'], ['committing', '提交中'], ['not_committed', '已批准 · 待提交']])('提交状态 %s', (commit_status, label) => {
    expect(resolvePrimaryStatus({ ...approved, commit_status }).label).toBe(label);
  });
  it('生效状态优先于提交和构建，资格独立提示', () => {
    const delivery = { effective: true, current_release: 'r12' };
    const status = resolvePrimaryStatus({ ...approved, delivery, commit_status: 'failed' });
    expect(status).toMatchObject({ label: '已生效', step: 'effective', tone: 'green', hint: 'r12' });
    expect(status.eligibilityNotice).toBeUndefined();
    for (const extra of [{ eligibility: 'blocked' }, { waiting_reason: 'join_report_invalid' }, { waiting_reason: 'grain_proof_invalid' }])
      expect(resolvePrimaryStatus({ ...approved, delivery: { ...delivery, ...extra } }).eligibilityNotice).toContain('取数');
    expect(resolvePrimaryStatus({ ...approved, commit_status: 'committed', delivery: { waiting_reason: 'build_running' } }).step).toBe('building');
    expect(resolvePrimaryStatus(approved).step).toBe('approved');
  });
  it('驳回与待审阻塞优先级', () => {
    expect(resolvePrimaryStatus({ status: 'rejected', blocking_count: 1 })).toEqual({ label: '已驳回', tone: 'danger' });
    const options = { unverifiedCount: 1, hasUnassignedMetric: true, blockingCode: 'CLARIFICATION_REQUIRED' };
    expect(resolvePrimaryStatus({ ...pending, open_conflicts_count: 1 }, options).label).toBe('待解决冲突');
    expect(resolvePrimaryStatus({ ...pending, conflicts: [{ status: 'resolved', resolution_rationale: ' ' }] }).label).toBe('待解决冲突');
    expect(resolvePrimaryStatus(pending, options).label).toBe('待核验');
    expect(resolvePrimaryStatus(pending, { ...options, unverifiedCount: 0 }).label).toBe('待归属');
    expect(resolvePrimaryStatus({ ...pending, blocking_count: 2 }, { blockingCode: 'CLARIFICATION_REQUIRED' }).label).toBe('待澄清');
    expect(resolvePrimaryStatus({ ...pending, blocking_count: 2 }).label).toBe('待补证');
    expect(resolvePrimaryStatus(pending,{blockingCode:'DISTILL_REVIEW_ONLY_BLOCKED'})).toMatchObject({label:'只审阻断',isBlocking:true});
    expect(resolvePrimaryStatus({...pending, impact_summary:{review_only_blocker:true}}).label).toBe('只审阻断');
    expect(resolvePrimaryStatus(pending).label).toBe('待审批');
    expect(resolvePrimaryStatus(pending, { needsDisclosure: true }).hint).toContain('披露');
  });
});

it('按层固定顺序分组，优先显式 layer 与投影并明确仅证据', () => {
  const file_paths = ['other.yml', 'mappings/a', 'ontology/a', 'knowledge/t.md', 'semantic_models/a', 'ontology/b'];
  expect(getLayerSummary({ file_paths }).map(row => [row.label, row.count])).toEqual([
    ['本体', 2], ['语义模型', 1], ['映射', 1], ['知识专题', 1], ['其他文件', 1],
  ]);
  expect(groupFilesByLayer([{ file_path: 'custom/file.yaml', layer: 'ontology' }])[0]).toMatchObject({ layer: 'ontology', label: '本体' });
  expect(getLayerSummary({ file_paths, layer_counts: { semantic: 3 } })).toEqual([{ layer: 'semantic', label: '语义模型', count: 3 }]);
  expect(getLayerSummary({ file_paths, evidence_only: true })[0].label).toContain('仅证据');
});

it('显式低风险等级不误报高风险，高风险去重展示', () => {
  expect(summarizeBusinessRisks({})).toEqual([]);
  expect(summarizeBusinessRisks({ semantic_diffs: [{ risk_level: 'L2', risk_flags: ['formula_changed', 'effective_window_changed'] }] })).toEqual([]);
  expect(summarizeBusinessRisks({ semantic_diff_facts: { items: [{ risk_level: 'L3' }] } })).toHaveLength(1);
  const risk_flags = ['formula_changed', 'removed_required_filters', 'physical_column_remapped', 'asset_removed', 'join_changed',
    'grain_changed', 'binding_filter_changed', 'segment_filter_changed', 'promotion_equivalence_unverified', 'downstream_metrics_affected'];
  const result = summarizeBusinessRisks({ semantic_diffs: [{ risk_level: 'L3', risk_flags }], semantic_diff_facts: { items: [{ risk_flags }] } });
  expect(result).toHaveLength(10);
  expect(result[0]).toContain('公式');
});

it.each([
  [true, true, 'approve_publish', true],
  [true, false, 'approve_commit', false],
  [false, true, 'approve_handoff', false],
  [false, false, 'approve_handoff', false],
] as const)('B1：资产 %s 构建 %s 时普通提案和仅证据的权限返回值无矛盾', (canAlign, canReadBuilds, mode, evidenceAllowed) => {
  const normal = resolveApproveAction({ canAlign, canReadBuilds, evidenceOnly: false });
  expect(normal.enabled).toBe(true);
  if (normal.enabled) {
    expect(normal.primaryMode).toBe(mode);
    expect(normal.allowedModes[0]).toEqual({ mode, label: normal.primaryLabel });
  }
  const evidence = resolveApproveAction({ canAlign, canReadBuilds, evidenceOnly: true });
  if (evidenceAllowed) {
    expect(evidence).toEqual({
      enabled: true,
      primaryMode: 'approve_publish',
      primaryLabel: '批准并发布',
      allowedModes: [{ mode: 'approve_publish', label: '批准并发布' }],
    });
  } else {
    expect(evidence).toEqual({
      enabled: false,
      primaryMode: null,
      primaryLabel: null,
      allowedModes: [],
    });
  }
});
