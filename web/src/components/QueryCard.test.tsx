import {act,render,screen,within,waitFor} from '@testing-library/react';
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
async function open(query:(path:string,body:unknown)=>Response|Promise<Response>,bound=true,run={},archived?:'project'|'session'){
  const workspace=archived==='project'?{...project,status:'archived'}:project;
  const chat=archived==='session'?{...item,lifecycle:'archived'}:item;
  window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY,'test.jwt.token');
  window.history.pushState({},'','/p/proj_dw');
  const permissions=['ask:chat','personal:workspace'];
  const events=[frame(1,'session.ready',{release_id:'rel1'}),frame(2,'sql.validated',{sql,dialect:'Presto',ready_to_execute:true,
    checks:{syntax_readonly:pass,catalog_schema:pass,partition_filter:pass},plan_summary:summary}),frame(3,'run.completed')];
  vi.stubGlobal('fetch',vi.fn(async(path:string,init?:RequestInit)=>{
    if(path.startsWith('/api/v1/chat/queries/')) return query(path,init);
    if(path.startsWith(msg)) return query(path.slice(msg.length),init?.body?JSON.parse(String(init.body)):null);
    if(path.endsWith('/auth/session')) return response({session_id:'login',user:{user_id:'u',display_name:'成员',status:'active',permissions},
      authorized_projects:[{...workspace,effective_permissions:permissions}],credential_status:{litellm_sk_bound:true,dtb_dev_key_bound:bound}});
    if(path.endsWith('/projects')) return response({items:[workspace],total:1});
    if(path.endsWith('/me/agent-model-bindings')) return response({bound:true,runners:[]});
    if(path.split('?')[0]===root) return response({items:[chat],total:1,total_pages:1});
    if(path.split('?')[0]===root+'/s1') return response({...chat,runs:[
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
  vi.restoreAllMocks();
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

const result={columns:['城市','净额'],expires_at:'2099-02-01T00:00:00Z',
  preview:[{'城市':'上海','净额':'9007199254740993.1200'},{'城市':'北京','净额':'-13.0000'},{'城市':'广州','净额':null}]};
it('keeps the preview and chart tied to a specific execution and preserves exact decimals',async()=>{
  const user=await open(()=>response({plan,executions:[
    {...exec,row_count:123,result},
    {...exec,query_exec_id:'exec_b',version:'v0',result:{...result,columns:['区域'],preview:[]},row_count:0},
  ]}));
  const current=within(await screen.findByRole('region',{name:'查询结果 exec_a'}));
  expect(current.getByText(/完整结果 123 行.*预览 3 行/)).toBeVisible();
  expect(current.getByRole('cell',{name:'9007199254740993.1200'})).toBeVisible();
  expect(current.getByRole('cell',{name:'NULL'})).toBeVisible();
  await user.click(current.getByRole('button',{name:'预览图'}));
  expect(current.getByText(/不代表全量统计/)).toBeVisible();
  expect(current.getByText('-13.0000')).toBeVisible();
  expect(current.getByText('9007199254740993.1200')).toBeVisible();
  await user.click(screen.getByText(/取数 v0/));
  const old=within(screen.getByRole('region',{name:'查询结果 exec_b'}));
  expect(old.getByRole('columnheader',{name:'区域'})).toBeVisible();
  expect(old.getByText(/没有匹配行/)).toBeVisible();
  expect(old.queryByText('上海')).toBeNull();
  expect(old.getByText('预览图')).toBeDisabled();
  expect(old.getByText('下载 JSON')).toBeEnabled();
  expect(current.getByText('预览图')).toHaveAttribute('aria-pressed','true');
});

const exportPath='/api/v1/chat/queries/';
const types={json:'application/json',csv:'text/csv',xlsx:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'};
const url=(id:string,format:string)=>exportPath+id+'/export?format='+format+'&project_id=proj_dw';
function file(id:string,format:keyof typeof types,patch:Record<string,string>={}){
  return new Response('abc',{headers:{
    'Content-Type':types[format],'Content-Disposition':'attachment; filename="query-'+id+'.'+format+'"',
    'X-Query-Exec-Id':id,'Content-Length':'3','X-Content-SHA256':'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
    ...patch,
  }});
}
async function downloads(){
  vi.stubGlobal('crypto',(await import('node:crypto')).webcrypto);
  const saved:string[]=[];
  vi.stubGlobal('URL',class extends URL {
    static createObjectURL=()=> 'blob:verified';
    static revokeObjectURL=vi.fn();
  });
  vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(function(this:HTMLAnchorElement){saved.push(this.download);});
  return saved;
}

it('downloads the old execution in all formats with fresh authorization for each file',async()=>{
  const saved=await downloads();
  const calls:string[]=[];
  const user=await open((path,init)=>{
    if(!path.startsWith(exportPath))return response({plan,executions:[
      {...exec,result},{...exec,version:'v0',query_exec_id:'exec_b',result}]});
    const options=init as RequestInit;
    const format=new URL(path,window.location.origin).searchParams.get('format') as keyof typeof types;
    calls.push([options.method,path,new Headers(options.headers).get('Authorization'),options.cache].join(' '));
    return file('exec_b',format);
  });
  await user.click(await screen.findByText(/取数 v0/));
  const old=within(screen.getByRole('region',{name:'查询结果 exec_b'}));
  await user.click(old.getByText('预览图'));
  for(const format of ['xlsx','csv','json']){
    await user.click(old.getByText('下载 '+format.toUpperCase()));
    await waitFor(()=>expect(saved).toContain('query-exec_b.'+format));
  }
  expect(calls).toEqual(['xlsx','csv','json'].map(fmt=>'GET '+url('exec_b',fmt)+' Bearer test.jwt.token no-store'));
  expect(URL.revokeObjectURL).toHaveBeenCalledTimes(3);
});
it.each([
  ['X-Query-Exec-Id','wrong'],['X-Content-SHA256','a'.repeat(64)],['Content-Length','6'],
  ['Content-Type','application/json'],['Content-Disposition','attachment; filename="query-exec_b.csv"'],
])('refuses an export with mismatched %s',async(header,value)=>{
  const saved=await downloads();
  const user=await open(path=>path.startsWith(exportPath)?file('exec_a','csv',{[header]:value}):response({plan,executions:[{...exec,result}]}));
  await user.click(await screen.findByText('下载 CSV'));
  expect(await screen.findByText(/文件核验失败/)).toBeVisible();
  expect(saved).toEqual([]);
});

it.each([
  [410,'QUERY_RESULT_EXPIRED',/结果已过期/],[409,'QUERY_RESULT_INVALID',/结果完整性校验失败/],
  [422,'QUERY_EXPORT_LIMIT',/超过该格式容量/],[503,'QUERY_AUDIT_FAILED',/未保存文件/],
] as const)('handles %s without saving unauthorized or incomplete results',async(status,code,reason)=>{
  const saved=await downloads();
  const user=await open(path=>path.startsWith(exportPath)?response(null,status,code):response({plan,executions:[{...exec,result}]}));
  await user.click(await screen.findByText('下载 XLSX'));
  expect(await screen.findByText(reason)).toBeVisible();
  if(status===422 || status===503)expect(screen.getByText('下载 CSV')).toBeEnabled();
  else{
    expect(screen.queryByText('上海')).toBeNull();
    expect(screen.queryByText('下载 CSV')).toBeNull();
  }
  expect(saved).toEqual([]);
});
it.each([403,404])('clears private history when export loses ownership or permission (%s)',async status=>{
  const saved=await downloads();
  const user=await open(path=>path.startsWith(exportPath)?response(null,status,'DENIED'):response({plan,executions:[{...exec,result}]}));
  await user.click(await screen.findByText('下载 CSV'));
  await waitFor(()=>expect(screen.queryByText('查安卓销量')).toBeNull());
  expect(saved).toEqual([]);
});
it('blocks a late attachment after the previous chat unmounts',async()=>{
  const saved=await downloads();
  let resolve!:(f:Response)=>void;
  const delayed=new Promise<Response>(done=>{resolve=done;});
  const user=await open(path=>path.startsWith(exportPath)?delayed:response({plan,executions:[{...exec,result}]}));
  await user.click(await screen.findByText('下载 CSV'));
  expect(screen.getByText('下载 JSON')).toBeDisabled();
  await user.click(screen.getByText('新建问数'));
  await waitFor(()=>expect(screen.queryByText('上海')).toBeNull());
  await act(async()=>resolve(file('exec_a','csv')));
  expect(saved).toEqual([]);
});
it('hides expired, malformed and failed results and never enables export',async()=>{
  const user=await open(()=>response({plan,executions:[
    {...exec,result:{...result,expires_at:'2000-01-01T00:00:00Z'}},
    {...exec,version:'v0',query_exec_id:'old',status:'failed',result,error_code:'TRUNCATED'},
    {...exec,version:'v3',query_exec_id:'bad',result:{...result,columns:['不存在']}},
  ]}));
  expect(await screen.findByText(/结果已过期/)).toBeVisible();
  await user.click(screen.getByText(/取数 v0/));
  await user.click(screen.getByText(/取数 v3/));
  expect(screen.getByText(/取数失败/)).toBeVisible();
  expect(screen.getByText(/结果完整性校验失败/)).toBeVisible();
  expect(screen.queryByText('下载 JSON')).toBeNull();
  expect(screen.queryByText('上海')).toBeNull();
});
it('keeps invalidated results unavailable after closing and reopening the execution',async()=>{
  await downloads();
  const user=await open(path=>path.startsWith(exportPath)?response(null,409,'QUERY_RESULT_INVALID'):response({plan,executions:[{...exec,result}]}));
  await user.click(await screen.findByText('下载 JSON'));
  const heading=await screen.findByText(/取数 v1 · 文件校验失败/);
  await user.click(heading);
  await user.click(heading);
  expect(screen.queryByText('下载 CSV')).toBeNull();
  expect(screen.queryByText('上海')).toBeNull();
});
it('stops an export when the execution closes',async()=>{
  const saved=await downloads();
  let resolve!:(f:Response)=>void;
  const delayed=new Promise<Response>(done=>{resolve=done;});
  let signal:AbortSignal|undefined;
  const user=await open((path,init)=>{
    if(!path.startsWith(exportPath))return response({plan,executions:[{...exec,result}]});
    signal=(init as RequestInit).signal ?? undefined;
    return delayed;
  });
  await user.click(await screen.findByText('下载 CSV'));
  await user.click(screen.getByText(/取数 v1 · 已完成/));
  expect(signal?.aborted).toBe(true);
  await act(async()=>resolve(file('exec_a','csv')));
  expect(saved).toEqual([]);
});
it.each(['project','session'] as const)('limits historical export when the %s is archived',async scope=>{
  await open(()=>response({plan,executions:[{...exec,result}]}),true,{},scope);
  expect(await screen.findByText('上海')).toBeVisible();
  expect(await inspect()).toBeDisabled();
  if(scope==='project'){
    expect(screen.getByText(/项目已归档，无法下载/)).toBeVisible();
    expect(screen.queryByText('下载 CSV')).toBeNull();
  }else expect(screen.getByText('下载 CSV')).toBeEnabled();
});
