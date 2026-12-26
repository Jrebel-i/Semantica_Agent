import type { SessionData } from './authApi';
import type { WorkbenchViewId } from './routes';

export type PermissionCode =
  | 'ask:chat'
  | 'personal:workspace'
  | 'knowledge:assets'
  | 'builds:manage'
  | 'retrieval:debug'
  | 'distill:manage'
  | 'eval:manage'
  | 'iam:grant_users'
  | 'admin:platform';

export const VIEW_REQUIRED_ANY_PERMISSION: Record<WorkbenchViewId, readonly PermissionCode[]> = {
  ask: ['ask:chat'],
  settings: ['personal:workspace'],
  knowledge: ['knowledge:assets'],
  builds: ['builds:manage'],
  retrieval: ['retrieval:debug'],
  distillation: ['distill:manage'],
  tickets: ['eval:manage'],
  evaluation: ['eval:manage'],
  governance: ['iam:grant_users', 'admin:platform'],
};

export function isPlatformAdmin(session: SessionData | null): boolean {
  return Boolean(
    session?.user?.status === 'active' && session.user.permissions.includes('admin:platform'),
  );
}

function projectPermissions(grant?: Record<string, unknown>): string[] {
  const permissions = grant?.effective_permissions;
  return Array.isArray(permissions) ? permissions.map(String) : [];
}

export function getEffectivePermissions(session: SessionData | null, projectId: string | null): string[] {
  if (session?.user?.status !== 'active') return [];
  if (!projectId || isPlatformAdmin(session)) return session.user.permissions;
  return projectPermissions(session.authorized_projects?.find(row => row.project_id === projectId));
}

// Preserve the first match, even for an empty or disabled first grant. Never cache across responses.
export function firstProjectValues<T>(
  grants: SessionData['authorized_projects'], value: (grant: Record<string, unknown>) => T,
) {
  const index = new Map<unknown, T>();
  for (const row of grants ?? []) {
    if (!index.has(row.project_id)) index.set(row.project_id, value(row));
  }
  return index;
}

// Grant responses must contain each requested project exactly once, in any order.
export function sameGrantProjects(requested: readonly string[], confirmed: readonly string[]): boolean {
  if (!Array.isArray(confirmed) || requested.length !== confirmed.length) return false;
  const remaining = new Set(confirmed);
  return requested.every(id => remaining.delete(id));
}

export function visibleProjects<T extends { project_id: string }>(
  session: SessionData | null, projects: T[], required?: PermissionCode,
): T[] {
  if (session?.user?.status !== 'active') return [];
  if (isPlatformAdmin(session)) return projects.slice();
  const allows = (permissions: string[]) => required ? permissions.includes(required) : permissions.length > 0;
  // On a short project list scanning avoids building a map for the whole session.
  if (projects.length <= 32) return projects.filter(p => allows(getEffectivePermissions(session, p.project_id)));
  const allowed = firstProjectValues(session.authorized_projects, row => allows(projectPermissions(row)));
  return projects.filter(p => p.project_id ? allowed.get(p.project_id) : allows(session.user.permissions));
}

export function hasAnyPermission(
  session: SessionData | null,
  required: readonly PermissionCode[],
  projectId: string | null,
): boolean {
  if (isPlatformAdmin(session)) {
    return true;
  }
  const effective = getEffectivePermissions(session, projectId);
  return required.some((code) => effective.includes(code));
}

export function canAccessView(
  session: SessionData | null,
  viewId: WorkbenchViewId,
  projectId: string | null,
): boolean {
  if (!session?.user) {
    return false;
  }
  const required = VIEW_REQUIRED_ANY_PERMISSION[viewId];
  return hasAnyPermission(session, required, projectId);
}
