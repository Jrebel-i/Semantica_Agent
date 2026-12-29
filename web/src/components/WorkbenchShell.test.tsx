import { dispatchReviewSummaryRefresh } from './ReviewOverview';
import { askControl } from '../test/askSettings';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { activeSessionResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

function defaultSessionResponse(authMethod = 'password') {
  return activeSessionResponse('req_sess_test', {
    session_id: 'sess_test_1',
    user: {
      user_id: 'usr_test_1', username: 'ops-admin', display_name: '平台管理员',
      auth_method: authMethod,
      role_id: 'admin', role_name: '平台管理员',
      permissions: ['ask:chat', 'admin:platform'],
    },
  });
}

const emptySummary = (project_id: string) => ({ project_id, total: 0,
  counts: { clarification: 0, metric_purpose: 0, physical_request: 0, query_plan: 0 } });

function testWebBuild() {
  return {
    app_version: '0.1.0', git_sha: 'abc1234', build_id: '0.1.0+abc1234', bundle_hash: 'hash12345678',
    built_at: '2026-12-14T00:00:00Z', entry_files: [],
  };
}

const migration = '0004_identity_and_sessions';
const version = {
  app_version: '0.1.0', git_sha: 'abc1234', build_id: '0.1.0+abc1234', migration_head: migration,
  web_build: testWebBuild(), build_aligned: true, alignment_status: 'aligned', alignment_reason: 'ok',
  server_time_utc: '2026-12-14T00:00:00Z',
};
const ready = {
  status: 'ready', ready: true, checks: { database: 'ok', migrations: 'ok' },
  migration_head: migration, expected_migration_head: migration, detail: 'All required dependencies are ready',
  checked_at_utc: '2026-12-14T00:00:00Z',
};

function stubEmptyWorkspace(status: (url: string) => Response, method = 'password') {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes('/api/v1/auth/session')) return defaultSessionResponse(method);
    if (url.includes('/api/v1/projects')) return okResponse('req_proj_list', { items: [], total: 0 });
    return status(url);
  }));
}

describe('WorkbenchShell & App integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'test.jwt.token');
    document.documentElement.classList.remove('dark');
    window.__SEMANTICA_BUILD__ = testWebBuild();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    delete window.__SEMANTICA_BUILD__;
  });

  it('renders deep link with project/session context, verifies aligned version, and toggles dark theme', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/air-dw/knowledge/semantics');

    stubEmptyWorkspace(url => url.includes('/api/v1/system/version')
      ? okResponse('req_ver_1', version)
      : okResponse('req_ready_1', ready, 'ready'));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('header-project-context')).toHaveTextContent('air-dw');
    });
    expect(await screen.findByRole('heading', { name: '知识资产' })).toBeInTheDocument();
    await user.click(screen.getByLabelText('查看版本与就绪状态'));
    expect(await screen.findByTestId('version-status-dialog')).toHaveTextContent('前后端版本一致');
    await user.keyboard('{Escape}');

    await user.click(screen.getByRole('button', { name: '深色' }));
    expect(document.documentElement.classList.contains('dark')).toBe(true);

    await user.click(screen.getByRole('button', { name: '浅色' }));
    expect(document.documentElement.classList.contains('dark')).toBe(false);
  });

  it('remembers independent groups and compact shortcuts per project and filters locally', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/p0');
    const { data } = await defaultSessionResponse().json();
    const projects = Array.from({ length: 5 }, (_, i) => ({ project_id: `p${i}`, name: `项目${i}`, type: 'warehouse', status: 'active' }));
    data.user.permissions = ['ask:chat', 'knowledge:assets', 'distill:manage', 'personal:workspace'];
    data.authorized_projects = projects.map(p => ({ ...p, effective_permissions: data.user.permissions }));
    vi.stubGlobal('fetch', async (url: string) => okResponse('nav', url.endsWith('/auth/session') ? data
      : url.endsWith('/projects') ? { items: projects } : { items: [], ready: true }));
    render(<App />);
    await user.click(await screen.findByRole('button', { name: '知识资产' }));
    await user.click(screen.getByRole('button', { name: '知识审校' }));
    expect(screen.getByRole('link', { name: '语义资产' })).toBeVisible();
    await user.click(screen.getByLabelText('收起侧栏'));
    const rail = within(screen.getByTestId('desktop-sidebar-collapsed'));
    expect(rail.getByLabelText('展开侧栏')).toHaveFocus();
    expect(rail.getByRole('link', { name: '个人设置' })).toBeVisible();
    await user.click(screen.getByTestId('header-project-context'));
    const filter = screen.getByRole('searchbox');
    expect(filter).toHaveFocus();
    await user.type(filter, 'P1');
    expect(screen.queryByTestId('project-option-p0')).toBeNull();
    await user.click(screen.getByTestId('project-option-p1'));
    await waitFor(() => expect(screen.getByTestId('header-project-context')).toHaveTextContent('项目1'));
    expect(screen.getByRole('button', { name: '知识资产' })).toHaveAttribute('aria-expanded', 'false');
    await user.click(screen.getByTestId('header-project-context'));
    await user.click(screen.getByTestId('project-option-p0'));
    await user.click(await screen.findByLabelText('展开侧栏'));
    expect(screen.getByRole('link', { name: '语义资产' })).toBeVisible();
    expect(screen.getByRole('link', { name: '演进工作台' })).toBeVisible();
  });

  it('filters search and tasks by project and confirms draft loss', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw?question=secret&page=2');
    const { data } = await defaultSessionResponse().json();
    const projects = [
      { project_id: 'dw', name: '甲项目', type: 'warehouse', status: 'active' },
      { project_id: 'kb', name: '乙项目', type: 'knowledge_only', status: 'active' },
    ];
    data.user.permissions = ['ask:chat', 'knowledge:assets', 'distill:manage'];
    data.authorized_projects = projects.map((project, i) => ({ ...project,
      effective_permissions: i ? ['ask:chat', 'knowledge:assets'] : data.user.permissions }));
    const requests: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      const ok = (data: unknown) => jsonResponse({ code: 'OK', data });
      if (url.endsWith('/auth/session')) return ok(data);
      if (url.endsWith('/projects')) return ok({ items: projects });
      if (url.includes('/cli-tasks/summary')) return ok(emptySummary('kb'));
      if (url.includes('/distillation/') || url.includes('/iam/')) {
        requests.push(url);
        return ok({ actionable_total: 37, by_source: {migration: 37}, by_stage: {evidence: 37} });
      }
      return ok({ ready: true, items: [] });
    });
    render(<App />);
    expect((await screen.findByText('今天想了解什么？')).parentElement).toHaveTextContent('向甲项目提问');
    expect(location.search).toBe('?page=2');
    await user.click(screen.getByRole('button', {name:'知识审校'}));
    expect(screen.getByRole('link',{name:'演进工作台'})).toHaveAttribute('href','/p/dw/distillation/all');
    expect(screen.getByRole('link',{name:'冷启动向导'})).toHaveAttribute('href','/p/dw/distillation/coldstart');
    expect(screen.queryByRole('link',{name:'用户纠错'})).toBeNull();
    await user.click(screen.getByRole('button', { name: '项目工作台' }));
    expect(screen.getByText('近期对话')).toBeVisible();
    screen.getByLabelText('收起侧栏').focus();
    await user.keyboard('{Enter}');
    expect(screen.getByLabelText('展开侧栏')).toHaveFocus();
    await user.keyboard('{Control>}k{/Control}');
    const search = screen.getByRole('searchbox');
    expect(search).toHaveFocus();
    for(const name of ['全部提案','自主演化','冷启动发现','用户纠错','知识缺口','B-C 语义对齐'])
      expect(screen.getByRole('link',{name})).toBeVisible();
    for(const [alias,sub] of [['演进工作台','all'],['冷启动向导','coldstart']]) {
      await user.type(search,alias);
      expect(within(screen.getByRole('dialog')).getByRole('link',{name:alias})).toHaveAttribute('href','/p/dw/distillation/'+sub);
      await user.clear(search);
    }
    await user.type(search, '数仓');
    expect(screen.getByText('数仓与血缘')).toBeVisible();
    await user.keyboard('{Escape}');
    expect(screen.getByLabelText('展开侧栏')).toHaveFocus();
    await user.keyboard('{Enter}');
    expect(screen.getByLabelText('收起侧栏')).toHaveFocus();
    expect(screen.getByText('项目工作台')).toHaveAttribute('aria-expanded', 'false');
    expect(requests).toEqual(['/api/v1/distillation/dw/inbox/summary']);
    expect(screen.getByLabelText('我的待办')).toHaveAttribute('title', '有 37 条知识待办');
    await user.click(screen.getByLabelText('我的待办'));
    const dialog = within(await screen.findByRole('dialog', { name: '我的待办' }));
    expect(await dialog.findByRole('link', { name: /知识待办/ })).toHaveTextContent('37');
    expect(requests).toEqual(['/api/v1/distillation/dw/inbox/summary']);
    await user.keyboard('{Escape}');
    await user.type(await askControl(user, '会话名称'), '未保存');
    for (const action of ['取消留在当前页', '放弃更改并离开']) {
      await user.click(screen.getByTestId('header-project-context'));
      await user.click(screen.getByTestId('project-option-kb'));
      expect(await askControl(user, '会话名称')).toHaveValue('未保存');
      await user.click(screen.getByText(action));
    }
    expect((await screen.findByText('今天想了解什么？')).parentElement).toHaveTextContent('向乙项目提问');
    expect(screen.getByTestId('header-project-context')).toHaveTextContent('乙项目');
    await user.keyboard('{Meta>}k{/Meta}');
    expect(screen.queryByText('数仓与血缘')).toBeNull();
    expect(screen.queryByText('全部提案')).toBeNull();
    await user.keyboard('{Escape}');
    await user.click(screen.getByLabelText('我的待办'));
    expect(await screen.findByText('暂无待办')).toBeVisible();
    expect(requests).toEqual(['/api/v1/distillation/dw/inbox/summary']);
    expect(screen.getByRole('button',{name:'我的待办'})).not.toHaveAttribute('title', '有 37 条知识待办');
  });

  it.each(['warehouse', 'knowledge_only', 'archived', 'no-ask'])('scopes bell counts and restores both dialogs from settings (%s)', async mode => {
    window.history.pushState({}, '', '/p/dw/settings');
    const user = userEvent.setup();
    const { data } = await defaultSessionResponse().json();
    const project = { project_id: 'dw', name: '订单项目', type: mode === 'knowledge_only' ? mode : 'warehouse',
      status: mode === 'archived' ? mode : 'active' };
    data.user.permissions = ['personal:workspace', ...(mode === 'no-ask' ? [] : ['ask:chat'])];
    data.authorized_projects = [{ ...project, effective_permissions: data.user.permissions }];
    const calls: RequestCache[] = [];
    vi.stubGlobal('fetch', async (url: string, options: RequestInit) => {
      if (url.endsWith('/auth/session')) return okResponse('user', data);
      if (url.endsWith('/projects')) return okResponse('projects', { items: [project] });
      if (url.endsWith('/chat/cli-tasks/summary?project_id=dw')) {
        calls.push(options.cache!);
        if (calls.length === 1) return jsonResponse({ code: 'UNAVAILABLE', request_id: 'req-summary', message: '暂不可用' }, 503);
        return okResponse('counts', { project_id: 'dw', as_of: '2026-01-01T00:00:00Z',
          next_expiry_at: '2026-01-01T00:15:00Z', total: 10,
          counts: { clarification: 1, metric_purpose: 2, physical_request: 3, query_plan: 4 } });
      }
      if (url.includes('/chat/clarifications?')) return okResponse('list', []);
      return okResponse('other', { ready: true, items: [], total: 0 });
    });
    render(<App />);
    await waitFor(() => expect(screen.getByTestId('header-project-context')).toHaveTextContent('订单项目'));
    await screen.findByRole('heading', { name: '个人设置' });
    const bell = screen.getByLabelText('我的待办');
    await user.click(bell);
    const tasks = within(screen.getByRole('dialog', { name: '我的待办' }));
    if (mode === 'archived' || mode === 'no-ask') {
      expect(await tasks.findByText('暂无待办')).toBeVisible();
      expect(calls).toEqual([]);
      return;
    }
    expect(await tasks.findByText(/req-summary/)).toBeVisible();
    expect(tasks.queryByText('暂无待办')).toBeNull();
    await user.click(tasks.getByText('重试'));
    const row = await tasks.findByRole('button', { name: /CLI 口径澄清/ });
    expect(row).toHaveTextContent('1');
    expect(calls).toEqual(['no-store', 'no-store']);
    if (mode === 'warehouse') {
      expect(tasks.getByRole('button', { name: /CLI 业务目的确认/ })).toHaveTextContent('2');
      expect(tasks.getByRole('button', { name: /CLI 物理核查声明/ })).toHaveTextContent('3');
      expect(tasks.getByRole('button', { name: /CLI 取数计划确认/ })).toHaveTextContent('4');
    } else expect(tasks.getAllByRole('button', { name: /CLI/ })).toHaveLength(1);
    expect(location.pathname).toBe('/p/dw/settings');
    await user.click(row);
    expect(screen.getAllByRole('dialog')).toHaveLength(2);
    await user.keyboard('{Escape}');
    expect(row).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(bell).toHaveFocus();
  });

  it('keeps CLI rows mounted and suppresses empty state while retrying a failed refresh', async () => {
    window.history.pushState({}, '', '/p/dw/settings');
    const user = userEvent.setup();
    const { data } = await defaultSessionResponse().json();
    const project = { project_id: 'dw', name: '订单项目', type: 'warehouse', status: 'active' };
    data.user.permissions = ['personal:workspace', 'ask:chat'];
    data.authorized_projects = [{ ...project, effective_permissions: data.user.permissions }];
    let summaryCalls = 0;
    let finishRetry!: (r: Response) => void;
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.endsWith('/auth/session')) return okResponse('user', data);
      if (url.endsWith('/projects')) return okResponse('projects', { items: [project] });
      if (url.endsWith('/chat/cli-tasks/summary?project_id=dw')) {
        summaryCalls++;
        if (summaryCalls === 1) {
          return okResponse('zero', { project_id: 'dw', as_of: '2026-01-01T00:00:00Z', next_expiry_at: null,
            total: 0, counts: { clarification: 0, metric_purpose: 0, physical_request: 0, query_plan: 0 } });
        }
        if (summaryCalls === 2) {
          return jsonResponse({ code: 'UNAVAILABLE', request_id: 'req-refresh-fail', message: '暂不可用' }, 503);
        }
        return new Promise<Response>(resolve => { finishRetry = resolve; });
      }
      if (url.includes('/chat/clarifications?')) return okResponse('list', []);
      return okResponse('other', { ready: true, items: [], total: 0 });
    });
    render(<App />);
    await waitFor(() => expect(screen.getByTestId('header-project-context')).toHaveTextContent('订单项目'));
    await user.click(screen.getByLabelText('我的待办'));
    const tasks = within(screen.getByRole('dialog', { name: '我的待办' }));
    const row = await tasks.findByRole('button', { name: /CLI 口径澄清/ });
    await user.click(row);
    await user.keyboard('{Escape}');
    expect(await tasks.findByText(/req-refresh-fail/)).toBeVisible();
    await user.click(tasks.getByText('重试'));
    expect(tasks.queryByText('暂无待办')).toBeNull();
    expect(row).toHaveTextContent('同步中');
    await act(async () => finishRetry(okResponse('ok', {
      project_id: 'dw', as_of: '2026-01-01T00:01:00Z', next_expiry_at: '2026-01-01T00:15:00Z',
      total: 1, counts: { clarification: 1, metric_purpose: 0, physical_request: 0, query_plan: 0 },
    })));
    expect(await tasks.findByRole('button', { name: /CLI 口径澄清/ })).toHaveTextContent('1');
  });

  it('loads authorized pending admissions on demand and retries failed counts', async () => {
    window.history.pushState({}, '', '/');
    const user = userEvent.setup();
    let count = 0;
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.endsWith('/auth/session')) return defaultSessionResponse();
      if (url.includes('/iam/users?status=pending')) {
        count++;
        return count === 1
          ? jsonResponse({ code: 'SERVICE_NOT_READY', message: '暂不可用', request_id: 'req_tasks' }, 503)
          : jsonResponse({ code: 'OK', data: { items: [], total: 7 } });
      }
      return jsonResponse({ code: 'OK', data: { ready: true, items: [] } });
    });
    render(<App />);
    await user.click(await screen.findByLabelText('我的待办'));
    expect(await screen.findByTestId('state-error')).toHaveTextContent('req_tasks');
    await user.click(within(screen.getByRole('dialog')).getByText('重试'));
    expect(await screen.findByRole('link', { name: /待准入用户/ })).toHaveTextContent('7');
    expect(count).toBe(2);
  });

  it('keeps the switcher usable but mounts only a verified project during A → B → C', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/a');
    const projects = ['a', 'b', 'c'].map(project_id => ({ project_id, name: `项目${project_id}`, type: 'warehouse', status: 'active' }));
    const ok = (data: unknown) => jsonResponse({ code: 'OK', data });
    const checks: Array<{ resolve: (r: Response) => void; signal: AbortSignal }> = [];
    const history: string[] = [];
    let initial = true;
    let tasksSignal: AbortSignal | undefined;
    let resolveTasks!: (r: Response) => void;
    vi.stubGlobal('fetch', async (url: string, options: RequestInit) => {
      if (url.endsWith('/auth/session')) return defaultSessionResponse();
      if (url.endsWith('/projects')) {
        if (initial) { initial = false; return ok({ items: projects }); }
        return new Promise<Response>(resolve => checks.push({ resolve, signal: options.signal! }));
      }
      if (url.includes('/chat/sessions?')) history.push(new URL(url, location.origin).searchParams.get('project_id')!);
      if (url.includes('/cli-tasks/summary')) return ok(emptySummary(url.split('=').at(-1)!));
      if (url.includes('/distillation/a/')) {
        tasksSignal = options.signal!;
        return new Promise<Response>(resolve => { resolveTasks = resolve; });
      }
      return ok({ ready: true, items: [], total: 0, actionable_total: 0, by_stage: {}, by_source: {} });
    });
    render(<App />);
    await askControl(user, '会话名称');
    await user.click(screen.getByLabelText('我的待办'));
    await screen.findByText('正在读取待办统计…');
    // Browser navigation while the task dialog is still open.
    window.history.pushState({ idx: 1 }, '', '/p/b');
    fireEvent.popState(window, { state: window.history.state });
    await waitFor(() => expect(checks).toHaveLength(1));
    expect(tasksSignal?.aborted).toBe(true);
    expect(screen.queryByLabelText('会话名称')).toBeNull();
    await user.click(screen.getByTestId('header-project-context'));
    await user.click(screen.getByTestId('project-option-c'));
    await waitFor(() => expect(checks).toHaveLength(2));
    expect(checks[0].signal.aborted).toBe(true);
    expect(history).toEqual(['a']);
    await act(async () => checks[1].resolve(ok({ items: projects })));
    await askControl(user, '会话名称');
    await user.click(screen.getByLabelText('我的待办'));
    await screen.findByText('暂无待办');
    await act(async () => {
      checks[0].resolve(ok({ items: [{ ...projects[1], status: 'archived' }] }));
      resolveTasks(ok({ actionable_total: 37, by_stage: {evidence:37}, by_source: {} }));
    });
    expect(screen.queryByText('37')).toBeNull();
    expect(screen.getByTestId('header-project-context')).toHaveTextContent('项目c');
    await user.keyboard('{Escape}');
    await user.click(screen.getByTestId('header-project-context'));
    await user.click(screen.getByTestId('project-option-b'));
    await waitFor(() => expect(checks).toHaveLength(3));
    await act(async () => checks[2].resolve(ok({ items: [projects[2]] })));
    expect(await screen.findByTestId('state-forbidden')).toBeVisible();
    expect(history).toEqual(['a', 'c']);
  });

  it('shares review failures and retries between the Bell and sidebar without reloading CLI counts', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw');
    const { data } = await defaultSessionResponse().json();
    data.user.permissions = ['ask:chat', 'distill:manage'];
    data.authorized_projects = [{project_id:'dw', effective_permissions:data.user.permissions}];
    let reads = 0;
    let cliReads = 0;
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.endsWith('/auth/session')) return okResponse('session',data);
      if (url.endsWith('/projects')) return okResponse('projects',{items:[{project_id:'dw',type:'warehouse',name:'数仓',status:'active'}]});
      if (url.endsWith('/inbox/summary')) return ++reads === 1
        ? jsonResponse({code:'UNAVAILABLE',request_id:'review-error',message:'请求失败'},503)
        : okResponse('review',{actionable_total:13,by_stage:{approval:13},by_source:{}});
      if (url.includes('/cli-tasks/summary')) {
        cliReads++;
        return okResponse('cli',emptySummary('dw'));
      }
      return okResponse('ok',{ready:true,items:[],total:0});
    });
    render(<App />);
    await user.click(await screen.findByRole('button',{name:'知识审校'}));
    const link = screen.getByRole('link',{name:'演进工作台'});
    const bell = screen.getByLabelText('我的待办');
    await user.click(bell);
    const tasks = within(screen.getByRole('dialog',{name:'我的待办'}));
    await tasks.findByText(/review-error/);
    expect(reads).toBe(1);
    await user.click(tasks.getByRole('button',{name:'重试'}));
    expect(await tasks.findByRole('link',{name:/知识待办/})).toHaveTextContent('13');
    expect(bell).toHaveTextContent('13');
    expect(link).toHaveTextContent('13');
    expect(reads).toBe(2);
    expect(cliReads).toBe(1);
  });

  it('hides platform project settings from a project manager in navigation and search', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw');
    const { data } = await defaultSessionResponse().json();
    data.user.permissions = ['ask:chat', 'iam:grant_users'];
    data.authorized_projects = [{ project_id: 'dw', effective_permissions: data.user.permissions }];
    vi.stubGlobal('fetch', async (url: string) => jsonResponse({ code: 'OK', data: url.endsWith('/auth/session') ? data :
      url.endsWith('/projects') ? { items: [{ project_id: 'dw', name: '数仓', type: 'warehouse', status: 'active' }] } : { ready: true, items: [] } }));
    render(<App />);
    await user.click(await screen.findByText('管理与设置'));
    expect(screen.getByText('权限与运维')).toBeVisible();
    expect(screen.queryByText('项目设置')).toBeNull();
    await user.keyboard('{Control>}k{/Control}');
    const dialog = within(screen.getByRole('dialog'));
    expect(dialog.getByText('权限与运维')).toBeVisible();
    expect(dialog.queryByText('项目设置')).toBeNull();
  });

  it.each(['ZONE_B_SCOPE_DENIED', 'IAM_PRIVILEGE_ESCALATION_DENIED', 'IAM_PERMISSION_DENIED', 'revoked', 'expired'])
    ('distinguishes a local task refusal from confirmed access loss (%s)', async mode => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw');
    const { data } = await defaultSessionResponse().json();
    const project = { project_id: 'dw', type: 'warehouse', name: '隔离项目', status: 'active' };
    let sessionChanged = false;
    let checks = 0;
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.endsWith('/auth/session')) {
        checks++;
        if (checks > 1 && mode === 'revoked') data.user.status = 'pending';
        return jsonResponse({ code: 'OK', data });
      }
      if (url.endsWith('/projects')) return jsonResponse({ code: 'OK', data: { items: [project] } });
      if (!sessionChanged && url.endsWith('/inbox/summary')) return okResponse('ok', {actionable_total: 0, by_stage: {}, by_source: {}});
      if (url.includes('/distillation/')) return jsonResponse({ code: mode === 'revoked' ? 'IAM_PERMISSION_DENIED' : mode, request_id: 'denied', message: '权限变化' }, mode === 'expired' ? 401 : 403);
      return jsonResponse({ code: 'OK', data: { ready: true, items: [], total: 0 } });
    });
    render(<App />);
    await user.type(await askControl(user, '会话名称'), '私人草稿');
    sessionChanged = true;
    await user.click(screen.getByLabelText('我的待办'));
    act(() => dispatchReviewSummaryRefresh('dw'));
    if (mode === 'expired') {
      expect(await screen.findByTestId('login-expired-notice')).toHaveTextContent('denied');
      expect(localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBeNull();
    } else if (mode === 'revoked') {
      expect(await screen.findByText(/等待管理员准入审批/)).toBeVisible();
      expect(checks).toBe(2);
    } else {
      expect(await within(screen.getByRole('dialog', {name:'我的待办'})).findByTestId('state-forbidden')).toHaveTextContent('denied');
      expect(screen.getByDisplayValue('私人草稿')).toBeVisible();
      expect(checks).toBe(mode === 'IAM_PERMISSION_DENIED' ? 2 : 1);
      return;
    }
    expect(screen.queryByDisplayValue('私人草稿')).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByText('隔离项目')).toBeNull();
  });

  it('discards a dirty project after a silent grant check confirms project revocation', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw');
    const { data } = await defaultSessionResponse().json();
    data.user.permissions = ['ask:chat', 'distill:manage'];
    data.authorized_projects = [{ project_id: 'dw', effective_permissions: data.user.permissions }];
    let sessionChanged = false;
    let checks = 0;
    let finish!: (res: Response) => void;
    const pending = new Promise<Response>(resolve => { finish = resolve; });
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.endsWith('/auth/session')) return ++checks === 1 ? jsonResponse({ code: 'OK', data }) : pending;
      if (url.endsWith('/projects')) return jsonResponse({ code: 'OK', data: { items: [
        { project_id: 'dw', name: '隔离数仓', type: 'warehouse', status: 'active' },
      ] } });
      if (!sessionChanged && url.endsWith('/inbox/summary')) return okResponse('ok', {actionable_total: 0, by_stage: {}, by_source: {}});
      if (url.includes('/distillation/')) return jsonResponse({ code: 'IAM_PERMISSION_DENIED', message: '重新核验' }, 403);
      return jsonResponse({ code: 'OK', data: { ready: true, items: [] } });
    });
    render(<App />);
    await user.type(await askControl(user, '会话名称'), '待核验的输入');
    sessionChanged = true;
    await user.click(screen.getByLabelText('我的待办'));
    act(() => dispatchReviewSummaryRefresh('dw'));
    await waitFor(() => expect(checks).toBe(2));
    expect(screen.getByDisplayValue('待核验的输入')).toBeVisible();
    await act(async () => finish(jsonResponse({ code: 'OK', data: { ...data, authorized_projects: [] } })));
    expect(await screen.findByTestId('state-forbidden')).toHaveTextContent('IAM_PERMISSION_DENIED');
    expect(screen.queryByDisplayValue('待核验的输入')).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByTestId('btn-logout')).toBeVisible();
    expect(localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBe('test.jwt.token');
  });

  it('removes the old project before a replacement identity resolves and ignores late history', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw');
    let sessions = 0;
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>(resolve => { finish = resolve; });
    let historySignal: AbortSignal | undefined;
    vi.stubGlobal('fetch', async (url: string, options: RequestInit) => {
      if (url.endsWith('/auth/session')) return ++sessions === 1 ? defaultSessionResponse() : pending;
      if (url.includes('/chat/sessions?')) {
        historySignal = options.signal ?? undefined;
        await pending;
        return jsonResponse({ code: 'OK', data: { items: [{ project_id: 'dw', session_id: 'late', title: '旧会话' }] } });
      }
      if (url.endsWith('/projects')) return jsonResponse({ code: 'OK', data: { items: [
        { project_id: 'dw', name: '原项目', type: 'warehouse', status: 'active' },
      ] } });
      return jsonResponse({ code: 'OK', data: { ready: true, items: [] } });
    });
    render(<App />);
    await user.type(await askControl(user, '会话名称'), '切换前草稿');
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'replacement');
    fireEvent(window, new StorageEvent('storage', { key: AUTH_TOKEN_STORAGE_KEY }));
    expect(screen.queryByDisplayValue('切换前草稿')).toBeNull();
    expect(screen.queryByText('原项目')).toBeNull();
    expect(historySignal?.aborted).toBe(true);
    const { data } = await defaultSessionResponse().json();
    data.user.permissions = ['personal:workspace'];
    data.user.display_name = '新成员';
    data.session_id = 'fresh';
    finish(jsonResponse({ code: 'OK', data }));
    expect(await screen.findByTestId('state-forbidden')).toBeVisible();
    expect(screen.queryByText('旧会话')).toBeNull();
    expect(screen.queryByText('原项目')).toBeNull();
  });

  it.each(['password', 'dingtalk'])('announces %s in the sidebar and lets Tab reach the header', async method => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/');
    stubEmptyWorkspace(() => okResponse('req_ok', { ...version, ...ready, detail: 'ready' }, 'ok'), method);
    render(<App />);

    const nav = within(await screen.findByTestId('desktop-sidebar'));
    const label = method === 'password' ? '账号密码登录' : '钉钉登录';
    expect(nav.getByText(label)).toHaveClass('sr-only');
    const logout = nav.getByRole('button', { name: '退出登录' });
    logout.focus();
    await user.tab();
    expect(screen.getByTestId('header-project-context')).toHaveFocus();
    await user.tab({ shift: true });
    expect(logout).toHaveFocus();
    await user.keyboard('{Control>}k{/Control}');
    expect(screen.getByRole('searchbox')).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(logout).toHaveFocus();
  });

  it('shows readiness outage banner with request_id and recovers when retried', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/');

    let readyAttempt = 0;
    stubEmptyWorkspace(url => {
      if (url.includes('/api/v1/system/version')) return okResponse('req_ver_2', version);
      if (++readyAttempt === 1) return jsonResponse({
        code: 'SERVICE_NOT_READY', message: 'Database dependency check failed', request_id: 'req_ready_fail_1',
        data: {
          status: 'not_ready', ready: false, checks: { database: 'unreachable', migrations: 'unknown' },
          migration_head: null, expected_migration_head: migration, detail: 'Database dependency check failed',
          checked_at_utc: '2026-12-14T00:00:00Z',
        },
      }, 503);
      return okResponse('req_ready_ok_2', ready, 'ready');
    });

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('system-alert-banner')).toHaveTextContent('req_ready_fail_1');
    });

    await user.click(screen.getByRole('button', { name: '重试检查' }));

    await waitFor(() => {
      expect(screen.queryByTestId('system-alert-banner')).not.toBeInTheDocument();
    });
    await user.click(screen.getByLabelText('查看版本与就绪状态'));
    expect(screen.getByTestId('version-status-dialog')).toHaveTextContent('依赖就绪');
  });

  it('preserves active project draft when another project permissions change', async () => {
    const user = userEvent.setup();
    let projectBGrants = ['ask:chat'];
    let sessionCalls = 0;
    window.history.pushState({}, '', '/p/proj_a');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          sessionCalls += 1;
          return Promise.resolve(activeSessionResponse('req_sess_multi', {
            session_id: 'sess_multi_1',
            user: {
              user_id: 'usr_member_1', username: 'member-1', display_name: '项目成员',
              role_id: 'user', role_name: '项目成员',
              permissions: ['ask:chat', 'personal:workspace'],
            },
            authorized_projects: [
              { project_id: 'proj_a', effective_permissions: ['ask:chat', 'personal:workspace'] },
              { project_id: 'proj_b', effective_permissions: projectBGrants },
            ],
            credential_status: {
              litellm_sk_bound: true,
              litellm_sk_masked: 'sk-***',
            },
          }));
        }
        if (url.includes('/api/v1/projects')) {
          return Promise.resolve(okResponse('req_proj_multi', {
            items: [
              { project_id: 'proj_a', name: '项目甲', type: 'warehouse', status: 'active' },
              { project_id: 'proj_b', name: '项目乙', type: 'warehouse', status: 'active' },
            ],
            total: 2,
          }));
        }
        if (url.includes('/api/v1/chat/sessions?')) {
          return Promise.resolve(okResponse('req_hist_ok', { items: [], total: 0, total_pages: 1 }, 'ok'));
        }
        if (url.includes('/api/v1/me/agent-model-bindings')) {
          return Promise.resolve(okResponse('req_models', { bound: true, runners: [] }, 'ok'));
        }
        if (url.includes('/api/v1/me/skills')) {
          return Promise.resolve(okResponse('req_skills', { items: [] }, 'ok'));
        }
        return Promise.resolve(okResponse('req_ok', { ready: true, build_aligned: true, items: [] }, 'ok'));
      }),
    );

    render(<App />);

    const draftBox = await screen.findByLabelText('问数草稿');
    await user.type(draftBox, '留在甲项目的未发送草稿');
    expect(draftBox).toHaveValue('留在甲项目的未发送草稿');

    const beforeCalls = sessionCalls;
    projectBGrants = ['ask:chat', 'knowledge:assets'];
    window.dispatchEvent(new Event('focus'));

    await waitFor(() => {
      expect(sessionCalls).toBeGreaterThan(beforeCalls);
    });
    expect(screen.getByLabelText('问数草稿')).toHaveValue('留在甲项目的未发送草稿');
  });

  it('keeps sidebar history retry control reachable when session history returns 403', async () => {
    const user = userEvent.setup();
    let historyCalls = 0;
    window.history.pushState({}, '', '/p/proj_a');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(defaultSessionResponse());
        }
        if (url.includes('/api/v1/projects')) {
          return Promise.resolve(okResponse('req_proj_retry', {
            items: [{ project_id: 'proj_a', name: '项目甲', type: 'warehouse', status: 'active' }],
            total: 1,
          }));
        }
        if (url.includes('/api/v1/chat/sessions?')) {
          historyCalls += 1;
          if (historyCalls === 1) {
            return Promise.resolve(
              jsonResponse({ code: 'CHAT_FORBIDDEN', message: '暂无权读取历史', request_id: 'req_hist_403' }, 403),
            );
          }
          return Promise.resolve(okResponse('req_hist_ok', { items: [], total: 0, total_pages: 1 }, 'ok'));
        }
        return Promise.resolve(okResponse('req_ok', { ready: true, build_aligned: true, items: [] }, 'ok'));
      }),
    );

    render(<App />);

    const retryBtn = await screen.findByRole('button', { name: '重试列表' });
    expect(retryBtn).toBeVisible();
    await user.click(retryBtn);
    expect(await screen.findByText('暂无近期对话')).toBeVisible();
    expect(historyCalls).toBe(2);
  });

  it('does not overwrite global or corrupt sidebar preferences during project resolution and preserves explicit group collapse', async () => {
    const user = userEvent.setup();
    const globalKey = 'semantica_sidebar:["usr_test_1",null]';
    const projKey = 'semantica_sidebar:["usr_test_1","proj_a"]';
    localStorage.setItem(globalKey, JSON.stringify({ collapsed: false, expanded: true, groups: ['governance'], closed: [] }));
    localStorage.setItem(projKey, '{corrupt-json');

    let resolveProjects!: (res: Response) => void;
    let projectsCalls = 0;
    const projectsPending = new Promise<Response>(done => { resolveProjects = done; });
    window.history.pushState({}, '', '/p/proj_a/knowledge');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) return Promise.resolve(defaultSessionResponse());
        if (url.includes('/api/v1/projects')) {
          projectsCalls += 1;
          if (projectsCalls === 1) return projectsPending;
          return Promise.resolve(okResponse('req_proj_a_remount', {
            items: [{ project_id: 'proj_a', name: '项目甲', type: 'warehouse', status: 'active' }],
            total: 1,
          }));
        }
        if (url.includes('/api/v1/documents/')) return Promise.resolve(okResponse('req_docs', { items: [], folders: [], total: 0 }, 'ok'));
        if (url.includes('/api/v1/chat/sessions?')) return Promise.resolve(okResponse('req_hist', { items: [], total: 0, total_pages: 1 }, 'ok'));
        return Promise.resolve(okResponse('req_ok', { ready: true, build_aligned: true, items: [] }, 'ok'));
      }),
    );

    const firstMount = render(<App />);
    await screen.findByText(/正在核验项目/);
    // Global prefs must remain untouched while project is unresolved
    expect(JSON.parse(localStorage.getItem(globalKey)!).groups).toEqual(['governance']);

    resolveProjects(okResponse('req_proj_a', {
      items: [{ project_id: 'proj_a', name: '项目甲', type: 'warehouse', status: 'active' }],
      total: 1,
    }));

    // Default /knowledge subView resolves breadcrumb & active sidebar item (N1)
    await waitFor(() => {
      expect(screen.getByTestId('header-session-pill')).toHaveTextContent('知识资产 / 业务文档');
    });
    const sidebar = within(screen.getByTestId('desktop-sidebar'));
    expect(sidebar.getByRole('link', { name: '业务文档' })).toHaveAttribute('aria-current', 'page');
    // Corrupt JSON was not auto-overwritten on passive load (B1)
    expect(localStorage.getItem(projKey)).toBe('{corrupt-json');

    // Explicitly collapse active group 知识资产 and verify it persists across remount (B2)
    await user.click(sidebar.getByRole('button', { name: '知识资产' }));
    expect(sidebar.queryByRole('link', { name: '业务文档' })).toBeNull();
    expect(JSON.parse(localStorage.getItem(projKey)!).closed).toContain('knowledge');
    firstMount.unmount();

    render(<App />);
    await waitFor(() => {
      const remountedSidebar = within(screen.getByTestId('desktop-sidebar'));
      expect(remountedSidebar.getByRole('button', { name: '知识资产' })).toHaveAttribute('aria-expanded', 'false');
      expect(remountedSidebar.queryByRole('link', { name: '业务文档' })).toBeNull();
    });
  });
});
