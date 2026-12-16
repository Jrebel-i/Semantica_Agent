import { AuditPanel } from './AuditPanel';
import {EvaluationPanel} from './EvaluationPanel';
import {TicketPanel} from './TicketPanel';
import {
  CheckCircle2,
  Database,
  FileDown,
  Play,
  RefreshCw,
  ShieldAlert,
} from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { RequestGenerationGuard } from '../lib/apiClient';
import {
  fetchWarehouseOverview,
  isWarehouseOnlySubView,
  type ProjectItem,
  type WarehouseOverviewData,
} from '../lib/projectsApi';
import { canAccessView, hasAnyPermission, isPlatformAdmin } from '../lib/rbac';
import {
  buildWorkbenchPath,
  getViewDefinition,
  type ParsedWorkbenchRoute,
} from '../lib/routes';
import {
  compareBuildIdentity,
  type ReadinessData,
  type SystemResult,
  type VersionData,
  type WebBuildMeta,
} from '../lib/systemApi';
import type { SessionData } from '../lib/authApi';
import { ChatPanel } from './ChatPanel';
import { usePersonalModels } from './usePersonalModels';
import { DistillationReviewPanel } from './DistillationReviewPanel';
import { BuildDiffPanel } from './BuildDiffPanel';
import { BuildPanel } from './BuildPanel';
import { DtbPullPanel } from './DtbPullPanel';
import { PersonalSettingsPanel } from './PersonalSettingsPanel';
import { PlatformAdminPanel } from './PlatformAdminPanel';
import { ProjectsPanel } from './ProjectsPanel';
import { RbacManagementPanel } from './RbacManagementPanel';
import { RetrievalPanel } from './RetrievalPanel';
import { RequestStateView } from './RequestStateView';
import { SystemEventsPanel } from './SystemEventsPanel';
import { SystemJobsPanel } from './SystemJobsPanel';
import { ZoneADocumentsPanel } from './ZoneADocumentsPanel';
import { ZoneBWarehousePanel } from './ZoneBWarehousePanel';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

interface WorkbenchViewProps {
  route: ParsedWorkbenchRoute;
  session: SessionData | null;
  projects?: ProjectItem[];
  activeProject?: ProjectItem | null;
  projectsLoading?: boolean;
  projectsError?: {
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null;
  onRefreshProjects?: () => Promise<void> | void;
  onRefreshSession?: () => Promise<void> | void;
  clientBuild: WebBuildMeta | null;
  versionState: SystemResult<VersionData> | null;
  readinessState: SystemResult<ReadinessData> | null;
  isRefreshingStatus: boolean;
  onRefreshStatus: () => void;
  onLogout?: () => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

function releaseHint(session: SessionData | null, projectId: string) {
  const options = [];
  if (canAccessView(session, 'builds', projectId)) options.push('在「双轨构建」查看当前版本');
  if (canAccessView(session, 'retrieval', projectId)) options.push('在「检索调试」选择「跟随发布」');
  const summary = '实际检索后端以生效发布为准。';
  return options.length ? summary + '请' + options.join('，或') + '。' : summary;
}

function StorageSummary({ project }: { project: ProjectItem | WarehouseOverviewData }) {
  if (project.storage_backend === 'postgresql') return <>PostgreSQL</>;
  return (
    <>
      Neo4j <span className="break-all font-mono">{project.neo4j_db || '未提供'}</span> ·{' '}
      Milvus <span className="break-all font-mono">{project.milvus_collection || '未提供'}</span>
    </>
  );
}

export function WorkbenchView({
  route,
  session,
  projects = [],
  activeProject = null,
  projectsLoading = false,
  projectsError = null,
  onRefreshProjects = () => {},
  onRefreshSession,
  clientBuild,
  versionState,
  readinessState,
  isRefreshingStatus,
  onRefreshStatus,
  onLogout,
  onUnauthorized,
}: WorkbenchViewProps) {
  const canManageProjects = isPlatformAdmin(session);
  const [govTab, setGovTab] = useState<'projects' | 'rbac' | 'platform' | 'events' | 'jobs' | 'audit'>(() =>
    isPlatformAdmin(session) ? 'projects' : 'rbac',
  );
  const [warehouseOverview, setWarehouseOverview] = useState<WarehouseOverviewData | null>(null);
  const [warehouseLoading, setWarehouseLoading] = useState(false);
  const [warehouseError, setWarehouseError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
  } | null>(null);
  const warehouseGuardRef = useRef(new RequestGenerationGuard());

  const activeProjectId = activeProject?.project_id ?? null;
  const activeProjectType = activeProject?.type ?? null;
  const activeProjectStatus = activeProject?.status ?? null;
  const hasViewAccess = !session || canAccessView(session, route.view, route.projectId);

  const draftScope = JSON.stringify([session?.user.user_id, session?.session_id, route.projectId]);
  const hasKey = !!session?.credential_status?.litellm_sk_bound;
  const canLoadModels = hasViewAccess && !route.isUnknownPath &&
    (route.view === 'settings' || (route.view === 'ask' && hasKey) ||
      (route.view === 'evaluation' && hasKey && activeProjectStatus==='active' &&
        hasAnyPermission(session,['ask:chat'],route.projectId))) &&
    canAccessView(session, 'settings', route.projectId);
  const modelScope = canLoadModels ? JSON.stringify([
    draftScope, hasKey, session?.credential_status?.litellm_sk_masked, session?.credential_status?.litellm_base_url,
  ]) : null;
  const models = usePersonalModels(modelScope, onUnauthorized);
  useEffect(() => {
    if (!canManageProjects && govTab !== 'rbac') {
      setGovTab('rbac');
    }
  }, [canManageProjects, govTab]);

  const skipOverview = route.view === 'evaluation' || route.view === 'tickets' || route.view === 'retrieval' || (route.view === 'builds' && route.subView !== 'dtb-pull');
  useEffect(() => {
    // Always clear previous project's warehouse binding detail immediately upon switching.
    setWarehouseOverview(null);
    setWarehouseError(null);

    if (
      !hasViewAccess ||
      skipOverview ||
      !activeProjectId ||
      activeProjectType !== 'warehouse' ||
      activeProjectStatus !== 'active'
    ) {
      setWarehouseLoading(false);
      return;
    }

    const { generation, signal } = warehouseGuardRef.current.next();
    setWarehouseLoading(true);
    void fetchWarehouseOverview(activeProjectId, signal).then((res) => {
      if (!warehouseGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      setWarehouseLoading(false);
      if (res.kind === 'unauthorized') {
        onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
        return;
      }
      if (res.ok && res.data) {
        setWarehouseOverview(res.data);
      } else {
        setWarehouseError({
          code: res.code,
          message: res.message,
          requestId: res.requestId,
        });
      }
    });
  }, [activeProjectId, activeProjectStatus, activeProjectType, hasViewAccess, skipOverview, onUnauthorized]);

  const isKnowledgeOnly = activeProjectType === 'knowledge_only';
  const isDirectWarehouseSubViewBlocked =
    isKnowledgeOnly && isWarehouseOnlySubView(route.view, route.subView);
  const viewDef = getViewDefinition(route.view);
  const apiVersion = versionState?.data ?? null;
  const readiness = readinessState?.data ?? null;
  const isReady = Boolean(readinessState?.ok && readiness?.ready);
  const buildComparison = compareBuildIdentity(clientBuild, apiVersion);

  if (route.isUnknownPath) {
    return (
      <div className="mx-auto max-w-2xl rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-6">
        <div className="flex items-start gap-3">
          <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />
          <div className="min-w-0">
            <h1 className="text-[22px] font-semibold lg:text-[26px]">未找到工作台路径</h1>
            <p className="mt-2 text-[14px] leading-relaxed text-[var(--muted)]">
              当前访问的深链不存在或项目标识无效，可返回工作台首页继续操作。
            </p>
            <div className="mt-4">
              <Link
                to="/"
                className="inline-flex items-center rounded-[9px] bg-[var(--primary)] px-4 py-2 text-[14px] font-medium text-white hover:bg-[var(--primary-hover)]"
              >
                回到工作台首页
              </Link>
            </div>
          </div>
        </div>
      </div>
    );
  }

  const containerClass = route.view === 'settings' ? 'mx-auto max-w-[836px]' : 'mx-auto max-w-5xl';

  return (
    <div className={`${containerClass} space-y-5`}>
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--line)] pb-4">
        <div className="min-w-0">
          <h1 className="text-[22px] font-semibold tracking-tight lg:text-[26px]">
            {viewDef.label}
          </h1>
          <p className="mt-1 text-[14px] text-[var(--muted)]">{viewDef.description}</p>
        </div>

        <button
          type="button"
          onClick={onRefreshStatus}
          disabled={isRefreshingStatus}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${isRefreshingStatus ? 'animate-spin' : ''}`} />
          <span>刷新环境状态</span>
        </button>
      </div>

      {activeProjectStatus === 'archived' && (
        <div
          data-testid="project-archived-banner"
          role="status"
          className="rounded-xl border border-amber-500/35 bg-amber-500/10 px-4 py-3 text-[13px] text-amber-900 dark:text-amber-200"
        >
          项目 <span className="font-mono font-semibold">{activeProject?.project_id}</span>{' '}
          已归档，处于只读状态（新会话、取数与写入已暂停，恢复前需管理员重查授权）。
        </div>
      )}

      {hasViewAccess && viewDef.subViews && (
        <div className="flex flex-wrap gap-2" role="navigation" aria-label={`${viewDef.label}子视图`}>
          {viewDef.subViews.map((sub) => {
            const subRestricted = isKnowledgeOnly && isWarehouseOnlySubView(viewDef.id, sub.id);
            const active = route.subView === sub.id;
            if (subRestricted) {
              return (
                <span
                  key={sub.id}
                  aria-disabled="true"
                  data-testid={`subview-disabled-${sub.id}`}
                  className="cursor-not-allowed rounded-lg border border-dashed border-[var(--line)] bg-[var(--rail)] px-3 py-1.5 text-[13px] text-[var(--muted)]/60 line-through"
                >
                  {sub.label}（纯知识项目不可用）
                </span>
              );
            }
            return (
              <Link
                key={sub.id}
                to={buildWorkbenchPath({
                  projectId: route.projectId,
                  view: viewDef.id,
                  subView: sub.id,
                })}
                aria-current={active ? 'page' : undefined}
                className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                  active
                    ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                    : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)] hover:text-[var(--ink)]'
                }`}
              >
                {sub.label}
              </Link>
            );
          })}
        </div>
      )}

      {!hasViewAccess ? (
        <RequestStateView
          state={{
            kind: 'forbidden',
            code: 'IAM_PERMISSION_DENIED',
            message: `当前身份或项目成员角色无权访问「${viewDef.label}」${route.projectId ? `（项目：${route.projectId}）` : ''}。`,
          }}
        />
      ) : isDirectWarehouseSubViewBlocked ? (
        <section
          data-testid="knowledge-only-restricted"
          role="alert"
          className="rounded-2xl border border-amber-500/40 bg-amber-500/10 p-6"
        >
          <div className="flex items-start gap-3">
            <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />
            <div className="space-y-2">
              <h2 className="text-[16px] font-semibold">纯知识项目已禁用数仓子视图</h2>
              <p className="text-[13px] leading-relaxed text-[var(--muted)]">
                项目 <span className="font-mono font-semibold">{activeProject?.project_id}</span>{' '}
                类型为「纯知识项目（knowledge_only）」，未绑定 DTB、物理表与数仓方言；映射、表关联、物理导出与取数入口均不可用。
              </p>
              <Link
                to={buildWorkbenchPath({
                  projectId: route.projectId,
                  view: 'knowledge',
                  subView: 'semantics',
                })}
                className="inline-flex items-center rounded-[9px] bg-[var(--primary)] px-3.5 py-2 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
              >
                返回语义资产视图
              </Link>
            </div>
          </div>
        </section>
      ) : route.view === 'evaluation' ? (
        activeProject && session && activeProject.project_id === route.projectId ? (
          <EvaluationPanel project={activeProject} key={draftScope} onUnauthorized={onUnauthorized} models={models}
            ask={hasAnyPermission(session,['ask:chat'],activeProject.project_id)} workspace={canAccessView(session,'settings',activeProject.project_id)} hasKey={hasKey}
            bound={!!session?.credential_status?.dtb_dev_key_bound}/>
        ) : <p>请选择项目查看评测题库。</p>
      ) : route.view === 'tickets' ? (
        activeProject && session && activeProject.project_id === route.projectId ? (
          <TicketPanel project={activeProject} key={draftScope} onUnauthorized={onUnauthorized}
            canEvolve={hasAnyPermission(session, ['distill:manage'], activeProject.project_id)} />
        ) : <p>请选择项目查看历史工单。</p>
      ) : route.view === 'retrieval' ? (
        activeProject && session && activeProject.project_id === route.projectId ? (
          <RetrievalPanel key={draftScope} project={activeProject} onUnauthorized={onUnauthorized} />
        ) : (
          <RequestStateView state={{ kind: 'empty', title: '请先选择所属项目', description: '选择项目后即可检索已发布的知识。' }} />
        )
      ) : route.view === 'governance' ? (
        <div className="space-y-4">
          <div
            role="tablist"
            aria-label="权限与运维子模块"
            className="flex flex-wrap gap-2 border-b border-[var(--line)] pb-3"
          >
            {canManageProjects && (
              <button
                type="button"
                role="tab"
                data-testid="tab-gov-projects"
                aria-selected={govTab === 'projects'}
                onClick={() => setGovTab('projects')}
                className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                  govTab === 'projects'
                    ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                    : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)]'
                }`}
              >
                项目空间
              </button>
            )}
            <button
              type="button"
              role="tab"
              data-testid="tab-gov-rbac"
              aria-selected={govTab === 'rbac'}
              onClick={() => setGovTab('rbac')}
              className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                govTab === 'rbac'
                  ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                  : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)]'
              }`}
            >
              角色与成员授权
            </button>
            {canManageProjects && (
              <>
                <button
                  type="button"
                  role="tab"
                  data-testid="tab-gov-platform"
                  aria-selected={govTab === 'platform'}
                  onClick={() => setGovTab('platform')}
                  className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                    govTab === 'platform'
                      ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                      : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)]'
                  }`}
                >
                  平台与基础设施
                </button>
                <button
                  type="button"
                  role="tab"
                  data-testid="tab-gov-events"
                  aria-selected={govTab === 'events'}
                  onClick={() => setGovTab('events')}
                  className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                    govTab === 'events'
                      ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                      : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)]'
                  }`}
                >
                  运行事件
                </button>
                <button
                  type="button"
                  role="tab"
                  data-testid="tab-gov-jobs"
                  aria-selected={govTab === 'jobs'}
                  onClick={() => setGovTab('jobs')}
                  className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                    govTab === 'jobs'
                      ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                      : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)]'
                  }`}
                >
                  后台任务与恢复
                </button>
                <button
                  type="button"
                  role="tab"
                  data-testid="tab-gov-audit"
                  aria-selected={govTab === 'audit'}
                  onClick={() => setGovTab('audit')}
                  className={`rounded-lg border px-3 py-1.5 text-[13px] transition-colors ${
                    govTab === 'audit'
                      ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                      : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)] hover:bg-[var(--hover)]'
                  }`}
                >
                  审计台账
                </button>
              </>
            )}
          </div>

          {govTab === 'projects' && canManageProjects ? (
            <ProjectsPanel
              projects={projects}
              isLoading={projectsLoading}
              errorState={projectsError}
              canManageProjects={canManageProjects}
              onRefresh={onRefreshProjects}
              onUnauthorized={onUnauthorized}
            />
          ) : govTab === 'rbac' ? (
            <RbacManagementPanel
              session={session}
              projects={projects}
              initialProjectId={route.projectId}
              onUnauthorized={onUnauthorized}
            />
          ) : govTab === 'audit' && canManageProjects ? (
            <AuditPanel key={draftScope} onUnauthorized={onUnauthorized} />
          ) : govTab === 'platform' && canManageProjects ? (
            <PlatformAdminPanel onUnauthorized={onUnauthorized} />
          ) : govTab === 'events' && canManageProjects ? (
            <SystemEventsPanel projectId={route.projectId} onUnauthorized={onUnauthorized} />
          ) : (
            <SystemJobsPanel projectId={route.projectId} onUnauthorized={onUnauthorized} />
          )}
        </div>
      ) : route.view === 'settings' ? (
        <PersonalSettingsPanel
          models={models}
          session={session}
          projectId={route.projectId}
          activeProject={activeProject}
          onRefreshSession={onRefreshSession}
          onLogout={onLogout}
          onUnauthorized={onUnauthorized}
        />
      ) : route.view === 'builds' && route.subView === 'diff' ? (
        activeProject?.type === 'warehouse' && session && activeProject.project_id === route.projectId ? (
          <BuildDiffPanel key={draftScope} projectId={activeProject.project_id} onUnauthorized={onUnauthorized} />
        ) : (
          <RequestStateView state={{ kind: 'empty', title: '请选择数仓项目', description: '选择项目后即可查看快照差异。' }} />
        )
      ) : route.view === 'builds' && (route.subView === 'pipeline' || !route.subView) ? (
        activeProject && session && activeProject.project_id === route.projectId ? (
          <BuildPanel
            canGovernDocuments={(['builds:manage', 'knowledge:assets', 'iam:grant_users'] as const)
              .every(code => hasAnyPermission(session, [code], activeProject.project_id))}
            key={draftScope}
            project={activeProject}
            onUnauthorized={onUnauthorized}
          />
        ) : (
          <RequestStateView state={{ kind: 'empty', title: '请先选择所属项目', description: '选择项目后即可查看构建记录。' }} />
        )
      ) : route.view === 'knowledge' && (route.subView === 'documents' || route.subView === null) ? (
        activeProject ? (
          <ZoneADocumentsPanel key={draftScope}
            canMigrate={(['ask:chat','knowledge:assets','distill:manage'] as const)
              .every(code => hasAnyPermission(session,[code],activeProject.project_id))}
            project={activeProject} onUnauthorized={onUnauthorized} />
        ) : (
          <RequestStateView
            state={{
              kind: 'empty',
              title: '请先选择所属项目',
              description: '从顶部项目上下文下拉框选择一个数仓或纯知识项目后，即可浏览或导入 A 区业务文档。',
            }}
          />
        )
      ) : (
        <div className="space-y-4">
          {route.view === 'knowledge' &&
            route.subView === 'warehouse' &&
            session && activeProject && activeProject.project_id === route.projectId && (
              <ZoneBWarehousePanel
                key={draftScope}
                canSample={hasAnyPermission(session, ['knowledge:assets'], activeProject.project_id)
                  && hasAnyPermission(session, ['ask:chat'], activeProject.project_id)}
                project={activeProject}
                onUnauthorized={onUnauthorized}
              />
            )}
          {route.view === 'knowledge' &&
            (route.subView === 'semantics' || route.subView === 'mapping') &&
            activeProject && (
              <ZoneCSemanticsPanel
                project={activeProject}
                initialSubView={route.subView}
                onUnauthorized={onUnauthorized}
              />
            )}
          {route.view === 'builds' && route.subView === 'dtb-pull' && activeProject && (
            <DtbPullPanel project={activeProject} onUnauthorized={onUnauthorized} />
          )}
          {route.view === 'distillation' && activeProject && activeProject.project_id === route.projectId && (
            <DistillationReviewPanel
              key={draftScope}
              canAlign={hasAnyPermission(session,['knowledge:assets'],activeProject.project_id)}
              canRetryFeedback={(['ask:chat', 'distill:manage'] as const)
                .every(code => hasAnyPermission(session, [code], activeProject.project_id))}
              project={activeProject}
              subView={route.subView}
              onUnauthorized={onUnauthorized}
            />
          )}
          {route.view === 'ask' && (activeProject && session ?
            <ChatPanel project={activeProject} session={session} models={models} /> :
            <p>{projectsLoading ? '正在读取项目…' : '请从顶部选择问数项目。'}</p>
          )}
          {activeProject && activeProjectType === 'warehouse' && activeProjectStatus === 'active' && (
            <section
              data-testid="warehouse-binding-detail"
              className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Database className="h-4 w-4 text-[var(--accent)]" />
                  <h2 className="text-[15px] font-semibold">
                    数仓绑定详情 · {activeProject.project_id}
                  </h2>
                </div>
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    data-testid="btn-physical-export"
                    className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)]"
                  >
                    <FileDown className="h-3.5 w-3.5" />
                    <span>物理模型导出</span>
                  </button>
                  <button
                    type="button"
                    data-testid="btn-sql-query-entry"
                    className="inline-flex items-center gap-1 rounded-[9px] bg-[var(--primary)] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)]"
                  >
                    <Play className="h-3.5 w-3.5" />
                    <span>SQL 取数执行</span>
                  </button>
                </div>
              </div>

              {warehouseLoading ? (
                <p className="mt-3 text-[13px] text-[var(--muted)]">正在加载数仓隔离绑定…</p>
              ) : warehouseError ? (
                <p className="mt-3 text-[13px] text-red-700 dark:text-red-300">
                  {warehouseError.code}: {warehouseError.message}
                  {warehouseError.requestId ? ` (request_id: ${warehouseError.requestId})` : ''}
                </p>
              ) : warehouseOverview ? (
                <dl className="mt-3 grid gap-2 border-t border-[var(--line)] pt-3 text-[12px] sm:grid-cols-4">
                  <div>
                    <dt className="text-[var(--muted)]">默认方言</dt>
                    <dd className="mt-0.5 font-mono font-semibold">
                      {warehouseOverview.default_dialect}
                    </dd>
                  </div>
                  <div className="sm:col-span-2">
                    <dt className="text-[var(--muted)]">初始存储绑定</dt>
                    <dd className="mt-0.5">
                      <StorageSummary project={warehouseOverview} />
                      <span className="mt-1 block text-[var(--muted)]">{releaseHint(session, activeProject.project_id)}</span>
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[var(--muted)]">DTB 拉取</dt>
                    <dd className="mt-0.5 font-medium">
                      {warehouseOverview.dtb_pull_configured ? '已配置' : '未配置'}
                    </dd>
                  </div>
                </dl>
              ) : null}
            </section>
          )}

          {route.view !== 'ask' && activeProject && isKnowledgeOnly && (
            <section
              data-testid="knowledge-only-gating-card"
              className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h2 className="text-[15px] font-semibold">
                    纯知识空间 · {activeProject.project_id}
                  </h2>
                  <p className="mt-1 text-[13px] text-[var(--muted)]">
                    初始存储绑定 · <StorageSummary project={activeProject} /> · 无 DTB 配置与数仓绑定。
                    <span className="mt-1 block">{releaseHint(session, activeProject.project_id)}</span>
                  </p>
                </div>
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    data-testid="btn-physical-export"
                    disabled
                    aria-disabled="true"
                    className="inline-flex cursor-not-allowed items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--rail)] px-3 py-1.5 text-[12px] text-[var(--muted)] opacity-60"
                  >
                    <FileDown className="h-3.5 w-3.5" />
                    <span>物理导出不可用</span>
                  </button>
                  <button
                    type="button"
                    data-testid="btn-sql-query-entry"
                    disabled
                    aria-disabled="true"
                    className="inline-flex cursor-not-allowed items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--rail)] px-3 py-1.5 text-[12px] text-[var(--muted)] opacity-60"
                  >
                    <Play className="h-3.5 w-3.5" />
                    <span>取数执行不可用</span>
                  </button>
                </div>
              </div>
            </section>
          )}

          <section
            data-testid="environment-verification-card"
          className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-[16px] font-semibold">环境启动与版本核验</h2>
            <span
              className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[12px] font-medium ${
                isReady && buildComparison.status === 'aligned'
                  ? 'bg-[var(--tint)] text-[var(--accent)]'
                  : 'bg-[var(--rail)] text-[var(--muted)]'
              }`}
            >
              {isReady && buildComparison.status === 'aligned' && (
                <CheckCircle2 className="h-3.5 w-3.5" />
              )}
              <span>
                {isReady ? '依赖就绪' : '依赖未就绪'} ·{' '}
                {buildComparison.status === 'aligned' ? '前后端版本一致' : buildComparison.reason}
              </span>
            </span>
          </div>

          <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3.5">
              <div className="text-[12px] text-[var(--muted)]">API 构建版本</div>
              <div className="mt-1 break-all font-mono text-[13px] font-semibold">
                {apiVersion?.build_id ?? '加载中'}
              </div>
              <div className="mt-1 text-[12px] text-[var(--muted)]">
                迁移头：{apiVersion?.migration_head ?? '—'}
              </div>
            </div>

            <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3.5">
              <div className="text-[12px] text-[var(--muted)]">浏览器静态资源</div>
              <div className="mt-1 break-all font-mono text-[13px] font-semibold">
                {clientBuild?.bundle_hash ?? '未注入'}
              </div>
              <div className="mt-1 break-all text-[12px] text-[var(--muted)]">
                构建标识：{clientBuild?.build_id ?? '—'}
              </div>
            </div>

            <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3.5">
              <div className="text-[12px] text-[var(--muted)]">数据库就绪探针</div>
              <div className="mt-1 text-[13px] font-semibold">
                {isReady
                  ? '正常 (database=ok, migrations=ok)'
                  : readiness?.detail ?? readinessState?.message ?? '等待响应'}
              </div>
              <div className="mt-1 break-all font-mono text-[12px] text-[var(--muted)]">
                request_id: {readinessState?.requestId ?? versionState?.requestId ?? '—'}
              </div>
            </div>
          </div>

          <div className="mt-4 rounded-xl border border-dashed border-[var(--line)] bg-[var(--rail)] p-4 text-[13px] text-[var(--muted)]">
            <span className="font-medium text-[var(--ink)]">当前状态：</span>
            {route.view === 'ask'
              ? '未发送的附件保存在当前会话。发送后，所选附件和个人技能只用于本轮问答。'
              : `「${viewDef.label}${route.subView ? ` / ${route.subView}` : ''}」页面路由已就绪，业务数据与操作入口随所属模块接入。`}
          </div>
        </section>
        </div>
      )}
    </div>
  );
}
