import {act, cleanup, render, screen} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach, expect, it, vi} from 'vitest';
import type {components} from '../api/schema.generated';
import {DistillationReviewPanel} from './DistillationReviewPanel';
import {FeedbackPanel, RECEIPT_STATUS_LABELS} from './FeedbackPanel';
import {ReviewWorkspace} from './ReviewBatch';

const project = {project_id:'proj_dw',type:'warehouse',status:'active'} as components['schemas']['ProjectItem'];
const gap:components['schemas']['FeedbackItem'] = {
  channel:'gaps',source_kind:'',requires_manual_review:false,item_id:'g1',content_version:1,budget_epoch:0,question:'有效订单如何计算',reason:'信息不全',expected_definition:'',
  target_entity_ref:'',release_id:'v2',expert_hint:'',status:'BUDGET_EXHAUSTED',created_at:'2026-12-14T10:00:00Z',
  missing_concepts:['有效订单'],searched_scope:['订单口径'],candidate_b_tables:['orders'],
  budget:{model:'local-gen',version:'4'.repeat(64),window:32000,input_limit:26904,output_reserve:4096,
    input_tokens:9200,output_tokens:4600,unknown:1,rounds:4,calls:10,elapsed_ms:78000},
  evidence_refs:['v2#orders'],remaining:['缺少日期'],proposal_id:null,trigger_count:4,rounds:4,calls:10,elapsed_ms:78000,
};
function reply(data:unknown,status=200){
  return new Response(JSON.stringify({data,code:status===200?'OK':'ERROR',message:'test',request_id:'r'}),{status});
}
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it.each([
  ['correction','mcp_correction','MCP 纠错',null,null,'线上订单','线上订单'],
  ['gaps','mcp_supplement','MCP 知识补充','business_rule','业务规则',{地区:'华东',渠道:'线上'},'地区：华东、渠道：线上'],
  ['gaps','mcp_supplement','MCP 知识补充','metric','指标口径','全渠道','全渠道'],
] as const)('展示外部 MCP %s 来源与建议详情',async(channel,source_kind,source,contribution_kind,kind,scope,scopeText)=>{
  const user=userEvent.setup();
  const row={...gap,channel,source_kind,contribution_kind,requires_manual_review:true,domain_key:'订单域',scope,
    effective_from:'2026-01-01',effective_to:'2026-12-31'};
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>reply(path.endsWith('/g1')?row:{items:[row],total:1})));
  render(<DistillationReviewPanel project={project} subView={channel}/>);
  const card=await screen.findByRole('button',{name:/有效订单如何计算/});
  expect(card).toHaveTextContent(source);
  expect(card).toHaveTextContent('强制人工审校');
  await user.click(card);
  const detail=await screen.findByRole('article');
  for(const text of [source,...(kind?[kind]:[]),'强制人工审校','订单域',scopeText,row.effective_from,row.effective_to]) {
    expect(detail).toHaveTextContent(text);
  }
});

it('loads gap evidence and retries once with a hint, keeping evidence on failure',async()=>{
  const user = userEvent.setup();
  const base='/api/v1/distillation/proj_dw/gaps/items';
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(path===base+'?keyword=&status=&offset=0&limit=20') return reply({items:[gap],total:1});
    if(path===base+'/g1') return reply(gap);
    if(path===base+'/g1/retry' && init.method==='POST'){
      writes.push(JSON.parse(String(init.body)));
      return writes.length===1?reply(null,503):reply({...gap,status:'open',trigger_count:5});
    }
    return reply(null,404);
  }));
  render(<DistillationReviewPanel canRetryFeedback project={project} subView="gaps"/>);
  await user.click(await screen.findByRole('button',{name:/有效订单如何计算/}));
  expect(await screen.findByText('有效订单')).toBeVisible();
  await user.click(screen.getByText('查看证据与补证预算'));
  for(const value of ['订单口径','orders','缺少日期','v2#orders']) expect(screen.getByText(value)).toBeVisible();
  expect(screen.getByText(/local-gen/)).toHaveTextContent('单轮输入上限 26904')
  expect(screen.getByText(/累计输入 9200/)).toHaveTextContent('累计输出 4600')
  expect(screen.getByText(/1 次用量待核对/)).toBeVisible()
  const hint=screen.getByLabelText('专家提示');
  await user.type(hint,' 排除退票 ');
  const retry=screen.getByRole('button',{name:'重试生成初稿'});
  await user.click(retry);
  expect(await screen.findByRole('alert')).toHaveTextContent('重试');
  expect(hint).toHaveValue(' 排除退票 ');
  expect(screen.getByText('v2#orders')).toBeVisible();
  await user.dblClick(retry);
  expect(await screen.findByText('触发 5 次')).toBeVisible();
  expect(screen.queryByLabelText('专家提示')).toBeNull();
  expect(writes).toEqual([{expert_hint:'排除退票'},{expert_hint:'排除退票'}]);
});

it('filters corrections and opens only the linked revision, preserving it until filters clear the detail',async()=>{
  const user=userEvent.setup();
  const row={...gap,channel:'correction',status:'CONFLICTED',reason:'未考虑退票',
    expected_definition:'排除退票',alternatives:['包括退票'],proposal_id:'p1'};
  const paths:string[]=[];
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>{
    paths.push(path);
    if(path.endsWith('/correction/items/g1')) return reply(row);
    if(path.endsWith('/proj_dw/items/p1')) return reply({
      project_id:'proj_dw',source:'correction',proposal_id:'p1',title:'候选订单口径',status:'pending_review',
      current_revision:1,manifest_sha256:'abc',base_commits:{},file_count:0,files:[],file_paths:[],
      revisions:[],decisions:[],field_pairs:[],evidence_refs:[],affected_metrics:[],ambiguous_candidates:[],
    });
    if(path.includes('/correction/items?keyword=empty&status=CONFLICTED&offset=0&limit=20')) return reply({items:[],total:0});
    if(path.includes('/correction/items?')) return reply({items:[row],total:1});
    return reply(null,404);
  }));
  render(<DistillationReviewPanel project={{...project,type:'knowledge_only'}} subView="correction"/>);
  await user.selectOptions(screen.getByLabelText('验证状态'),'CONFLICTED');
  await user.click(await screen.findByRole('button',{name:/有效订单如何计算/}));
  expect(await screen.findByText('包括退票')).toBeVisible();
  expect(screen.getByText('排除退票')).toBeVisible();
  expect(screen.getByText('未考虑退票')).toBeVisible();
  expect(screen.queryByText('orders')).toBeNull();
  expect(screen.queryByLabelText('专家提示')).toBeNull();
  expect(paths.some(path=>path.includes('/proj_dw/items'))).toBe(false);
  await user.click(screen.getByText('查看候选定义与修订'));
  const title=await screen.findByText('候选订单口径');
  expect(title).toBeVisible();
  const wide=screen.getByRole('button',{name:'宽屏编辑'});
  wide.focus();
  await user.keyboard('{Enter}');
  expect(screen.getByRole('button',{name:'返回问题详情'})).toHaveFocus();
  expect(screen.getByLabelText('问题或编号')).not.toBeVisible();
  expect(title).toBeVisible();
  await user.keyboard('{Enter}');
  expect(wide).toHaveFocus();
  expect(screen.getByLabelText('问题或编号')).toBeVisible();
  await user.click(screen.getByText('收起候选定义与修订'));
  expect(title).toBeInTheDocument();
  expect(title).not.toBeVisible();
  await user.click(screen.getByText('查看候选定义与修订'));
  expect(paths.filter(path=>path.includes('/proj_dw/items'))).toEqual(['/api/v1/distillation/proj_dw/items/p1']);
  await user.type(screen.getByLabelText('问题或编号'),'empty{Enter}');
  expect(await screen.findByText('没有符合条件的问题。')).toBeVisible();
  expect(screen.queryByText('包括退票')).toBeNull();
  expect(screen.queryByText('候选订单口径')).toBeNull();
});

it('clears all sources and evidence when retry loses project permission',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>{
    if(path.endsWith('/retry')) return reply(null,403);
    if(path.endsWith('/g1')) return reply(gap);
    return reply({items:[gap],total:1});
  }));
  render(<DistillationReviewPanel canRetryFeedback project={project} subView="gaps"/>);
  await user.click(await screen.findByRole('button',{name:/有效订单如何计算/}));
  await user.type(await screen.findByLabelText('专家提示'),'核对出票时间');
  await user.click(await screen.findByText('重试生成初稿'));
  expect(await screen.findByRole('alert')).toHaveTextContent(/无权.*code ERROR.*request_id r/);
  expect(screen.queryByText('有效订单如何计算')).toBeNull();
  expect(screen.queryByText('v2#orders')).toBeNull();
});

it('ignores a late gap detail after switching projects',async()=>{
  const user=userEvent.setup();
  let finish!:(reply:Response)=>void;
  const waiting=new Promise<Response>(resolve=>{finish=resolve;});
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>{
    if(path.endsWith('/g1')) return waiting;
    if(path.includes('/other/')) return reply({items:[],total:0});
    return reply({items:[gap],total:1});
  }));
  const view=render(<DistillationReviewPanel canRetryFeedback project={project} subView="gaps"/>);
  await user.click(await screen.findByRole('button',{name:/有效订单如何计算/}));
  view.rerender(<DistillationReviewPanel project={{...project,project_id:'other'}} subView="gaps"/>);
  expect(await screen.findByText('没有符合条件的问题。')).toBeVisible();
  await act(async()=>finish(reply(gap)));
  expect(screen.queryByText('有效订单如何计算')).toBeNull();
  expect(screen.queryByText('v2#orders')).toBeNull();
});

it('在详情旁保持选中反馈与筛选条件，保留键盘操作并限制无权限重试',async()=>{
  const user=userEvent.setup();
  const detail={...gap,evidence_items:[
    {source_type:'zone_a',doc_id:'doc-2',target_ref:'订单',version_id:'version-3',start_line:9,end_line:11,excerpt:'按支付完成时间计算'},
    {source_type:'zone_b',target_ref:'restricted',excerpt:'内部表结构'},
  ]};
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>reply(path.endsWith('/g1')?detail:{items:[gap],total:1})));
  render(<DistillationReviewPanel project={{...project,type:'knowledge_only'}} subView="gaps"/>);
  await user.type(screen.getByLabelText('问题或编号'),'订单{Enter}');
  const trigger=await screen.findByRole('button',{name:/有效订单如何计算/});
  await user.click(trigger);
  await user.click(await screen.findByText('查看证据与补证预算'));
  expect(screen.getByText('按支付完成时间计算')).toBeVisible();
  expect(screen.getByText(/doc-2/)).toHaveTextContent('version-3 · L9–L11');
  expect(screen.queryByText('内部表结构')).toBeNull();
  expect(screen.queryByText('重试生成初稿')).toBeNull();
  expect(trigger).toBeVisible();
  expect(trigger).toHaveAttribute('aria-pressed','true');
  trigger.focus();
  await user.keyboard('{Enter}');
  expect(trigger).toHaveFocus();
  expect(screen.getByText('按支付完成时间计算')).toBeVisible();
  expect(screen.getByLabelText('问题或编号')).toHaveValue('订单');
});

it('从事项直接打开待分诊缺口，须有补充口径才能起草且不会自动批准',async()=>{
  const user=userEvent.setup();
  const row={...gap,status:'pending_triage',job_id:null,source_kind:'mcp_gap',requires_manual_review:true};
  const url='/api/v1/distillation/proj_dw/gaps/items/g1';
  const writes:unknown[]=[];
  const onDone=vi.fn();
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(path===url) return reply(row);
    if(path===url+'/retry' && init.method==='POST'){
      writes.push(JSON.parse(String(init.body)));
      return writes.length===1?reply(null,500):reply({...row,status:'open'});
    }
    return reply(null,404);
  }));
  render(<ReviewWorkspace projectId={project.project_id} canReadBuilds canAlign onUnauthorized={undefined}>
    <FeedbackPanel project={project} channel="gaps" initialItemId="g1" canRetry onDone={onDone}/>
  </ReviewWorkspace>);
  expect(await screen.findByText('待管理员分诊')).toBeVisible();
  expect(screen.queryByLabelText('问题或编号')).toBeNull();
  const field=screen.getByLabelText('补充业务口径或依据');
  const submit=screen.getByRole('button',{name:'确认缺口并生成初稿'});
  expect(screen.getByText('专家提示补证')).toBeVisible();
  expect(field).toBeRequired();
  await user.type(field,'   ');
  await user.click(submit);
  expect(await screen.findByRole('alert')).toHaveTextContent('请填写专家提示');
  expect(writes).toEqual([]);
  await user.type(field,'只统计已支付订单{Enter}按支付日归属');
  await user.click(submit);
  const alert=await screen.findByRole('alert');
  expect(alert).toHaveTextContent(/code.*ERROR.*request_id.*r/);
  expect(field).toHaveValue('   只统计已支付订单\n按支付日归属');
  expect(onDone).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button',{name:'重试生成初稿'}));
  expect(await screen.findByText('正在等待初稿，请稍后刷新。')).toBeVisible();
  expect(onDone).toHaveBeenCalledTimes(1);
  expect(writes).toEqual(Array(2).fill({expert_hint:'只统计已支付订单\n按支付日归属'}));
});

it.each([
  ['adopted_effective','已采纳生效'],['topic_updated','专题已更新'],['rolled_back','已随发布回滚'],
  ['superseded','已被后续版本替代'],['not_adopted','未采纳'],['in_review','审校中'],['submitted','已提交'],
] as const)('本人回执状态 %s 显示为 %s',(status,label)=>{
  expect(RECEIPT_STATUS_LABELS[status]).toBe(label);
});

it('对话渠道标明用户纠错来源',async()=>{
  const row={...gap,channel:'conversation',source_kind:'correction'};
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>reply(path.endsWith('/scans')?[]:{items:[row],total:1})));
  render(<DistillationReviewPanel project={project} subView="conversation"/>);
  expect(await screen.findByRole('button',{name:/有效订单如何计算/})).toHaveTextContent('用户纠错');
});

it('共享反馈的核验结果不能证明本人建议已采纳',async()=>{
  const row={...gap,status:'RESOLVED',source_kind:'mcp_supplement'};
  vi.stubGlobal('fetch',vi.fn(async()=>reply({items:[row],total:1})));
  render(<DistillationReviewPanel project={project} subView="gaps"/>);
  const card=await screen.findByRole('button',{name:/有效订单如何计算/});
  expect(card).toHaveTextContent('已完成核验');
  expect(card).toHaveTextContent('需本人核验');
  expect(card).not.toHaveTextContent(/个人回执|已采纳生效/);
});

it('按来源筛选用户主动补充，沿用原建议且不需要重复输入',async()=>{
  const user=userEvent.setup();
  const row={...gap,source_kind:'mcp_supplement',status:'open',expected_definition:'以支付日为准'};
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>{
    if(path.endsWith('/g1')) return reply(row);
    const params=new URL(path,'http://localhost').searchParams;
    return reply(params.get('source_kind')==='mcp_supplement'?{items:[row],total:1}:{items:[],total:0});
  }));
  render(<DistillationReviewPanel canRetryFeedback project={project} subView="gaps"/>);
  await user.selectOptions(screen.getByLabelText('反馈来源'),'mcp_supplement');
  await user.click(await screen.findByRole('button',{name:/有效订单如何计算/}));
  expect(await screen.findByText('以支付日为准')).toBeVisible();
  expect(screen.queryByLabelText('补充业务口径或依据')).toBeNull();
});

it('关闭缺口沿用现有知识，核验完成的草稿仍需查看提案确认发布状态',async()=>{
  const user=userEvent.setup();
  const closed={...gap,status:'closed',source_kind:'mcp_gap',remaining:[]};
  const draft={...gap,status:'RESOLVED',source_kind:'mcp_supplement',question:'订单定义补充',item_id:'g2',proposal_id:'p2'};
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>reply(path.endsWith('/g1')?closed:{items:[closed,draft],total:2})));
  render(<DistillationReviewPanel canRetryFeedback project={project} subView="gaps"/>);
  const card=await screen.findByRole('button',{name:/订单定义补充/});
  expect(card).toHaveTextContent('已完成核验');
  expect(card).toHaveTextContent('已有提案');
  expect(card).not.toHaveTextContent('已生效');
  await user.click(screen.getByRole('button',{name:/有效订单如何计算/}));
  expect(await screen.findByText('该缺口已关闭，沿用现有知识。')).toBeVisible();
  expect(screen.queryByText('重试生成初稿')).toBeNull();
});
