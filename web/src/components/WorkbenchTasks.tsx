import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { SessionData } from '../lib/authApi';
import { listDistillationItems } from '../lib/distillationApi';
import { listUsers } from '../lib/iamApi';
import type { ProjectItem } from '../lib/projectsApi';
import { hasAnyPermission } from '../lib/rbac';
import { buildWorkbenchPath } from '../lib/routes';
import { canOpen } from '../lib/workbenchNavigation';
import { RequestStateView, type RequestViewState } from './RequestStateView';

interface Props {
  project: ProjectItem | null;
  session: SessionData;
  close: () => void;
}

export function WorkbenchTasks({ project, session, close }: Props) {
  const [attempt, retry] = useState(0);
  const [state, setState] = useState<RequestViewState | null>(null);
  const [rows, setRows] = useState<{ label: string; count: number; path: string }[]>([]);
  const guard = useRef(new RequestGenerationGuard());
  const projectId = project?.project_id;
  const review = project?.status === 'active' && canOpen(session, project, 'distillation');
  // Pending users have no project membership. The directory requires a global grant too.
  const admit = canOpen(session, project, 'governance') && hasAnyPermission(session, ['iam:grant_users'], null);
  useEffect(() => {
    const requests = guard.current;
    const { signal, generation } = requests.next();
    setState({ kind: 'loading', label: '正在读取待办…' });
    async function load() {
      const results = await Promise.all([
        ...(review && projectId ? [listDistillationItems(projectId, { status: 'pending_review', page: 1 }, signal)
          .then(result => ({ label: '待审提案', result, path: buildWorkbenchPath({ projectId, view: 'distillation', subView: 'all' }) }))] : []),
        ...(admit ? [listUsers({ status: 'pending', pageSize: 1 }, signal)
          .then(result => ({ label: '待准入用户', result, path: buildWorkbenchPath({ projectId, view: 'governance' }) + '?tab=rbac' }))] : []),
      ]);
      if (!requests.isCurrent(generation)) return;
      const items = [];
      for (const { result, label, path } of results) {
        const count = result.data?.total;
        if (!result.ok || count == null || !Number.isSafeInteger(count) || count < 0) {
          setState({ kind: result.kind === 'forbidden' ? 'forbidden' : 'error',
            message: result.ok ? '无法确认待办数量。' : result.message, requestId: result.requestId,
            onRetry: () => retry(n => n + 1) });
          return;
        }
        if (count) items.push({ label, path, count });
      }
      setRows(items);
      setState(items.length ? null : { kind: 'empty', title: '暂无待办', description: '当前权限范围内没有待处理事项。' });
    }
    void load();
    return () => requests.abort();
  }, [admit, review, projectId, attempt]);
  return state ? <RequestStateView state={state} /> : rows.map(row =>
    <Link className="workbench-nav justify-between" key={row.path} to={row.path} onClick={close}>
      {row.label}<strong>{row.count}</strong>
    </Link>);
}
