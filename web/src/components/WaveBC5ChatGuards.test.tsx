import { deferredResponse } from '../test/httpFixtures';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { App } from '../App';
import { shouldBlockNavigation } from './UnsavedChanges';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

const root = '/api/v1/chat/sessions';
const msg = root + '/s1/messages/m1/';
const project = {
  project_id: 'proj_dw',
  name: '数仓甲',
  type: 'warehouse',
  default_dialect: 'Presto',
  status: 'active',
};
const item = {
  session_id: 's1',
  title: '核查销售',
  project_id: 'proj_dw',
  model_id: 'text',
  agent_runner: 'pi',
  dialect: 'Presto',
  lifecycle: 'active',
};
const item2 = {
  session_id: 's2',
  title: '其他会话',
  project_id: 'proj_dw',
  model_id: 'text',
  agent_runner: 'pi',
  dialect: 'Presto',
  lifecycle: 'active',
};
const sql = "SELECT id FROM dw.sales.orders WHERE dt = '2025-01-01' AND os = 'Android'";
const pass = { passed: true };
const summary = {
  version: 'v1',
  sha256: '8d58d6e7fbfb44967af46929e84debf3f44134182ddf45f7e966a813ecf6c361',
  release_id: 'rel1',
  dialect: 'Presto',
  mapping_commit: 'c123',
  batch: 'b456',
  expires_at: Math.floor(Date.now() / 1000) + 800,
  request_type: 'business_metric',
  target_names: ['销售额'],
  target_refs: ['metric:销售'],
  dependency_digest: 'b'.repeat(64),
  selected_refs: ['metric:销售'],
  refs: ['dataset:订单'],
  preview_limit: 20,
  row_limit: null,
  filters: ["os = 'Android'"],
  time_filters: ["dt = '2025-01-01'"],
  tables: ['dw.sales.orders'],
  partitions: ['dt'],
  result_target: '个人结果文件',
};
const plan = {
  valid: true,
  normalized_sql: sql,
  dialect: 'Presto',
  checks: { syntax: pass, catalog_schema: pass, partition_filter: pass },
  errors: [],
  plan_summary: summary,
};
const shared = {
  share_id: 'share-1',
  project_id: 'proj_dw',
  release_id: 'rel1',
  question_summary: '分享问题摘要',
  answer_summary: '分享回答摘要',
  created_at: '2026-01-01T00:00:00Z',
  expires_at: '2099-01-01T00:00:00Z',
};

function ok(data: unknown) {
  return new Response(JSON.stringify({ code: 'OK', message: 'success', request_id: 'req_test', data }));
}

function frame(seq: number, event: string, fields: object = {}) {
  return { event, data: { session_id: 's1', run_id: 'run1', message_id: 'm1', seq, ...fields } };
}

function setupApp(
  handler: (path: string, method: string, init?: RequestInit) => Response | Promise<Response>,
  search = '',
  extraSessions: (typeof item)[] = [],
) {
  const permissions = ['ask:chat', 'personal:workspace'];
  const events = [
    frame(1, 'session.ready', { release_id: 'rel1' }),
    frame(2, 'sql.validated', {
      sql,
      dialect: 'Presto',
      ready_to_execute: true,
      checks: { syntax_readonly: pass, catalog_schema: pass, partition_filter: pass },
      plan_summary: summary,
    }),
    frame(3, 'run.completed'),
  ];
  window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'test.jwt.token');
  window.history.pushState({}, '', '/p/proj_dw' + search);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (path: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      if (path.startsWith(msg) || path.includes('/shares/')) {
        return handler(path, method, init);
      }
      if (path.includes('/corrections?') && method !== 'POST') {
        return handler(path, method, init);
      }
      if (path.includes('/attachments') || path.endsWith('/me/skills')) {
        return ok({ items: [] });
      }
      if (path.endsWith('/auth/session')) {
        return ok({
          session_id: 'login',
          user: { user_id: 'u1', display_name: '成员', status: 'active', permissions },
          authorized_projects: [{ ...project, effective_permissions: permissions }],
          credential_status: { litellm_sk_bound: true, dtb_dev_key_bound: true },
        });
      }
      if (path.endsWith('/projects')) return ok({ items: [project], total: 1 });
      if (path.endsWith('/me/agent-model-bindings')) {
        return ok({
          bound: true,
          runners: [
            {
              agent_id: 'pi',
              display_name: 'Pi',
              selected_model_ids: ['text', 'vision'],
              models: [
                { model_id: 'text', vision_supported: false, thinking_levels: [] },
                { model_id: 'vision', vision_supported: true, thinking_levels: ['high'] },
              ],
            },
          ],
        });
      }
      if (path.split('?')[0] === root + '/s1') {
        return ok({
          ...item,
          runs: [{ content: '查安卓销量', status: 'completed', message_id: 'm1', run_id: 'run1', events }],
        });
      }
      for (const extra of extraSessions) {
        if (path.split('?')[0] === root + '/' + extra.session_id) {
          return ok({ ...extra, runs: [] });
        }
      }
      if (path.startsWith(root)) return handler(path, method, init);
      return ok({ ready: true, items: [] });
    }),
  );
  render(<App />);
  return userEvent.setup();
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
  sessionStorage.clear();
});

it('masks sensitive summary while keeping in-flight clone alive, recovers recheck after failure, and keeps expiry active', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const { promise: pendingClone, resolve: resolveClone } = deferredResponse();
  let shareReads = 0;
  let recheckDeferred = deferredResponse();
  let recheckSignal: AbortSignal | undefined;
  const shortShared = { ...shared, expires_at: new Date(Date.now() + 30000).toISOString() };
  let cloneSignal: AbortSignal | undefined;
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  try {
    const user = setupApp((path, method, init) => {
      if (method === 'POST' && path.includes('/clone')) {
        cloneSignal = init?.signal ?? undefined;
        return pendingClone;
      }
      if (path.includes('/shares/')) {
        shareReads += 1;
        if (shareReads === 1) return ok(shortShared);
        recheckSignal = init?.signal ?? undefined;
        if (shareReads === 2 || shareReads >= 3) return recheckDeferred.promise;
        return ok(shortShared);
      }
      return ok({ items: [], total: 0, total_pages: 1 });
    }, '?share=share-1');

    const userReal = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await screen.findByText(shortShared.answer_summary);
    await userReal.selectOptions(screen.getByLabelText('克隆问数模型'), 'vision');
    await userReal.click(screen.getByRole('button', { name: '克隆到我的会话' }));
    expect(screen.getByRole('button', { name: /正在克隆/ })).toBeDisabled();

    // Backgrounding hides sensitive summary immediately while keeping CloneForm & in-flight POST alive.
    hidden.mockReturnValue(true);
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(screen.queryByText(shortShared.answer_summary)).toBeNull();
    expect(screen.queryByText(shortShared.question_summary)).toBeNull();
    expect(screen.getByText('正在核验分享…')).toBeVisible();
    expect(screen.getByLabelText('克隆问数模型')).toHaveValue('vision');
    expect(cloneSignal?.aborted).toBe(false);

    // Returning to foreground keeps summary masked until recheck GET completes.
    hidden.mockReturnValue(false);
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(shareReads).toBe(2);
    expect(screen.queryByText(shortShared.answer_summary)).toBeNull();
    expect(cloneSignal?.aborted).toBe(false);

    // 8s timeout during recheck aborts old GET and keeps CloneForm + masked summary;
    // late resolution of the timed-out GET must NOT unmask the summary.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(8500);
    });
    expect(screen.getByText(/暂时无法核验分享，已隐藏摘要/)).toBeVisible();
    expect(screen.getByLabelText('克隆问数模型')).toHaveValue('vision');
    expect(recheckSignal?.aborted).toBe(true);
    expect(cloneSignal?.aborted).toBe(false);
    expect(screen.getByRole('button', { name: /正在克隆/ })).toBeDisabled();
    await act(async () => {
      recheckDeferred.resolve(ok(shortShared));
    });
    expect(screen.queryByText(shortShared.answer_summary)).toBeNull();

    // Window focus triggers a fresh recheck that masks during flight and unmasks on 200 OK.
    recheckDeferred = deferredResponse();
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(shareReads).toBe(3);
    expect(screen.queryByText(shortShared.answer_summary)).toBeNull();
    await act(async () => {
      recheckDeferred.resolve(ok(shortShared));
    });
    expect(await screen.findByText(shortShared.answer_summary)).toBeVisible();

    // If the clone request fails (non-revocation 500), foreground recheck resumes immediately
    // and keeps summary masked while in-flight; even if recheck returns 500, CloneForm stays mounted.
    recheckDeferred = deferredResponse();
    const readsBeforeError = shareReads;
    await act(async () => {
      resolveClone(new Response('', { status: 500 }));
    });
    expect(await screen.findByText(/克隆未确认/)).toBeVisible();
    await waitFor(() => expect(shareReads).toBeGreaterThan(readsBeforeError));
    expect(screen.queryByText(shortShared.answer_summary)).toBeNull();
    await act(async () => {
      recheckDeferred.resolve(new Response('', { status: 500 }));
    });
    expect(await screen.findByText(/暂时无法核验分享，已隐藏摘要/)).toBeVisible();
    expect(screen.getByLabelText('克隆问数模型')).toHaveValue('vision');

    // Expiry timer still fires after clone failure and unmounts the snapshot + CloneForm.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(25000);
    });
    expect(await screen.findByText('分享已失效或无权访问。')).toBeVisible();
    expect(screen.queryByRole('button', { name: '克隆到我的会话' })).toBeNull();
    void user;
  } finally {
    hidden.mockRestore();
  }
});

it.each([403, 404])('revokes share immediately on %i recheck even while clone is in-flight or form is dirty', async status => {
  const { promise: pendingClone } = deferredResponse();
  let shareReads = 0;
  let cloneSignal: AbortSignal | undefined;
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  try {
    const user = setupApp((path, method, init) => {
      if (method === 'POST' && path.includes('/clone')) {
        cloneSignal = init?.signal ?? undefined;
        return pendingClone;
      }
      if (path.includes('/shares/')) {
        shareReads += 1;
        return shareReads === 1 ? ok(shared) : new Response('', { status });
      }
      return ok({ items: [], total: 0, total_pages: 1 });
    }, '?share=share-1');

    await screen.findByText(shared.answer_summary);
    await user.selectOptions(screen.getByLabelText('克隆问数模型'), 'vision');
    await user.click(screen.getByRole('button', { name: '克隆到我的会话' }));
    expect(screen.getByRole('button', { name: /正在克隆/ })).toBeDisabled();

    hidden.mockReturnValue(true);
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    hidden.mockReturnValue(false);
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });

    expect(await screen.findByText('分享已失效或无权访问。')).toBeVisible();
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
    expect(screen.queryByRole('button', { name: '克隆到我的会话' })).toBeNull();
    expect(cloneSignal?.aborted).toBe(true);
  } finally {
    hidden.mockRestore();
  }
});

it.each([403, 404, 410])('unmounts share immediately when clone POST returns %i in the same batch as an in-flight recheck GET 200 (B5)', async status => {
  const cloneDeferred = deferredResponse();
  const recheckDeferred = deferredResponse();
  let shareReads = 0;
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  try {
    const user = setupApp((path, method) => {
      if (method === 'POST' && path.includes('/clone')) return cloneDeferred.promise;
      if (path.includes('/shares/')) {
        shareReads += 1;
        return shareReads === 1 ? ok(shared) : recheckDeferred.promise;
      }
      return ok({ items: [], total: 0, total_pages: 1 });
    }, '?share=share-1');

    await screen.findByText(shared.answer_summary);
    await user.click(screen.getByRole('button', { name: '克隆到我的会话' }));
    expect(screen.getByRole('button', { name: /正在克隆/ })).toBeDisabled();

    // Start an in-flight recheck GET #2 while clone POST is pending.
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(shareReads).toBe(2);

    // Resolve clone POST (403/404/410) and recheck GET (200) together in the same batch.
    await act(async () => {
      cloneDeferred.resolve(new Response('', { status }));
      recheckDeferred.resolve(ok(shared));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(await screen.findByText('分享已失效或无权访问。')).toBeVisible();
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
    expect(screen.queryByRole('button', { name: '克隆到我的会话' })).toBeNull();
    expect(shareReads).toBe(2);
  } finally {
    hidden.mockRestore();
  }
});

it('preserves dirty clone form selections while masking sensitive summary across visibilitychange', async () => {
  let shareReads = 0;
  const recheck = deferredResponse();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  try {
    const user = setupApp((path) => {
      if (path.includes('/shares/')) {
        shareReads += 1;
        return shareReads === 1 ? ok(shared) : recheck.promise;
      }
      return ok({ items: [], total: 0, total_pages: 1 });
    }, '?share=share-1');

    await screen.findByText(shared.answer_summary);
    const modelSelect = screen.getByLabelText('克隆问数模型');
    await user.selectOptions(modelSelect, 'vision');
    expect(modelSelect).toHaveValue('vision');

    hidden.mockReturnValue(true);
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
    expect(screen.getByLabelText('克隆问数模型')).toHaveValue('vision');

    hidden.mockReturnValue(false);
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
    expect(screen.getByLabelText('克隆问数模型')).toHaveValue('vision');

    await act(async () => {
      recheck.resolve(ok(shared));
    });
    expect(await screen.findByText(shared.answer_summary)).toBeVisible();
    expect(screen.getByLabelText('克隆问数模型')).toHaveValue('vision');
  } finally {
    hidden.mockRestore();
  }
});

it('does not report false dirty state after revalidation clears a modified plan when draft matches edit baseline (N2)', async () => {
  const planSql = sql + ' LIMIT 5';
  const modifiedPlan = { ...plan, normalized_sql: planSql };
  const user = setupApp((path) => {
    if (path.startsWith(msg + 'revalidate-sql')) {
      return new Response(
        JSON.stringify({
          code: 'SQL_VALIDATION_FAILED',
          message: '校验失败',
          request_id: 'req_val',
          data: { errors: ['字段不存在'], checks: {} },
        }),
        { status: 422 },
      );
    }
    if (path.startsWith(msg)) return ok({ plan: modifiedPlan, executions: [] });
    if (path.split('?')[0] === root) return ok({ items: [item], total: 1, total_pages: 1 });
    return ok({ items: [] });
  });

  await user.click(await screen.findByRole('button', { name: '核查销售' }));
  await user.click(await screen.findByRole('button', { name: '编辑 SQL' }));
  expect(screen.getByLabelText('待校验 SQL')).toHaveValue(planSql);

  // Trigger revalidation without editing the draft; 422 clears plan to null, falling back to source.text.
  await user.click(screen.getByRole('button', { name: '重新校验' }));
  await screen.findByText(/字段不存在/);

  const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
  await user.click(screen.getByRole('button', { name: '取消编辑' }));
  expect(confirmSpy).not.toHaveBeenCalled();
  expect(screen.queryByLabelText('待校验 SQL')).toBeNull();
});

it('does not report false dirty state after direct revalidation fails on an expired modified plan (N2)', async () => {
  const planSql = sql + ' LIMIT 5';
  const expiredModifiedPlan = {
    ...plan,
    normalized_sql: planSql,
    plan_summary: { ...summary, expires_at: 111 },
  };
  const user = setupApp((path) => {
    if (path.startsWith(msg + 'revalidate-sql')) {
      return new Response(
        JSON.stringify({
          code: 'SQL_VALIDATION_FAILED',
          message: '校验失败',
          request_id: 'req_val2',
          data: { errors: ['必须保留时间过滤'], checks: {} },
        }),
        { status: 422 },
      );
    }
    if (path.startsWith(msg)) return ok({ plan: expiredModifiedPlan, executions: [] });
    if (path.split('?')[0] === root) return ok({ items: [item], total: 1, total_pages: 1 });
    return ok({ items: [] });
  });

  await user.click(await screen.findByRole('button', { name: '核查销售' }));
  expect(await screen.findByText(/计划已过期/)).toBeVisible();

  // Click "重新校验" directly without entering edit mode first; failure opens edit mode cleanly.
  await user.click(screen.getByRole('button', { name: '重新校验' }));
  await screen.findByText(/必须保留时间过滤/);
  expect(screen.getByLabelText('待校验 SQL')).toHaveValue(planSql);

  const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
  await user.click(screen.getByRole('button', { name: '取消编辑' }));
  expect(confirmSpy).not.toHaveBeenCalled();
  expect(screen.queryByLabelText('待校验 SQL')).toBeNull();
});

it.each([
  {
    name: 'blocks same-URL session selection change when page scope is dirty',
    currentLocation: { pathname: '/p/proj_dw', search: '', state: { chatSelection: 's1' } },
    nextLocation: { pathname: '/p/proj_dw', search: '', state: { chatSelection: 's2' } },
    historyAction: 'PUSH',
    scopes: ['page' as const],
    expected: true,
  },
  {
    name: 'blocks same-URL new ask link when page scope is dirty',
    currentLocation: { pathname: '/p/proj_dw', search: '', state: { chatSelection: null } },
    nextLocation: { pathname: '/p/proj_dw', search: '', state: { chatSelection: null } },
    historyAction: 'PUSH',
    scopes: ['page' as const],
    expected: true,
  },
  {
    name: 'allows same-URL session switch when only project scope is dirty',
    currentLocation: { pathname: '/p/proj_dw', search: '', state: { chatSelection: 's1' } },
    nextLocation: { pathname: '/p/proj_dw', search: '', state: { chatSelection: 's2' } },
    historyAction: 'PUSH',
    scopes: ['project' as const],
    expected: false,
  },
  {
    name: 'allows same-URL POP without switching session',
    currentLocation: { pathname: '/p/proj_dw', search: '', state: { chatSelection: 's1' } },
    nextLocation: { pathname: '/p/proj_dw', search: '', state: { chatSelection: 's2' } },
    historyAction: 'POP',
    scopes: ['page' as const],
    expected: false,
  },
  {
    name: 'allows same-URL navigation without chatSelection',
    currentLocation: { pathname: '/p/proj_dw', search: '', state: null },
    nextLocation: { pathname: '/p/proj_dw', search: '', state: { focusSkill: true } },
    historyAction: 'PUSH',
    scopes: ['page' as const],
    expected: false,
  },
  {
    name: 'blocks same-project share navigation for project scope',
    currentLocation: { pathname: '/p/proj_dw', search: '', state: null },
    nextLocation: { pathname: '/p/proj_dw', search: '?share=share-1', state: null },
    historyAction: 'PUSH',
    scopes: ['project' as const],
    expected: true,
  },
  {
    name: 'allows redirect to /login',
    currentLocation: { pathname: '/p/proj_dw', search: '', state: null },
    nextLocation: { pathname: '/login', search: '', state: null },
    historyAction: 'REPLACE',
    scopes: ['page' as const, 'project' as const],
    expected: false,
  },
])('shouldBlockNavigation: $name', ({ currentLocation, nextLocation, historyAction, scopes, expected }) => {
  expect(shouldBlockNavigation({ currentLocation, nextLocation, historyAction }, scopes)).toBe(expected);
});

it('guards unsaved SQL edits in QueryCard across cancel, same-URL session switches, new ask, and askAgain in new session (B6)', async () => {
  let postSessions = 0;
  const user = setupApp(
    (path, method) => {
      if (path.includes('/corrections?')) {
        return ok({
          items: [
            {
              receipt_id: 'rec1',
              message_id: 'm1',
              status: 'adopted_effective',
              adoption: 'accepted',
              target_entity_ref: 'metric:销售',
            },
          ],
        });
      }
      if (method === 'POST' && path.split('?')[0] === root) {
        postSessions += 1;
        return ok({ ...item2, session_id: 's_created', title: '新会话' });
      }
      if (path.split('?')[0] === root) {
        return ok({ items: [item, item2], total: 2, total_pages: 1 });
      }
      return ok({ plan, executions: [] });
    },
    '',
    [item2],
  );

  await user.click(await screen.findByRole('button', { name: '核查销售' }));
  await user.click(await screen.findByRole('button', { name: '编辑 SQL' }));

  const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
  // Clean cancel exits immediately without confirmation.
  await user.click(screen.getByRole('button', { name: '取消编辑' }));
  expect(confirmSpy).not.toHaveBeenCalled();

  // Dirty the SQL draft.
  await user.click(screen.getByRole('button', { name: '编辑 SQL' }));
  await user.type(screen.getByLabelText('待校验 SQL'), ' LIMIT 5');

  // 1) Cancelling edit prompts confirmation; declining preserves draft.
  await user.click(screen.getByRole('button', { name: '取消编辑' }));
  expect(confirmSpy).toHaveBeenCalledTimes(1);
  expect(screen.getByLabelText('待校验 SQL')).toHaveValue(sql + ' LIMIT 5');

  // 2) Clicking another session in sidebar (same pathname+search, state.chatSelection='s2') is blocked; cancelling stays.
  await user.click(screen.getByRole('button', { name: '其他会话' }));
  await user.click(await screen.findByRole('button', { name: '取消留在当前页' }));
  expect(screen.getByLabelText('待校验 SQL')).toHaveValue(sql + ' LIMIT 5');

  // 3) Clicking "新建问数" (same pathname+search, state.chatSelection=null) is blocked; cancelling stays.
  await user.click(screen.getByRole('link', { name: '新建问数' }));
  await user.click(await screen.findByRole('button', { name: '取消留在当前页' }));
  expect(screen.getByLabelText('待校验 SQL')).toHaveValue(sql + ' LIMIT 5');

  // 4) Clicking "在新会话提问" (direct askAgain(..., true)) prompts window.confirm; declining does not POST.
  await user.click(screen.getByRole('button', { name: '在新会话提问' }));
  expect(confirmSpy).toHaveBeenCalledTimes(2);
  expect(postSessions).toBe(0);
  expect(screen.getByLabelText('待校验 SQL')).toHaveValue(sql + ' LIMIT 5');

  // 5) Confirming departure via sidebar switch discards SQL draft and opens the target session.
  await user.click(screen.getByRole('button', { name: '其他会话' }));
  await user.click(await screen.findByRole('button', { name: '放弃更改并离开' }));
  expect(await screen.findByRole('heading', { name: '其他会话' })).toBeVisible();
  expect(screen.queryByLabelText('待校验 SQL')).toBeNull();
});
