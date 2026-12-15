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

it('edits one revision by keyboard, preserves invalid YAML and compares a concurrent change', async () => {
  const user = userEvent.setup();
  const second = { ...metric, ref: 'metric:air__count', name: '订单数' };
  const scenario = {
    ref: row.ref, display_name: row.display_name, description: row.description,
    ai_context: { synonyms: ['票务'] }, metric_groups: [{ name: '规模', metrics: [metric.ref, second.ref] }],
    overview_metrics: [metric.ref, second.ref],
  };
  const doc = { layer: 'scenario', template_version: 1, scenarios: [scenario] };
  let current = '原稿';
  const saved: Record<string, unknown>[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.includes('/zone-c/entities?')) return response([]);
    if (url.includes('/scenario-editor')) return Response.json({code:'OK',data:{
      project_id:'proj_dw', file_path:'scenarios/adp.yaml', scenario_ref:row.ref,
      base_commit:'c1', a_snapshot_ref:'a1', operation:'update', revision:0,
      choices:[metric,second], structured_doc:doc, yaml_content:current,
    }});
    if (url.endsWith('/validate')) {
      const body = JSON.parse(String(init.body));
      return Response.json({code:'OK',data:body.yaml_content === 'bad' ?
        { valid:false, issues:[{path:'scenarios[0].ref',message:'键无效'}] } :
        {valid:true, structured_doc:body.structured_doc,normalized_yaml:'已调序'}});
    }
    if (url.endsWith('/validate-batch')) return Response.json({code:'OK',data:{
      valid:true,base_c_commit:'c1',files_summary:[{file_path:'scenarios/adp.yaml',diff_text:'+ 新场景'}],
      impact_summary:{affected_entities:['scenario:air__adp']},
    }});
    if (url.endsWith('/drafts')) {
      saved.push(JSON.parse(String(init.body)));
      current='他人草稿';
      return Response.json({code:'REVISION_CONFLICT',message:'修订冲突', data:{current:{yaml_content:current,proposal_id:'p1'}}}, {status:409});
    }
    return response();
  });
  render(panel());
  await user.click(screen.getByRole('tab',{name:'业务场景'}));
  await user.click(await screen.findByRole('button',{name:/机票 ADP/}));
  await user.click(await screen.findByRole('button',{name:'编辑场景'}));
  (await screen.findByRole('button',{name:'上移概览第 2 项'})).focus();
  await user.keyboard('{Enter}');
  await user.click(screen.getByRole('button',{name:'保存场景草稿'}));
  expect(await screen.findByText('+ 新场景')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'确认送审'}));
  await screen.findByText(/修订冲突/);
  expect(saved[0]).toMatchObject({scenario_ref:row.ref,base_commit:'c1',expected_revision:0,
    structured_doc:{...doc,scenarios:[{...scenario,overview_metrics:[second.ref,metric.ref]}]}});
  expect(screen.getByText(/他人草稿/)).toBeVisible();
  expect(screen.getByRole('button',{name:'重载最新修订'})).toBeVisible();
  await user.click(screen.getByRole('button',{name:'YAML'}));
  const source = await screen.findByRole('textbox',{name:'场景 YAML'});
  expect(source).toHaveValue('已调序');
  await user.clear(source);
  await user.type(source,'bad');
  await user.click(screen.getByRole('button',{name:'表单'}));
  expect(await screen.findByText(/scenarios\[0\].ref/)).toBeVisible();
  expect(source).toHaveValue('bad');
});

it('creates a scene using visible assets, restoring the saved revision after remount', async () => {
  const user = userEvent.setup();
  const options = [
    metric, {ref:'c1',name:'说明',version:'doc-7'}, {ref:'concept:air__adp',name:'机票'},
  ];
  const created = {
    project_id:'proj_dw', layer:'scenario', proposal_id:'prop_1', revision:1, operation:'create',
    file_path:'scenarios/air/adp.yaml', scenario_ref:row.ref, status:'pending_review', commit_message:'ADP',
  };
  let snapshot: Record<string,unknown> | undefined;
  vi.stubGlobal('fetch', async (url:string, init:RequestInit) => {
    if (url.includes('/zone-c/entities?')) return response([]);
    if (url.includes('/zone-c/files?')) return Response.json({code:'OK',data:{
      drafts:snapshot ? [created] : [], folders:[],items:{items:[],total:0}
    }});
    if (url.includes('/scenario-editor')) return Response.json({code:'OK',data:{
      project_id:'proj_dw',base_commit:'c1',a_snapshot_ref:'a1',revision:0,operation:'create',
      choices:options,file_path:'',scenario_ref:'',yaml_content:'',
      ...(snapshot && {...created,structured_doc:snapshot}),
    }});
    if (url.endsWith('/validate-batch')) return Response.json({code:'OK',data:{
      valid:true,base_c_commit:'c1',files_summary:[{file_path:'scenarios/adp.yaml',diff_text:'+ 新场景'}],
      impact_summary:{affected_entities:['scenario:air__adp']},
    }});
    if (url.endsWith('/drafts')) {
      snapshot=JSON.parse(String(init.body)).structured_doc;
      return Response.json({code:'OK',data:created});
    }
    return response([]);
  });
  const view=render(panel());
  await user.click(screen.getByRole('tab',{name:'业务场景'}));
  await user.click(await screen.findByRole('button',{name:'新建场景'}));
  const path=await screen.findByLabelText('场景文件');
  await user.clear(path);
  await user.type(path,created.file_path);
  await user.type(screen.getByLabelText('稳定键'),row.ref);
  await user.type(screen.getByLabelText('场景名称'),'ADP');
  await user.type(screen.getByLabelText('场景说明'),'交易');
  await user.selectOptions(screen.getByRole('combobox',{name:'文档'}),'c1');
  await user.selectOptions(screen.getByRole('combobox',{name:'概念'}),'concept:air__adp');
  await user.click(screen.getByRole('button',{name:'添加分组'}));
  await user.type(screen.getByLabelText('分组名称 1'),'经营');
  await user.selectOptions(screen.getByRole('combobox',{name:'分组 1 指标'}),metric.ref);
  await user.selectOptions(screen.getByRole('combobox',{name:'概览'}),metric.ref);
  await user.click(screen.getByRole('button',{name:'保存场景草稿'}));
  expect(await screen.findByText('+ 新场景')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'确认送审'}));
  expect(await screen.findByText(/待人工审校/)).toBeVisible();
  expect(snapshot).toMatchObject({scenarios:[{ref:row.ref,document_refs:[{doc_id:'c1'}],
    concept_refs:['concept:air__adp'],metric_groups:[{name:'经营',metrics:[metric.ref]}],overview_metrics:[metric.ref]}]});
  view.unmount();
  render(panel());
  await user.click(screen.getByRole('tab',{name:'业务场景'}));
  await user.click(await screen.findByRole('button',{name:/继续草稿/}));
  expect(await screen.findByLabelText('场景名称')).toHaveValue('ADP');
  expect(screen.getByLabelText('稳定键')).toBeDisabled();
});

it('opens empty YAML for pasting before a new scene has a valid path or form', async () => {
  const user=userEvent.setup();
  vi.stubGlobal('fetch',async (url:string) => {
    if (url.includes('/scenario-editor')) return Response.json({code:'OK',data:{
      project_id:'proj_dw',base_commit:'c1',a_snapshot_ref:'a1',revision:0,operation:'create',
      choices:[],file_path:'',scenario_ref:'',yaml_content:'',
    }});
    return response([]);
  });
  render(panel());
  await user.click(screen.getByRole('tab',{name:'业务场景'}));
  await user.click(await screen.findByRole('button',{name:'新建场景'}));
  await user.click(await screen.findByRole('button',{name:'YAML'}));
  const source=await screen.findByRole('textbox',{name:'场景 YAML'});
  await user.click(source);
  await user.paste('layer: scenario');
  expect(source).toHaveValue('layer: scenario');
});
