import { projectFixture } from '../test/projectFixtures';
import { act, cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Link, MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { components } from '../api/schema.generated';
import type { ProjectItem } from '../lib/projectsApi';
import { parseWorkbenchPath } from '../lib/routes';
import { documentCitation, RetrievalPanel } from './RetrievalPanel';
import { WorkbenchView } from './WorkbenchView';
const created = '2026-12-15T02:00:00Z';
function view(id = 'kb', allowed = true,
  type: ProjectItem['type'] = 'knowledge_only', assets = false, onUnauthorized = () => {}) {
  const project = projectFixture({ project_id: id, type, name: id }, created);
  return (
    <MemoryRouter>
      <WorkbenchView
        route={parseWorkbenchPath(`/p/${id}/retrieval`)}
        activeProject={project} onUnauthorized={onUnauthorized}
        session={{
          session_id: 'session', expires_at_utc: created,
          user: {
            user_id: 'user', username: 'user', display_name: '维护者', auth_method: 'sso',
            status: 'active', role_id: 'maintainer', role_name: '维护者', permissions: ['retrieval:debug'],
          },
          authorized_projects: [{ project_id: id, effective_permissions: allowed ? ['retrieval:debug', ...(assets ? ['knowledge:assets'] : [])] : [] }],
        }}
        clientBuild={null} versionState={null} readinessState={null}
        isRefreshingStatus={false} onRefreshStatus={() => {}}
      />
    </MemoryRouter>
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function results(hits: components['schemas']['SearchHit'][] = [], degraded: string[] = [],
  release_id = '1234567890abcdef1234567890abcdef',
  channels = ['exact', 'lexical', 'vector', 'c_graph', 'dim_values']) {
  return Response.json({ code: 'OK', message: 'OK', request_id: 'req_search',
    data: { release_id, hits, degraded, a_recall_enabled: true, storage_backend: 'postgresql', channels } });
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
  expect(screen.getByText(/各通道召回得分和重排状态/)).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
  await user.type(screen.getByLabelText('检索内容'), ' 销售额 ');
  await user.click(screen.getByLabelText('重排'));
  await user.click(screen.getByLabelText('语义向量'));
  await user.click(screen.getByLabelText(/C 区/));
  await user.clear(screen.getByLabelText('结果上限'));
  await user.type(screen.getByLabelText('结果上限'), '2');
  await user.click(screen.getByRole('button', { name: '检索' }));
  expect(await screen.findByText(/未命中/)).toBeVisible();
  expect(screen.queryByText(/各通道召回得分和重排状态/)).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe('/api/v1/retrieval/kb/debug-search');
  expect(fetch.mock.calls[0][1].method).toBe('POST');
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({
    query: '销售额', top_k: 2, rerank_enabled: false, zones: ['A'],
    channels: ['exact', 'lexical', 'c_graph', 'dim_values'],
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
  paths: ['净销售额 → 退款通知'], scores: { lexical: 1 }, ranks: { lexical: 1 },
};

async function submit(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText('检索内容'), '销售额{Enter}');
}

it('keeps the executed debug request distinct from the next pinned search', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(results([metric])).mockResolvedValueOnce(results([metric], [], undefined,
    ['exact', 'lexical', 'c_graph', 'dim_values']));
  vi.stubGlobal('fetch', fetch);
  render(view('sales', true, 'warehouse'));
  const user = userEvent.setup();
  await submit(user);
  const summary = screen.getByRole('group', { name: '本次调试请求' });
  const original = summary.textContent;
  await user.type(screen.getByLabelText('检索内容'), '新条件');
  await user.clear(screen.getByLabelText('结果上限'));
  await user.type(screen.getByLabelText('结果上限'), '3');
  await user.click(await screen.findByRole('button', { name: '固定此发布' }));
  await user.click(screen.getByLabelText(/B 区/));
  await user.click(screen.getByLabelText('重排'));
  await user.click(screen.getByLabelText('语义向量'));
  expect(screen.getByLabelText('本次调试请求').textContent).toBe(original);
  expect(summary).toHaveTextContent('「销售额」');
  expect(summary).toHaveTextContent('检索时生效发布 · 1234567890abcdef1234567890abcdef');
  expect(summary).toHaveTextContent('上限 · 8 条');
  expect(summary).toHaveTextContent('实际后端 · PostgreSQL');
  expect(summary).toHaveTextContent('实际通道 · 精确术语、全文关键词、语义向量');
  expect(screen.getByText(metric.snippet)).toBeVisible();
  expect(summary).toHaveTextContent('来源 · C、A、B');
  expect(summary).toHaveTextContent('语义向量');
  expect(summary).toHaveTextContent('请求重排 · 开启');
  expect(summary).toHaveTextContent('req_search');
  expect(screen.getByText(/检索时生效发布 ·/)).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
  await user.click(screen.getByRole('button', { name: '检索' }));
  expect(await screen.findByText(/指定发布 · 123456/)).toBeVisible();
  const next = screen.getByLabelText('本次调试请求');
  expect(next).not.toHaveTextContent('语义向量');
  expect(next).toHaveTextContent('请求重排 · 关闭');
  expect(next).not.toHaveTextContent('C、A、B');
  expect(JSON.parse(fetch.mock.calls[1][1].body).release_id).toBe('1234567890abcdef1234567890abcdef');
});

it('opens the selected chapter in the pinned release and keeps the other chapter separate', async () => {
  const hits = ['p1','p2'].map((anchor,i)=>({...metric, ref:'knowledge:air__flow#'+anchor, kind:'knowledge',
    title:'结算说明', reasons:[], source_path:'c_zone/knowledge/air/flow.md', anchor, start_line:3+i*4,end_line:4+i*4}));
  const fetch = vi.fn().mockResolvedValueOnce(results(hits)).mockResolvedValueOnce(results([{...hits[1],evidence:'核对结算日期'}]));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(view('sales',true,'warehouse'));
  await submit(user);
  expect(await screen.findByText('c_zone/knowledge/air/flow.md · p2 · L7–L8')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'查看来源 · 结算说明 · p2'}));
  expect(await screen.findByText('核对结算日期')).toBeVisible();
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toMatchObject({release_id:'1234567890abcdef1234567890abcdef',evidence_ref:hits[1].ref});
});

it('flags binding issues for live schema checks and opens supplemental evidence using the original search and release', async () => {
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
  expect(within(first).getByText('语义图谱')).toBeVisible();
  expect(within(first).getByText('销售额 → 净销售额')).toBeVisible();
  expect(within(first).getByText(/得分 0[.]01639 ·/)).toBeVisible();
  expect(within(first).getByText(/已审业务定义.*待核验.*问数时按最新表结构校验/)).toBeVisible();
  expect(within(first).getByText(/绑定字段已移除/)).toBeVisible();
  expect(within(second).getByText('总销售额')).toBeVisible();
  expect(within(second).getByText(/发布时有绑定.*问数时按最新表结构校验/)).toBeVisible();
  expect(screen.getAllByText(/直接命中/)).toHaveLength(2);
  expect(screen.getByText(/补充出处/)).toBeVisible();
  expect(screen.getByText('实际后端 · PostgreSQL')).toBeVisible();
  const supplement = within(screen.getAllByRole('article')[2]);
  await user.click(supplement.getByText('检索路径与得分'));
  expect(supplement.getByText('全文关键词 · 1 · 第 1 名')).toBeVisible();
  expect(screen.queryByRole('button', { name: /SQL/ })).toBeNull();
  await user.click(within(first).getByText('检索路径与得分'));
  expect(within(first).getByText('销售额 → 净销售额')).toBeVisible();
  expect(within(first).getByText(/语义图谱.*0.89.*第 2/)).toBeVisible();
  await user.type(screen.getByLabelText('检索内容'), '新条件');
  await user.click(screen.getByRole('button', { name: '查看来源 · 退款通知' }));
  expect(await screen.findByText('第二章 退款以到账日为准')).toBeVisible();
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({
    query: '销售额', top_k: 8, rerank_enabled: true, zones: ['C', 'A', 'B'],
    channels: ['exact', 'lexical', 'vector', 'c_graph', 'dim_values'],
    evidence_ref: 'refund#L3', release_id: '1234567890abcdef1234567890abcdef',
  });
});

function standalone(id: string) {
  return <MemoryRouter>
    <RetrievalPanel project={projectFixture({ project_id: id, type: 'warehouse', name: id }, created)} canReadAssets />
  </MemoryRouter>;
}

it('resets the panel itself and ignores late evidence after a project switch', async () => {
  let finish!: (response: Response) => void;
  const late = new Promise<Response>(resolve => { finish = resolve; });
  const fetch = vi.fn().mockResolvedValueOnce(results([metric])).mockReturnValueOnce(late);
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  const { rerender } = render(standalone('sales'));
  await user.click(screen.getByLabelText('重排'));
  await submit(user);
  await user.click(await screen.findByText('固定此发布'));
  await user.click(screen.getByText('查看来源'));
  expect(screen.getByText('正在读取原文…')).toBeVisible();
  rerender(standalone('finance'));
  expect(screen.getByLabelText('检索内容')).toHaveValue('');
  expect(screen.getByLabelText('指定发布号')).toHaveValue('');
  expect(screen.getByLabelText('重排')).toBeChecked();
  expect(screen.queryByRole('article')).toBeNull();
  expect(screen.queryByLabelText('本次调试请求')).toBeNull();
  expect(screen.queryByText('正在读取原文…')).toBeNull();
  expect(fetch.mock.calls[1][1].signal.aborted).toBe(true);
  await act(async () => finish(failure(403)));
  expect(screen.queryByRole('alert')).toBeNull();
});

it('follows release links within the same project and can return to the live release', async () => {
  const first = 'a'.repeat(32), second = 'b'.repeat(32);
  const fetch = vi.fn().mockResolvedValueOnce(results([metric], [], first)).mockResolvedValueOnce(results());
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={['/p/sales/retrieval?release_id=' + first]}>
    <Link to={'?release_id=' + second}>核对历史发布</Link>
    <RetrievalPanel project={projectFixture({ project_id: 'sales', type: 'warehouse', name: 'sales' }, created)} canReadAssets />
  </MemoryRouter>);
  expect(screen.getByLabelText('指定发布号')).toHaveValue(first);
  await submit(user);
  expect(JSON.parse(fetch.mock.calls[0][1].body).release_id).toBe(first);
  await user.click(screen.getByText('核对历史发布'));
  expect(screen.getByLabelText('指定发布号')).toHaveValue(second);
  await user.click(screen.getByText('使用当前生效发布'));
  expect(screen.getByLabelText('指定发布号')).toHaveValue('');
  expect(screen.getByLabelText('本次调试请求')).toHaveTextContent(first);
  await user.click(screen.getByRole('button', { name: '检索' }));
  expect(JSON.parse(fetch.mock.calls[1][1].body)).not.toHaveProperty('release_id');
});

it('copies only the executed request ID and reports clipboard failure', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(results([metric])));
  const user = userEvent.setup();
  render(view());
  await submit(user);
  const snapshot = within(await screen.findByLabelText('本次调试请求'));
  const copy = snapshot.getByRole('button', { name: '复制调试请求号' });
  await user.click(copy);
  expect(await navigator.clipboard.readText()).toBe('req_search');
  expect(snapshot.getByText('已复制')).toBeVisible();
  vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValueOnce(new Error('denied'));
  await user.click(copy);
  expect(await snapshot.findByText(/请手动复制/)).toBeVisible();
  expect(snapshot.getByText(/req_search/)).toBeVisible();
});

function failure(status: number) {
  return Response.json({ code: 'ERROR', message: '读取失败', request_id: 'req_debug', data: null }, { status });
}

it('reports disabled A recall alongside C hits and a separate rerank warning', async () => {
  const response = results([metric], ['重排不可用，已保留初排']);
  const body = await response.json();
  body.data.a_recall_enabled = false;
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(Response.json(body)));
  render(view());
  await submit(userEvent.setup());
  const info = await screen.findByText(/业务文档未参与本次召回/);
  expect(info).toHaveTextContent(/冻结/);
  expect(info.closest('[role="status"]')).not.toHaveTextContent(/重排不可用/);
  expect(screen.getByText(/检索降级.*重排不可用/)).toBeVisible();
  expect(screen.getByText(metric.title)).toBeVisible();
  expect(screen.queryByText(/未命中/)).toBeNull();
});

it('distinguishes an expired release and lets the user retry against the live release', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(failure(404)).mockResolvedValueOnce(results([metric]));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(view());
  await user.type(screen.getByLabelText('指定发布号'), 'c'.repeat(32));
  await submit(user);
  expect(await screen.findByRole('alert')).toHaveTextContent(/指定发布已失效.*req_debug/);
  await user.click(screen.getByText('使用当前生效发布'));
  await user.click(screen.getByRole('button', { name: '检索' }));
  expect(await screen.findByText(metric.title)).toBeVisible();
  expect(JSON.parse(fetch.mock.calls[1][1].body)).not.toHaveProperty('release_id');
});

it('clears hits and informs the workbench when the session expires during evidence lookup', async () => {
  const onUnauthorized = vi.fn();
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(results([doc])).mockResolvedValueOnce(failure(401)));
  const user = userEvent.setup();
  render(view('kb', true, 'knowledge_only', false, onUnauthorized));
  await submit(user);
  await user.click(await screen.findByText('查看来源'));
  expect(onUnauthorized).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole('article')).toBeNull();
  expect(screen.queryByLabelText('本次调试请求')).toBeNull();
});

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
  expect(await screen.findByRole('alert')).toHaveTextContent(/来源不可用.*req_debug/);
  expect(screen.queryByText(/req_search/)).toBeNull();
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
  for (const name of ['精确术语', '语义图谱', '全文关键词', '语义向量', '维值']) {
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

const pgHit = {
  ...metric, scores: { exact: 1, lexical: 0.7, vector: 0.86 },
  ranks: { exact: 1, lexical: 3, vector: 2 },
};

it.each([[0.86, '0.86'], [0.00001, '0.00001'], [0.01639344262295082, '0.01639'], [0, '0']] as const)(
  'reports actual backend, executed channels and score %f independently of form selections', async (score, expected) => {
  const hit = { ...pgHit, scores: { ...pgHit.scores, vector: score } };
  const fetch = vi.fn().mockResolvedValueOnce(results([hit], ['重排超时，已保留初排'], undefined, ["exact", "lexical", "vector"]));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(view());
  await submit(user);
  expect(await screen.findByText('实际后端 · PostgreSQL')).toBeVisible();
  expect(screen.queryByRole('combobox', { name: '检索后端' })).toBeNull();
  expect(screen.queryByRole('button', { name: /同版检索/ })).toBeNull();
  expect(screen.getByText('实际通道 · 精确术语、全文关键词、语义向量')).toBeVisible();
  expect(screen.getByRole('status')).toHaveTextContent('重排超时，已保留初排');
  await user.click(screen.getByText('检索路径与得分'));
  expect(screen.getByText('精确术语 · 1 · 第 1 名')).toBeVisible();
  expect(screen.getByText('全文关键词 · 0.7 · 第 3 名')).toBeVisible();
  expect(screen.getByText(`语义向量 · ${expected} · 第 2 名`)).toBeVisible();
});

it.each([
  ['doc_b49c8c4bd79146@ver_5c39bb3e2fb542 · sec_1 · L1–3', { docId: 'doc_b49c8c4bd79146', versionId: 'ver_5c39bb3e2fb542', sectionId: 'sec_1', range: { start_line: 1, end_line: 3 } }],
  ['doc_1 · sec_1 · L1–3', null],
  ['doc_1@ver_1 · sec_1 · L4–3', null],
  ['../doc_1@ver_1 · sec_1 · L1–3', null],
  ['doc_1@ver_1 · sec_1 · L0–1', null],
] as const)('accepts only complete versioned document citations %s', (source, expected) => {
  expect(documentCitation(source)).toEqual(expected);
});

it('reads an archived document at the cited lines and rejects a different version', async () => {
  const hit = { ...doc, source: 'doc_b49c8c4bd79146@ver_5c39bb3e2fb542 · sec_1 · L1–1' };
  const detail = (version_id: string) => Response.json({ code: 'OK', data: {
    project_id: 'kb', doc_id: 'doc_b49c8c4bd79146', active_version: { version_id }, is_frozen: true,
    lines: [{ section_id: 'sec_1', line_no: 1, text: '原发布依据' }],
  }});
  const fetch = vi.fn().mockResolvedValueOnce(results([hit])).mockResolvedValueOnce(detail('ver_5c39bb3e2fb542'))
    .mockResolvedValueOnce(detail('ver_new'));
  vi.stubGlobal('fetch', fetch);
  render(view('kb', true, 'knowledge_only', true));
  const user = userEvent.setup();
  await submit(user);
  const open = await screen.findByRole('button', { name: '打开同版资产' });
  await user.click(open);
  expect(fetch.mock.calls[1][0]).toContain('version_id=ver_5c39bb3e2fb542&section_id=sec_1&start_line=1&end_line=1');
  expect(await screen.findByText('原发布依据')).toBeVisible();
  await user.click(open);
  expect(await screen.findByRole('alert')).toHaveTextContent('同版资产不可用');
  expect(screen.queryByText('原发布依据')).toBeNull();
});

it('pins the initial search and distinguishes suppressed recall from no matches', async () => {
  const release = 'b'.repeat(32);
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({ code: 'OK', data: {
    release_id: release, a_recall_enabled: false, storage_backend: 'postgresql', hits: [], degraded: [], channels: ['exact'],
  }}));
  vi.stubGlobal('fetch', fetch);
  render(view());
  const user = userEvent.setup();
  await user.type(screen.getByLabelText('指定发布号'), release);
  await user.click(screen.getByLabelText(/C 区/));
  await submit(user);
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toMatchObject({ release_id: release, zones: ['A'] });
  expect(await screen.findByText(/A 区在线召回已关闭.*业务文档未参与本次召回/)).toBeVisible();
  expect(screen.queryByText(/未命中/)).toBeNull();
});

it('keeps knowledge-only evidence accessible without offering warehouse publication reads', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(results([{ ...metric, kind: 'concept', reasons: [], source_path: 'c_zone/ontology/net.ontology.yaml' }]));
  vi.stubGlobal('fetch', fetch);
  render(view('kb', true, 'knowledge_only', true));
  await submit(userEvent.setup());
  expect(await screen.findByRole('button', { name: /查看来源/ })).toBeVisible();
  expect(screen.queryByText('打开同版资产')).toBeNull();
});

it('keeps valid hits after a capability error on the optional published catalog', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(results([{ ...metric, reasons: [], source_path: 'c_zone/metrics/net.yaml' }]))
    .mockResolvedValueOnce(Response.json({ code: 'WAREHOUSE_REQUIRED' }, { status: 422 }));
  vi.stubGlobal('fetch', fetch);
  render(view('sales', true, 'warehouse', true));
  const user = userEvent.setup();
  await submit(user);
  await user.click(await screen.findByRole('button', { name: '打开同版资产' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('同版资产不可用');
  expect(screen.getByText('净销售额')).toBeVisible();
});

it('opens a published definition only with target permission and clears it on revocation', async () => {
  const release = '1234567890abcdef1234567890abcdef';
  const hit = { ...metric, reasons: [], source_path: 'c_zone/metrics/net.yaml' };
  const fetch = vi.fn().mockResolvedValueOnce(results([hit])).mockResolvedValueOnce(Response.json({ code: 'OK', data: {
    release_id: release, items: [{ entity_ref: hit.ref, file_path: hit.source, definition: { description: '原版口径' } }],
    evidence_manifest: [{ entity_ref: hit.ref, section_anchor: null, revision: 3, evidence_sha256: 'a'.repeat(64) }],
  }}));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(view('sales', true, 'warehouse', true));
  const user = userEvent.setup();
  await submit(user);
  await user.click(await screen.findByRole('button', { name: '打开同版资产' }));
  expect(fetch.mock.calls[1][0]).toContain('published?release_id=' + release);
  expect(await screen.findByText(/原版口径/)).toHaveTextContent(/获批修订 3.*证据摘要/);
  rerender(view('sales', true, 'warehouse'));
  expect(screen.queryByText(/原版口径|打开同版资产/)).toBeNull();
});

it('rejects evidence for the wrong release', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(results([pgHit]))
    .mockResolvedValueOnce(results([{ ...pgHit, evidence: '销售额定义原文' }], [], 'abcdef1234567890abcdef1234567890'));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(view());
  await submit(user);
  await user.click(await screen.findByRole('button', { name: /查看来源/ }));
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toMatchObject({
    release_id: '1234567890abcdef1234567890abcdef', evidence_ref: 'metric:net',
  });
  expect(await screen.findByRole('alert')).toHaveTextContent('无法核对发布版本');
  expect(screen.queryByText('销售额定义原文')).toBeNull();
});

it('distinguishes three same-title documents by version and original lines when reading evidence', async () => {
  const documents = [
    ['doc_b49c8c4bd79146@ver_5c39bb3e2fb542 · sec_1 · L1–3', 'ver_5c39bb3e2fb542:sec_1:1:0', '初版'],
    ['doc_bae80818554245@ver_873f9f7b047e4b · sec_1 · L1–5', 'ver_873f9f7b047e4b:sec_1:1:0', '例外\n例外条款。\n排除改签。'],
    ['doc_10bc2fa98fb941@ver_fc57ff8777da44 · sec_1 · L1–4', 'ver_fc57ff8777da44:sec_1:1:0', '补充\n补充条款。'],
  ];
  const hits = documents.map(([source, ref, rule], index) => ({
    ...doc, title: '# 订单口径', source, ref, supplemental: index > 0,
    paths: index ? [documents[0][1] + ' → 有效订单 · 机票 · 运营订单 → ' + ref] : [],
    snippet: '# 订单口径\n有效订单需已出票且非测试单。' + rule + '\n详见规则。',
  }));
  const fetch = vi.fn().mockResolvedValueOnce(results(hits));
  for (const hit of hits) {
    fetch.mockResolvedValueOnce(results([{ ...hit, evidence: hit.snippet }]));
  }
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(view());
  await user.type(screen.getByLabelText('检索内容'), '初版{Enter}');
  const cards = await screen.findAllByRole('article');
  expect(cards).toHaveLength(3);
  for (const [index, [source, ref]] of documents.entries()) {
    const card = within(cards[index]);
    expect(card.getByText('document · ' + source)).toBeVisible();
    expect(card.getByText(index ? /补充出处/ : /直接命中/)).toBeVisible();
    await user.click(screen.getByRole('button', { name: '查看来源 · # 订单口径 · ' + source }));
    expect((await card.findByRole('status')).textContent).toBe(hits[index].snippet);
    expect(screen.getAllByRole('status')).toHaveLength(1);
    expect(JSON.parse(fetch.mock.calls[index + 1][1].body)).toMatchObject({
      query: '初版', release_id: '1234567890abcdef1234567890abcdef', evidence_ref: ref,
    });
  }
});

it('keeps a newly opened source when the previous project returns the same anchor late', async () => {
  let finish!: (response: Response) => void;
  const late = new Promise<Response>(resolve => { finish = resolve; });
  const release = 'abcdef1234567890abcdef1234567890';
  const fetch = vi.fn().mockResolvedValueOnce(results([doc])).mockReturnValueOnce(late)
    .mockResolvedValueOnce(results([doc], [], release))
    .mockResolvedValueOnce(results([{ ...doc, evidence: '乙项目的退款规则' }], [], release));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  const { rerender } = render(view());
  await submit(user);
  await user.click(screen.getByRole('button', { name: /查看来源/ }));
  expect(screen.getByText('正在读取原文…')).toBeVisible();
  rerender(view('other'));
  expect(fetch.mock.calls[1][1].signal.aborted).toBe(true);
  await submit(user);
  await user.click(screen.getByRole('button', { name: /查看来源/ }));
  expect(await screen.findByText('乙项目的退款规则')).toBeVisible();
  await act(async () => finish(results([{ ...doc, evidence: '甲项目的退款规则' }])));
  expect(screen.getByText('乙项目的退款规则')).toBeVisible();
  expect(screen.queryByText('甲项目的退款规则')).toBeNull();
  expect(fetch.mock.calls[3][0]).toBe('/api/v1/retrieval/other/debug-search');
  expect(JSON.parse(fetch.mock.calls[3][1].body)).toMatchObject({ release_id: release, evidence_ref: doc.ref });
});

it('retries against the live release directly from the expired-release alert and distinguishes archived 404s', async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(failure(404))
    .mockResolvedValueOnce(results([metric]))
    .mockResolvedValueOnce(failure(404));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={['/p/sales/retrieval?release_id=' + 'd'.repeat(32)]}>
    <RetrievalPanel project={projectFixture({ project_id: 'sales', type: 'warehouse', name: 'sales' }, created)} canReadAssets />
  </MemoryRouter>);
  await submit(user);
  expect(await screen.findByRole('alert')).toHaveTextContent(/指定发布已失效.*req_debug/);
  await user.click(screen.getByRole('button', { name: '改用当前生效发布重试' }));
  expect(await screen.findByText(metric.title)).toBeVisible();
  expect(screen.getByLabelText('指定发布号')).toHaveValue('');
  expect(JSON.parse(fetch.mock.calls[1][1].body)).not.toHaveProperty('release_id');

  cleanup();
  render(<MemoryRouter>
    <RetrievalPanel project={projectFixture({ project_id: 'arch', type: 'warehouse', name: 'arch', status: 'archived' }, created)} canReadAssets />
  </MemoryRouter>);
  await submit(user);
  expect(await screen.findByText(/项目已归档，当前暂无可读发布/)).toBeVisible();

  cleanup();
  const pinned = 'f'.repeat(32);
  const fetchRetired = vi.fn()
    .mockResolvedValueOnce(Response.json({ code: 'RELEASE_UNAVAILABLE', message: 'retired', request_id: 'req_409', data: null }, { status: 409 }))
    .mockResolvedValueOnce(results([metric]))
    .mockResolvedValueOnce(results([metric], [], pinned))
    .mockResolvedValueOnce(failure(404))
    .mockResolvedValueOnce(results([metric]));
  vi.stubGlobal('fetch', fetchRetired);
  render(<MemoryRouter initialEntries={['/p/sales/retrieval?release_id=' + pinned]}>
    <RetrievalPanel project={projectFixture({ project_id: 'sales', type: 'warehouse', name: 'sales' }, created)} canReadAssets />
  </MemoryRouter>);
  await submit(user);
  expect(await screen.findByRole('alert')).toHaveTextContent(/指定发布已失效.*req_409/);
  await user.click(screen.getByRole('button', { name: '改用当前生效发布重试' }));
  expect(await screen.findByText(metric.title)).toBeVisible();
  expect(JSON.parse(fetchRetired.mock.calls[1][1].body)).not.toHaveProperty('release_id');

  cleanup();
  render(<MemoryRouter initialEntries={['/p/sales/retrieval?release_id=' + pinned]}>
    <RetrievalPanel project={projectFixture({ project_id: 'sales', type: 'warehouse', name: 'sales' }, created)} canReadAssets />
  </MemoryRouter>);
  await submit(user);
  await user.click(await screen.findByRole('button', { name: /查看来源/ }));
  expect(await screen.findByRole('alert')).toHaveTextContent(/版本或出处已失效/);
  await user.click(screen.getByRole('button', { name: '改用当前生效发布重试' }));
  expect(await screen.findByText(metric.title)).toBeVisible();
  expect(screen.getByLabelText('指定发布号')).toHaveValue('');
  expect(JSON.parse(fetchRetired.mock.calls[4][1].body)).not.toHaveProperty('release_id');
});

it('rejects evidence readback when source_path or line range disagrees with the selected hit', async () => {
  const cHit = { ...metric, source_path: 'c_zone/metrics/net.yaml', start_line: 10, end_line: 18 };
  const fetch = vi.fn()
    .mockResolvedValueOnce(results([cHit]))
    .mockResolvedValueOnce(results([{ ...cHit, source_path: 'c_zone/metrics/other.yaml', evidence: '伪造路径正文' }]))
    .mockResolvedValueOnce(results([cHit]))
    .mockResolvedValueOnce(results([{ ...cHit, start_line: 99, evidence: '伪造行号正文' }]));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(view());
  await submit(user);
  await user.click(await screen.findByRole('button', { name: /查看来源/ }));
  expect(await screen.findByRole('alert')).toHaveTextContent('无法核对版本或出处');
  expect(screen.queryByText('伪造路径正文')).toBeNull();
  await submit(user);
  await user.click(await screen.findByRole('button', { name: /查看来源/ }));
  expect(await screen.findByRole('alert')).toHaveTextContent('无法核对版本或出处');
  expect(screen.queryByText('伪造行号正文')).toBeNull();
});

it('clears URL release_id when manually emptied and resets copy feedback across searches', async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(results([metric]))
    .mockResolvedValueOnce(Response.json({
      code: 'OK', request_id: 'req_search_2', data: {
        release_id: '1234567890abcdef1234567890abcdef', a_recall_enabled: true, storage_backend: 'postgresql',
        hits: [metric], degraded: [], channels: ['exact'],
      },
    }));
  vi.stubGlobal('fetch', fetch);
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={['/p/sales/retrieval?release_id=' + 'e'.repeat(32)]}>
    <RetrievalPanel project={projectFixture({ project_id: 'sales', type: 'warehouse', name: 'sales' }, created)} canReadAssets />
  </MemoryRouter>);
  const releaseInput = screen.getByLabelText('指定发布号');
  expect(releaseInput).toHaveValue('e'.repeat(32));
  await user.clear(releaseInput);
  await submit(user);
  expect(JSON.parse(fetch.mock.calls[0][1].body)).not.toHaveProperty('release_id');
  const snapshot = within(await screen.findByLabelText('本次调试请求'));
  await user.click(snapshot.getByRole('button', { name: '复制调试请求号' }));
  expect(snapshot.getByText('已复制')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '检索' }));
  await screen.findByText('req_search_2');
  expect(screen.queryByText('已复制')).toBeNull();
});
