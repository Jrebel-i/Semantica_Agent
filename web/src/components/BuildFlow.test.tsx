import { projectFixture } from '../test/projectFixtures';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { components } from '../api/schema.generated';
import type { ProjectItem } from '../lib/projectsApi';
import { parseWorkbenchPath, sanitizeWorkbenchSearch } from '../lib/routes';
import { WorkbenchView } from './WorkbenchView';

type BuildItem = components['schemas']['BuildItem'];
const created = '2026-12-15T02:00:00Z';
const running: BuildItem = {
  storage_backend: 'postgresql',
  job_id: 'job_a', mode: 'full', trigger_reason: '更新口径', status: 'running',
  stage: 'vectors', created_at: created, graph_count: 4, graph_total: 4, chunk_count: 2,
  chunk_total: 7, reused_chunks: 0, a_version: 'docs_a', b_version: null, c_commit: 'commit_a',
  release_id: null, failure: null,
};
const published: BuildItem = {
  ...running, job_id: 'job_previous', status: 'succeeded', stage: 'published',
  chunk_count: 7, release_id: 'release_previous', c_commit: 'commit_previous',
  storage_backend: 'postgresql', integrity: 'verified',
};
function response(data: unknown, status = 200, code = 'OK') {
  return Response.json({ code, request_id: 'req_build', message: code, data }, { status });
}

function page(items: BuildItem[] = [], current: BuildItem | null = null,
  report: components['schemas']['BuildPage']['report'] = null, verified = true) {
  return response({
    root_cause_count: 0,
    impacts_verified: verified,
    items, page: 1, page_size: 20, total: items.length, total_pages: items.length ? 1 : 0,
    active_job_id: items.find(job => job.status === 'running')?.job_id ?? null, current, report,
  } satisfies components['schemas']['BuildPage']);
}

function view(id = 'kb', status: ProjectItem['status'] = 'active', allowed = true,
  tab = 'pipeline', type: ProjectItem['type'] = 'knowledge_only', permissions = ['builds:manage'], path = `/p/${id}/builds/${tab}`) {
  const project = projectFixture({ project_id: id, type, status, name: id }, created);
  return (
    <MemoryRouter>
      <WorkbenchView
        route={parseWorkbenchPath(path)}
        activeProject={project}
        session={{
          session_id: 'session', expires_at_utc: created,
          user: {
            user_id: 'user', username: 'user', display_name: '维护者', auth_method: 'sso',
            status: 'active', role_id: 'maintainer', role_name: '维护者', permissions: ['builds:manage'],
          },
          authorized_projects: [{ project_id: id, effective_permissions: allowed ? permissions : [] }],
        }}
        clientBuild={null} versionState={null} readinessState={null}
        isRefreshingStatus={false} onRefreshStatus={() => {}}
      />
    </MemoryRouter>
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('selects a build locally and refreshes only the jobs read view', async () => {
  const latest: BuildItem = { ...published, job_id: 'job_latest', release_id: 'release_latest', c_commit: 'commit_latest' };
  const fetch = vi.fn().mockImplementation(() => page([latest, published], latest));
  vi.stubGlobal('fetch', fetch);
  render(view());
  expect(await screen.findByRole('table', { name: '构建记录' })).toBeVisible();
  expect(screen.getByRole('article')).toHaveTextContent('commit_latest');
  await userEvent.click(screen.getByRole('button', { name: '查看详情 · job_previous' }));
  expect(screen.getByRole('article')).toHaveTextContent('commit_previous');
  expect(fetch).toHaveBeenCalledTimes(1);
  await userEvent.click(screen.getByRole('button', { name: '刷新构建记录' }));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  expect(fetch.mock.calls[1][0]).toBe(fetch.mock.calls[0][0]);
  expect(fetch.mock.calls[1][1]?.method ?? 'GET').toBe('GET');
});

it('focuses an already-loaded active job locally without issuing an extra GET request', async () => {
  const fetch = vi.fn().mockImplementation(() => page([running, published], published));
  vi.stubGlobal('fetch', fetch);
  render(view());
  expect(await screen.findByRole('table', { name: '构建记录' })).toBeVisible();
  await userEvent.click(screen.getByRole('button', { name: '查看详情 · job_previous' }));
  expect(screen.getByRole('article')).toHaveTextContent('commit_previous');
  await userEvent.click(screen.getByRole('button', { name: /查看进行中的任务/ }));
  expect(screen.getByRole('article')).toHaveTextContent('commit_a');
  expect(screen.getByRole('article')).toHaveFocus();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('shows the unknown impact warning on an unverifiable release', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(page([published], published, null, false)));
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  expect(await screen.findByText('当前发布清单摘要无法核验，影响状态未知')).toBeVisible();
});

async function startBuild(name = '全量构建') {
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name }));
  const start = screen.getByRole('button', { name: '开始构建' });
  expect(start).toBeDisabled();
  await user.type(screen.getByLabelText('触发原因'), ' 更新口径 ');
  await user.click(start);
}

it('keeps the build reason and keyboard focus after cancelling a backdrop dismissal', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page());
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(view());
  expect(screen.getByRole('heading', { level: 1, name: '双轨构建' })).toBeVisible();
  expect(screen.getByText('正在读取构建记录…')).toBeVisible();
  const trigger = await screen.findByRole('button', { name: '全量构建' });
  await user.click(trigger);
  const input = screen.getByLabelText('触发原因');
  await user.type(input, '修复口径');
  await user.click(screen.getByRole('dialog').previousElementSibling!);
  await user.click(screen.getByRole('button', { name: '继续编辑' }));
  expect(input).toHaveFocus();
  expect(input).toHaveValue('修复口径');
  await user.keyboard('{Escape}');
  await user.click(screen.getByRole('button', { name: '放弃更改' }));
  expect(trigger).toHaveFocus();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('requires a confirmed first full build, polls the two indexes and never requests DTB', async () => {
  const completed = { ...published, job_id: running.job_id, c_commit: running.c_commit, release_id: 'release_a' };
  const fetch = vi.fn().mockResolvedValueOnce(page()).mockResolvedValueOnce(response(running))
    .mockResolvedValueOnce(page([running])).mockImplementation(() => page([completed], completed));
  vi.stubGlobal('fetch', fetch);
  render(view());
  expect(await screen.findByText(/首次发布请先全量构建/)).toBeVisible();
  expect(screen.getByRole('button', { name: '增量构建' })).toBeDisabled();
  await startBuild();
  expect(await screen.findByText(/向量索引 2 \/ 7/)).toBeVisible();
  expect(screen.getByText(/图索引 4 \/ 4/)).toBeVisible();
  expect(screen.getByRole('button', { name: '全量构建' })).toBeDisabled();
  await waitFor(() => expect(screen.getByText(/当前生效版本/)).toHaveTextContent('release_a'),
    { timeout: 3500 });
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([
    '/api/v1/builds/kb/jobs?page=1&page_size=20', '/api/v1/builds/kb/jobs',
    '/api/v1/builds/kb/jobs?page=1&page_size=20', '/api/v1/builds/kb/jobs?page=1&page_size=20',
  ]);
  expect(fetch.mock.calls[1][1]).toMatchObject({
    method: 'POST', body: JSON.stringify({ mode: 'full', trigger_reason: '更新口径' }),
  });
});

it('focuses a competing build on conflict, keeps the published version after failure and allows retry', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([], published))
    .mockResolvedValueOnce(response({ job_id: running.job_id }, 409, 'BUILD_QUEUE_LOCKED'))
    .mockResolvedValueOnce(page([running], published))
    .mockResolvedValueOnce(page([{ ...running, stage: 'failed', status: 'failed', failure: '校验失败' }], published));
  vi.stubGlobal('fetch', fetch);
  render(view());
  await screen.findByText(/当前生效版本/);
  await startBuild();
  const conflict = await screen.findByRole('article');
  expect(conflict).toHaveTextContent('job_a');
  expect(screen.getByRole('button', { name: '增量构建' })).toBeDisabled();
  await waitFor(() => expect(conflict).toHaveFocus());
  expect(screen.getByText(/当前生效版本/)).toHaveTextContent('release_previous');
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '刷新构建记录' }));
  expect(await screen.findByText(/校验失败/)).toBeVisible();
  expect(screen.getByText(/当前生效版本/)).toHaveTextContent('release_previous');
  await user.click(screen.getByRole('button', { name: '重试全量构建' }));
  expect(screen.getByLabelText('触发原因')).toHaveValue('更新口径');
  expect(fetch).toHaveBeenCalledTimes(4);
});

it('drops late responses and allows only read access after switching to an archived project', async () => {
  let resolve!: (v: Response) => void;
  const late = new Promise<Response>(done => { resolve = done; });
  const fetch = vi.fn().mockReturnValueOnce(late).mockResolvedValueOnce(page([published], published));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(view());
  rerender(view('other', 'archived'));
  expect(await screen.findByText(/当前生效版本/)).toHaveTextContent('release_previous');
  await act(async () => resolve(page([running])));
  expect(screen.queryByText(/job_a/)).toBeNull();
  expect(screen.getByRole('button', { name: '全量构建' })).toBeDisabled();
  rerender(view('other', 'active', false));
  expect(screen.queryByText(/release_previous/)).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('reconciles an uncertain submission through history without posting twice', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page()).mockRejectedValueOnce(new Error('connection lost'))
    .mockResolvedValueOnce(page([running]));
  vi.stubGlobal('fetch', fetch);
  render(view());
  await screen.findByText(/首次发布请先全量构建/);
  await startBuild();
  expect(await screen.findByText(/向量索引 2 \/ 7/)).toBeVisible();
  expect(fetch.mock.calls.map(([, options]) => options.method)).toEqual(['GET', 'POST', 'GET']);
});

it('retains the trigger reason for corrections and drops a late submission after changing project', async () => {
  let resolve!: (value: Response) => void;
  const late = new Promise<Response>(done => { resolve = done; });
  const fetch = vi.fn().mockResolvedValueOnce(page()).mockResolvedValueOnce(response(null, 409, 'BUILD_INPUT_INVALID'))
    .mockReturnValueOnce(late).mockResolvedValueOnce(page([published], published));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(view());
  await screen.findByText(/首次发布请先全量构建/);
  await startBuild();
  expect(await screen.findByText('BUILD_INPUT_INVALID')).toBeVisible();
  expect(screen.getByLabelText('触发原因')).toHaveValue(' 更新口径 ');
  await userEvent.click(screen.getByRole('button', { name: '开始构建' }));
  rerender(view('other'));
  expect(await screen.findByText(/当前生效版本/)).toHaveTextContent('release_previous');
  await act(async () => resolve(response(running)));
  expect(screen.queryByText(/job_a/)).toBeNull();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(4);
});

it('keeps the previous page visible but disables writes on read failures, then retries the requested page', async () => {
  const history = { total: 21, total_pages: 2, page_size: 20, current: published, active_job_id: null };
  const fetch = vi.fn().mockResolvedValueOnce(response({ ...history, items: [published], page: 1 }))
    .mockResolvedValueOnce(response(null, 503, 'UNAVAILABLE'))
    .mockResolvedValueOnce(response({ ...history, items: [{ ...published, job_id: 'job_old' }], page: 2 }));
  vi.stubGlobal('fetch', fetch);
  render(view());
  await userEvent.click(await screen.findByRole('button', { name: '下一页' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('UNAVAILABLE');
  expect(screen.getByRole('rowheader', { name: /job_previous/ })).toBeVisible();
  expect(screen.getByRole('button', { name: '全量构建' })).toBeDisabled();
  await userEvent.click(screen.getByRole('button', { name: /重试/ }));
  expect(await screen.findByRole('rowheader', { name: /job_old/ })).toBeVisible();
  expect(fetch.mock.calls[2][0]).toBe('/api/v1/builds/kb/jobs?page=2&page_size=20');
});

const failed: BuildItem = {
  ...running, mode: 'incremental', status: 'failed', stage: 'failed', failure: '分区失效', reused_chunks: 3,
};
const report: components['schemas']['BuildDiff'] = {
  job_id: failed.job_id, base_release_id: published.release_id!, base_snapshot_id: 'base_b',
  target_snapshot_id: 'target_b', scope_hash: 'scope_a', c_commit: 'commit_a', a_snapshot: 'docs_a',
  rules_version: 'v1', policy_version: 'strict', generated_at: created, gate: 'blocked', stale: true,
  counts: { UNCHANGED: 2, ADDED: 1, MODIFIED: 1, REMOVED: 0 },
  entries: [{
    table_ref: 'sales.core.orders', diff_type: 'MODIFIED', risk: 'L3', reasons: ['分区列缺失'],
    evidence: ['B1:orders'], paths: ['orders.ds → metric.sales'], fields: ['ds DATE → ∅'],
  }],
  disabled: { 'metric.sales': ['依赖分区失效'] }, affected: ['metric.sales'], impact_known: false,
  documents: [], next_cursor: null,
};

it('submits incremental builds, preserves the reason when a full rebuild is required and shows document impact', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([failed], published, {
    ...report, documents: ['撤回 docs_old'], base_snapshot_id: null, target_snapshot_id: null,
    disabled: {}, entries: [], stale: false,
  })).mockResolvedValueOnce(response(null, 409, 'FULL_BUILD_REQUIRED'))
    .mockResolvedValueOnce(response(running)).mockResolvedValueOnce(page([running], published));
  vi.stubGlobal('fetch', fetch);
  render(view());
  await startBuild('增量构建');
  expect(fetch.mock.calls[1][1].body).toEqual(JSON.stringify({ mode: 'incremental', trigger_reason: '更新口径' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('请改用全量构建');
  expect(screen.getByLabelText('触发原因')).toHaveValue(' 更新口径 ');
  await userEvent.click(screen.getByRole('button', { name: '取消' }));
  await userEvent.click(screen.getByRole('button', { name: '放弃更改' }));
  expect(screen.getByText(/复用向量 3/)).toBeVisible();
  expect(screen.getByText(/撤回 docs_old/)).toBeVisible();
  expect(screen.getByText(/metric.sales/)).toBeVisible();
  await userEvent.click(screen.getByRole('button', { name: '重试增量构建' }));
  await userEvent.click(screen.getByRole('button', { name: '开始构建' }));
  expect(fetch.mock.calls[2][1].body).toEqual(fetch.mock.calls[1][1].body);
});

function diff(id = 'dw', allowed = true) {
  return view(id, 'active', allowed, 'diff', 'warehouse');
}

it('shows the release comparison, pins risk and pagination to the job, and restores the table selection', async () => {
  const result = (next_cursor: number | null) => page([failed], published, { ...report, next_cursor });
  const fetch = vi.fn().mockResolvedValueOnce(result(null)).mockResolvedValueOnce(result(50))
    .mockResolvedValueOnce(result(null)).mockResolvedValueOnce(result(50));
  vi.stubGlobal('fetch', fetch);
  render(diff());
  expect(await screen.findByText(/base_b/)).toBeVisible();
  expect(screen.getByText(/基准 B.*base_b.*候选 B.*target_b/)).toBeVisible();
  for (const text of ['未变 2', '新增 1', '修改 1', '删除 0', '全局阻断', '报告已过期',
    '影响范围未知', '依赖分区失效']) {
    expect(screen.getByText(new RegExp(text))).toBeVisible();
  }
  const user = userEvent.setup();
  await user.selectOptions(screen.getByLabelText('风险等级'), 'L3');
  const table = await screen.findByRole('button', { name: /sales.core.orders/ });
  expect(table).toHaveTextContent('L3');
  await user.click(table);
  for (const text of ['ds DATE → ∅', '分区列缺失', 'B1:orders', 'orders.ds → metric.sales']) {
    expect(screen.getByText(text)).toBeVisible();
  }
  await user.click(screen.getByRole('button', { name: '返回表列表' }));
  expect(table).toHaveFocus();
  expect(screen.getByLabelText('风险等级')).toHaveValue('L3');
  await user.click(screen.getByRole('button', { name: '下一页' }));
  await user.click(await screen.findByRole('button', { name: '上一页' }));
  expect(fetch.mock.calls.slice(1).map(([url]) => url)).toEqual([0, 50, 0].map(
    cursor => `/api/v1/builds/dw/jobs?job_id=job_a&risk=L3&cursor=${cursor}&cause_version=2`,
  ));
});

it('never invents deletion counts after a failed input, ignores old projects and guards direct diff links', async () => {
  let resolve!: (value: Response) => void;
  const fetch = vi.fn().mockReturnValueOnce(new Promise<Response>(done => { resolve = done; }))
    .mockResolvedValueOnce(page([{ ...failed, failure: '来源截断' }], published));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(diff());
  rerender(diff('other'));
  expect(await screen.findByText(/来源截断/)).toBeVisible();
  await act(async () => resolve(page([failed], published, report)));
  expect(screen.getByText(/暂无可比较的快照/)).toBeVisible();
  expect(screen.queryByText(/删除|base_b/)).toBeNull();
  rerender(diff('other', false));
  rerender(view('kb', 'active', true, 'diff'));
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('opens the chosen historical job, retries the same report and clears it after permission loss', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([failed], published))
    .mockResolvedValueOnce(response(null, 503, 'UNAVAILABLE'))
    .mockResolvedValueOnce(page([published], published, report))
    .mockResolvedValueOnce(response(null, 403, 'IAM_PERMISSION_DENIED'));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  const link = await screen.findByRole('link', { name: '查看历史快照追溯' });
  expect(link).toHaveAttribute('href', '/p/dw/builds/diff?job_id=job_a');
  await userEvent.click(link);
  rerender(diff());
  expect(await screen.findByRole('alert')).toHaveTextContent('UNAVAILABLE');
  await userEvent.click(screen.getByRole('button', { name: /重试/ }));
  expect(await screen.findByText(/base_b/)).toBeVisible();
  await userEvent.click(screen.getByRole('button', { name: '刷新快照差异' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('IAM_PERMISSION_DENIED');
  expect(screen.queryByText(/base_b/)).toBeNull();
  expect(fetch.mock.calls.slice(1).map(([url]) => url)).toEqual(
    Array(3).fill('/api/v1/builds/dw/jobs?job_id=job_a&cursor=0&cause_version=2'),
  );
});

const current = { ...published, job_id: 'job_new', release_id: 'release_new', a_version: 'docs_new',
  b_version: 'snapshot_new', c_commit: 'commit_new' };
const previous = { ...published, b_version: 'snapshot_previous' };
const preview = {
  current: {
    document_mode: 'bootstrap', online_recall: true,
    storage_backend: 'postgresql', integrity: 'verified',
    release_id: current.release_id, a_version: current.a_version, b_version: current.b_version,
    c_commit: current.c_commit, mapping_sha256: 'mapping_new', graph_version: 'graph_new', vector_version: 'vector_new',
  },
  target: {
    document_mode: 'bootstrap', online_recall: true,
    storage_backend: 'postgresql', integrity: 'verified',
    release_id: 'release_previous', a_version: 'docs_a', b_version: 'snapshot_previous', c_commit: 'commit_previous',
    mapping_sha256: 'mapping_previous', graph_version: 'graph_previous', vector_version: 'vector_previous',
  },
  dependencies: ['metric.sales → orders'], disabled: ['metric.cost'], pending: true,
} satisfies components['schemas']['RollbackPreview'];

it('links to the exact release for dimension checks only while debug is granted', async () => {
  const job = { ...published, release_id: 'a'.repeat(32) };
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(page([job], job)));
  const { rerender } = render(view('kb', 'active', true, 'pipeline', 'knowledge_only', ['builds:manage', 'retrieval:debug']));
  expect(await screen.findByRole('link', { name: /核对维值与检索/ })).toHaveAttribute('href', '/p/kb/retrieval?release_id=' + job.release_id);
  rerender(view());
  expect(screen.queryByRole('link', { name: /核对维值与检索/ })).toBeNull();
});

it('reports the actual active release if the rollback target has been superseded', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([current, previous], current))
    .mockResolvedValueOnce(response(preview)).mockResolvedValueOnce(response(preview))
    .mockResolvedValueOnce(page([current, previous], current));
  vi.stubGlobal('fetch', fetch);
  render(view());
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  await userEvent.click(await screen.findByRole('button', { name: '确认回滚' }));
  expect(await screen.findByRole('alert')).toHaveTextContent(/回滚目标.*实际生效.*release_new/);
  expect(screen.queryByText(/已回滚/)).toBeNull();
});

it('distinguishes active and candidate batches and gates the unified review link', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(page([failed], current, report)));
  render(view('dw', 'active', true, 'diff', 'warehouse', ['builds:manage', 'knowledge:assets', 'distill:manage']));
  expect(await screen.findByText(/当前生效 B.*snapshot_new/)).toBeVisible();
  expect(screen.getByText(/当前生效发布影响/)).toBeVisible();
  expect(screen.getByText(/候选构建对比报告.*job_a.*target_b/)).toBeVisible();
  expect(screen.getByRole('link', { name: '进入 B-C 对齐审校' })).toHaveAttribute('href', '/p/dw/distillation/alignment?job_id=job_a&b_version=target_b');
  expect(screen.getByRole('link', { name: /metric.sales/ })).toHaveAttribute('href', '/p/dw/distillation/alignment?job_id=job_a&b_version=target_b&entity_ref=metric.sales');
});

it.each([['B2', '?b_version=B2'], ['sk-hidden', ''], ['../B2', ''], ['B2/route', '']])('passes only public B-version locators %s', (batch, expected) => {
  expect(sanitizeWorkbenchSearch('?b_version=' + batch)).toBe(expected);
});

it('opens the current B_latest queue from historical B2 and reviews and ignores the B3 finding', async () => {
  const user = userEvent.setup();
  const rights = ['builds:manage', 'distill:manage', 'knowledge:assets'];
  const candidate = { ...report, target_snapshot_id: 'B2', stale: false };
  const root = '/api/v1/distillation/dw/alignment';
  const target = { reconcile_side: 'c_head', target_ref: 'metric.refunds', diff_fingerprint: 'a'.repeat(64) };
  const record = { ...target, scope_epoch: 3, ignore_id: 'ignore3', reason: '工作台人工忽略',
    ignored_at: '2026-12-01T00:00:00Z', ignored_by: 'u1' };
  let ignored = false;
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes('/builds/')) return response({ current, items: [failed], report: candidate, impacts_verified: true });
    if (url === root) return response({ b_version: 'B3', reconcile_side: 'c_head', processed: 1, failed: 0, remaining: 0,
      items: [{ ...target, scope_epoch: 3, target: target.target_ref, direction: 'b_to_c', diff_kind: 'missing_column',
        severity: 'hard', state: ignored ? 'ignored' : 'open', reason: '退款列缺失', evidence: [], proposal_id: 'repair' }] });
    if (url === root + '/ignores') {
      if (init?.method !== 'POST') return response({ items: [record] });
      ignored = true;
      return response(record);
    }
    if (url.endsWith('/items/repair')) return response({ project_id: 'dw', proposal_id: 'repair', source: 'b_zone_alignment',
      title: '修复退款指标', status: 'pending_review', b_snapshot_ref: 'B3', current_revision: 1, base_commits: {},
      files: [], file_paths: [], revisions: [], decisions: [], field_pairs: [], evidence_refs: [], affected_metrics: [], ambiguous_candidates: [] });
    return response({ items: [], total: 0 });
  });
  vi.stubGlobal('fetch', fetch);
  const mounted = render(view('dw', 'active', true, 'diff', 'warehouse', rights));
  const link = await screen.findByRole('link', { name: '核对 metric.sales' });
  expect(link).toHaveAttribute('href', '/p/dw/distillation/alignment?job_id=job_a&b_version=B2&entity_ref=metric.sales');
  await user.click(link);
  mounted.rerender(view('dw', 'active', true, 'diff', 'warehouse', rights, '/p/dw/distillation/alignment'));
  expect(screen.getByText('B-C 持续对齐工作台')).toBeVisible();
  expect(await screen.findByText('B_latest · B3')).toBeVisible();
  expect(screen.getByText('metric.refunds')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '核对提案 repair' }));
  expect(await screen.findByText('修复退款指标')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '返回对齐结果' }));
  await user.click(await screen.findByRole('button', { name: '忽略该指纹' }));
  expect(await screen.findByRole('button', { name: '取消忽略' })).toBeEnabled();
  const write = fetch.mock.calls.find(([url, init]) => url === root + '/ignores' && init?.method === 'POST');
  expect(JSON.parse(String(write?.[1]?.body))).toEqual({ ...target, expected_scope_epoch: 3, reason: '工作台人工忽略' });
});

it('compares both complete releases before rollback and refreshes the current release without dropping pending work', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([current, previous], current))
    .mockResolvedValueOnce(response(preview)).mockResolvedValueOnce(response(preview))
    .mockResolvedValueOnce(page([current, previous], previous));
  vi.stubGlobal('fetch', fetch);
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  const dialog = await screen.findByRole('dialog');
  for (const release of [preview.current, preview.target]) {
    for (const value of [release.release_id, release.a_version, release.b_version, release.c_commit,
      release.mapping_sha256, release.graph_version, release.vector_version]) {
      expect(dialog).toHaveTextContent(value!);
    }
  }
  for (const text of ['冷启动 · 在线召回开启', 'Mapping', 'metric.sales → orders', 'metric.cost', '草稿', '待发布']) {
    expect(dialog).toHaveTextContent(text);
  }
  const url = '/api/v1/builds/dw/snapshots/release_previous/rollback';
  expect(fetch.mock.calls.map(([path, options]) => [path, options.method]).slice(1)).toEqual([[url, 'GET']]);
  await userEvent.click(screen.getByRole('button', { name: '确认回滚' }));
  expect(fetch.mock.calls[2]).toEqual([url, expect.objectContaining({
    method: 'POST', body: JSON.stringify({ expected_release_id: 'release_new' }),
  })]);
  expect(await screen.findByText('当前生效版本 · release_previous')).toBeVisible();
  expect(fetch.mock.calls[3][0]).toBe('/api/v1/builds/dw/jobs?page=1&page_size=20&cause_version=2');
  expect(screen.getByRole('status')).toHaveTextContent('待发布');
  expect(screen.queryByRole('dialog')).toBeNull();
});

it('discards a stale rollback preview and reloads the baseline before another comparison', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([previous], current))
    .mockResolvedValueOnce(response({ ...preview, current: { ...preview.current, release_id: 'release_changed' } }))
    .mockResolvedValueOnce(page([previous], { ...current, release_id: 'release_changed' }));
  vi.stubGlobal('fetch', fetch);
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('版本已变化');
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(await screen.findByText('当前生效版本 · release_changed')).toBeVisible();
  expect(fetch.mock.calls.map(([, options]) => options.method)).toEqual(['GET', 'GET', 'GET']);
});

it('closes rollback confirmation on a competing build and blocks retries until it finishes', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([previous], current))
    .mockResolvedValueOnce(response(preview)).mockResolvedValueOnce(response(null, 409, 'BUILD_QUEUE_LOCKED'))
    .mockResolvedValueOnce(page([running, previous], current));
  vi.stubGlobal('fetch', fetch);
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  await userEvent.click(await screen.findByRole('button', { name: '确认回滚' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('BUILD_QUEUE_LOCKED');
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(await screen.findByRole('button', { name: /查看进行中的任务/ })).toBeVisible();
  expect(screen.getByRole('button', { name: '对比并回滚' })).toBeDisabled();
  expect(screen.getByText('当前生效版本 · release_new')).toBeVisible();
});

it('ignores late rollback comparisons across projects and clears all versions when permission is revoked', async () => {
  let resolve!: (value: Response) => void;
  const fetch = vi.fn().mockResolvedValueOnce(page([previous], current))
    .mockReturnValueOnce(new Promise<Response>(done => { resolve = done; }))
    .mockResolvedValueOnce(page([previous], current))
    .mockResolvedValueOnce(response(null, 403, 'IAM_PERMISSION_DENIED'));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  rerender(view('other', 'active', true, 'pipeline', 'warehouse'));
  await act(async () => resolve(response(preview)));
  expect(screen.queryByRole('dialog')).toBeNull();
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('IAM_PERMISSION_DENIED');
  expect(screen.queryByText(/release_new/)).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(4);
});

it('keeps the confirmed rollback target visible and hides stale current badge when reloading history fails', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([current, previous], current))
    .mockResolvedValueOnce(response(preview)).mockResolvedValueOnce(response(preview))
    .mockResolvedValueOnce(response(null, 503, 'UNAVAILABLE'));
  vi.stubGlobal('fetch', fetch);
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  expect(await screen.findByText('当前生效')).toBeVisible();
  await userEvent.click(screen.getByRole('button', { name: '对比并回滚' }));
  await userEvent.click(screen.getByRole('button', { name: '确认回滚' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('UNAVAILABLE');
  expect(screen.getByRole('status')).toHaveTextContent('回滚目标 release_previous · 待回读生效版本');
  expect(screen.queryByText(/当前生效版本|已回滚/)).toBeNull();
  expect(screen.queryByText('当前生效')).toBeNull();
  expect(screen.getByRole('button', { name: '全量构建' })).toBeDisabled();
});

it('hides stale current badge after 409 RELEASE_CHANGED when reloading history fails', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([current, previous], current))
    .mockResolvedValueOnce(response(null, 409, 'RELEASE_CHANGED'))
    .mockResolvedValueOnce(response(null, 503, 'UNAVAILABLE'));
  vi.stubGlobal('fetch', fetch);
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  expect(await screen.findByText('当前生效')).toBeVisible();
  await userEvent.click(screen.getByRole('button', { name: '对比并回滚' }));
  expect(await screen.findByText(/RELEASE_CHANGED/)).toBeVisible();
  expect(screen.queryByText('当前生效')).toBeNull();
});

it('reports storage, integrity and vector reuse per release, including a full build with zero reuse', async () => {
  const full: BuildItem = { ...current, reused_chunks: 0 };
  const incremental: BuildItem = { ...previous, mode: 'incremental', reused_chunks: 6 };
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(page([incremental], full)));
  render(view());
  expect(await screen.findAllByText('检索后端 · PostgreSQL')).toHaveLength(2);
  expect(screen.getByText('复用向量 0')).toBeVisible();
  const oldBuild = screen.getByRole('article');
  expect(oldBuild).toHaveTextContent('检索后端 · PostgreSQL');
  expect(oldBuild).toHaveTextContent('复用向量 6');
  expect(oldBuild).toHaveTextContent('完整性 · 已通过');
  expect(oldBuild).toHaveTextContent('维值索引 · 随构建状态未单独上报');
  await userEvent.click(screen.getByRole('button', { name: '增量构建' }));
  expect(screen.getByRole('dialog')).not.toHaveTextContent(/双库|两库/);
});

it.each([
  ['verified', '已通过', 'postgresql'],
  ['pending', '待校验', 'postgresql'],
  ['failed', '校验失败', 'postgresql'],
  [undefined, '未记录', 'postgresql'],
  ['verified', '已通过', undefined],
] as const)('checks rollback integrity %s (%s) for storage %s', async (integrity, label, storage_backend) => {
  const comparison = {
    ...preview,
    current: { ...preview.current, reused_chunks: 0 },
    target: { ...preview.target, storage_backend, reused_chunks: 4, integrity },
  };
  const fetch = vi.fn().mockResolvedValueOnce(page([previous], current))
    .mockResolvedValueOnce(response(comparison));
  vi.stubGlobal('fetch', fetch);
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  const dialog = await screen.findByRole('dialog');
  expect(dialog).toHaveTextContent(/当前生效 · release_new.*PostgreSQL.*复用向量 0.*完整性 · 已通过/);
  expect(dialog).toHaveTextContent(/回滚目标 · release_previous.*复用向量 4/);
  expect(dialog).toHaveTextContent(new RegExp('回滚目标.*检索后端 · ' + (storage_backend ? 'PostgreSQL' : '未记录')));
  expect(dialog).toHaveTextContent(`完整性 · ${label}`);
  const confirm = screen.getByRole('button', { name: '确认回滚' });
  if (integrity === 'verified' && storage_backend) {
    expect(confirm).toBeEnabled();
  } else {
    expect(dialog).toHaveTextContent('回滚目标不可用');
    expect(confirm).toBeDisabled();
    await userEvent.click(confirm);
    expect(fetch.mock.calls.map(([, opts]) => opts.method)).toEqual(['GET', 'GET']);
  }
});

it('explains an unavailable rollback index and keeps the current release without submitting', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([previous], current))
    .mockResolvedValueOnce(response(null, 409, 'ROLLBACK_UNAVAILABLE'))
    .mockResolvedValueOnce(page([previous], current));
  vi.stubGlobal('fetch', fetch);
  render(view());
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('目标发布索引不完整');
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.getByText('当前生效版本 · release_new')).toBeVisible();
  expect(fetch.mock.calls.map(([, options]) => options.method)).toEqual(['GET', 'GET', 'GET']);
});

const permissions = ['builds:manage', 'knowledge:assets', 'iam:grant_users'];
const policy: components['schemas']['PolicyPreview'] = {
  release_id: 'b'.repeat(32), preview_sha256: 'c'.repeat(64),
  mode: 'bootstrap', online_recall: true, recommended: 'continuous', pending_mode: null,
  reason: '', regression: '', pending_reviews: 0, pending_tasks: 0, blockers: [],
  documents: [
    { filename: '规则.md', version_id: 'rule', terms: ['订单'], evidence_refs: ['metrics/sales.yaml'] },
    { filename: '背景.md', version_id: 'intro', terms: [], evidence_refs: [] },
  ],
};
const govern = (id = 'dw', rights = permissions) => view(id, 'active', true, 'pipeline', 'warehouse', rights);
const policyButton = { name: 'A 区治理' };
const submitCandidate = () => screen.getByRole('button', { name: '提交候选构建' });

async function openPolicy(data = policy) {
  const job = { ...current, release_id: data.release_id, document_mode: data.mode, online_recall: data.online_recall };
  const fetch = vi.fn().mockResolvedValueOnce(page([], job)).mockResolvedValueOnce(response(data));
  vi.stubGlobal('fetch', fetch);
  const mounted = render(govern());
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', policyButton));
  const mode = await screen.findByLabelText('目标模式');
  expect(fetch.mock.calls[1]).toEqual(['/api/v1/builds/dw/zone-a-policy', expect.objectContaining({ method: 'GET' })]);
  return { user, mode, fetch, mounted, job };
}

it('keeps policy text through conflict and failed reload, rechecks replaced versions and wipes on denial', async () => {
  const { user, mode, fetch } = await openPolicy();
  await user.selectOptions(mode, 'frozen');
  await user.type(screen.getByLabelText('变更理由'), '归档记录');
  await user.type(screen.getByLabelText('人工金标回归记录'), '题集 Q2');
  await user.type(screen.getByLabelText('回归差异数'), '0');
  await user.selectOptions(screen.getByLabelText('核对 规则.md · rule'), 'covered');
  await user.selectOptions(screen.getByLabelText('核对 背景.md · intro'), 'background');
  await user.keyboard('{Escape}');
  await user.click(screen.getByRole('button', { name: '继续编辑' }));
  expect(screen.getByLabelText('核对 背景.md · intro')).toHaveFocus();
  fetch.mockResolvedValueOnce(response(null, 409, 'ZONE_A_POLICY_CONFLICT'))
    .mockResolvedValueOnce(response(null, 503, 'UNAVAILABLE'))
    .mockResolvedValueOnce(response({ ...policy, preview_sha256: 'd'.repeat(64), documents: [
      { ...policy.documents[0], version_id: 'new_rule' }, policy.documents[1],
    ] })).mockResolvedValueOnce(response(null, 403, 'DENIED'));
  await user.click(submitCandidate());
  const reload = () => user.click(screen.getByRole('button', { name: '重新预览' }));
  function checkDraft() {
    expect(screen.getByLabelText('变更理由')).toHaveValue('归档记录');
    expect(screen.getByLabelText('人工金标回归记录')).toHaveValue('题集 Q2');
    expect(submitCandidate()).toBeDisabled();
  }
  checkDraft();
  await reload();
  checkDraft();
  await reload();
  checkDraft();
  expect(screen.getByLabelText('核对 规则.md · new_rule')).toHaveValue('');
  expect(screen.getByLabelText('核对 背景.md · intro')).toHaveValue('background');
  await reload();
  expect(screen.queryByDisplayValue('题集 Q2')).toBeNull();
  expect(screen.queryByRole('dialog')).toBeNull();
});

it.each(['builds:manage', 'knowledge:assets', 'iam:grant_users'])('clears stale polling on policy denial for %s', async permission => {
  const { user, fetch, job } = await openPolicy();
  let finish!: (r: Response) => void;
  fetch.mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }))
    .mockResolvedValueOnce(Response.json({ code: 'IAM_PERMISSION_DENIED', message: `Missing permission '${permission}' on project 'dw'` }, { status: 403 }))
    .mockResolvedValueOnce(page([], job));
  await user.click(screen.getByRole('button', { name: '刷新构建记录' }));
  await user.click(screen.getByRole('button', { name: '重新预览' }));
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(fetch.mock.calls[2][1].signal.aborted).toBe(true);
  await act(async () => finish(page([running], previous)));
  expect(screen.queryByText(/release_previous|job_a/)).toBeNull();
  if (permission === 'builds:manage') {
    expect(screen.queryByText(/当前生效版本/)).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(4);
  } else expect(await screen.findByText(/当前生效版本/)).toHaveTextContent(job.release_id);
});

it('invalidates a late governance preview when build history loses permission first', async () => {
  const { user, fetch } = await openPolicy();
  let finish!: (r: Response) => void;
  fetch.mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }))
    .mockResolvedValueOnce(response(null, 403, 'IAM_PERMISSION_DENIED'));
  await user.click(screen.getByRole('button', { name: '重新预览' }));
  await user.click(screen.getByRole('button', { name: '刷新构建记录' }));
  await act(async () => finish(response(policy)));
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.queryByText(/当前生效版本/)).toBeNull();
  expect(screen.getByRole('alert')).toHaveTextContent('IAM_PERMISSION_DENIED');
});

it('queues a freeze only after every version and gold result are checked, keeping the old release live', async () => {
  const { user, mode, fetch, job } = await openPolicy();
  const dialog = screen.getByRole('dialog');
  expect(dialog).toHaveTextContent('订单');
  expect(dialog).toHaveTextContent('metrics/sales.yaml');
  await user.selectOptions(mode, 'frozen');
  expect(dialog).toHaveTextContent('撤权');
  await user.type(screen.getByLabelText('变更理由'), ' 核验完成 ');
  await user.selectOptions(screen.getByLabelText('核对 规则.md · rule'), 'covered');
  await user.type(screen.getByLabelText('人工金标回归记录'), '题集 Q1 无差异');
  await user.type(screen.getByLabelText('回归差异数'), '0');
  expect(submitCandidate()).toBeDisabled();
  const intro = screen.getByLabelText('核对 背景.md · intro');
  expect(intro.querySelector('[value=covered]')).toBeDisabled();
  await user.selectOptions(intro, 'background');
  await user.clear(screen.getByLabelText('回归差异数'));
  await user.type(screen.getByLabelText('回归差异数'), '1');
  expect(submitCandidate()).toBeDisabled();
  await user.clear(screen.getByLabelText('回归差异数'));
  await user.type(screen.getByLabelText('回归差异数'), '0');
  const candidate = { ...running, document_mode: 'frozen' as const, online_recall: false };
  fetch.mockResolvedValueOnce(response(candidate)).mockResolvedValueOnce(page([candidate], job));
  await user.click(submitCandidate());
  expect(await screen.findByText(/冻结归档 · 在线召回关闭/)).toBeVisible();
  expect(screen.getByText(/当前生效版本/)).toHaveTextContent(job.release_id);
  expect(screen.getByText(/冷启动 · 在线召回开启/)).toBeVisible();
  expect(fetch.mock.calls[2][0]).toBe('/api/v1/builds/dw/zone-a-policy');
  expect(fetch.mock.calls[2][1].method).toBe('POST');
  expect(JSON.parse(fetch.mock.calls[2][1].body)).toEqual({
    mode: 'frozen', online_recall: false, expected_release: policy.release_id, preview_sha256: policy.preview_sha256,
    reviews: { rule: 'covered', intro: 'background' }, regression: '题集 Q1 无差异',
    regression_differences: 0, reason: '核验完成', authorize_unfreeze: false,
  });
});

it('requires separate unfreeze authorization, invalidates stale checks and clears protected data on denial', async () => {
  const frozen = { ...policy, mode: 'frozen' as const, online_recall: false };
  const { user, mode, fetch } = await openPolicy(frozen);
  await user.selectOptions(mode, 'continuous');
  expect(screen.getByLabelText('开启在线召回')).not.toBeChecked();
  await user.click(screen.getByLabelText('开启在线召回'));
  await user.type(screen.getByLabelText('变更理由'), '恢复治理');
  expect(submitCandidate()).toBeDisabled();
  await user.click(screen.getByLabelText(/授权解除写入冻结/));
  await user.selectOptions(mode, 'bootstrap');
  expect(submitCandidate()).toBeDisabled();
  await user.click(screen.getByLabelText(/授权解除写入冻结/));
  fetch.mockResolvedValueOnce(response(null, 409, 'ZONE_A_POLICY_CONFLICT'))
    .mockResolvedValueOnce(response(frozen)).mockResolvedValueOnce(response(null, 403, 'DENIED'));
  await user.click(submitCandidate());
  expect(await screen.findByRole('alert')).toHaveTextContent('重新预览');
  expect(JSON.parse(fetch.mock.calls[2][1].body)).toMatchObject({ authorize_unfreeze: true, reviews: {}, online_recall: true });
  await user.click(screen.getByRole('button', { name: '重新预览' }));
  expect(await screen.findByLabelText('变更理由')).toHaveValue('恢复治理');
  expect(screen.getByLabelText(/授权解除写入冻结/)).not.toBeChecked();
  await user.click(screen.getByRole('button', { name: '重新预览' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(screen.queryByText(/规则.md/)).toBeNull();
});

it('shows pending risks, blocks recall shutdown and hides previews on permission loss', async () => {
  const { mode, mounted, user, fetch } = await openPolicy({ ...policy, blockers: ['尚有未发布规则'], documents: [], pending_tasks: 2 });
  await user.selectOptions(mode, 'continuous');
  await user.type(screen.getByLabelText('变更理由'), '切换治理');
  await user.type(screen.getByLabelText('人工金标回归记录'), '通过');
  await user.type(screen.getByLabelText('回归差异数'), '0');
  expect(screen.getByRole('dialog')).toHaveTextContent('尚有未发布规则');
  expect(submitCandidate()).toBeDisabled();
  await user.click(screen.getByLabelText('开启在线召回'));
  expect(submitCandidate()).toBeEnabled();
  for (const missing of ['knowledge:assets', 'iam:grant_users']) {
    mounted.rerender(govern('dw', permissions.filter(code => code !== missing)));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByRole('button', policyButton)).toBeNull();
  }
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('compares document modes and forbids implicit unfreeze via rollback', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([current, previous], current))
    .mockResolvedValueOnce(response({ ...preview, current: { ...preview.current, document_mode: 'frozen', online_recall: false } }));
  vi.stubGlobal('fetch', fetch);
  render(govern());
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  expect(await screen.findByRole('dialog')).toHaveTextContent('冻结归档 · 在线召回关闭');
  expect(screen.getByRole('dialog')).toHaveTextContent('冷启动 · 在线召回开启');
  expect(screen.getByRole('button', { name: '确认回滚' })).toBeDisabled();
});

it('can flag unresolved rules after marking a reviewed version as background', async () => {
  const { user, mode } = await openPolicy({ ...policy, documents: policy.documents.slice(1) });
  await user.selectOptions(mode, 'continuous');
  const doc = screen.getByLabelText('核对 背景.md · intro');
  await user.selectOptions(doc, 'background');
  await user.type(screen.getByLabelText('变更理由'), '规则核对');
  await user.type(screen.getByLabelText('人工金标回归记录'), '题集无差异');
  await user.type(screen.getByLabelText('回归差异数'), '0');
  expect(submitCandidate()).toBeEnabled();
  await user.selectOptions(doc, '待处理，仍有规则缺口或争议');
  expect(submitCandidate()).toBeDisabled();
});

it('discards a late policy preview after a project change', async () => {
  let complete!: (value: Response) => void;
  const late = new Promise<Response>(resolve => { complete = resolve; });
  const fetch = vi.fn().mockResolvedValueOnce(page([], current)).mockReturnValueOnce(late)
    .mockResolvedValueOnce(page([], previous));
  vi.stubGlobal('fetch', fetch);
  const mounted = render(govern());
  await userEvent.click(await screen.findByRole('button', policyButton));
  mounted.rerender(govern('other'));
  expect(await screen.findByText(/当前生效版本/)).toHaveTextContent('release_previous');
  await act(async () => complete(response(policy)));
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.queryByText(/规则.md/)).toBeNull();
});
