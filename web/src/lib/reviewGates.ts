import type { DistillationProposalDetail } from './distillationApi';
import { VERDICT_OPTIONS } from './reviewLabels';

export interface ConflictSide {
  source_ref?: string;
  doc_id?: string | null;
  version_id?: string | null;
  lines?: string | null;
  claim?: string;
  scope?: string;
  effective_window?: string;
}

export interface ConflictRecord {
  conflict_id?: string;
  target_ref?: string;
  scope?: string;
  effective_window?: string;
  side_a?: ConflictSide;
  side_b?: ConflictSide;
  status?: string;
  resolution_rationale?: string;
}

export interface PendingItemRecord {
  item_id?: string;
  target_ref?: string;
  description?: string;
  required?: boolean;
  status?: string;
  resolution_note?: string;
}

export const isVerifiableSource = (s: Record<string, unknown>) =>
  typeof s.requires_personal_verification === 'boolean' ? s.requires_personal_verification : s.source_channel === 'correction';

export function remainingVerifications(detail: DistillationProposalDetail) {
  const missing = detail.revision_sources?.filter(source => isVerifiableSource(source) &&
    (source.verification_revision !== detail.current_revision || !VERDICT_OPTIONS.some(option => option.value === String(source.verification_conclusion ?? '').trim())));
  return Math.max(detail.personal_verification?.remaining_count ?? 0, missing?.length ?? 0);
}

export function detectBlockingGate(detail: DistillationProposalDetail): {
  blocked: boolean;
  code: string;
  message: string;
} {
  if (detail.impact_summary?.review_only_blocker === true) return {
    blocked: true, code: 'DISTILL_REVIEW_ONLY_BLOCKED', message: '只审阻断提案不能直接批准或提交，请先核对依据并修订草稿。',
  };
  if (detail.synthesis_blocked) return {
    blocked: true, code: 'SYNTHESIS_BLOCKED', message: '跨篇依据尚未核实或版本已变化，请核对迁移任务和归并预览。',
  };
  const issue = Object.values(detail.join_reports ?? {}).find(report => report.error);
  if (issue) return {blocked: true, code: 'JOIN_REPORT_INVALID', message: String(issue.error)};
  const conflicts = (detail.conflicts ?? []) as ConflictRecord[];
  const pendingItems = (detail.pending_items ?? []) as PendingItemRecord[];
  const openConflict = conflicts.some(
    (c) => c.status !== 'resolved' || !String(c.resolution_rationale ?? '').trim(),
  );
  if (openConflict) {
    return {
      blocked: true,
      code: 'DISTILL_CONFLICT_UNRESOLVED',
      message: '存在未裁决或缺少裁决理由的证据冲突，请先完成裁决。',
    };
  }
  const unresolvedPending = pendingItems.some(
    (item) => (item.required ?? true) && item.status !== 'RESOLVED',
  );
  if (unresolvedPending) {
    return {
      blocked: true,
      code: 'DISTILL_BLOCKING_ITEMS_UNRESOLVED',
      message: '存在未解决的必要核验项，暂不允许批准当前修订。',
    };
  }
  if ((detail.unresolved_ambiguities_count ?? 0) > 0) {
    return {
      blocked: true,
      code: 'CLARIFICATION_REQUIRED',
      message: '存在未澄清的对齐歧义候选字段，请先选择唯一候选并保存修订。',
    };
  }
  const evidenceRequiredSources = new Set(['conversation', 'coldstart', 'correction', 'gaps']);
  if (
    (evidenceRequiredSources.has(detail.source) || detail.revision_sources?.some(s=>evidenceRequiredSources.has(String(s.source_channel)))) &&
    (detail.evidence_refs ?? []).length === 0 &&
    (detail.evidence_items ?? []).length === 0
  ) {
    return {
      blocked: true,
      code: 'DISTILL_EVIDENCE_REQUIRED',
      message: '自动生成的沉淀提案必须具备可追溯原文或日志证据后方可批准。',
    };
  }
  if (remainingVerifications(detail)) return { blocked:true, code:'PERSONAL_VERIFICATION_REQUIRED', message:'请先保存当前修订的个人核验结论。' };
  if (detail.blocking_count > 0) return {
    blocked:true, code:'DISTILL_BLOCKING_ITEMS_UNRESOLVED', message:'存在未决事项，请核对本次修订的证据与影响范围。',
  };
  return { blocked: false, code: '', message: '' };
}
