import { useContext, useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { apiRequest, RequestGenerationGuard } from '../lib/apiClient';
import type { SessionData } from '../lib/authApi';
import { ReviewSummary } from './ReviewOverview';
import { listUsers } from '../lib/iamApi';
import type { ProjectItem } from '../lib/projectsApi';
import { hasAnyPermission } from '../lib/rbac';
import { buildWorkbenchPath } from '../lib/routes';
import { canOpen } from '../lib/workbenchNavigation';
import { StatusBadge } from './ui/StatusBadge';
import { AccessibleModal } from './AccessibleModal';
import { CliActionHost, type CliAction } from './CliActionHost';
import { RequestStateView, type RequestViewState } from './RequestStateView';

interface Props {
  project: ProjectItem | null;
  session: SessionData;
  close: () => void;
}

const labels = {
  clarification: 'CLI 口径澄清', metric_purpose: 'CLI 业务目的确认',
  physical_request: 'CLI 物理核查声明', query_plan: 'CLI 取数计划确认',
};
const kinds = Object.keys(labels) as CliAction[];
type Counts = Record<CliAction, number>;
type Summary = { project_id: string; counts: Counts; total: number };
const validCount = (n: unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0;

export function WorkbenchTasks({ project, session, close }: Props) {
  const [attempt, retry] = useState(0);
  const [state, setState] = useState<RequestViewState | null>(null);
  const [admissions, setAdmissions] = useState(0);
  const [counts, setCounts] = useState<Counts | null>(null);
  const [cliLoading, setCliLoading] = useState(false);
  const [cliError, setCliError] = useState<RequestViewState | null>(null);
  const [action, setAction] = useState<CliAction | null>(null);
  const [refresh, reload] = useState(0);
  const guard = useRef(new RequestGenerationGuard());
  const projectId = project?.project_id;
  const cli = project?.status === 'active' && hasAnyPermission(session, ['ask:chat'], project.project_id);
  const summary = useContext(ReviewSummary);
  const reviewCount = summary?.counts?.actionable_total;
  const review = project?.status === 'active' && canOpen(session, project, 'distillation');
  // Pending users have no project membership. The directory requires a global grant too.
  const admit = canOpen(session, project, 'governance') && hasAnyPermission(session, ['iam:grant_users'], null);

  useLayoutEffect(() => {
    if (!cli || !projectId) return;
    const controller = new AbortController();
    const query = new URLSearchParams({ project_id: projectId });
    setCliLoading(true);
    setCliError(null);
    void apiRequest<Summary>(`/api/v1/chat/cli-tasks/summary?${query}`, {
      signal: controller.signal, cache: 'no-store',
    }).then(result => {
      if (controller.signal.aborted) return;
      setCliLoading(false);
      const data = result.data;
      if (result.ok && data?.project_id === projectId && kinds.every(k => validCount(data.counts?.[k])) &&
        data.total === kinds.reduce((n, k) => n + data.counts[k], 0)) {
        setCounts(data.counts);
      } else {
        setCliError({ kind: 'error', message: '无法确认 CLI 待办数量，请重试。', requestId: result.requestId,
          onRetry: () => reload(n => n + 1) });
      }
    });
    return () => controller.abort();
  }, [cli, projectId, refresh]);

  useLayoutEffect(() => {
    if (!admit) {
      setState(null);
      setAdmissions(0);
      return;
    }
    const requests = guard.current;
    const { signal, generation } = requests.next();
    setState({ kind: 'loading', label: '正在读取待办…' });
    void listUsers({ status: 'pending', pageSize: 1 }, signal).then(result => {
      if (!requests.isCurrent(generation)) return;
      if (!result.ok || !validCount(result.data?.total)) {
        setState({ kind: result.kind === 'forbidden' ? 'forbidden' : 'error',
          message: result.ok ? '无法确认待办数量。' : result.message, requestId: result.requestId,
          onRetry: () => retry(n => n + 1) });
        return;
      }
      setAdmissions(result.data.total);
      setState(null);
    });
    return () => requests.abort();
  }, [admit, projectId, attempt]);

  const visible = kinds.filter(k => cli && (k === 'clarification' || project?.type === 'warehouse'));
  const pending = visible.some(k => counts?.[k]);
  return <>
    <AccessibleModal open title="我的待办" onClose={close}>
      {review && projectId && (summary?.unavailable ? (
        <RequestStateView state={{ kind: summary.forbidden ? 'forbidden' : 'error', message: '待办统计未知', requestId: summary.requestId, onRetry: summary.refresh }} />
      ) : reviewCount == null ? <p role="status">正在读取待办统计…</p> : reviewCount > 0 && (
        <Link className="workbench-nav justify-between" onClick={close}
          to={buildWorkbenchPath({ projectId, view: 'distillation', subView: 'all' }) + '?view=actionable'}>
          知识待办<StatusBadge tone="amber">{reviewCount}</StatusBadge>
        </Link>
      ))}
      {state ? <RequestStateView state={state} /> : admissions > 0 && (
        <Link className="workbench-nav justify-between" to={buildWorkbenchPath({ projectId, view: 'governance' }) + '?tab=rbac'} onClick={close}>
          待准入用户<StatusBadge tone="amber">{admissions}</StatusBadge>
        </Link>)}
      {cli && cliError && <RequestStateView state={cliError} />}
      {cli && cliLoading && !state && <p role="status" className="px-2 py-3 text-[13px] text-[var(--muted)]">正在读取 CLI 待办…</p>}
      {/* Keep on-demand rows mounted across refresh so the modal can restore focus. */}
      {counts && visible.map(kind => <button className="workbench-nav justify-between border-b border-[var(--line-soft)]" key={kind} aria-haspopup="dialog"
        onClick={event => { event.currentTarget.focus(); setAction(kind); }}>
        {labels[kind]}<StatusBadge tone={cliLoading || cliError || !counts[kind] ? 'neutral' : 'green'}>
          {cliLoading ? '同步中' : cliError ? '未知' : counts[kind]}
        </StatusBadge>
      </button>)}
      {(!review || reviewCount === 0) && !state && !admissions && (!cli || (counts && !cliLoading && !cliError && !pending)) &&
        <RequestStateView state={{ kind: 'empty', title: '暂无待办', description: '当前权限范围内没有待处理事项。' }} />}
    </AccessibleModal>
    {action && visible.includes(action) && projectId && <CliActionHost projectId={projectId} action={action}
      bound={!!session.credential_status?.dtb_dev_key_bound} onClose={() => { setAction(null); reload(n => n + 1); }} />}
  </>;
}
