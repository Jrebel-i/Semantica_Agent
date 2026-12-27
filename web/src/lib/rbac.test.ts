import { expect, it } from 'vitest';
import type { SessionData } from './authApi';
import type { ProjectItem } from './projectsApi';
import { getEffectivePermissions, isPlatformAdmin, sameGrantProjects, visibleProjects } from './rbac';
import { parseWorkbenchPath } from './routes';
import { canOpen, navigation } from './workbenchNavigation';

const fixture = (status: string, permissions: string[], authorized_projects: SessionData['authorized_projects']): SessionData => ({
  session_id: 'test', expires_at_utc: '2026-12-01T00:00:00Z', authorized_projects,
  user: { status, permissions, auth_method: 'password', user_id: 'u', username: 'reader',
    display_name: '测试', role_id: 'r', role_name: 'reader' },
});

it('accepts only permutations of unique project IDs on grant confirmation', () => {
  const ids = ['air', 'cn', 'sales'];
  const lists: string[][] = [[]];
  for (const list of lists) {
    if (list.length < ids.length) lists.push(...ids.map(id => [...list, id]));
  }
  for (const request of lists) for (const result of lists) {
    const unique = request.every((id, i) => request.indexOf(id) === i);
    const match = [...request].sort().join() === [...result].sort().join();
    expect(sameGrantProjects(request, result)).toBe(unique && match);
  }
});

it('preserves first grant, project order and duplicates for every visibility and membership choice', () => {
  const ids = ['b', 'a', 'c', 'b', ''];
  const choices = [undefined, [], ['ask:chat'], ['iam:grant_users'], 'malformed'];
  for (const status of ['active', 'pending', 'revoked']) {
    for (const permissions of [[], ['admin:platform'], ['iam:grant_users']]) {
      for (const first of choices) for (const second of choices) {
        const session = fixture(status, permissions, [
          { project_id: 'b', effective_permissions: first },
          { project_id: 'a', effective_permissions: second },
          { project_id: 'b', effective_permissions: second },
        ]);
        for (const length of [32, 33]) for (const permission of [undefined, 'iam:grant_users'] as const) {
          const projects = Array.from({ length }, (_, index) => ({ project_id: ids[index % ids.length], index }));
          const expected = projects.filter(project => {
            const grants = getEffectivePermissions(session, project.project_id);
            return isPlatformAdmin(session) || (permission ? grants.includes(permission) : grants.length > 0);
          });
          expect(visibleProjects(session, projects, permission)).toEqual(expected);
        }
      }
    }
  }
  expect(visibleProjects(null, [{ project_id: 'air' }])).toEqual([]);
});

it('recomputes a revoked grant even if the caller reused its session object', () => {
  const grants = ['iam:grant_users'];
  const projects = Array.from({ length: 40 }, () => ({ project_id: 'kb', effective_permissions: grants }));
  const session = fixture('active', [], projects);
  expect(visibleProjects(session, projects, 'iam:grant_users')).toEqual(projects);
  grants.length = 0;
  expect(visibleProjects(session, projects)).toEqual([]);
});

it('offers only reachable return routes and excludes archived DTB pulls for every grant subset', () => {
  const grants = ['ask:chat', 'personal:workspace', 'builds:manage', 'knowledge:assets', 'admin:platform', 'distill:manage'];
  let combinations = 0;
  for (const type of ['warehouse', 'knowledge_only'] as const) {
    for (const status of ['active', 'archived', 'provisioning', 'init_failed'] as const) {
      const project: ProjectItem = {
        project_id: 'kb', name: '项目', type, status, description: '', created_at_utc: '', updated_at_utc: '',
        storage_backend: 'postgresql', provision_state: { postgresql: 'done' }, git_repo_url: '',
        members_version: 1, b_table_count: 0, dtb_pull_configured: false,
      };
      for (const user of ['active', 'revoked']) for (let mask = 0; mask < 2 ** grants.length; mask++) {
        const permissions = grants.filter((_, i) => mask & (1 << i));
        const session = fixture(user, permissions, [{ project_id: 'kb', effective_permissions: permissions }]);
        const allowed = (code: string) => user === 'active' &&
          (permissions.includes(code) || permissions.includes('admin:platform'));
        const ready = status === 'active' || status === 'archived';
        combinations++;
        const { ask, settings, all, sidebarGroups } = navigation(session, project);
        const sidebar = sidebarGroups.flatMap(group => group.items);
        const warehouse = type === 'warehouse';
        const expected = (compact: boolean) => [
          ...ready && allowed('knowledge:assets') ? ['semantics', 'documents', ...warehouse ? ['warehouse'] : []] : [],
          ...ready && allowed('builds:manage') ? ['pipeline', ...warehouse && status === 'active' ? ['dtb-pull'] : [], ...warehouse ? ['diff'] : []] : [],
          ...ready && allowed('retrieval:debug') ? ['retrieval'] : [],
          ...ready && allowed('distill:manage') ? [ 'all', ...compact ? [] : ['conversation'], ...warehouse ? ['coldstart'] : [],
            ...compact ? [] : ['correction','gaps', ...warehouse ? ['alignment'] : []]] : [],
          ...ready && allowed('eval:manage') ? ['evaluation', 'tickets'] : [],
          ...allowed('admin:platform') ? ['governance', 'governance'] : [],
        ];
        expect(sidebar.map(item => item.subView ?? item.view)).toEqual(expected(true));
        expect(all.map(item => item.subView ?? item.view)).toEqual([
          ...ready && allowed('ask:chat') ? ['ask'] : [], ...expected(false), ...allowed('personal:workspace') ? ['settings'] : [],
        ]);
        expect(sidebar.filter(item => item.view === 'distillation').map(item => item.label)).toEqual(
          ready && allowed('distill:manage') ? warehouse ? ['演进工作台', '冷启动向导'] : ['演进工作台'] : []);
        expect(ask?.path).toBe(ready && allowed('ask:chat') ? '/p/kb' : undefined);
        expect(settings?.path).toBe(allowed('personal:workspace') ? '/p/kb/settings' : undefined);
        expect(all.some(item => item.subView === 'dtb-pull')).toBe(
          type === 'warehouse' && status === 'active' && allowed('builds:manage'));
        for (const { path, view, subView } of [...all, ...sidebar]) {
          expect(parseWorkbenchPath(path)).toEqual({ projectId: 'kb', view, subView, isUnknownPath: false });
          expect(canOpen(session, project, view, subView)).toBe(true);
        }
      }
    }
  }
  expect(combinations).toBe(1024);
});
