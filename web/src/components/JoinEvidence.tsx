import { useEffect, useRef, useState } from 'react';
import { type ApiResult, apiRequest, RequestGenerationGuard } from '../lib/apiClient';
import type { components } from '../api/schema.generated';
import type { DistillationProposalDetail } from '../lib/distillationApi';

type Evidence = Record<string, unknown>;

function Counts({ label, side }: { label: string; side: unknown }) {
  if (!side || typeof side !== 'object') return null;
  const counts = side as Evidence;
  return <p>{label}共 {String(counts.rows)} 行，唯一键 {String(counts.distinct_keys)}，
    空键 {String(counts.null_keys)}，有效期重叠 {String(counts.overlapping_intervals)}</p>;
}

export function JoinEvidence({ proof }: { proof: Evidence }) {
  if (proof.error) return <p role="alert">{String(proof.error)}</p>;
  const scope = proof.scope as Evidence;
  return <div className="space-y-1 break-all text-xs leading-5">
    <p>全量快照 · {String(scope.cardinality)} · {String(scope.batch_id)}</p>
    {Array.isArray(scope.tables) && <p>{scope.tables.join(' → ')}</p>}
    <p>物理键对 {JSON.stringify(scope.keys)} · 分区对齐 {JSON.stringify(scope.alignment ?? '无分区')}</p>
    <Counts label="左侧" side={proof.left} />
    <Counts label="右侧" side={proof.right} />
    <p>核验人 {String(proof.verified_by)} · 截止 {String(proof.expires_at)}</p>
    {proof.proposal_id != null && <p>审校人 {String(proof.reviewer_user_id)} · {String(proof.proposal_id)} · 修订 {String(proof.revision)}</p>}
    <details>
      <summary className="cursor-pointer text-[var(--accent)]">核对报告与来源摘要</summary>
      <p>报告 · {String(proof.report_sha256)}</p>
      <p>映射 · {String(scope.mapping_sha256)}</p>
      <p>来源 · {String(scope.source_sha256)}</p>
    </details>
  </div>;
}

export function ReviewJoin({ detail, name, proof, refresh, onDenied }: {
  onDenied: (result: ApiResult<boolean>) => void;
  detail: DistillationProposalDetail; name: string; proof: Evidence; refresh?: () => void;
}) {
  const [message, setMessage] = useState('');
  const [loading, setLoading] = useState(false);
  const guard = useRef(new RequestGenerationGuard()).current;
  useEffect(() => () => guard.abort(), [guard]);

  async function revoke(reason: string) {
    if (!reason || loading || typeof proof.report_sha256 !== 'string') return;
    const { generation, signal } = guard.next();
    setLoading(true);
    const body: components['schemas']['RevokeJoinRequest'] = {
      revision: detail.current_revision, ref: name, report_sha256: proof.report_sha256, reason,
    };
    const path = '/api/v1/distillation/' + encodeURIComponent(detail.project_id)
      + '/items/' + encodeURIComponent(detail.proposal_id) + '/revoke-join';
    const result = await apiRequest<boolean>(path, { method: 'POST', body, signal });
    if (!guard.isCurrent(generation)) return;
    setLoading(false);
    if (result.ok) refresh?.();
    else if (result.httpStatus === 401 || result.httpStatus === 403) onDenied(result);
    else setMessage(result.message);
  }

  return <section className="space-y-2 break-all rounded-xl border border-[var(--line)] p-3">
    <h4 className="font-semibold">关联证明 · {name}</h4>
    <JoinEvidence proof={proof} />
    {detail.status === 'approved' && refresh && typeof proof.report_sha256 === 'string' && (
      <details>
        <summary className="cursor-pointer text-amber-800 dark:text-amber-200">撤销关联证明</summary>
        <p>全部发布中的关联及依赖指标将立即停用。恢复需重新核验、审批并发布新证明。</p>
        <form onSubmit={event => {
          event.preventDefault();
          void revoke(String(new FormData(event.currentTarget).get('reason') ?? '').trim());
        }}>
          <input className="my-2 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2"
            required pattern=".*\S.*" maxLength={400} name="reason" aria-label="撤销原因" placeholder="请填入撤销原因" />
          <button disabled={loading} className="rounded-lg border border-[var(--line)] p-2">确认撤销此证明</button>
        </form>
        {message && <p role="alert">{message}</p>}
      </details>
    )}
  </section>;
}
