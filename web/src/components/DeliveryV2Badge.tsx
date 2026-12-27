import type { components } from '../api/schema.generated';
import { labelOf } from '../lib/reviewLabels';
import { StatusBadge } from './ui/StatusBadge';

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

const eligibility = {
  eligible: '可取数', blocked: '已阻塞', unknown: '未知', not_applicable: '不适用',
} satisfies Record<Delivery['eligibility'], string>;

export function DeliveryV2Badge({ delivery, reconcile, disabled }: {
  delivery: Delivery;
  reconcile: (id: string) => void;
  disabled: boolean;
}) {
  const { effective, eligibility: access, waiting_reason: waiting, group_id: groupId } = delivery;
  const needsReconcile = waiting === 'group_needs_reconcile' ||
    delivery.state?.toUpperCase() === 'NEEDS_RECONCILE' || delivery.stage?.toUpperCase() === 'NEEDS_RECONCILE';
  const accessTone = access === 'eligible' ? 'green' : access === 'blocked' ? 'danger' : 'neutral';

  return (
    <section aria-label="交付状态" className="flex min-w-0 flex-wrap items-center gap-2 rounded-xl border border-[var(--line)] bg-[var(--sheet)] px-3 py-2">
      <StatusBadge tone={effective ? 'green' : 'neutral'}>发布覆盖 · {effective ? '已覆盖' : '未覆盖'}</StatusBadge>
      <StatusBadge tone={accessTone}>取数资格 · {labelOf(eligibility, access, '未知')}</StatusBadge>
      {waiting && <StatusBadge tone="amber">{labelOf(waitingLabels, waiting, '等待原因未知')}</StatusBadge>}
      {needsReconcile && groupId && (
        <button type="button" disabled={disabled} className="wb-btn wb-btn-border ml-auto" onClick={() => reconcile(groupId)}>
          人工对账
        </button>
      )}
      {!!delivery.blocking_reasons?.length && (
        <ul className="w-full rounded-lg bg-[var(--warm)] px-3 py-2 text-xs leading-relaxed text-[var(--warning)]">
          {delivery.blocking_reasons.map((reason, index) => <li key={index}>{reason}</li>)}
        </ul>
      )}
    </section>
  );
}
