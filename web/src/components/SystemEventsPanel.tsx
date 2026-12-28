import { Plus, Search } from 'lucide-react';
import { Button } from './ui/Button';
import { PageHeader } from './ui/PageHeader';
import { Toolbar } from './ui/Toolbar';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { SelectField, TextField, TextareaField } from './ui/FormControls';
import { SystemIdentifier } from './SystemIdentifier';
import { CreateRecordDialog, RecordSelect, SystemRecordDetail, SystemRecordList, useSystemRecords } from './SystemRecords';
import { operationText } from './operationLabels';
import { useOperationAccess } from './useOperationAccess';
import { useUnsavedChanges } from './UnsavedChanges';
import { useCallback, useState, type FormEvent } from 'react';
import type { ValidationFieldError } from '../lib/apiClient';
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

const EVENT_TITLE_MIN_LENGTH = 3;
const EVENT_TITLE_MAX_LENGTH = 160;
const EVENT_DETAIL_MAX_LENGTH = 2000;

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
    if (formSubmitting) return;
    const trimmedTitle = formTitle.trim();
    const trimmedDetail = formDetail.trim();
    const titleLen = [...trimmedTitle].length;
    const detailLen = [...trimmedDetail].length;
    const clientFieldErrors: ValidationFieldError[] = [];
    if (titleLen === 0) {
      clientFieldErrors.push({ loc: ['title'], msg: '事件标题不能为空', type: 'required' });
    } else if (titleLen < EVENT_TITLE_MIN_LENGTH) {
      clientFieldErrors.push({
        loc: ['title'],
        msg: `事件标题至少 ${EVENT_TITLE_MIN_LENGTH} 个字符`,
        type: 'too_short',
      });
    } else if (titleLen > EVENT_TITLE_MAX_LENGTH) {
      clientFieldErrors.push({
        loc: ['title'],
        msg: `事件标题最多 ${EVENT_TITLE_MAX_LENGTH} 个字符`,
        type: 'too_long',
      });
    }
    if (detailLen === 0) {
      clientFieldErrors.push({ loc: ['detail'], msg: '详细说明不能为空', type: 'required' });
    } else if (detailLen > EVENT_DETAIL_MAX_LENGTH) {
      clientFieldErrors.push({
        loc: ['detail'],
        msg: `详细说明最多 ${EVENT_DETAIL_MAX_LENGTH} 个字符`,
        type: 'too_long',
      });
    }
    if (clientFieldErrors.length > 0) {
      setFormError({
        code: 'VALIDATION_ERROR',
        message: '请核对事件标题、类别与详细说明。',
        requestId: null,
        fieldErrors: clientFieldErrors,
      });
      return;
    }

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
      fieldErrors: res.fieldErrors ?? [],
    });
  };

  const fieldError = (fieldName: string) =>
    formError?.fieldErrors.find((item) => item.loc.at(-1) === fieldName)?.msg;

  if(denied) return <RequestStateView state={denied}/>;
  const isReadingDetail = selectedId !== null;

  return (
    <section data-testid="system-events-panel" className="space-y-4">
      <PageHeader compact as="h2" title="运行事件"
        subtitle={`列表范围 · ${projectId ?? '全部项目'}。新事件将记录到 ${projectId ?? '平台'}。`}
        actions={<Button variant="primary" data-testid="btn-open-create-event" leadingIcon={<Plus size={16} />}
          onClick={() => { setFormError(null); setCreateOpen(true); }}>记录运维事件</Button>} />
      <div className={`grid gap-4 ${isReadingDetail ? 'lg:grid-cols-[minmax(0,1fr)_minmax(320px,34%)]' : ''}`}>
        <div className={`min-w-0 space-y-3 ${isReadingDetail ? 'hidden lg:block' : ''}`}>
          <form onSubmit={handleSearchSubmit}>
            <Toolbar>
              <TextField id="event-search" label="检索系统事件" type="search" ref={focus.filter}
                value={searchInput} onValue={setSearchInput} placeholder="搜索标题或详情…" />
              <SelectField id="event-category" label="事件分类筛选" value={category}
                onChange={e => setCategory(e.target.value as EventCategory | '')}>
              <option value="">全部分类</option>
              <option value="bootstrap">初始化</option>
              <option value="migration">迁移</option>
              <option value="healthcheck">探针检查</option>
              <option value="note">运维记录</option>
              </SelectField>
              <Button className="self-end" size="sm" type="submit" leadingIcon={<Search size={16} />}>筛选</Button>
            </Toolbar>
          </form>

          <SystemRecordList records={records} name="events" title={item => operationText(item.title)}
            columns={['事件标题', '严重级别', '分类', '所属项目', '产生时间 (UTC)']} empty={{
            kind: 'empty',
            title: '暂无匹配的系统事件',
            description: appliedSearch || category
              ? '当前筛选条件下没有记录，可清空搜索词或切换项目范围。'
              : '当前项目范围尚未登记运维事件，可点击右上角「记录运维事件」创建。',
          }}>
            {item => <>
              <td><StatusBadge dot tone={item.severity === 'error' ? 'danger' : item.severity === 'warning' ? 'amber' : 'info'}>{SEVERITY_LABELS[item.severity]}</StatusBadge></td>
              <td>{CATEGORY_LABELS[item.category]}</td>
              <td className="max-w-[12rem] truncate font-mono">{operationText(item.project_id)}</td>
              <td className="tabular-nums text-[var(--sub)]">{item.created_at_utc}</td>
            </>}
          </SystemRecordList>
        </div>

        <SystemRecordDetail records={records} backLabel="返回列表"
          empty="选择事件标题，查看请求号、所属项目与详细说明。">
          {item => (
            <Panel key={item.id} data-testid="event-detail-card" title={operationText(item.title)}
              className="[overflow-wrap:anywhere]" badge={<StatusBadge tone="neutral">{CATEGORY_LABELS[item.category]} · {SEVERITY_LABELS[item.severity]}</StatusBadge>}>

              <p className="mt-4 whitespace-pre-wrap break-words text-[14px] leading-relaxed text-[var(--ink)]">
                {operationText(item.detail)}
              </p>

              <dl className="mt-5 grid grid-cols-1 gap-2 border-t border-[var(--line)] pt-3 text-[12px] sm:grid-cols-2">
                <div>
                  <dt className="text-[var(--muted)]">产生时间 (UTC)</dt>
                  <dd className="mt-0.5 font-mono">{item.created_at_utc}</dd>
                </div>
                <SystemIdentifier label="事件编号" value={item.id} />
                <SystemIdentifier label="项目编号" value={item.project_id} />
                <SystemIdentifier label="请求号" value={item.request_id} />
              </dl>
            </Panel>
          )}
        </SystemRecordDetail>
      </div>

      <CreateRecordDialog
        kind="event" projectId={projectId} open={createOpen} submitting={formSubmitting}
        error={formError} submit={handleCreateSubmit} cancel={() => setCreateOpen(false)}
      >
        <fieldset disabled={formSubmitting} className="space-y-3.5">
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

          <TextField id="event-title" label="事件标题（3-160 个字符）" required
            disabled={formSubmitting} error={fieldError('title')} value={formTitle} onValue={setFormTitle}
            placeholder="例如：验证空库迁移与分页统计" />
          <TextareaField id="event-description" rows={3} label="详细说明" hint="必填，最多 2000 个字符" required
            disabled={formSubmitting} error={fieldError('detail')}
            value={formDetail} onValue={setFormDetail}
            placeholder="填写非敏感的操作说明或验证结果" />
        </fieldset>
      </CreateRecordDialog>
    </section>
  );
}
