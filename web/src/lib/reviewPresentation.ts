import type { DistillationProposalDetail } from './distillationApi';
import { COMMIT_STATUS_LABELS, formatShortTime, labelOf, SOURCE_CHANNEL_LABELS, waitingLabels } from './reviewLabels';

export type ProposalProjectionExtras = {
  source_kinds?: string[];
  proposer_summary?: {
    display_name?: string | null;
    contributor_count?: number;
    origin?: 'feedback' | 'migration' | 'alignment' | 'coldstart' | 'manual' | 'system';
    draft_origin?: 'ai_generated' | 'human_authored' | 'system_aligned';
  } | null;
  layer_counts?: Record<string, number>;
  evidence_only?: boolean;
  delivery_summary?: {
    effective?: boolean;
    waiting_reason?: string | null;
    state?: string | null;
    stage?: string | null;
    current_release?: string | null;
    eligibility?: string | null;
  } | null;
  personal_verification?: { required_count: number; completed_count: number; remaining_count: number } | null;
  related_cases?: Array<{ case_id: string; generation: number; status: string; has_conflict?: boolean; priority?: string; title?: string }>;
};

type DeliverySummary = NonNullable<ProposalProjectionExtras['delivery_summary']>;
type Delivery = NonNullable<DistillationProposalDetail['delivery']>;
type Proposal = ProposalProjectionExtras & Partial<Omit<DistillationProposalDetail, keyof ProposalProjectionExtras | 'delivery'>> & {
  delivery?: (DeliverySummary & Partial<Omit<Delivery, keyof DeliverySummary>>) | null;
  risk_flags?: string[];
  risk_level?: string;
};
const channels = { ...SOURCE_CHANNEL_LABELS, conversation: '对话演化' };
const kinds = {
  mcp_correction: 'MCP 纠错', mcp_supplement: 'MCP 主动补充', mcp_gap: '知识缺口',
  web_correction: '用户纠错', correction: '用户纠错', clarification: '对话澄清', ticket: '工单演化', sql: '冷启动',
};
function sourceKinds(p: Proposal) {
  return [...(p.source_kinds ?? []), ...(p.revision_sources ?? []).map(row => String(row.source_kind ?? ''))];
}
export function resolveSourcePresentation(p: Proposal) {
  const allLabels = [...new Set(sourceKinds(p).map(kind => labelOf(kinds, kind, '')).filter(Boolean))];
  if (!allLabels.length) allLabels.push(labelOf(channels, p.source, '其他来源'));
  return { primaryLabel: allLabels[0], extraCount: allLabels.length - 1, allLabels };
}

type PrimaryStatus = {
  label: string;
  tone: 'green' | 'amber' | 'danger' | 'neutral';
  hint?: string;
  step?: 'approved' | 'committed' | 'building' | 'effective' | 'failed';
  eligibilityNotice?: string;
  isBlocking?: boolean;
};
const failures = new Set([
  'commit_failed', 'build_failed', 'group_aborted', 'group_needs_reconcile', 'commit_reconcile_required',
  'recovery_incomplete', 'build_policy_blocked', 'build_permission_missing', 'source_revoked', 'source_stale',
  'evidence_superseded', 'grain_proof_invalid', 'join_report_invalid',
]);
export function resolvePrimaryStatus(p: Proposal, options: {
  blockingCode?: string; unverifiedCount?: number; hasUnassignedMetric?: boolean; needsDisclosure?: boolean;
} = {}): PrimaryStatus {
  if (p.status === 'rejected') return { label: '已驳回', tone: 'danger' };
  if (p.status === 'pending_review') {
    const code = options.blockingCode ?? '';
    const blocked = (label: string): PrimaryStatus => ({ label, tone: 'amber', isBlocking: true });
    if (code === 'DISTILL_REVIEW_ONLY_BLOCKED' || p.impact_summary?.review_only_blocker === true) return blocked('只审阻断');
    if (code === 'DISTILL_CONFLICT_UNRESOLVED' || code === 'conflict' || (p.open_conflicts_count ?? 0) > 0 ||
        p.conflicts?.some(row => row.status !== 'resolved' || !String(row.resolution_rationale ?? '').trim()) ||
        p.related_cases?.some(row => row.has_conflict)) return { ...blocked('待解决冲突'), tone: 'danger' };
    if ((options.unverifiedCount ?? p.personal_verification?.remaining_count ?? 0) > 0) return blocked('待核验');
    if (options.hasUnassignedMetric) return blocked('待归属');
    if (code === 'CLARIFICATION_REQUIRED' || (p.unresolved_ambiguities_count ?? 0) > 0) return blocked('待澄清');
    if (['DISTILL_EVIDENCE_REQUIRED', 'DISTILL_BLOCKING_ITEMS_UNRESOLVED', 'SYN_BLOCKED', 'SYNTHESIS_BLOCKED', 'JOIN_REPORT_INVALID'].includes(code) ||
        p.synthesis_blocked || (p.blocking_count ?? 0) > 0) return blocked('待补证');
    return options.needsDisclosure ? { ...blocked('待审批'), hint: '请先确认披露范围。' } : { label: '待审批', tone: 'amber' };
  }
  if (p.status !== 'approved') return { label: '状态待确认', tone: 'neutral' };
  const delivery = p.delivery ?? p.delivery_summary;
  const reason = delivery?.waiting_reason ?? '';
  const commit = p.commit_status;
  const isEvidenceOnly = Boolean(p.evidence_only || commit === 'evidence_only' || p.delivery?.evidence_only || p.impact_summary?.evidence_only === true);
  const hint = labelOf(waitingLabels, reason, labelOf(COMMIT_STATUS_LABELS, commit, ''));
  if (delivery?.effective) {
    const invalid = reason === 'grain_proof_invalid' || reason === 'join_report_invalid';
    return {
      label: '已生效', tone: 'green', step: 'effective', hint: delivery.current_release || undefined,
      eligibilityNotice: delivery.eligibility === 'blocked' || invalid ? '取数资格受限，暂不可取数。' : undefined,
    };
  }
  if (reason === 'release_rolled_back') return { label: '已回滚', tone: 'danger', step: 'failed', hint };
  if (['release_superseded', 'event_superseded'].includes(reason)) return { label: '已被替代', tone: 'neutral', hint };
  if (commit === 'conflict' || reason === 'build_input_changed') return { label: '需重新审批', tone: 'danger', step: 'failed', hint };
  if (commit === 'failed' || commit === 'needs_reconcile' || failures.has(reason))
    return { label: '发布异常', tone: 'danger', step: 'failed', hint };
  if (reason === 'build_running') return { label: '构建中', tone: 'amber', step: 'building' };
  if (isEvidenceOnly) {
    if (['dispatch_pending', 'build_queued', 'initial_full_build_required', 'build_queue_locked'].includes(reason))
      return { label: '待构建', tone: 'amber', step: 'committed', hint };
    return { label: '已批准 · 待发布', tone: 'green', step: 'approved', hint: hint || undefined };
  }
  if (commit === 'committed' || ['build_queued', 'initial_full_build_required', 'build_queue_locked'].includes(reason))
    return { label: '待构建', tone: 'amber', step: 'committed', hint };
  if (commit === 'queued' || commit === 'committing' || ['commit_queued', 'dispatch_pending', 'group_committing'].includes(reason))
    return { label: '提交中', tone: 'amber', step: 'committed', hint };
  return { label: '已批准 · 待提交', tone: 'green', step: 'approved', hint: hint || undefined };
}

export function formatProposerText(p: Proposal): string {
  const summary = p.proposer_summary;
  const origin = summary?.origin ?? p.source;
  if (origin === 'coldstart') return '系统冷启动发现';
  if (origin === 'alignment' || origin === 'b_zone_alignment') return '系统发起 B-C 对齐';
  if (summary && !summary.display_name?.trim() && (summary.contributor_count ?? 0) === 0) {
    return summary.draft_origin === 'ai_generated' ? '系统生成（AI 生成初稿）' : '系统生成';
  }
  const name = summary?.display_name?.trim() || p.created_by_username?.trim() || '系统';
  const count = summary?.contributor_count ?? 1;
  const who = count > 1 ? `${name}等 ${count} 人` : name;
  const suffix = summary?.draft_origin === 'ai_generated' ? '（AI 生成初稿）' : '';
  if (origin === 'migration') return `${who}发起文档迁移${suffix}`;
  if (origin === 'manual') return `${who}创建${suffix}`;
  const via = sourceKinds(p).some(kind => kind.startsWith('mcp_')) ? '通过 MCP ' : '';
  return `${who}${via}提出${suffix}`;
}
export function formatReviewerText(p: Proposal, options: { canApprove?: boolean } = {}): string {
  const rejected = p.status === 'rejected';
  if (!rejected && p.status !== 'approved') return options.canApprove ? '等待你审批' : '等待审批';
  const reviewer = rejected ? p.rejected_by_username : p.approved_by_username;
  const time = formatShortTime(rejected ? p.rejected_at : p.approved_at);
  return `${reviewer || '已'}${rejected ? '驳回' : '批准'}${time ? ` · ${time}` : ''}`;
}

const layers = [
  { layer: 'ontology', label: '本体', prefix: 'ontology' },
  { layer: 'semantic', label: '语义模型', prefix: 'semantic_models' },
  { layer: 'mapping', label: '映射', prefix: 'mappings' },
  { layer: 'knowledge', label: '知识专题', prefix: 'knowledge' },
  { layer: 'other', label: '其他文件', prefix: 'other' },
] as const;
type Layer = typeof layers[number]['layer'];
function resolveLayer(file: string | { file_path: string; layer?: string }): Layer {
  if (typeof file !== 'string' && file.layer) {
    const matched = layers.find(row => row.layer === file.layer || row.prefix === file.layer);
    if (matched) return matched.layer;
  }
  const path = (typeof file === 'string' ? file : file.file_path).replace(/^c_zone\//, '');
  return layers.find(row => path.startsWith(`${row.prefix}/`))?.layer ?? 'other';
}
export function groupFilesByLayer<T extends string | { file_path: string; layer?: string }>(files: readonly T[]) {
  const groups = new Map<Layer, T[]>();
  for (const file of files) {
    const layer = resolveLayer(file);
    const group = groups.get(layer) ?? [];
    group.push(file);
    groups.set(layer, group);
  }
  return layers.flatMap(({ layer, label }) => {
    const grouped = groups.get(layer);
    return grouped ? [{ layer, label, files: grouped }] : [];
  });
}
export function getLayerSummary(p: Proposal): Array<{ layer: Layer; label: string; count: number }> {
  if (p.evidence_only || p.commit_status === 'evidence_only' || p.delivery?.evidence_only || p.impact_summary?.evidence_only === true)
    return [{ layer: 'other', label: '仅证据', count: 0 }];
  if (!p.layer_counts) return groupFilesByLayer(p.file_paths ?? []).map(({ layer, label, files }) => ({ layer, label, count: files.length }));
  const counts = new Map<Layer, number>();
  for (const [key, value] of Object.entries(p.layer_counts)) {
    const layer = layers.find(row => row.layer === key || row.prefix === key)?.layer ?? 'other';
    counts.set(layer, (counts.get(layer) ?? 0) + value);
  }
  return layers.flatMap(({ layer, label }) => {
    const count = counts.get(layer) ?? 0;
    return count > 0 ? [{ layer, label, count }] : [];
  });
}

const risks = {
  formula_changed: '计算公式变更，可能影响指标结果。', removed_required_filters: '必要筛选已移除，统计范围可能扩大。',
  physical_column_remapped: '物理列映射变更，请核对取数来源。', asset_removed: '移除资产可能导致现有引用失效。',
  join_changed: '表关联变更，请核对重复或遗漏记录。', grain_changed: '数据粒度变更，请核对汇总口径。',
  binding_filter_changed: '映射筛选条件已变更。', segment_filter_changed: '切片筛选条件已变更。',
  promotion_equivalence_unverified: '转正前后的口径等价性尚未核验。', downstream_metrics_affected: '本次变更会影响下游指标。',
};
export function summarizeBusinessRisks(detail: Proposal): string[] {
  const facts = detail.semantic_diff_facts;
  const rows = [detail, detail.impact_summary, facts, ...(detail.semantic_diffs ?? []), ...(Array.isArray(facts?.items) ? facts.items : [])];
  const messages = new Set<string>();
  let high = false;
  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    const explicitLevel = typeof row.risk_level === 'string' && row.risk_level.trim() ? row.risk_level.trim() : null;
    if (explicitLevel && explicitLevel !== 'L3') continue;
    if (explicitLevel === 'L3') high = true;
    if (!Array.isArray(row.risk_flags)) continue;
    for (const flag of row.risk_flags) {
      const message = labelOf(risks, flag, '');
      if (message) messages.add(message);
    }
  }
  return high && !messages.size ? ['本次变更为高风险，请复核业务影响。'] : [...messages];
}

export type ApproveModeOption = { mode: 'approve_publish' | 'approve_commit' | 'approve_handoff'; label: string };
export type ApproveActionResolution =
  | { enabled: true; primaryMode: ApproveModeOption['mode']; primaryLabel: string; allowedModes: ApproveModeOption[] }
  | { enabled: false; primaryMode: null; primaryLabel: null; allowedModes: [] };

export function resolveApproveAction({ canAlign, canReadBuilds, evidenceOnly }: {
  canAlign: boolean; canReadBuilds: boolean; evidenceOnly: boolean;
}): ApproveActionResolution {
  const publish: ApproveModeOption = { mode: 'approve_publish', label: '批准并发布' };
  const commit: ApproveModeOption = { mode: 'approve_commit', label: '批准并提交' };
  const handoff: ApproveModeOption = { mode: 'approve_handoff', label: '批准并移交' };
  const allowedModes: ApproveModeOption[] = [
    ...(canAlign && canReadBuilds ? [publish] : []),
    ...(canAlign && !evidenceOnly ? [commit] : []),
    ...(!evidenceOnly ? [handoff] : []),
  ];
  if (!allowedModes.length) {
    return { enabled: false, primaryMode: null, primaryLabel: null, allowedModes: [] };
  }
  return { enabled: true, primaryMode: allowedModes[0].mode, primaryLabel: allowedModes[0].label, allowedModes };
}
