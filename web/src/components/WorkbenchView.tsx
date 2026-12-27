import { useEffect, useRef, useState } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { SessionData } from '../lib/authApi';
import { fetchWarehouseOverview, isWarehouseOnlySubView, type ProjectItem, type WarehouseOverviewData } from '../lib/projectsApi';
import { canAccessView, hasAnyPermission, isPlatformAdmin } from '../lib/rbac';
import { getViewDefinition, type ParsedWorkbenchRoute } from '../lib/routes';
import { canOpen, navigation } from '../lib/workbenchNavigation';
import { AuditPanel } from './AuditPanel';
import { BuildDiffPanel } from './BuildDiffPanel';
import { BuildPanel } from './BuildPanel';
import { ChatPanel } from './ChatPanel';
import { DistillationReviewPanel } from './DistillationReviewPanel';
import { DtbPullPanel } from './DtbPullPanel';
import { EvaluationPanel } from './EvaluationPanel';
import { PersonalSettingsPanel } from './PersonalSettingsPanel';
import { PlatformAdminPanel } from './PlatformAdminPanel';
import { ProjectsPanel } from './ProjectsPanel';
import { RbacManagementPanel } from './RbacManagementPanel';
import { RequestStateView, type RequestViewState } from './RequestStateView';
import { RetrievalPanel } from './RetrievalPanel';
import { SystemEventsPanel } from './SystemEventsPanel';
import { SystemJobsPanel } from './SystemJobsPanel';
import { WorkbenchTabs } from './WorkbenchTabs';
import { TicketPanel } from './TicketPanel';
import { ZoneADocumentsPanel } from './ZoneADocumentsPanel';
import { ZoneBWarehousePanel } from './ZoneBWarehousePanel';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';
import { usePersonalModels } from './usePersonalModels';
import { PageHeader } from './ui/PageHeader';

import type { WorkbenchShell } from './WorkbenchShell';

interface Props extends Partial<Pick<React.ComponentProps<typeof WorkbenchShell>, 'clientBuild' | 'versionState' |
  'readinessState' | 'isRefreshingStatus' | 'onRefreshStatus'>> {
  route: ParsedWorkbenchRoute;
  session: SessionData;
  projects?: ProjectItem[];
  activeProject: ProjectItem | null;
  projectsLoading?: boolean;
  projectsError?: React.ComponentProps<typeof ProjectsPanel>['errorState'];
  onRefreshProjects?: () => Promise<void>;
  onRefreshSession?: () => Promise<void>;
  onLogout?: () => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function WorkbenchView(props: Props) {
  const { route, session, projects = [], activeProject, projectsLoading, onRefreshProjects, onRefreshSession } = props;
  const navigate = useNavigate();
  const { view, subView, projectId } = route;
  const def = getViewDefinition(view);
  const back = () => navigate('/');
  if (route.isUnknownPath) return <RequestStateView state={{ kind: 'error', message: '未找到工作台路径', onBack: back }} />;
  if (projectId && !activeProject && projectsLoading) return <RequestStateView state={{ kind: 'loading', label: `正在读取${def.label}…` }} />;
  if (!canAccessView(session, view, projectId) || (projectId && activeProject?.project_id !== projectId)) {
    return <><h1 className="mb-4 text-2xl font-semibold">{def.label}</h1><RequestStateView state={{ kind: 'forbidden',
      code: 'IAM_PERMISSION_DENIED', message: '当前项目或页面不可访问，请切换项目或联系管理员核对授权。',
      onRetry: onRefreshSession, onBack: back }} /></>;
  }
  if (!activeProject && view !== 'governance' && view !== 'settings') {
    return <RequestStateView state={{ kind: 'empty', title: projects.length ? '请先选择所属项目' : '暂无可用项目',
      description: projects.length ? '从顶栏选择项目后继续。' : '请联系管理员分配项目，授权后重试。', onRetry: onRefreshSession }} />;
  }
  if (activeProject && !['active', 'archived'].includes(activeProject.status) && view !== 'governance' && view !== 'settings') {
    return <RequestStateView state={{ kind: 'not-ready', message: activeProject.status === 'init_failed'
      ? '项目初始化失败，请联系管理员续建。' : '项目正在初始化，请稍后重试。', onRetry: onRefreshProjects }} />;
  }
  if (activeProject?.type === 'knowledge_only' && isWarehouseOnlySubView(view, subView)) {
    const target = navigation(session, activeProject).all.find(item => item.view === view);
    return <section data-testid="knowledge-only-restricted" role="alert">
      <h1 className="text-2xl font-semibold">纯知识项目已禁用数仓子视图</h1>
      {target && <Link className="text-[var(--accent)] underline" to={target.path}>返回{target.label}视图</Link>}
    </section>;
  }
  const width = {
    ask: 'max-w-[788px]', settings: 'max-w-[900px]', knowledge: 'max-w-[1490px]',
    builds: 'max-w-[1680px]', evaluation: 'max-w-[1680px]', tickets: 'max-w-[1680px]', governance: 'max-w-[1680px]',
    distillation: 'max-w-none', retrieval: 'max-w-none',
  }[view];
  const layout = view === 'ask' ? 'flex min-h-full flex-col' : '';
  const allowed = canOpen(session, activeProject, view, subView);
  const returnTarget = navigation(session, activeProject).ask;
  return <div className={`mx-auto w-full space-y-4 ${layout} ${width}`}>
    {activeProject?.status === 'archived' && <div data-testid="project-archived-banner">
      <RequestStateView state={{ kind: 'archived-readonly', onRetry: onRefreshProjects }} />
    </div>}
    {!allowed ? <section className="space-y-4" data-testid="workbench-restricted">
      <PageHeader title={def.label} />
      <RequestStateView state={{ kind: 'forbidden', code: 'WORKBENCH_VIEW_UNAVAILABLE', message: '当前项目状态或授权不允许打开此页面。' }} />
      {returnTarget && <Link className="text-[13px] text-[var(--accent)] underline" to={returnTarget.path}>返回问数空间</Link>}
    </section> : <Panel key={JSON.stringify([session.user.user_id, session.session_id, projectId, activeProject?.type, view === 'governance' ? null : activeProject?.status])} {...props} />}
  </div>;
}

function Panel(props: Props) {
  const { route, activeProject: project, session, onUnauthorized, onLogout, onRefreshSession } = props;
  const { view, projectId, subView } = route;
  const { search } = useLocation();
  const workspace = canAccessView(session, 'settings', projectId);
  const ask = canAccessView(session, 'ask', projectId);
  const hasKey = !!session.credential_status?.litellm_sk_bound;
  const needsModels = workspace && (view === 'settings' || (hasKey && ask && project?.status === 'active' && (view === 'ask' || view === 'evaluation')));
  const models = usePersonalModels(needsModels ? JSON.stringify([session.user.user_id, session.session_id, projectId,
    hasKey, session.credential_status?.litellm_sk_masked, session.credential_status?.litellm_base_url]) : null, onUnauthorized);
  if (view === 'governance') return <Governance {...props} />;
  if (view === 'settings') return <PersonalSettingsPanel {...{ models, session, projectId, activeProject: project, onRefreshSession, onLogout, onUnauthorized }} />;
  if (!project) return null;
  const shared = { project, onUnauthorized };
  const knowledge = canAccessView(session, 'knowledge', projectId);
  switch (view) {
    case 'ask': return <ChatPanel {...{ project, session, models }} />;
    case 'evaluation': return <EvaluationPanel {...shared} {...{ models, ask, workspace, hasKey }} bound={!!session.credential_status?.dtb_dev_key_bound} />;
    case 'tickets': return <TicketPanel {...shared} canEvolve={canAccessView(session, 'distillation', projectId)} canEvaluate={canAccessView(session, 'evaluation', projectId)} />;
    case 'retrieval': return <RetrievalPanel key={`${project.type}:${knowledge}`} {...shared} canReadAssets={knowledge} />;
    case 'distillation': return <DistillationReviewPanel {...shared} currentUserId={session.user.user_id} alignmentSearch={subView === 'alignment' ? search : undefined}
      canReadBuilds={canAccessView(session, 'builds', projectId)} platformAdmin={isPlatformAdmin(session)} subView={subView} canAlign={knowledge} canRetryFeedback={ask} />;
    case 'builds':
      if (subView === 'diff') return <BuildDiffPanel warehouse={project.type === 'warehouse'} canAlign={knowledge && canAccessView(session, 'distillation', projectId)} projectId={project.project_id} onUnauthorized={onUnauthorized} />;
      if (subView === 'dtb-pull') return <DtbPullPanel {...shared} />;
      return <BuildPanel {...shared} canDebug={canAccessView(session, 'retrieval', projectId)}
        canGovernDocuments={knowledge && hasAnyPermission(session, ['iam:grant_users'], projectId)} />;
    case 'knowledge':
      if (subView === 'documents' || !subView) return <ZoneADocumentsPanel {...shared} platformAdmin={isPlatformAdmin(session)} canMigrate={ask && canAccessView(session, 'distillation', projectId)} />;
      if (subView === 'warehouse') return <ZoneBWarehousePanel {...shared} canSample={ask && project.status === 'active'} />;
      return <ZoneCSemanticsPanel {...shared} initialSubView={subView}
        storageDetail={project.status === 'active' && <StorageDetail {...shared} session={session} />} />;
  }
}

const tabs = { projects: '项目空间', rbac: '角色与成员授权', platform: '平台与基础设施', events: '运行事件', jobs: '后台任务与恢复', audit: '审计台账' };
export function governanceTab(session: SessionData, search: string) {
  const admin = isPlatformAdmin(session);
  const requested = new URLSearchParams(search).get('tab');
  const key = admin && requested && Object.hasOwn(tabs, requested) ? requested as keyof typeof tabs : admin ? 'projects' : 'rbac';
  return { key, label: tabs[key], admin };
}

function Governance({ session, projects = [], projectsLoading = false, projectsError = null, onRefreshProjects = async () => {}, onUnauthorized, route }: Props) {
  const { search } = useLocation();
  const { key: tab, admin } = governanceTab(session, search);
  const projectId = route.projectId;
  const navigate = useNavigate();
  return <div className="min-w-0 space-y-4">
    <PageHeader title="权限与运维" />
    <WorkbenchTabs label="权限与运维子模块" testPrefix="tab-gov-" active={tab}
      tabs={admin ? tabs : {rbac: tabs.rbac}} select={key => { if(key !== tab) void navigate(`?tab=${key}`); }}>
    {tab === 'projects' ? <ProjectsPanel projects={projects} isLoading={projectsLoading} errorState={projectsError}
      canManageProjects={admin} onRefresh={onRefreshProjects} onUnauthorized={onUnauthorized} />
      : tab === 'rbac' ? <RbacManagementPanel session={session} projects={projects} initialProjectId={projectId} onUnauthorized={onUnauthorized} />
      : tab === 'platform' ? <PlatformAdminPanel session={session} onUnauthorized={onUnauthorized} />
      : tab === 'events' ? <SystemEventsPanel projectId={projectId} onUnauthorized={onUnauthorized} />
      : tab === 'jobs' ? <SystemJobsPanel projectId={projectId} onUnauthorized={onUnauthorized} />
      : <AuditPanel onUnauthorized={onUnauthorized} />}
    </WorkbenchTabs>
  </div>;
}

function StorageDetail({ project, session, onUnauthorized }: { project: ProjectItem; session: SessionData; onUnauthorized: Props['onUnauthorized'] }) {
  const { project_id: id, type } = project;
  const warehouse = type === 'warehouse';
  const guard = useRef(new RequestGenerationGuard());
  const [overview, setOverview] = useState<WarehouseOverviewData | null>(null);
  const [state, setState] = useState<RequestViewState | null>(null);
  const [attempt, retry] = useState(0);
  useEffect(() => {
    if (!warehouse) return;
    const requests = guard.current;
    const { signal } = requests.next();
    setState({ kind: 'loading' });
    void fetchWarehouseOverview(id, signal).then(res => {
      if (signal.aborted || res.aborted) return;
      if (res.kind === 'unauthorized') return onUnauthorized?.(res);
      if (!res.ok || !res.data) {
        setState({ kind: 'error', message: res.message, requestId: res.requestId, onRetry: () => retry(n => n + 1) });
        return;
      }
      setOverview(res.data);
      setState(null);
    });
    return () => requests.abort();
  }, [id, warehouse, attempt, onUnauthorized]);
  return <section className="space-y-2 border-t border-[var(--line)] py-4 text-sm text-[var(--muted)]"
    data-testid={warehouse ? 'warehouse-binding-detail' : 'knowledge-only-gating-card'}>
    {state && <RequestStateView state={state} />}
    {(!warehouse || overview) && <>
      <p>{id} · 检索后端 PostgreSQL {overview && `· 默认方言 ${overview.default_dialect} · DTB 拉取${overview.dtb_pull_configured ? '已配置' : '未配置'}`}</p>
      <p>检索使用当前生效版本。{canAccessView(session, 'builds', id) && '在「双轨构建」查看当前版本。'}
        {canAccessView(session, 'retrieval', id) && '在「检索调试」查看检索结果。'}</p>
    </>}
  </section>;
}
