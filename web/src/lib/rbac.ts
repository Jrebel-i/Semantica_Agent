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

export function getEffectivePermissions(
  session: SessionData | null,
  projectId: string | null,
): string[] {
  if (!session?.user || session.user.status !== 'active') {
    return [];
  }
  if (session.user.permissions.includes('admin:platform')) {
    return session.user.permissions;
  }
  if (!projectId) {
    return session.user.permissions;
  }
  const match = (session.authorized_projects ?? []).find(
    (entry) => entry.project_id === projectId,
  );
  if (!match) {
    return [];
  }
  const eff = (match as { effective_permissions?: unknown }).effective_permissions;
  return Array.isArray(eff) ? eff.map(String) : [];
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
