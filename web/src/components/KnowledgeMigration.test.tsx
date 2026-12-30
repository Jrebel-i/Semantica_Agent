import {act,render,screen,waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach,expect,it,vi} from 'vitest';
import type {ProjectItem} from '../lib/projectsApi';
import {ZoneADocumentsPanel} from './ZoneADocumentsPanel';
import {KnowledgeMigration} from './KnowledgeMigration';

afterEach(()=>{vi.unstubAllGlobals();vi.restoreAllMocks();});
const project={project_id:'kb',name:'规则库',type:'knowledge_only',status:'active'} as ProjectItem;
const page={items:[],page:1,page_size:10,total_pages:0,total:0};
const preview={target_documents:1,evidence_documents:4,target_count:1,targets:['合规订单'],
  input_limit:5000,output_limit:500,batch_limit:6,release_id:'release-1',preview_digest:'a'.repeat(64)};
function reply(data:unknown,status=200){
  return new Response(JSON.stringify({code:status===200?'OK':'STALE',message:'范围已变化',request_id:'test',data}),{status});
}
const button=(name:string)=>screen.getByRole('button',{name});
async function openScope(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole('tab',{name:'迁移任务'}));
  await user.click(button('返回范围选择'));
}

it('从勾选栏直接预览同名文档，保留完整路径且不读取平台配置',async()=>{
  const user=userEvent.setup();
  const requests:string[]=[];
  const scopes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    requests.push(url);
    if(url.endsWith('/preview')){
      scopes.push(JSON.parse(String(init.body)));
      return reply({...preview,target_documents:2});
    }
    return reply({...page,project_id:'kb',folders:[],status_counts:{all:2},items:[
      {doc_id:'d1',folder_path:'air/rules',filename:'spec.md'},
      {doc_id:'d2',folder_path:'air/archive',filename:'spec.md'},
    ]});
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(await screen.findByLabelText('勾选 air/rules/spec.md'));
  await user.click(screen.getByLabelText('勾选 air/archive/spec.md'));
  await user.click(button('迁移所选文档'));
  expect(screen.getByLabelText('迁移范围')).toHaveValue('documents');
  expect(screen.getByRole('tabpanel')).toHaveTextContent('air/rules/spec.md、air/archive/spec.md');
  await user.click(button('预览范围'));
  expect(await screen.findByText(/目标文档 2 篇/)).toBeVisible();
  expect(scopes).toEqual([{mode:'selected',doc_ids:['d1','d2']}]);
  expect(requests.some(url=>url.includes('platform-sk'))).toBe(false);
});

it('shows tasks and model policy inline only with migration permission',async()=>{
  const user=userEvent.setup();
  const requests:string[]=[];
  vi.stubGlobal('fetch',async(url:string)=>{
    requests.push(url);
    return reply(url.includes('zone-a/tree')?{...page,project_id:'kb',folders:[],status_counts:{all:0}}:page);
  });
  const app=render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(screen.getByRole('tab',{name:'迁移任务'}));
  expect(await screen.findByText('暂无迁移任务。')).toBeVisible();
  expect(screen.getByText(/当前推理与核对模型由平台统一配置/)).toBeVisible();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(requests.some(url=>url.includes('platform-sk'))).toBe(false);
  app.rerender(<ZoneADocumentsPanel project={project}/>);
  expect(screen.queryByRole('tab',{name:'迁移任务'})).toBeNull();
  expect(screen.queryByText('暂无迁移任务。')).toBeNull();
});

const readyModels = {
  default_distill_model:'old', default_verify_model:'first', secondary_verify_model:'second',
  verification_policy:{stage1_protocol:'semantic_v2',stage2_protocol:'semantic_v2',independent_verifier_count:2,
    quorum_required:2,semantic_v2_ready:true,blockers:[]},
  model_budgets:['old','new','first','next','second'].map(model=>({model,input_limit:5000,audit_input_limit:4000})),
};

it.each([
  ['未返回策略',{verification_policy:null}],
  ['旧提取协议',{verification_policy:{...readyModels.verification_policy,stage1_protocol:'legacy'}}],
  ['旧核验协议',{verification_policy:{...readyModels.verification_policy,stage2_protocol:'legacy'}}],
  ['仅一票',{verification_policy:{...readyModels.verification_policy,quorum_required:1}}],
  ['缺第二核验模型',{secondary_verify_model:''}],
  ['推理和核验模型重复',{secondary_verify_model:'old'}],
  ['服务端阻断',{verification_policy:{...readyModels.verification_policy,blockers:['private#blocked']}}],
] as const)('%s 时阻止预览并提供平台治理入口',async(_, overrides)=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',async(url:string)=>reply(url.endsWith('/platform-sk')
    ? {...readyModels,version:1,bound:true,base_url:'https://gateway.invalid',...overrides} : page));
  render(<ZoneADocumentsPanel project={project} platformAdmin canMigrate/>);
  await openScope(user);
  expect(await screen.findByRole('link',{name:/平台配置/})).toHaveAttribute('href','/governance?tab=platform#platform-models');
  expect(button('预览范围')).toBeDisabled();
  expect(document.body).not.toHaveTextContent('private#blocked');
});

it('只有平台管理员可以保留凭据修改迁移模型，改后保留文档并重新预览，历史保持未知',async()=>{
  const user=userEvent.setup();
  const config={...readyModels,version:4,bound:true,base_url:'https://private.invalid'};
  const writes:unknown[]=[];
  const requests:string[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    requests.push(url);
    if(url.endsWith('/admin/platform-sk')){
      if(init.method==='GET') return reply(config);
      writes.push(JSON.parse(String(init.body)));
      return reply({...config,version:5,default_distill_model:'new'});
    }
    if(url.includes('synthesis-tasks?')) return reply(page);
    if(url.endsWith('/preview')) return reply({...preview,backend:'hidden-route'});
    if(url.endsWith('/synthesis-tasks')) return reply({task_id:'task1'});
    if(url.includes('tasks/task1?')) return reply({...page,items:[run],total:1});
    return reply({...page,project_id:'kb',folders:[],status_counts:{all:1},items:[{doc_id:'d',folder_path:'目录',filename:'定义.md'}]});
  });
  const app=render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(await screen.findByTestId('checkbox-doc-d'));
  await user.click(screen.getByRole('tab',{name:'迁移任务'}));
  expect(screen.getByText(/由平台统一配置/)).toBeVisible();
  expect(requests.some(url=>url.includes('platform-sk'))).toBe(false);
  await user.click(screen.getByRole('tab',{name:'文档库'}));
  app.rerender(<ZoneADocumentsPanel project={project} canMigrate platformAdmin/>);
  await openScope(user);
  await user.selectOptions(screen.getByLabelText('迁移范围'),'documents');
  expect(await screen.findByDisplayValue('old')).toBeVisible();
  await user.click(button('预览范围'));
  expect(button('开始迁移')).toBeEnabled();
  expect(document.body).not.toHaveTextContent(/private.invalid|hidden-route/);
  await user.clear(screen.getByLabelText('推理模型'));
  await user.type(screen.getByLabelText('推理模型'),'new');
  await user.click(button('保存平台模型'));
  expect(writes).toEqual([{expected_version:4,base_url:config.base_url,secret_action:'keep',default_distill_model:'new',default_verify_model:'first',secondary_verify_model:'second'}]);
  expect(screen.queryByText('开始迁移')).toBeNull();
  expect(screen.getByRole('tabpanel',{name:'迁移任务'})).toHaveTextContent('目录/定义.md');
  await user.click(button('预览范围'));
  await user.click(button('开始迁移'));
  expect(await screen.findByText('历史记录未知')).toBeVisible();
  expect(screen.getByText('semantic_v2 已就绪')).toBeVisible();
  expect(requests.some(url=>url.includes('credentials'))).toBe(false);
});

it('普通操作员遇到模型预算阻塞时只收到处理指引，不读取平台或个人凭据',async()=>{
  const user=userEvent.setup();
  const requests:string[]=[];
  vi.stubGlobal('fetch',async(url:string)=>{
    requests.push(url);
    if(url.endsWith('/preview')) return new Response(JSON.stringify({code:'MODEL_WINDOW_UNKNOWN',
      message:'private.invalid/internal-route',request_id:'r',data:null}),{status:412});
    return reply(page);
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await openScope(user);
  await user.click(button('预览范围'));
  expect(await screen.findByRole('alert')).toHaveTextContent(/预算.*联系平台管理员/);
  expect(document.body).not.toHaveTextContent(/private.invalid|internal-route/);
  expect(requests.filter(url=>!url.includes('zone-a/tree'))).toEqual([
    '/api/v1/distillation/kb/synthesis-tasks?page=1&page_size=10',
    '/api/v1/distillation/kb/synthesis-tasks/preview',
  ]);
});

it('模型编辑中止旧预览，保存期间不能预览，迟到结果不能用于新配置',async()=>{
  const user=userEvent.setup();
  const config={version:3,bound:true,base_url:'https://private.invalid',...readyModels};
  let finishLoad!:(value:Response)=>void;
  let finishSave!:(value:Response)=>void;
  let finishPreview!:(value:Response)=>void;
  let signal:AbortSignal|undefined;
  let previews=0;
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/platform-sk')) return new Promise<Response>(resolve=>{
      if(init.method==='GET') finishLoad=resolve;
      else finishSave=resolve;
    });
    if(url.endsWith('/preview') && ++previews===1){
      signal=init.signal ?? undefined;
      return new Promise<Response>(resolve=>{finishPreview=resolve;});
    }
    return reply(url.endsWith('/preview')?{...preview,release_id:'fresh'}:page);
  });
  render(<ZoneADocumentsPanel project={project} platformAdmin canMigrate/>);
  await openScope(user);
  expect(button('预览范围')).toBeDisabled();
  await act(async()=>finishLoad(reply(config)));
  await user.click(button('预览范围'));
  await user.clear(screen.getByLabelText('核对模型'));
  await user.type(screen.getByLabelText('核对模型'),'next');
  expect(signal?.aborted).toBe(true);
  expect(button('预览范围')).toBeDisabled();
  await user.click(button('保存平台模型'));
  expect(button('预览范围')).toBeDisabled();
  await user.click(button('预览范围'));
  expect(previews).toBe(1);
  await act(async()=>finishSave(reply({...config,version:4,default_verify_model:'next'})));
  await act(async()=>finishPreview(reply(preview)));
  expect(screen.queryByText('开始迁移')).toBeNull();
  await user.click(button('预览范围'));
  expect(await screen.findByText(/发布基准 fresh/)).toBeVisible();
  expect(button('开始迁移')).toBeEnabled();
});

it('残缺配置缺少推理模型时仍可保存第二核验模型',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(!url.endsWith('/admin/platform-sk')) return reply(page);
    if(init.method==='PUT') writes.push(JSON.parse(String(init.body)));
    return reply({version:1,bound:true,default_verify_model:' first ',model_budgets:[]});
  });
  render(<ZoneADocumentsPanel project={project} platformAdmin canMigrate/>);
  await openScope(user);
  await user.type(await screen.findByLabelText('核对模型 2'),' second ');
  await user.click(button('保存平台模型'));
  expect(writes).toEqual([expect.objectContaining({default_distill_model:'',default_verify_model:'first',secondary_verify_model:'second'})]);
});

it('核对模型 2 校验独立性和预算，支持保存及清空，并对敏感后缀脱敏保护',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  let config:Record<string,unknown>={version:1,base_url:'https://gateway.invalid',bound:true,default_distill_model:'primary',default_verify_model:'',
    secondary_verify_model:'',
    verification_policy:{stage1_protocol:'legacy',stage2_protocol:'semantic_v2',independent_verifier_count:0,quorum_required:0,semantic_v2_ready:false,blockers:[]},
    model_budgets:['primary','first','second'].map(model=>({model,input_limit:5000}))};
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(!url.endsWith('/admin/platform-sk')) return reply(page);
    if(init.method==='PUT'){
      const body=JSON.parse(String(init.body));
      writes.push(body);
      config={...config,...body,version:(config.version as number)+1};
    }
    return reply(config);
  });
  render(<ZoneADocumentsPanel project={project} platformAdmin canMigrate/>);
  await openScope(user);
  const second=await screen.findByLabelText('核对模型 2');
  expect(screen.getByText(/未配置核对模型 2/)).toBeVisible();
  await user.type(second,'first');
  expect(screen.getByText(/请先配置第一个核验模型/)).toBeVisible();
  expect(button('保存平台模型')).toBeDisabled();
  await user.type(screen.getByLabelText('核对模型'),'first');
  expect(screen.getByText(/不能重复/)).toBeVisible();
  expect(button('保存平台模型')).toBeDisabled();
  await user.clear(second);
  await user.type(second,'missing');
  expect(screen.getByText(/核对模型 2缺少可用预算/)).toBeVisible();
  await user.clear(second);
  await user.type(second,'second');
  await user.click(button('保存平台模型'));
  expect(await screen.findByText(/版本 2.*核对 2 second/)).toBeVisible();
  await user.clear(second);
  await user.click(button('保存平台模型'));
  expect(writes).toEqual([
    expect.objectContaining({expected_version:1,default_verify_model:'first',secondary_verify_model:'second'}),
    expect.objectContaining({expected_version:2,default_verify_model:'first',secondary_verify_model:''}),
  ]);
});

it.each(['legacy', 'semantic_v2'].flatMap(protocol =>
  ['secret-tag', 'route-2', '配置#分支'].map(suffix => ({ protocol, suffix })),
))('按 $protocol 核验预算，保留且隐藏核对模型后缀 $suffix',async({protocol, suffix})=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  const model = 'protected#' + suffix;
  const config={version:2,base_url:'https://gateway.invalid',bound:true,
    default_distill_model:'primary',default_verify_model:'first',secondary_verify_model:model,
    verification_policy:{stage1_protocol:'legacy',stage2_protocol:protocol,independent_verifier_count:2,quorum_required:2,semantic_v2_ready:false,blockers:[model+' 缺少可用的模型预算']},
    model_budgets:[{model:'primary',input_limit:5000},{model:'first',input_limit:5000,audit_input_limit:0}]};
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/admin/platform-sk')){
      if(init.method==='PUT'){
        const body=JSON.parse(String(init.body));
        writes.push(body);
        return reply({...config,...body,version:3});
      }
      return reply(config);
    }
    return reply(url.endsWith('/preview')?preview:page);
  });
  render(<ZoneADocumentsPanel project={project} platformAdmin canMigrate/>);
  await openScope(user);
  if(protocol==='semantic_v2'){
    expect(await screen.findByText(/独立核验模型 2 个.*需 2 个全部通过/)).toBeVisible();
    expect(document.body).not.toHaveTextContent('留空时沿用推理模型');
  }
  expect(await screen.findByText(/版本 2.*核对 2 protected/)).toBeVisible();
  expect(document.body).not.toHaveTextContent(suffix);
  expect(screen.getByLabelText('核对模型 2')).toHaveValue('');
  expect(button('预览范围')).toBeDisabled();
  await user.clear(screen.getByLabelText('推理模型'));
  await user.type(screen.getByLabelText('推理模型'),'primary-2');
  await user.click(button('保存平台模型'));
  expect(writes).toEqual([expect.objectContaining({default_distill_model:'primary-2',secondary_verify_model:model})]);
  expect(document.body).not.toHaveTextContent(suffix);
});

it('平台配置版本冲突保留输入，撤权移除模型与预览且不再读取管理接口',async()=>{
  const user=userEvent.setup();
  let adminRequests=0;
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/admin/platform-sk')){
      adminRequests++;
      return init.method==='PUT'?reply(null,409):reply({version:adminRequests===1?2:3,bound:true,base_url:'https://private.invalid',
        default_distill_model:adminRequests===1?'':'server-model',default_verify_model:'',model_budgets:[]});
    }
    if(url.endsWith('/preview')) return reply(preview);
    return reply(page);
  });
  const app=render(<ZoneADocumentsPanel project={project} platformAdmin canMigrate/>);
  await openScope(user);
  expect(await screen.findByText(/未配置推理模型/)).toBeVisible();
  expect(button('预览范围')).toBeDisabled();
  await user.type(screen.getByLabelText('推理模型'),'model-1');
  await user.type(screen.getByLabelText('核对模型'),'first');
  await user.type(screen.getByLabelText('核对模型 2'),'second');
  await user.click(button('保存平台模型'));
  expect(await screen.findByText(/平台配置版本已变化/)).toBeVisible();
  await user.click(button('重新读取平台配置'));
  expect(await screen.findByText(/版本 3.*server-model/)).toBeVisible();
  expect(screen.getByLabelText('核对模型 2')).toHaveValue('second');
  expect(screen.getByLabelText('推理模型')).toHaveValue('model-1');
  await user.click(button('迁移任务'));
  await user.click(button('返回范围选择'));
  expect(screen.getByLabelText('推理模型')).toHaveValue('model-1');
  const discard=vi.spyOn(window,'confirm').mockReturnValue(false);
  await user.keyboard('{Escape}');
  expect(discard).toHaveBeenCalledOnce();
  expect(screen.getByLabelText('推理模型')).toHaveValue('model-1');
  app.rerender(<ZoneADocumentsPanel project={project} canMigrate/>);
  expect(screen.queryByLabelText('推理模型')).toBeNull();
  expect(screen.queryByText('开始迁移')).toBeNull();
  await user.click(button('返回范围选择'));
  await user.click(button('预览范围'));
  expect(adminRequests).toBe(3);
});

it('暂停后按最新动作取消，取消前须确认',async()=>{
  const user=userEvent.setup();
  const actions:string[]=[];
  vi.stubGlobal('fetch',async(url:string)=>{
    if(url.endsWith('/preview')) return reply(preview);
    if(url.endsWith('/synthesis-tasks')) return reply({task_id:'task1'});
    if(url.includes('tasks/task1?')) return reply({...page,items:[run]});
    if(url.endsWith('runs/run1')) return reply({...run,phase:['queued','paused','cancelled'][actions.length],
      available_actions:[['pause'],['cancel'],[]][actions.length]});
    if(url.endsWith('/pause') || url.endsWith('/cancel')) {
      actions.push(url.split('/').pop()!);
      return reply({synthesis_run_id:'run1'});
    }
    return reply({...page,version:3});
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await openScope(user);
  await user.click(button('预览范围'));
  await user.click(button('开始迁移'));
  await user.click(await screen.findByRole('button',{name:/合规订单/}));
  await user.click(await screen.findByRole('button',{name:'暂停'}));
  await user.click(await screen.findByRole('button',{name:'取消执行'}));
  expect(actions).toEqual(['pause']);
  await user.click(button('确认取消执行'));
  expect(await screen.findByText(/合规订单 · 已取消/)).toBeVisible();
  expect(actions).toEqual(['pause','cancel']);
  expect(screen.queryByText('继续原任务')).toBeNull();
});

it('不确定批次须明确核对后才能继续，操作以执行详情为准',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/preview')) return reply(preview);
    if(url.endsWith('/synthesis-tasks')) return reply({task_id:'task1'});
    if(url.includes('tasks/task1?')) return reply({...page,items:[run]});
    if(url.endsWith('runs/run1')) return reply({...run,available_actions:['resume'],uncertain_batches:1,
      unconfirmed_request_ids:['request-42'],coverage:{...run.coverage,denominator:0,verified:0,merged:0,by_status:{}}});
    if(url.endsWith('/resume')){writes.push(JSON.parse(String(init.body)));return reply(null,409);}
    return reply({...page,version:3});
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await openScope(user);
  await user.click(button('预览范围'));
  await user.click(button('开始迁移'));
  await user.click(await screen.findByRole('button',{name:/合规订单/}));
  expect(await screen.findByText('无适用证据')).toBeVisible();
  expect(screen.getByText(/核实率 未知.*归并率 未知/)).toBeVisible();
  expect(screen.queryByText('用最新版重新分析')).toBeNull();
  await user.click(button('继续原任务'));
  expect(button('确认继续原任务')).toBeDisabled();
  expect(screen.getByText('request-42')).toBeVisible();
  await user.click(screen.getByLabelText(/允许重试/));
  await user.click(button('确认继续原任务'));
  expect(writes).toEqual([{expected_version:3,retry_uncertain:true,idempotency_key:expect.any(String)}]);
});

it.each([1, 2, 3])('发起结果连续 %i 次不确定时重试使用相同校验值和幂等标识',async attempts=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/preview')) return reply(preview);
    if(url.endsWith('/synthesis-tasks')){
      writes.push(JSON.parse(String(init.body)));
      return writes.length<=attempts?reply(null,503):reply({task_id:'task1'});
    }
    return reply(page);
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await openScope(user);
  await user.click(button('预览范围'));
  await user.click(button('开始迁移'));
  for (let i = 0; i < attempts; i++) {
    expect(await screen.findByText(/发起结果未确认/)).toBeVisible();
    await user.click(button('重试原请求'));
  }
  expect(writes).toHaveLength(attempts + 1);
  expect(writes[0]).toEqual(expect.objectContaining({
    mode:'full',preview_digest:preview.preview_digest,idempotency_key:expect.stringMatching(/\S/),
  }));
  for (const write of writes.slice(1)) expect(write).toEqual(writes[0]);
});

it.each(['数', '（月）', '{Backspace}'])('改变概念 %s 后不能提交旧预览，Esc 返回文档库并恢复焦点',async change=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',async(url:string)=>reply(url.endsWith('/preview')?preview:page));
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  const trigger=screen.getByRole('tab',{name:'文档库'});
  await openScope(user);
  await user.selectOptions(screen.getByLabelText('迁移范围'),'concept');
  await user.type(screen.getByLabelText('指定概念'),'合规订单');
  await user.click(button('预览范围'));
  expect(await screen.findByText(/目标文档 1 篇.*授权取证 4 篇/)).toBeVisible();
  expect(button('开始迁移')).toBeEnabled();
  await user.type(screen.getByLabelText('指定概念'),change);
  expect(screen.queryByRole('button',{name:'开始迁移'})).toBeNull();
  await user.keyboard('{Escape}');
  expect(trigger).toHaveAttribute('aria-selected','true');
  expect(trigger).toHaveFocus();
});

const run={project_id:'kb',task_id:'task1',synthesis_run_id:'run1',version:3,target:'合规订单',phase:'blocked',
  release_id:'release-1',available_actions:['resume','reanalyze'],coverage:{denominator:4,verified:3,merged:1,
  by_status:{PENDING:1,CONFLICTED:1},blocked:true},usage:{input_tokens:20,output_tokens:10,batches:2},unconfirmed_request_ids:[]};

it('从全量预览进入无提案的概念，续扫提交当前版本，并发变动后要求刷新',async()=>{
  const user=userEvent.setup();
  const writes:Record<string,unknown>[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/preview')) return reply(preview);
    if(init.body){
      writes.push(JSON.parse(String(init.body)));
      return url.endsWith('/resume')?reply(null,409):reply({task_id:'task1'});
    }
    if(url.endsWith('/runs/run1') || url.endsWith('synthesis-runs/run1')) return reply(run);
    if(url.includes('tasks/task1?')) return reply({...page,items:[run],total:1});
    return reply({...page,version:3});
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await openScope(user);
  await user.click(button('预览范围'));
  await user.click(button('开始迁移'));
  await user.click(await screen.findByRole('button',{name:/合规订单/}));
  expect(await screen.findByText(/核实 3.*归并 1.*未读 1.*冲突 1/)).toBeVisible();
  expect(screen.queryByText('取消执行')).toBeNull();
  expect(screen.queryByText('暂停')).toBeNull();
  await user.click(button('继续原任务'));
  expect(await screen.findByRole('alert')).toHaveTextContent('刷新');
  expect(writes).toEqual([
    expect.objectContaining({mode:'full',preview_digest:preview.preview_digest,idempotency_key:expect.any(String)}),
    expect.objectContaining({expected_version:3,idempotency_key:expect.any(String)}),
  ]);
});

it.each(['synced', 'migrating'].flatMap(status => [false, true].flatMap(partial_quarantine =>
  [0, 2, 17].map(quarantined_count => ({ status, partial_quarantine, quarantined_count })),
)))('列表和详情按 $status / $partial_quarantine / $quarantined_count 显示隔离数量', async ({
  status, partial_quarantine, quarantined_count,
}) => {
  const doc = { project_id:'kb', doc_id:'partial', folder_path:'规则', filename:'部分.md',
    migration_status:status, latest_version_number:1, partial_quarantine, quarantined_count };
  const version = {version_id:'v1', version_number:1, migration_status:status, content_sha256:'a'.repeat(64), parser_version:'v1'};
  vi.stubGlobal('fetch', async (url:string) => {
    if (url.includes('/tree?')) return reply({...page,project_id:'kb',folders:[],items:[doc],status_counts:{all:1}});
    if (url.includes('/documents/partial')) return reply({...doc,active_version:version,versions:[version],
      sections:[],lines:[{line_no:1,text:'范围'}],mentions:[],verification_diffs:[]});
    return reply(page);
  });
  render(<ZoneADocumentsPanel project={project}/>);
  const partial = partial_quarantine && quarantined_count > 0;
  const label = status === 'migrating' ? '迁移中' : partial ? '部分同步' : '已同步';
  for (const id of ['badge-status-partial', 'doc-detail-migration-status']) {
    const badge = await screen.findByTestId(id);
    expect(badge).toHaveTextContent(partial ? `${label} · 已隔离 ${quarantined_count} 条` : label);
    if (!partial) expect(badge).not.toHaveTextContent('已隔离');
  }
  if (status === 'migrating') expect(screen.queryByText(/部分同步/)).toBeNull();
});

it('按任务展示全量新增和复用，刷新后明确统计不完整',async()=>{
  const asset_summary={complete:true,ontology_created:11,ontology_reused:12,semantic_models_created:13,semantic_models_reused:14,
    mapping_files_created:15,mapping_files_reused:16,bindings_created:17,bindings_reused:18,topics_created:19,topics_reused:20,
    pending_metrics_count:21,evidence_blocked_count:22,conflict_blocked_count:23};
  vi.stubGlobal('fetch',async(url:string)=>reply({...page,total:24,total_pages:3,items:url.includes('tasks?')?
    [{mode:'full',task_id:'task1',merged:3,total:24,asset_summary}]:[run]}));
  render(<KnowledgeMigration projectId="kb" inline={{dirty:{current:false}}}/>);
  const task=await screen.findByRole('button',{name:/全量/});
  for(const text of ['本体 新增 11 · 复用 12','语义模型 新增 13 · 复用 14','Mapping 文件 新增 15 · 复用 16',
    '绑定条目 新增 17 · 复用 18','知识专题 新增 19 · 复用 20','待绑定指标 21','待补证 22','待裁决 23']) expect(task).toHaveTextContent(text);
  await userEvent.click(task);
  expect(screen.getByText(/绑定条目 新增 17/)).toBeVisible();
  Object.assign(asset_summary,{complete:false,bindings_created:0,bindings_reused:0,pending_metrics_count:0});
  await userEvent.click(button('刷新进度'));
  expect(await screen.findByText('统计不完整')).toBeVisible();
  expect(screen.queryByText(/新增 0|复用 0|待绑定指标 0/)).toBeNull();
  expect(screen.getByText('绑定条目 新增 未知 · 复用 未知')).toBeVisible();
  expect(screen.getByText(/待补证 22（部分统计）/)).toBeVisible();
});

it('逐条核实原文版本与行号才能排除，逐级返回后恢复焦点',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  const anchor={doc_id:'doc1',version_id:'v5',parser_version:'parser1',section_id:'intro',start_line:4,end_line:4};
  const evidence={anchor,required:true,status:'PENDING',fingerprint:'fp',rules:[],reason:'需核实'};
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('tasks?')) return reply({...page,items:[{mode:'full',task_id:'task1',total:1,merged:0,blocked:1}]});
    if(url.includes('tasks/task1?')) return reply({...page,items:[run,{...run,target:'其他概念',synthesis_run_id:'run2'}],total:2});
    if(url.endsWith('synthesis-runs/run1')) return reply(run);
    if(url.endsWith('/evidence/fp/exclude')){
      writes.push(JSON.parse(String(init.body)));
      return reply({synthesis_run_id:'run1',version:4});
    }
    if(url.includes('evidence?') && url.includes('expected_version=3')) return reply({...page,items:[evidence],version:3});
    if(url.endsWith('documents/doc1?version_id=v5&section_id=intro&start_line=4&end_line=4'))
      return reply({project_id:'kb',doc_id:'doc1',active_version:anchor,lines:[{line_no:4,section_id:'intro',text:'本段仅作示例'}]});
    return reply(page);
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(screen.getByRole('tab',{name:'迁移任务'}));

  await user.click(await screen.findByRole('button',{name:/全量.*task1/}));
  await user.click(await screen.findByRole('button',{name:/合规订单/}));
  expect(await screen.findByRole('option',{name:/已隔离/})).toHaveValue('QUARANTINED');
  expect(screen.queryByLabelText('排除理由')).toBeNull();
  await user.click(await screen.findByRole('button',{name:'核对原文'}));
  expect(await screen.findByText(/本段仅作示例/)).toBeVisible();
  expect(button('排除此条并记录')).toBeDisabled();
  await user.type(screen.getByLabelText('排除理由'),'仅作演示');
  const confirm=vi.spyOn(window,'confirm').mockReturnValue(false);
  const other=screen.getByRole('button',{name:/其他概念/});
  other.focus();
  await user.keyboard('{Enter}');
  expect(confirm).toHaveBeenCalledOnce();
  expect(screen.getByRole('button',{name:/合规订单/})).toHaveAttribute('aria-pressed','true');
  expect(screen.getByLabelText('排除理由')).toHaveValue('仅作演示');
  await user.click(button('排除此条并记录'));
  expect(writes).toEqual([{reason:'仅作演示',expected_version:3,idempotency_key:expect.any(String)}]);
  await user.click(button('返回概念列表'));
  expect(await screen.findByRole('button',{name:/合规订单/})).toHaveFocus();
  await user.click(button('返回迁移任务'));
  expect(await screen.findByRole('button',{name:/全量.*task1/})).toHaveFocus();
  await user.click(button('返回范围选择'));
  expect(button('迁移任务')).toHaveFocus();
});

it.each([false,true])('重新分析切换任务和统计，刷新基准过期=%s',async(stale)=>{
  const user=userEvent.setup();
  let expired=false,created=false;
  let finishHistory!:()=>void;
  const delayedHistory=new Promise<void>(resolve=>{finishHistory=resolve;});
  const next={...run,task_id:'task2',synthesis_run_id:'run2',target:'新订单'};
  const anchor={doc_id:'doc1',version_id:'v5',parser_version:'parser1',section_id:'intro',start_line:4,end_line:4};
  vi.stubGlobal('fetch',async(url:string)=>{
    if(created && url.includes('tasks?')) await delayedHistory;
    if(url.includes('tasks?')) return reply({...page,items:[{mode:'full',task_id:'task1',asset_summary:{complete:true,ontology_created:91}},
      ...(created?[{mode:'full',task_id:'task2',asset_summary:{complete:true,ontology_created:32}}]:[])]});
    if(url.includes('tasks/task1?page=1')) return reply({...page,total_pages:2,total:11});
    if(url.includes('tasks/task1?page=2')) return expired?reply(null,409):reply({...page,page:2,total_pages:2,total:11,items:[run]});
    if(url.endsWith('/references')) return reply({items:[run]});
    if(url.endsWith('/reanalyze')) {created=true;return reply({previous_id:'run1',synthesis_run_id:'run2'});}
    if(url.includes('tasks/task2?page=1')) return reply({...page,items:[next]});
    if(url.endsWith('runs/run2')) return reply(next);
    if(url.endsWith('runs/run1')) return reply(run);
    if(url.includes('documents/doc1?')) return reply({project_id:'kb',doc_id:'doc1',active_version:anchor,lines:[{line_no:4,section_id:'intro',text:'旧版原文'}]});
    return reply({...page,version:3,items:created?[]:[{anchor,required:true,status:'PENDING',fingerprint:'fp',rules:[]}]});
  });
  render(<KnowledgeMigration projectId="kb" inline={{dirty:{current:false}}}/>);
  await user.click(await screen.findByRole('button',{name:/全量.*task1/}));
  await user.click(await screen.findByRole('button',{name:'下一页'}));
  await user.click(await screen.findByRole('button',{name:/合规订单/}));
  expect(screen.getByText(/本体 新增 91/)).toBeVisible();
  if(stale){
    await user.click(await screen.findByText('核对原文'));
    expect(await screen.findByText(/旧版原文/)).toBeVisible();
    await user.type(screen.getByLabelText('排除理由'),'草稿保留');
    expect(button('排除此条并记录')).toBeEnabled();
    expired=true;
    await user.click(button('刷新进度'));
    await screen.findByText(/版本或范围已变化/);
    expect(screen.queryByText(/旧版原文/)).toBeNull();
    expect(screen.queryByText('排除此条并记录')).toBeNull();
    expect(screen.getByText('草稿保留')).toBeVisible();
    expect(await screen.findByText(/执行 run1/)).toBeVisible();
  }
  await user.click(await screen.findByText('用最新版重新分析'));
  await user.click(button('确认用最新版重新分析'));
  expect(await screen.findByText(/任务 task2 ·/)).toBeVisible();
  expect(screen.queryByText(/本体 新增 91/)).toBeNull();
  expect(await screen.findByRole('button',{name:/新订单/})).toHaveAttribute('aria-pressed','true');
  expect(screen.getByText('资产统计未知')).toBeVisible();
  finishHistory();
  expect(await screen.findByText(/本体 新增 32/)).toBeVisible();
});

it('过期任务只提供执行编号，明确确认后按最新发布版重分析',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('tasks?')) return reply({...page,items:[{mode:'full',task_id:'task1',total:1,merged:0,blocked:1}]});
    if(url.includes('tasks/task1?') || url.endsWith('runs/old')) return new Response(JSON.stringify({
      code:'A_EVIDENCE_STALE',message:'冻结版本已过期，请重新取证',request_id:'stale',data:null,
    }),{status:409});
    if(url.endsWith('tasks/task1/references')) return reply({items:[
      {synthesis_run_id:'old',version:7,available_actions:['reanalyze']},
      {synthesis_run_id:'queued',version:2,available_actions:[]},
    ]});
    if(url.endsWith('runs/old/reanalyze')){
      writes.push(JSON.parse(String(init.body)));
      return reply({synthesis_run_id:'run1',previous_id:'old'});
    }
    if(url.endsWith('runs/run1')) return reply(run);
    return reply({...page,version:3});
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(screen.getByRole('tab',{name:'迁移任务'}));

  await user.click(await screen.findByRole('button',{name:/全量.*task1/}));
  expect(await screen.findByText('当前无可用恢复操作')).toBeVisible();
  await user.click(button('用最新版重新分析'));
  expect(screen.getByText(/可能重新计费/)).toBeVisible();
  expect(writes).toEqual([]);
  await user.click(button('确认用最新版重新分析'));
  expect(await screen.findByText(/合规订单 · 待核对/)).toBeVisible();
  expect(writes).toEqual([{expected_version:7,idempotency_key:expect.any(String),retry_uncertain:false}]);
});

it('归档或无权时隐藏入口，撤权后不再展示已选范围',async()=>{
  const user=userEvent.setup();
  let reads=0;
  vi.stubGlobal('fetch',async(url:string)=>{
    if(url.endsWith('/platform-sk')){
      reads++;
      return reply({version:2,base_url:'https://private.invalid',bound:true,...readyModels});
    }
    if(url.includes('synthesis-tasks?')) return reply(page);
    return url.endsWith('/preview')?reply(null,403):reply({...page,project_id:'kb',folders:[],status_counts:{all:1},items:[{doc_id:'private',filename:'范围.md'}]});
  });
  const app=render(<ZoneADocumentsPanel project={project}/>);
  expect(screen.queryByRole('tab',{name:'迁移任务'})).toBeNull();
  app.rerender(<ZoneADocumentsPanel project={{...project,status:'archived'}} canMigrate/>);
  expect(screen.queryByRole('tab',{name:'迁移任务'})).toBeNull();
  app.rerender(<ZoneADocumentsPanel project={project} canMigrate platformAdmin/>);
  await user.click(await screen.findByTestId('checkbox-doc-private'));
  await openScope(user);
  await waitFor(()=>expect(button('预览范围')).toBeEnabled());
  await user.click(button('预览范围'));
  expect(await screen.findByText(/文档访问权限已变化/)).toBeVisible();
  await user.keyboard('{Escape}');
  app.rerender(<ZoneADocumentsPanel project={project} canMigrate platformAdmin/>);
  expect(screen.queryByRole('tab',{name:'迁移任务'})).toBeNull();
  expect(screen.queryByText('范围.md')).toBeNull();
  expect(screen.queryByTestId('zone-a-selected-bar')).toBeNull();
  expect(reads).toBe(1);
  expect(screen.queryByLabelText('迁移范围')).toBeNull();
});

it('切项目丢弃旧项目迟到的预览',async()=>{
  const user=userEvent.setup();
  let finish!:(response:Response)=>void;
  let signal:AbortSignal|undefined;
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/preview')){
      signal=init.signal ?? undefined;
      return new Promise<Response>(resolve=>{finish=resolve;});
    }
    return reply(page);
  });
  const app=render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await openScope(user);
  await user.click(button('预览范围'));
  app.rerender(<ZoneADocumentsPanel project={{...project,project_id:'new'}} canMigrate/>);
  expect(signal?.aborted).toBe(true);
  finish(reply(preview));
  await openScope(user);
  expect(screen.queryByText(/release-1/)).toBeNull();
});

it('增量以已完成任务为基准，无变更不创建任务',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('tasks?')) return reply({...page,items:[{mode:'full',task_id:'baseline',total:1,merged:1,blocked:0}]});
    if(init.body){
      writes.push(JSON.parse(String(init.body)));
      return reply({...preview,target_count:0,targets:[]});
    }
    return reply(page);
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await openScope(user);
  await user.selectOptions(screen.getByLabelText('迁移范围'),'incremental');
  expect(button('预览范围')).toBeDisabled();
  await user.click(button('选择基准'));
  await user.click(await screen.findByRole('button',{name:'用作增量基准'}));
  await user.click(button('预览范围'));
  expect(await screen.findByText('没有需要迁移的变更')).toBeVisible();
  expect(screen.queryByText('开始迁移')).toBeNull();
  await user.click(button('选择基准'));
  await user.click(await screen.findByRole('button',{name:'用作增量基准'}));
  expect(screen.queryByText('没有需要迁移的变更')).toBeNull();
  expect(writes).toEqual([{mode:'incremental',baseline_task_id:'baseline'}]);
});

it('按勾选文档或完整目录限定目标，切换范围不混用选择',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/preview')){
      writes.push(JSON.parse(String(init.body)));
      return reply(preview);
    }
    if(url.includes('synthesis-tasks?')) return reply(page);
    return reply({...page,project_id:'kb',status_counts:{all:1},total:1,total_pages:1,
      folders:[{name:'规则',path:'业务/规则',children:[],doc_count:1,matching_count:1}],
      items:[{doc_id:'doc1',filename:'订单.md',folder_path:'业务/规则',migration_status:'synced',latest_version_number:2}]});
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(await screen.findByTestId('select-folder-业务/规则'));
  await user.click(await screen.findByTestId('checkbox-doc-doc1'));
  await openScope(user);
  for(const mode of ['documents','folder']){
    await user.selectOptions(screen.getByLabelText('迁移范围'),mode);
    await user.click(button('预览范围'));
  }
  expect(writes).toEqual([{mode:'selected',doc_ids:['doc1']},{mode:'selected',folder_path:'业务/规则'}]);
});

it('批量迁移在废弃进行中（含切换文档）禁用，且已选文档失效后固定保持 documents 范围而绝不自动扩大为全量',async()=>{
  const user=userEvent.setup();
  let finishDeprecate!:(r:Response)=>void;
  const deprecatePending=new Promise<Response>(done=>{finishDeprecate=done;});
  const doc1={
    project_id:'kb',doc_id:'doc1',folder_path:'业务/规则',filename:'订单.md',title:'订单规则',
    migration_status:'synced',latest_version_number:1,is_deprecated:false,is_frozen:false,
  };
  const doc2={
    project_id:'kb',doc_id:'doc2',folder_path:'业务/规则',filename:'退改.md',title:'退改规则',
    migration_status:'synced',latest_version_number:1,is_deprecated:false,is_frozen:false,
  };
  const makeDetail=(doc:typeof doc1)=>({
    ...doc,
    active_version:{version_id:'v1',version_number:1,content_sha256:'a'.repeat(64),migration_status:'synced'},
    versions:[{version_id:'v1',version_number:1,content_sha256:'a'.repeat(64),migration_status:'synced'}],
    sections:[],mentions:[],verification_diffs:[],lines:[{line_no:1,text:'正文第一行'}],
  });
  vi.stubGlobal('fetch',async(url:string,init?:RequestInit)=>{
    if(url.endsWith('/flags') && init?.method==='PATCH') return deprecatePending;
    if(url.includes('/tree?')) return reply({project_id:'kb',status_counts:{all:2},total:2,total_pages:1,
      folders:[{name:'规则',path:'业务/规则',children:[],doc_count:2,matching_count:2}],
      items:[doc1,doc2]});
    if(url.includes('/doc2')) return reply(makeDetail(doc2));
    if(url.includes('/doc1')) return reply(makeDetail(doc1));
    return reply(page);
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(await screen.findByTestId('checkbox-doc-doc1'));
  await user.click(screen.getByTestId('open-doc-doc1'));
  const deprecateBtn=await screen.findByTestId('btn-toggle-deprecated');
  await user.click(deprecateBtn);
  expect(button('迁移所选文档')).toBeDisabled();
  // Switching to another document while deprecate is still in flight must NOT re-enable batch migrate
  await user.click(screen.getByTestId('open-doc-doc2'));
  expect(await screen.findByRole('heading',{name:'退改规则'})).toBeVisible();
  expect(button('迁移所选文档')).toBeDisabled();
  finishDeprecate(reply({...doc1,is_deprecated:true}));
  await waitFor(()=>expect(button('迁移所选文档')).toBeEnabled());
});

it('从批量入口进入且已选文档被清空时固定保持 documents 范围并禁用预览',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',async()=>reply(page));
  const { rerender } = render(<KnowledgeMigration inline={{dirty:{current:false},startAtScope:true}} projectId="kb" documents={['doc1']} documentPaths={{doc1:'业务/订单.md'}} />);
  expect(screen.getByLabelText('迁移范围')).toHaveValue('documents');
  expect(button('预览范围')).toBeEnabled();
  rerender(<KnowledgeMigration inline={{dirty:{current:false},startAtScope:true}} projectId="kb" documents={[]} documentPaths={{}} />);
  expect(screen.getByLabelText('迁移范围')).toHaveValue('documents');
  expect(button('预览范围')).toBeDisabled();
  expect(screen.getByText('请先在文档列表勾选要迁移的文档。')).toBeVisible();
  expect(user).toBeDefined();
});
