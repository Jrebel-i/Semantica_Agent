import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import type { components } from '../api/schema.generated';
import { apiRequest, RECHECK_ACCESS_EVENT, RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';
import { denialDiagnostics, useReview, type DenialInfo } from './ReviewBatch';
import { Button } from './ui/Button';
import { SelectField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';

type Props = { projectId: string; onUnauthorized?: ApiRequestOptions['onUnauthorized'] };
type Summary = components['schemas']['TraceSummary'] & { sql_attempt_count?: number | null };
type Detail = components['schemas']['TraceDetail'];
type Page = { items: Summary[]; total_pages: number };
type Failure = { code: string; requestId: string | null; httpStatus: number };
const sources = { web: '内置问答', external: '外部客户端' };
const statuses: Record<string, string> = {
  draft: '草稿', validation_failed: '校验失败', validated: '校验通过',
  confirmed: '已确认', executed: '已执行', execution_failed: '执行失败', unknown: '执行结果未知',
};

export function InteractionTraceViewer({ standalone, initiallyOpen, onClose, ...props }: Props & {
  standalone?: boolean; initiallyOpen?: boolean; onClose?: () => void;
}) {
  // The review overview also mounts this wrapper while the inbox is loading.
  const workspace = useReview();
  const [open, setOpen] = useState(!!initiallyOpen);
  const launcher = useRef<HTMLButtonElement>(null);
  const restoreFocus = useRef(false);
  useLayoutEffect(() => {
    if (!open && restoreFocus.current) {
      launcher.current?.focus();
      restoreFocus.current = false;
    }
  }, [open]);
  if ((standalone ?? !workspace) || (initiallyOpen && !onClose)) {
    return <InteractionTraceBrowser {...props} />;
  }
  if (initiallyOpen && onClose) {
    return <ProjectTraces key={props.projectId} {...props} onClose={onClose} />;
  }
  return open ? <ProjectTraces key={props.projectId} {...props} onClose={() => {
    restoreFocus.current = true;
    setOpen(false);
  }} /> : <Button ref={launcher} onClick={() => setOpen(true)}>查看交互记录</Button>;
}

export function InteractionTraceBrowser(props: Props) {
  return <ProjectTraces key={props.projectId} {...props} />;
}

function ProjectTraces({ projectId, onUnauthorized, onClose }: Props & { onClose?: () => void }) {
  const workspace = useReview();
  const deny = workspace?.deny;
  const denied = workspace?.denied;
  const heading = useRef<HTMLHeadingElement>(null);
  const embedded = !!onClose;
  useLayoutEffect(() => { if (embedded) heading.current?.focus(); }, [embedded]);
  const id = useId();
  const guard = useRef(new RequestGenerationGuard());
  const [source, setSource] = useState('');
  const [complete, setComplete] = useState('');
  const [page, setPage] = useState(1);
  const [list, setList] = useState<Page>();
  const [selected, select] = useState('');
  const [detail, setDetail] = useState<Detail>();
  const [error, setError] = useState<Failure>();
  const [expired, setExpired] = useState(false);
  const revoke = useCallback((info?: DenialInfo, httpStatus = 403) => {
    guard.current.abort();
    setList(undefined);
    setDetail(undefined);
    select('');
    setExpired(false);
    const diagnostics = denialDiagnostics(info);
    setError({ ...diagnostics, httpStatus });
    deny?.(diagnostics);
  }, [deny]);
  useLayoutEffect(() => {
    const requests = guard.current;
    function recheck(event: Event) {
      const info = (event as CustomEvent<DenialInfo & { status?: number }>).detail;
      revoke(info, info?.status === 401 ? 401 : 403);
    }
    if (denied) revoke();
    window.addEventListener(RECHECK_ACCESS_EVENT, recheck);
    return () => {
      window.removeEventListener(RECHECK_ACCESS_EVENT, recheck);
      requests.abort();
    };
  }, [denied, revoke]);

  const expiresAt = detail && Date.parse(detail.expires_at);
  const pastRetention = expiresAt !== undefined && !(expiresAt > Date.now());
  useLayoutEffect(() => {
    if (expiresAt === undefined) return;
    let timer: number | undefined;
    const checkExpiry = () => {
      window.clearTimeout(timer);
      const remaining = expiresAt - Date.now();
      if (remaining > 0) {
        timer = window.setTimeout(checkExpiry, Math.min(remaining, 2_147_483_647));
        return;
      }
      setDetail(undefined);
      select('');
      setExpired(true);
    };
    checkExpiry();
    document.addEventListener('visibilitychange', checkExpiry);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', checkExpiry);
    };
  }, [expiresAt, pastRetention]);

  const base = `/api/v1/distillation/${encodeURIComponent(projectId)}/traces`;

  async function load(nextPage: number, traceId = '') {
    if (denied) return;
    const { signal } = guard.current.next();
    setExpired(false);
    setError(undefined);
    setDetail(undefined);
    select(traceId);
    setPage(nextPage);
    if (!traceId) setList(undefined);
    const suffix = traceId ? `/${encodeURIComponent(traceId)}` : `?page=${nextPage}&page_size=10`;
    const result = await apiRequest<Page | Detail>(base + suffix, { signal, onUnauthorized, strictEnvelope: true, cache: 'no-store' });
    if (signal.aborted) return;
    const { data, httpStatus, code, requestId, message } = result;
    if (httpStatus === 401 || httpStatus === 403) {
      revoke({ code, requestId }, httpStatus);
      if (httpStatus === 403) onUnauthorized?.({ code, message, requestId });
      return;
    }
    if (result.ok && data) {
      if (!traceId && 'items' in data && Array.isArray(data.items)) return setList(data);
      if (traceId && 'trace_id' in data && data.trace_id === traceId) {
        const deadline = Date.parse(data.expires_at);
        if (!Number.isFinite(deadline)) {
          setError({ httpStatus, code: 'INVALID_RESPONSE', requestId });
          return;
        }
        if (deadline <= Date.now()) {
          select('');
          setExpired(true);
          return;
        }
        const { complete: isComplete, completed_at } = data;
        const sql_attempt_count = data.sql_attempts?.length ?? null;
        setList(previous => previous && ({ ...previous, items: previous.items.map(row =>
          row.trace_id === traceId ? { ...row, complete: isComplete, completed_at, sql_attempt_count } : row) }));
        if (complete && String(isComplete) !== complete) {
          select('');
          setDetail(undefined);
          heading.current?.focus();
        } else {
          setDetail(data);
        }
        return;
      }
    }
    setError({ httpStatus, code: result.ok ? 'INVALID_RESPONSE' : code, requestId });
  }
  useEffect(() => {
    if (!denied) void load(1);
  }, [projectId, denied]);

  function clearSelection() {
    if (!selected) return;
    guard.current.abort();
    select('');
    setDetail(undefined);
    setError(undefined);
  }
  const rows = list?.items.filter(row => (!source || row.source === source) && (!complete || String(row.complete) === complete));
  return <section aria-label="交互记录" className="grid min-w-0 grid-cols-[360px_minmax(0,1fr)] rounded-xl border border-[var(--line)] bg-[var(--paper)] text-sm [overflow-wrap:anywhere]">
    <div className="space-y-3 border-r border-[var(--line)] p-4">
      <div className="flex items-center justify-between">
        <h2 ref={heading} tabIndex={-1} className="text-lg font-semibold">交互记录</h2>
        {onClose && <Button size="sm" onClick={onClose}>收起交互记录</Button>}
      </div>
      <p className="text-[13px] text-[var(--sub)]">保留 30 天，查阅均记录审计日志</p>
      <div className="grid grid-cols-2 gap-3">
        <SelectField id={`${id}-source`} label="来源" value={source} onChange={e => { clearSelection(); setSource(e.target.value); }}>
          <option value="">全部</option><option value="web">内置问答</option><option value="external">外部客户端</option>
        </SelectField>
        <SelectField id={`${id}-complete`} label="完整性" value={complete} onChange={e => { clearSelection(); setComplete(e.target.value); }}>
          <option value="">全部</option><option value="true">完整</option><option value="false">不完整</option>
        </SelectField>
      </div>
      <p className="text-xs text-[var(--sub)]">筛选当前页 · 选择轮次查看 SQL 次数和正文</p>
      {!list && !error && <p role="status">正在读取轮次…</p>}
      {rows && !rows.length && <p>{list?.items.length ? '本页没有匹配的轮次。' : '暂无交互记录。'}</p>}
      <div className="max-h-[52vh] overflow-y-auto">
        {rows?.map(row => <button key={row.trace_id} type="button" aria-pressed={selected === row.trace_id}
          onClick={() => void load(page, row.trace_id)}
          className="block w-full space-y-2 border-t border-[var(--line)] p-3 text-left hover:bg-[var(--tint2)] focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-[var(--primary)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold">
          <span className="flex items-center gap-2">
            <StatusBadge tone="info">{sources[row.source]}</StatusBadge>
            <StatusBadge tone={row.complete ? 'green' : 'amber'}>{row.complete ? '完整' : '不完整'}</StatusBadge>
            <span className="ml-auto text-xs">SQL {row.sql_attempt_count != null ? `${row.sql_attempt_count} 次` : row.sql_attempt_count === null ? '缺失' : '次数未知'}</span>
          </span>
          <code className="block">{row.turn_id} · v{row.version}</code>
          <span className="block text-xs tabular-nums text-[var(--sub)]">{row.completed_at ? new Date(row.completed_at).toLocaleString() : '进行中'}</span>
        </button>)}
      </div>
      {list && (page > 1 || list.total_pages > 1) && <div className="flex items-center justify-between">
        <Button size="sm" disabled={page === 1} onClick={() => void load(page - 1)}>上一页</Button>
        <span>第 {page} / {list.total_pages} 页</span>
        <Button size="sm" disabled={page >= list.total_pages} onClick={() => void load(page + 1)}>下一页</Button>
      </div>}
    </div>
    <div className="max-h-[80vh] min-w-0 overflow-y-auto p-5" key={selected}>
      {error ? <Notice tone="danger" action={<Button size="sm" onClick={() => void load(page, selected)}>{selected ? '重试读取详情' : '重试读取轮次'}</Button>}>
        {error.httpStatus === 403 || error.httpStatus === 401 ? '访问权限已失效，请核对项目权限。' : error.httpStatus === 404 ? '记录不存在或已超过保留期。' : '交互记录读取失败，请稍后重试。'}
        <p>code <code>{error.code}</code> · request_id <code>{error.requestId || '未知'}</code></p>
      </Notice> : expired || pastRetention ? <Notice tone="warning">该交互记录已超过 30 天留存期并已清理</Notice>
        : detail ? <TraceBody row={detail} /> : selected ? <p role="status">正在读取详情…</p> : <p>选择左侧轮次，查看完整问答与 SQL。</p>}
    </div>
  </section>;
}

function TraceBody({ row }: { row: Detail }) {
  return <article className="space-y-3 leading-6">
    <h3 className="font-semibold">{sources[row.source]} · {row.turn_id} · v{row.version}</h3>
    <p className="text-[var(--sub)]">Trace {row.trace_id} · 发布 {row.release_id || '缺失'}</p>
    {!row.complete && <Notice tone="warning">本轮记录不完整，缺失内容不会补推。</Notice>}
    <h4 className="font-semibold">用户提问</h4>
    <p className="whitespace-pre-wrap">{row.question || '缺失'}</p>
    <h4 className="font-semibold">最终回答</h4>
    <p className="whitespace-pre-wrap">{row.answer || '缺失'}</p>
    <h4 className="font-semibold">B 区与 C 区引用</h4>
    {row.references_json.length ? <ul>{row.references_json.map(ref => <li key={ref}><code>{ref}</code></li>)}</ul> : <p>暂无引用</p>}
    <h4 className="font-semibold">SQL 记录</h4>
    {!row.sql_attempts ? <p>记录缺失</p> : !row.sql_attempts.length ? <p>未生成 SQL</p> :
      <div className="overflow-x-auto" tabIndex={0}>
        <table aria-label="SQL 尝试" className="w-full min-w-[32rem] text-left text-[13px] [&_th]:whitespace-nowrap [&_th]:p-2 [&_td]:p-2">
          <thead className="bg-[var(--tint2)]"><tr><th>尝试序号</th><th>客户端报告</th><th>服务端核验</th><th>SQL 与执行信息</th></tr></thead>
          <tbody>{row.sql_attempts.map((attempt, index) => <tr key={index} className="border-b border-[var(--line)] align-top">
            <td>{attempt.attempt_seq ?? '未知'}</td>
            <td>{statuses[attempt.status] ?? attempt.status}</td>
            <td>{attempt.verified_status ? statuses[attempt.verified_status] ?? attempt.verified_status : <StatusBadge tone="amber">未核验</StatusBadge>}</td>
            <td><pre className="whitespace-pre-wrap">{attempt.sql || '缺失'}</pre>
              {attempt.query_exec_id && <p>query_exec_id <code>{attempt.query_exec_id}</code></p>}
              {attempt.version && <p>version <code>{attempt.version}</code></p>}
            </td>
          </tr>)}</tbody>
        </table>
      </div>}
  </article>;
}
