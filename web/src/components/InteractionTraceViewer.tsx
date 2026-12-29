import { useEffect, useState } from 'react';
import type { components } from '../api/schema.generated';
import { apiRequest } from '../lib/apiClient';
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';

type Summary = components['schemas']['TraceSummary'];
type Detail = components['schemas']['TraceDetail'];
type Page = { items: Summary[]; total_pages: number };
const statuses: Record<string, string> = {
  draft: '草稿', validation_failed: '校验失败', validated: '校验通过',
  confirmed: '已确认', executed: '已执行', execution_failed: '执行失败', unknown: '执行结果未知',
};

export function InteractionTraceViewer({ projectId, initiallyOpen = false }: { projectId: string; initiallyOpen?: boolean }) {
  const [open, setOpen] = useState(initiallyOpen);
  return <details open={open} className="wb-card min-w-0 p-4 text-sm" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary className="cursor-pointer font-medium">交互记录 · 查看完整问答与 SQL</summary>
    {open && <TraceBrowser key={projectId} projectId={projectId} />}
  </details>;
}

function TraceBrowser({ projectId }: { projectId: string }) {
  const [page, setPage] = useState(1);
  const [selected, select] = useState('');
  const [data, setData] = useState<Page | Detail>();
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const suffix = selected ? '/' + encodeURIComponent(selected) : '?page=' + page + '&page_size=10';
    void apiRequest<Page | Detail>('/api/v1/distillation/' + encodeURIComponent(projectId) + '/traces' + suffix,
      { signal: controller.signal, strictEnvelope: true, cache: 'no-store' }).then(result => {
      if (controller.signal.aborted) return;
      if (result.ok && result.data) setData(result.data);
      else setError(true);
    });
    return () => controller.abort();
  }, [page, projectId, selected, retry]);

  function navigate(id: string, next = page) {
    setData(undefined);
    setError(false);
    select(id);
    setPage(next);
  }
  return <div className="mt-3 min-w-0 space-y-3 [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <span className="text-[var(--sub)]">记录保留 30 天，查阅会留痕。</span>
      {selected && <Button size="sm" onClick={() => navigate('')}>返回轮次列表</Button>}
    </div>
    {error ? <Notice tone="danger">无法读取记录，请核对权限和留存期限。
      <Button size="sm" onClick={() => { setError(false); setRetry(n => n + 1); }}>重试</Button>
    </Notice> : !data ? <p role="status">正在读取…</p> : 'items' in data ? <>
      {!data.items.length && <p>暂无交互记录。</p>}
      {data.items.map(row => <button type="button" key={row.trace_id}
        onClick={() => navigate(row.trace_id)}
        className="flex w-full flex-wrap items-center gap-2 border-t border-[var(--line)] py-3 text-left hover:bg-[var(--tint2)]">
        <span>{row.source === 'web' ? '内置' : '外部'} · {row.completed_at ? new Date(row.completed_at).toLocaleString() : '进行中'}</span>
        <code className="min-w-0 flex-1">{row.turn_id} · v{row.version}</code>
        <StatusBadge tone={row.complete ? 'green' : 'amber'}>{row.complete ? '完整' : '缺失'}</StatusBadge>
      </button>)}
      {(page > 1 || data.total_pages > 1) && <div className="flex items-center gap-2">
        <Button size="sm" disabled={page === 1} onClick={() => navigate('', page - 1)}>上一页</Button>
        <span>第 {page} 页</span>
        <Button size="sm" disabled={page >= data.total_pages} onClick={() => navigate('', page + 1)}>下一页</Button>
      </div>}
    </> : <TraceBody row={data} />}
  </div>;
}

function TraceBody({ row }: { row: Detail }) {
  return <article className="space-y-2">
    <p>{row.source === 'web' ? '内置 Agent' : '外部客户端回传'} · 轮次 {row.turn_id} · v{row.version}</p>
    <p className="text-[var(--sub)]">Trace {row.trace_id} · 发布 {row.release_id || '缺失'}</p>
    {!row.complete && <Notice tone="warning">本轮记录不完整，缺失内容不会补推。</Notice>}
    <h3 className="font-medium">用户提问</h3>
    <p className="whitespace-pre-wrap">{row.question || '缺失'}</p>
    <h3 className="font-medium">最终回答</h3>
    <p className="whitespace-pre-wrap">{row.answer || '缺失'}</p>
    <h3 className="font-medium">SQL 记录</h3>
    {!row.sql_attempts ? <p>缺失</p> : !row.sql_attempts.length ? <p>未生成 SQL</p> :
      row.sql_attempts.map((attempt, i) => <div key={i} className="space-y-1">
        <p>第 {i + 1} 条 · {row.source === 'external' ? '客户端报告' : ''}{statuses[attempt.status] || attempt.status}
          {row.source === 'external' && (attempt.verified_status
            ? ' · 服务端核实' + statuses[attempt.verified_status] : ' · 服务端未核实')}</p>
        <pre className="whitespace-pre-wrap rounded-lg bg-[var(--tint2)] p-3">{attempt.sql || '缺失'}</pre>
      </div>)}
    {row.references_json.length > 0 && <p>检索依据 · {row.references_json.join('、')}</p>}
  </article>;
}
