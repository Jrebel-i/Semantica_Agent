import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createBrowserRouter, Navigate, RouterProvider, useLocation, useNavigate } from 'react-router-dom';
import { DingTalkCallbackPage } from './components/DingTalkCallbackPage';
import { LoginPage } from './components/LoginPage';
import { ChatSessions } from './components/ChatSessions';
import { RequestStateView, type RequestViewState } from './components/RequestStateView';
import { ThemeProvider } from './components/ThemeProvider';
import { UnsavedChanges } from './components/UnsavedChanges';
import { WorkbenchShell } from './components/WorkbenchShell';
import { WorkbenchView } from './components/WorkbenchView';
import {
  AUTH_TOKEN_STORAGE_KEY, RECHECK_ACCESS_EVENT, clearStoredAccessToken, getStoredAccessToken,
  invalidateWorkbenchRequests, RequestGenerationGuard,
} from './lib/apiClient';
import { fetchCurrentSession, logoutCurrentSession, type SessionData } from './lib/authApi';
import { listProjects, type ProjectItem } from './lib/projectsApi';
import { getEffectivePermissions, isPlatformAdmin } from './lib/rbac';
import { buildWorkbenchPath, chatShareId, parseWorkbenchPath, sanitizeWorkbenchSearch } from './lib/routes';
import { canOpen } from './lib/workbenchNavigation';
import {
  fetchSystemReadiness, fetchSystemVersion, readClientBuildMeta,
  type ReadinessData, type SystemResult, type VersionData,
} from './lib/systemApi';

type Notice = { code: string; message: string; requestId: string | null };

function returnPath(path?: string | null) {
  if (!path?.startsWith('/') || path.startsWith('//') || path.includes('\\')) return '/';
  const url = new URL(path, window.location.origin);
  if (url.origin !== window.location.origin || url.pathname.startsWith('/login')) return '/';
  return url.pathname + sanitizeWorkbenchSearch(url.search);
}

function identityScope(session: SessionData) {
  const grants = (session.authorized_projects ?? []).map(p => [p.project_id,
    Array.isArray(p.effective_permissions) ? p.effective_permissions.map(String).sort() : []]);
  return JSON.stringify([session.session_id, session.user.user_id, session.user.status, [...session.user.permissions].sort(), grants.sort()]);
}

function WorkbenchRouterContent() {
  const location = useLocation();
  const navigate = useNavigate();
  const callback = location.pathname === '/login/callback';
  const safePath = location.pathname + sanitizeWorkbenchSearch(location.search);
  const from = returnPath((location.state as { from?: string } | null)?.from);
  const clientBuild = useMemo(() => readClientBuildMeta(), []);
  const [versionState, setVersion] = useState<SystemResult<VersionData> | null>(null);
  const [readinessState, setReadiness] = useState<SystemResult<ReadinessData> | null>(null);
  const [isRefreshingStatus, setRefreshing] = useState(false);
  const [session, setSession] = useState<SessionData | null>(null);
  const [checking, setChecking] = useState(() => !callback && !!getStoredAccessToken());
  const [expiredNotice, setNotice] = useState<Notice | null>(null);
  const [failure, setFailure] = useState<RequestViewState | null>(null);
  const checks = useRef(new RequestGenerationGuard());
  const status = useRef(new RequestGenerationGuard());
  const currentPath = useRef(safePath);
  currentPath.current = safePath;

  const refreshStatus = useCallback(async () => {
    const { signal } = status.current.next();
    setRefreshing(true);
    const [version, readiness] = await Promise.all([fetchSystemVersion(signal), fetchSystemReadiness(signal)]);
    if (signal.aborted) return;
    setVersion(version);
    setReadiness(readiness);
    setRefreshing(false);
  }, []);
  useEffect(() => {
    void refreshStatus();
    return () => status.current.abort();
  }, [refreshStatus]);

  const unauthorized = useCallback((info: Notice) => {
    checks.current.abort();
    clearStoredAccessToken();
    setSession(null);
    setFailure(null);
    setChecking(false);
    setNotice(info);
    navigate('/login', { replace: true, state: { from: currentPath.current } });
  }, [navigate]);

  const checkSession = useCallback(async (accessOnly = false) => {
    const { signal } = checks.current.next();
    if (!getStoredAccessToken()) {
      setSession(null);
      setChecking(false);
      return;
    }
    const res = await fetchCurrentSession(signal);
    if (signal.aborted || res.aborted) return;
    setChecking(false);
    if (res.ok && res.data?.user) {
      const updated = res.data;
      setSession(current => accessOnly && current && identityScope(current) === identityScope(updated) ? current : updated);
      setNotice(null);
      setFailure(null);
    } else if (res.kind === 'unauthorized' || res.kind === 'forbidden') unauthorized(res);
    else setFailure({ kind: 'error', message: res.message, requestId: res.requestId });
  }, [unauthorized]);

  const refreshSession = useCallback(() => checkSession(), [checkSession]);
  useLayoutEffect(() => {
    if (callback) {
      setChecking(false);
      return;
    }
    void refreshSession();
    return () => checks.current.abort();
  }, [callback, refreshSession]);

  const accessCheck = useRef<Promise<void> | null>(null);
  useEffect(() => {
    if (!session || callback) return;
    const recheck = () => { if (!document.hidden) void refreshSession(); };
    const denied = (event: Event) => {
      const detail = (event as CustomEvent<Notice & { status: number }>).detail;
      if (detail?.status === 401) return unauthorized(detail);
      // A denied operation alone does not prove that the session lost its grants.
      accessCheck.current ??= checkSession(true).finally(() => { accessCheck.current = null; });
    };
    window.addEventListener('focus', recheck);
    window.addEventListener(RECHECK_ACCESS_EVENT, denied);
    document.addEventListener('visibilitychange', recheck);
    return () => {
      window.removeEventListener('focus', recheck);
      window.removeEventListener(RECHECK_ACCESS_EVENT, denied);
      document.removeEventListener('visibilitychange', recheck);
    };
  }, [callback, session, refreshSession, checkSession, unauthorized]);

  useLayoutEffect(() => {
    if (callback) return;
    if (!checking && !session && !failure && location.pathname !== '/login') {
      navigate('/login', { replace: true, state: { from: safePath } });
    } else if (session && location.pathname === '/login') navigate(from, { replace: true });
    else if (safePath !== location.pathname + location.search + location.hash) {
      navigate(safePath, { replace: true, state: location.state });
    }
  }, [callback, checking, session, failure, location, navigate, safePath, from]);

  function logout() {
    checks.current.abort();
    setSession(null);
    setChecking(true);
    setFailure(null);
    setNotice(null);
    void logoutCurrentSession().then(res => {
      if (res.aborted) return;
      setChecking(false);
      if (!res.ok) setNotice(res);
      navigate('/login', { replace: true });
    });
  }

  if (callback) return <DingTalkCallbackPage search={location.search}
    onAuthenticated={(loggedIn, target) => {
      setSession(loggedIn); setNotice(null); setFailure(null);
      navigate(returnPath(target), { replace: true });
    }} onReturnToLogin={() => navigate('/login', { replace: true })} />;
  if (checking) return <RequestStateView state={{ kind: 'loading', label: '正在核对登录会话…' }} />;
  if (!session && failure) return <RequestStateView state={{ ...failure, onRetry: refreshSession, onBack: logout }} />;
  if (!session || location.pathname === '/login') return <LoginPage clientBuild={clientBuild}
    apiVersion={versionState?.data ?? null} expiredNotice={expiredNotice} returnTo={from}
    onAuthenticated={() => { setChecking(true); void refreshSession(); }} />;
  if (session.user.status !== 'active') return <RequestStateView state={{ kind: 'forbidden',
    message: session.user.status === 'pending' ? '等待管理员准入审批，获批后请重试。' : '准入已撤销，请联系管理员。',
    onRetry: refreshSession, onBack: logout }} />;

  const identity = JSON.stringify([session.session_id, session.user.user_id, session.user.status]);
  return <Workspace key={identity} session={session} onRefreshSession={refreshSession} onUnauthorized={unauthorized}
    onLogout={logout} clientBuild={clientBuild} versionState={versionState} readinessState={readinessState}
    isRefreshingStatus={isRefreshingStatus} onRefreshStatus={refreshStatus} failure={failure} />;
}

type WorkspaceProps = Pick<React.ComponentProps<typeof WorkbenchShell>, 'session' | 'onLogout' | 'clientBuild' |
  'versionState' | 'readinessState' | 'isRefreshingStatus' | 'onRefreshStatus'> & {
    onRefreshSession: () => Promise<void>;
    onUnauthorized: (info: Notice) => void;
    failure: RequestViewState | null;
  };

function Workspace({ onRefreshSession, onUnauthorized, failure, ...props }: WorkspaceProps) {
  const { session } = props;
  const location = useLocation();
  const route = parseWorkbenchPath(location.pathname);
  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<(Notice & { isForbidden: boolean }) | null>(null);
  const guard = useRef(new RequestGenerationGuard());
  // Every entry, including A → B → A, must receive its own successful project snapshot.
  const target = useMemo(() => ({ projectId: route.projectId }), [route.projectId]);
  const [verified, setVerified] = useState<typeof target>();
  const refresh = useCallback(async () => {
    const { signal, generation } = guard.current.next();
    setLoading(true);
    setError(null);
    const res = await listProjects(signal);
    if (!guard.current.isCurrent(generation) || res.aborted) return;
    setLoading(false);
    if (res.kind === 'unauthorized') return onUnauthorized(res);
    if (res.ok && Array.isArray(res.data?.items)) {
      setVerified(target);
      setProjects(res.data.items.filter(p => isPlatformAdmin(session) || getEffectivePermissions(session, p.project_id).length));
    } else {
      if (res.kind === 'forbidden') setProjects([]);
      setError({ code: res.code, message: res.message, requestId: res.requestId, isForbidden: res.kind === 'forbidden' });
    }
  }, [session, onUnauthorized, target]);
  useLayoutEffect(() => {
    void refresh();
    return () => guard.current.abort();
  }, [refresh, route.projectId]);

  const activeProject = verified === target ? projects.find(p => p.project_id === target.projectId) ?? null : null;
  useLayoutEffect(() => () => invalidateWorkbenchRequests(), [route.projectId, activeProject?.status, activeProject?.type]);
  const shareId = route.view === 'ask' ? chatShareId(location.search) : null;
  const canAsk = canOpen(session, activeProject, 'ask');
  const listEnabled = shareId === null && !route.isUnknownPath && canAsk;
  const routePermissions = JSON.stringify(
    [...(route.projectId ? getEffectivePermissions(session, route.projectId) : session.user.permissions)].sort(),
  );
  const scope = JSON.stringify([session.user.user_id, session.session_id, route.projectId, canAsk]);
  if (route.view === 'ask' && !route.projectId && !projects.length && loading) {
    return <RequestStateView state={{ kind: 'loading', label: '正在读取项目…' }} />;
  }
  if (!route.projectId && !route.isUnknownPath && route.view === 'ask' && shareId === null &&
      projects.length === 1 && projects[0].status === 'active' && canOpen(session, projects[0], 'ask')) {
    return <Navigate replace to={buildWorkbenchPath({ projectId: projects[0].project_id, view: 'ask' })} />;
  }
  const shared = { ...props, route, projects, activeProject };
  return <UnsavedChanges key={JSON.stringify([scope, routePermissions, shareId, activeProject?.status, activeProject?.type])}>
    <ChatSessions scope={scope} projectName={activeProject?.name} writable={activeProject?.status==='active'} shareId={shareId} projectId={canAsk ? route.projectId : null}
      listEnabled={listEnabled} activeEnabled={listEnabled && route.view === 'ask'} onUnauthorized={onUnauthorized}>
      <WorkbenchShell {...shared}>
        {failure && <RequestStateView state={{ ...failure, onRetry: onRefreshSession }} />}
        {error && (route.view !== 'governance' || verified !== target) && <RequestStateView state={{ ...error,
          kind: error.isForbidden ? 'forbidden' : 'error', onRetry: refresh }} />}
        {route.projectId && verified !== target ? (!error && <RequestStateView state={{ kind: 'loading', label: '正在核验项目…' }} />) :
          <WorkbenchView {...shared} projectsLoading={loading} projectsError={error} onRefreshProjects={refresh}
            onRefreshSession={onRefreshSession} onUnauthorized={onUnauthorized} />}
      </WorkbenchShell>
    </ChatSessions>
  </UnsavedChanges>;
}

function Router() {
  const [router, setRouter] = useState<ReturnType<typeof createBrowserRouter>>();
  useLayoutEffect(() => {
    const instance = createBrowserRouter([{ path: '*', element: <WorkbenchRouterContent /> }]);
    setRouter(instance);
    return () => instance.dispose();
  }, []);
  return router ? <RouterProvider router={router} /> : null;
}

export function App() {
  const [generation, setGeneration] = useState(0);
  useEffect(() => {
    const reset = (event: StorageEvent) => {
      if (event.key !== AUTH_TOKEN_STORAGE_KEY && event.key !== null) return;
      if (window.location.pathname === '/login/callback') window.history.replaceState({}, '', '/login');
      setGeneration(n => n + 1);
    };
    window.addEventListener('storage', reset);
    return () => window.removeEventListener('storage', reset);
  }, []);
  return <ThemeProvider><Router key={generation} /></ThemeProvider>;
}

export default App;
