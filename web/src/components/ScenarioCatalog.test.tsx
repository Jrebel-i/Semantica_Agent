import { catalogWarehouse } from '../test/projectFixtures';
import { ScenarioPanel, ScenarioReverse } from './ScenarioPanel';
import { AssignOntology, ScenarioDelivery } from './ScenarioReview';
import { entries, withEntries, type Manifest } from './ScenarioForm';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
import { act, cleanup, fireEvent, render, screen, within, waitFor } from '@testing-library/react';
import { createMemoryRouter, Link, MemoryRouter, RouterProvider } from 'react-router-dom';
import { UnsavedChanges } from './UnsavedChanges';
import { NativeEditor } from './NativeModels';
import { MappingEditor } from './MappingEditor';
import ledger from '../test/mapping-ledger';
import type { MappingLedger } from '../lib/semanticsApi';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project = catalogWarehouse();

function panel(overrides: Partial<ProjectItem> = {}) {
  return <MemoryRouter><ZoneCSemanticsPanel project={{ ...project, ...overrides }} /></MemoryRouter>;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  sessionStorage.clear();
  localStorage.removeItem(AUTH_TOKEN_STORAGE_KEY);
  vi.restoreAllMocks();
});

const metric = { ref: 'metric:air__gmv', name: '成交额', description: '订单金额合计', unit: '元', tables: ['hive.air_dw.sales'] };
const ontologyPath='ontology/air.ontology.yaml';
const base={version:'0.3.0.dev0',name:'air',ontology:[{concept:'OrderCode',type:'ValueType',extends:['String'],description:'订单编号',annotations:{semantica:{schema_version:1,display_name:'订单编号',ref:'concept:air__order_code'}}}]};
async function browseScenarios(user:ReturnType<typeof userEvent.setup>) {
  expect(screen.queryByRole('tab',{name:'业务场景'})).toBeNull();
  await user.click(screen.getByLabelText('更多操作'));
  await user.click(screen.getByRole('button',{name:'按场景浏览'}));
}

const row = {
  file_path:ontologyPath,
  ref: 'scenario:air__adp', display_name: '机票 ADP', description: '交易分析', metric_count: 1,
  overview: [metric], concepts: [], knowledge_refs: [{ref:'knowledge:air__guide',purpose:'background'}],
  groups: [{ name: '经营', metrics: [metric] }], questions: ['成交趋势如何？'], unavailable: true,
};
function response(items = [row], page = 1) {
  return Response.json({ code: 'OK', data: { project_id: 'proj_dw', commit_sha: 'c1', a_snapshot_ref: 'a1',
    is_head: true, published: false, build_state: null, items: { items, page, total_pages: items.length ? 2 : 0, total: items.length ? 11 : 0 } } });
}

it.each(['mapping', 'model', 'topic'])('protects unsaved %s edits and releases the guard after reverting', async kind => {
  const user = userEvent.setup();
  const router = createMemoryRouter([
    { path: '/', element: <UnsavedChanges>
      <Link to="/settings">离开编辑器</Link>
      {kind === 'mapping'
        ? <MappingEditor ledger={ledger as MappingLedger} target="new" onClose={() => {}} onDenied={() => {}} onSaved={() => {}} />
        : <NativeEditor detail={null} close={() => {}} projectId={project.project_id} knowledgeOnly={false} topicOnly={kind === 'topic'} />}
    </UnsavedChanges> },
    { path: '/settings', element: <p>已进入设置页</p> },
  ]);
  render(<RouterProvider router={router} />);
  const input = kind === 'mapping' ? screen.getByTestId('mapping-predicate') :
    screen.getByLabelText(kind === 'topic' ? 'knowledge/air/adp_flow.md' : ontologyPath);
  const original = (input as HTMLInputElement).value;
  fireEvent.change(input, { target: { value: 'edited' } });
  fireEvent.click(screen.getByText('离开编辑器'));
  await user.click(await screen.findByText('取消留在当前页'));
  expect(input).toHaveValue('edited');
  fireEvent.change(input, { target: { value: original } });
  fireEvent.click(screen.getByText('离开编辑器'));
  expect(await screen.findByText('已进入设置页')).toBeVisible();
  router.dispose();
});

it.each(['file','search','catalog'])('opens the scoped scenario from %s and restores context after visiting its metric',async origin=>{
  const user=userEvent.setup();
  const doc=withEntries(base,[adp]);
  const model='semantic_models/air_order.semantic_model.yaml';
  const requests:URL[]=[];
  vi.stubGlobal('fetch',async(url:string)=>{
    const request=new URL(url,location.origin);
    requests.push(request);
    const query=request.searchParams;
    const ok=(data:unknown)=>Response.json({code:'OK',data});
    if(url.includes('/entities/scenarios')) return response([row],Number(query.get('page')));
    if(url.includes('/scenario-editor')) return ok({project_id:project.project_id,file_path:ontologyPath,scenario_ref:row.ref,
      base_commit:'c1',a_snapshot_ref:'a1',operation:'update',revision:0,choices:[metric],structured_doc:doc,yaml_content:''});
    if(url.includes('/entities?')) {
      const item={entity_ref:row.ref,entity_kind:'scenario',display_name:row.display_name,file_path:ontologyPath,commit_sha:'c1',tree_commit_sha:'c1',structured_payload:adp};
      return ok({items:{items:[item]},selected_entity:query.get('entity_ref')===metric.ref?{
        ...item,entity_ref:metric.ref,entity_kind:'metric',display_name:metric.name,file_path:model,structured_payload:{expression:{sql:'SUM(amount)'}},yaml_content:'metric excerpt',
      }:item});
    }
    const path=query.get('path');
    return ok({items:{items:[{file_path:ontologyPath}]},current_head:'c1',selected_file:path?{
      file_path:path,commit_sha:'c1',validation:{valid:true},structured_doc:path===model?{name:'air_order'}:doc,yaml_content:'source',
    }:null});
  });
  render(panel());
  if(origin==='catalog') {
    await browseScenarios(user);
    await user.type(await screen.findByRole('searchbox'),'票务{Enter}');
    await user.click(await screen.findByText('下一页'));
    await screen.findByText(/第 2 页/);
    await user.click(screen.getByRole('button',{name:/机票 ADP/}));
  } else {
    if(origin==='file') await user.click(await screen.findByTestId('zone-c-file-'+ontologyPath));
    else {
      await user.click(screen.getByLabelText('筛选条件'));
      await user.selectOptions(screen.getByLabelText('搜索范围'),'repository');
    }
    await user.click(await screen.findByRole('button',{name:/机票 ADP/}));
    expect(await screen.findByText('编辑完整文件草稿')).toBeVisible();
  }
  await user.click(await screen.findByText('编辑场景'));
  expect(await screen.findByLabelText('稳定键')).toHaveValue(row.ref);
  expect(requests.find(r=>r.pathname.endsWith('/scenario-editor'))?.searchParams.get('scenario_ref')).toBe(row.ref);
  await user.click(screen.getByText('编辑原指标'));
  expect(await screen.findByText('metric excerpt')).toBeVisible();
  await user.click(screen.getByText(origin==='catalog'?'返回场景':'返回上一级'));
  await waitFor(()=>expect(screen.getByText('编辑场景')).toHaveFocus());
  if(origin==='catalog') {
    expect(screen.getByText('成交趋势如何？')).toBeVisible();
    await user.click(screen.getByText('返回列表'));
    expect(screen.getByRole('searchbox')).toHaveValue('票务');
    expect(screen.getByText(/第 2 页/)).toBeVisible();
    expect(screen.getByRole('button',{name:/机票 ADP/})).toHaveFocus();
  }
});

it('protects a dirty scenario and commits chat selection only after leaving', async () => {
  const user = userEvent.setup();
  const path = '/p/proj_dw/knowledge/semantics?tab=scenarios';
  window.history.pushState({}, '', path);
  localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'test-session');
  const storage = 'chat-selection:' + JSON.stringify(['u', 's', project.project_id, true]);
  sessionStorage.setItem(storage, 'original');
  const requests: string[] = [];
  const session = { project_id: project.project_id, session_id: 'other', title: '其他对话', lifecycle: 'active' };
  vi.stubGlobal('fetch', async (url: string) => {
    const ok = (data: unknown) => Response.json({ code: 'OK', data });
    if (url.endsWith('/auth/session')) return ok({ session_id: 's', user: {
      user_id: 'u', status: 'active', display_name: '成员', permissions: ['admin:platform'] } });
    if (url.endsWith('/projects')) return ok({ items: [project, { ...project, project_id: 'other' }] });
    if (url.includes('/chat/sessions?')) return ok({ items: [session], total: 1 });
    if (url.includes('/chat/sessions/')) {
      requests.push(url);
      return ok(url.includes('/attachments') ? { items: [] } : session);
    }
    if (url.includes('/scenario-editor')) return ok({ project_id: project.project_id, file_path: ontologyPath,
      scenario_ref: row.ref, base_commit: 'c1', a_snapshot_ref: 'a1', operation: 'update', revision: 0,
      choices: [metric], structured_doc: withEntries(base, [{ ref: row.ref, display_name: row.display_name, description: row.description }]), yaml_content: '' });
    if (url.includes('/zone-c/')) return response();
    return ok({ ready: true, items: [] });
  });
  render(<App />);
  await user.click(await screen.findByRole('button', { name: /机票 ADP/ }));
  await user.click(await screen.findByRole('button', { name: '编辑场景' }));
  await user.type(await screen.findByLabelText('场景名称'), '修改');
  for (const link of [screen.getByText('新建问数'), screen.getByTitle('其他对话')]) {
    fireEvent.click(link);
    await user.click(await screen.findByText('取消留在当前页'));
    expect(screen.getByLabelText('场景名称')).toHaveValue('机票 ADP修改');
    expect(sessionStorage.getItem(storage)).toBe('original');
    expect(requests).toEqual([]);
  }
  fireEvent.click(screen.getByRole('button', { name: /搜索 Ctrl K/ }));
  fireEvent.click(within(screen.getByRole('dialog', { name: '搜索' })).getByRole('button', { name: '其他对话' }));
  await user.click(await screen.findByText('取消留在当前页'));
  expect(sessionStorage.getItem(storage)).toBe('original');
  expect(requests).toEqual([]);
  fireEvent.click(screen.getByTestId('header-project-context'));
  fireEvent.click(screen.getByTestId('project-option-other'));
  await user.click(await screen.findByText('取消留在当前页'));
  expect(screen.getByLabelText('场景名称')).toHaveValue('机票 ADP修改');
  fireEvent.click(screen.getByTitle('其他对话'));
  await user.click(await screen.findByText('放弃更改并离开'));
  expect(await screen.findByRole('heading', { name: '其他对话' })).toBeVisible();
  expect(requests.every(url => url.includes('/sessions/other'))).toBe(true);
  expect(sessionStorage.getItem(storage)).toBe('other');
});

it('pins searches, pagination, topic and metric detail, restoring keyboard focus on return', async () => {
  const user = userEvent.setup();
  const urls: URL[] = [];
  vi.stubGlobal('fetch', async (url: string) => {
    const u = new URL(url, 'http://test');
    urls.push(u);
    if (url.includes('/zone-c/entities?')) return response([]);
    return response([row], Number(u.searchParams.get('page')));
  });
  render(panel());
  await browseScenarios(user);
  expect(await screen.findByText('场景搜索 · 全项目')).toBeVisible();
  expect(screen.getByText(ontologyPath)).toBeVisible();
  await user.type(await screen.findByRole('searchbox'), '票务{Enter}');
  for (const page of ['2', '1', '2']) {
    await user.click(await screen.findByRole('button', {name:page === '2' ? '下一页' : '上一页'}));
    expect(await screen.findByText('第 ' + page + ' 页 · 共 11 项')).toBeVisible();
    const listUrl = urls.at(-1)!.searchParams;
    expect(Object.fromEntries(listUrl)).toMatchObject({search:'票务',page,commit_sha:'c1',a_snapshot_ref:'a1'});
  }
  await user.click(await screen.findByRole('button', {name:/机票 ADP/}));
  expect(await screen.findByText('成交趋势如何？')).toBeVisible();
  expect(screen.getByText(/部分引用/)).toBeVisible();
  await user.click(screen.getAllByRole('button',{name:/成交额/})[0]);
  expect(screen.getByText('hive.air_dw.sales')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'返回场景'}));
  expect(screen.getAllByRole('button',{name:/成交额/})[0]).toHaveFocus();
  expect(screen.getByText(/背景专题 · knowledge:air__guide/)).toBeVisible();
  expect(urls.some(url=>url.pathname.includes('/zone-a/'))).toBe(false);
  await user.click(screen.getByRole('button',{name:'返回列表'}));
  expect(screen.getByRole('button',{name:/机票 ADP/})).toHaveFocus();
  expect(screen.getByRole('searchbox')).toHaveValue('票务');
  expect(screen.getByText(/第 2 页/)).toBeVisible();
});

it('drops late replies on project changes and does not expose data on forbidden', async () => {
  for (const status of [403, 200]) {
    const user = userEvent.setup();
    let reply!: (r:Response)=>void;
    vi.stubGlobal('fetch', async (url:string) => {
      if (url.includes('proj_other')) {
        if (status === 403) return Response.json({code:'FORBIDDEN',message:'不可显示'},{status});
        const next = await response([{...row,display_name:'新项目场景'}]).json();
        return Response.json({...next,data:{...next.data,project_id:'proj_other'}});
      }
      if (url.includes('/scenarios')) return new Promise<Response>(resolve=>{reply=resolve;});
      return response([]);
    });
    const view=render(panel());
    await browseScenarios(user);
    view.rerender(panel({project_id:'proj_other'}));
    const current = status === 403 ? '无权浏览业务场景' : '新项目场景';
    expect(await screen.findByText(current)).toBeVisible();
    await act(async () => reply(response()));
    expect(screen.getByText(current)).toBeVisible();
    expect(screen.queryByText('机票 ADP')).toBeNull();
    view.unmount();
  }
});

it('rechecks access at the pinned revision before revealing a selected scenario', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', async (url:string) => {
    if (url.includes('/zone-c/entities?')) return response([]);
    if (url.includes('scenario_ref=')) return Response.json({code:'FORBIDDEN'}, {status:403});
    return response();
  });
  render(panel());
  await browseScenarios(user);
  await user.click(await screen.findByRole('button',{name:/机票 ADP/}));
  expect(await screen.findByText('无权浏览业务场景')).toBeVisible();
  expect(screen.queryByText('成交趋势如何？')).toBeNull();
});

it.each([500, 502, 503])('reverse lookup keeps the exact topic and commit through %i and restores the trigger', async status => {
  const user = userEvent.setup();
  const calls: URL[] = [];
  vi.stubGlobal('fetch', async (url:string) => {
    calls.push(new URL(url,'http://local'));
    return calls.length === 1 ? Response.json({code:'ERROR'},{status}) : response([]);
  });
  render(<ScenarioReverse projectId="proj_dw" warehouse target="knowledge:air__guide" commit="c1" />);
  const trigger = screen.getByRole('button',{name:'查看所属场景'});
  await user.click(trigger);
  expect(await screen.findByText('业务场景加载失败')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'重试'}));
  expect(await screen.findByText('该版本暂无所属场景')).toBeVisible();
  expect(Object.fromEntries(calls.at(-1)!.searchParams)).toMatchObject({target_ref:'knowledge:air__guide',commit_sha:'c1'});
  await user.keyboard('{Escape}');
  expect(trigger).toHaveFocus();
});

it.each([['c2', 'a1'], ['c1', 'a2'], ['c2', 'a2']])('resets same-project navigation and rejects late data at %s %s', async (commit,snapshot) => {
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
  vi.stubGlobal('fetch', async () => Response.json({code:'NOT_FOUND',message:'不可用'},{status:404}));
  render(<ScenarioPanel projectId="proj_dw" warehouse target="knowledge:air__guide" />);
  expect(await screen.findByText('指定版本不可用')).toBeVisible();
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

it('keeps GMV browsable and marks pending overview members as not queried', async()=>{
  const user=userEvent.setup();
  const pending={...metric,ref:'metric:air__profit_rate',name:'利润率',binding_status:'pending_binding',pending_reason:'缺少结算来源',sql_eligible:false,tables:[]};
  const metrics=[metric,pending];
  vi.stubGlobal('fetch',async()=>response([{...row,unavailable:false,overview:metrics,groups:[{name:'经营',metrics}]}]));
  render(<ScenarioPanel projectId="proj_dw" warehouse />);
  await user.click(await screen.findByRole('button',{name:/机票 ADP/}));
  expect(await screen.findByText('本项未取数')).toBeVisible();
  expect(screen.getAllByText(/待绑定，不能取数 · 缺少结算来源/)).toHaveLength(2);
  await user.click(screen.getAllByRole('button',{name:'成交额'})[0]);
  expect(screen.getByText('hive.air_dw.sales')).toBeVisible();
});

it('edits one revision by keyboard, preserves invalid YAML and compares a concurrent change', async () => {
  const user = userEvent.setup();
  const second = { ...metric, ref: 'metric:air__count', name: '订单数' };
  const scenario = {
    ref: row.ref, display_name: row.display_name, description: row.description,
    ai_context: { synonyms: ['票务'] }, metric_groups: [{ name: '规模', metrics: [metric.ref, second.ref] }],
    overview_metrics: [metric.ref, second.ref],
  };
  const doc = {...base,annotations:{semantica:{schema_version:1,scenarios:[scenario]}}};
  let current = '原稿';
  const saved: Record<string, unknown>[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.includes('/zone-c/entities?')) return response([]);
    if (url.includes('/scenario-editor')) return Response.json({code:'OK',data:{
      project_id:'proj_dw', file_path:ontologyPath, scenario_ref:row.ref,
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
      valid:true,base_c_commit:'c1',files_summary:[{file_path:ontologyPath,diff_text:'+ 新场景'}],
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
  await browseScenarios(user);
  await user.click(await screen.findByRole('button',{name:/机票 ADP/}));
  await user.click(await screen.findByRole('button',{name:'编辑场景'}));
  (await screen.findByRole('button',{name:'上移概览第 2 项'})).focus();
  await user.keyboard('{Enter}');
  await user.click(screen.getByRole('button',{name:'保存场景草稿'}));
  expect(await screen.findByText('+ 新场景')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'确认送审'}));
  await screen.findByText(/修订冲突/);
  expect(saved[0]).toMatchObject({scenario_ref:row.ref,base_commit:'c1',expected_revision:0,
    file_path:ontologyPath,structured_doc:{...base,annotations:{semantica:{scenarios:[{...scenario,overview_metrics:[second.ref,metric.ref]}]}}}});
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
    metric, {ref:'concept:air__adp',name:'机票'},
  ];
  const created = {
    project_id:'proj_dw', layer:'scenario', proposal_id:'prop_1', revision:1, operation:'create',
    file_path:ontologyPath, scenario_ref:row.ref, status:'pending_review', commit_message:'ADP',
  };
  let snapshot: Record<string,unknown> | undefined;
  vi.stubGlobal('fetch', async (url:string, init:RequestInit) => {
    if (url.includes('/zone-c/entities?')) return response([]);
    if (url.includes('/zone-c/files?')) return Response.json({code:'OK',data:{
      drafts:snapshot ? [created] : [], folders:[],items:{items:[],total:0}
    }});
    if (url.includes('/scenario-editor')) return Response.json({code:'OK',data:{
      project_id:'proj_dw',base_commit:'c1',a_snapshot_ref:'a1',revision:0,operation:'create',
      choices:options,file_path:'',scenario_ref:'',yaml_content:'',ontologies:{[ontologyPath]:base},
      ...(snapshot && {...created,structured_doc:snapshot}),
    }});
    if (url.endsWith('/validate-batch')) return Response.json({code:'OK',data:{
      valid:true,base_c_commit:'c1',files_summary:[{file_path:ontologyPath,diff_text:'+ 新场景'}],
      impact_summary:{affected_entities:['scenario:air__adp']},
    }});
    if (url.endsWith('/drafts')) {
      snapshot=JSON.parse(String(init.body)).structured_doc;
      return Response.json({code:'OK',data:created});
    }
    return response([]);
  });
  const view=render(panel());
  await browseScenarios(user);
  await user.click(await screen.findByRole('button',{name:'新建场景'}));
  await user.selectOptions(await screen.findByLabelText('所属本体'),created.file_path);
  await user.type(screen.getByLabelText('稳定键'),row.ref);
  await user.type(screen.getByLabelText('场景名称'),'ADP');
  await user.type(screen.getByLabelText('场景说明'),'交易');
  await user.selectOptions(screen.getByRole('combobox',{name:'概念'}),'concept:air__adp');
  await user.click(screen.getByRole('button',{name:'添加分组'}));
  await user.type(screen.getByLabelText('分组名称 1'),'经营');
  await user.selectOptions(screen.getByRole('combobox',{name:'分组 1 指标'}),metric.ref);
  await user.selectOptions(screen.getByRole('combobox',{name:'概览'}),metric.ref);
  await user.click(screen.getByRole('button',{name:'保存场景草稿'}));
  expect(await screen.findByText('+ 新场景')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'确认送审'}));
  expect(await screen.findByText(/待人工审校/)).toBeVisible();
  expect(snapshot).toMatchObject({...base,annotations:{semantica:{schema_version:1,scenarios:[{ref:row.ref,
    concept_refs:['concept:air__adp'],metric_groups:[{name:'经营',metrics:[metric.ref]}],overview_metrics:[metric.ref]}]}}});
  view.unmount();
  render(panel());
  await browseScenarios(user);
  await user.click(await screen.findByRole('button',{name:/继续草稿/}));
  expect(await screen.findByLabelText('场景名称')).toHaveValue('ADP');
  expect(screen.getByLabelText('稳定键')).toBeDisabled();
});

it('assigns a saved metric using the selected ontology and the reviewed revision',async()=>{
  const user=userEvent.setup();
  const refresh=vi.fn();
  const detail={project_id:'proj_dw',proposal_id:'prop_1',current_revision:2,status:'pending_review',
    impact_summary:{unassigned_metric:{ref:'metric:air__profit',display_name:'利润',business_formula:'收入减成本',pending_reason:'未绑定结算来源'}}} as const;
  const submitted:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('/scenario-editor')) return Response.json({code:'OK',data:{project_id:'proj_dw',ontologies:{[ontologyPath]:base}}});
    submitted.push(JSON.parse(String(init.body)));
    return Response.json({code:'OK',data:{...detail,current_revision:3}});
  });
  render(<AssignOntology detail={detail} busy={false} refresh={refresh} onDenied={vi.fn()}/>);
  await user.click(screen.getByRole('button',{name:'选择归属本体'}));
  await user.selectOptions(await screen.findByLabelText('归属本体'),ontologyPath);
  await user.click(screen.getByRole('button',{name:'沿用原标识送审'}));
  expect(submitted).toEqual([{expected_revision:2,ontology_path:ontologyPath,summary_note:'绑定归属本体'}]);
  expect(refresh).toHaveBeenCalledOnce();
});

const adp={ref:'scenario:air__adp',display_name:'机票 ADP',description:'交易分析',metric_groups:[{name:'经营',metrics:[metric.ref]}]};
const dashboard={...adp,ref:'scenario:air__dashboard',display_name:'机票大盘'};
const pending=[{ref:'metric:air__profit',display_name:'利润',business_formula:'收入减成本',pending_reason:'未绑定'}];
const samples:[string,Manifest,typeof adp[]][]=[
  ['缺省本体扩展',base,[]],
  ['忽略独立场景数组',{...base,scenarios:[adp]},[]],
  ['只有待绑定项',{...base,annotations:{semantica:{schema_version:1,pending_metrics:pending}}},[]],
  ['多个场景与待绑定项共存',{...base,annotations:{semantica:{schema_version:1,pending_metrics:pending,scenarios:[adp,dashboard]}}},[adp,dashboard]],
];
it.each(samples)('entries 读取本体内场景 · %s',(_,doc,expected)=>{
  expect(entries(doc)).toEqual(expected);
});
it.each(samples)('withEntries 只替换场景并保留原对象 · %s',(_,doc)=>{
  const before=structuredClone(doc);
  const next=withEntries(doc,[dashboard]);
  expect(next).toEqual({...before,annotations:{semantica:{schema_version:1,...before.annotations?.semantica,scenarios:[dashboard]}}});
  expect(doc).toEqual(before);
});

it.each(['scenario','pending_metric','concept'])('shows delivery guidance for the changed kind %s',kind=>{
  const detail={delivery:{effective:false,eligibility:'unknown' as const,evidence_only:false},committed_sha:null,status:'pending_review',approved_by_username:null,
    commit_status:null,impact_summary:{changed_keys:[{kind}]}};
  render(<ScenarioDelivery detail={detail} refresh={vi.fn()}/>);
  expect(!!screen.queryByText(/场景随所属本体发布，可检索和浏览/)).toBe(kind==='scenario');
  expect(!!screen.queryByText(/待绑定指标发布后仅供检索和解释/)).toBe(kind==='pending_metric');
});

it('keeps invalid YAML on the original ontology and moves the validated entry on switch',async()=>{
  const user=userEvent.setup();
  const other='ontology/travel.ontology.yaml';
  const next={...adp,display_name:'手写的新场景'};
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('/scenario-editor')) return Response.json({code:'OK',data:{project_id:'proj_dw',base_commit:'c1',a_snapshot_ref:'a1',
      operation:'create',choices:[metric],scenario_ref:'',file_path:'',yaml_content:'',ontologies:{[ontologyPath]:base,[other]:withEntries({...base,name:'travel'},[dashboard])}}});
    if(url.endsWith('/validate')) {
      const body=JSON.parse(String(init.body));
      return Response.json({code:'OK',data:body.yaml_content==='bad' ? {valid:false,issues:[{path:'annotations',message:'格式错误'}]} :
        {valid:true,structured_doc:body.yaml_content ? withEntries(base,[next]) : body.structured_doc,normalized_yaml:'源文件'}});
    }
    return response([]);
  });
  render(panel());
  await browseScenarios(user);
  await user.click(await screen.findByRole('button',{name:'新建场景'}));
  const select=await screen.findByLabelText('所属本体');
  await user.selectOptions(select,ontologyPath);
  await user.click(screen.getByRole('button',{name:'YAML'}));
  const source=await screen.findByLabelText('场景 YAML');
  await user.clear(source);
  await user.type(source,'bad');
  await user.selectOptions(select,other);
  expect(await screen.findByText(/格式错误/)).toBeVisible();
  expect(select).toHaveValue(ontologyPath);
  expect(source).toHaveValue('bad');
  await user.clear(source);
  await user.click(source);
  await user.paste(JSON.stringify(withEntries(base,[next])));
  await user.selectOptions(select,other);
  expect(await screen.findByLabelText('场景名称')).toHaveValue(next.display_name);
  expect(select).toHaveValue(other);
});

it('requires a real ontology before creating a scenario', async () => {
  const user=userEvent.setup();
  vi.stubGlobal('fetch',async (url:string) => {
    if (url.includes('/scenario-editor')) return Response.json({code:'OK',data:{
      project_id:'proj_dw',base_commit:'c1',a_snapshot_ref:'a1',revision:0,operation:'create',
      choices:[],file_path:'',scenario_ref:'',yaml_content:'',ontologies:{},
    }});
    return response([]);
  });
  render(panel());
  await browseScenarios(user);
  await user.click(await screen.findByRole('button',{name:'新建场景'}));
  expect(await screen.findByText(/请先选择真实本体/)).toBeVisible();
  expect(screen.queryByRole('button',{name:'保存场景草稿'})).toBeNull();
});
