export type WorkbenchViewId =
  | 'ask'
  | 'knowledge'
  | 'builds'
  | 'retrieval'
  | 'distillation'
  | 'tickets'
  | 'evaluation'
  | 'governance'
  | 'settings';

export interface ViewDefinition {
  id: WorkbenchViewId;
  label: string;
  description: string;
  group: 'primary' | 'engineering' | 'admin' | 'account';
  subViews?: ReadonlyArray<{ id: string; label: string }>;
}

export const WORKBENCH_VIEWS: ReadonlyArray<ViewDefinition> = [
  {
    id: 'ask',
    label: '问数对话',
    description: '基于已发布语义层与受控会话的问数主工作台。',
    group: 'primary',
  },
  {
    id: 'knowledge',
    label: '知识资产',
    description: 'A 区业务文档、B 区数仓与血缘、C 区语义资产与物理映射。',
    group: 'engineering',
    subViews: [
      { id: 'semantics', label: '语义资产' },
      { id: 'documents', label: '业务文档' },
      { id: 'warehouse', label: '数仓与血缘' },
      { id: 'mapping', label: '物理映射' },
    ],
  },
  {
    id: 'builds',
    label: '构建与同步',
    description: '双轨知识构建发布与 DTB 拉取计划。',
    group: 'engineering',
    subViews: [
      { id: 'pipeline', label: '双轨构建' },
      { id: 'dtb-pull', label: 'DTB 定时拉取' },
    ],
  },
  {
    id: 'retrieval',
    label: '检索调试',
    description: 'C/A/B 三区联合检索与重排得分调试台。',
    group: 'engineering',
  },
  {
    id: 'distillation',
    label: '知识审校',
    description: '对话演化、冷启动、用户纠错、知识缺口与 B-C 语义对齐审校。',
    group: 'engineering',
    subViews: [
      { id: 'all', label: '全部提案' },
      { id: 'conversation', label: '自主演化' },
      { id: 'coldstart', label: '冷启动发现' },
      { id: 'correction', label: '用户纠错' },
      { id: 'gaps', label: '知识缺口' },
      { id: 'alignment', label: 'B-C 语义对齐' },
    ],
  },
  {
    id: 'tickets',
    label: '历史工单',
    description: '已点赞与审定的问数工单记录。',
    group: 'engineering',
  },
  {
    id: 'evaluation',
    label: '效果评估',
    description: '固定快照版本的问答评测题集与回归报告。',
    group: 'engineering',
  },
  {
    id: 'governance',
    label: '权限与运维',
    description: '平台准入审批、角色权限与审计台账。',
    group: 'admin',
  },
  {
    id: 'settings',
    label: '个人设置',
    description: '个人凭据、模型池、Skill 技能包与本地 MCP 服务账号配置。',
    group: 'account',
  },
];

const VIEW_MAP = new Map<string, ViewDefinition>(WORKBENCH_VIEWS.map((v) => [v.id, v]));

const PROJECT_ID_PATTERN = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/;

const LOCATORS = new Set([
  'tab', 'search', 'job_id', 'b_version', 'proposal', 'commit_sha', 'batch_id', 'a_snapshot_ref',
  'release_id', 'version', 'entity_id', 'tag', 'snapshot_id', 'alignment_id', 'reconcile_side', 'migration',
]);

function publicLocator(key: string, value: string) {
  if (!value || value.length > 512 || /(?:^|[:/])(?:sk-|bearer|eyJ)/i.test(value)) return false;
  if (key === 'page') return /^[1-9]\d{0,7}$/.test(value);
  if (key === 'path') return /^(?:[abc]_zone\/)?(?:[\p{L}\d_-]+\/)*[\p{L}\d_.-]+\.(?:ya?ml|md)$/u.test(value) && !value.includes('..');
  if (key === 'entity_ref') return /^[\w.-]+(?::[\w.-]+)*$/.test(value);
  return LOCATORS.has(key) && /^[\w.-]{1,128}$/.test(value);
}

export interface ParsedWorkbenchRoute {
  projectId: string | null;
  view: WorkbenchViewId;
  subView: string | null;
  isUnknownPath: boolean;
}

export function isValidProjectId(value: string): boolean {
  return PROJECT_ID_PATTERN.test(value);
}

export function getViewDefinition(viewId: WorkbenchViewId): ViewDefinition {
  return VIEW_MAP.get(viewId) ?? WORKBENCH_VIEWS[0];
}

export function parseWorkbenchPath(pathname: string): ParsedWorkbenchRoute {
  const cleanPath = pathname.split(/[?#]/, 1)[0] || '/';
  const segments = cleanPath
    .split('/')
    .filter((segment) => segment.length > 0)
    .map((segment) => {
      try {
        return decodeURIComponent(segment);
      } catch {
        return segment;
      }
    });

  if (segments.length === 0) {
    return { projectId: null, view: 'ask', subView: null, isUnknownPath: false };
  }

  let projectId: string | null = null;
  let offset = 0;

  if (segments[0] === 'p') {
    if (segments.length < 2 || !isValidProjectId(segments[1])) {
      return { projectId: null, view: 'ask', subView: null, isUnknownPath: true };
    }
    projectId = segments[1];
    offset = 2;
    if (segments.length === 2) {
      return { projectId, view: 'ask', subView: null, isUnknownPath: false };
    }
  }

  const viewSegment = segments[offset];
  const viewDef = VIEW_MAP.get(viewSegment);
  if (!viewDef) {
    return { projectId, view: 'ask', subView: null, isUnknownPath: true };
  }

  const extraSegments = segments.slice(offset + 1);
  if (extraSegments.length === 0) {
    return { projectId, view: viewDef.id, subView: null, isUnknownPath: false };
  }

  if (extraSegments.length === 1 && viewDef.subViews?.some((sub) => sub.id === extraSegments[0])) {
    return {
      projectId,
      view: viewDef.id,
      subView: extraSegments[0],
      isUnknownPath: false,
    };
  }

  return { projectId, view: viewDef.id, subView: null, isUnknownPath: true };
}

export function buildWorkbenchPath(options: {
  projectId?: string | null;
  view: WorkbenchViewId;
  subView?: string | null;
}): string {
  const viewDef = getViewDefinition(options.view);
  const parts: string[] = [];

  if (options.projectId && isValidProjectId(options.projectId)) {
    parts.push('p', encodeURIComponent(options.projectId));
  }

  if (viewDef.id !== 'ask' || parts.length === 0) {
    if (viewDef.id !== 'ask') {
      parts.push(viewDef.id);
    }
  }

  if (options.subView && viewDef.subViews?.some((sub) => sub.id === options.subView)) {
    if (parts[parts.length - 1] !== viewDef.id) {
      parts.push(viewDef.id);
    }
    parts.push(options.subView);
  }

  return parts.length === 0 ? '/' : `/${parts.join('/')}`;
}

export function sanitizeWorkbenchSearch(search: string): string {
  if (!search) {
    return '';
  }
  const params = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);
  const kept = new URLSearchParams();
  const share = chatShareId(search);
  for (const [key, value] of params.entries()) {
    // Invalid shares stay in the isolated share flow, even after a reload.
    if (key === 'share' && share !== null) kept.set('share', share);
    else if (publicLocator(key, value)) kept.set(key, value);
  }
  const serialized = kept.toString();
  return serialized ? `?${serialized}` : '';
}

// Distinguish a malformed link from a normal visit so it cannot open private history.
export function chatShareId(search:string):string|null {
  const params = new URLSearchParams(search);
  const ids = params.getAll('share');
  if (!ids.length) return null;
  if (ids.length!==1 || !/^[A-Za-z0-9_-]{1,64}$/.test(ids[0]) || /^(?:sk-|bearer)/i.test(ids[0]) || params.has('project_id')) return '';
  return ids[0];
}
