import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { BrowserRouter, useLocation, useNavigate } from 'react-router-dom';
import { LoginPage } from './components/LoginPage';
import { ThemeProvider } from './components/ThemeProvider';
import { WorkbenchShell } from './components/WorkbenchShell';
import { WorkbenchView } from './components/WorkbenchView';
import { clearStoredAccessToken, getStoredAccessToken } from './lib/apiClient';
import {
  fetchCurrentSession,
  logoutCurrentSession,
  type SessionData,
} from './lib/authApi';
import { parseWorkbenchPath } from './lib/routes';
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
    setCheckingSession(true);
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

  useEffect(() => {
    if (checkingSession) {
      return;
    }
    if (!session && location.pathname !== '/login') {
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

  if (location.pathname === '/login' || !session) {
    return (
      <LoginPage
        clientBuild={clientBuild}
        apiVersion={versionState?.data ?? null}
        expiredNotice={expiredNotice}
        onAuthenticated={(loggedIn) => {
          setSession(loggedIn);
          setExpiredNotice(null);
          const target =
            (location.state as { from?: string } | null)?.from || '/';
          navigate(target === '/login' ? '/' : target, { replace: true });
        }}
      />
    );
  }

  return (
    <WorkbenchShell
      route={route}
      session={session}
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
        clientBuild={clientBuild}
        versionState={versionState}
        readinessState={readinessState}
        isRefreshingStatus={isRefreshing}
        onRefreshStatus={() => void loadStatus()}
        onLogout={() => void handleLogout()}
        onUnauthorized={handleUnauthorized}
      />
    </WorkbenchShell>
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
