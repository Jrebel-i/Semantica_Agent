import { ArrowLeft, Play } from 'lucide-react';
import { useId } from 'react';
import { Button } from './ui/Button';
import { SelectField } from './ui/FormControls';
import { PageControls } from './ui/PageControls';
import { TableContainer } from './ui/TableContainer';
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

  const currentPage = useRef(1);
  const loadPage = useCallback(async (page: number) => {
    currentPage.current = page;
    const { signal } = pages.next();
    setList({ kind: 'loading' });
    const result = await readPage(page, signal);
    if (signal.aborted || result.aborted || deny(result)) return;
    const data = result.data;
    if (result.ok && data && Array.isArray(data.items) &&
        data.items.every(row => !projectId || row.project_id === projectId)) {
      if (!data.items.length && page > 1 && data.total_pages < page) {
        void loadPage(Math.max(1, data.total_pages));
        return;
      }
      currentPage.current = data.page;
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
    if (typeof window !== 'undefined' && window.innerWidth >= 1024) {
      const origin = focus.origin.current;
      focus.origin.current = null;
      if (origin?.isConnected) {
        queueMicrotask(() => {
          if (origin.isConnected) origin.focus();
        });
      }
    }
  }, [details, focus.origin]);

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
    if (focus.origin.current?.getAttribute('data-row-id') !== id) focus.origin.current = null;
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
  return { list, detail, selectedId, focus, scroll, currentPage, loadPage, openDetail, back, idOf };
}

type Records<T extends Row, D extends T> = ReturnType<typeof useSystemRecords<T, D>>;

export function SystemRecordList<T extends Row, D extends T>({ records, name, empty, columns, title, children }: {
  columns: string[];
  title: (row: T) => string;
  records: Records<T, D>;
  name: 'jobs' | 'events';
  empty: Extract<RequestViewState, { kind: 'empty' }>;
  children: (row: T) => ReactNode;
}) {
  const { list, scroll, focus, selectedId, idOf, openDetail, loadPage } = records;
  if (list.kind !== 'ready') return <RequestStateView state={list} />;
  const { items, total, page, total_pages } = list.data;
  if (!items.length) return <RequestStateView state={empty} />;
  const label = name === 'jobs' ? '后台任务' : '运行事件';
  return <div className="space-y-3">
    <div data-testid={name + '-total-count'} className="text-[13px] text-[var(--sub)]">
      共 {total} {name === 'jobs' ? '个任务' : '条（服务端统计）'}
    </div>
    <TableContainer stickyHeader ref={scroll} aria-label={label} data-testid={name + '-list-scroll'} className="max-h-[55vh]">
      <table className="whitespace-nowrap">
        <thead><tr>{columns.map(col => <th key={col} scope="col">{col}</th>)}</tr></thead>
        <tbody>{items.map(row => {
        const id = idOf(row);
        const active = selectedId === id;
        return <tr key={id} className={active ? 'bg-[var(--tint)]' : ''}>
          <td><Button variant="ghost" size="sm" data-row-id={id} aria-current={active || undefined}
            onClick={e => { focus.origin.current = e.currentTarget; void openDetail(id); }}>
            <span className={`max-w-[14rem] truncate font-semibold text-[var(--accent)] underline underline-offset-4 ${name === 'jobs' ? 'font-mono' : ''}`}>{title(row)}</span>
          </Button></td>
          {children(row)}
        </tr>;
      })}</tbody></table>
    </TableContainer>
    <PageControls page={page} totalPages={total_pages} prefix={name} setPage={update => void loadPage(update(page))} />
  </div>;
}

export function SystemRecordDetail<T extends Row, D extends T>({ records, backLabel, empty, children }: {
  records: Records<T, D>;
  backLabel: string;
  empty: string;
  children: (item: D) => ReactNode;
}) {
  const { detail, focus, back } = records;
  if (!detail) return <p className="text-[13px] text-[var(--muted)]">{empty}</p>;
  return <div className="min-w-0 space-y-3">
    <Button size="sm" ref={focus.back} onClick={back} leadingIcon={<ArrowLeft size={16} />}>{backLabel}</Button>
    {detail.kind === 'ready' ? children(detail.data) : <RequestStateView state={detail} />}
  </div>;
}

export function RecordSelect({ label, ...select }: {
  label: string;
  value: string;
  onChange: React.ChangeEventHandler<HTMLSelectElement>;
  children: ReactNode;
}) {
  return <SelectField id={useId()} label={label} {...select} />;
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
          <Button onClick={cancel} disabled={submitting}>取消</Button>
          <Button variant="primary" type="submit" loading={submitting} leadingIcon={job && <Play size={16} />}>{action}</Button>
        </div>
      </form>
    </AccessibleModal>
  );
}
