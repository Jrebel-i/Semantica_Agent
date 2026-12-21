import { useSearchParams } from 'react-router-dom';
import { readPublishedModels } from '../lib/semanticsApi';
import { fetchZoneADocumentDetail } from '../lib/documentsApi';
import { EvidenceLocation } from './EvidenceLocation';
import { PageHeader } from './ui/PageHeader';
import { EmptyState } from './ui/EmptyState';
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
const channelLabels = new Map<string, string>([
  ['explanation_bm25', '隔离资产说明（BM25）'],
  ...channels,
]);
const zones = [['C', '已审语义'], ['A', '业务文档'], ['B', '数仓元数据']] as const;
const publishedKinds = new Set(['concept', 'metric', 'binding', 'scenario', 'pending_metric']);
const field = 'min-w-0 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-sm focus:border-[var(--accent)] focus:outline-none';

function formatScore(value: number | null) {
  return value === null ? '—' : Number(value.toFixed(5)).toString();
}

type Hit = Results['hits'][number];

// S08 document citations include the immutable version and section, never a latest-version alias.
export function documentCitation(source: string) {
  const match = /^(doc_[\w-]+)@(ver_[\w-]+) · ([\w-]+) · L(\d+)–(\d+)$/u.exec(source);
  if (!match) return null;
  const [, docId, versionId, sectionId, first, last] = match;
  const start_line = Number(first), end_line = Number(last);
  if (!Number.isSafeInteger(end_line) || start_line < 1 || end_line < start_line) return null;
  return { docId, versionId, sectionId, range: { start_line, end_line } };
}

export function RetrievalPanel({ project, canReadAssets, onUnauthorized }: {
  canReadAssets: boolean;
  project: ProjectItem;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
}) {
  const sources = zones.filter(([zone]) => zone !== 'B' || project.type === 'warehouse');
  const [params] = useSearchParams();
  const [release, setRelease] = useState(params.get('release_id') ?? '');
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<(Results & { request: DebugSearch }) | null>(null);
  const [source, setSource] = useState<{ ref: string; text: string | null } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<{ message: string; retry?: DebugSearch } | null>(null);
  const guard = useRef(new RequestGenerationGuard()).current;
  useEffect(() => () => guard.abort(), [guard]);

  function search(form: FormData) {
    const body: DebugSearch = {
      query: query.trim(),
      ...(release.trim() && { release_id: release.trim() }),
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

  async function openAsset(hit: Hit) {
    if (!results || !canReadAssets || (hit.zone === 'C' && project.type !== 'warehouse')) return;
    const { signal, generation } = guard.next();
    setError(null);
    setSource({ ref: hit.ref, text: null });
    const citation = hit.zone === 'A' && documentCitation(hit.source);
    if (hit.zone !== 'C' && !citation) {
      setSource(null);
      return;
    }
    const response = citation
      ? await fetchZoneADocumentDetail(project.project_id, citation.docId, citation, signal)
      : await readPublishedModels(project.project_id, results.release_id, signal);
    if (!guard.isCurrent(generation)) return;
    const data = response.data;
    if (response.ok && data) {
      if (citation && 'lines' in data && data.project_id === project.project_id && data.doc_id === citation.docId &&
          data.active_version.version_id === citation.versionId) {
        const { start_line, end_line } = citation.range;
        const lines = data.lines.filter(line => line.line_no >= start_line && line.line_no <= end_line);
        if (lines.length === end_line - start_line + 1 && lines.every((line, i) =>
          line.section_id === citation.sectionId && line.line_no === start_line + i)) {
          setSource({ ref: hit.ref, text: lines.map(line => line.text).join('\n') });
          return;
        }
      } else if (hit.zone === 'C' && 'items' in data && data.release_id === results.release_id) {
        const asset = data.items.find(item => item.entity_ref === hit.ref && item.file_path === hit.source);
        if (asset) {
          const approvals = data.evidence_manifest?.filter(row => row.entity_ref === hit.ref && !row.section_anchor) ?? [];
          const evidence = approvals.map(row => `获批修订 ${row.revision} · 证据摘要 ${row.evidence_sha256}`);
          setSource({ ref: hit.ref, text: [...evidence, JSON.stringify(asset.definition, null, 2)].join('\n') });
          return;
        }
      }
    }
    setSource(null);
    if (response.kind === 'forbidden' || response.kind === 'unauthorized') setResults(null);
    if (response.kind === 'unauthorized') onUnauthorized?.(response);
    setError({ message: '同版资产不可用，请核对原发布及当前权限。' });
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
    const mismatched = data && body.release_id && data.release_id !== body.release_id;
    if (response.ok && data && !mismatched && data.release_id && data.storage_backend === 'postgresql' &&
        data.hits.every(hit => body.zones.includes(hit.zone) && !(hit.zone === 'A' && data.a_recall_enabled === false))) {
      if (!ref) {
        setResults({ ...data, request: body });
        return;
      }
      const hit = data.hits[0];
      if (data.hits.length === 1 && hit?.ref === ref && hit.evidence &&
          results?.hits.some(item => item.ref === ref && item.source === hit.source && item.zone === hit.zone && item.anchor === hit.anchor)) {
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
      const message = expired ? '版本或出处已失效，请按当前版本重新检索。'
        : response.httpStatus === 503 ? '检索来源不可用，请稍后重试。'
        : response.ok && mismatched ? '无法核对发布版本，请重新检索。'
        : response.ok ? '无法核对版本或出处，请重新检索。'
        : '检索失败，请核对条件后重试。';
      setError({ message, retry: ref ? results?.request : body });
    }
  }

  return (
    <section className="space-y-5 text-sm [overflow-wrap:anywhere]">
      <PageHeader title="检索调试"
        badge={results && <span className="wb-chip font-mono">PostgreSQL · {results.release_id.slice(0, 8)}</span>} />
      <form className="min-w-0 space-y-3.5 border-b border-[var(--line)] pb-5"
        onSubmit={event => {
          event.preventDefault();
          search(new FormData(event.currentTarget));
        }}>
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="relative min-w-[220px] flex-1">
            <Search size={16} className="pointer-events-none absolute left-3.5 top-1/2 -translate-y-1/2 text-[var(--muted)]" aria-hidden="true" />
            <input
              className="h-[42px] w-full rounded-[10px] border border-[var(--line)] bg-[var(--sheet)] pl-10 pr-3.5 text-sm placeholder:text-[var(--muted)] focus:border-[var(--accent)] focus:outline-none"
              aria-label="检索内容" maxLength={512} value={query}
              onChange={event => setQuery(event.target.value)} placeholder="输入业务问题或资产名称" />
          </div>
          <button className="inline-flex h-[42px] shrink-0 items-center gap-2 rounded-[10px] bg-[var(--primary)] px-5 text-sm font-medium text-white transition-colors hover:bg-[var(--primary-hover)] disabled:opacity-50"
            disabled={!query.trim() || loading}>
            <Search size={16} aria-hidden="true" />{loading ? '检索中…' : '检索'}
          </button>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-x-5 gap-y-2.5 text-[13px]">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5">
            <span className="text-[var(--muted)]">检索来源</span>
            {sources.map(([key, name]) => (
              <label key={key} className="inline-flex cursor-pointer items-center gap-1.5 text-[var(--ink)]">
                <input type="checkbox" defaultChecked name={key} />
                <span>{key} 区 · {name}</span>
              </label>
            ))}
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5">
            <label className="inline-flex cursor-pointer items-center gap-1.5 text-[var(--ink)]">
              <input type="checkbox" name="rerank" defaultChecked />
              <span>重排</span>
            </label>
            <label className="inline-flex items-center gap-2 text-[var(--muted)]">
              <span>结果上限</span>
              <input className={field + ' w-[68px] text-center text-[var(--ink)]'} type="number" name="limit" defaultValue={8} min={1} max={20} required />
            </label>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[13px]">
          <span className="text-[var(--muted)]">召回方式</span>
          {channels.map(([key, name]) => (
            <label key={key} className="inline-flex cursor-pointer items-center gap-1.5 text-[var(--sub)]">
              <input type="checkbox" defaultChecked name={key} />
              <span>{name}</span>
            </label>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-[10px] bg-[var(--rail)]/70 px-3.5 py-2 text-[12px]">
          <label className="flex min-w-[220px] flex-1 flex-wrap items-center gap-2 text-[var(--sub)]">
            <span className="shrink-0 font-medium">指定发布号</span>
            <input className={`${field} min-w-[180px] flex-1 font-mono text-[12px]`} placeholder="留空使用当前生效发布" value={release}
              pattern="[0-9a-f]{32}" title="32 位小写十六进制发布号" onChange={event => setRelease(event.target.value)} />
          </label>
          {release && (
            <button type="button" className="shrink-0 rounded-md px-2 py-1 font-medium text-[var(--accent)] hover:bg-[var(--tint)]" onClick={() => setRelease('')}>
              使用当前生效发布
            </button>
          )}
          <span className="w-full text-[11.5px] text-[var(--muted)]">
            历史依据固定原发布，读取时重新核验当前权限。归档或关闭召回后，历史文档仍按授权阅读。
          </span>
        </div>
      </form>
      {error && (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-[var(--warm)] px-4 py-3 text-[var(--warning)]">
          <span>{error.message}</span>
          {error.retry && (
            <button className="font-semibold underline" onClick={() => error.retry && void request(error.retry)}>
              重新检索
            </button>
          )}
        </div>
      )}
      {!results && !loading && !error && (
        <EmptyState icon={<Search size={24} />} title="输入关键词或问题，查看检索结果"
          description="检索后可核对当前或指定的固定发布 ID、各通道召回得分和重排状态，并定位有权查看的证据。" />
      )}
      {results && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="text-base font-semibold">「{results.request.query}」· {results.hits.length} 条结果</h2>
            <div className="flex flex-wrap items-center gap-3 text-xs text-[var(--muted)]">
              <span className="font-mono">{results.request.release_id ? '指定发布' : '检索时生效发布'} · {results.release_id}</span>
              {!results.request.release_id && <button className="font-medium text-[var(--accent)] hover:underline" onClick={() => {
                setRelease(results.release_id);
                setResults(prev => prev ? { ...prev, request: { ...prev.request, release_id: prev.release_id } } : prev);
              }}>固定此发布</button>}
            </div>
          </div>
          <div className="flex flex-wrap gap-x-5 gap-y-1 rounded-[10px] bg-[var(--rail)] px-3.5 py-2 text-[13px] text-[var(--sub)]">
            <span>实际后端 · {results.storage_backend === 'postgresql' ? 'PostgreSQL' : '未提供'}</span>
            <span>实际通道 · {results.channels
              ? results.channels.map(key => channelLabels.get(key) ?? '其他通道').join('、') || '无'
              : '未提供'}</span>
          </div>
          {results.degraded.length > 0 && (
            <p role="status" className="rounded-xl bg-[var(--warm)] px-4 py-3 text-[var(--warning)]">检索降级 · {results.degraded.join('；')}</p>
          )}
          {results.a_recall_enabled === false && <p className="rounded-xl bg-[var(--tint)] px-4 py-3 text-[var(--accent)]">A 区在线召回已关闭，业务文档未参与检索。</p>}
          {!results.hits.length && !results.degraded.length && !(results.a_recall_enabled === false && results.request.zones.every(zone => zone === 'A')) && <p role="status">未命中，请尝试缩短关键词或调整检索范围。</p>}
          {results.hits.map(hit => (
            <article key={hit.ref} className="space-y-2.5 rounded-[13px] border border-[var(--line)] bg-[var(--sheet)] p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-[15px] font-semibold text-[var(--ink)]">{hit.title}</h3>
                <span className="wb-chip">
                  {hit.zone} 区 · {hit.supplemental ? '补充出处' : '直接命中'}
                </span>
              </div>
              <p className="text-xs text-[var(--muted)]">{hit.kind} · {hit.zone==='C' ? hit.source_path ? <EvidenceLocation item={hit}/> : '仅摘要' : hit.source}</p>
              <p className="leading-6 text-[var(--ink)]">{hit.snippet}</p>
              {hit.zone === 'C' && (
                <p className="text-[13px] font-medium text-[var(--accent)]">
                  已审业务定义{project.type === 'warehouse' && (hit.sql_eligible ? ' · 有效绑定' : ' · 路径待核验，仅供解释')}
                </p>
              )}
              {hit.reasons.length > 0 && <p className="rounded-lg bg-[var(--warm)] px-3 py-2 text-[13px] text-[var(--warning)]">{hit.reasons.join('；')}</p>}
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2.5 text-[13px] text-[var(--sub)]">
                <span className="font-mono text-xs">得分 {formatScore(hit.score)} · 重排分 {formatScore(hit.rerank_score)}</span>
                <div className="flex flex-wrap items-center gap-3">
                  {canReadAssets && ((project.type === 'warehouse' && hit.zone === 'C' && hit.source_path && !hit.reasons.length && publishedKinds.has(hit.kind)) ||
                    (hit.zone === 'A' && documentCitation(hit.source))) && (
                    <button className="font-medium text-[var(--accent)] hover:underline" onClick={() => void openAsset(hit)}>打开同版资产</button>
                  )}
                  <button className="font-semibold text-[var(--accent)] hover:underline"
                    aria-label={results.hits.some(other => other !== hit && other.title === hit.title)
                      ? '查看来源 · ' + hit.title + ' · ' + (hit.zone==='C' ? hit.anchor ?? hit.ref : hit.source)
                      : '查看来源 · ' + hit.title}
                    onClick={() => void request({
                      ...results.request, release_id: results.release_id,
                      evidence_ref: hit.ref,
                    })}>
                    查看来源
                  </button>
                </div>
              </div>
              {source?.ref === hit.ref && (
                <pre className="max-h-80 overflow-auto whitespace-pre-wrap rounded-lg border border-[var(--line)] bg-[var(--rail)] p-3 font-mono text-xs" role="status">
                  {source.text ?? '正在读取原文…'}
                </pre>
              )}
              <details className="space-y-1 text-[12.5px] text-[var(--muted)]">
                <summary className="w-fit cursor-pointer hover:text-[var(--accent)]">检索路径与得分</summary>
                <div className="mt-1.5 space-y-1 rounded-lg bg-[var(--rail)]/70 p-2.5 font-mono text-xs">
                  <p>{hit.ref}</p>
                  {hit.paths.map(path => <p key={path}>{path}</p>)}
                  {Object.entries(hit.scores).map(([key, score]) => (
                    <p key={key}>{channelLabels.get(key) ?? '其他通道'} · {formatScore(score)} · 第 {hit.ranks[key]} 名</p>
                  ))}
                </div>
              </details>
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
