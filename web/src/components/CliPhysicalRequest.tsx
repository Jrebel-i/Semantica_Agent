import { Button } from './ui/Button';
import { Panel } from './ui/Panel';
import { Notice } from './ui/Notice';
import type {components} from '../api/schema.generated';

type Scope = components['schemas']['PhysicalScope'];
export type Purpose = components['schemas']['PhysicalRequest'];
export type Decision = 'declare' | 'cancel';

function text(value: unknown): value is string {
  return typeof value === 'string' && !!value.trim();
}

export function isScope(value: unknown): value is Scope[] {
  return Array.isArray(value) && value.length > 0 && value.every(s =>
    text(s?.table) && Array.isArray(s.columns) && s.columns.every(text));
}

export function isPurpose(value: unknown, projectId: string): value is Purpose {
  if (!value || typeof value !== 'object') return false;
  const p = value as Partial<Purpose>;
  return p.project_id === projectId && [p.sa_id, p.sa_name, p.release_id, p.sql].every(text) &&
    [p.request_id, p.sql_sha256].every(id => text(id) && /^[a-f0-9]{64}$/.test(id)) &&
    (p.dialect === 'Doris' || p.dialect === 'Presto') && isScope(p.scope) &&
    typeof p.expires_at === 'number' && Number.isSafeInteger(p.expires_at) && p.expires_at > 0;
}

export function PhysicalColumns({scope}: {scope: Scope[]}) {
  return <ul>{scope.map(s => <li key={s.table}>{s.table} · {s.columns.join('、') || '未引用具体列'}</li>)}</ul>;
}

type Props = {
  card: Purpose;
  now: number;
  busy: boolean;
  decide: (action: Decision) => void;
};

export function CliPhysicalRequest({card, now, busy, decide}: Props) {
  const expired = card.expires_at * 1000 <= now;
  return <Panel className="space-y-3" title="第一步 · 独立物理核查目的声明">
    <p>请求 <code>{card.request_id}</code></p>
    <p>{card.sa_name} · {card.sa_id} · {card.dialect}</p>
    <p>发布 {card.release_id} · {new Date(card.expires_at * 1000).toLocaleString()} 到期</p>
    <PhysicalColumns scope={card.scope}/>
    <pre className="whitespace-pre-wrap rounded-lg bg-[var(--rail)] p-3 text-[13px] leading-relaxed">{card.sql}</pre>
    {expired ? <Notice tone="warning">请求已过期，请在原 CLI 会话重新校验。</Notice> : <>
      <Notice>声明目的只会重新校验 SQL。核对生成的计划并另行确认后，原会话才能取数。</Notice>
      <div className="flex flex-wrap gap-2">
        <Button disabled={busy} variant="primary" className="whitespace-normal"
          onClick={() => decide('declare')}>独立物理核查（未核验业务口径）</Button>
        <Button disabled={busy} onClick={() => decide('cancel')}>取消请求</Button>
      </div>
    </>}
  </Panel>;
}
