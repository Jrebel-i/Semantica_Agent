import { createContext, useContext, useLayoutEffect, useRef, type ReactNode } from 'react';
import { useBlocker } from 'react-router-dom';
import { chatShareId, parseWorkbenchPath } from '../lib/routes';
import { AccessibleModal } from './AccessibleModal';

type Scope = 'page' | 'project';
const UnsavedChangesContext = createContext<Map<symbol, Scope> | null>(null);

// Session drafts survive a visit to settings. Page-local editors lose changes on any navigation.
export function useUnsavedChanges(dirty: boolean, scope: Scope = 'page') {
  const registry = useContext(UnsavedChangesContext);
  useLayoutEffect(() => {
    if (!dirty || !registry) return;
    const id = Symbol();
    registry.set(id, scope);
    return () => { registry.delete(id); };
  }, [dirty, registry, scope]);
}

export function usePageDirty() {
  const registry = useContext(UnsavedChangesContext);
  return () => registry ? Array.from(registry.values()).includes('page') : false;
}

function stateSelection(state: unknown): string | null | undefined {
  if (!state || typeof state !== 'object') return undefined;
  return (state as { chatSelection?: string | null }).chatSelection;
}

export function shouldBlockNavigation(
  {
    currentLocation,
    nextLocation,
    historyAction,
  }: {
    currentLocation: { pathname: string; search: string; state: unknown };
    nextLocation: { pathname: string; search: string; state: unknown };
    historyAction: string;
  },
  scopes: Iterable<Scope>,
): boolean {
  if (nextLocation.pathname === '/login' || nextLocation.pathname === '/login/callback') return false;
  const sameRoute = nextLocation.pathname === currentLocation.pathname && nextLocation.search === currentLocation.search;
  const nextSelection = stateSelection(nextLocation.state);
  const currentSelection = stateSelection(currentLocation.state);
  const switchesSession = sameRoute && historyAction !== 'POP' && (
    nextSelection !== undefined || nextSelection !== currentSelection
  );
  if (sameRoute && !switchesSession) return false;
  const leavesProject = parseWorkbenchPath(nextLocation.pathname).projectId !== parseWorkbenchPath(currentLocation.pathname).projectId ||
    chatShareId(nextLocation.search) !== chatShareId(currentLocation.search);
  return Array.from(scopes).some(scope => scope === 'page' || leavesProject);
}

export function UnsavedChanges({ children }: { children: ReactNode }) {
  const registry = useRef(new Map<symbol, Scope>());
  useLayoutEffect(() => {
    function preventLoss(event: BeforeUnloadEvent) {
      if (!registry.current.size) return;
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener('beforeunload', preventLoss);
    return () => window.removeEventListener('beforeunload', preventLoss);
  }, []);
  const blocker = useBlocker((tx) => shouldBlockNavigation(tx, registry.current.values()));
  return <UnsavedChangesContext.Provider value={registry.current}>
    {children}
    {blocker.state === 'blocked' && <AccessibleModal open title="有未保存的更改" onClose={blocker.reset}>
      <p>离开后将丢失当前草稿。</p>
      <div className="mt-5 flex flex-wrap justify-end gap-3 text-sm">
        <button data-initial-focus onClick={blocker.reset}>取消留在当前页</button>
        <button className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white" onClick={blocker.proceed}>放弃更改并离开</button>
      </div>
    </AccessibleModal>}
  </UnsavedChangesContext.Provider>;
}
