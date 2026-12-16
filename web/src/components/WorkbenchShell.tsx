import { useChatSessions, SessionHistory } from './ChatSessions';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ClipboardCheck,
  DatabaseZap,
  History,
  Layers3,
  LogOut,
  MessageSquare,
  Moon,
  Network,
  PanelLeft,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  RefreshCw,
  ScanSearch,
  Settings2,
  ShieldCheck,
  Sun,
  WandSparkles,
  X,
} from 'lucide-react';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { trapTabFocus } from '../lib/focus';
import {
  WORKBENCH_VIEWS,
  buildWorkbenchPath,
  getViewDefinition,
  type ParsedWorkbenchRoute,
  type WorkbenchViewId,
} from '../lib/routes';
import {
  compareBuildIdentity,
  type ReadinessData,
  type SystemResult,
  type VersionData,
  type WebBuildMeta,
} from '../lib/systemApi';
import type { SessionData } from '../lib/authApi';
import { isWarehouseOnlySubView, type ProjectItem } from '../lib/projectsApi';
import { canAccessView } from '../lib/rbac';
import { AccessibleModal } from './AccessibleModal';
import { useTheme } from './ThemeProvider';

interface WorkbenchShellProps {
  route: ParsedWorkbenchRoute;
  session: SessionData | null;
  projects?: ProjectItem[];
  activeProject?: ProjectItem | null;
  clientBuild: WebBuildMeta | null;
  versionState: SystemResult<VersionData> | null;
  readinessState: SystemResult<ReadinessData> | null;
  isRefreshingStatus: boolean;
  onRefreshStatus: () => void;
  onLogout?: () => void;
  authNotice?: { code: string; message: string; requestId: string | null } | null;
  onDismissAuthNotice?: () => void;
  children: ReactNode;
}

function viewIcon(viewId: WorkbenchViewId) {
  const cls = 'h-4 w-4 shrink-0';
  switch (viewId) {
    case 'ask':
      return <MessageSquare className={cls} />;
    case 'knowledge':
      return <Network className={cls} />;
    case 'builds':
      return <DatabaseZap className={cls} />;
    case 'retrieval':
      return <ScanSearch className={cls} />;
    case 'distillation':
      return <WandSparkles className={cls} />;
    case 'tickets':
      return <History className={cls} />;
    case 'evaluation':
      return <ClipboardCheck className={cls} />;
    case 'governance':
      return <ShieldCheck className={cls} />;
    case 'settings':
      return <Settings2 className={cls} />;
  }
}

export function WorkbenchShell({
  route,
  session,
  projects = [],
  activeProject = null,
  clientBuild,
  versionState,
  readinessState,
  isRefreshingStatus,
  onRefreshStatus,
  onLogout,
  authNotice,
  onDismissAuthNotice,
  children,
}: WorkbenchShellProps) {
  const navigate = useNavigate();
  const { theme, setTheme } = useTheme();
  const [desktopSidebarOpen, setDesktopSidebarOpen] = useState(true);
  const [mobileDrawerOpen, setMobileDrawerOpen] = useState(false);
  const [engineeringExpanded, setEngineeringExpanded] = useState(true);
  const [statusDialogOpen, setStatusDialogOpen] = useState(false);
  const [projectMenuOpen, setProjectMenuOpen] = useState(false);

  const mobileTriggerRef = useRef<HTMLButtonElement | null>(null);
  const mobileCloseRef = useRef<HTMLButtonElement | null>(null);
  const prevMobileOpen = useRef(false);

  useEffect(() => {
    if (mobileDrawerOpen) {
      mobileCloseRef.current?.focus();
    } else if (prevMobileOpen.current) {
      mobileTriggerRef.current?.focus();
    }
    prevMobileOpen.current = mobileDrawerOpen;
  }, [mobileDrawerOpen]);

  useEffect(() => {
    if (!mobileDrawerOpen && !projectMenuOpen) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        if (projectMenuOpen) {
          setProjectMenuOpen(false);
          return;
        }
        if (mobileDrawerOpen) {
          setMobileDrawerOpen(false);
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [mobileDrawerOpen, projectMenuOpen]);

  const activeViewDef = getViewDefinition(route.view);
  const activeSubViewLabel =
    route.subView && activeViewDef.subViews
      ? activeViewDef.subViews.find((sub) => sub.id === route.subView)?.label ?? null
      : null;

  const projectDisplay = route.projectId ?? '未绑定项目上下文';
  const chat = useChatSessions();
  const sessionDisplay = chat.shareId!==null ? '只读分享' : chat.current?.title ?? '新会话';

  const apiVersion = versionState?.data ?? null;
  const buildComparison = compareBuildIdentity(clientBuild, apiVersion);
  const readinessData = readinessState?.data ?? null;
  const isReady = Boolean(readinessState?.ok && readinessData?.ready);
  const hasReadinessFailure = readinessState !== null && !isReady;
  const hasBuildMismatch = buildComparison.status === 'mismatch';

  const isKnowledgeOnly = activeProject?.type === 'knowledge_only';

  const visibleSubViewsFor = (viewDef: (typeof WORKBENCH_VIEWS)[number]) => {
    if (!viewDef.subViews) {
      return undefined;
    }
    if (!isKnowledgeOnly) {
      return viewDef.subViews;
    }
    return viewDef.subViews.filter((sub) => !isWarehouseOnlySubView(viewDef.id, sub.id));
  };

  const defaultSafeSubView = (viewDef: (typeof WORKBENCH_VIEWS)[number]): string | null => {
    if (!viewDef.subViews || viewDef.subViews.length === 0) {
      return null;
    }
    const visible = visibleSubViewsFor(viewDef);
    if (visible && visible.length > 0) {
      return visible[0].id;
    }
    return viewDef.subViews[0].id;
  };

  const projectSwitchOptions: Array<{
    id: string | null;
    label: string;
    project?: ProjectItem;
  }> = [
    { id: null, label: '全部项目（无项目过滤）' },
    ...projects.map((p) => ({
      id: p.project_id,
      label: `${p.project_id} · ${p.name}`,
      project: p,
    })),
  ];

  const engineeringViews = WORKBENCH_VIEWS.filter(
    (v) => v.group === 'engineering' && canAccessView(session, v.id, route.projectId),
  );
  const adminViews = WORKBENCH_VIEWS.filter(
    (v) => v.group === 'admin' && canAccessView(session, v.id, null),
  );
  const canAsk = canAccessView(session, 'ask', null);
  const safeAskProjectId = canAccessView(session, 'ask', route.projectId) ? route.projectId : null;

  const renderNavContent = (isMobile: boolean) => (
    <div className="flex h-full flex-col justify-between bg-[var(--rail)] text-[var(--ink)]">
      <div>
        <div className="flex h-16 items-center justify-between border-b border-[var(--line)] px-4">
          <Link
            to={buildWorkbenchPath({ projectId: safeAskProjectId, view: 'ask' })}
            onClick={() => isMobile && setMobileDrawerOpen(false)}
            className="flex min-w-0 items-center gap-2.5 text-[18px] font-semibold tracking-tight text-[var(--ink)]"
          >
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[var(--primary)] text-white">
              <Layers3 className="h-4 w-4" />
            </span>
            <span className="truncate">Semantica</span>
          </Link>

          {isMobile ? (
            <button
              ref={mobileCloseRef}
              type="button"
              onClick={() => setMobileDrawerOpen(false)}
              className="rounded-lg p-2 text-[var(--muted)] hover:bg-[var(--hover)]"
              aria-label="关闭导航抽屉"
            >
              <X className="h-4 w-4" />
            </button>
          ) : (
            <button
              type="button"
              onClick={() => setDesktopSidebarOpen(false)}
              className="rounded-lg p-2 text-[var(--muted)] hover:bg-[var(--hover)]"
              aria-label="收起侧栏"
              title="收起侧栏"
            >
              <PanelLeftClose className="h-4 w-4" />
            </button>
          )}
        </div>

        {canAsk && (
          <div className="px-3.5 pt-3.5">
            <Link
              to={buildWorkbenchPath({ projectId: safeAskProjectId, view: 'ask' })}
              onClick={() => {chat.newSession(); if (isMobile) setMobileDrawerOpen(false);}}
              className="flex w-full items-center justify-center gap-2 rounded-[9px] bg-[var(--primary)] px-3.5 py-2.5 text-[14px] font-medium text-white transition-colors hover:bg-[var(--primary-hover)]"
            >
              <Plus className="h-4 w-4 shrink-0" />
              <span>新建问数</span>
            </Link>
          </div>
        )}
      </div>

      <nav className="flex-1 overflow-y-auto px-3 py-4" aria-label="主导航">
        {canAsk && (
          <div className="space-y-1">
            <Link
              to={buildWorkbenchPath({ projectId: safeAskProjectId, view: 'ask' })}
              onClick={() => isMobile && setMobileDrawerOpen(false)}
              aria-current={route.view === 'ask' ? 'page' : undefined}
              className={`flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-[14px] transition-colors ${
                route.view === 'ask'
                  ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
                  : 'text-[var(--ink)] hover:bg-[var(--hover)]'
              }`}
            >
              {viewIcon('ask')}
              <span className="truncate">问数对话</span>
            </Link>
          </div>
        )}

        {(engineeringViews.length > 0 || adminViews.length > 0) && (
        <div className="mt-5 border-t border-[var(--line)] pt-4">
          <button
            type="button"
            onClick={() => setEngineeringExpanded((prev) => !prev)}
            aria-expanded={engineeringExpanded}
            className="mb-1.5 flex w-full items-center justify-between px-2.5 py-1 text-[12px] font-medium text-[var(--muted)] hover:text-[var(--ink)]"
          >
            <span>项目工作台</span>
            {engineeringExpanded ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
          </button>

          {engineeringExpanded && (
            <div className="space-y-1">
              {engineeringViews.map((viewDef) => {
                const isActive = route.view === viewDef.id;
                return (
                  <div key={viewDef.id}>
                    <Link
                      to={buildWorkbenchPath({
                        projectId: route.projectId,
                        view: viewDef.id,
                        subView: defaultSafeSubView(viewDef),
                      })}
                      onClick={() => isMobile && setMobileDrawerOpen(false)}
                      aria-current={isActive && !route.subView ? 'page' : undefined}
                      className={`flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-[14px] transition-colors ${
                        isActive
                          ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
                          : 'text-[var(--ink)] hover:bg-[var(--hover)]'
                      }`}
                    >
                      {viewIcon(viewDef.id)}
                      <span className="truncate">{viewDef.label}</span>
                    </Link>

                    {viewDef.subViews && isActive && (
                      <div className="ml-4 mt-1 space-y-0.5 border-l border-[var(--line)] pl-2.5">
                        {viewDef.subViews.map((sub) => {
                          const subRestricted =
                            isKnowledgeOnly && isWarehouseOnlySubView(viewDef.id, sub.id);
                          const subActive = route.subView === sub.id;
                          if (subRestricted) {
                            return (
                              <span
                                key={sub.id}
                                aria-disabled="true"
                                data-testid={`sidebar-disabled-subview-${sub.id}`}
                                title="纯知识项目已禁用数仓能力"
                                className="block cursor-not-allowed rounded-md px-2 py-1 text-[13px] text-[var(--muted)]/50 line-through"
                              >
                                {sub.label}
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
                              onClick={() => isMobile && setMobileDrawerOpen(false)}
                              aria-current={subActive ? 'page' : undefined}
                              className={`block rounded-md px-2 py-1 text-[13px] transition-colors ${
                                subActive
                                  ? 'bg-[var(--tint2)] font-semibold text-[var(--accent)]'
                                  : 'text-[var(--muted)] hover:bg-[var(--hover)] hover:text-[var(--ink)]'
                              }`}
                            >
                              {sub.label}
                            </Link>
                          );
                        })}
                      </div>
                    )}
                  </div>
                );
              })}

              {adminViews.map((viewDef) => {
                const isActive = route.view === viewDef.id;
                return (
                  <Link
                    key={viewDef.id}
                    to={buildWorkbenchPath({ projectId: null, view: viewDef.id })}
                    onClick={() => isMobile && setMobileDrawerOpen(false)}
                    aria-current={isActive ? 'page' : undefined}
                    className={`flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-[14px] transition-colors ${
                      isActive
                        ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
                        : 'text-[var(--ink)] hover:bg-[var(--hover)]'
                    }`}
                  >
                    {viewIcon(viewDef.id)}
                    <span className="truncate">{viewDef.label}</span>
                  </Link>
                );
              })}
            </div>
          )}
        </div>
        )}

        <div className="mt-5 border-t border-[var(--line)] pt-4" data-testid="sidebar-session-context">
          <div className="px-2.5 text-[12px] font-medium text-[var(--muted)]">当前会话</div>
          {chat.shareId===null && route.view === 'ask' && activeProject && safeAskProjectId && !route.isUnknownPath ?
            <SessionHistory close={() => isMobile && setMobileDrawerOpen(false)} /> :
            <div className="truncate px-2.5 py-2 text-[13px]">{sessionDisplay}</div>}
        </div>
      </nav>

      <div className="space-y-1.5 border-t border-[var(--line)] p-3">
        {session?.user && (
          <div className="flex items-center justify-between px-1 text-[11px] text-[var(--muted)]">
            <span>{session.user.auth_method === 'password' ? '账号密码登录' : '钉钉登录'}</span>
            {onLogout && (
              <button
                type="button"
                data-testid="btn-logout"
                onClick={onLogout}
                className="inline-flex items-center gap-1 font-medium text-[var(--ink)] hover:underline"
              >
                <LogOut className="h-3 w-3" />
                <span>退出登录</span>
              </button>
            )}
          </div>
        )}
        <Link
          to={buildWorkbenchPath({ projectId: route.projectId, view: 'settings' })}
          onClick={() => isMobile && setMobileDrawerOpen(false)}
          aria-current={route.view === 'settings' ? 'page' : undefined}
          className={`flex items-center justify-between gap-2 rounded-xl px-2.5 py-2 transition-colors ${
            route.view === 'settings' ? 'bg-[var(--tint)]' : 'hover:bg-[var(--hover)]'
          }`}
          title="打开个人设置"
        >
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-[var(--tint)] text-xs font-semibold text-[var(--accent)]">
              {(session?.user.display_name || session?.user.username || 'S')[0].toUpperCase()}
            </span>
            <div className="min-w-0">
              <div className="flex items-center gap-1.5 text-[13px] font-semibold text-[var(--ink)]">
                <span className="truncate">
                  {session?.user.display_name || session?.user.username || '未登录工作台'}
                </span>
                {session && (
                  <span className="shrink-0 rounded bg-[var(--tint)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--accent)]">
                    {session.user.role_id}
                  </span>
                )}
              </div>
              <div className="truncate text-[12px] text-[var(--muted)]">
                {session
                  ? session.credential_status?.litellm_sk_bound &&
                    session.credential_status?.dtb_dev_key_bound
                    ? '个人 SK · DTB Key 已就绪'
                    : session.credential_status?.litellm_sk_bound
                      ? '仅生成与校验 SQL（缺 DTB Key）'
                      : '未绑定个人对话凭据'
                  : '个人设置与环境信息'}
              </div>
            </div>
          </div>
          <Settings2 className="h-4 w-4 shrink-0 text-[var(--muted)]" />
        </Link>
      </div>
    </div>
  );

  return (
    <div className="flex h-dvh w-full bg-[var(--paper)] text-[var(--ink)]">
      {/* Desktop persistent sidebar */}
      {desktopSidebarOpen && (
        <aside
          id="leftNavRail"
          data-testid="desktop-sidebar"
          className="hidden w-[240px] shrink-0 border-r border-[var(--line)] lg:block"
        >
          {renderNavContent(false)}
        </aside>
      )}

      {/* Mobile slide-over drawer */}
      {mobileDrawerOpen && (
        <div className="fixed inset-0 z-50 flex lg:hidden">
          <div
            className="fixed inset-0 bg-black/45"
            aria-hidden="true"
            onClick={() => setMobileDrawerOpen(false)}
          />
          <aside
            role="dialog"
            aria-modal="true"
            aria-label="工作台导航"
            data-testid="mobile-nav-drawer"
            onKeyDown={event => {
              if (event.key === 'Tab' && !event.defaultPrevented) trapTabFocus(event.currentTarget, event);
            }}
            className="relative z-10 h-full w-[264px] max-w-[85vw] border-r border-[var(--line)] bg-[var(--rail)] shadow-xl"
          >
            {renderNavContent(true)}
          </aside>
        </div>
      )}

      {/* Main stage */}
      <div className="flex min-w-0 flex-1 flex-col bg-[var(--paper)]">
        <header className="flex h-[55px] shrink-0 items-center justify-between gap-2 border-b border-[var(--line)] bg-[var(--paper)] px-3 sm:px-6 lg:h-16">
          <div className="flex min-w-0 flex-1 items-center gap-2 sm:gap-3">
            <button
              ref={mobileTriggerRef}
              id="btnMobileNav"
              type="button"
              onClick={() => setMobileDrawerOpen(true)}
              className="shrink-0 rounded-lg p-1.5 text-[var(--muted)] hover:bg-[var(--hover)] lg:hidden"
              aria-label="打开导航抽屉"
            >
              <PanelLeft className="h-4 w-4" />
            </button>

            {!desktopSidebarOpen && (
              <button
                type="button"
                onClick={() => setDesktopSidebarOpen(true)}
                className="hidden shrink-0 rounded-lg p-1.5 text-[var(--muted)] hover:bg-[var(--hover)] lg:inline-flex"
                aria-label="展开侧栏"
              >
                <PanelLeftOpen className="h-4 w-4" />
              </button>
            )}

            <div className="relative">
              <button
                type="button"
                data-testid="header-project-context"
                onClick={() => setProjectMenuOpen((prev) => !prev)}
                aria-expanded={projectMenuOpen}
                aria-haspopup="menu"
                className="flex min-w-0 max-w-[46vw] items-center gap-1.5 rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 text-[13px] hover:bg-[var(--hover)] sm:max-w-[260px]"
                title={projectDisplay}
              >
                <span
                  className={`h-2 w-2 shrink-0 rounded-full ${
                    route.projectId ? 'bg-[var(--accent)]' : 'bg-[var(--muted)]'
                  }`}
                />
                <span className="truncate font-medium text-[var(--ink)]">{projectDisplay}</span>
                <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[var(--muted)]" />
              </button>

              {projectMenuOpen && (
                <div
                  role="menu"
                  data-testid="project-switcher-menu"
                  className="absolute left-0 top-full z-40 mt-1.5 w-64 max-w-[85vw] rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-1.5 shadow-lg"
                >
                  {projectSwitchOptions.map((option) => {
                    const selected = route.projectId === option.id;
                    const targetIsKnowledgeOnly = option.project?.type === 'knowledge_only';
                    const targetSubView =
                      targetIsKnowledgeOnly && isWarehouseOnlySubView(route.view, route.subView)
                        ? defaultSafeSubView(activeViewDef)
                        : route.subView;
                    return (
                      <button
                        key={option.id ?? 'all'}
                        type="button"
                        role="menuitem"
                        data-testid={`project-option-${option.id ?? 'all'}`}
                        onClick={() => {
                          setProjectMenuOpen(false);
                          navigate(
                            buildWorkbenchPath({
                              projectId: option.id,
                              view: route.view,
                              subView: targetSubView,
                            }),
                          );
                        }}
                        className={`flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-[13px] transition-colors ${
                          selected
                            ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
                            : 'text-[var(--ink)] hover:bg-[var(--hover)]'
                        }`}
                      >
                        <span className="truncate">{option.label}</span>
                        {option.project && (
                          <span className="shrink-0 rounded bg-[var(--rail)] px-1.5 py-0.5 text-[10px] text-[var(--muted)]">
                            {option.project.type === 'warehouse' ? '数仓' : '纯知识'}
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              )}
            </div>

            <div className="hidden min-w-0 items-center gap-2 text-[13px] text-[var(--muted)] md:flex">
              <span aria-hidden="true">/</span>
              <span className="truncate font-medium text-[var(--ink)]">{activeViewDef.label}</span>
              {activeSubViewLabel && (
                <>
                  <span aria-hidden="true">/</span>
                  <span className="truncate">{activeSubViewLabel}</span>
                </>
              )}
            </div>

            <span
              data-testid="header-session-pill"
              className="hidden truncate rounded-full bg-[var(--tint2)] px-2.5 py-0.5 text-[12px] text-[var(--muted)] xl:inline-block"
            >
              {sessionDisplay}
            </span>
          </div>

          <div className="flex shrink-0 items-center gap-1.5 sm:gap-2.5">
            <button
              type="button"
              data-testid="btn-version-status"
              onClick={() => setStatusDialogOpen(true)}
              className={`flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[12px] font-medium transition-colors ${
                hasReadinessFailure || hasBuildMismatch
                  ? 'border-amber-600/40 bg-amber-500/10 text-amber-800 dark:text-amber-200'
                  : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--ink)] hover:bg-[var(--hover)]'
              }`}
              aria-label="查看版本与就绪状态"
            >
              {hasReadinessFailure || hasBuildMismatch ? (
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              ) : (
                <Activity className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
              )}
              <span className="hidden font-mono sm:inline">
                {apiVersion?.build_id ?? clientBuild?.build_id ?? '检查版本'}
              </span>
              <span className="sm:hidden">状态</span>
            </button>

            <div
              className="flex items-center rounded-lg border border-[var(--line)] bg-[var(--rail)] p-0.5 text-[12px]"
              role="group"
              aria-label="背景颜色切换"
            >
              <button
                type="button"
                onClick={() => setTheme('light')}
                aria-pressed={theme === 'light'}
                aria-label="浅色"
                className={`flex items-center gap-1 rounded-md px-2 py-1 transition-colors ${
                  theme === 'light'
                    ? 'bg-[var(--sheet)] font-semibold text-[var(--ink)] shadow-sm'
                    : 'text-[var(--muted)] hover:text-[var(--ink)]'
                }`}
              >
                <Sun className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">浅色</span>
              </button>
              <button
                type="button"
                onClick={() => setTheme('dark')}
                aria-pressed={theme === 'dark'}
                aria-label="深色"
                className={`flex items-center gap-1 rounded-md px-2 py-1 transition-colors ${
                  theme === 'dark'
                    ? 'bg-[var(--sheet)] font-semibold text-[var(--ink)] shadow-sm'
                    : 'text-[var(--muted)] hover:text-[var(--ink)]'
                }`}
              >
                <Moon className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">深色</span>
              </button>
            </div>
          </div>
        </header>

        {(hasReadinessFailure || hasBuildMismatch) && (
          <div
            role="status"
            data-testid="system-alert-banner"
            className="flex flex-wrap items-center justify-between gap-2 border-b border-amber-600/30 bg-amber-500/10 px-4 py-2 text-[13px] text-amber-900 dark:text-amber-100 sm:px-6"
          >
            <div className="flex min-w-0 items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span className="min-w-0 break-words">
                {hasReadinessFailure
                  ? `后端依赖未就绪（${readinessState?.code ?? 'NOT_READY'}）：${
                      readinessData?.detail || readinessState?.message || '请检查数据库与迁移状态'
                    }`
                  : `前后端版本不一致：${buildComparison.reason}`}
                {readinessState?.requestId && (
                  <span className="ml-2 font-mono text-[12px] opacity-80">
                    request_id={readinessState.requestId}
                  </span>
                )}
              </span>
            </div>
            <button
              type="button"
              onClick={onRefreshStatus}
              disabled={isRefreshingStatus}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-amber-700/30 bg-[var(--sheet)] px-2.5 py-1 text-[12px] font-medium text-[var(--ink)] hover:bg-[var(--hover)]"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${isRefreshingStatus ? 'animate-spin' : ''}`} />
              <span>重试检查</span>
            </button>
          </div>
        )}

        {authNotice && (
          <div
            role="alert"
            data-testid="auth-expired-banner"
            className="flex flex-wrap items-center justify-between gap-2 border-b border-red-600/30 bg-red-500/10 px-4 py-2 text-[13px] text-[var(--ink)] sm:px-6"
          >
            <div className="min-w-0">
              <strong>登录态已清理（{authNotice.code}）：</strong>
              <span>{authNotice.message}</span>
              {authNotice.requestId && (
                <span className="ml-2 font-mono text-[12px] text-[var(--muted)]">
                  request_id={authNotice.requestId}
                </span>
              )}
            </div>
            {onDismissAuthNotice && (
              <button
                type="button"
                onClick={onDismissAuthNotice}
                className="rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 text-[12px] hover:bg-[var(--hover)]"
              >
                已知悉
              </button>
            )}
          </div>
        )}

        <main className="min-h-0 min-w-0 flex-1 overflow-y-auto px-4 py-5 sm:px-6 sm:py-6">
          {children}
        </main>
      </div>

      {/* Accessible Version & Readiness Dialog */}
      <AccessibleModal
        open={statusDialogOpen}
        title="工作台版本与就绪核验"
        description="核对浏览器静态资源、后端 API 与关系库迁移版本是否一致"
        onClose={() => setStatusDialogOpen(false)}
        testId="version-status-dialog"
      >
        <dl className="space-y-2.5 text-[13px]">
          <div className="flex items-center justify-between gap-3">
            <dt className="text-[var(--muted)]">后端构建标识</dt>
            <dd className="font-mono">{apiVersion?.build_id ?? '未知'}</dd>
          </div>
          <div className="flex items-center justify-between gap-3">
            <dt className="text-[var(--muted)]">浏览器构建标识</dt>
            <dd className="font-mono">{clientBuild?.build_id ?? '未注入'}</dd>
          </div>
          <div className="flex items-center justify-between gap-3">
            <dt className="text-[var(--muted)]">浏览器静态资源哈希</dt>
            <dd className="font-mono">{clientBuild?.bundle_hash ?? '未知'}</dd>
          </div>
          <div className="flex items-center justify-between gap-3">
            <dt className="text-[var(--muted)]">Alembic 迁移版本</dt>
            <dd className="font-mono">
              {readinessData?.migration_head ?? apiVersion?.migration_head ?? '未知'}
            </dd>
          </div>
          <div className="flex items-center justify-between gap-3">
            <dt className="text-[var(--muted)]">前后端一致性</dt>
            <dd className="flex items-center gap-1 font-medium">
              {buildComparison.status === 'aligned' ? (
                <>
                  <CheckCircle2 className="h-4 w-4 text-[var(--accent)]" />
                  <span className="text-[var(--accent)]">已对齐</span>
                </>
              ) : (
                <span>{buildComparison.reason}</span>
              )}
            </dd>
          </div>
          <div className="flex items-center justify-between gap-3">
            <dt className="text-[var(--muted)]">数据库就绪</dt>
            <dd className="font-medium">
              {isReady ? '就绪 (200 OK)' : readinessData?.detail ?? readinessState?.message ?? '未就绪'}
            </dd>
          </div>
          {(versionState?.requestId || readinessState?.requestId) && (
            <div className="flex items-center justify-between gap-3">
              <dt className="text-[var(--muted)]">Request ID</dt>
              <dd className="font-mono text-[12px]">
                {readinessState?.requestId ?? versionState?.requestId}
              </dd>
            </div>
          )}
        </dl>

        <div className="mt-5 flex items-center justify-end gap-2 border-t border-[var(--line)] pt-3">
          <button
            type="button"
            onClick={onRefreshStatus}
            disabled={isRefreshingStatus}
            className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px] hover:bg-[var(--hover)]"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${isRefreshingStatus ? 'animate-spin' : ''}`} />
            <span>刷新核验</span>
          </button>
          <button
            type="button"
            onClick={() => setStatusDialogOpen(false)}
            className="rounded-[9px] bg-[var(--primary)] px-3.5 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
          >
            完成
          </button>
        </div>
      </AccessibleModal>
    </div>
  );
}
