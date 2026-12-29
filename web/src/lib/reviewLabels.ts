import type { components } from '../api/schema.generated';
import type { CaseAction, InboxRow } from './distillationApi';

type BadgeMeta = { label: string; tone: 'green' | 'amber' | 'danger' | 'neutral' };

export function labelOf(map: Readonly<Record<string, string>>, value?: unknown, fallback = '状态待确认'): string {
  return typeof value === 'string' && Object.hasOwn(map, value) ? map[value] : fallback;
}

type Delivery = components['schemas']['RevisionDelivery'];
export const waitingLabels: Record<NonNullable<Delivery['waiting_reason']>, string> = {
  commit_reconcile_required:'提交待补记',commit_failed:'提交失败',dispatch_pending:'等待分派',commit_queued:'提交已排队',
  recovery_incomplete:'恢复未完成',build_failed:'构建失败',release_rolled_back:'发布已回滚',release_superseded:'发布已被替代',
  build_running:'构建中',build_queued:'构建已排队',event_superseded:'事件已被替代',initial_full_build_required:'需要首次全量构建',
  build_queue_locked:'构建队列已锁定',build_permission_missing:'缺少构建权限',group_open:'提交组待封组',group_sealed:'提交组已封组',
  group_committing:'提交组写入中',group_aborted:'提交组已中止',group_needs_reconcile:'提交组待人工对账',publish_required:'等待发布',
  approval_required:'等待批准',handoff_required:'等待移交',evidence_pending:'证据待处理',evidence_superseded:'证据已被替代',
  source_revoked:'来源已撤回',source_stale:'来源已过期',grain_proof_invalid:'粒度证明失效',join_report_invalid:'关联证明失效',
  build_policy_blocked:'构建策略阻塞',build_input_changed:'构建输入已变化',
};

export const PROPOSAL_STATUS_LABELS = {
  pending_review: '待审校', approved: '已批准', rejected: '已驳回',
};

export const COMMIT_STATUS_LABELS = {
  not_committed: '待提交', queued: '提交已排队', committing: '提交中', committed: '已提交',
  conflict: '基线冲突', needs_reconcile: '待人工对账', failed: '提交失败', evidence_only: '仅证据',
};

export const PENDING_STATUS_META = {
  RESOLVED: { label: '已解决', hint: '已完成核验，可继续审校其他事项。', tone: 'green' },
  CONFLICTED: { label: '存在冲突', hint: '请并列核对同一范围内的证据，再裁决分歧。', tone: 'danger' },
  UNRESOLVED: { label: '待补充', hint: '请补充证据或填写人工核对说明。', tone: 'amber' },
  BUDGET_EXHAUSTED: { label: '预算耗尽', hint: '请缩小检索范围后重试，或人工核对。', tone: 'amber' },
  QUARANTINED: { label: '已隔离', hint: '该来源未入稿，请核对隔离清单。', tone: 'neutral' },
  SOURCE_UNAVAILABLE: { label: '来源不可用', hint: '请检查来源版本、索引和访问权限，修复后重试。', tone: 'danger' },
} satisfies Record<string, BadgeMeta & { hint: string }>;

export const SOURCE_CHANNEL_LABELS = {
  migration: '知识迁移', manual: '手工变更', b_zone_alignment: 'B-C 对齐', conversation: '自主演化',
  coldstart: '冷启动', correction: '用户纠错', gaps: '知识缺口',
};

export const SOURCE_KIND_LABELS = {
  interaction: '完整交互', clarification: '已完成澄清', correction: '用户纠错', ticket: '审定工单', sql: '脱敏历史 SQL',
  web_correction: 'Web 用户纠错', mcp_gap: '外部 MCP · 知识缺口',
  mcp_correction: '外部 MCP · 结构化纠错', mcp_supplement: '外部 MCP · 主动补充',
};

export const CONTRIBUTION_KIND_LABELS = {
  concept: '业务概念', business_rule: '业务规则', metric: '指标口径', mapping: '物理映射',
};

export const SEMANTIC_KIND_LABELS = {
  concept: '概念', rule: '规则', scenario: '场景', metric: '指标', pending_metric: '待绑定指标',
  dataset_field: '数据集与字段', dataset: '数据集', field: '字段', binding: '映射', mapping: '映射',
  segment: '切片', join: '表关联', knowledge: '知识专题', evidence_only: '仅证据',
};

export const SEMANTIC_CHANGE_LABELS = {
  added: '新增', removed: '移除', modified: '修订', promoted: '转正', evidence_only: '更新证据',
};

export const RISK_FLAG_LABELS = {
  asset_removed: '移除资产', join_changed: '表关联变更', removed_required_filters: '移除必要筛选',
  promotion_equivalence_unverified: '转正等价性未核验', formula_changed: '公式变更',
  physical_column_remapped: '物理列重新映射', grain_changed: '数据粒度变更',
  binding_filter_changed: '映射筛选变更', segment_filter_changed: '切片筛选变更',
  effective_window_changed: '适用条件或有效期变更', downstream_metrics_affected: '影响下游指标',
};

export const INBOX_ACTION_LABELS = {
  recover_commit: '恢复提交', recover_build: '重试发布构建',
  wait_owner: '等待他人', wait_system: '等待系统', resolve_conflict: '裁决分歧',
  review_proposal: '核对提案', triage: '分派事项', none: '已验证闭环',
} satisfies Record<InboxRow['next_action'], string>;

export const PRIORITY_META = {
  P0: { label: '高优先', tone: 'danger' }, P1: { label: '中优先', tone: 'amber' },
  P2: { label: '常规', tone: 'neutral' }, P3: { label: '低优先', tone: 'neutral' },
} satisfies Record<InboxRow['priority'], BadgeMeta>;

export const VERDICT_OPTIONS = [
  { value: 'accepted', label: '采纳' }, { value: 'partially_accepted', label: '部分采纳' },
  { value: 'rejected', label: '不采纳' }, { value: 'unrelated', label: '无关' },
] as const;

export const CASE_ACTION_LABELS = {
  merge: '合并', supplement: '补证', answered_by_existing: '已有口径可答', defer: '暂缓',
  assign_domain_owner: '指派域负责人', close_duplicate: '关闭重复',
} satisfies Record<CaseAction['action'], string>;

export function formatShortTime(iso?: string | null): string {
  if (!iso || !/^\d{4}-\d{2}-\d{2}(?:[T ]|$)/.test(iso)) return '';
  // Date normalizes impossible dates such as February 30 into the next month.
  const day = iso.slice(0, 10);
  const calendar = new Date(day);
  if (Number.isNaN(calendar.getTime()) || calendar.toISOString().slice(0, 10) !== day) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
