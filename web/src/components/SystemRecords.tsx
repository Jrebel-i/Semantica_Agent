import { ArrowLeft, ChevronLeft, ChevronRight, Play } from 'lucide-react';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView, SubmissionErrorView, type RequestViewState, type SubmissionError } from './RequestStateView';
import { useDetailFocus } from './useDetailFocus';
import type { AccessResult } from './useOperationAccess';

type Row = { project_id: string };
type Page<T> = { items: T[]; page: number; total_pages: number; total: number };
type Read<T> = { kind: 'ready'; data: T } | Extract<RequestViewState, { kind: 'loading' | 'error' }>;

// Events and jobs can load a page and inspect a row independently. A change
// of project or applied filters invalidates both reads, paging only the list.
export function useSystemRecords<T extends Row, D extends T = T>({
  projectId, label, idOf, deny, readPage, readDetail,
}: {
  projectId: string | null;
  label: '任务' | '事件';
  idOf: (row: T) => string;
  deny: (result: AccessResult) => boolean;
  readPage: (page: number, signal: AbortSignal) => Promise<ApiResult<Page<T>>>;
  readDetail: (id: string, signal: AbortSignal) => Promise<ApiResult<D>>;
}) {
  const [pages] = useState(() => new RequestGenerationGuard());
  const [details] = useState(() => new RequestGenerationGuard());
  const [list, setList] = useState<Read<Page<T>>>({ kind: 'loading' });
  const [detail, setDetail] = useState<Read<D> | null>(null);
  const [selectedId, select] = useState<string | null>(null);
  const focus = useDetailFocus(selectedId);
  const scroll = useRef<HTMLDivElement>(null);
  const savedTop = useRef(0);

  const loadPage = useCallback(async (page: number) => {
    const { signal } = pages.next();
    setList({ kind: 'loading' });
    const result = await readPage(page, signal);
    if (signal.aborted || result.aborted || deny(result)) return;
    const data = result.data;
    if (result.ok && data && Array.isArray(data.items) &&
        data.items.every(row => !projectId || row.project_id === projectId)) {
      setList({ kind: 'ready', data });
    } else {
      setList({ kind: 'error', requestId: result.requestId, onRetry: () => void loadPage(page),
        message: '无法核对当前范围的' + (label === '事件' ? '运行事件' : label) + '。' });
    }
  }, [pages, readPage, deny, projectId, label]);

  const back = useCallback(() => {
    details.abort();
    select(null);
    setDetail(null);
  }, [details]);

  useEffect(() => {
    back();
    savedTop.current = 0;
    void loadPage(1);
    return () => { pages.abort(); details.abort(); };
  }, [back, pages, details, loadPage]);

  useLayoutEffect(() => {
    if (selectedId === null && scroll.current) scroll.current.scrollTop = savedTop.current;
  }, [selectedId]);

  async function openDetail(id: string) {
    if (scroll.current) savedTop.current = scroll.current.scrollTop;
    select(id);
    const { signal } = details.next();
    setDetail({ kind: 'loading' });
    const result = await readDetail(id, signal);
    if (signal.aborted || result.aborted || deny(result)) return;
    const data = result.data;
    if (result.ok && data && idOf(data) === id && (!projectId || data.project_id === projectId)) {
      setDetail({ kind: 'ready', data });
    } else {
      setDetail({ kind: 'error', message: '无法核对当前' + label + '，请重试。',
        requestId: result.requestId, onRetry: () => void openDetail(id) });
    }
  }
  return { list, detail, selectedId, focus, scroll, loadPage, openDetail, back, idOf };
}

type Records<T extends Row, D extends T> = ReturnType<typeof useSystemRecords<T, D>>;

export function SystemRecordList<T extends Row, D extends T>({ records, name, empty, children }: {
  records: Records<T, D>;
  name: 'jobs' | 'events';
  empty: Extract<RequestViewState, { kind: 'empty' }>;
  children: (row: T) => ReactNode;
}) {
  const { list, scroll, focus, selectedId, idOf, openDetail, loadPage } = records;
  if (list.kind !== 'ready') return <RequestStateView state={list} />;
  const { items, total, page, total_pages } = list.data;
  if (!items.length) return <RequestStateView state={empty} />;
  const button = 'inline-flex items-center gap-1 rounded-lg border border-[var(--line)] px-2.5 py-1 text-[12px] hover:bg-[var(--hover)]';
  return <div className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)]">
    <div className="flex items-center justify-between border-b border-[var(--line)] px-4 py-2.5 text-[12px] text-[var(--muted)]">
      <span data-testid={name + '-total-count'}>共 {total} {name === 'jobs' ? '个任务' : '条（服务端统计）'}</span>
      <span className="font-mono">第 {page} / {total_pages} 页</span>
    </div>
    <div ref={scroll} data-testid={name + '-list-scroll'} className="max-h-[360px] divide-y divide-[var(--line)] overflow-y-auto">
      {items.map(row => {
        const id = idOf(row);
        const active = selectedId === id;
        return <button key={id} type="button" data-row-id={id} aria-current={active ? 'true' : undefined}
          onClick={e => { focus.origin.current = e.currentTarget; void openDetail(id); }}
          className={`block w-full px-4 py-3 text-left transition-colors ${active ? 'bg-[var(--tint2)]' : 'hover:bg-[var(--hover)]'}`}>
          {children(row)}
        </button>;
      })}
    </div>
    <div className="flex items-center justify-between border-t border-[var(--line)] px-4 py-2.5">
      <button type="button" disabled={page <= 1} onClick={() => void loadPage(page - 1)} className={button}>
        <ChevronLeft className="h-3.5 w-3.5" /><span>上一页</span>
      </button>
      <button type="button" disabled={page >= total_pages} onClick={() => void loadPage(page + 1)} className={button}>
        <span>下一页</span><ChevronRight className="h-3.5 w-3.5" />
      </button>
    </div>
  </div>;
}

export function SystemRecordDetail<T extends Row, D extends T>({ records, backLabel, empty, children }: {
  records: Records<T, D>;
  backLabel: string;
  empty: string;
  children: (item: D) => ReactNode;
}) {
  const { detail, focus, back } = records;
  return <div className={`min-w-0 ${detail ? 'block' : 'hidden min-[721px]:block'}`}>
    {detail && <button type="button" ref={focus.back} onClick={back}
      className="mb-3 inline-flex items-center gap-1.5 text-[13px] font-medium text-[var(--accent)] hover:underline min-[721px]:hidden">
      <ArrowLeft className="h-3.5 w-3.5" /><span>{backLabel}</span>
    </button>}
    {!detail ? <div className="rounded-2xl border border-dashed border-[var(--line)] bg-[var(--sheet)] p-8 text-center text-[13px] text-[var(--muted)]">
      {empty}
    </div> : detail.kind === 'ready' ? children(detail.data) : <RequestStateView state={detail} />}
  </div>;
}

export function RecordSelect({ label, ...select }: {
  label: string;
  value: string;
  onChange: React.ChangeEventHandler<HTMLSelectElement>;
  children: ReactNode;
}) {
  return (
    <label className="block text-[13px]">
      <span className="font-medium">{label}</span>
      <select {...select} className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-2 text-[13px]" />
    </label>
  );
}

export function CreateRecordDialog({ kind, projectId, open, submitting, error, submit, cancel, children }: {
  kind: 'event' | 'job';
  projectId: string | null;
  open: boolean;
  submitting: boolean;
  error: SubmissionError | null;
  submit: (event: FormEvent) => Promise<void>;
  cancel: () => void;
  children: ReactNode;
}) {
  const job = kind === 'job';
  const prefix = job ? 'submit-job' : 'create-event';
  const scope = projectId ?? 'platform';
  const button = 'rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]';
  const action = submitting ? '提交中…' : job ? '创建任务' : '提交保存';
  return (
    <AccessibleModal open={open} title={job ? '提交持久化后台任务' : '记录运维事件'}
      description={job
        ? `作用域：${scope}；同项目同类型活跃幂等键冲突将返回 409 并保留输入`
        : `写入当前项目作用域（${scope}），提交校验失败将保留已输入内容`}
      onClose={() => !submitting && cancel()} testId={`${prefix}-modal`}>
      <form onSubmit={event => void submit(event)} noValidate className="space-y-3.5">
        {error && <SubmissionErrorView error={error} testId={`${prefix}-error`} />}
        {children}
        <div className="flex items-center justify-end gap-2 border-t border-[var(--line)] pt-3">
          <button type="button" onClick={cancel}
            className="rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[13px] hover:bg-[var(--hover)]">
            取消
          </button>
          <button type="submit" disabled={submitting} className={job ? 'inline-flex items-center gap-1.5 ' + button : button}>
            {job ? <><Play className="h-3.5 w-3.5" /><span>{action}</span></> : action}
          </button>
        </div>
      </form>
    </AccessibleModal>
  );
}
