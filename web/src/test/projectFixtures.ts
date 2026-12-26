import type { ProjectItem } from '../lib/projectsApi';

export function projectFixture(
  details: Pick<ProjectItem, 'project_id' | 'type' | 'name'> & Partial<ProjectItem>,
  timestamp = '',
): ProjectItem {
  return {
    storage_backend: 'postgresql', description: '', status: 'active', b_table_count: 0,
    dtb_pull_configured: false, git_repo_url: '', members_version: 1, provision_state: { postgresql: 'done' },
    created_at_utc: timestamp, updated_at_utc: timestamp, ...details,
  };
}

export function managedWarehouse(project_id: string) {
  return projectFixture({
    project_id, name: '数仓甲', type: 'warehouse', default_dialect: 'Doris',
    git_head: null, last_error: null, archived_at_utc: null,
  }, '2026-12-14T00:00:00Z');
}

export function catalogWarehouse(project_id = 'proj_dw') {
  return projectFixture({
    project_id, name: '航线数仓', type: 'warehouse', dtb_pull_configured: true, b_table_count: 3,
  });
}
