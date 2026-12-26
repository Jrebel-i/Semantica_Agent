import { Plus, Search } from 'lucide-react';
import { CreateRecordDialog, RecordSelect, SystemRecordDetail, SystemRecordList, useSystemRecords } from './SystemRecords';
import { operationText } from './operationLabels';
import { useOperationAccess } from './useOperationAccess';
import { useUnsavedChanges } from './UnsavedChanges';
import { useCallback, useState, type FormEvent } from 'react';
import {
  createSystemEvent,
  fetchSystemEventDetail,
  fetchSystemEvents,
  type EventCategory,
  type EventSeverity,
  type SystemEventItem,
} from '../lib/systemApi';
import { RequestStateView, type SubmissionError } from './RequestStateView';

interface SystemEventsPanelProps {
  projectId: string | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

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
  const [createOpen, setCreateOpen] = useState(false);
  const [formTitle, setFormTitle] = useState('');
  const [formDetail, setFormDetail] = useState('');
  const [formCategory, setFormCategory] = useState<EventCategory>('note');
  const [formSeverity, setFormSeverity] = useState<EventSeverity>('info');
  const [formSubmitting, setFormSubmitting] = useState(false);
  const [formError, setFormError] = useState<SubmissionError | null>(null);

  const {deny,denied}=useOperationAccess(undefined);
  useUnsavedChanges(!denied && !!(formTitle || formDetail || formCategory!=='note' || formSeverity!=='info'));
  const readPage = useCallback((page: number, signal: AbortSignal) => fetchSystemEvents({
    projectId, category, search: appliedSearch, page, pageSize: 5, signal, onUnauthorized,
  }), [projectId, category, appliedSearch, onUnauthorized]);
  const records = useSystemRecords<SystemEventItem>({
    projectId, deny, label: '事件', idOf: item => item.id, readPage,
    readDetail: (id, signal) => fetchSystemEventDetail(id, { projectId, signal, onUnauthorized }),
  });
  const { loadPage, selectedId, focus } = records;

  const handleSearchSubmit = (event: FormEvent) => {
    event.preventDefault();
    setAppliedSearch(searchInput);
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
      void loadPage(1);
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

          <SystemRecordList records={records} name="events" empty={{
            kind: 'empty',
            title: '暂无匹配的系统事件',
            description: appliedSearch || category
              ? '当前筛选条件下没有记录，可清空搜索词或切换项目范围。'
              : '当前项目范围尚未登记运维事件，可点击右上角「记录运维事件」创建。',
          }}>
            {item => <>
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
            </>}
          </SystemRecordList>
        </div>

        <SystemRecordDetail records={records} backLabel="返回列表"
          empty="从左侧选择一条事件记录以查看请求号、所属项目与详细说明。">
          {item => (
            <article
              data-testid="event-detail-card"
              className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
            >
              <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--line)] pb-3">
                <div className="min-w-0">
                  <h3 className="break-words text-[18px] font-semibold">{operationText(item.title)}</h3>
                  <div className="mt-1 font-mono text-[12px] text-[var(--muted)]">
                    {operationText(item.id)} · project={operationText(item.project_id)}
                  </div>
                </div>
                <span className="rounded-md bg-[var(--tint)] px-2.5 py-0.5 text-[12px] font-medium text-[var(--accent)]">
                  {CATEGORY_LABELS[item.category]}
                </span>
              </div>

              <p className="mt-4 whitespace-pre-wrap break-words text-[14px] leading-relaxed text-[var(--ink)]">
                {operationText(item.detail)}
              </p>

              <dl className="mt-5 grid grid-cols-1 gap-2 border-t border-[var(--line)] pt-3 text-[12px] sm:grid-cols-2">
                <div>
                  <dt className="text-[var(--muted)]">产生时间 (UTC)</dt>
                  <dd className="mt-0.5 font-mono">{item.created_at_utc}</dd>
                </div>
                <div>
                  <dt className="text-[var(--muted)]">记录 Request ID</dt>
                  <dd className="mt-0.5 break-all font-mono">{operationText(item.request_id)}</dd>
                </div>
              </dl>
            </article>
          )}
        </SystemRecordDetail>
      </div>

      <CreateRecordDialog
        kind="event" projectId={projectId} open={createOpen} submitting={formSubmitting}
        error={formError} submit={handleCreateSubmit} cancel={() => setCreateOpen(false)}
      >
        <div className="grid gap-3 sm:grid-cols-2">
          <RecordSelect label="事件分类" value={formCategory}
            onChange={(e) => setFormCategory(e.target.value as EventCategory)}>
            <option value="note">运维记录</option>
            <option value="healthcheck">探针检查</option>
            <option value="migration">迁移</option>
          </RecordSelect>

          <RecordSelect label="严重级别" value={formSeverity}
            onChange={(e) => setFormSeverity(e.target.value as EventSeverity)}>
            <option value="info">信息</option>
            <option value="warning">警告</option>
            <option value="error">异常</option>
          </RecordSelect>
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
      </CreateRecordDialog>
    </section>
  );
}
