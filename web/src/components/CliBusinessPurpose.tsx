import { useEffect, useState } from 'react';
import { sha256Hex } from '../lib/sha256';
import { isPlan, type Plan } from './CliPlans';

export interface BusinessRequest {
  request_id: string;
  project_id: string;
  release_id: string;
  sa_id: string;
  sa_name: string;
  target_refs: string[];
  metric_name: string;
  definition: string;
  formula: string;
  upstream_formulas: Record<string, string>;
  required_filters: string[];
  selected_dimensions: string[];
  selected_segments: string[];
  dialect: 'Doris' | 'Presto';
  sql_sha256: string;
  sha256: string;
  created_at: string;
  expires_at: number;
}

function text(value: unknown): value is string {
  return typeof value === 'string' && !!value.trim();
}

export function isBusinessRequest(value: unknown, projectId: string): value is BusinessRequest {
  if (!value || typeof value !== 'object') return false;
  const c = value as Partial<BusinessRequest>;
  const upstream = c.upstream_formulas;
  return c.project_id === projectId && text(c.request_id) && /^[a-f0-9]{32}$/.test(c.request_id) &&
    [c.release_id, c.sa_id, c.sa_name, c.metric_name, c.formula].every(text) && typeof c.definition === 'string' &&
    Array.isArray(c.target_refs) && c.target_refs.length === 1 && text(c.target_refs[0]) && /^metric:\S/.test(c.target_refs[0]) &&
    [c.required_filters, c.selected_dimensions, c.selected_segments].every(a => Array.isArray(a) && a.every(text)) &&
    !!upstream && typeof upstream === 'object' && !Array.isArray(upstream) &&
    Object.entries(upstream).every(([ref, formula]) => text(ref) && text(formula)) &&
    (c.dialect === 'Presto' || c.dialect === 'Doris') &&
    [c.sql_sha256, c.sha256].every(v => text(v) && /^[a-f0-9]{64}$/.test(v)) &&
    text(c.created_at) && Number.isFinite(Date.parse(c.created_at)) &&
    typeof c.expires_at === 'number' && Number.isSafeInteger(c.expires_at) && c.expires_at > 0;
}

export async function matchesSqlDigest(plan: Plan, signal?: AbortSignal): Promise<boolean> {
  const encoded = new TextEncoder().encode(plan.sql);
  const buffer = encoded.buffer.slice(encoded.byteOffset, encoded.byteOffset + encoded.byteLength);
  return (await sha256Hex(buffer, signal)) === plan.plan_summary.sha256;
}

export function matchesPurpose(data: unknown, card: BusinessRequest, now = Date.now()): data is Plan {
  if (!isPlan(data, card.project_id) || data.confirmed) return false;
  const s = data.plan_summary;
  const metrics = s.selected_refs.filter(ref => ref.startsWith('metric:'));
  const allowedRefs = s.selected_refs.every(
    ref => ref.startsWith('metric:') || ref.startsWith('binding:') || ref.startsWith('segment:'),
  );
  return data.sa_id === card.sa_id && data.sa_name === card.sa_name && s.request_type === 'business_metric' &&
    s.target_refs.length === 1 && s.target_refs[0] === card.target_refs[0] &&
    metrics.length === 1 && metrics[0] === card.target_refs[0] && allowedRefs &&
    s.sha256 === card.sql_sha256 && s.release_id === card.release_id && s.dialect === card.dialect &&
    s.expires_at * 1000 > now && s.expires_at <= card.expires_at;
}

interface Props {
  card: BusinessRequest;
  busy: boolean;
  reload: () => void;
  decide: (action: 'confirm' | 'cancel') => void;
}

export function CliBusinessPurpose({ card, busy, reload, decide }: Props) {
  const [now, tick] = useState(Date.now);
  const remaining = Math.ceil((card.expires_at * 1000 - now) / 1000);
  const expired = remaining <= 0;
  useEffect(() => {
    if (expired) return;
    const timer = window.setInterval(() => tick(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [expired]);
  function submit(action: 'confirm' | 'cancel') {
    if (Date.now() >= card.expires_at * 1000) return tick(Date.now());
    decide(action);
  }
  return <section className="space-y-3 border-t border-[var(--line)] pt-3">
    <h3 className="font-semibold">{card.metric_name} · {card.target_refs[0]}</h3>
    <div className="space-y-1 text-sm text-[var(--muted)]">
      <p>SA {card.sa_name} · <code className="break-all">{card.sa_id}</code></p>
      <p>发布 <code className="break-all">{card.release_id}</code></p>
    </div>
    <dl className="grid gap-1 sm:grid-cols-[8rem_1fr] [&>dt]:text-[var(--muted)] [&>dd]:whitespace-pre-wrap">
      <dt>口径定义</dt><dd>{card.definition || '未提供定义'}</dd>
      <dt>{card.dialect} 公式</dt><dd><code>{card.formula}</code></dd>
      {Object.keys(card.upstream_formulas).length > 0 && <><dt>上游派生公式</dt><dd>
        {Object.entries(card.upstream_formulas).map(([ref, formula]) => <p key={ref}>{ref} · <code>{formula}</code></p>)}
      </dd></>}
      <dt>必选过滤条件</dt><dd>{card.required_filters.join('\n') || '无'}</dd>
      <dt>选中维度</dt><dd>{card.selected_dimensions.join('、') || '无'}</dd>
      <dt>分群条件</dt><dd>{card.selected_segments.join('、') || '无'}</dd>
    </dl>
    <p className="text-sm text-[var(--muted)]">request_id={card.request_id}</p>
    {expired ? <div role="alert">业务目的请求已过期，请返回原 MCP 会话重新校验。
      <button disabled={busy} className="underline" onClick={reload}>重新加载</button></div> : <>
      <p>剩余 {remaining} 秒 · 第一步仅确认业务目的，不授权执行，也不会提交查询。</p>
      <div className="flex flex-wrap gap-2">
        <button disabled={busy} className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50"
          onClick={() => submit('confirm')}>确认业务目的</button>
        <button disabled={busy} className="rounded-lg border border-[var(--line)] px-3 py-2 disabled:opacity-50"
          onClick={() => submit('cancel')}>取消请求</button>
      </div>
    </>}
  </section>;
}
