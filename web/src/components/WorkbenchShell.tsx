import {
  Activity, Bell, BookOpen, Check, ChevronDown, ChevronRight, ClipboardCheck, DatabaseZap, Layers3, LogOut,
  MessageSquare, Moon, Network, PanelLeft, PanelLeftClose, PanelLeftOpen, Plus, ScanSearch,
  Search, Settings2, ShieldCheck, Sun, WandSparkles, X,
} from 'lucide-react';
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import type { SessionData } from '../lib/authApi';
import { canAccessView } from '../lib/rbac';
import { trapTabFocus } from '../lib/focus';
import type { ProjectItem } from '../lib/projectsApi';
import { buildWorkbenchPath, getViewDefinition, type ParsedWorkbenchRoute } from '../lib/routes';
import { compareBuildIdentity, type ReadinessData, type SystemResult, type VersionData, type WebBuildMeta } from '../lib/systemApi';
import { navigation, type Destination } from '../lib/workbenchNavigation';
import { AccessibleModal } from './AccessibleModal';
import { SessionHistory, useChatSessions } from './ChatSessions';
import { ShareMessage } from './ChatShares';
import { RequestStateView } from './RequestStateView';
import { useTheme } from './ThemeProvider';
import { ReviewSummary, useReviewSummary } from './ReviewOverview';
import { WorkbenchTasks } from './WorkbenchTasks';
import { governanceTab } from './WorkbenchView';
import { Button } from './ui/Button';
import { IconButton } from './ui/IconButton';
import { StatusBadge } from './ui/StatusBadge';

interface WorkbenchShellProps {
  route: ParsedWorkbenchRoute;
  session: SessionData;
  projects: ProjectItem[];
  activeProject: ProjectItem | null;
  clientBuild: WebBuildMeta | null;
  versionState: SystemResult<VersionData> | null;
  readinessState: SystemResult<ReadinessData> | null;
  isRefreshingStatus: boolean;
  onRefreshStatus: () => void;
  onLogout: () => void;
  children: ReactNode;
}

const icons = { knowledge: Network, builds: DatabaseZap, retrieval: ScanSearch, distillation: WandSparkles,
  evaluation: ClipboardCheck, governance: ShieldCheck, ask: MessageSquare, tickets: ClipboardCheck, settings: Settings2 };
const projectType = (p: ProjectItem) => p.type === 'warehouse' ? '数仓' : '纯知识';

const projectStates = {
  active: ['正常', 'green', 'bg-[var(--success)]'], archived: ['已归档', 'amber', 'bg-[var(--warning)]'],
  init_failed: ['初始化失败', 'danger', 'bg-[var(--danger)]'], provisioning: ['初始化中', 'info', 'bg-[var(--info)]'],
  initializing: ['初始化中', 'info', 'bg-[var(--info)]'],
} as const;

interface SidebarPrefs {
  key: string;
  enabled: boolean;
  openGroups: Set<string>;
  closedGroups: Set<string>;
  expanded: boolean;
  collapsed: boolean;
}

function saveSidebar(prefs: SidebarPrefs) {
  if (!prefs.enabled) return;
  try {
    localStorage.setItem(
      prefs.key,
      JSON.stringify({
        collapsed: prefs.collapsed,
        expanded: prefs.expanded,
        groups: [...prefs.openGroups],
        closed: [...prefs.closedGroups],
      })
    );
  } catch { /* Preferences remain available in memory. */ }
}

function readSidebar(key: string, allowed: string[], current: string | undefined, enabled: boolean): SidebarPrefs {
  const openGroups = new Set<string>();
  const closedGroups = new Set<string>();
  if (!enabled) {
    if (current) openGroups.add(current);
    return { key, enabled: false, openGroups, closedGroups, expanded: true, collapsed: false };
  }
  try {
    const raw = localStorage.getItem(key);
    const stored = raw === null ? null : JSON.parse(raw);
    if (stored !== null && (typeof stored !== 'object' || Array.isArray(stored))) {
      if (current) openGroups.add(current);
      return { key, enabled: true, openGroups, closedGroups, expanded: true, collapsed: false };
    }
    if (Array.isArray(stored?.closed)) {
      for (const id of allowed) if (stored.closed.includes(id)) closedGroups.add(id);
    }
    if (Array.isArray(stored?.groups)) {
      for (const id of allowed) if (stored.groups.includes(id) && !closedGroups.has(id)) openGroups.add(id);
    }
    if (current && !closedGroups.has(current)) openGroups.add(current);
    return {
      key,
      enabled: true,
      openGroups,
      closedGroups,
      expanded: stored?.expanded !== false,
      collapsed: stored?.collapsed === true,
    };
  } catch {
    if (current) openGroups.add(current);
    return { key, enabled: true, openGroups, closedGroups, expanded: true, collapsed: false };
  }
}

function useSidebar(key: string, allowed: string[], current: string | undefined, enabled: boolean) {
  const [prefs, setPrefs] = useState(() => readSidebar(key, allowed, current, enabled));
  if (prefs.key !== key || prefs.enabled !== enabled) setPrefs(readSidebar(key, allowed, current, enabled));
  useEffect(() => {
    if (!enabled || !current) return;
    setPrefs(prev =>
      prev.closedGroups.has(current) || prev.openGroups.has(current)
        ? prev
        : { ...prev, openGroups: new Set(prev.openGroups).add(current) }
    );
  }, [key, current, enabled]);
  function update(transform: (prev: SidebarPrefs) => SidebarPrefs) {
    setPrefs(prev => {
      const next = transform(prev);
      saveSidebar(next);
      return next;
    });
  }
  function toggleGroup(id: string) {
    update(prev => {
      const openGroups = new Set(prev.openGroups);
      const closedGroups = new Set(prev.closedGroups);
      if (openGroups.has(id)) {
        openGroups.delete(id);
        closedGroups.add(id);
      } else {
        openGroups.add(id);
        closedGroups.delete(id);
      }
      return { ...prev, openGroups, closedGroups };
    });
  }
  return {
    ...prefs,
    toggleGroup,
    toggleExpanded: () => update(prev => ({ ...prev, expanded: !prev.expanded })),
    toggleCollapsed: () => update(prev => ({ ...prev, collapsed: !prev.collapsed })),
  };
}

export function WorkbenchShell({ route, session, projects, activeProject, clientBuild, versionState,
  readinessState, isRefreshingStatus, onRefreshStatus, onLogout, children }: WorkbenchShellProps) {
  const { theme, setTheme } = useTheme();
  const navigate = useNavigate();
  const location = useLocation();
  const unresolved = !!route.projectId && !activeProject;
  const nav = navigation(unresolved ? null : session, activeProject);
  const reviewScope = activeProject?.status === 'active' && nav.sidebarGroups.some(group =>
    group.items.some(item => item.view === 'distillation' && item.subView === 'all')) ? activeProject.project_id : undefined;
  const summary = useReviewSummary(reviewScope, session.session_id);
  const pendingReviews = summary.counts?.actionable_total;
  const currentGroup = nav.groups.find(group => group.items.some(item => item.view === route.view));
  const { collapsed, expanded, openGroups, toggleGroup, toggleExpanded, toggleCollapsed } = useSidebar(
    `semantica_sidebar:${JSON.stringify([session.user.user_id, activeProject?.project_id ?? null])}`,
    nav.sidebarGroups.map(group => group.items[0].view),
    currentGroup?.items[0].view,
    !unresolved
  );
  const [projectFilter, setProjectFilter] = useState('');
  const projectState = activeProject && projectStates[activeProject.status];
  const desktopToggle = useRef<HTMLButtonElement>(null);
  const moveFocus = useRef(false);
  function toggleSidebar() {
    moveFocus.current = true;
    toggleCollapsed();
  }
  useLayoutEffect(() => {
    if (moveFocus.current) desktopToggle.current?.focus();
    moveFocus.current = false;
  }, [collapsed]);
  const [drawer, setDrawer] = useState(false);
  const [dialog, setDialog] = useState<'search' | 'tasks' | 'projects' | 'status' | null>(null);
  const [query, setQuery] = useState('');
  const trigger = useRef<HTMLButtonElement>(null);
  const closeDrawer = useRef<HTMLButtonElement>(null);
  const chat = useChatSessions();
  const settings = unresolved ? navigation(session, null).settings : nav.settings;
  const user = session.user;
  const display = user.display_name || user.username;
  const view = getViewDefinition(route.view);
  const effectiveSubView = route.isUnknownPath
    ? route.subView
    : route.subView ?? (route.view === 'knowledge' ? 'documents' : route.view === 'builds' ? 'pipeline' : route.subView);
  const page = route.view === 'governance' && currentGroup ? governanceTab(session, location.search).label
    : view.subViews?.find(item => item.id === effectiveSubView)?.label ?? view.label;
  const canList = Boolean(nav.ask && chat.shareId === null && !route.isUnknownPath);
  const canReturn = nav.ask || (!activeProject && canAccessView(session, 'ask', null));
  const sessions = canList && !chat.runs.blocked && !chat.historyError ? chat.history?.items ?? [] : [];
  const sessionName = chat.shareId !== null ? '只读分享' : canList && !chat.runs.blocked && chat.current ? chat.current.title : '问数空间';
  const crumb = route.view === 'ask' ? sessionName : currentGroup && currentGroup.label !== page ? `${currentGroup.label} / ${page}` : page;
  const projectTerm = projects.length >= 5 ? projectFilter.trim().toLowerCase() : '';
  const filteredProjects = dialog === 'projects' ? projects.filter(p => !projectTerm ||
    p.name.toLowerCase().includes(projectTerm) || p.project_id.toLowerCase().includes(projectTerm)) : [];
  const api = versionState?.data;
  const ready = readinessState?.data;
  const comparison = compareBuildIdentity(clientBuild, api ?? null);
  const outage = readinessState && (!readinessState.ok || !ready?.ready);
  const close = () => setDialog(null);
  const leaveNav = () => { close(); setDrawer(false); };
  const search = () => { setQuery(''); setDialog('search'); };
  const term = query.trim().toLowerCase();
  const matches = (label: string) => label.toLowerCase().includes(term);
  const aliases=nav.sidebarGroups.flatMap(group=>group.items).filter(item=>item.view==='distillation');
  const results = dialog === 'search' ? nav.all.flatMap(item => {
    const alias=aliases.find(link=>link.path===item.path);
    if(term && alias && matches(alias.label)) return [alias];
    return matches(item.label) || nav.groups.some(group=>matches(group.label) && group.items.some(link=>link.path===item.path)) ? [item] : [];
  }) : [];
  const conversations = dialog === 'search' ? sessions.filter(item => matches(item.title)) : [];

  useLayoutEffect(() => {
    if (!drawer) return;
    const button = trigger.current;
    closeDrawer.current?.focus();
    const resize = () => { if (window.innerWidth > 920) setDrawer(false); };
    window.addEventListener('resize', resize);
    return () => { window.removeEventListener('resize', resize); button?.focus(); };
  }, [drawer]);
  useEffect(() => {
    function keyboard(event: KeyboardEvent) {
      if (event.defaultPrevented || document.querySelector('[aria-modal="true"]:not([data-testid="mobile-nav-drawer"])')) return;
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        search();
      } else if (drawer && event.key === 'Escape') setDrawer(false);
    }
    window.addEventListener('keydown', keyboard);
    return () => window.removeEventListener('keydown', keyboard);
  }, [drawer]);

  function openConversation(sessionId: string) {
    leaveNav();
    navigate(nav.ask.path, { state: { chatSelection: sessionId } });
  }
  function switchTo(project: ProjectItem) {
    close();
    if (project.project_id === route.projectId) return;
    const targets = navigation(session, project);
    const sameView = targets.all.filter(item => item.view === route.view);
    const next = sameView.find(item => item.subView === route.subView) ?? sameView[0] ?? targets.ask ?? targets.all[0];
    navigate(next?.path ?? buildWorkbenchPath({ projectId: project.project_id, view: 'ask' }));
  }

  function renderLink(item: Destination, sidebar=false) {
    const isProjectsTab = new URLSearchParams(location.search).get('tab') === 'projects';
    const selected = !route.isUnknownPath && item.view === route.view && (item.view === 'governance'
      ? item.path.endsWith('?tab=projects') === isProjectsTab
      : item.subView === effectiveSubView || (item.view === 'distillation' && item.subView === 'all' && sidebar && effectiveSubView !== 'coldstart') || (item.subView === 'semantics' && effectiveSubView === 'mapping'));
    return <Link key={item.path} className="workbench-nav" to={item.path} onClick={leaveNav}
      aria-current={selected ? 'page' : undefined}>{item.label}
      {sidebar && item.view === 'distillation' && item.subView === 'all' && !!pendingReviews &&
        <span aria-hidden="true" className="ml-auto rounded-full bg-[var(--warm)] px-2 py-0.5 text-xs font-semibold tabular-nums text-[var(--warning)]">{pendingReviews}</span>}
    </Link>;
  }
  const avatar = <span className="grid size-[34px] shrink-0 place-items-center rounded-full bg-[var(--tint)] font-semibold text-[var(--accent)]">{display?.[0]}</span>;
  const account = <>
    {avatar}
    <span className="min-w-0 flex-1"><strong className="block truncate text-[var(--ink)]">{display}</strong>
      <small className="block truncate">{user.role_name || user.role_id}</small></span>
    {settings && <Settings2 size={16} className="shrink-0 text-[var(--muted)]" aria-hidden="true" />}
  </>;
  function sidebar(mobile: boolean) {
    return <div className="flex h-full min-h-0 flex-col bg-[var(--rail)]">
      <div className="flex h-[63px] shrink-0 items-center justify-between px-4">
        <Link className="flex items-center gap-2 text-[20px] font-bold tracking-[-0.8px]" to={nav.ask?.path ?? '/'} onClick={leaveNav}>
          <span className="wb-brand-mark" aria-hidden="true"><Layers3 size={18} strokeWidth={2.5} /></span><span>Semantica</span></Link>
        {mobile ? <IconButton ref={closeDrawer} label="关闭导航抽屉" onClick={() => setDrawer(false)}><X size={18} /></IconButton>
          : <IconButton size="sm" ref={desktopToggle} label="收起侧栏" onClick={toggleSidebar}><PanelLeftClose size={18} /></IconButton>}
      </div>
      {nav.ask && activeProject?.status === 'active' && <Link to={nav.ask.path}
        className="wb-btn wb-btn-primary mx-3 mb-2 min-h-[40px] text-[14px]"
        state={{ chatSelection: null }} onClick={leaveNav}><Plus size={17} />新建问数</Link>}
      <nav aria-label="主导航" className="min-h-0 flex-1 overflow-y-auto px-3 pb-5">
        <button className="workbench-nav workbench-search" onClick={search} aria-keyshortcuts="Control+k Meta+k">
          <Search size={16} />搜索<kbd className="ml-auto text-xs">Ctrl K</kbd></button>
        {canReturn && route.view !== 'ask' && <Link to={nav.ask?.path ?? '/'} onClick={leaveNav} className="workbench-nav">
          <MessageSquare size={16} />返回问数</Link>}
        {nav.sidebarGroups.length > 0 && <>
          <button className="mt-3 flex w-full items-center justify-between border-t border-[var(--line)] px-2.5 pb-2 pt-4 text-[12px] font-semibold tracking-wide text-[var(--muted)]"
            onClick={toggleExpanded} aria-expanded={expanded}>项目工作台
            {expanded ? <ChevronDown size={15} /> : <ChevronRight size={15} />}</button>
          {expanded && nav.sidebarGroups.map(group => {
            const first = group.items[0];
            const Icon = icons[first.view];
            const open = openGroups.has(first.view);
            if (group.label === first.label && group.items.length === 1) return <Link key={first.path}
              to={first.path} className="workbench-nav" onClick={leaveNav} aria-current={currentGroup === group ? 'page' : undefined}>
              <Icon size={16} />{group.label}</Link>;
            return <div key={group.label}>
              <button className="workbench-nav font-medium" aria-expanded={open} onClick={() => toggleGroup(first.view)}>
                <Icon size={16} />{group.label}{open ? <ChevronDown size={14} className="ml-auto" /> : <ChevronRight size={14} className="ml-auto" />}
              </button>
              {open && <div className="ml-4 border-l border-[var(--line)] pl-2">{group.items.map(item=>renderLink(item,true))}</div>}
            </div>;
          })}
        </>}
        {canList && <div data-testid="sidebar-session-context" className="mt-4 border-t border-[var(--line)] pt-4">
          <SessionHistory open={openConversation} />
        </div>}
      </nav>
      <footer className="mx-2 mb-2 flex shrink-0 items-center gap-1 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-1 shadow-surface-sm">
        <span className="sr-only">{user.auth_method === 'password' ? '账号密码登录' : '钉钉登录'}</span>
        {settings ? <Link className="workbench-nav min-w-0 flex-1 px-1" title="打开个人设置" aria-label="个人设置" to={settings.path} onClick={leaveNav}>{account}</Link>
          : <div className="workbench-nav min-w-0 flex-1 px-1">{account}</div>}
        <button data-testid="btn-logout" className="rounded-lg p-2 text-[var(--muted)] hover:bg-[var(--hover)]" aria-label="退出登录" title="退出登录" onClick={onLogout}>
          <LogOut size={16} />
        </button>
      </footer>
    </div>;
  }

  return <div className="flex h-dvh w-full">
    {collapsed ? <aside data-testid="desktop-sidebar-collapsed" className="workbench-desktop flex w-[56px] shrink-0 flex-col items-center gap-3 border-r border-[var(--line)] bg-[var(--rail)] py-3">
      <IconButton ref={desktopToggle} label="展开侧栏" onClick={toggleSidebar}><PanelLeftOpen size={18} /></IconButton>
      {nav.ask && activeProject?.status === 'active' && <Link to={nav.ask.path} state={{ chatSelection: null }}
        className="wb-btn wb-btn-primary size-[36px] p-0" aria-label="新建问数" title="新建问数"><Plus size={18} /></Link>}
      <IconButton label="搜索" title="搜索 Ctrl K" aria-keyshortcuts="Control+k Meta+k" onClick={search}><Search size={18} /></IconButton>
      <div className="mt-auto">{settings ? <Link className="block rounded-full" aria-label="个人设置" title="打开个人设置" to={settings.path}>{avatar}</Link> : avatar}</div>
    </aside> : <aside data-testid="desktop-sidebar" className="workbench-rail workbench-desktop shrink-0 border-r border-[var(--line)]">{sidebar(false)}</aside>}
    {drawer && <div className="fixed inset-0 z-40 bg-black/40" onClick={e => { if (e.target === e.currentTarget) setDrawer(false); }}>
      <aside role="dialog" aria-label="工作台导航" aria-modal="true" data-testid="mobile-nav-drawer"
        className="h-full w-[260px] max-w-[85vw]" onKeyDown={e => { if (e.key === 'Tab') trapTabFocus(e.currentTarget, e); }}>
        {sidebar(true)}
      </aside>
    </div>}
    <div className="flex min-w-0 flex-1 flex-col">
      <header className="workbench-top flex shrink-0 items-center border-b border-[var(--line)]">
        <button className="workbench-mobile" ref={trigger} aria-label="打开导航抽屉" onClick={() => setDrawer(true)}><PanelLeft size={18} /></button>
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <button className="workbench-project flex min-w-0 max-w-full items-center gap-2 font-semibold"
            data-testid="header-project-context" aria-haspopup="dialog" title={activeProject?.name ?? route.projectId ?? '选择项目'}
            onClick={() => { setProjectFilter(''); setDialog('projects'); }}>
            {projectState && <span className={`size-2 shrink-0 rounded-full ${projectState[2]}`} title={projectState[0]}><span className="sr-only">{projectState[0]}</span></span>}
            <span className="truncate">{activeProject?.name ?? route.projectId ?? '选择项目'}</span>
            {activeProject && <small className="shrink-0 text-[var(--muted)]">{projectType(activeProject)}<span className="sr-only"> · {activeProject.project_id}</span></small>}
            <ChevronDown className="shrink-0" size={15} />
          </button>
          <span className="workbench-crumb truncate text-sm text-[var(--muted)]" data-testid="header-session-pill">/　{crumb}</span>
        </div>
        {route.view === 'ask' && canList && chat.current && <div className="flex shrink-0 items-center border-r border-[var(--line)] pr-1 sm:pr-3">
        {chat.runs.turns.length > 0 && <button aria-label="查看依据" aria-pressed={!!chat.evidence} onClick={event=>{
          if (chat.evidence) chat.closeEvidence(event.currentTarget);
          else chat.setEvidence({runId:chat.runs.turns[chat.runs.turns.length-1].run_id, trigger:event.currentTarget});
        }}><BookOpen size={17} /></button>}
        <ShareMessage key={chat.current.session_id} />
        </div>}
        <div className="flex shrink-0 items-center sm:gap-1">
        <button data-testid="btn-version-status" aria-label="查看版本与就绪状态" onClick={() => setDialog('status')}><Activity size={17} /></button>
        <button aria-label={theme === 'light' ? '深色' : '浅色'} aria-pressed={theme === 'dark'} title={theme === 'light' ? '切换深色模式' : '切换浅色模式'}
          onClick={() => setTheme(theme === 'light' ? 'dark' : 'light')}>
          {theme === 'light' ? <Moon size={17} /> : <Sun size={17} />}
        </button>
        <button className="relative" aria-label="我的待办" title={pendingReviews ? `有 ${pendingReviews} 条知识待办` : '我的待办'} aria-haspopup="dialog" onClick={event => { event.currentTarget.focus(); setDialog('tasks'); }}><Bell size={18} />{!!pendingReviews &&
          <span aria-hidden="true" className="absolute right-1 top-1 size-2 rounded-full bg-[var(--danger)] ring-2 ring-[var(--paper)]"/>}</button>
        </div>
      </header>
      {(outage || comparison.status === 'mismatch') && <div role="status" data-testid="system-alert-banner"
        className="flex items-center justify-between gap-2 bg-[var(--tint2)] px-4 py-2 text-sm text-[var(--warning)]">
        <span>{outage ? `后端依赖未就绪 ${ready?.detail || readinessState?.message || ''}` : comparison.reason}
          {readinessState?.requestId && ` request_id=${readinessState.requestId}`}</span>
        <button className="shrink-0 underline" disabled={isRefreshingStatus} onClick={onRefreshStatus}>重试检查</button>
      </div>}
      <main className="workbench-page min-h-0 min-w-0 flex-1 overflow-auto"><ReviewSummary.Provider value={summary}>{children}</ReviewSummary.Provider></main>
    </div>
    <AccessibleModal open={dialog === 'projects'} title="切换项目" onClose={close}>
      <div data-testid="project-switcher-menu">
        {projects.length >= 5 && <input type="search" data-initial-focus className="wb-field mb-3 py-2"
          aria-label="筛选项目" placeholder="搜索项目名称或项目 ID" value={projectFilter} onChange={event => setProjectFilter(event.target.value)} />}
        {filteredProjects.map(p => {
          const selected = activeProject?.project_id === p.project_id;
          const status = projectStates[p.status];
          return <button className="workbench-nav" key={p.project_id} data-testid={`project-option-${p.project_id}`}
            aria-current={selected ? 'page' : undefined} onClick={() => switchTo(p)}>
            <span className="min-w-0 flex-1">{p.name}<span className="block font-mono text-[12px] text-[var(--muted)]">{p.project_id}</span></span>
            <StatusBadge tone="neutral">{projectType(p)}</StatusBadge>
            {status && <StatusBadge dot tone={status[1]}>{status[0]}</StatusBadge>}
            {selected && <Check size={16} aria-hidden className="shrink-0" />}
          </button>;
        })}
        {!!projects.length && !filteredProjects.length && <RequestStateView state={{ kind: 'filtered-empty', onClear: () => setProjectFilter('') }} />}
        {!projects.length && <p>暂无可选项目，请联系管理员分配权限。</p>}
      </div>
    </AccessibleModal>
    <AccessibleModal open={dialog === 'search'} title="搜索" onClose={close}>
      <input data-initial-focus type="search" className="wb-field mb-2 p-3"
        aria-label="搜索入口和近期对话" placeholder="搜索入口和近期对话" value={query} onChange={e => setQuery(e.target.value)} />
      {results.map(item=>renderLink(item))}
      {conversations.map(row => <button className="workbench-nav" key={row.session_id} disabled={chat.pending}
        onClick={() => openConversation(row.session_id)}>{row.title}</button>)}
      {!results.length && !conversations.length && <RequestStateView state={{ kind: 'filtered-empty', onClear: () => setQuery('') }} />}
    </AccessibleModal>
    {dialog === 'tasks' && (unresolved ? <AccessibleModal open title="我的待办" onClose={close}>
      <RequestStateView state={{ kind: 'empty', title: '请先选择所属项目', description: '项目确认后可查看待办。' }} />
    </AccessibleModal> : <WorkbenchTasks key={JSON.stringify([session.session_id, user.user_id, activeProject?.project_id,
      activeProject?.status, activeProject?.type, !!nav.ask, session.credential_status?.dtb_dev_key_bound])}
      session={session} project={activeProject} close={close} />)}
    <AccessibleModal open={dialog === 'status'} title="工作台版本与就绪核验" onClose={close} testId="version-status-dialog"
      footer={<Button variant="primary" onClick={onRefreshStatus} loading={isRefreshingStatus}>刷新核验</Button>}>
      <dl className="grid grid-cols-2 gap-3 text-sm">
        <dt>后端构建标识</dt><dd>{api?.build_id ?? '未知'}</dd>
        <dt>浏览器构建标识</dt><dd>{clientBuild?.build_id ?? '未注入'}</dd>
        <dt>浏览器静态资源哈希</dt><dd>{clientBuild?.bundle_hash ?? '未注入'}</dd>
        <dt>Alembic 迁移版本</dt><dd>{ready?.migration_head ?? api?.migration_head ?? '未知'}</dd>
        <dt>前后端一致性</dt><dd>{comparison.status === 'aligned' ? '前后端版本一致' : comparison.reason}</dd>
        <dt>数据库就绪</dt><dd>{ready?.ready ? '依赖就绪' : ready?.detail ?? readinessState?.message ?? '未知'}</dd>
        <dt>request_id</dt><dd>{versionState?.requestId} {readinessState?.requestId}</dd>
      </dl>
    </AccessibleModal>
  </div>;
}
