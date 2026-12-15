import { ScenarioPanel, ScenarioReverse } from './ScenarioPanel';
import userEvent from '@testing-library/user-event';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project: ProjectItem = {
  storage_backend: "legacy",
  project_id: 'proj_dw', name: '航线数仓', type: 'warehouse', status: 'active',
  description: '', dtb_pull_configured: true, b_table_count: 3, members_version: 1,
  git_repo_url: '', neo4j_db: 'sda_proj_dw', milvus_collection: 'sda_proj_dw_chunks',
  created_at_utc: '', updated_at_utc: '', provision_state: { graph_db: 'done', vector_collection: 'done' },
};

function panel(overrides: Partial<ProjectItem> = {}) {
  return <MemoryRouter><ZoneCSemanticsPanel project={{ ...project, ...overrides }} /></MemoryRouter>;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const metric = { ref: 'metric:air__gmv', name: '成交额', description: '订单金额合计', unit: '元', tables: ['hive.air_dw.sales'] };
const row = {
  ref: 'scenario:air__adp', display_name: '机票 ADP', description: '交易分析', metric_count: 1,
  overview: [metric], concepts: [], documents: [{ doc_id: 'd', name: 'guide.md', version_id: 'v1' }],
  groups: [{ name: '经营', metrics: [metric] }], questions: ['成交趋势如何？'], unavailable: true,
};
function response(items = [row], page = 1) {
  return Response.json({ code: 'OK', data: { project_id: 'proj_dw', commit_sha: 'c1', a_snapshot_ref: 'a1',
    is_head: true, published: false, build_state: null, items: { items, page, total_pages: items.length ? 2 : 0, total: items.length ? 11 : 0 } } });
}

it('pins searches, pagination, document and metric detail, restoring keyboard focus on return', async () => {
  const user = userEvent.setup();
  const urls: URL[] = [];
  vi.stubGlobal('fetch', async (url: string) => {
    const u = new URL(url, 'http://test');
    urls.push(u);
    if (url.includes('/zone-c/entities?')) return response([]);
    if (url.includes('/documents/')) return Response.json({code: 'OK', data: {
      project_id: 'proj_dw', doc_id: 'd', active_version: {version_id: 'v2'}, lines: [{text: '新版原文'}],
    }});
    return response([row], Number(u.searchParams.get('page')));
  });
  render(panel());
  await user.click(screen.getByRole('tab', {name:'业务场景'}));
  await user.type(await screen.findByRole('searchbox'), '票务{Enter}');
  await user.click(await screen.findByRole('button', {name:'下一页'}));
  const listUrl = urls.at(-1)!.searchParams;
  expect(Object.fromEntries(listUrl)).toMatchObject({search:'票务',page:'2',commit_sha:'c1',a_snapshot_ref:'a1'});
  await user.click(await screen.findByRole('button', {name:/机票 ADP/}));
  expect(await screen.findByText('成交趋势如何？')).toBeVisible();
  expect(screen.getByText(/部分引用/)).toBeVisible();
  await user.click(screen.getAllByRole('button',{name:/成交额/})[0]);
  expect(screen.getByText('hive.air_dw.sales')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'返回场景'}));
  expect(screen.getAllByRole('button',{name:/成交额/})[0]).toHaveFocus();
  await user.click(screen.getByRole('button',{name:/guide.md/}));
  expect(await screen.findByText('指定版本不可用')).toBeVisible();
  expect(urls.at(-1)!.searchParams.get('version_id')).toBe('v1');
  expect(screen.queryByText('新版原文')).toBeNull();
  await user.click(screen.getByRole('button',{name:'返回场景'}));
  await user.click(screen.getByRole('button',{name:'返回列表'}));
  expect(screen.getByRole('button',{name:/机票 ADP/})).toHaveFocus();
  expect(screen.getByRole('searchbox')).toHaveValue('票务');
  expect(screen.getByText(/第 2 页/)).toBeVisible();
});

it('drops late replies on project changes and does not expose data on forbidden', async () => {
  const user = userEvent.setup();
  let reply!: (r:Response)=>void;
  vi.stubGlobal('fetch', async (url:string) => {
    if (url.includes('proj_other')) return Response.json({code:'FORBIDDEN',message:'不可显示'},{status:403});
    if (url.includes('/scenarios')) return new Promise<Response>(resolve=>{reply=resolve;});
    return response([]);
  });
  const view=render(panel());
  await user.click(screen.getByRole('tab',{name:'业务场景'}));
  view.rerender(panel({project_id:'proj_other'}));
  reply(response());
  expect(await screen.findByText('无权浏览业务场景')).toBeVisible();
  expect(screen.queryByText('机票 ADP')).toBeNull();
});

it('rechecks access at the pinned revision before revealing a selected scenario', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', async (url:string) => {
    if (url.includes('/zone-c/entities?')) return response([]);
    if (url.includes('scenario_ref=')) return Response.json({code:'FORBIDDEN'}, {status:403});
    return response();
  });
  render(panel());
  await user.click(screen.getByRole('tab',{name:'业务场景'}));
  await user.click(await screen.findByRole('button',{name:/机票 ADP/}));
  expect(await screen.findByText('无权浏览业务场景')).toBeVisible();
  expect(screen.queryByText('成交趋势如何？')).toBeNull();
});

it('reverse lookup pins the exact source version, retains failure state and restores the trigger', async () => {
  const user = userEvent.setup();
  const calls: URL[] = [];
  vi.stubGlobal('fetch', async (url:string) => {
    calls.push(new URL(url,'http://local'));
    return calls.length === 1 ? Response.json({code:'ERROR'},{status:500}) : response([]);
  });
  render(<ScenarioReverse projectId="proj_dw" warehouse docId="doc1" versionId="v1" />);
  const trigger = screen.getByRole('button',{name:'查看所属场景'});
  await user.click(trigger);
  expect(await screen.findByText('业务场景加载失败')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'重试'}));
  expect(await screen.findByText('该版本暂无所属场景')).toBeVisible();
  expect(Object.fromEntries(calls.at(-1)!.searchParams)).toMatchObject({doc_id:'doc1',version_id:'v1'});
  await user.keyboard('{Escape}');
  expect(trigger).toHaveFocus();
});

it.each([['c2', 'a1'], ['c1', 'a2']])('resets same-project navigation and rejects late data at %s %s', async (commit,snapshot) => {
  let reply!: (r:Response)=>void;
  vi.stubGlobal('fetch', async (url:string) => {
    const query=new URL(url,'http://test').searchParams;
    if (query.get('commit_sha')==='c1' && query.get('a_snapshot_ref')==='a1') {
      return new Promise<Response>(resolve => {reply=resolve;});
    }
    const result=await response([{...row,display_name:'切换后'}]).json();
    return Response.json({...result,data:{...result.data,commit_sha:commit,a_snapshot_ref:snapshot}});
  });
  const view=render(<ScenarioPanel projectId="proj_dw" warehouse commit="c1" snapshot="a1" />);
  view.rerender(<ScenarioPanel projectId="proj_dw" warehouse commit={commit} snapshot={snapshot} />);
  reply(response());
  expect(await screen.findByText('切换后')).toBeVisible();
  expect(screen.queryByText('机票 ADP')).toBeNull();
});

it('explains when the reverse source cannot be verified', async () => {
  vi.stubGlobal('fetch', async () => Response.json({code:'SCENARIO_SOURCE_UNAVAILABLE',message:'不可用'},{status:409}));
  render(<ScenarioPanel projectId="proj_dw" warehouse docId="d" versionId="v1" />);
  expect(await screen.findByText('指定版本的原文暂时不可用')).toBeVisible();
});

it('retries detail on the pinned page and refreshes publication metadata',async()=>{
  const user = userEvent.setup();
  let attempts=0;
  vi.stubGlobal('fetch',async (url:string)=>{
    if (!url.includes('scenario_ref=')) return response();
    if (++attempts===1) return Response.json({}, {status:503});
    const result=await response().json();
    return Response.json({...result,data:{...result.data,is_head:false,build_state:'succeeded',published:true}});
  });
  render(<ScenarioPanel projectId="proj_dw" warehouse />);
  await user.click(await screen.findByRole('button',{name:/机票 ADP/}));
  await user.click(await screen.findByRole('button',{name:'重试'}));
  expect(await screen.findByText('成交趋势如何？')).toBeVisible();
  expect(screen.getByText(/历史提交/)).toBeVisible();
  expect(screen.getByText(/succeeded · 当前发布/)).toBeVisible();
});
