import { Search } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type { components } from '../api/schema.generated';
import { apiRequest, RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';
import type { ProjectItem } from '../lib/projectsApi';

type DebugSearch = components['schemas']['DebugSearch'];
type Results = components['schemas']['DebugResults'];
const channels = [
  ['exact', '精确术语'], ['lexical', '全文关键词'],
  ['vector', '语义向量'], ['c_graph', '语义图谱'], ['dim_values', '维值'],
] as const;
const backendLabels = { legacy: 'Neo4j + Milvus', postgresql: 'PostgreSQL' };
const channelLabels = new Map<string, string>([
  ['explanation_bm25', '隔离资产说明（BM25）'],
  ...channels, ['neo4j_bm25', '全文关键词'], ['milvus_vector', '语义向量'],
]);
const zones = [['C', '已审语义'], ['A', '业务文档'], ['B', '数仓元数据']] as const;
const field = 'min-w-0 rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2';

function formatScore(value: number | null) {
  return value === null ? '—' : Number(value.toFixed(5)).toString();
}

export function RetrievalPanel({ project, onUnauthorized }: {
  project: ProjectItem;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
}) {
  const sources = zones.filter(([zone]) => zone !== 'B' || project.type === 'warehouse');
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<(Results & { request: DebugSearch }) | null>(null);
  const otherBackend = results?.storage_backend === 'postgresql' ? 'legacy' : 'postgresql';
  const [source, setSource] = useState<{ ref: string; text: string | null } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<{ message: string; retry?: DebugSearch } | null>(null);
  const guard = useRef(new RequestGenerationGuard()).current;
  useEffect(() => () => guard.abort(), [guard]);

  function search(form: FormData) {
    const backend = form.get('backend');
    const body: DebugSearch = {
      ...(backend === 'postgresql' || backend === 'legacy' ? { backend } : {}),
      query: query.trim(),
      channels: channels.map(([key]) => key).filter(key => form.has(key)),
      zones: sources.map(([key]) => key).filter(key => form.has(key)),
      rerank_enabled: form.has('rerank'),
      top_k: Number(form.get('limit')),
    };
    if (!body.channels.length || !body.zones.length) {
      setError({ message: '请至少选择一种召回方式和一个检索来源。' });
      return;
    }
    void request(body);
  }

  async function request(body: DebugSearch) {
    const ref = body.evidence_ref;
    const { signal, generation } = guard.next();
    setSource(ref ? { ref, text: null } : null);
    setLoading(!ref);
    setError(null);
    if (!ref) setResults(null);
    const response = await apiRequest<Results>(
      `/api/v1/retrieval/${encodeURIComponent(project.project_id)}/debug-search`,
      { method: 'POST', body, signal },
    );
    if (!guard.isCurrent(generation)) return;
    setLoading(false);
    const data = response.data;
    const mismatched = data && ((body.backend && data.storage_backend !== body.backend) ||
      (body.release_id && data.release_id !== body.release_id));
    if (response.ok && data && !mismatched) {
      if (!ref) {
        setResults({ ...data, request: body });
        return;
      }
      const hit = data.hits[0];
      if (hit?.ref === ref && hit.evidence) {
        setSource({ ref, text: hit.evidence });
        return;
      }
    }

    setSource(null);
    setResults(null);
    if (response.kind === 'unauthorized') {
      onUnauthorized?.(response);
    } else if (response.kind === 'forbidden') {
      setError({ message: '无权访问此项目的检索结果，请核对当前权限。' });
    } else {
      const expired = response.httpStatus === 404 && body.release_id;
      const retry = ref ? results?.request : body;
      const message = expired ? '版本或出处已失效，请按当前版本重新检索。'
        : response.code === 'RELEASE_BACKEND_UNAVAILABLE' ? '该发布在所选后端没有可用副本，请选择其他后端。'
        : response.httpStatus === 503 ? '检索来源不可用，请稍后重试。'
        : response.ok && mismatched ? '无法核对发布版本或检索后端，请重新检索。'
        : response.ok ? '无法核对版本或出处，请重新检索。'
        : response.message;
      setError({ message, retry: expired && retry ? { ...retry, release_id: undefined } : retry });
    }
  }

  return (
    <section className="space-y-5 text-sm [overflow-wrap:anywhere]">
      <form className="space-y-4 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4"
        onSubmit={event => {
          event.preventDefault();
          search(new FormData(event.currentTarget));
        }}>
        <div className="flex flex-wrap gap-3">
          <input className={field + ' grow basis-64'} aria-label="检索内容" maxLength={512} value={query}
            onChange={event => setQuery(event.target.value)} placeholder="输入业务问题或资产名称" />
          <label className="flex items-center gap-2">检索后端
            <select className={field} name="backend" defaultValue="">
              <option value="">跟随发布</option>
              <option value="legacy">{backendLabels.legacy}</option>
              <option value="postgresql">{backendLabels.postgresql}</option>
            </select>
          </label>
          <label className="flex items-center gap-2">结果上限
            <input className={field + ' w-20'} type="number" name="limit" defaultValue={8} min={1} max={20} required />
          </label>
          <button className="flex items-center gap-2 rounded-lg bg-[var(--primary)] px-4 py-2 text-white hover:bg-[var(--primary-hover)]"
            disabled={!query.trim() || loading}>
            <Search size={16} />{loading ? '检索中…' : '检索'}
          </button>
        </div>
        <div className="flex flex-wrap gap-x-5 gap-y-2">
          <span className="text-[var(--muted)]">召回方式</span>
          {channels.map(([key, name]) => (
            <label key={key}><input type="checkbox" defaultChecked name={key} /> {name}</label>
          ))}
          <label><input type="checkbox" name="rerank" defaultChecked /> 重排</label>
        </div>
        <div className="flex flex-wrap gap-x-5 gap-y-2">
          <span className="text-[var(--muted)]">检索来源</span>
          {sources.map(([key, name]) => (
            <label key={key}><input type="checkbox" defaultChecked name={key} /> {key} 区 · {name}</label>
          ))}
        </div>
      </form>
      {error && (
        <div role="alert" className="flex flex-wrap justify-between gap-2 rounded-lg bg-amber-500/10 p-3">
          {error.message}
          {error.retry && (
            <button className="font-semibold underline" onClick={() => error.retry && void request(error.retry)}>
              重新检索
            </button>
          )}
        </div>
      )}
      {results && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="text-base font-semibold">「{results.request.query}」· {results.hits.length} 条结果</h2>
            <span className="text-xs text-[var(--muted)]">发布版本 · {results.release_id}</span>
          </div>
          <div className="flex flex-wrap gap-x-5 gap-y-1 rounded-lg bg-[var(--rail)] px-3 py-2 text-[13px]">
            <span>实际后端 · {backendLabels[results.storage_backend] ?? '未提供'}</span>
            <span>实际通道 · {results.channels
              ? results.channels.map(key => channelLabels.get(key) ?? key).join('、') || '无'
              : '未提供'}</span>
            {results.storage_backend && (
              <button className="font-semibold text-[var(--accent)] hover:underline"
                onClick={() => void request({
                  ...results.request, release_id: results.release_id, backend: otherBackend,
                })}>
                同版检索 · {backendLabels[otherBackend]}
              </button>
            )}
          </div>
          {results.degraded.length > 0 && (
            <p role="status" className="rounded-lg bg-amber-500/10 p-3">检索降级 · {results.degraded.join('；')}</p>
          )}
          {!results.hits.length && <p role="status">未命中，请尝试缩短关键词或调整检索范围。</p>}
          {results.hits.map(hit => (
            <article key={hit.ref} className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-base font-semibold">{hit.title}</h3>
                <span className="rounded-md bg-[var(--tint)] px-2 py-1 text-xs text-[var(--accent)]">
                  {hit.zone} 区 · {hit.supplemental ? '补充出处' : '直接命中'}
                </span>
              </div>
              <p className="text-xs text-[var(--muted)]">{hit.kind} · {hit.source}</p>
              <p>{hit.snippet}</p>
              {hit.zone === 'C' && (
                <p className="font-medium text-[var(--accent)]">
                  已审业务定义{project.type === 'warehouse' && (hit.sql_eligible ? ' · 有效绑定' : ' · 路径待核验，仅供解释')}
                </p>
              )}
              {hit.reasons.length > 0 && <p className="bg-amber-500/10 p-2">{hit.reasons.join('；')}</p>}
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2 text-[13px]">
                <span>得分 {formatScore(hit.score)} · 重排分 {formatScore(hit.rerank_score)}</span>
                <button className="font-semibold text-[var(--accent)] hover:underline"
                  aria-label={results.hits.some(other => other !== hit && other.title === hit.title)
                    ? '查看来源 · ' + hit.title + ' · ' + hit.source
                    : '查看来源 · ' + hit.title}
                  onClick={() => void request({
                    ...results.request, release_id: results.release_id,
                    backend: results.storage_backend, evidence_ref: hit.ref,
                  })}>
                  查看来源
                </button>
              </div>
              {source?.ref === hit.ref && (
                <pre className="max-h-80 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--rail)] p-3" role="status">
                  {source.text ?? '正在读取原文…'}
                </pre>
              )}
              <details className="space-y-1 text-[13px] text-[var(--muted)]">
                <summary className="cursor-pointer">检索路径与得分</summary>
                <p>{hit.ref}</p>
                {hit.paths.map(path => <p key={path}>{path}</p>)}
                {Object.entries(hit.scores).map(([key, score]) => (
                  <p key={key}>{channelLabels.get(key) ?? key} · {formatScore(score)} · 第 {hit.ranks[key]} 名</p>
                ))}
              </details>
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
