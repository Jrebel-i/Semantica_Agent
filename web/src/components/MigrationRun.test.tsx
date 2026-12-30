import {render, screen, waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach, expect, it, vi} from 'vitest';
import {MigrationRun} from './MigrationRun';
import {MigrationTasks} from './MigrationTasks';

const access={projectId:'kb',onDenied:vi.fn()};
const page={items:[],page:1,page_size:10,total_pages:0,total:0,version:3};
const run={
  project_id:'kb',task_id:'task1',synthesis_run_id:'run1',version:3,target:'GMV',phase:'blocked',
  release_id:'release-1',available_actions:['supplement','keep','reanalyze'],blocker_kind:'conflict',blocker_code:'RULE_CONFLICT',
  blocker_details:{scope:'零售订单'},coverage:{denominator:1,verified:0,merged:0,
    by_status:{CONFLICTED:1},blocked:true},usage:{input_tokens:20,output_tokens:10,batches:2},
  unconfirmed_request_ids:[],review_kind:'conflict',blocker:'业务分歧 · 退款归属日尚未确认',
};

function reply(data:unknown,status=200){
  return new Response(JSON.stringify({code:status===200?'OK':'STALE',message:'范围已变化',request_id:'test',data}),{status});
}

afterEach(()=>{vi.unstubAllGlobals();});

it.each(['queued','pausing','blocked'])('基准过期时只允许服务端提供的恢复操作 %s',async phase=>{
  const user=userEvent.setup();
  const onChange=vi.fn();
  const writes:unknown[]=[];
  const evidence=vi.fn(()=>reply(page));
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('/evidence?')) return evidence();
    if(url.endsWith('/reanalyze')){
      writes.push(JSON.parse(String(init.body)));
      return reply({previous_id:'run1',synthesis_run_id:'new'});
    }
    return reply({...run,phase,baseline_stale:true,available_actions:phase==='blocked'?['reanalyze']:[]});
  });
  render(<MigrationRun id="run1" workbench access={access} onChange={onChange}/>);
  expect(await screen.findByText('基准快照已更新，原执行证据已过期，无法直接留存或补证')).toBeVisible();
  expect(evidence).not.toHaveBeenCalled();
  expect(screen.queryByText('处理方式')).toBeNull();
  const button=screen.queryByRole('button',{name:'用最新版重新分析'});
  if(phase!=='blocked') return expect(button).toBeNull();
  await user.click(button!);
  expect(onChange).toHaveBeenCalledWith('new');
  expect(writes).toEqual([expect.objectContaining({expected_version:3})]);
});

it.each([401,403,404,409])('刷新执行返回 %i 时清除元数据和证据',async status=>{
  let rejected=false;
  vi.stubGlobal('fetch',async(url:string)=>url.includes('/evidence?')?reply(page):rejected?reply(null,status):reply(run));
  render(<MigrationRun id="run1" access={access} onChange={vi.fn()}/>);
  await screen.findByText('零售订单');
  rejected=true;
  await userEvent.click(screen.getByText('刷新执行'));
  await waitFor(()=>expect(screen.queryByText('零售订单')).toBeNull());
  expect(screen.queryByText(/证据状态/)).toBeNull();
});

it.each(['uncertain_requests','unconfirmed_request_ids'])('基准过期后卸载证据，确认 %s 才重试',async key=>{
  let stale=false;
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('/evidence?')) return reply(page);
    if(url.endsWith('/reanalyze')){
      writes.push(JSON.parse(String(init.body)));
      return reply({previous_id:'run1',synthesis_run_id:'new'});
    }
    return reply({...run,baseline_stale:stale,[key]:['req-7']});
  });
  render(<MigrationRun id="run1" access={access} onChange={vi.fn()}/>);
  await screen.findByText(/证据状态/);
  stale=true;
  await userEvent.click(screen.getByText('刷新执行'));
  await screen.findByText(/基准快照已更新/);
  expect(screen.queryByText(/证据状态/)).toBeNull();
  await userEvent.click(screen.getByText('用最新版重新分析'));
  expect(await screen.findByText('req-7')).toBeVisible();
  const submit=screen.getByText('确认用最新版重新分析');
  expect(submit).toBeDisabled();
  expect(writes).toEqual([]);
  await userEvent.click(screen.getByRole('checkbox'));
  await userEvent.click(submit);
  expect(writes).toEqual([expect.objectContaining({retry_uncertain:true})]);
});

it('刷新后按冻结回执展示三模型、票数与自动审批阻断，不泄露路由',async()=>{
  const verification_receipt={protocol:'verify-v3',rules_version:'semantic-v15',primary_model:'reasoner#private',
    verifier_1_model:'first',verifier_2_model:'second',escalation_model:'expert',stage1_status:'verified_dual',stage2_status:'pending',
    verifier_1_passed:3,verifier_1_total:4,verifier_2_passed:2,verifier_2_total:5,auto_approval_eligible:false,
    auto_approval_blockers:['存在人工补证或排除记录','平台当前要求全人工审批']};
  vi.stubGlobal('fetch',async(url:string)=>reply(url.includes('/evidence?')?page:{...run,verification_receipt}));
  render(<MigrationRun id="run1" access={access} onChange={vi.fn()}/>);
  const record=await screen.findByRole('region',{name:'冻结核验回执'});
  for(const text of ['verify-v3','semantic-v15','reasoner','first','second','expert','双核验通过','待执行','核验 1: 3/4','核验 2: 2/5',...verification_receipt.auto_approval_blockers]) expect(record).toHaveTextContent(text);
  expect(record).not.toHaveTextContent('private');
  verification_receipt.stage2_status='incomplete';
  await userEvent.click(screen.getByText('刷新执行'));
  expect(await screen.findByText('核验未完成')).toBeVisible();
  expect(record).toHaveTextContent('存在人工补证或排除记录');
});

it('历史核验状态未知时不展示通过或零票，保留缺失原因',async()=>{
  const verification_receipt={stage1_status:'unknown',stage2_status:'unknown',verifier_1_total:0,verifier_1_passed:0,
    verifier_2_total:0,verifier_2_passed:0,auto_approval_blockers:['历史执行记录缺失，无法核实三模型回执']};
  vi.stubGlobal('fetch',async(url:string)=>reply(url.includes('/evidence?')?page:{...run,verification_receipt}));
  render(<MigrationRun id="run1" access={access} onChange={vi.fn()}/>);
  const record=await screen.findByRole('region',{name:'冻结核验回执'});
  expect(record).toHaveTextContent('历史记录未知');
  expect(record).toHaveTextContent('历史执行记录缺失，无法核实三模型回执');
  expect(record).not.toHaveTextContent(/双核验通过|0\/0/);
});

it('补证前先确认未核对请求，刷新后重新确认',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/review')){
      writes.push(JSON.parse(String(init.body)));
      return reply({synthesis_run_id:'run1',version:4});
    }
    return reply(url.includes('/evidence?')?page:{...run,unconfirmed_request_ids:['req-9']});
  });
  render(<MigrationRun id="run1" workbench access={access} onChange={vi.fn()}/>);
  await user.type(await screen.findByLabelText('补充依据'),'按退款完成日归属');
  const submit=screen.getByText('提交补证并重新分析');
  expect(submit).toBeDisabled();
  await user.click(screen.getByRole('checkbox'));
  expect(submit).toBeEnabled();
  await user.click(screen.getByText('刷新执行'));
  expect(submit).toBeDisabled();
  await user.click(screen.getByRole('checkbox'));
  await user.click(submit);
  expect(writes).toEqual([expect.objectContaining({decision:'supplement',retry_uncertain:true})]);
});

it('仅允许沿用时保留失败的理由并关联错误',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',async(url:string)=>url.endsWith('/review')?reply(null,500):
    reply(url.includes('/evidence?')?page:{...run,available_actions:['keep'],review_kind:null}));
  render(<MigrationRun id="run1" workbench access={access} onChange={vi.fn()}/>);
  const input=await screen.findByLabelText('沿用现状的理由');
  expect(screen.queryByLabelText('补充依据并重新核对')).toBeNull();
  await user.type(input,'  继续按支付日  ');
  await user.click(screen.getByRole('button',{name:'确认沿用现状'}));
  await waitFor(()=>expect(input).toHaveAccessibleDescription(/请求失败/));
  expect(input).toHaveValue('  继续按支付日  ');
});

it('提交失败和补证重审以刷新后的执行记录为准',async()=>{
  const detail={...run,review_kind:null,phase:'merged',outcome:'pending_review',proposal_id:'p',revision:2,
    available_actions:[],review_history:[{version:2,decision:'supplement',created_at:'2026-01-01',user_id:'审校人',reason:'补入退款日'}]};
  vi.stubGlobal('fetch',async(url:string)=>reply(url.includes('/evidence?')?page:detail));
  render(<MigrationRun id="run1" access={access} onChange={vi.fn()}/>);
  expect(await screen.findByText(/补证后需人工重审/)).toBeVisible();
  detail.outcome='commit_failed';
  await userEvent.click(screen.getByText('刷新执行'));
  expect(await screen.findByText(/先核对提交回执/)).toBeVisible();
  expect(screen.queryByText(/补证后需人工重审/)).toBeNull();
  expect(screen.getByRole('link',{name:/核对审校提案/})).toHaveAttribute('href','/p/kb/distillation/all?proposal=p');
});

it('执行标题按结构化阻断类型显示，忽略旧说明的业务分歧前缀',async()=>{
  vi.stubGlobal('fetch',async(url:string)=>reply(url.includes('/evidence?')?page:{...run,review_kind:null,blocker_kind:'technical'}));
  render(<MigrationRun id="run1" access={access} onChange={vi.fn()}/>);
  expect(await screen.findByRole('heading',{name:'GMV · 技术故障'})).toBeVisible();
});

it('从迁移历史用原执行编号定位无文件待办',async()=>{
  vi.stubGlobal('fetch', async()=>reply({...page,items:[run],total:1}));
  render(<MigrationTasks access={access} initial="task1" back={vi.fn()}/>);
  expect(await screen.findByRole('link',{name:'在演进工作台查看GMV · 待裁决'}))
    .toHaveAttribute('href','/p/kb/distillation/all?migration=run1');
});

it('版本冲突保留补证，再核对后提交原执行并刷新待办',async()=>{
  const user=userEvent.setup();
  const onResolved=vi.fn();
  const writes:unknown[]=[];
  let version=3;
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('/evidence?')) return reply({...page,version});
    if(url.endsWith('/review')){
      writes.push(JSON.parse(String(init.body)));
      version++;
      return version===4?reply(null,409):reply({synthesis_run_id:'run1',version,phase:'queued'});
    }
    return reply(version===5?{...run,version,phase:'queued',available_actions:['pause','cancel'],review_kind:null,blocker:null,blocker_kind:null}:{...run,version});
  });
  render(<MigrationRun id="run1" workbench access={access} onChange={vi.fn()} onResolved={onResolved}/>);
  const input=await screen.findByLabelText('补充依据');
  const send=screen.getByRole('button',{name:'提交补证并重新分析'});
  expect(screen.getByText('RULE_CONFLICT')).toBeVisible();
  expect(screen.getByText('零售订单')).toBeVisible();
  expect(screen.queryByRole('button',{name:/继续原任务|取消执行/})).toBeNull();
  await user.type(input,'按退款完成日归属');
  await user.click(send);
  expect(await screen.findByText(/版本或范围已变化/)).toBeVisible();
  expect(input).toHaveValue('按退款完成日归属');
  expect(onResolved).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button',{name:'刷新执行'}));
  await waitFor(()=>expect(send).toBeEnabled());
  await user.click(send);
  await waitFor(()=>expect(onResolved).toHaveBeenCalledTimes(1));
  expect(writes).toEqual([3,4].map(expected_version=>({
    expected_version,decision:'supplement',reason:'按退款完成日归属',idempotency_key:expect.any(String),
  })));
});

it('沿用现状要求理由并展示回执',async()=>{
  const user=userEvent.setup();
  let kept=false;
  const reason='退款时间未确认，沿用原支付日';
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('/evidence?')) return reply({...page,version:kept?4:3});
    if(url.endsWith('/review')){
      expect(JSON.parse(String(init.body))).toMatchObject({decision:'keep',reason,expected_version:3});
      kept=true;
      return reply({synthesis_run_id:'run1',version:4,phase:'kept'});
    }
    return reply(kept?{...run,version:4,phase:'kept',available_actions:[],review_kind:null,blocker:null,blocker_kind:null,
      review_history:[{decision:'keep',reason,user_id:'reviewer',created_at:'2026-01-01',version:4}]}:run);
  });
  render(<MigrationRun id="run1" workbench access={access} onChange={vi.fn()}/>);
  await user.click(await screen.findByLabelText('沿用现状'));
  const send=screen.getByRole('button',{name:'确认沿用现状'});
  const field=screen.getByLabelText('沿用现状的理由');
  await user.type(field,'   ');
  await user.click(send);
  expect(field).toHaveAccessibleDescription(/请填写/);
  expect(kept).toBe(false);
  await user.type(field,reason);
  await user.click(send);
  expect(await screen.findByText(reason)).toBeVisible();
  expect(screen.queryByRole('button',{name:'确认沿用现状'})).toBeNull();
});

it('按陈述展示去向，区分隔离来源、补充专题和待绑定指标',async()=>{
  const coverage={...run.coverage,required_statements:6,routed_statements:5,quarantined_count:1,
    quarantined_statements:1,denominator:3,merged:2,verified:2,by_status:{MERGED:2,QUARANTINED:1},
    destinations:{concept:1,metric:1,topic:1,pending_metrics:2},blocked:false};
  const detail={...run,coverage,phase:'merged',outcome:'pending_review',review_kind:null,
    blocker_kind:null,blocker_code:null,blocker:null,blocker_details:null,available_actions:[],proposal_id:'p',revision:2};
  vi.stubGlobal('fetch',async(url:string)=>reply(url.includes('/evidence?')?page:detail));
  render(<MigrationRun id="run1" access={access} onChange={vi.fn()}/>);
  const routes=await screen.findByRole('region',{name:'陈述去向'});
  for(const label of ['本体概念 1 条','正式指标候选 1 条','专题段落 1 条','待绑定，不能取数 2 条','已隔离 1 处 · 1 条陈述'])
    expect(routes).toHaveTextContent(label);
  expect(routes).toHaveTextContent(/核对.*映射/);
  expect(routes).toHaveTextContent(/人工审校/);
  expect(routes).not.toHaveTextContent(/映射 [0-9]/);
});

it('阻断详情仅展示已知诊断，隐藏内部地址与嵌套信息',async()=>{
  const detail={...run,blocker_details:{codes:['DEPENDENCY_BLOCKED','https://private.invalid'],raw:{secret:'private-value'}}};
  vi.stubGlobal('fetch',async(url:string)=>reply(url.includes('/evidence?')?page:detail));
  render(<MigrationRun id="run1" access={access} onChange={vi.fn()}/>);
  expect(await screen.findByText('DEPENDENCY_BLOCKED')).toBeVisible();
  expect(document.body).not.toHaveTextContent(/private/);
});
