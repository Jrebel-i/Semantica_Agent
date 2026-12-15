import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { BrowserRouter, useLocation, useNavigate } from 'react-router-dom';
import { DingTalkCallbackPage } from './components/DingTalkCallbackPage';
import { LoginPage } from './components/LoginPage';
import { ChatSessions } from './components/ChatSessions';
import { canAccessView } from './lib/rbac';
import { ThemeProvider } from './components/ThemeProvider';
import { WorkbenchShell } from './components/WorkbenchShell';
import { WorkbenchView } from './components/WorkbenchView';
import { clearStoredAccessToken, getStoredAccessToken, RequestGenerationGuard } from './lib/apiClient';
import {
  fetchCurrentSession,
  logoutCurrentSession,
  type SessionData,
} from './lib/authApi';
import { listProjects, type ProjectItem } from './lib/projectsApi';
import { chatShareId, parseWorkbenchPath } from './lib/routes';
import {
  fetchSystemReadiness,
  fetchSystemVersion,
  readClientBuildMeta,
  type ReadinessData,
  type SystemResult,
  type VersionData,
} from './lib/systemApi';

function WorkbenchRouterContent() {
  const location = useLocation();
  const navigate = useNavigate();
  const route = useMemo(() => parseWorkbenchPath(location.pathname), [location.pathname]);
  const clientBuild = useMemo(() => readClientBuildMeta(), []);

  const [versionState, setVersionState] = useState<SystemResult<VersionData> | null>(null);
  const [readinessState, setReadinessState] = useState<SystemResult<ReadinessData> | null>(null);
  const [isRefreshing, setIsRefreshing] = useState(false);

  const [session, setSession] = useState<SessionData | null>(null);
  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const [projectsLoading, setProjectsLoading] = useState(false);
  const [projectsError, setProjectsError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);
  const projectsGuardRef = useRef(new RequestGenerationGuard());
  const [checkingSession, setCheckingSession] = useState<boolean>(() =>
    Boolean(getStoredAccessToken()),
  );
  const [expiredNotice, setExpiredNotice] = useState<{
    code: string;
    message: string;
    requestId: string | null;
  } | null>(null);

  const locationRef = useRef({
    pathname: location.pathname,
    fullPath: `${location.pathname}${location.search}`,
  });
  locationRef.current = {
    pathname: location.pathname,
    fullPath: `${location.pathname}${location.search}`,
  };

  const handleUnauthorized = useCallback(
    (info: { code: string; message: string; requestId: string | null }) => {
      clearStoredAccessToken();
      setSession(null);
      setExpiredNotice(info);
      if (locationRef.current.pathname !== '/login') {
        navigate('/login', {
          replace: true,
          state: { from: locationRef.current.fullPath },
        });
      }
    },
    [navigate],
  );

  const loadProjects = useCallback(async () => {
    const { generation, signal } = projectsGuardRef.current.next();
    setProjectsLoading(true);
    setProjectsError(null);
    const res = await listProjects(signal);
    if (!projectsGuardRef.current.isCurrent(generation) || res.aborted) {
      return;
    }
    setProjectsLoading(false);
    if (res.kind === 'unauthorized') {
      handleUnauthorized({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data) {
      setProjects(res.data.items);
      return;
    }
    setProjectsError({
      code: res.code,
      message: res.message,
      requestId: res.requestId,
      isForbidden: res.kind === 'forbidden',
    });
  }, [handleUnauthorized]);

  const activeUserId = session?.user?.user_id ?? null;

  useEffect(() => {
    if (!activeUserId) {
      setProjects([]);
      setProjectsError(null);
      setProjectsLoading(false);
      return;
    }
    void loadProjects();
  }, [activeUserId, loadProjects]);

  const activeProject = useMemo(
    () => (route.projectId ? projects.find((p) => p.project_id === route.projectId) ?? null : null),
    [projects, route.projectId],
  );

  const loadStatus = useCallback(async (signal?: AbortSignal) => {
    setIsRefreshing(true);
    try {
      const [ver, ready] = await Promise.all([
        fetchSystemVersion(signal),
        fetchSystemReadiness(signal),
      ]);
      if (!signal?.aborted) {
        setVersionState(ver);
        setReadinessState(ready);
      }
    } finally {
      if (!signal?.aborted) {
        setIsRefreshing(false);
      }
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadStatus(controller.signal);
    return () => controller.abort();
  }, [loadStatus]);

  useEffect(() => {
    const token = getStoredAccessToken();
    if (!token) {
      setCheckingSession(false);
      return;
    }
    const controller = new AbortController();
    // Only the initial check blocks rendering. Revalidating on navigation must
    // keep the authenticated workbench mounted so a settings visit retains drafts.
    void fetchCurrentSession(controller.signal).then((res) => {
      if (controller.signal.aborted) {
        return;
      }
      setCheckingSession(false);
      if (res.kind === 'ok' && res.data?.user) {
        setSession(res.data);
        setExpiredNotice(null);
      } else if (res.kind === 'unauthorized') {
        handleUnauthorized({
          code: res.code,
          message: res.message,
          requestId: res.requestId,
        });
      }
    });
    return () => controller.abort();
  }, [handleUnauthorized]);

  const refreshSession = useCallback(async () => {
    const token = getStoredAccessToken();
    if (!token) {
      return;
    }
    const res = await fetchCurrentSession();
    if (res.kind === 'ok' && res.data?.user) {
      setSession(res.data);
      setExpiredNotice(null);
    } else if (res.kind === 'unauthorized') {
      handleUnauthorized({
        code: res.code,
        message: res.message,
        requestId: res.requestId,
      });
    }
  }, [handleUnauthorized]);

  useEffect(() => {
    if (checkingSession) {
      return;
    }
    if (!session && location.pathname !== '/login' && location.pathname !== '/login/callback') {
      navigate('/login', {
        replace: true,
        state: { from: `${location.pathname}${location.search}` },
      });
    } else if (session && location.pathname === '/login') {
      const target =
        (location.state as { from?: string } | null)?.from || '/';
      navigate(target === '/login' ? '/' : target, { replace: true });
    }
  }, [checkingSession, location.pathname, location.search, location.state, navigate, session]);

  const handleLogout = async () => {
    await logoutCurrentSession();
    setSession(null);
    setProjects([]);
    setExpiredNotice(null);
    navigate('/login', { replace: true });
  };

  if (checkingSession) {
    return (
      <div
        role="status"
        className="flex min-h-dvh items-center justify-center bg-[var(--paper)] text-[14px] text-[var(--muted)]"
      >
        正在核对登录会话…
      </div>
    );
  }

  if (location.pathname === '/login/callback') {
    return (
      <DingTalkCallbackPage
        search={location.search}
        onAuthenticated={(loggedIn, returnTo) => {
          setSession(loggedIn);
          setExpiredNotice(null);
          const nextPath =
            returnTo && returnTo.startsWith('/') && !returnTo.startsWith('//') ? returnTo : '/';
          navigate(nextPath === '/login' ? '/' : nextPath, { replace: true });
        }}
        onReturnToLogin={() => navigate('/login', { replace: true })}
      />
    );
  }

  if (location.pathname === '/login' || !session) {
    const returnTo = (location.state as { from?: string } | null)?.from || '/';
    return (
      <LoginPage
        clientBuild={clientBuild}
        apiVersion={versionState?.data ?? null}
        expiredNotice={expiredNotice}
        returnTo={returnTo}
        onAuthenticated={(loggedIn) => {
          setSession(loggedIn);
          setExpiredNotice(null);
          navigate(returnTo === '/login' ? '/' : returnTo, { replace: true });
        }}
      />
    );
  }

  const shareId = route.view==='ask'?chatShareId(location.search):null;
  const canAsk = canAccessView(session, 'ask', route.projectId);
  const scope = JSON.stringify([session.user.user_id, session.session_id, route.projectId, canAsk]);
  return (
    <ChatSessions key={JSON.stringify([scope,shareId])} scope={scope} shareId={shareId}
      projectId={activeProject?.project_id ?? null}
      enabled={shareId===null && route.view === 'ask' && !route.isUnknownPath && canAsk}
      onUnauthorized={handleUnauthorized}>
      <WorkbenchShell
        route={route}
        session={session}
        projects={projects}
        activeProject={activeProject}
        clientBuild={clientBuild}
        versionState={versionState}
        readinessState={readinessState}
        isRefreshingStatus={isRefreshing}
        onRefreshStatus={() => void loadStatus()}
        onLogout={() => void handleLogout()}
        authNotice={expiredNotice}
        onDismissAuthNotice={() => setExpiredNotice(null)}
      >
        <WorkbenchView
          route={route}
          session={session}
          projects={projects}
          activeProject={activeProject}
          projectsLoading={projectsLoading}
          projectsError={projectsError}
          onRefreshProjects={() => void loadProjects()}
          onRefreshSession={refreshSession}
          clientBuild={clientBuild}
          versionState={versionState}
          readinessState={readinessState}
          isRefreshingStatus={isRefreshing}
          onRefreshStatus={() => void loadStatus()}
          onLogout={() => void handleLogout()}
          onUnauthorized={handleUnauthorized}
        />
      </WorkbenchShell>
    </ChatSessions>
  );
}

export function App() {
  return (
    <ThemeProvider>
      <BrowserRouter>
        <WorkbenchRouterContent />
      </BrowserRouter>
    </ThemeProvider>
  );
}

export default App;
