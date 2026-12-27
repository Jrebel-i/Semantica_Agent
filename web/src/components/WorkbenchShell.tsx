import {
  Activity, Bell, BookOpen, ChevronDown, ChevronRight, ClipboardCheck, DatabaseZap, Layers3, LogOut,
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
import { WorkbenchTasks } from './WorkbenchTasks';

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

export function WorkbenchShell({ route, session, projects, activeProject, clientBuild, versionState,
  readinessState, isRefreshingStatus, onRefreshStatus, onLogout, children }: WorkbenchShellProps) {
  const { theme, setTheme } = useTheme();
  const navigate = useNavigate();
  const location = useLocation();
  const [collapsed, setCollapsed] = useState(false);
  const desktopToggle = useRef<HTMLButtonElement>(null);
  const moveFocus = useRef(false);
  function toggleSidebar() {
    moveFocus.current = true;
    setCollapsed(value => !value);
  }
  useLayoutEffect(() => {
    if (moveFocus.current) desktopToggle.current?.focus();
    moveFocus.current = false;
  }, [collapsed]);
  const [drawer, setDrawer] = useState(false);
  const [expanded, setExpanded] = useState(true);
  const [dialog, setDialog] = useState<'search' | 'tasks' | 'projects' | 'status' | null>(null);
  const [query, setQuery] = useState('');
  const trigger = useRef<HTMLButtonElement>(null);
  const closeDrawer = useRef<HTMLButtonElement>(null);
  const chat = useChatSessions();
  const unresolved = !!route.projectId && !activeProject;
  const nav = navigation(unresolved ? null : session, activeProject);
  const settings = unresolved ? navigation(session, null).settings : nav.settings;
  const user = session.user;
  const display = user.display_name || user.username;
  const view = getViewDefinition(route.view);
  const currentGroup = nav.groups.find(group => group.items.some(item => item.view === route.view));
  const [openGroup, setOpenGroup] = useState(currentGroup?.label);
  const canList = Boolean(nav.ask && chat.shareId === null && !route.isUnknownPath);
  const canReturn = nav.ask || (!activeProject && canAccessView(session, 'ask', null));
  const sessions = canList && !chat.runs.blocked && !chat.historyError ? chat.history?.items ?? [] : [];
  const sessionName = chat.shareId !== null ? '只读分享' : canList && !chat.runs.blocked && chat.current ? chat.current.title : '问数空间';
  const crumb = route.view === 'ask' ? sessionName : currentGroup?.label ?? view.label;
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

  useEffect(() => setOpenGroup(currentGroup?.label), [currentGroup?.label]);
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
    const selected = item.view === route.view && (item.view === 'governance'
      ? item.path.endsWith('?tab=projects') === isProjectsTab
      : item.subView === route.subView || (item.view === 'distillation' && item.subView === 'all' && sidebar && route.subView !== 'coldstart') || (item.subView === 'semantics' && route.subView === 'mapping'));
    return <Link key={item.path} className="workbench-nav" to={item.path} onClick={leaveNav}
      aria-current={selected ? 'page' : undefined}>{item.label}</Link>;
  }
  const account = <>
    <span className="grid h-8 w-8 shrink-0 place-items-center rounded-full bg-[var(--tint)] font-semibold text-[var(--accent)]">{display?.[0]}</span>
    <span className="min-w-0 flex-1"><strong className="block truncate text-[var(--ink)]">{display}</strong>
      <small className="block truncate">{user.role_name || user.role_id}</small></span>
    {settings && <Settings2 size={16} className="shrink-0 text-[var(--muted)]" aria-hidden="true" />}
  </>;
  function sidebar(mobile: boolean) {
    return <div className="flex h-full min-h-0 flex-col bg-[var(--rail)]">
      <div className="flex h-[63px] shrink-0 items-center justify-between px-4">
        <Link className="flex items-center gap-2 text-[20px] font-bold tracking-[-0.8px]" to={nav.ask?.path ?? '/'} onClick={leaveNav}>
          <span className="wb-brand-mark" aria-hidden="true"><Layers3 size={18} strokeWidth={2.5} /></span><span>Semantica</span></Link>
        {mobile ? <button ref={closeDrawer} aria-label="关闭导航抽屉" onClick={() => setDrawer(false)}><X size={18} /></button>
          : <button ref={desktopToggle} aria-label="收起侧栏" onClick={toggleSidebar}><PanelLeftClose size={18} /></button>}
      </div>
      {nav.ask && activeProject?.status === 'active' && <Link to={nav.ask.path}
        className="mx-3 mb-2 flex items-center justify-center gap-2 rounded-lg bg-[var(--primary)] py-2.5 text-sm font-medium text-white hover:bg-[var(--primary-hover)]"
        state={{ chatSelection: null }} onClick={leaveNav}><Plus size={17} />新建问数</Link>}
      <nav aria-label="主导航" className="min-h-0 flex-1 overflow-y-auto px-3 pb-5">
        <button className="workbench-nav" onClick={search} aria-keyshortcuts="Control+k Meta+k">
          <Search size={16} />搜索<kbd className="ml-auto text-xs">Ctrl K</kbd></button>
        {canReturn && route.view !== 'ask' && <Link to={nav.ask?.path ?? '/'} onClick={leaveNav} className="workbench-nav">
          <MessageSquare size={16} />返回问数</Link>}
        {nav.sidebarGroups.length > 0 && <>
          <button className="mt-4 flex w-full items-center justify-between px-2.5 py-2 text-xs text-[var(--muted)]"
            onClick={() => setExpanded(!expanded)} aria-expanded={expanded}>项目工作台
            {expanded ? <ChevronDown size={15} /> : <ChevronRight size={15} />}</button>
          {expanded && nav.sidebarGroups.map(group => {
            const first = group.items[0];
            const Icon = icons[first.view];
            const open = group.label === openGroup;
            if (group.label === first.label && group.items.length === 1) return <Link key={first.path}
              to={first.path} className="workbench-nav" onClick={leaveNav} aria-current={currentGroup === group ? 'page' : undefined}>
              <Icon size={16} />{group.label}</Link>;
            return <div key={group.label}>
              <button className="workbench-nav" aria-expanded={open} onClick={() => setOpenGroup(open ? undefined : group.label)}>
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
      <footer className="flex shrink-0 items-center gap-1 border-t border-[var(--line)] p-3">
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
    {!collapsed && <aside data-testid="desktop-sidebar" className="workbench-rail workbench-desktop shrink-0 border-r border-[var(--line)]">{sidebar(false)}</aside>}
    {drawer && <div className="fixed inset-0 z-40 bg-black/40" onClick={e => { if (e.target === e.currentTarget) setDrawer(false); }}>
      <aside role="dialog" aria-label="工作台导航" aria-modal="true" data-testid="mobile-nav-drawer"
        className="h-full w-[260px] max-w-[85vw]" onKeyDown={e => { if (e.key === 'Tab') trapTabFocus(e.currentTarget, e); }}>
        {sidebar(true)}
      </aside>
    </div>}
    <div className="flex min-w-0 flex-1 flex-col">
      <header className="workbench-top flex shrink-0 items-center border-b border-[var(--line)]">
        <button className="workbench-mobile" ref={trigger} aria-label="打开导航抽屉" onClick={() => setDrawer(true)}><PanelLeft size={18} /></button>
        {collapsed && <button ref={desktopToggle} className="workbench-desktop" aria-label="展开侧栏" onClick={toggleSidebar}><PanelLeftOpen size={18} /></button>}
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <button className="flex min-w-0 max-w-full items-center gap-2 font-semibold" style={{ flexShrink: 1 }}
            data-testid="header-project-context" aria-haspopup="dialog" title={activeProject?.name ?? route.projectId ?? '选择项目'} onClick={() => setDialog('projects')}>
            <span className="h-2 w-2 shrink-0 rounded-full bg-[var(--accent)]" />
            <span className="truncate">{activeProject?.name ?? route.projectId ?? '选择项目'}</span>
            {activeProject && <small className="shrink-0 text-[var(--muted)]">{projectType(activeProject)}<span className="sr-only"> · {activeProject.project_id}</span></small>}
            <ChevronDown className="shrink-0" size={15} />
          </button>
          <span className="workbench-crumb truncate text-sm text-[var(--muted)]" data-testid="header-session-pill">/　{crumb}</span>
        </div>
        {route.view === 'ask' && canList && chat.current && chat.runs.turns.length > 0 && <button aria-label="查看依据" aria-pressed={!!chat.evidence} onClick={event=>{
          if (chat.evidence) chat.closeEvidence(event.currentTarget);
          else chat.setEvidence({runId:chat.runs.turns[chat.runs.turns.length-1].run_id, trigger:event.currentTarget});
        }}><BookOpen size={17} /></button>}
        {route.view === 'ask' && canList && chat.current && <ShareMessage key={chat.current.session_id} />}
        <button data-testid="btn-version-status" aria-label="查看版本与就绪状态" onClick={() => setDialog('status')}><Activity size={17} /></button>
        <button aria-label={theme === 'light' ? '深色' : '浅色'} aria-pressed={theme === 'dark'} title={theme === 'light' ? '切换深色模式' : '切换浅色模式'}
          onClick={() => setTheme(theme === 'light' ? 'dark' : 'light')}>
          {theme === 'light' ? <Moon size={17} /> : <Sun size={17} />}
        </button>
        <button aria-label="我的待办" aria-haspopup="dialog" onClick={event => { event.currentTarget.focus(); setDialog('tasks'); }}><Bell size={18} /></button>
      </header>
      {(outage || comparison.status === 'mismatch') && <div role="status" data-testid="system-alert-banner"
        className="flex items-center justify-between gap-2 bg-[var(--tint2)] px-4 py-2 text-sm text-[var(--warning)]">
        <span>{outage ? `后端依赖未就绪 ${ready?.detail || readinessState?.message || ''}` : comparison.reason}
          {readinessState?.requestId && ` request_id=${readinessState.requestId}`}</span>
        <button className="shrink-0 underline" disabled={isRefreshingStatus} onClick={onRefreshStatus}>重试检查</button>
      </div>}
      <main className="workbench-page min-h-0 min-w-0 flex-1 overflow-auto">{children}</main>
    </div>
    <AccessibleModal open={dialog === 'projects'} title="切换项目" onClose={close}>
      <div data-testid="project-switcher-menu">
        {dialog === 'projects' && projects.map(p => <button className="workbench-nav" key={p.project_id} data-testid={`project-option-${p.project_id}`}
          aria-current={activeProject?.project_id === p.project_id ? 'page' : undefined} onClick={() => switchTo(p)}>
          <span className="min-w-0 flex-1">{p.name} · {p.project_id}</span><small>{projectType(p)}</small>
        </button>)}
        {!projects.length && <p>暂无可选项目，请联系管理员分配权限。</p>}
      </div>
    </AccessibleModal>
    <AccessibleModal open={dialog === 'search'} title="搜索" onClose={close}>
      <input data-initial-focus type="search" className="mb-2 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-3"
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
    <AccessibleModal open={dialog === 'status'} title="工作台版本与就绪核验" onClose={close} testId="version-status-dialog">
      <dl className="grid grid-cols-2 gap-3 text-sm">
        <dt>后端构建标识</dt><dd>{api?.build_id ?? '未知'}</dd>
        <dt>浏览器构建标识</dt><dd>{clientBuild?.build_id ?? '未注入'}</dd>
        <dt>浏览器静态资源哈希</dt><dd>{clientBuild?.bundle_hash ?? '未注入'}</dd>
        <dt>Alembic 迁移版本</dt><dd>{ready?.migration_head ?? api?.migration_head ?? '未知'}</dd>
        <dt>前后端一致性</dt><dd>{comparison.status === 'aligned' ? '前后端版本一致' : comparison.reason}</dd>
        <dt>数据库就绪</dt><dd>{ready?.ready ? '依赖就绪' : ready?.detail ?? readinessState?.message ?? '未知'}</dd>
        <dt>request_id</dt><dd>{versionState?.requestId} {readinessState?.requestId}</dd>
      </dl>
      <button className="mt-4 rounded-lg bg-[var(--primary)] px-4 py-2 text-white" onClick={onRefreshStatus} disabled={isRefreshingStatus}>刷新核验</button>
    </AccessibleModal>
  </div>;
}
