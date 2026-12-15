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
  chunk_total: 7, a_version: 'docs_a', b_version: null, c_commit: 'commit_a',
  release_id: null, failure: null,
};
const published: BuildItem = {
  ...running, job_id: 'job_previous', status: 'succeeded', stage: 'published',
  chunk_count: 7, release_id: 'release_previous', c_commit: 'commit_previous',
};
function response(data: unknown, status = 200, code = 'OK') {
  return Response.json({ code, request_id: 'req_build', message: code, data }, { status });
}

function page(items: BuildItem[] = [], current: BuildItem | null = null) {
  return response({
    items, page: 1, page_size: 20, total: items.length, total_pages: items.length ? 1 : 0,
    active_job_id: items.find(job => job.status === 'running')?.job_id ?? null, current,
  } satisfies components['schemas']['BuildPage']);
}

function view(id = 'kb', status: ProjectItem['status'] = 'active', allowed = true) {
  const project: ProjectItem = {
    project_id: id, type: 'knowledge_only', name: id, status, description: '', b_table_count: 0,
    created_at_utc: created, updated_at_utc: created, dtb_pull_configured: false,
    git_repo_url: '', members_version: 1, milvus_collection: '', neo4j_db: '',
    provision_state: { graph_db: 'done', vector_collection: 'done' },
  };
  return (
    <MemoryRouter>
      <WorkbenchView
        route={parseWorkbenchPath(`/p/${id}/builds/pipeline`)}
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

async function startBuild() {
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name: '全量构建' }));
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
