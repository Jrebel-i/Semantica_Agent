import type { components } from '../api/schema.generated';

type Delivery=components['schemas']['RevisionDelivery'];
export const waitingLabels:Record<NonNullable<Delivery['waiting_reason']>,string>={
  commit_reconcile_required:'提交待补记',commit_failed:'提交失败',dispatch_pending:'等待分派',commit_queued:'提交已排队',
  recovery_incomplete:'恢复未完成',build_failed:'构建失败',release_rolled_back:'发布已回滚',release_superseded:'发布已被替代',
  build_running:'构建中',build_queued:'构建已排队',event_superseded:'事件已被替代',initial_full_build_required:'需要首次全量构建',
  build_queue_locked:'构建队列已锁定',build_permission_missing:'缺少构建权限',group_open:'提交组待封组',group_sealed:'提交组已封组',
  group_committing:'提交组写入中',group_aborted:'提交组已中止',group_needs_reconcile:'提交组待人工对账',publish_required:'等待发布',
  approval_required:'等待批准',handoff_required:'等待移交',evidence_pending:'证据待处理',evidence_superseded:'证据已被替代',
  source_revoked:'来源已撤回',source_stale:'来源已过期',grain_proof_invalid:'粒度证明失效',join_report_invalid:'关联证明失效',
  build_policy_blocked:'构建策略阻塞',build_input_changed:'构建输入已变化',
};
const eligibility={eligible:'可取数',blocked:'已阻塞',unknown:'未知',not_applicable:'不适用'};
export function DeliveryV2Badge({delivery:d,reconcile,disabled}:{delivery:Delivery;reconcile:(id:string)=>void;disabled:boolean}) {
  const needs=d.waiting_reason==='group_needs_reconcile' || d.state?.toUpperCase()==='NEEDS_RECONCILE' || d.stage?.toUpperCase()==='NEEDS_RECONCILE';
  return <section className="flex flex-wrap items-center gap-3 text-sm">
    <span>发布覆盖 · {d.effective?'已覆盖':'未覆盖'}</span><span>取数资格 · {eligibility[d.eligibility] ?? '未知'}</span>
    {d.waiting_reason && <span>{waitingLabels[d.waiting_reason] ?? '等待原因未知'}</span>}
    {d.blocking_reasons?.map(reason=><small key={reason}>{reason}</small>)}
    {needs && d.group_id && <button disabled={disabled} className="wb-btn wb-btn-border" onClick={()=>reconcile(d.group_id!)}>人工对账</button>}
  </section>;
}
