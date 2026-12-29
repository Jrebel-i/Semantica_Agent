import { describe, expect, it } from 'vitest';
import { catalogWarehouse } from '../test/projectFixtures';
import { canOpen, navigation } from './workbenchNavigation';
import {
  buildWorkbenchPath,
  chatShareId,
  parseWorkbenchPath,
  sanitizeWorkbenchSearch,
  type WorkbenchViewId,
} from './routes';

describe('parseWorkbenchPath', () => {
  it.each<{
    pathname: string;
    expected: ReturnType<typeof parseWorkbenchPath>;
  }>([
    {
      pathname: '/',
      expected: { projectId: null, view: 'ask', subView: null, isUnknownPath: false },
    },
    {
      pathname: '/ask',
      expected: { projectId: null, view: 'ask', subView: null, isUnknownPath: false },
    },
    {
      pathname: '/p/air-dw',
      expected: { projectId: 'air-dw', view: 'ask', subView: null, isUnknownPath: false },
    },
    {
      pathname: '/p/air-dw/knowledge/semantics',
      expected: {
        projectId: 'air-dw',
        view: 'knowledge',
        subView: 'semantics',
        isUnknownPath: false,
      },
    },
    { pathname: '/p/air-dw/knowledge/mapping', expected: { projectId: 'air-dw', view: 'knowledge', subView: 'mapping', isUnknownPath: false } },
    {
      pathname: '/p/air-dw/builds/diff',
      expected: {
        projectId: 'air-dw',
        view: 'builds',
        subView: 'diff',
        isUnknownPath: false,
      },
    },
    {
      pathname: '/p/air-dw/distillation/alignment',
      expected: {
        projectId: 'air-dw',
        view: 'distillation',
        subView: 'alignment',
        isUnknownPath: false,
      },
    },
    {
      pathname: '/settings',
      expected: { projectId: null, view: 'settings', subView: null, isUnknownPath: false },
    },
  ])('parses valid path $pathname', ({ pathname, expected }) => {
    expect(parseWorkbenchPath(pathname)).toEqual(expected);
  });

  it.each<string>([
    '/nonexistent-view',
    '/p',
    '/p/bad$project/ask',
    '/p/air-dw/unknown-view',
    '/p/air-dw/knowledge/unknown-sub',
    '/p/air-dw/settings/extra',
  ])('flags invalid or unknown path %s', (pathname) => {
    const parsed = parseWorkbenchPath(pathname);
    expect(parsed.isUnknownPath).toBe(true);
  });
});

describe('buildWorkbenchPath', () => {
  it.each<{
    input: { projectId?: string | null; view: WorkbenchViewId; subView?: string | null };
    expected: string;
  }>([
    { input: { view: 'ask' }, expected: '/' },
    { input: { projectId: 'air-dw', view: 'ask' }, expected: '/p/air-dw' },
    {
      input: { projectId: 'air-dw', view: 'knowledge', subView: 'warehouse' },
      expected: '/p/air-dw/knowledge/warehouse',
    },
    {
      input: { projectId: null, view: 'settings' },
      expected: '/settings',
    },
    {
      input: { projectId: 'bad/id', view: 'builds', subView: 'diff' },
      expected: '/builds/diff',
    },
  ])('builds path $expected', ({ input, expected }) => {
    expect(buildWorkbenchPath(input)).toBe(expected);
  });
});

it('keeps historical comparisons reachable only by deep link', () => {
  const project = catalogWarehouse();
  const session = {
    session_id: 'test', expires_at_utc: '2026-12-01T00:00:00Z',
    user: { status: 'active', permissions: [], auth_method: 'password', user_id: 'u', username: 'reader',
      display_name: '测试', role_id: 'r', role_name: 'reader' },
    authorized_projects: [{ project_id: project.project_id, effective_permissions: ['builds:manage'] }],
  };
  const nav = navigation(session, project);
  for (const list of [nav.all, nav.sidebarGroups.flatMap(group => group.items)]) {
    expect(list.filter(item => item.view === 'builds').map(item => item.subView)).toEqual(['pipeline', 'dtb-pull']);
  }
  expect(canOpen(session, project, 'builds', 'diff')).toBe(true);
  expect(sanitizeWorkbenchSearch('?job_id=job_history')).toBe('?job_id=job_history');
});

describe('sanitizeWorkbenchSearch', () => {
  it.each([
    ['?page=2&question=why&SQL=select&draft=x&evidence=body&authCode=secret', '?page=2'],
    ['?tab=metrics&entity_ref=metric:air__gmv&commit_sha=abc123', '?tab=metrics&entity_ref=metric%3Aair__gmv&commit_sha=abc123'],
    ['?path=c_zone%2Fmodels%2Fair.yaml&job_id=build_1', '?path=c_zone%2Fmodels%2Fair.yaml&job_id=build_1'],
    ['?share=x&project_id=bad&token=abc', '?share='],
    ['?share=s1&secret=abc', '?share=s1'],
    ['?share=sk-private', '?share='],
    ['?search=select+1&tab=sk-private&page=-2&path=../secrets&unknown=abc', ''],
  ])('only retains public locators in %s', (input, expected) => {
    expect(sanitizeWorkbenchSearch(input)).toBe(expected);
  });

  it('removes sensitive credentials and raw queries while preserving safe params', () => {
    const cleaned = sanitizeWorkbenchSearch(
      '?page=2&search=sales&token=secret&sk=sk-123&dev_key=dk&sql=SELECT+1&query=hi',
    );
    expect(cleaned).toBe('?page=2&search=sales');
    expect(sanitizeWorkbenchSearch('?token=only')).toBe('');
  });
});

it.each([
  ['?page=1',null], ['?share=chat_1','chat_1'], ['?share=',''],
  ['?share=%2F',''], ['?share=x&share=y',''], ['?project_id=other&share=a',''],
] as const)('isolates share query %s', (search,id)=>expect(chatShareId(search)).toBe(id));

it('keeps the combined proposal queue accessible alongside the two scan channels',()=>{
  expect(parseWorkbenchPath('/p/air-dw/distillation/all')).toEqual({
    projectId:'air-dw',view:'distillation',subView:'all',isUnknownPath:false,
  });
});
