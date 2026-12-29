import type { SessionData } from './authApi';
import { isWarehouseOnlySubView, type ProjectItem } from './projectsApi';
import { canAccessView, isPlatformAdmin } from './rbac';
import { buildWorkbenchPath, getViewDefinition, type WorkbenchViewId } from './routes';

export function canOpen(session: SessionData | null, project: ProjectItem | null,
  view: WorkbenchViewId, subView: string | null = null) {
  if (!canAccessView(session, view, project?.project_id ?? null)) return false;
  if (subView !== null && !getViewDefinition(view).subViews?.some(row => row.id === subView)) return false;
  if (view === 'settings' || view === 'governance') return true;
  if (!project || (project.status !== 'active' && project.status !== 'archived')) return false;
  if (project.status === 'archived' && view === 'builds' && subView === 'dtb-pull') return false;
  return project.type === 'warehouse' || !isWarehouseOnlySubView(view, subView);
}

export interface Destination {
  label: string;
  path: string;
  view: WorkbenchViewId;
  subView: string | null;
}

export function navigation(session: SessionData | null, project: ProjectItem | null) {
  const destinations = (view: WorkbenchViewId): Destination[] => {
    const def = getViewDefinition(view);
    const rows = def.subViews ?? [{ id: null, label: def.label }];
    return rows.filter(row => row.id !== 'mapping' && canOpen(session, project, view, row.id))
      .map(row => ({ view, subView: row.id, label: row.label,
        path: buildWorkbenchPath({ projectId: project?.project_id, view, subView: row.id }) }));
  };
  const governance = destinations('governance');
  if (governance.length && isPlatformAdmin(session)) {
    governance.push({ ...governance[0], label: '项目设置', path: governance[0].path + '?tab=projects' });
  }
  const groups = [
    { label: '知识资产', items: destinations('knowledge') },
    { label: '构建与同步', items: destinations('builds') },
    { label: '检索调试', items: destinations('retrieval') },
    { label: '知识审校', items: destinations('distillation') },
    { label: '效果评估', items: [...destinations('evaluation'), ...destinations('tickets')] },
    { label: '管理与设置', items: governance },
  ].filter(group => group.items.length);
  const ask = destinations('ask');
  const settings = destinations('settings');
  const sidebarGroups = groups.map(group => group.items[0].view !== 'distillation' ? group : {
    ...group,
    items: group.items.filter(item => item.subView === 'all' || item.subView === 'coldstart')
      .map(item => ({ ...item, label: item.subView === 'all' ? '演进工作台' : '冷启动向导' })),
  });
  return { groups, sidebarGroups, ask: ask[0], settings: settings[0], all: [...ask, ...groups.flatMap(group => group.items), ...settings] };
}
