import { act, cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { components } from '../api/schema.generated';
import type { ProjectItem } from '../lib/projectsApi';
import { parseWorkbenchPath } from '../lib/routes';
import { WorkbenchView } from './WorkbenchView';
const created = '2026-12-15T02:00:00Z';
function view(id = 'kb', allowed = true,
  type: ProjectItem['type'] = 'knowledge_only') {
  const project: ProjectItem = {
    storage_backend: 'legacy',
    project_id: id, type, name: id, status: 'active', description: '', b_table_count: 0,
    created_at_utc: created, updated_at_utc: created, dtb_pull_configured: false,
    git_repo_url: '', members_version: 1, milvus_collection: '', neo4j_db: '',
    provision_state: { graph_db: 'done', vector_collection: 'done' },
  };
  return (
    <MemoryRouter>
      <WorkbenchView
        route={parseWorkbenchPath(`/p/${id}/retrieval`)}
        activeProject={project}
        session={{
          session_id: 'session', expires_at_utc: created,
          user: {
            user_id: 'user', username: 'user', display_name: '维护者', auth_method: 'sso',
            status: 'active', role_id: 'maintainer', role_name: '维护者', permissions: ['retrieval:debug'],
          },
          authorized_projects: [{ project_id: id, effective_permissions: allowed ? ['retrieval:debug'] : [] }],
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

function results(hits: components['schemas']['SearchHit'][] = [], degraded: string[] = [],
  release_id = '1234567890abcdef1234567890abcdef') {
  return Response.json({ code: 'OK', message: 'OK', request_id: 'req_search',
    data: { release_id, hits, degraded } satisfies components['schemas']['DebugResults'] });
}

it('requires project debug permission and searches knowledge sources without B', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(results());
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(view('kb', false));
  expect(screen.queryByLabelText('检索内容')).toBeNull();
  rerender(view());
  expect(screen.queryByLabelText(/B 区/)).toBeNull();
  const user = userEvent.setup();
  expect(screen.getByRole('button', { name: '检索' })).toBeDisabled();
  await user.type(screen.getByLabelText('检索内容'), ' 销售额 ');
  await user.click(screen.getByLabelText('重排'));
  await user.click(screen.getByLabelText('语义向量'));
  await user.click(screen.getByLabelText(/C 区/));
  await user.clear(screen.getByLabelText('结果上限'));
  await user.type(screen.getByLabelText('结果上限'), '2');
  await user.click(screen.getByRole('button', { name: '检索' }));
  expect(await screen.findByText(/未命中/)).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe('/api/v1/retrieval/kb/debug-search');
  expect(fetch.mock.calls[0][1].method).toBe('POST');
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({
    query: '销售额', top_k: 2, rerank_enabled: false, zones: ['A'],
    channels: ['c_graph', 'neo4j_bm25', 'dim_values'],
  });
});

const metric: components['schemas']['SearchHit'] = {
  zone: 'C', kind: 'metric', ref: 'metric:net', title: '净销售额', snippet: '销售额扣除退款',
  source: 'metrics/net.yaml', paths: ['销售额 → 净销售额'], reasons: ['绑定字段已移除'],
  scores: { c_graph: 0.89 }, ranks: { c_graph: 2 }, score: 0.01639344262295082, rerank_score: null,
  supplemental: false, sql_eligible: false, evidence: null,
};
const doc: components['schemas']['SearchHit'] = {
  ...metric, zone: 'A', kind: 'document', title: '退款通知', ref: 'refund#L3',
  source: 'refund.md:3', snippet: '退款以到账日为准', reasons: [], supplemental: true,
  paths: ['净销售额 → 退款通知'], scores: { neo4j_bm25: 1 }, ranks: { neo4j_bm25: 1 },
};

async function submit(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText('检索内容'), '销售额{Enter}');
}

it('explains quarantined metrics and opens supplemental evidence using the original search and release', async () => {
  const valid = { ...metric, ref: 'metric:total', title: '总销售额', sql_eligible: true, reasons: [] };
  const fetch = vi.fn()
    .mockResolvedValueOnce(results([metric, valid, doc], ['重排超时，已保留初排']))
    .mockResolvedValueOnce(results([{ ...doc, evidence: '第二章 退款以到账日为准' }]));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(view('sales', true, 'warehouse'));
  await submit(user);
  expect(await screen.findByText(/降级.*重排超时/)).toBeVisible();
  const [first, second] = screen.getAllByRole('article');
  expect(within(first).getByText('净销售额')).toBeVisible();
  expect(within(first).getByText(/得分 0[.]01639 ·/)).toBeVisible();
  expect(within(first).getByText(/已审业务定义.*待核验/)).toBeVisible();
  expect(within(first).getByText(/绑定字段已移除/)).toBeVisible();
  expect(within(second).getByText('总销售额')).toBeVisible();
  expect(within(second).getByText(/有效绑定/)).toBeVisible();
  expect(screen.getAllByText(/直接命中/)).toHaveLength(2);
  expect(screen.getByText(/补充出处/)).toBeVisible();
  expect(screen.queryByRole('button', { name: /SQL/ })).toBeNull();
  await user.click(within(first).getByText('检索路径与得分'));
  expect(within(first).getByText('销售额 → 净销售额')).toBeVisible();
  expect(within(first).getByText(/语义图谱.*0.89.*第 2/)).toBeVisible();
  await user.type(screen.getByLabelText('检索内容'), '新条件');
  await user.click(screen.getByRole('button', { name: '查看来源 · 退款通知' }));
  expect(await screen.findByText('第二章 退款以到账日为准')).toBeVisible();
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({
    query: '销售额', top_k: 8, rerank_enabled: true, zones: ['C', 'A', 'B'],
    channels: ['c_graph', 'neo4j_bm25', 'milvus_vector', 'dim_values'],
    evidence_ref: 'refund#L3', release_id: '1234567890abcdef1234567890abcdef',
  });
});

function failure(status: number) {
  return Response.json({ code: 'ERROR', message: '读取失败', request_id: 'req_debug', data: null }, { status });
}

it('recovers from an expired anchor via a new search and distinguishes index failure from no hits', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(results([doc]))
    .mockResolvedValueOnce(failure(404))
    .mockResolvedValueOnce(failure(503))
    .mockResolvedValueOnce(results());
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(view());
  await submit(user);
  await user.click(await screen.findByRole('button', { name: /查看来源/ }));
  expect(await screen.findByRole('alert')).toHaveTextContent(/版本或出处已失效/);
  expect(screen.queryByText('退款通知')).toBeNull();
  await user.click(screen.getByRole('button', { name: '重新检索' }));
  expect(JSON.parse(fetch.mock.calls[2][1].body)).toEqual(JSON.parse(fetch.mock.calls[0][1].body));
  expect(await screen.findByRole('alert')).toHaveTextContent(/来源不可用/);
  expect(screen.queryByText(/未命中|知识缺口/)).toBeNull();
  await user.click(screen.getByRole('button', { name: '重新检索' }));
  expect(await screen.findByText(/未命中/)).toBeVisible();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('cancels requests and drops late hits when switching projects', async () => {
  let finish!: (response: Response) => void;
  const late = new Promise<Response>(resolve => { finish = resolve; });
  const fetch = vi.fn().mockReturnValueOnce(late)
    .mockResolvedValueOnce(results([{ ...doc, rerank_score: 0.97 }]))
    .mockResolvedValueOnce(failure(403));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  const { rerender } = render(view());
  await submit(user);
  rerender(view('other'));
  expect(screen.getByLabelText('检索内容')).toHaveValue('');
  expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
  await submit(user);
  expect(await screen.findByText(/重排分 0.97/)).toBeVisible();
  await act(async () => finish(results([metric])));
  expect(screen.queryByText('净销售额')).toBeNull();
  expect(fetch.mock.calls[1][0]).toBe('/api/v1/retrieval/other/debug-search');
  await user.click(screen.getByRole('button', { name: /查看来源/ }));
  expect(await screen.findByRole('alert')).toHaveTextContent(/无权访问/);
  expect(screen.queryByText('退款通知')).toBeNull();
  expect(screen.queryByRole('button', { name: '重新检索' })).toBeNull();
});

it('requires at least one channel and one source before sending the search', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(results());
  vi.stubGlobal('fetch', fetch);
  render(view());
  const user = userEvent.setup();
  await user.click(screen.getByLabelText(/C 区/));
  await user.click(screen.getByLabelText(/A 区/));
  await submit(user);
  expect(screen.getByRole('alert')).toHaveTextContent(/至少选择/);
  await user.click(screen.getByLabelText(/C 区/));
  for (const name of ['语义图谱', '全文关键词', '语义向量', '维值']) {
    await user.click(screen.getByLabelText(name));
  }
  await user.click(screen.getByRole('button', { name: '检索' }));
  expect(fetch).not.toHaveBeenCalled();
});

it('rejects late evidence for a previous release even when a new search returns the same reference', async () => {
  let finish!: (response: Response) => void;
  const late = new Promise<Response>(resolve => { finish = resolve; });
  const fetch = vi.fn().mockResolvedValueOnce(results([doc])).mockReturnValueOnce(late)
    .mockResolvedValueOnce(results([{ ...doc, snippet: '修订后按申请日计' }], [], 'abcdef1234567890abcdef1234567890'));
  vi.stubGlobal('fetch', fetch);
  render(view());
  const user = userEvent.setup();
  await submit(user);
  await user.click(await screen.findByRole('button', { name: /查看来源/ }));
  expect(screen.getByText(/正在读取原文/)).toBeVisible();
  await user.click(screen.getByRole('button', { name: '检索' }));
  expect(await screen.findByText('修订后按申请日计')).toBeVisible();
  await act(async () => finish(results([{ ...doc, evidence: '旧版原文' }])));
  expect(screen.queryByText('旧版原文')).toBeNull();
});
