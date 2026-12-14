import { useCallback, useEffect, useMemo, useState } from 'react';
import { BrowserRouter, useLocation } from 'react-router-dom';
import { ThemeProvider } from './components/ThemeProvider';
import { WorkbenchShell } from './components/WorkbenchShell';
import { WorkbenchView } from './components/WorkbenchView';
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
  const route = useMemo(() => parseWorkbenchPath(location.pathname), [location.pathname]);
  const clientBuild = useMemo(() => readClientBuildMeta(), []);

  const [versionState, setVersionState] = useState<SystemResult<VersionData> | null>(null);
  const [readinessState, setReadinessState] = useState<SystemResult<ReadinessData> | null>(null);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [authNotice, setAuthNotice] = useState<{
    code: string;
    message: string;
    requestId: string | null;
  } | null>(null);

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

  return (
    <WorkbenchShell
      route={route}
      clientBuild={clientBuild}
      versionState={versionState}
      readinessState={readinessState}
      isRefreshingStatus={isRefreshing}
      onRefreshStatus={() => void loadStatus()}
      authNotice={authNotice}
      onDismissAuthNotice={() => setAuthNotice(null)}
    >
      <WorkbenchView
        route={route}
        clientBuild={clientBuild}
        versionState={versionState}
        readinessState={readinessState}
        isRefreshingStatus={isRefreshing}
        onRefreshStatus={() => void loadStatus()}
        onUnauthorized={(info) => setAuthNotice(info)}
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
