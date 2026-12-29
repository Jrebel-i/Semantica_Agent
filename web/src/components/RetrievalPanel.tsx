import { useSearchParams } from 'react-router-dom';
import { readPublishedModels } from '../lib/semanticsApi';
import { fetchZoneADocumentDetail } from '../lib/documentsApi';
import { EvidenceLocation } from './EvidenceLocation';
import { PageHeader } from './ui/PageHeader';
import { Button } from './ui/Button';
import { TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';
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
  ['explanation_bm25', '资产说明（BM25）'],
  ...channels,
]);
const zones = [['C', '已审语义'], ['A', '业务文档'], ['B', '数仓元数据']] as const;
const publishedKinds = new Set(['concept', 'metric', 'binding', 'scenario', 'pending_metric']);
const choice = 'inline-flex min-h-9 cursor-pointer items-center gap-2 text-[13px]';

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
  const [limit, setLimit] = useState('8');
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<(Results & { request: DebugSearch; requestId: string | null }) | null>(null);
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
        setResults({ ...data, request: body, requestId: response.requestId });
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
      setError({ message: response.requestId ? `${message} 调试请求号 · ${response.requestId}` : message,
        retry: ref ? results?.request : body });
    }
  }

  return (
    <section className="min-w-0 space-y-5 text-sm [overflow-wrap:anywhere]">
      <PageHeader title="检索调试" subtitle="历史依据固定原发布，读取时重新核验当前权限。归档或关闭召回后，历史文档仍按授权阅读。"
        badge={project.status === 'archived' && <StatusBadge tone="amber">项目已归档</StatusBadge>} />
      <Panel title="查询条件" badge={<StatusBadge tone={release ? 'info' : 'neutral'}>{release ? '指定发布' : '当前生效发布'}</StatusBadge>}>
      <form className="min-w-0 space-y-4"
        onSubmit={event => {
          event.preventDefault();
          search(new FormData(event.currentTarget));
        }}>
        <div className="grid items-end gap-3 grid-cols-[minmax(0,2fr)_minmax(0,1fr)_7rem_auto]">
          <div className="min-w-0">
            <TextField id="retrieval-query" label="检索内容" size="large" maxLength={512} value={query}
              onValue={setQuery} placeholder="输入业务问题或资产名称" />
          </div>
          <TextField id="retrieval-release" label="指定发布号" size="large" mono placeholder="留空使用当前生效发布" value={release}
            pattern="[0-9a-f]{32}" title="32 位小写十六进制发布号" onValue={setRelease} />
          <TextField id="retrieval-limit" label="结果上限" size="large" type="number" name="limit" value={limit}
            onValue={setLimit} min={1} max={20} required />
          <Button type="submit" size="lg" variant="primary" loading={loading} disabled={!query.trim()} leadingIcon={<Search size={16} aria-hidden />}>
            {loading ? '检索中…' : '检索'}
          </Button>
        </div>
        <div className="grid gap-3 border-t border-[var(--line)] pt-3 grid-cols-[2fr_3fr]">
          <fieldset className="min-w-0">
            <legend className="font-medium">检索来源</legend>
            <div className="flex flex-wrap gap-x-4">
              {sources.map(([key, name]) => <label key={key} className={choice}>
                <input type="checkbox" defaultChecked name={key} />{key} 区 · {name}
              </label>)}
            </div>
          </fieldset>
          <fieldset className="min-w-0">
            <legend className="font-medium">召回方式</legend>
            <div className="flex flex-wrap gap-x-4">
              {channels.map(([key, name]) => <label key={key} className={choice}>
                <input type="checkbox" defaultChecked name={key} />{name}
              </label>)}
              <label className={choice}><input type="checkbox" name="rerank" defaultChecked />重排</label>
            </div>
          </fieldset>
        </div>
        {release && <Button size="sm" onClick={() => setRelease('')}>使用当前生效发布</Button>}
      </form>
      </Panel>
      {error && <Notice tone="danger" action={error.retry && (
        <Button size="sm" onClick={() => error.retry && void request(error.retry)}>重新检索</Button>
      )}>{error.message}</Notice>}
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
              {release !== results.release_id && (
                <Button size="sm" onClick={() => setRelease(results.release_id)}>固定此发布</Button>
              )}
            </div>
          </div>
          <div role="group" aria-label="本次调试请求" className="flex flex-wrap gap-x-4 gap-y-1 text-[13px] text-[var(--sub)]">
            <span>来源 · {results.request.zones.join('、')}</span>
            <span>请求通道 · {results.request.channels.map(key => channelLabels.get(key)).join('、')}</span>
            <span>请求重排 · {results.request.rerank_enabled ? '开启' : '关闭'}</span>
            <span>上限 · {results.request.top_k} 条</span>
            {results.requestId && <span className="font-mono">调试请求号 · {results.requestId}</span>}
          </div>
          <Toolbar className="text-[13px] text-[var(--sub)]">
            <StatusBadge tone="green">实际后端 · {results.storage_backend === 'postgresql' ? 'PostgreSQL' : '未提供'}</StatusBadge>
            <span>实际通道 · {results.channels
              ? results.channels.map(key => channelLabels.get(key) ?? '其他通道').join('、') || '无'
              : '未提供'}</span>
          </Toolbar>
          {results.degraded.length > 0 && <Notice tone="warning">检索降级 · {results.degraded.join('；')}</Notice>}
          {results.a_recall_enabled === false && <Notice>A 区在线召回已关闭，业务文档未参与检索。</Notice>}
          {!results.hits.length && !results.degraded.length && !(results.a_recall_enabled === false && results.request.zones.every(zone => zone === 'A')) && <p role="status">未命中，请尝试缩短关键词或调整检索范围。</p>}
          {results.hits.map(hit => (
            <article key={hit.ref} className="wb-card space-y-3 p-5">
              <Toolbar actions={<span className="font-mono text-[13px] font-medium tabular-nums">得分 {formatScore(hit.score)} · 重排分 {formatScore(hit.rerank_score)}</span>}>
                <h3 className="text-base font-semibold">{hit.title}</h3>
                <StatusBadge tone={hit.supplemental ? 'neutral' : 'green'}>
                  {hit.zone} 区 · {hit.supplemental ? '补充出处' : '直接命中'}
                </StatusBadge>
                {Object.keys(hit.scores).map(key => <StatusBadge tone="info" key={key}>{channelLabels.get(key) ?? '其他通道'}</StatusBadge>)}
              </Toolbar>
              <p className="text-xs text-[var(--muted)]">{hit.kind} · {hit.zone==='C' ? hit.source_path ? <EvidenceLocation item={hit}/> : '仅摘要' : hit.source}</p>
              <p className="leading-6 text-[var(--ink)]">{hit.snippet}</p>
              {hit.zone === 'C' && (
                <p className="text-[13px] font-medium text-[var(--accent)]">
                  已审业务定义{project.type === 'warehouse' && (hit.sql_eligible
                    ? ' · 发布时有绑定，问数时按最新表结构校验'
                    : hit.kind === 'pending_metric'
                      ? ' · 待绑定'
                      : ['dataset', 'field', 'binding', 'segment', 'join', 'metric'].includes(hit.kind)
                        ? ' · 路径待核验，问数时按最新表结构校验'
                        : '')}
                </p>
              )}
              {hit.reasons.length > 0 && <Notice role="note" tone="warning">{hit.reasons.join('；')}</Notice>}
              {hit.paths.length > 0 && <div className="rounded-lg bg-[var(--tint2)] p-3 text-[13px]">
                <strong>语义关系路径</strong>
                {hit.paths.map(path => <p key={path}>{path}</p>)}
              </div>}
              <div className="flex flex-wrap justify-end gap-2 border-t border-[var(--line)] pt-3">
                  {canReadAssets && ((project.type === 'warehouse' && hit.zone === 'C' && hit.source_path && !hit.reasons.length && publishedKinds.has(hit.kind)) ||
                    (hit.zone === 'A' && documentCitation(hit.source))) && (
                    <Button size="sm" variant="ghost" onClick={() => void openAsset(hit)}>打开同版资产</Button>
                  )}
                  <Button size="sm"
                    aria-label={results.hits.some(other => other !== hit && other.title === hit.title)
                      ? '查看来源 · ' + hit.title + ' · ' + (hit.zone==='C' ? hit.anchor ?? hit.ref : hit.source)
                      : '查看来源 · ' + hit.title}
                    onClick={() => void request({
                      ...results.request, release_id: results.release_id,
                      evidence_ref: hit.ref,
                    })}>
                    查看来源
                  </Button>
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
