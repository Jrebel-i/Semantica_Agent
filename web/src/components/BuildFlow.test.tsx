import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { components } from '../api/schema.generated';
import type { ProjectItem } from '../lib/projectsApi';
import { parseWorkbenchPath } from '../lib/routes';
import { WorkbenchView } from './WorkbenchView';

type BuildItem = components['schemas']['BuildItem'];
const created = '2026-12-15T02:00:00Z';
const running: BuildItem = {
  job_id: 'job_a', mode: 'full', trigger_reason: '更新口径', status: 'running',
  stage: 'vectors', created_at: created, graph_count: 4, graph_total: 4, chunk_count: 2,
  chunk_total: 7, reused_chunks: 0, a_version: 'docs_a', b_version: null, c_commit: 'commit_a',
  release_id: null, failure: null,
};
const published: BuildItem = {
  ...running, job_id: 'job_previous', status: 'succeeded', stage: 'published',
  chunk_count: 7, release_id: 'release_previous', c_commit: 'commit_previous',
};
function response(data: unknown, status = 200, code = 'OK') {
  return Response.json({ code, request_id: 'req_build', message: code, data }, { status });
}

function page(items: BuildItem[] = [], current: BuildItem | null = null,
  report: components['schemas']['BuildPage']['report'] = null) {
  return response({
    items, page: 1, page_size: 20, total: items.length, total_pages: items.length ? 1 : 0,
    active_job_id: items.find(job => job.status === 'running')?.job_id ?? null, current, report,
  } satisfies components['schemas']['BuildPage']);
}

function view(id = 'kb', status: ProjectItem['status'] = 'active', allowed = true,
  tab = 'pipeline', type: ProjectItem['type'] = 'knowledge_only') {
  const project: ProjectItem = {
    storage_backend: 'legacy',
    project_id: id, type, name: id, status, description: '', b_table_count: 0,
    created_at_utc: created, updated_at_utc: created, dtb_pull_configured: false,
    git_repo_url: '', members_version: 1, milvus_collection: '', neo4j_db: '',
    provision_state: { graph_db: 'done', vector_collection: 'done' },
  };
  return (
    <MemoryRouter>
      <WorkbenchView
        route={parseWorkbenchPath(`/p/${id}/builds/${tab}`)}
        activeProject={project}
        session={{
          session_id: 'session', expires_at_utc: created,
          user: {
            user_id: 'user', username: 'user', display_name: '维护者', auth_method: 'sso',
            status: 'active', role_id: 'maintainer', role_name: '维护者', permissions: ['builds:manage'],
          },
          authorized_projects: [{ project_id: id, effective_permissions: allowed ? ['builds:manage'] : [] }],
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

async function startBuild(name = '全量构建') {
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name }));
  const start = screen.getByRole('button', { name: '开始构建' });
  expect(start).toBeDisabled();
  await user.type(screen.getByLabelText('触发原因'), ' 更新口径 ');
  await user.click(start);
}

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
  expect(screen.getByText(/job_previous/)).toBeVisible();
  expect(screen.getByRole('button', { name: '全量构建' })).toBeDisabled();
  await userEvent.click(screen.getByRole('button', { name: /重试/ }));
  expect(await screen.findByText(/job_old/)).toBeVisible();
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
  for (const text of ['target_b', '未变 2', '新增 1', '修改 1', '删除 0', '全局阻断', '报告已过期',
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
    cursor => `/api/v1/builds/dw/jobs?job_id=job_a&risk=L3&cursor=${cursor}`,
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
  const link = await screen.findByRole('link', { name: '查看快照差异' });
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
    Array(3).fill('/api/v1/builds/dw/jobs?job_id=job_a&cursor=0'),
  );
});

const current = { ...published, job_id: 'job_new', release_id: 'release_new', a_version: 'docs_new',
  b_version: 'snapshot_new', c_commit: 'commit_new' };
const previous = { ...published, b_version: 'snapshot_previous' };
const preview = {
  current: {
    release_id: current.release_id, a_version: current.a_version, b_version: current.b_version,
    c_commit: current.c_commit, mapping_sha256: 'mapping_new', graph_version: 'graph_new', vector_version: 'vector_new',
  },
  target: {
    release_id: 'release_previous', a_version: 'docs_a', b_version: 'snapshot_previous', c_commit: 'commit_previous',
    mapping_sha256: 'mapping_previous', graph_version: 'graph_previous', vector_version: 'vector_previous',
  },
  dependencies: ['metric.sales → orders'], disabled: ['metric.cost'], pending: true,
} satisfies components['schemas']['RollbackPreview'];

it('compares both complete releases before rollback and refreshes the current release without dropping pending work', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([current, previous], current))
    .mockResolvedValueOnce(response(preview)).mockResolvedValueOnce(response(preview))
    .mockResolvedValueOnce(page([current, previous], previous));
  vi.stubGlobal('fetch', fetch);
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  const dialog = await screen.findByRole('dialog');
  for (const text of [...Object.values(preview.current), ...Object.values(preview.target),
    'Mapping', 'metric.sales → orders', 'metric.cost', '草稿', '待发布']) {
    expect(dialog).toHaveTextContent(text!);
  }
  const url = '/api/v1/builds/dw/snapshots/release_previous/rollback';
  expect(fetch.mock.calls.map(([path, options]) => [path, options.method]).slice(1)).toEqual([[url, 'GET']]);
  await userEvent.click(screen.getByRole('button', { name: '确认回滚' }));
  expect(fetch.mock.calls[2]).toEqual([url, expect.objectContaining({
    method: 'POST', body: JSON.stringify({ expected_release_id: 'release_new' }),
  })]);
  expect(await screen.findByText('当前生效版本 · release_previous')).toBeVisible();
  expect(fetch.mock.calls[3][0]).toBe('/api/v1/builds/dw/jobs?page=1&page_size=20');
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

it('keeps the confirmed rollback target visible when reloading history fails', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(page([previous], current))
    .mockResolvedValueOnce(response(preview)).mockResolvedValueOnce(response(preview))
    .mockResolvedValueOnce(response(null, 503, 'UNAVAILABLE'));
  vi.stubGlobal('fetch', fetch);
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  await userEvent.click(await screen.findByRole('button', { name: '确认回滚' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('UNAVAILABLE');
  expect(screen.getByText(/当前生效版本/)).toHaveTextContent('release_previous');
  expect(screen.getByRole('button', { name: '全量构建' })).toBeDisabled();
});

it('reports storage, integrity and vector reuse per release, including a full build with zero reuse', async () => {
  const pg: BuildItem = {
    ...current, storage_backend: 'postgresql', integrity: 'verified', reused_chunks: 0,
  };
  const legacy: BuildItem = {
    ...previous, storage_backend: 'legacy', integrity: 'verified', mode: 'incremental', reused_chunks: 6,
  };
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(page([legacy], pg)));
  render(view());
  expect(await screen.findByText('检索后端 · PostgreSQL')).toBeVisible();
  expect(screen.getByText('复用向量 0')).toBeVisible();
  const oldBuild = screen.getByRole('article');
  expect(oldBuild).toHaveTextContent('检索后端 · Neo4j + Milvus');
  expect(oldBuild).toHaveTextContent('复用向量 6');
  expect(oldBuild).toHaveTextContent('完整性 · 已通过');
  await userEvent.click(screen.getByRole('button', { name: '增量构建' }));
  expect(screen.getByRole('dialog')).not.toHaveTextContent(/双库|两库/);
});

it.each([
  ['verified', '已通过'],
  ['pending', '待校验'],
  ['failed', '校验失败'],
  [undefined, '未记录'],
] as const)('shows rollback checks for both releases and gates a %s PostgreSQL target', async (integrity, label) => {
  const comparison: components['schemas']['RollbackPreview'] = {
    ...preview,
    current: { ...preview.current, storage_backend: 'legacy', reused_chunks: 0, integrity: 'verified' },
    target: { ...preview.target, storage_backend: 'postgresql', reused_chunks: 4, integrity },
  };
  const fetch = vi.fn().mockResolvedValueOnce(page([previous], current))
    .mockResolvedValueOnce(response(comparison));
  vi.stubGlobal('fetch', fetch);
  render(view('dw', 'active', true, 'pipeline', 'warehouse'));
  await userEvent.click(await screen.findByRole('button', { name: '对比并回滚' }));
  const dialog = await screen.findByRole('dialog');
  expect(dialog).toHaveTextContent(/当前生效 · release_new.*Neo4j \+ Milvus.*复用向量 0.*完整性 · 已通过/);
  expect(dialog).toHaveTextContent(/回滚目标 · release_previous.*PostgreSQL.*复用向量 4/);
  expect(dialog).toHaveTextContent(`完整性 · ${label}`);
  const confirm = screen.getByRole('button', { name: '确认回滚' });
  if (integrity === 'verified') {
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
