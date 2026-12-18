import { ArrowLeft, ChevronLeft, ChevronRight, Plus, Search } from 'lucide-react';
import { useDetailFocus } from './useDetailFocus';
import { operationText } from './operationLabels';
import { useOperationAccess } from './useOperationAccess';
import { useUnsavedChanges } from './UnsavedChanges';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard, type ValidationFieldError } from '../lib/apiClient';
import {
  createSystemEvent,
  fetchSystemEventDetail,
  fetchSystemEvents,
  type EventCategory,
  type EventSeverity,
  type PaginatedSystemEvents,
  type SystemEventItem,
} from '../lib/systemApi';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView, type RequestViewState } from './RequestStateView';

interface SystemEventsPanelProps {
  projectId: string | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const PAGE_SIZE = 5;

const CATEGORY_LABELS: Record<EventCategory, string> = {
  bootstrap: '初始化',
  migration: '迁移',
  healthcheck: '探针检查',
  note: '运维记录',
};

const SEVERITY_LABELS: Record<EventSeverity, string> = {
  info: '信息',
  warning: '警告',
  error: '异常',
};

export function SystemEventsPanel(props:SystemEventsPanelProps) {
  return <EventScope key={props.projectId} {...props}/>;
}
function EventScope({ projectId, onUnauthorized }: SystemEventsPanelProps) {
  const [searchInput, setSearchInput] = useState('');
  const [appliedSearch, setAppliedSearch] = useState('');
  const [category, setCategory] = useState<EventCategory | ''>('');
  const [, setPage] = useState(1);

  const [listOutcome, setListOutcome] = useState<
    | { kind: 'loading' }
    | { kind: 'ready'; payload: PaginatedSystemEvents; requestId: string | null }
    | { kind: 'view_state'; viewState: RequestViewState }
  >({ kind: 'loading' });

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detailState, setDetailState] = useState<
    | { kind: 'idle' }
    | { kind: 'loading' }
    | { kind: 'ready'; item: SystemEventItem; requestId: string | null }
    | { kind: 'view_state'; viewState: RequestViewState }
  >({ kind: 'idle' });

  const [createOpen, setCreateOpen] = useState(false);
  const [formTitle, setFormTitle] = useState('');
  const [formDetail, setFormDetail] = useState('');
  const [formCategory, setFormCategory] = useState<EventCategory>('note');
  const [formSeverity, setFormSeverity] = useState<EventSeverity>('info');
  const [formSubmitting, setFormSubmitting] = useState(false);
  const [formError, setFormError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    fieldErrors: ValidationFieldError[];
  } | null>(null);

  const {deny,denied}=useOperationAccess(undefined);
  useUnsavedChanges(!denied && !!(formTitle || formDetail || formCategory!=='note' || formSeverity!=='info'));
  const listGuardRef = useRef(new RequestGenerationGuard());
  const detailGuardRef = useRef(new RequestGenerationGuard());
  const focus=useDetailFocus(selectedId);
  const listScrollRef = useRef<HTMLDivElement | null>(null);
  const savedScrollTopRef = useRef(0);
  const prevSelectedIdRef = useRef<string | null>(null);

  const loadEvents = useCallback(
    async (targetPage: number, targetSearch: string, targetCategory: EventCategory | '') => {
      const { generation, signal } = listGuardRef.current.next();
      setListOutcome({ kind: 'loading' });
      const res = await fetchSystemEvents({
        projectId,
        search: targetSearch,
        category: targetCategory,
        page: targetPage,
        pageSize: PAGE_SIZE,
        signal,
        onUnauthorized,
      });

      if (!listGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }

      if (deny(res)) return;
      if (res.kind === 'ok' && res.data && Array.isArray(res.data.items) && res.data.items.every(row=>!projectId || row.project_id===projectId)) {
        setListOutcome({ kind: 'ready', payload: res.data, requestId: res.requestId });
        return;
      }

      setListOutcome({
        kind: 'view_state',
        viewState: {
          kind: 'error',
          message: '无法核对当前范围的运行事件。',
          requestId: res.requestId,
          onRetry: () => void loadEvents(targetPage, targetSearch, targetCategory),
        },
      });
    },
    [deny, onUnauthorized, projectId],
  );

  // Project switch: reset selection/page/scroll and increment generation guard so stale responses drop.
  useEffect(() => {
    detailGuardRef.current.abort();
    setSelectedId(null);
    setDetailState({ kind: 'idle' });
    setPage(1);
    savedScrollTopRef.current = 0;
    void loadEvents(1, appliedSearch, category);
    const list=listGuardRef.current,detail=detailGuardRef.current;
    return ()=>{list.abort();detail.abort();};
  }, [projectId, appliedSearch, category, loadEvents]);

  // Restore scrollTop when returning from detail to list view.
  useLayoutEffect(() => {
    if (prevSelectedIdRef.current !== null && selectedId === null && listScrollRef.current) {
      listScrollRef.current.scrollTop = savedScrollTopRef.current;
    }
    prevSelectedIdRef.current = selectedId;
  }, [selectedId]);

  const handleOpenDetail = async (itemId: string) => {
    if (listScrollRef.current) {
      savedScrollTopRef.current = listScrollRef.current.scrollTop;
    }
    setSelectedId(itemId);
    const { generation, signal } = detailGuardRef.current.next();
    setDetailState({ kind: 'loading' });
    const res = await fetchSystemEventDetail(itemId, {
      projectId,
      signal,
      onUnauthorized,
    });
    if (!detailGuardRef.current.isCurrent(generation) || res.aborted) {
      return;
    }
    if (deny(res)) return;
    if (res.kind === 'ok' && res.data?.id===itemId && (!projectId || res.data.project_id===projectId)) {
      setDetailState({ kind: 'ready', item: res.data, requestId: res.requestId });
      return;
    }
    setDetailState({
      kind: 'view_state',
      viewState: {
        kind: 'error',
        message: '无法核对当前事件，请重试。',
        requestId: res.requestId,
        onRetry: () => void handleOpenDetail(itemId),
      },
    });
  };

  const handleBackToList = () => {
    detailGuardRef.current.abort();
    setSelectedId(null);
    setDetailState({ kind: 'idle' });
  };

  const handleSearchSubmit = (event: FormEvent) => {
    event.preventDefault();
    setPage(1);
    setAppliedSearch(searchInput);
  };

  const handlePageChange = (nextPage: number) => {
    setPage(nextPage);
    void loadEvents(nextPage, appliedSearch, category);
  };

  const handleCreateSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setFormSubmitting(true);
    setFormError(null);
    const res = await createSystemEvent(
      {
        project_id: projectId ?? 'platform',
        category: formCategory,
        severity: formSeverity,
        title: formTitle,
        detail: formDetail,
      },
      { onUnauthorized },
    );
    if(deny(res)) return;
    setFormSubmitting(false);

    if (res.kind === 'ok' && res.data?.project_id===(projectId ?? 'platform')) {
      setCreateOpen(false);
      setFormTitle('');
      setFormDetail('');
      setFormCategory('note');
      setFormSeverity('info');
      setFormError(null);
      setPage(1);
      void loadEvents(1, appliedSearch, category);
      return;
    }

    setFormError({
      code: res.code,
      message: '请核对事件标题、类别与详细说明。',
      requestId: res.requestId,
      fieldErrors: [],
    });
  };

  if(denied) return <RequestStateView state={denied}/>;
  const isReadingDetail = selectedId !== null;
  const paginated = listOutcome.kind === 'ready' ? listOutcome.payload : null;

  return (
    <section data-testid="system-events-panel" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-[16px] font-semibold">运行事件</h2>
          <p className="mt-0.5 text-[13px] text-[var(--muted)]">
            列表范围 · {projectId ?? '全部项目'}。新事件将记录到 {projectId ?? '平台'}。
          </p>
        </div>

        <button
          type="button"
          data-testid="btn-open-create-event"
          onClick={() => {
            setFormError(null);
            setCreateOpen(true);
          }}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 py-2 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
        >
          <Plus className="h-4 w-4" />
          <span>记录运维事件</span>
        </button>
      </div>

      <div className="grid gap-5 min-[721px]:grid-cols-2">
        {/* List column: visible on desktop always, hidden on mobile while reading detail */}
        <div className={`min-w-0 space-y-3 ${isReadingDetail ? 'hidden min-[721px]:block' : 'block'}`}>
          <form onSubmit={handleSearchSubmit} className="flex flex-wrap items-center gap-2">
            <div className="relative min-w-0 flex-1">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--muted)]" />
              <input
                type="search"
                ref={focus.filter}
                aria-label="检索系统事件"
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
                placeholder="搜索标题或详情…"
                className="w-full rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] py-1.5 pl-8 pr-3 text-[13px] text-[var(--ink)] placeholder:text-[var(--muted)]"
              />
            </div>

            <select
              aria-label="事件分类筛选"
              value={category}
              onChange={(e) => {
                setPage(1);
                setCategory(e.target.value as EventCategory | '');
              }}
              className="rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1.5 text-[13px] text-[var(--ink)]"
            >
              <option value="">全部分类</option>
              <option value="bootstrap">初始化</option>
              <option value="migration">迁移</option>
              <option value="healthcheck">探针检查</option>
              <option value="note">运维记录</option>
            </select>

            <button
              type="submit"
              className="rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
            >
              筛选
            </button>
          </form>

          {listOutcome.kind === 'loading' && <RequestStateView state={{ kind: 'loading' }} />}

          {listOutcome.kind === 'view_state' && <RequestStateView state={listOutcome.viewState} />}

          {paginated && paginated.items.length === 0 && (
            <RequestStateView
              state={{
                kind: 'empty',
                title: '暂无匹配的系统事件',
                description: appliedSearch || category
                  ? '当前筛选条件下没有记录，可清空搜索词或切换项目范围。'
                  : '当前项目范围尚未登记运维事件，可点击右上角「记录运维事件」创建。',
              }}
            />
          )}

          {paginated && paginated.items.length > 0 && (
            <div className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)]">
              <div className="flex items-center justify-between border-b border-[var(--line)] px-4 py-2.5 text-[12px] text-[var(--muted)]">
                <span data-testid="events-total-count">共 {paginated.total} 条（服务端统计）</span>
                <span className="font-mono">
                  第 {paginated.page} / {paginated.total_pages} 页
                </span>
              </div>

              <div
                ref={listScrollRef}
                data-testid="events-list-scroll"
                className="max-h-[360px] divide-y divide-[var(--line)] overflow-y-auto"
              >
                {paginated.items.map((item) => {
                  const active = selectedId === item.id;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      data-row-id={item.id}
                      onClick={e=>{focus.origin.current=e.currentTarget;void handleOpenDetail(item.id);}}
                      aria-current={active ? 'true' : undefined}
                      className={`block w-full px-4 py-3 text-left transition-colors ${
                        active ? 'bg-[var(--tint2)]' : 'hover:bg-[var(--hover)]'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate text-[14px] font-semibold text-[var(--ink)]">
                          {operationText(item.title)}
                        </span>
                        <span className="shrink-0 rounded-md bg-[var(--tint)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent)]">
                          {CATEGORY_LABELS[item.category]}
                        </span>
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-2 text-[12px] text-[var(--muted)]">
                        <span className="font-mono">{operationText(item.project_id)}</span>
                        <span>·</span>
                        <span>{SEVERITY_LABELS[item.severity]}</span>
                        <span>·</span>
                        <span className="font-mono">{item.created_at_utc}</span>
                      </div>
                    </button>
                  );
                })}
              </div>

              <div className="flex items-center justify-between border-t border-[var(--line)] px-4 py-2.5">
                <button
                  type="button"
                  disabled={paginated.page <= 1}
                  onClick={() => handlePageChange(paginated.page - 1)}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--line)] px-2.5 py-1 text-[12px] hover:bg-[var(--hover)]"
                >
                  <ChevronLeft className="h-3.5 w-3.5" />
                  <span>上一页</span>
                </button>
                <button
                  type="button"
                  disabled={paginated.page >= paginated.total_pages}
                  onClick={() => handlePageChange(paginated.page + 1)}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--line)] px-2.5 py-1 text-[12px] hover:bg-[var(--hover)]"
                >
                  <span>下一页</span>
                  <ChevronRight className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          )}
        </div>

        {/* Detail column */}
        <div className={`min-w-0 ${isReadingDetail ? 'block' : 'hidden min-[721px]:block'}`}>
          {isReadingDetail && (
            <button
              type="button"
              ref={focus.back}
              onClick={handleBackToList}
              className="mb-3 inline-flex items-center gap-1.5 text-[13px] font-medium text-[var(--accent)] hover:underline min-[721px]:hidden"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              <span>返回列表</span>
            </button>
          )}

          {detailState.kind === 'idle' && (
            <div className="rounded-2xl border border-dashed border-[var(--line)] bg-[var(--sheet)] p-8 text-center text-[13px] text-[var(--muted)]">
              从左侧选择一条事件记录以查看请求号、所属项目与详细说明。
            </div>
          )}

          {detailState.kind === 'loading' && <RequestStateView state={{ kind: 'loading' }} />}

          {detailState.kind === 'view_state' && <RequestStateView state={detailState.viewState} />}

          {detailState.kind === 'ready' && (
            <article
              data-testid="event-detail-card"
              className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
            >
              <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--line)] pb-3">
                <div className="min-w-0">
                  <h3 className="break-words text-[18px] font-semibold">{operationText(detailState.item.title)}</h3>
                  <div className="mt-1 font-mono text-[12px] text-[var(--muted)]">
                    {operationText(detailState.item.id)} · project={operationText(detailState.item.project_id)}
                  </div>
                </div>
                <span className="rounded-md bg-[var(--tint)] px-2.5 py-0.5 text-[12px] font-medium text-[var(--accent)]">
                  {CATEGORY_LABELS[detailState.item.category]}
                </span>
              </div>

              <p className="mt-4 whitespace-pre-wrap break-words text-[14px] leading-relaxed text-[var(--ink)]">
                {operationText(detailState.item.detail)}
              </p>

              <dl className="mt-5 grid grid-cols-1 gap-2 border-t border-[var(--line)] pt-3 text-[12px] sm:grid-cols-2">
                <div>
                  <dt className="text-[var(--muted)]">产生时间 (UTC)</dt>
                  <dd className="mt-0.5 font-mono">{detailState.item.created_at_utc}</dd>
                </div>
                <div>
                  <dt className="text-[var(--muted)]">记录 Request ID</dt>
                  <dd className="mt-0.5 break-all font-mono">{operationText(detailState.item.request_id)}</dd>
                </div>
              </dl>
            </article>
          )}
        </div>
      </div>

      <AccessibleModal
        open={createOpen}
        title="记录运维事件"
        description={`写入当前项目作用域（${projectId ?? 'platform'}），提交校验失败将保留已输入内容`}
        onClose={() => !formSubmitting && setCreateOpen(false)}
        testId="create-event-modal"
      >
        <form onSubmit={(e) => void handleCreateSubmit(e)} noValidate className="space-y-3.5">
          {formError && (
            <div
              role="alert"
              data-testid="create-event-error"
              className="rounded-xl border border-red-600/35 bg-red-500/10 p-3 text-[13px]"
            >
              <div className="font-semibold">
                提交未通过（{formError.code}）
              </div>
              <p className="mt-0.5 text-[var(--muted)]">{formError.message}</p>
              {formError.fieldErrors.length > 0 && (
                <ul className="mt-1.5 list-disc pl-4 text-[12px] text-[var(--muted)]">
                  {formError.fieldErrors.map((err, idx) => (
                    <li key={idx}>
                      {err.loc.join('.')}: {err.msg}
                    </li>
                  ))}
                </ul>
              )}
              {formError.requestId && (
                <div className="mt-1.5 font-mono text-[12px] text-[var(--muted)]">
                  request_id: {formError.requestId}
                </div>
              )}
            </div>
          )}

          <div className="grid gap-3 sm:grid-cols-2">
            <label className="block text-[13px]">
              <span className="font-medium">事件分类</span>
              <select
                value={formCategory}
                onChange={(e) => setFormCategory(e.target.value as EventCategory)}
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-2 text-[13px]"
              >
                <option value="note">运维记录</option>
                <option value="healthcheck">探针检查</option>
                <option value="migration">迁移</option>
              </select>
            </label>

            <label className="block text-[13px]">
              <span className="font-medium">严重级别</span>
              <select
                value={formSeverity}
                onChange={(e) => setFormSeverity(e.target.value as EventSeverity)}
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-2 text-[13px]"
              >
                <option value="info">信息</option>
                <option value="warning">警告</option>
                <option value="error">异常</option>
              </select>
            </label>
          </div>

          <label className="block text-[13px]">
            <span className="font-medium">事件标题（至少 3 个字符）</span>
            <input
              type="text"
              value={formTitle}
              onChange={(e) => setFormTitle(e.target.value)}
              placeholder="例如：验证空库迁移与分页统计"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
            />
          </label>

          <label className="block text-[13px]">
            <span className="font-medium">详细说明</span>
            <textarea
              rows={3}
              value={formDetail}
              onChange={(e) => setFormDetail(e.target.value)}
              placeholder="填写非敏感的操作说明或验证结果"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
            />
          </label>

          <div className="flex items-center justify-end gap-2 border-t border-[var(--line)] pt-3">
            <button
              type="button"
              onClick={() => setCreateOpen(false)}
              className="rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[13px] hover:bg-[var(--hover)]"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={formSubmitting}
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
            >
              {formSubmitting ? '提交中…' : '提交保存'}
            </button>
          </div>
        </form>
      </AccessibleModal>
    </section>
  );
}
