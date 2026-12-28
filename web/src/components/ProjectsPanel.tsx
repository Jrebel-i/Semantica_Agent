import { Archive, Plus, RefreshCw, RotateCcw, ShieldCheck } from 'lucide-react';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { SelectField, TextField } from './ui/FormControls';
import { useDraftDismissal } from './useDraftDismissal';
import { RequestGenerationGuard } from '../lib/apiClient';
import { Link } from 'react-router-dom';
import {
  listProjects,
  createProject,
  retryProjectProvisioning,
  updateProject,
  type ProjectItem,
  type ProjectType,
  type SqlDialect,
} from '../lib/projectsApi';
import { buildWorkbenchPath } from '../lib/routes';
import { AccessibleModal } from './AccessibleModal';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { Notice } from './ui/Notice';
import { PageHeader } from './ui/PageHeader';
import { TableContainer } from './ui/TableContainer';
import { StatusBadge } from './ui/StatusBadge';
import { RequestStateView } from './RequestStateView';

interface ProjectsPanelProps {
  projects: ProjectItem[];
  isLoading: boolean;
  errorState: {
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null;
  canManageProjects: boolean;
  onRefresh: () => Promise<void> | void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const PROVISION_ERRORS: Partial<Record<string, string>> = {
  PROJECT_PG_UNAVAILABLE: '当前环境无法开通 PostgreSQL，请联系管理员检查部署配置。',
  PROJECT_PG_CHECK_FAILED: 'PostgreSQL 开通检查失败，请检查存储配置后按原 ID 续建。',
  PROJECT_PROVISION_FAILED: '初始化失败，请检查存储配置后按原 ID 续建。',
};

const STEP_LABEL = {
  done: '已开通',
  pending: '待开通',
  failed: '开通失败',
};

const STATUS_TONE = { active: 'green', init_failed: 'danger', archived: 'neutral', provisioning: 'amber' } as const;

const STATUS_LABEL: Record<ProjectItem['status'], string> = {
  provisioning: '初始化中',
  active: '已就绪',
  init_failed: '初始化失败',
  archived: '已归档（只读）',
};

const TYPE_LABEL: Record<ProjectItem['type'], string> = {
  warehouse: '数仓项目',
  knowledge_only: '纯知识项目',
};

export function ProjectsPanel({
  projects,
  isLoading,
  errorState,
  canManageProjects,
  onRefresh,
  onUnauthorized,
}: ProjectsPanelProps) {
  const [editor, setEditor] = useState<'create' | ProjectItem | null>(null);
  const editing = editor === 'create' ? null : editor;
  const [projectIdInput, setProjectIdInput] = useState('');
  const [nameInput, setNameInput] = useState('');
  const [descriptionInput, setDescriptionInput] = useState('');
  const [typeInput, setTypeInput] = useState<ProjectType>('warehouse');
  const [dialectInput, setDialectInput] = useState<SqlDialect>('Doris');
  const [gitRepoInput, setGitRepoInput] = useState('');
  const [dtbSecretInput, setDtbSecretInput] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
  } | null>(null);
  const [actionBusyId, setActionBusyId] = useState<string | null>(null);
  const [archiveConfirmProject, setArchiveConfirmProject] = useState<ProjectItem | null>(null);
  const [actionBanner, setActionBanner] = useState<{
    kind: 'ok' | 'error';
    text: string;
  } | null>(null);

  const resetForm = () => {
    setProjectIdInput('');
    setNameInput('');
    setDescriptionInput('');
    setTypeInput('warehouse');
    setDialectInput('Doris');
    setGitRepoInput('');
    setDtbSecretInput('');
    setFormError(null);
  };

  const guard = useRef(new RequestGenerationGuard()).current;
  const [denied,setDenied] = useState('');
  const [statusOverrides, setStatusOverrides] = useState<Record<string, ProjectItem['status']>>({});
  const [editLocked, setEditLocked] = useState(false);
  const needsRefreshOnClose = useRef(false);
  useEffect(() => { setStatusOverrides({}); }, [projects]);
  useEffect(() => () => guard.abort(), [guard,canManageProjects]);
  const statusOf = (p: ProjectItem) => statusOverrides[p.project_id] ?? p.status;
  const editable = !editing || (!editLocked && projects.some(p => p.project_id === editing.project_id && statusOf(p) === 'active'));
  const dirty = editing ? editing.name !== nameInput || editing.description !== descriptionInput
    : !!(nameInput || projectIdInput || descriptionInput || gitRepoInput || dtbSecretInput || typeInput !== 'warehouse' || dialectInput !== 'Doris');
  function closeEditor() {
    setEditor(null);
    setEditLocked(false);
    resetForm();
    if (needsRefreshOnClose.current) {
      needsRefreshOnClose.current = false;
      setStatusOverrides({});
      void onRefresh();
    }
  }
  const exit = useDraftDismissal(canManageProjects && !denied && !!editor && dirty, submitting, closeEditor);
  function lostAccess(res: {httpStatus:number;requestId:string|null}) {
    if (![401,403].includes(res.httpStatus)) return false;
    closeEditor();
    setDenied(`项目管理权限已失效。request_id: ${res.requestId ?? '未知'}`);
    if (res.httpStatus === 401) onUnauthorized?.({code:'AUTH_TOKEN_EXPIRED',message:'请重新登录',requestId:res.requestId});
    return true;
  }

  const handleCreateSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canManageProjects || submitting || actionBusyId) return;
    const {signal} = guard.next();
    setSubmitting(true);
    setFormError(null);

    const payload =
      typeInput === 'knowledge_only'
        ? {
            id: projectIdInput,
            name: nameInput,
            description: descriptionInput,
            type: 'knowledge_only' as const,
            git_repo_url: gitRepoInput,
            dtb_pull_configured: false,
          }
        : {
            id: projectIdInput,
            name: nameInput,
            description: descriptionInput,
            type: 'warehouse' as const,
            default_dialect: dialectInput,
            git_repo_url: gitRepoInput,
            dtb_pull_configured: false,
            ...(dtbSecretInput.trim() ? { dtb_pull_secret: dtbSecretInput } : {}),
          };

    const res = await createProject({ ...payload, storage_backend: 'postgresql' });
    if (signal.aborted || lostAccess(res)) return;
    // Always refresh list so partially failed (`init_failed`) projects appear for resume.
    await onRefresh();
    if (signal.aborted) return;
    setSubmitting(false);
    if (res.ok && res.data?.project_id===projectIdInput) {
      setActionBanner({
        kind: 'ok',
        text: `项目 ${res.data.project_id} 创建完成，PostgreSQL · ${STATUS_LABEL[res.data.status]}`,
      });
      closeEditor();
      return;
    }

    setFormError({
      code: res.code,
      message: PROVISION_ERRORS[res.code] ?? '创建未确认，请核对项目标识与配置。',
      requestId: res.requestId,
    });
  };

  const handleRetryProvisioning = async (projectId: string) => {
    if (!canManageProjects || actionBusyId) return;
    const {signal} = guard.next();
    setActionBusyId(projectId);
    setActionBanner(null);
    const latest = await listProjects(signal);
    if (signal.aborted || lostAccess(latest)) return;
    const project = latest.data?.items.find(p => p.project_id === projectId);
    if (!latest.ok || !project || !['init_failed','provisioning'].includes(project.status)) {
      setActionBusyId(null);
      setActionBanner({kind:'error', text:`无法确认仍需续建，未重复提交。请刷新项目。request_id: ${latest.requestId ?? '未知'}`});
      return;
    }
    const res = await retryProjectProvisioning(projectId);
    if (signal.aborted || lostAccess(res)) return;
    await onRefresh();
    setActionBusyId(null);
    if (res.ok && res.data?.project_id === projectId) {
      setActionBanner({
        kind: 'ok',
        text: `项目 ${res.data.project_id} 续建完成，PostgreSQL · ${STATUS_LABEL[res.data.status]}`,
      });
    } else {
      setActionBanner({
        kind: 'error',
        text: `${res.code}: ${PROVISION_ERRORS[res.code] ?? '续建未确认，请刷新项目。'}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
    }
  };

  const handleTransitionStatus = async (projectId: string, nextStatus: 'archived' | 'active') => {
    if (!canManageProjects || actionBusyId) return;
    const {signal} = guard.next();
    setActionBusyId(projectId);
    setActionBanner(null);
    const res = await updateProject(projectId, { status: nextStatus });
    if (signal.aborted || lostAccess(res)) return;
    await onRefresh();
    setActionBusyId(null);
    if (res.ok && res.data?.project_id === projectId && res.data.status === nextStatus) {
      setActionBanner({
        kind: 'ok',
        text:
          nextStatus === 'archived'
            ? `项目 ${res.data.project_id} 已归档，新写入已暂停`
            : `项目 ${res.data.project_id} 已重查权限与隔离所有权并恢复就绪`,
      });
    } else {
      setActionBanner({
        kind: 'error',
        text: `${res.code}: ${PROVISION_ERRORS[res.code] ?? '状态变更未确认，请刷新项目。'}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
    }
  };

  async function saveDetails(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editing || !editable || !canManageProjects || submitting || actionBusyId || !dirty || !nameInput.trim()) return;
    const id = editing.project_id;
    const { signal } = guard.next();
    setSubmitting(true);
    setFormError(null);
    setActionBanner(null);
    const latest = await listProjects(signal);
    if (signal.aborted || lostAccess(latest)) return;
    const current = latest.ok ? latest.data?.items?.find(project => project.project_id === id) : undefined;
    if (current?.status !== 'active') {
      needsRefreshOnClose.current = true;
      setEditLocked(true);
      if (current?.status) setStatusOverrides(prev => ({ ...prev, [id]: current.status }));
      setSubmitting(false);
      setFormError({
        code: latest.ok ? 'PROJECT_NOT_ACTIVE' : latest.code,
        message: current?.status === 'archived' ? '项目已归档，当前只读，未提交修改。' : '无法确认项目仍处于就绪状态，未提交修改。',
        requestId: latest.requestId,
      });
      return;
    }

    const patch = {
      ...(nameInput !== editing.name && { name: nameInput }),
      ...(descriptionInput !== editing.description && { description: descriptionInput }),
    };
    const matchesPatch = (project?: ProjectItem | null) => project?.project_id === id && project.status === 'active'
      && (patch.name === undefined || project.name === patch.name.trim())
      && (patch.description === undefined || project.description === patch.description.trim());
    const result = await updateProject(id, patch);
    if (signal.aborted || lostAccess(result)) return;
    let confirmed = result.ok && matchesPatch(result.data);
    let archived = result.data?.project_id === id && result.data.status === 'archived';
    const uncertain = !result.httpStatus || result.httpStatus >= 500 ||
      (result.httpStatus >= 200 && result.httpStatus < 300 && !result.data?.status);
    if (!confirmed && !archived && uncertain) {
      // A lost response may follow a committed write. Verify only the submitted fields, without replaying the PATCH.
      const check = await listProjects(signal);
      if (signal.aborted || lostAccess(check)) return;
      const saved = check.ok ? check.data?.items?.find(project => project.project_id === id) : undefined;
      confirmed = matchesPatch(saved);
      archived = saved?.status === 'archived';
    }
    if (!confirmed) {
      if (archived || uncertain) {
        needsRefreshOnClose.current = true;
        setEditLocked(true);
      }
      if (archived) setStatusOverrides(prev => ({ ...prev, [id]: 'archived' }));
      setSubmitting(false);
      setFormError({
        code: archived ? 'PROJECT_ARCHIVED' : result.ok ? 'UPDATE_UNCONFIRMED' : result.code,
        message: archived ? '项目已归档，当前只读，无法确认资料更新。' : '未能确认修改，请核对项目资料。',
        requestId: result.requestId,
      });
      return;
    }
    await onRefresh();
    if (signal.aborted) return;
    setSubmitting(false);
    setActionBanner({ kind: 'ok', text: uncertain ? `已确认项目 ${id} 的资料与提交一致` : `项目 ${id} 的资料已更新` });
    closeEditor();
  }

  if (denied) return <Notice tone="danger">{denied}</Notice>;
  const busy = !!actionBusyId || submitting;
  return (
    <section data-testid="projects-panel" className="min-w-0 space-y-4 [overflow-wrap:anywhere]">
      <PageHeader as="h2" compact title="项目空间"
        badge={!errorState && !isLoading && <StatusBadge tone="neutral">{projects.length} 个项目</StatusBadge>}
        subtitle="进入已就绪的项目，或查看 PostgreSQL 隔离存储的初始化进度。"
        actions={<>
          <Button onClick={() => void onRefresh()} loading={isLoading} leadingIcon={<RefreshCw size={16} />}>刷新列表</Button>
          {canManageProjects && <Button variant="primary" disabled={busy} data-testid="btn-open-create-project"
            leadingIcon={<Plus size={16} />} onClick={() => setEditor('create')}>
            新建隔离项目
          </Button>}
        </>} />
      {actionBanner && <Notice data-testid="projects-action-banner" tone={actionBanner.kind === 'error' ? 'danger' : 'success'}>
        {actionBanner.text}
      </Notice>}
      {isLoading && !projects.length ? (
        <RequestStateView state={{ kind: 'loading', label: '正在加载项目空间…' }} />
      ) : errorState ? (
        <RequestStateView state={errorState.isForbidden
          ? { ...errorState, kind: 'forbidden' }
          : { ...errorState, kind: 'error', onRetry: () => void onRefresh() }} />
      ) : !projects.length ? (
        <EmptyState title="尚未创建隔离项目" description={canManageProjects
          ? '点击右上角「新建隔离项目」创建数仓项目或纯知识项目。' : '请联系管理员确认项目授权。'} />
      ) : (
        <TableContainer data-testid="projects-list" aria-label="项目空间列表" stickyHeader className="max-h-[68dvh]">
          <table aria-label="项目空间" className="min-w-[820px]">
            <thead><tr>
              <th scope="col">项目名称 / ID</th><th scope="col">项目类型</th><th scope="col">状态</th>
              <th scope="col">初始化进度</th><th scope="col" className="text-right">操作</th>
            </tr></thead>
            <tbody>{projects.map(project => {
              const { project_id: id, type } = project;
              const status = statusOf(project);
              const step = project.provision_state.postgresql;
              const pending = actionBusyId === id;
              return <tr key={id} data-testid={`project-card-${id}`}>
                <th scope="row" className="min-w-44 max-w-sm font-normal">
                  <div className="text-[14px] font-semibold">{project.name}</div>
                  <code className="text-[12px] text-[var(--sub)]">{id}</code>
                  {project.description && <p className="mt-1 text-[var(--muted)]">{project.description}</p>}
                </th>
                <td className="whitespace-nowrap">{TYPE_LABEL[type]}
                  {type === 'warehouse' && <div className="text-[12px] text-[var(--muted)]">
                    {project.default_dialect ?? '方言未知'} · DTB {project.dtb_pull_configured ? '已配置' : '未配置'}
                  </div>}
                </td>
                <td><StatusBadge dot data-testid={`project-status-${id}`} tone={STATUS_TONE[status]}>{STATUS_LABEL[status]}</StatusBadge></td>
                <td className="min-w-40">
                  PostgreSQL · {step ? STEP_LABEL[step] : '开通状态未知'}
                  {status === 'init_failed' && <p className="mt-1 text-[12px] text-[var(--danger)]">请检查存储配置后按原 ID 续建</p>}
                </td>
                <td><div className="flex items-center justify-end gap-2">
                  {status === 'active' && <Link className="wb-btn wb-btn-border" to={buildWorkbenchPath({
                    projectId: id, view: 'knowledge', subView: 'semantics',
                  })}>进入工作台</Link>}
                  {canManageProjects && status === 'active' && <>
                    <Button size="sm" variant="ghost" disabled={busy} onClick={() => {
                      setEditLocked(false);
                      setNameInput(project.name);
                      setDescriptionInput(project.description);
                      setEditor(project);
                    }}>编辑</Button>
                    <div className="border-l border-[var(--line)] pl-2">
                      <Button variant="danger" size="sm" data-testid={`btn-archive-project-${id}`}
                        disabled={busy} loading={pending} leadingIcon={<Archive size={16} />}
                        onClick={() => setArchiveConfirmProject(project)}>归档</Button>
                    </div>
                  </>}
                  {canManageProjects && (status === 'init_failed' || status === 'provisioning') && (
                    <Button variant="primary" size="sm" data-testid={`btn-retry-provision-${id}`} disabled={busy}
                      loading={pending} leadingIcon={<RotateCcw size={16} />} onClick={() => void handleRetryProvisioning(id)}>按原 ID 续建</Button>
                  )}
                  {canManageProjects && status === 'archived' && (
                    <Button size="sm" data-testid={`btn-restore-project-${id}`} disabled={busy} loading={pending}
                      leadingIcon={<ShieldCheck size={16} />} onClick={() => void handleTransitionStatus(id, 'active')}>恢复项目</Button>
                  )}
                </div></td>
              </tr>;
            })}</tbody>
          </table>
        </TableContainer>
      )}
      <AccessibleModal open={canManageProjects && !!editor} maxWidthClass="max-w-2xl"
        title={editing ? '编辑项目资料' : '新建隔离项目'} onClose={exit.dismiss}
        description={editing ? `项目 ${editing.project_id} · 仅修改名称和描述。` : '使用 PostgreSQL 初始化项目隔离。项目标识不支持自动替换非法字符。'}
        footer={<>
          <Button disabled={submitting} onClick={exit.dismiss}>取消</Button>
          <Button type="submit" form="project-details" variant="primary" loading={submitting}
            disabled={!editable || (!!editing && (!dirty || !nameInput.trim()))}
            data-testid={editing ? 'btn-submit-edit-project' : 'btn-submit-create-project'}>
            {editing ? '保存修改' : submitting ? '初始化中…' : '创建并初始化隔离存储'}
          </Button>
        </>}>
        <form id="project-details" onSubmit={editing ? saveDetails : handleCreateSubmit}>
          <fieldset disabled={submitting} className="min-w-0 space-y-4">
            {!editable && !formError && <Notice tone="warning">项目已不在就绪列表中，请关闭后刷新。</Notice>}
            {formError && <Notice tone="danger" data-testid={editing ? 'edit-project-error' : 'create-project-error'}
              title={`${formError.code}: ${formError.message}`}>
              {formError.requestId && <code>request_id: {formError.requestId}</code>}
            </Notice>}
            <div className={editing ? '' : 'grid gap-3 sm:grid-cols-2'}>
              {!editing && <TextField id="create-project-id" label="项目标识 (project_id)" size="large" mono
                required value={projectIdInput} onValue={setProjectIdInput} placeholder="例如 air_dw" hint="仅小写字母、数字和下划线" />}
              <TextField id="create-project-name" label="项目名称" size="large" required value={nameInput}
                onValue={setNameInput} placeholder="例如 航线数仓空间" />
            </div>
            <TextField id="create-project-desc" label="描述（可选）" size="large" value={descriptionInput}
              onValue={setDescriptionInput} placeholder="项目业务边界说明" />
            {!editing && <>
              <fieldset>
                <legend className="mb-2 text-[13px] font-medium">项目类型</legend>
                <div className="grid gap-2 sm:grid-cols-2">
                  {(['warehouse', 'knowledge_only'] as const).map(type => <Button key={type}
                    aria-pressed={typeInput === type} variant={typeInput === type ? 'primary' : 'secondary'}
                    data-testid={type === 'warehouse' ? 'btn-type-warehouse' : 'btn-type-knowledge'}
                    onClick={() => setTypeInput(type)}>{TYPE_LABEL[type]} ({type})</Button>)}
                </div>
              </fieldset>
              {typeInput === 'warehouse' && <div className="grid gap-3 rounded-xl bg-[var(--rail)] p-3 sm:grid-cols-[1fr_2fr]">
                <SelectField id="create-project-dialect" label="默认 SQL 方言" size="large" value={dialectInput}
                  onChange={e => setDialectInput(e.target.value as SqlDialect)}>
                  <option value="Doris">Doris</option><option value="Presto">Presto</option>
                </SelectField>
                <TextField id="create-project-dtb-secret" label="DTB 拉取凭据（可选，仅加密登记不回显）" size="large"
                  type="password" autoComplete="off" value={dtbSecretInput} onValue={setDtbSecretInput} placeholder="留空或填写项目拉取凭据" />
              </div>}
              <TextField id="create-project-git" label="Git 仓库地址（可选）" size="large" mono value={gitRepoInput}
                onValue={setGitRepoInput} placeholder="https://git.example.invalid/org/semantica-project.git" />
            </>}
          </fieldset>
        </form>
      </AccessibleModal>
      {exit.confirmation}
      <AccessibleModal
        open={canManageProjects && !!archiveConfirmProject}
        tone="danger"
        testId="archive-project-confirm-modal"
        title="确认归档项目"
        description={archiveConfirmProject
          ? `项目 ${archiveConfirmProject.name} (${archiveConfirmProject.project_id}) 归档后将转为只读，暂停所有新写入与构建操作。`
          : undefined}
        onClose={() => { if (!actionBusyId) setArchiveConfirmProject(null); }}
        footer={<>
          <Button data-initial-focus data-testid="btn-cancel-archive-project" disabled={!!actionBusyId}
            onClick={() => setArchiveConfirmProject(null)}>取消</Button>
          <Button variant="danger" data-testid="btn-confirm-archive-project" disabled={!!actionBusyId}
            onClick={() => {
              const target = archiveConfirmProject;
              setArchiveConfirmProject(null);
              if (target) void handleTransitionStatus(target.project_id, 'archived');
            }}>确认归档</Button>
        </>}
      >
        <Notice tone="warning">归档后可再通过「恢复项目」重新核查权限与存储隔离所有权。</Notice>
      </AccessibleModal>
    </section>
  );
}
