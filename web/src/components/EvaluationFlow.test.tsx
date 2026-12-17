import {act,cleanup,render,screen,within,waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {MemoryRouter} from 'react-router-dom';
import {afterEach,expect,it,vi} from 'vitest';
import type {ProjectItem} from '../lib/projectsApi';
import {parseWorkbenchPath} from '../lib/routes';
import {WorkbenchView} from './WorkbenchView';

const project={project_id:'proj_a',name:'数仓甲',type:'warehouse',status:'active'} as ProjectItem;
const base='/api/v1/eval/proj_a/runs';
const title='联营航班按哪家承运人统计？';
const gold={question:title,expected_answer:'请澄清',references:['concept:carrier'],clarifications:['出票','执飞']};
const item={project_id:'proj_a',case_id:'Q1',revision:3,status:'approved',gold};
const question={case_id:'Q1',revision:3,question:title,status:'completed',error_code:null,recall:0.5,recall_denominator:2,clarification_denominator:1,consistency_denominator:0,
  sources:[{ref:'knowledge:air__flow',source_path:'c_zone/knowledge/air/flow.md',anchor:'p1',start_line:3,end_line:4}],
  missing_refs:['concept:carrier'],missing_choices:['执飞'],clarification_ok:false,answer_ok:true,
  result_ok:null,query:null,query_exec_ids:[],retryable:false};
const report={run_id:'run-current',project_id:'proj_a',release_id:'rel-a',backend:'postgresql',data_version:'test-v4',
  agent_runner:'pi',model_id:'qa',created_at:'2026-12-10T12:00:00Z',k:8,total:1,failed:0,unfinished:0,unauthorized:0,
  items:[question],recall:{value:0.5,denominator:1},clarification:{value:0,denominator:1},consistency:{value:null,denominator:0}};
const page={items:[report],page:1,page_size:20,total:1,total_pages:1};
function reply(data:unknown,status=200,code='OK'){
  return Response.json({code,data,message:'不应回显',request_id:'req'},{status});
}
function view(context=project,ask=true,bound=true){
  const id=context.project_id;
  const permissions=['eval:manage','personal:workspace',...(ask?['ask:chat']:[])];
  return <MemoryRouter><WorkbenchView route={parseWorkbenchPath('/p/'+id+'/evaluation')} activeProject={context}
    session={{session_id:'login',expires_at_utc:'2099-01-01T00:00:00Z',user:{user_id:'usr',username:'user',display_name:'评测员',
      role_id:'reviewer',role_name:'评测员',auth_method:'sso',status:'active',permissions},
      credential_status:{litellm_sk_bound:true,dtb_dev_key_bound:bound,litellm_sk_masked:null,dtb_dev_key_masked:null,litellm_base_url:null},
      authorized_projects:[{project_id:id,effective_permissions:permissions}]}}
    clientBuild={null} versionState={null} readinessState={null} isRefreshingStatus={false} onRefreshStatus={()=>{}}/></MemoryRouter>;
}
function setup(handler:(path:string,method:string,body:unknown)=>Response|Promise<Response>,ui=view()){
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(path.endsWith('/me/agent-model-bindings')) return reply({bound:true,runners:['pi','custom'].map(agent_id=>({
      agent_id,display_name:agent_id,selected_model_ids:['qa'],models:[{model_id:'qa'},{model_id:'excluded'}]}))});
    if(path.includes('/cases?')){
      const second=path.includes('page=2');
      return reply({...page,total:21,total_pages:2,page:second?2:1,items:second?
        [{...item,case_id:'Q2',gold:{...gold,question:'退票率分母为零怎么办？'}}]:
        [item,{...item,case_id:'Q0',status:'pending_review',gold:{...gold,question:'待审题'}}]});
    }
    if(path.includes('/runs')) return handler(path,init.method??'GET',init.body?JSON.parse(String(init.body)):null);
    return reply({});
  }));
  return {user:userEvent.setup(),...render(ui)};
}
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it('runs only selected enabled questions across pages using a personal model and reports the server denominators',async()=>{
  const writes:unknown[]=[];
  const {user}=setup((path,method,body)=>{
    if(method==='GET') return reply(page);
    writes.push([path,method,body]);
    return reply({...report,agent_runner:'custom'});
  });
  await user.click(await screen.findByLabelText('选择 Q1'));
  expect(screen.queryByLabelText('选择 Q0')).toBeNull();
  await user.click(screen.getByText('下一页'));
  await user.click(await screen.findByLabelText('选择 Q2'));
  await user.selectOptions(screen.getByLabelText('评测运行器'),'custom');
  expect(screen.queryByRole('option',{name:'excluded'})).toBeNull();
  await user.click(screen.getByText('运行已选 2 题'));
  expect(await screen.findByText('rel-a')).toBeVisible();
  expect(screen.getByText(/召回率 @8/)).toBeVisible();
  expect(screen.getByText('50% · 分母 1')).toBeVisible();
  expect(screen.getByText('不适用 · 分母 0')).toBeVisible();
  expect(writes).toEqual([[base,'POST',{agent_runner:'custom',model_id:'qa',case_ids:['Q1','Q2'],
    client_request_id:expect.stringMatching(/^[A-Za-z0-9_-]{1,64}$/)}]]);
});

it('reuses the client request when an all-enabled run is not acknowledged',async()=>{
  const writes:unknown[]=[];
  const {user}=setup((_,method,body)=>{
    if(method==='GET') return reply(page);
    writes.push(body);
    return writes.length===1?reply(null,504):reply(report);
  });
  await user.click(await screen.findByText('运行全部已启用题'));
  expect(await screen.findByRole('alert')).toHaveTextContent('尚未确认');
  await user.click(screen.getByRole('button',{name:'重试原请求'}));
  expect(await screen.findByText('rel-a')).toBeVisible();
  expect(writes).toEqual([writes[0],writes[0]]);
  expect(writes[0]).toEqual({agent_runner:'pi',model_id:'qa',client_request_id:expect.any(String)});
});

it('loads my paginated reports and never mixes changed revisions with comparable questions',async()=>{
  const baseline={...report,run_id:'older',release_id:'rel-old',total:3,items:[
    {...question,recall:0,clarification_ok:true},
    {...question,case_id:'Q2',revision:1,question:'旧版关联'},
    {...question,case_id:'Q3',question:'已停用题'},
  ]};
  const current={...report,total:3,items:[question,{...question,case_id:'Q2',revision:2,question:'关联重复累加'},
    {...question,case_id:'Q4',question:'映射失效'}]};
  const reads:string[]=[];
  const {user}=setup(path=>{
    reads.push(path);
    if(path===base+'/older') return reply(baseline);
    if(path===base+'/run-current') return reply(current);
    return reply({...page,total:21,total_pages:2,...(path.includes('page=2')?{page:2,items:[baseline]}:{items:[current]})});
  });
  await user.click(screen.getByText('评测报告'));
  await user.click(await screen.findByText('下一页'));
  await user.click(await screen.findByLabelText('设为基准 older'));
  await user.click(await screen.findByText('上一页'));
  await user.click(await screen.findByLabelText('查看运行 run-current'));
  expect(await screen.findByText('已对齐 1 题')).toBeVisible();
  expect(screen.getByText(/修订变化.*1.*2/)).toBeVisible();
  expect(screen.getByText('新增题')).toBeVisible();
  expect(screen.getByText(/仅基准.*已停用题/)).toBeVisible();
  await user.click(screen.getByText(title));
  expect(screen.getByText(/召回率.*0%.*50%.*提升/)).toBeVisible();
  expect(screen.getByText(/澄清.*通过.*未通过.*退步/)).toBeVisible();
  expect(screen.getAllByText('concept:carrier')[0]).toBeVisible();
  expect(screen.getAllByText('执飞')[0]).toBeVisible();
  expect(reads).toContain(base+'?page=2&page_size=20');
});

const query={candidate_sql:'SELECT COUNT(*) FROM dw.flights',gold_sql:'SELECT COUNT(DISTINCT id) FROM dw.flights',
  dialect:'Presto',token:'opaque-confirmation',expires_at:'2099-01-01T00:00:00Z'};
const pending={...report,unauthorized:1,items:[{...question,status:'pending_confirmation',query}]};
it('requires explicit review of both SQL statements and only sends the confirmation token once',async()=>{
  const writes:unknown[]=[];
  const {user}=setup((path,method,body)=>{
    if(method==='GET') return reply(page);
    writes.push([path,body]);
    return reply(writes.length===1?pending:{...report,items:[{...question,result_ok:false,query_exec_ids:['candidate-1','gold-2']}]});
  });
  await user.click(await screen.findByText('运行全部已启用题'));
  await user.click(await screen.findByText(title));
  await user.click(screen.getByText('核对双 SQL'));
  const dialog=within(screen.getByRole('dialog'));
  expect(dialog.getByText(query.candidate_sql)).toBeVisible();
  expect(dialog.getByText(query.gold_sql)).toBeVisible();
  expect(dialog.getByText(/test-v4/)).toBeVisible();
  expect(dialog.getByText(/本人.*凭据/)).toBeVisible();
  expect(screen.queryByText(/opaque-confirmation/)).toBeNull();
  expect(writes).toHaveLength(1);
  await user.click(dialog.getByText('确认执行两条 SQL'));
  expect(await screen.findByText(/candidate-1.*gold-2/)).toBeVisible();
  expect(screen.queryByText('核对双 SQL')).toBeNull();
  expect(writes[1]).toEqual([base+'/run-current/cases/Q1/confirm',{token:query.token}]);
  expect(writes).toHaveLength(2);
});
it('only retries a retryable failure without executions and polls the same run by GET',async()=>{
  const failed={...question,status:'failed',retryable:true,error_code:'EVAL_CONFIRMATION_EXPIRED'};
  const writes:string[]=[];
  const {user}=setup((path,method,body)=>{
    if(method==='GET') return reply(path.endsWith('run-current')?report:page);
    writes.push(path+(body?' body':''));
    return reply(writes.length===1?{...report,failed:2,total:2,items:[failed,{...failed,case_id:'Q2',question:'已提交',query_exec_ids:['exec-id']}]}:
      {...report,unfinished:1,items:[{...question,status:'queued'}]});
  });
  await user.click(await screen.findByText('运行全部已启用题'));
  await user.click(await screen.findByText(title));
  await user.click(screen.getByText('已提交'));
  expect(screen.getAllByText(/确认已过期/)[0]).toBeVisible();
  await user.click(screen.getByText('重试此题'));
  expect(await screen.findByText('排队中')).toBeVisible();
  await waitFor(()=>expect(screen.getByText('已完成')).toBeVisible(),{timeout:4500});
  expect(writes).toEqual([base+' body',base+'/run-current/cases/Q1/retry']);
});

it('drops a pending report after switching projects with the same run id',async()=>{
  let finish!:(r:Response)=>void;
  const late=new Promise<Response>(resolve=>{finish=resolve;});
  const {user,rerender}=setup(path=>{
    if(path.endsWith('/run-current') && path.startsWith(base)) return late;
    const own={...report,project_id:'proj_b',release_id:'rel-b'};
    return reply(path.endsWith('/run-current')?own:{...page,items:[path.startsWith(base)?report:own]});
  });
  await user.click(screen.getByText('评测报告'));
  await user.click(await screen.findByLabelText('查看运行 run-current'));
  rerender(view({...project,project_id:'proj_b'}));
  await user.click(screen.getByText('评测报告'));
  await user.click(await screen.findByLabelText('查看运行 run-current'));
  expect(await screen.findByText('rel-b')).toBeVisible();
  await act(async()=>finish(reply(report)));
  expect(screen.getByText('rel-b')).toBeVisible();
  expect(screen.queryByText(/rel-a/)).toBeNull();
});

it.each([
  [project,false,true],
  [project,true,false],
  [{...project,type:'knowledge_only'},true,true],
  [{...project,status:'archived'},true,true],
] as const)('keeps historical SQL inaccessible without current confirmation rights %#',async(context,ask,bound)=>{
  const {user}=setup(path=>reply(path.endsWith('run-current')?pending:page),view(context,ask,bound));
  if(!ask || context.status==='archived') expect(screen.queryByText('运行全部已启用题')).toBeNull();
  await user.click(screen.getByText('评测报告'));
  await user.click(await screen.findByLabelText('查看运行 run-current'));
  await user.click(await screen.findByText(title));
  expect(screen.queryByText('核对双 SQL')).toBeNull();
  expect(screen.queryByText(query.gold_sql)).toBeNull();
  expect(screen.getByText(/未授权。/)).toBeVisible();
});

it('blocks expired confirmation and withdraws the report on loss of access',async()=>{
  const expired={...pending,items:[{...question,status:'pending_confirmation',query:{...query,expires_at:'2020-01-01T00:00:00Z'}}]};
  let reads=0;
  const {user}=setup(path=>path.endsWith('run-current')?reads++?reply(null,403):reply(expired):reply(page));
  await user.click(screen.getByText('评测报告'));
  await user.click(await screen.findByLabelText('查看运行 run-current'));
  await user.click(await screen.findByText(title));
  await user.click(screen.getByText('核对双 SQL'));
  expect(screen.getByText('确认执行两条 SQL')).toBeDisabled();
  await user.keyboard('{Escape}');
  await user.click(screen.getByText('刷新报告'));
  expect(await screen.findByRole('alert')).toHaveTextContent('无权访问');
  expect(screen.queryByText(title)).toBeNull();
  expect(screen.queryByText(/不应回显/)).toBeNull();
});

it('reports individual denominators and does not treat missing verification as success',async()=>{
  const {user}=setup((_,method)=>reply(method==='POST'?report:page));
  await user.click(await screen.findByText('运行全部已启用题'));
  await user.click(await screen.findByText(title));
  expect(screen.getByText('c_zone/knowledge/air/flow.md · p1 · L3–L4')).toBeVisible();
  expect(screen.getByText(/金标引用 2.*需澄清 1.*已授权 0/)).toBeVisible();
  expect(screen.getByText(/结果一致.*未验证/)).toBeVisible();
});

it('keeps confirmation locked after an unknown outcome until this run is refreshed',async()=>{
  let writes=0;
  const {user}=setup((path,method)=>{
    if(method==='POST') {writes++;return reply(null,504);}
    if(path.endsWith('run-current')) return reply(writes?report:pending);
    if(path.endsWith('older')) return reply({...report,run_id:'older'});
    return reply({...page,items:[report,{...report,run_id:'older'}],total:2});
  });
  await user.click(screen.getByText('评测报告'));
  await user.click(await screen.findByLabelText('查看运行 run-current'));
  await user.click(await screen.findByText(title));
  await user.click(screen.getByText('核对双 SQL'));
  await user.click(screen.getByText('确认执行两条 SQL'));
  expect(await screen.findByRole('alert')).toHaveTextContent('操作未确认');
  await user.click(screen.getByLabelText('设为基准 older'));
  expect(screen.getByText('核对双 SQL')).toBeDisabled();
  await user.click(screen.getByText('刷新报告'));
  expect(screen.queryByText('核对双 SQL')).toBeNull();
  expect(writes).toBe(1);
});

it('rejects a malformed or mismatched run instead of presenting actionable stale SQL',async()=>{
  const {user}=setup(path=>reply(path.endsWith('run-current')?{...pending,release_id:'',total:0}:page));
  await user.click(screen.getByText('评测报告'));
  await user.click(await screen.findByLabelText('查看运行 run-current'));
  expect(await screen.findByRole('alert')).toHaveTextContent('报告加载失败');
  expect(screen.queryByText('核对双 SQL')).toBeNull();
});
