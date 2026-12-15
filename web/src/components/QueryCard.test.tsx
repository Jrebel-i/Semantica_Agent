import {render,screen,within,waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach,expect,it,vi} from 'vitest';
import {App} from '../App';
import {AUTH_TOKEN_STORAGE_KEY} from '../lib/apiClient';

const root='/api/v1/chat/sessions';
const msg=root+'/s1/messages/m1/';
const project={project_id:'proj_dw',name:'数仓甲',type:'warehouse',default_dialect:'Presto',status:'active'};
const item={session_id:'s1',title:'核查销售',project_id:'proj_dw',model_id:'a',agent_runner:'pi',dialect:'Presto',lifecycle:'active'};
const sql="SELECT id FROM dw.sales.orders WHERE dt = '2025-01-01' AND os = 'Android'";
const pass={passed:true};
const summary={version:'v1',sha256:'a'.repeat(64),release_id:'rel1',dialect:'Presto',
  mapping_commit:'c123',batch:'b456',expires_at:Math.floor(Date.now()/1000)+800,
  selected_refs:['metric:销售'],refs:['dataset:订单'],preview_limit:20,row_limit:null,
  filters:["os = 'Android'"],time_filters:["dt = '2025-01-01'"],tables:['dw.sales.orders'],partitions:['dt'],result_target:'个人结果文件'};
const plan={valid:true,normalized_sql:sql,dialect:'Presto',checks:{syntax:pass,catalog_schema:pass,partition_filter:pass},
  errors:[],plan_summary:summary};
const exec={version:'v1',query_exec_id:'exec_a',created_at:'2026-01-01T00:00:00Z',sql,dialect:'Presto',elapsed_ms:250,
  row_count:3,status:'completed',error_code:null};

function response(data:unknown,status=200,code='OK'){
  return new Response(JSON.stringify({code,data,message:'server',request_id:'test'}),{status});
}
function frame(seq:number,event:string,fields:object={}){
  return {event,data:{session_id:'s1',run_id:'run1',message_id:'m1',seq,...fields}};
}
async function open(query:(path:string,body:unknown)=>Response|Promise<Response>,bound=true,run={}){
  window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY,'test.jwt.token');
  window.history.pushState({},'','/p/proj_dw');
  const permissions=['ask:chat','personal:workspace'];
  const events=[frame(1,'session.ready',{release_id:'rel1'}),frame(2,'sql.validated',{sql,dialect:'Presto',ready_to_execute:true,
    checks:{syntax_readonly:pass,catalog_schema:pass,partition_filter:pass},plan_summary:summary}),frame(3,'run.completed')];
  vi.stubGlobal('fetch',vi.fn(async(path:string,init?:RequestInit)=>{
    if(path.startsWith(msg)) return query(path.slice(msg.length),init?.body?JSON.parse(String(init.body)):null);
    if(path.endsWith('/auth/session')) return response({session_id:'login',user:{user_id:'u',display_name:'成员',status:'active',permissions},
      authorized_projects:[{...project,effective_permissions:permissions}],credential_status:{litellm_sk_bound:true,dtb_dev_key_bound:bound}});
    if(path.endsWith('/projects')) return response({items:[project],total:1});
    if(path.endsWith('/me/agent-model-bindings')) return response({bound:true,runners:[]});
    if(path.split('?')[0]===root) return response({items:[item],total:1,total_pages:1});
    if(path.split('?')[0]===root+'/s1') return response({...item,runs:[
      {content:'查安卓销量',status:'completed',message_id:'m1',run_id:'run1',events,...run}]});
    return response({ready:true,items:[]});
  }));
  const user=userEvent.setup();
  render(<App/>);
  await user.click(await screen.findByRole('button',{name:'核查销售'}));
  await screen.findByText('查安卓销量');
  return user;
}
afterEach(()=>{
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});
const inspect=()=>screen.findByRole('button',{name:'核对取数计划'});
it('confirms the displayed scope once, polls by GET and preserves the executed SQL',async()=>{
  const writes:unknown[]=[];
  const user=await open((path,body)=>{
    if(path==='queries?project_id=proj_dw') return response({plan,executions:writes.length?[exec]:[]});
    writes.push([path,body]);
    return response({...exec,status:'queued',row_count:null});
  });
  const review=await inspect();
  await user.click(review);
  for(const text of [sql,'metric:销售','dataset:订单','个人结果文件','c123','b456','Presto','dt =','os =','20','v1']){
    expect(screen.getByRole('dialog')).toHaveTextContent(text);
  }
  await user.keyboard('{Escape}');
  expect(review).toHaveFocus();
  expect(writes).toEqual([]);
  await user.click(review);
  await user.dblClick(within(screen.getByRole('dialog')).getByText('确认取数'));
  expect(await screen.findByText(/已完成.*3 行/,{},{timeout:3500})).toBeVisible();
  expect(writes).toEqual([['execute-query?project_id=proj_dw',{version:'v1',sha256:summary.sha256}]]);
  expect(await inspect()).toBeDisabled();
});
it('invalidates on edit, retains rejected filters, then binds the new release and SQL',async()=>{
  const writes:unknown[]=[];
  const edited=sql+' LIMIT 8';
  const user=await open((path,body)=>{
    if(path.startsWith('queries?')) return response({plan,executions:[{...exec,version:'v0'}]});
    writes.push([path,body]);
    if(writes.length===1) return response({errors:['请保留原问题的业务筛选条件'],
      checks:{catalog_schema:{passed:false}}},422,'SQL_VALIDATION_FAILED');
    return response({...plan,normalized_sql:edited,plan_summary:{...summary,version:'v2',release_id:'rel2',refs:['dataset:新订单'],row_limit:8}});
  });
  await user.click(await screen.findByText('编辑 SQL'));
  const editor=screen.getByLabelText('待校验 SQL');
  expect(editor).toHaveValue(sql);
  await user.clear(editor);
  await user.type(editor,'SELECT id FROM dw.sales.orders');
  expect(await inspect()).toBeDisabled();
  await user.click(screen.getByText('重新校验'));
  expect(await screen.findByText(/请保留原问题的业务筛选条件/)).toBeVisible();
  expect(editor).toHaveValue('SELECT id FROM dw.sales.orders');
  expect(await inspect()).toBeDisabled();
  await user.clear(editor);
  await user.type(editor,edited);
  await user.click(screen.getByText('重新校验'));
  expect(await screen.findByText(/引用已变化/)).toBeVisible();
  await user.click(await inspect());
  const dialog=screen.getByRole('dialog');
  for(const value of [edited,'rel2','dataset:新订单','8 行']) expect(dialog).toHaveTextContent(value);
  await user.keyboard('{Escape}');
  await user.click(screen.getByText(/已完成.*3 行/));
  expect(within(screen.getByText(/已完成.*3 行/).parentElement!).getByText(sql)).toBeVisible();
  expect(writes).toEqual(['SELECT id FROM dw.sales.orders',edited].map(sql=>['revalidate-sql?project_id=proj_dw',{sql,dialect:'Presto'}]));
});
it.each([
  ['QUERY_PLAN_STALE',409,/计划已失效.*若已切换发布.*重新提问/],
  ['QUERY_RELEASE_CHANGED',409,/发布已切换.*当前发布.*重新提问/],
  ['QUERY_SUBMIT_UNKNOWN',409,/提交结果未知/],
  ['QUERY_IN_PROGRESS',409,/已有查询/],['MISSING',412,/请绑定/],['UNAVAILABLE',503,/提交结果未知/],
] as const)('blocks a second execution after %s',async(code,status,message)=>{
  const user=await open(path=>path.startsWith('queries?')?response({plan,executions:[]}):response(null,status,code));
  await user.click(await inspect());
  await user.click(screen.getByText('确认取数'));
  expect(await screen.findByText(message)).toBeVisible();
  expect(await inspect()).toBeDisabled();
});
it.each([
  [null,true,/请重新校验/],
  [{...plan,plan_summary:{...summary,expires_at:111}},true,/计划已过期/],
  [plan,false,/请绑定/],
  [{...plan,checks:{}},true,/请重新校验/],
  [{...plan,plan_summary:{...summary,sha256:'bad'}},true,/请重新校验/],
] as const)('only offers editing without an executable plan %#',async(value,bound,msg)=>{
  const user=await open(()=>response({plan:value,executions:[]}),bound);
  expect(await screen.findByText(msg)).toBeVisible();
  expect(await inspect()).toBeDisabled();
  await user.click(screen.getByText('编辑 SQL'));
  expect(screen.getByLabelText('待校验 SQL')).toHaveValue(sql);
});
it('restores an unknown older execution without resubmitting',async()=>{
  const calls=vi.fn(()=>response({plan,executions:[{...exec,status:'unknown',version:'old'}]}));
  await open(calls);
  expect(await screen.findByText(/提交结果未知/)).toBeVisible();
  expect(await inspect()).toBeDisabled();
  expect(calls).toHaveBeenCalledTimes(1);
});
it('never requests private query data for evaluation runs',async()=>{
  const query=vi.fn(()=>response(null));
  await open(query,true,{is_evaluation:true});
  expect(query).not.toHaveBeenCalled();
  expect(screen.queryByText('核对取数计划')).toBeNull();
});
it('removes private query history upon loss of permission',async()=>{
  const user=await open(path=>path.startsWith('queries?')?response({plan,executions:[]}):response(null,403,'FORBIDDEN'));
  await user.click(await inspect());
  await user.click(screen.getByText('确认取数'));
  await waitFor(()=>expect(screen.queryByText('查安卓销量')).toBeNull());
});
it('reconciles lost acknowledgement by GET only and restores the same version',async()=>{
  let posts=0;
  const user=await open(path=>{
    if(path.startsWith('queries?')) return response({plan,executions:posts>0?[exec]:[]});
    posts++;
    throw new Error('disconnected');
  });
  await user.click(await inspect());
  await user.click(screen.getByText('确认取数'));
  expect(await screen.findByText(/提交结果未知/)).toBeVisible();
  await user.click(screen.getByText('刷新状态'));
  expect(await screen.findByText(/已完成.*3 行/)).toBeVisible();
  expect(await inspect()).toBeDisabled();
  expect(posts).toBe(1);
});
it('refuses expired consent even if the review dialog remained open',async()=>{
  const calls=vi.fn(()=>response({plan,executions:[]}));
  const user=await open(calls);
  await user.click(await inspect());
  const clock=vi.spyOn(Date,'now').mockReturnValue(summary.expires_at*1000);
  try{
    await user.click(screen.getByText('确认取数'));
    expect(within(screen.getByRole('dialog')).getByText('确认取数')).toBeDisabled();
    expect(calls).toHaveBeenCalledTimes(1);
  }finally{clock.mockRestore();}
});
it('retains a revised statement for another edit after a stale confirmation',async()=>{
  const revised=sql+' LIMIT 7';
  const user=await open(path=>path.startsWith('queries?')?
    response({plan:{...plan,normalized_sql:revised},executions:[]}):response(null,409,'QUERY_PLAN_STALE'));
  await user.click(await inspect());
  await user.click(screen.getByText('确认取数'));
  await screen.findByText(/计划已失效/);
  await user.click(screen.getByText('编辑 SQL'));
  expect(screen.getByLabelText('待校验 SQL')).toHaveValue(revised);
});

it.each([
  ['QUERY_PLAN_STALE',/计划已失效.*若已切换发布.*重新提问/],
  ['QUERY_RELEASE_CHANGED',/发布已切换.*当前发布.*重新提问/],
] as const)('guides recovery from %s during revalidation without losing edits',async(code,message)=>{
  const user=await open(path=>path.startsWith('queries?')?response({plan,executions:[]}):response(null,409,code));
  await user.click(await screen.findByText('编辑 SQL'));
  const editor=screen.getByLabelText('待校验 SQL');
  await user.type(editor,' LIMIT 7');
  await user.click(screen.getByText('重新校验'));
  expect(await screen.findByText(message)).toBeVisible();
  expect(editor).toHaveValue(sql+' LIMIT 7');
  expect(await inspect()).toBeDisabled();
  expect(screen.queryByText('刷新状态')).toBeNull();
});
