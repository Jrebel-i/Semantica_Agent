import { ensureAskSettings, askText } from '../test/askSettings';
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
const summary={version:'v1',sha256:'8d58d6e7fbfb44967af46929e84debf3f44134182ddf45f7e966a813ecf6c361',release_id:'rel1',dialect:'Presto',
  mapping_commit:'c123',batch:'b456',expires_at:Math.floor(Date.now()/1000)+800,
  request_type:'business_metric',target_names:['销售额'],target_refs:['metric:销售'],dependency_digest:'b'.repeat(64),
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
    if(path.startsWith('/api/v1/chat/plans') || path.startsWith(purposePath)) return query(path,init?.body?JSON.parse(String(init.body)):null);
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
it('starts a separate physical question without overwriting an existing draft',async()=>{
  const user=await open(()=>response({plan,executions:[]}));
  await user.click(await askText(user, /另起独立物理核查/));
  await user.click(screen.getByRole('button',{name:'填写物理表列'}));
  expect(screen.getByRole('textbox',{name:'问数草稿'})).toHaveValue('独立物理核查 ');
  await user.click(await askText(user, /另起独立物理核查/));
  expect(screen.getByRole('button',{name:'填写物理表列'})).toBeDisabled();
  expect(screen.getByText('销售额')).toBeVisible();
});
it('labels an independent physical check on the card, confirmation and result',async()=>{
  const physical={...summary,request_type:'physical_check',target_names:[],target_refs:[],selected_refs:[]};
  const notice='仅核对物理数据，未核验业务口径';
  const user=await open(()=>response({plan:{...plan,plan_summary:physical},executions:[{...exec,version:'prior',request_type:'physical_check'}]}));
  await user.click(await inspect());
  const dialog=within(screen.getByRole('dialog'));
  expect(dialog.getByText(notice)).toBeVisible();
  expect(dialog.getByText(/个人结果文件/)).toBeVisible();
  expect(screen.getByText(/取数 prior/)).toHaveTextContent(notice);
  expect(screen.getByRole('dialog')).not.toHaveTextContent('销售额');
});
it.each(['必要例外未落实','上游依赖已禁用','利润率待绑定'])('shows why the turn stopped · %s',async reason=>{
  await open(()=>response({}),true,{events:[frame(1,'gap.reported',{gap_id:'gap',reason}),frame(2,'run.completed')]});
  expect(await screen.findByText(reason)).toBeVisible();
  expect(screen.queryByRole('button',{name:'核对取数计划'})).toBeNull();
});
it('reports a live business refusal without suggesting execution may have started',async()=>{
  const user=await open(path=>path.startsWith('queries?') ? response({plan,executions:[]}) :
    new Response(JSON.stringify({code:'QUERY_TARGET_INVALID',message:'必要例外未落实',request_id:'test',data:null}),{status:409}));
  await user.click(await inspect());
  await user.click(screen.getByRole('button',{name:'确认取数'}));
  expect(await screen.findByText('必要例外未落实')).toBeVisible();
  expect(await inspect()).toBeDisabled();
});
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
  expect(screen.getByText(/SQL 已修改，旧确认已失效/)).toBeVisible();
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
it('thins dense zero-value trend labels while keeping every full point title',async()=>{
  const preview=Array.from({length:20},(_,i)=>({'城市':`完整的行标签 ${i}`,'净额':'0.00'}));
  const user=await open(()=>response({plan,executions:[{...exec,row_count:20,result:{...result,preview}}]}));
  const current=within(await screen.findByRole('region',{name:'查询结果 exec_a'}));
  await user.click(current.getByRole('button',{name:'预览图'}));
  const chart=current.getByRole('img',{name:'净额 预览趋势图'});
  expect(chart.querySelectorAll('circle')).toHaveLength(20);
  expect(chart.querySelectorAll('g text')).toHaveLength(12);
  expect(chart.querySelectorAll('g title')[19]).toHaveTextContent('完整的行标签 19: 0.00');
  expect(chart.querySelector('polyline')?.getAttribute('points')).not.toMatch(/NaN|Infinity/);
});

it('uses bars for a numeric preview with NULL between positive values',async()=>{
  const preview=[{'城市':'上海','净额':'12'},{'城市':'广州','净额':null},{'城市':'北京','净额':'13'}];
  const user=await open(()=>response({plan,executions:[{...exec,row_count:3,result:{...result,preview}}]}));
  const current=within(await screen.findByRole('region',{name:'查询结果 exec_a'}));
  await user.click(current.getByRole('button',{name:'预览图'}));
  expect(current.queryByRole('img',{name:/预览趋势图/})).toBeNull();
  const rows=current.getAllByRole('listitem');
  expect(rows).toHaveLength(3);
  expect(rows[1]).toHaveTextContent('广州NULL');
  expect(rows[1].querySelector('[aria-hidden] span:last-child')).toHaveStyle({width:'0%'});
});

it('keeps the preview and chart tied to a specific execution and preserves exact decimals',async()=>{
  const user=await open(()=>response({plan,executions:[
    {...exec,row_count:123,result},
    {...exec,query_exec_id:'exec_b',version:'v0',result:{...result,columns:['区域'],preview:[]},row_count:0},
  ]}));
  const current=within(await screen.findByRole('region',{name:'查询结果 exec_a'}));
  expect(current.getByText(/完整结果 123 行.*预览 3 行/)).toBeVisible();
  expect(current.getByText(/仅展示部分结果/)).toBeVisible();
  expect(current.getByText(/数值按原单位展示/)).toBeVisible();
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

it('shows the executed SQL independently of the current plan and restores the preview',async()=>{
  const executed=sql+' LIMIT 3';
  const user=await open(()=>response({plan,executions:[{...exec,version:'v0',sql:executed,result}]}));
  const current=within(await screen.findByRole('region',{name:'查询结果 exec_a'}));
  expect(current.getByRole('region',{name:'滚动查看预览'})).toHaveAttribute('tabindex','0');
  await user.click(current.getByRole('button',{name:'SQL'}));
  expect(current.getByText(executed)).toBeVisible();
  expect(current.queryByRole('table')).toBeNull();
  await user.click(current.getByRole('button',{name:'数据表'}));
  expect(current.getByRole('cell',{name:'上海'})).toBeVisible();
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

const purposePath='/api/v1/chat/physical-requests';
const cliPath='/api/v1/chat/plans';
const cliPlan={plan_id:'v1',sa_id:'sa_a',sa_name:'分析助手',project_id:'proj_dw',created_at:'2026-01-01T12:00:00Z',sql,
  plan_summary:summary,confirmed:false};
const otherPlan={...cliPlan,plan_id:'v2',sa_id:'sa_b',plan_summary:{...summary,version:'v2',dialect:'Doris'}};
async function cli(request:(path:string,body:unknown)=>Response|Promise<Response>,bound=true){
  const user=await open((path,body)=>path.startsWith(cliPath)?request(path,body):
    path.startsWith(purposePath)?response({items:[]}):response({plan,executions:[]}),bound);
  await ensureAskSettings(user);
  await user.click(within(screen.getByRole('dialog', {name:'问数设置'})).getByRole('button',{name:'确认 CLI 取数'}));
  return {user,dialog:within(await screen.findByRole('dialog',{name:'CLI 物理核查声明与执行计划确认'}))};
}
it('authorizes only the inspected CLI plan for one SA and dialect in this project',async()=>{
  const calls:unknown[]=[];
  const {user,dialog}=await cli((path,body)=>{
    calls.push([path,body]);
    return response(body?{...otherPlan,confirmed:true}:{items:[cliPlan,otherPlan]});
  });
  await user.click(await dialog.findByText(/sa_b/));
  expect(dialog.getByText(/proj_dw/)).toBeVisible();
  expect(dialog.getByText(sql)).toBeVisible();
  expect(dialog.getByText(/Doris · SQL/)).toBeVisible();
  expect(dialog.getByText('metric:销售')).toBeVisible();
  expect(dialog.getByText("dt = '2025-01-01'")).toBeVisible();
  await user.click(dialog.getByRole('button',{name:'仅授权此计划一次'}));
  expect(await dialog.findByText(/已授权，请返回原 CLI 会话/)).toBeVisible();
  expect(dialog.queryByText('仅授权此计划一次')).toBeNull();
  expect(calls).toEqual([[cliPath+'?project_id=proj_dw',null],
    [cliPath+'/v2/confirm?project_id=proj_dw',{version:'v2',sha256:summary.sha256}]]);
});

it.each([
  {...cliPlan,project_id:'other'},
  {...cliPlan,plan_id:'other'},
  {...cliPlan,plan_summary:{...summary,sha256:''}},
  {...cliPlan,sql:''},
  {...cliPlan,confirmed:null},
])('does not disclose or authorize a mismatched CLI plan %#',async bad=>{
  const {dialog}=await cli(()=>response({items:[bad]}));
  expect(await dialog.findByRole('alert')).toHaveTextContent('计划信息异常');
  expect(dialog.queryByText(/sa_a/)).toBeNull();
});

it.each([
  [409,'计划已失效'],
  [403,'无权访问'],
  [412,'个人只读'],
  [503,'暂时无法确认'],
])('withdraws CLI authorization controls on %i and reconciles before retry',async(status,hint)=>{
  let attempted=false;
  const {user,dialog}=await cli((_,body)=>{
    if(!body) return response({items:attempted?[]:[cliPlan]});
    attempted=true;
    return response(null,status,'REJECTED');
  });
  await user.click(await dialog.findByText(/sa_a/));
  await user.click(dialog.getByText('仅授权此计划一次'));
  expect(await dialog.findByRole('alert')).toHaveTextContent(String(hint));
  expect(dialog.queryByText(sql)).toBeNull();
  await user.click(dialog.getByText('重新加载'));
  expect(await dialog.findByText('暂无 CLI 取数计划。')).toBeVisible();
});

it.each([
  [false,cliPlan,'请绑定个人只读'],
  [true,{...cliPlan,plan_summary:{...summary,expires_at:1}},'已过期'],
  [true,{...cliPlan,confirmed:true},'已授权，请返回'],
] as const)('keeps CLI plan readable but blocks confirmation %#',async(bound,item,hint)=>{
  const {user,dialog}=await cli(()=>response({items:[item]}),bound);
  await user.click(await dialog.findByText(/sa_a/));
  expect(dialog.getByText(sql)).toBeVisible();
  expect(dialog.getByRole('status')).toHaveTextContent(hint);
  expect(dialog.queryByText('仅授权此计划一次')).toBeNull();
});

it.each([{sa_id:'sa_b'},{sql:'SELECT 1'},{plan_summary:{...summary,selected_refs:['metric:其他']}},
  {plan_summary:{...summary,dialect:'Doris'}}])('never accepts a CLI receipt with changed scope %#',async changed=>{
  const {user,dialog}=await cli((_,body)=>response(body?{...cliPlan,...changed,confirmed:true}:{items:[cliPlan]}));
  await user.click(await dialog.findByText(/sa_a/));
  await user.click(dialog.getByText('仅授权此计划一次'));
  expect(await dialog.findByRole('alert')).toHaveTextContent('计划信息异常');
  expect(dialog.queryByText(/已授权/)).toBeNull();
});

it('dismisses late CLI confirmations after closing and reopening the list',async()=>{
  let finish!:(value:Response)=>void;
  const pending=new Promise<Response>(resolve=>{finish=resolve;});
  let reads=0;
  const {user,dialog}=await cli((_,body)=>body?pending:response({items:reads++?[otherPlan]:[cliPlan]}));
  await user.click(await dialog.findByText(/sa_a/));
  await user.click(dialog.getByText('仅授权此计划一次'));
  expect(dialog.getByText('仅授权此计划一次')).toBeDisabled();
  await user.keyboard('{Escape}');
  await ensureAskSettings(user);
  await user.click(within(screen.getByRole('dialog', {name:'问数设置'})).getByRole('button',{name:'确认 CLI 取数'}));
  await screen.findByText(/sa_b/);
  await act(async()=>finish(response({...cliPlan,confirmed:true})));
  expect(screen.getByText(/sa_b/)).toBeVisible();
  expect(screen.queryByText(/已授权/)).toBeNull();
});

const purpose={request_id:'e'.repeat(64),sa_id:cliPlan.sa_id,sa_name:cliPlan.sa_name,project_id:project.project_id,
  release_id:summary.release_id,sql,sql_sha256:summary.sha256,dialect:'Presto',expires_at:summary.expires_at,
  scope:[{table:'dw.sales.orders',columns:['dt','id','os']}]};
const physical={...cliPlan,physical_request_id:purpose.request_id,plan_summary:{...summary,request_type:'physical_check',target_refs:[],target_names:[],
  selected_refs:[],physical_scope:purpose.scope}};
const declare='独立物理核查（未核验业务口径）';
const execute='确认执行此计划一次';

it('restores a standalone CLI request and a separately confirmable plan after interruptions',async()=>{
  const writes:unknown[]=[];
  const user=await open((path,body)=>{
    if(path.startsWith(purposePath)){
      if(!body) return response({items:writes.length?[]:[purpose]});
      writes.push([path,body]);
      return response(physical);
    }
    if(path.startsWith(cliPath)){
      if(!body) return response({items:writes.length?[physical]:[]});
      writes.push([path,body]);
      return response({...physical,confirmed:true});
    }
    return response({plan,executions:[]});
  });
  const show=async()=>{
    await ensureAskSettings(user);
    await ensureAskSettings(user);
  await user.click(within(screen.getByRole('dialog', {name:'问数设置'})).getByRole('button',{name:'确认 CLI 取数'}));
    return within(await screen.findByRole('dialog', {name:'CLI 物理核查声明与执行计划确认'}));
  };
  let dialog=await show();
  expect(await dialog.findByText(declare)).toBeVisible();
  expect(dialog.queryByText(execute)).toBeNull();
  expect(dialog.getByText(purpose.request_id)).toBeVisible();
  expect(dialog.getByText(/分析助手 · sa_a · Presto/)).toBeVisible();
  expect(dialog.getByText(/proj_dw/)).toBeVisible();
  expect(dialog.getByText(sql)).toBeVisible();
  expect(dialog.getByText('dw.sales.orders · dt、id、os')).toBeVisible();
  await user.keyboard('{Escape}');
  dialog=await show();
  (await dialog.findByText(declare)).focus();
  await user.keyboard('{Enter}');
  expect(await dialog.findByText(execute)).toBeVisible();
  expect(writes).toEqual([[`${purposePath}/${purpose.request_id}/declare?project_id=proj_dw`,{sha256:summary.sha256}]]);
  await user.keyboard('{Escape}');
  dialog=await show();
  await user.click(await dialog.findByText(/sa_a/));
  expect(dialog.queryByText(declare)).toBeNull();
  expect(dialog.getByText('仅核对物理数据，未核验业务口径')).toBeVisible();
  expect(dialog.getByText('dw.sales.orders · dt、id、os')).toBeVisible();
  expect(dialog.getByText(/v1 ·/)).toBeVisible();
  expect(dialog.getByText(sql)).toBeVisible();
  await user.click(dialog.getByText(execute));
  expect(await dialog.findByText(/已授权，请返回原 CLI 会话/)).toBeVisible();
  expect(writes.slice(1)).toEqual([[cliPath+'/v1/confirm?project_id=proj_dw',{version:'v1',sha256:summary.sha256}]]);
});

it.each(['cancel','expired','conflict','changed','wrong request','other project','bad scope'])('blocks unverified execution on %s',async mode=>{
  const card={...purpose,...(mode==='expired'?{expires_at:1}:mode==='other project'?{project_id:'other'}:mode==='bad scope'?{scope:[]}: {})};
  const writes:string[]=[];
  const user=await open((path,body)=>{
    if(path.startsWith(purposePath)){
      if(!body) return response({items:[card]});
      writes.push(path);
      if(mode==='cancel') return response(null);
      if(mode==='wrong request') return response({...physical,physical_request_id:'f'.repeat(64)});
      if(mode==='changed') return response({...physical,sql:'SELECT 1'});
      return response(null,409,'QUERY_PLAN_STALE');
    }
    return path.startsWith(cliPath)?response({items:[]}):response({plan,executions:[]});
  });
  await ensureAskSettings(user);
  await user.click(within(screen.getByRole('dialog', {name:'问数设置'})).getByRole('button',{name:'确认 CLI 取数'}));
  const dialog=within(await screen.findByRole('dialog', {name:'CLI 物理核查声明与执行计划确认'}));
  if(mode==='expired') expect(await dialog.findByText(/请求已过期/)).toBeVisible();
  else if(mode==='other project'||mode==='bad scope') expect(await dialog.findByRole('alert')).toHaveTextContent('信息异常');
  else {
    await user.click(await dialog.findByText(mode==='cancel'?'取消请求':declare));
    if(mode==='cancel') expect(await dialog.findByText(/已取消请求/)).toBeVisible();
    else expect(await dialog.findByRole('alert')).toHaveTextContent(mode==='conflict'?'状态已变化':'信息异常');
    expect(writes).toEqual([`${purposePath}/${purpose.request_id}/${mode==='cancel'?'cancel':'declare'}?project_id=proj_dw`]);
  }
  expect(dialog.queryByText(declare)).toBeNull();
  expect(dialog.queryByText(execute)).toBeNull();
});

const total={
  query_exec_id:'exec_b',status:'completed',total_rows:123,error_code:null,
  columns:[
    {name:'城市',count:123,nulls:0,sum:null,min:null,max:null,mean:null},
    {name:'净额',count:120,nulls:3,sum:'9007199254740993.2400',min:'-13.0000',max:'9007199254740993.1200',mean:'75059993789508.277'},
  ],
};
const history={...exec,query_exec_id:'exec_b',version:'v0',row_count:123,result,sql:'SELECT * FROM dw.sales.old LIMIT 123'};
it('analyzes only the chosen complete execution and keeps its summary distinct from the preview',async()=>{
  const calls:unknown[]=[];
  const user=await open((path,init)=>{
    if(path==='queries?project_id=proj_dw') return response({plan,executions:[{...exec,result},history]});
    const options=init as RequestInit;
    calls.push([options.method,path,options.body,options.cache]);
    return response(total);
  });
  await user.click(await screen.findByText(/取数 v0/));
  const old=within(screen.getByRole('region',{name:'查询结果 exec_b'}));
  expect(calls).toEqual([]);
  await user.click(old.getByText('分析完整结果'));
  expect(calls).toEqual([['POST',exportPath+'exec_b/analyze?project_id=proj_dw',undefined,'no-store']]);
  const table=within(await old.findByRole('table',{name:/全量统计 · 123 行/}));
  expect(table.getByRole('cell',{name:'9007199254740993.2400'})).toBeVisible();
  expect(table.getByRole('cell',{name:'75059993789508.277'})).toBeVisible();
  expect(table.getByRole('cell',{name:'120'})).toBeVisible();
  expect(table.getByRole('cell',{name:'3'})).toBeVisible();
  expect(old.getByText(/本次 SQL.*完整结果/)).toBeVisible();
  expect(old.queryByText('分析完整结果')).toBeNull();
  await user.click(old.getByText('预览图'));
  expect(old.getByText(/不代表全量统计/)).toBeVisible();
  expect(within(screen.getByRole('region',{name:'查询结果 exec_a'})).queryByText(total.columns[1].sum!)).toBeNull();
  await user.click(screen.getByText(/取数 v0/));
  await user.click(screen.getByText(/取数 v0/));
  expect(screen.getByText('9007199254740993.2400')).toBeVisible();
  expect(calls).toHaveLength(1);
});

const waiting={query_exec_id:'exec_b',status:'running',total_rows:123,columns:[],error_code:null};
it('refreshes running analysis and retries interrupted analysis without a second query',async()=>{
  const calls:string[]=[];
  const user=await open(path=>{
    calls.push(path);
    if(calls.length===1) return response({plan,executions:[{...history,analysis:waiting}]});
    if(calls.length===2) return response({...waiting,status:'failed',error_code:'ANALYSIS_INTERRUPTED'});
    return response(total);
  });
  await user.click(await screen.findByText('刷新分析状态'));
  expect(await screen.findByText(/分析中断/)).toBeVisible();
  await user.click(screen.getByText('重试分析'));
  expect(await screen.findByText('全量统计 · 123 行')).toBeVisible();
  const endpoint=exportPath+'exec_b/analyze?project_id=proj_dw';
  expect(calls).toEqual(['queries?project_id=proj_dw',endpoint,endpoint]);
});
it.each(['project','session'] as const)('restores completed analysis but blocks starting analysis on archived %s',async archived=>{
  const user=await open(()=>response({plan,executions:[{...exec,result},{...history,analysis:total}]}),true,{},archived);
  await user.click(await screen.findByText(/取数 v0/));
  expect(screen.getByText('全量统计 · 123 行')).toBeVisible();
  expect(screen.getByText(/归档后无法发起分析/)).toBeVisible();
  expect(screen.queryByText('分析完整结果')).toBeNull();
});

it.each([
  {query_exec_id:'exec_a'}, {total_rows:3}, {columns:total.columns.slice(1)},
  {columns:[total.columns[0],{...total.columns[1],count:119}]},
])('rejects a full analysis from a different execution or scope %#',async changes=>{
  const user=await open(path=>path.startsWith(exportPath)?response({...total,...changes}):response({plan,executions:[history]}));
  await user.click(await screen.findByText('分析完整结果'));
  expect(await screen.findByText(/分析摘要核验失败/)).toBeVisible();
  expect(screen.queryByText('9007199254740993.2400')).toBeNull();
  expect(screen.getByText('下载 CSV')).toBeEnabled();
});

it.each([
  [409,'QUERY_RESULT_INVALID','结果完整性校验失败',true],
  [410,'QUERY_RESULT_EXPIRED','结果已过期',true],
  [409,'CHAT_ARCHIVED','归档后无法发起分析',false],
  [504,'TIMEOUT','暂时无法确认分析状态',false],
] as const)('handles analysis error %s %s separately from execution failure',async(status,code,hint,closed)=>{
  const user=await open(path=>path.startsWith(exportPath)?response(null,status,code):response({plan,executions:[history]}));
  await user.click(await screen.findByText('分析完整结果'));
  expect(await screen.findByText(new RegExp(hint))).toBeVisible();
  expect(!!screen.queryByText('下载 CSV')).toBe(!closed);
  expect(screen.queryByText('分析完整结果')).toBeNull();
  if(status===504) expect(screen.getByText('刷新分析状态')).toBeEnabled();
  await user.click(screen.getByText(/取数 v0/));
  await user.click(screen.getByText(/取数 v0/));
  expect(screen.queryByText('分析完整结果')).toBeNull();
});
it.each([403,404])('clears private history on analysis denial %s',async status=>{
  const user=await open(path=>path.startsWith(exportPath)?response(null,status):response({plan,executions:[history]}));
  await user.click(await screen.findByText('分析完整结果'));
  await waitFor(()=>expect(screen.queryByText('查安卓销量')).toBeNull());
});
it('cancels pending analysis when leaving the session and blocks late results',async()=>{
  let resolve!:(r:Response)=>void;
  const delayed=new Promise<Response>(done=>{resolve=done;});
  let signal:AbortSignal|undefined;
  const user=await open((path,init)=>{
    if(!path.startsWith(exportPath)) return response({plan,executions:[history]});
    signal=(init as RequestInit).signal!;
    return delayed;
  });
  await user.click(await screen.findByText('分析完整结果'));
  expect(screen.getByText('正在分析完整结果…')).toBeDisabled();
  await user.click(screen.getByText('新建问数'));
  expect(signal?.aborted).toBe(true);
  await act(async()=>resolve(response(total)));
  expect(screen.queryByText('9007199254740993.2400')).toBeNull();
});

it('allows a timed out analysis to refresh and ignores its late reply',async()=>{
  let finish!:(r:Response)=>void;
  const delayed=new Promise<Response>(resolve=>{finish=resolve;});
  let calls=0;
  const user=await open(path=>{
    if(!path.startsWith(exportPath)) return response({plan,executions:[history]});
    return ++calls===1?delayed:response(total);
  });
  const button=await screen.findByText('分析完整结果');
  vi.useFakeTimers();
  try{
    act(()=>button.click());
    await act(()=>vi.advanceTimersByTimeAsync(61_000));
    expect(screen.getByText('刷新分析状态')).toBeEnabled();
  }finally{vi.useRealTimers();}
  await user.click(screen.getByText('刷新分析状态'));
  await screen.findByText('全量统计 · 123 行');
  await act(async()=>finish(response(waiting)));
  expect(screen.getByText('全量统计 · 123 行')).toBeVisible();
  expect(calls).toBe(2);
});

it('keeps execution blocked and retains credential guidance after 412 across revalidate success and failure',async()=>{
  const calls:string[]=[];
  let revalidations=0;
  const user=await open(path=>{
    const action=path.split('?')[0];
    calls.push(action);
    if(action==='execute-query') return response(null,412,'DTB_KEY_NOT_BOUND');
    if(action==='revalidate-sql'){
      revalidations+=1;
      if(revalidations===1) return response(plan);
      return response({checks:{syntax:{passed:false}},errors:['语法不合规']},422,'SQL_VALIDATION_FAILED');
    }
    return response({plan,executions:[]});
  });
  await user.click(await screen.findByRole('button',{name:'核对取数计划'}));
  await user.click(screen.getByRole('button',{name:'确认取数'}));
  expect(await screen.findByText(/请绑定个人只读取数凭据后，再重新打开会话/)).toBeVisible();
  expect(screen.getByRole('button',{name:'核对取数计划'})).toBeDisabled();
  await user.click(screen.getByRole('button',{name:'重新校验'}));
  await waitFor(()=>expect(calls.filter(c=>c==='revalidate-sql')).toHaveLength(1));
  expect(screen.getByRole('button',{name:'核对取数计划'})).toBeDisabled();
  expect(screen.getByText(/请绑定个人只读取数凭据后，再重新打开会话/)).toBeVisible();
  await user.click(screen.getByRole('button',{name:'编辑 SQL'}));
  await user.click(screen.getByRole('button',{name:'重新校验'}));
  await waitFor(()=>expect(calls.filter(c=>c==='revalidate-sql')).toHaveLength(2));
  expect(await screen.findByText(/语法不合规/)).toBeVisible();
  expect(screen.getByText(/请绑定个人只读取数凭据后，再重新打开会话/)).toBeVisible();
  expect(screen.getByRole('button',{name:'核对取数计划'})).toBeDisabled();
  expect(calls.filter(c=>c==='execute-query')).toHaveLength(1);
});
