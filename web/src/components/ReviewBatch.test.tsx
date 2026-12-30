import { openSource } from '../test/reviewFixtures';
import {fireEvent,render,screen,within,waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach,expect,it,vi} from 'vitest';
import type {components} from '../api/schema.generated';
import {DistillationReviewPanel} from './DistillationReviewPanel';
import {ReviewWorkspace, useReview} from './ReviewBatch';

const project={project_id:'dw',type:'warehouse',status:'active',name:'甲'} as components['schemas']['ProjectItem'];
it('撤权时清空提案队列、线索和反馈的筛选缓存',()=>{
  let workspace!: ReturnType<typeof useReview>;
  function Consumer(){
    workspace=useReview();
    return <button onClick={workspace.deny}>模拟撤权</button>;
  }
  render(<ReviewWorkspace projectId="dw" canAlign canReadBuilds onUnauthorized={undefined}><Consumer/></ReviewWorkspace>);
  workspace.queues.set('all',{tab:'all',page:1,search:'敏感口径',layer:'',sourceFilter:'',statusFilter:'',id:'a'});
  workspace.inboxFilters.set('all',{keyword:'受限线索'});
  workspace.filters.set('gaps',{keyword:'受限问题',status:'',offset:0});
  fireEvent.click(screen.getByText('模拟撤权'));
  expect(screen.getByRole('alert')).toHaveTextContent('无权访问');
  for(const cache of [workspace.queues,workspace.inboxFilters,workspace.filters]) expect(cache.size).toBe(0);
});

const root='/api/v1/distillation/dw/';
function proposal(id:string,source='manual',rev=1){
  return {project_id:'dw',source,proposal_id:id,title:'定义 '+id,status:'pending_review',
    current_revision:rev,manifest_sha256:id+'manifest'+rev,evidence_sha256:id+'anchors'+rev,base_commits:{},file_count:1,
    files:[{file_path:'ontology/'+id+'.ontology.yaml',operation:'update',content_sha256:'sha',yaml_content:'name: '+id+rev,
      structured_doc:{},diff_text:'+ name: '+id+rev}],file_paths:['ontology/'+id+'.ontology.yaml'],
    revisions:[],decisions:[],field_pairs:[],evidence_refs:['doc:1'],affected_metrics:[],ambiguous_candidates:[]};
}
function reply(data:unknown,status=200){
  return new Response(JSON.stringify({code:status===200?'OK':'ERROR',data,message:'test',request_id:'r'}),{status});
}
async function start(handler:(path:string,body:unknown)=>Response|Promise<Response>,channel='review',props={}){
  vi.stubGlobal('fetch',vi.fn(async(path:string,init?:RequestInit)=>{
    if(path.startsWith(root+'inbox')) return reply(null,404);
    const body=init?.body?JSON.parse(String(init.body)):null;
    if(path===root+'batch-decision/preview'){
      const rows=(body as components['schemas']['BatchRequest']).items.map(item=>({proposal_id:item.proposal_id,
        revision:item.expected_revision,manifest_sha256:item.expected_manifest_sha256,evidence_sha256:item.expected_evidence_sha256}));
      return reply({preview_digest:'signature',expires_at:Math.ceil(Date.now()/1000)+300,mergeable_groups:body.delivery_mode==='none'?[]:[{members:rows}],
        reject_items:body.delivery_mode==='none'?rows:[],standalone_evidence_only:[],requires_disclosure:[],blocked_items:[],conflict_items:[]});
    }
    return handler(path.startsWith(root)?path.slice(root.length):path,body);
  }));
  const view=(subView:string)=><DistillationReviewPanel project={project} subView={subView} canRetryFeedback {...props}/>;
  const app=render(view(channel));
  const user=userEvent.setup();
  if(channel!=='gaps' && !(channel==='alignment' && 'canAlign' in props && props.canAlign)){
    const [first]=await screen.findAllByTestId(/^distill-item-/);
    await user.click(first);
  }
  return {user,visit:(subView:string)=>app.rerender(view(subView))};
}
async function checkFiles(user:ReturnType<typeof userEvent.setup>){
  const approve=await screen.findByTestId('btn-distill-approve');
  if(approve.hasAttribute('disabled') && !screen.queryByText('逐文件核对')){
    await user.click(screen.getByLabelText('更多工具'));
    await user.click(screen.getByText('批量审校模式'));
  }
  await user.click(approve.hasAttribute('disabled')?screen.getByText('逐文件核对'):approve);
  const checkPanel=within(screen.getByTestId('inline-final-check'));
  for(const check of checkPanel.queryAllByRole('checkbox')) await user.click(check);
}
async function joinBatch(user:ReturnType<typeof userEvent.setup>){
  await checkFiles(user);
  await user.click(screen.getByText('加入批量审校'));
}
async function expandTools(user:ReturnType<typeof userEvent.setup>){
  const summary=await screen.findByText('修订辅助工具');
  if(!summary.closest('details')?.open) await user.click(summary);
}
async function editSource(){
  await screen.findByText('直接编辑源码');
  openSource('ontology/a.ontology.yaml');
}
afterEach(()=>{vi.unstubAllGlobals();});

it.each(['correction','gaps','conversation','coldstart','b_zone_alignment','migration'])('从 %s 的审校稿按修订读取预算、分流与续扫进度',async source=>{
  const row=proposal('linked',source,2);
  const {user}=await start(path=>{
    if(path.startsWith('items?')) return reply({items:[row],total:1});
    if(path==='items/linked') return reply(row);
    if(path==='synthesis-reviews/linked?expected_revision=2&page=1') return reply({version:2,page:1,total:1,total_pages:1,
      runs:[{project_id:'dw',source,proposal_id:'linked',revision:2,release_id:'r1',version:4,synthesis_run_id:'run1',target:'订单',phase:'blocked',blocker_kind:'technical',blocker:'第七批待续扫',
        coverage:{denominator:7,merged:0,verified:6,required_statements:7,routed_statements:1,by_status:{PENDING:1}},
        usage:{batches:6,input_tokens:120,input_limit:500,output_tokens:50,output_limit:200}}],
      items:[{fingerprint:'f',anchor:{doc_id:'流程',version_id:'v1',start_line:1,end_line:2},status:'MERGED',rules:[{fingerprint:'s',destination:'skip',reason:'签名页无业务内容'}]}]});
    return reply(null);
  },'review',{canAlign:true});
  await expandTools(user);await user.click(await screen.findByRole('button',{name:'核对迁移去向与出处'}));
  expect(await screen.findByText('签名页无业务内容')).toBeVisible();
  expect(screen.getByText(/已用 6 批.*120\/500/)).toBeVisible();
  expect(screen.getByText('技术故障')).toBeVisible();
  expect(screen.getByText('第七批待续扫')).toBeVisible();
  expect(screen.getByText(/核实 6.*未读 1/)).toBeVisible();
});

it('审校迁移条件时可从当前修订段落跳到对应文件差异',async()=>{
  const path='knowledge/air/crv.md';
  const base=proposal('linked','migration',2);
  const row={...base,file_paths:[path],files:[{...base.files[0],layer:'knowledge',file_path:path,yaml_content:'# 差价\n第一段\n\n第二段说明'}]};
  const {user}=await start(url=>{
    if(url.startsWith('items?')) return reply({items:[row],total:1});
    if(url==='items/linked') return reply(row);
    if(url==='synthesis-reviews/linked?expected_revision=2&page=1') return reply({version:2,page:1,total:1,total_pages:1,
      items:[{fingerprint:'f',anchor:{doc_id:'流程',version_id:'v1',start_line:1,end_line:2},status:'MERGED',rules:[{
        fingerprint:'s',destination:'metric',reason:'核对差价',filter_facts:[{fact_id:'amount',purpose_label:'业务筛选',public_text:'金额限制',topic_paragraph:'knowledge:air__crv#p2'}],
      }]}]});
    return reply(null);
  },'review',{canAlign:true});
  await expandTools(user);
  await user.click(await screen.findByRole('button',{name:'核对迁移去向与出处'}));
  const link=await screen.findByRole('link',{name:'knowledge:air__crv#p2'});
  const preview=document.getElementById(link.getAttribute('href')!.slice(1))!;
  expect(preview).toHaveTextContent('第二段说明');
  await user.click(within(preview).getByRole('button',{name:/查看文件差异/}));
  expect(screen.getByRole('region',{name:path})).toHaveFocus();
});

it('只变更证据时沿用原提交，排队不等于已生效',async()=>{
  const row={...proposal('evidence'),status:'approved',commit_status:'evidence_only',
    impact_summary:{evidence_only:true,evidence_changes:[{entity_ref:'metric:gmv',previous_revision:1,removed:['旧依据'],added:['新依据']}]},
    delivery:{state:'queued',current_release:'旧发布',effective:false,job_id:'job'}};
  const {user}=await start(path=>reply(path.startsWith('items?')?{items:[row],total:1}:row));
  await user.click(await screen.findByText('交付详情'));expect(screen.getByText(/交付进度 · 构建已排队/)).toBeVisible();
  expect(screen.getByText(/新增依据 · 新依据/)).toBeVisible();
  expect(screen.queryByText('提交到 Git')).toBeNull();
  expect(screen.queryByTestId('btn-distill-reopen')).toBeNull();
  expect(screen.getByLabelText('发布进度').querySelector('[aria-current]')).not.toHaveTextContent('已生效');
  expect(screen.getByText(/仅证据修订 · 文件正文无变更/)).toBeVisible();
  expect(screen.queryByText('源码差异')).toBeNull();
  expect(screen.queryByText('直接编辑源码')).toBeNull();
  expect(screen.queryByTestId('btn-distill-save-draft')).toBeNull();
});

it('手工修订有阻塞时禁止批准，单条和批量驳回都需要理由',async()=>{
  const row={...proposal('manual'),blocking_count:1};
  const {user}=await start(path=>reply(path.startsWith('items?')?{items:[row],total:1}:row));
  await joinBatch(user);
  expect(screen.getByTestId('btn-distill-approve')).toBeDisabled();
  await user.click(screen.getByText('驳回'));expect(screen.getByTestId('btn-distill-reject')).toBeDisabled();
  expect(screen.getByText('批量驳回')).toBeDisabled();
  await user.type(screen.getByTestId('distill-review-comment'),'依据有误');
  expect(screen.getByText('批量驳回')).toBeEnabled();
});

it('获批后只展示当前发布中对应提案及修订的证据',async()=>{
  const row={...proposal('linked','gaps',3),status:'approved'};
  const {user}=await start(path=>{
    if(path.startsWith('items?')) return reply({items:[row],total:1});
    if(path==='items/linked') return reply(row);
    if(path==='/api/v1/knowledge/dw/zone-c/published') return reply({release_id:'release42',evidence_sha256:'digest',evidence_manifest:[
      {proposal_id:'linked',revision:3,entity_ref:'metric:air__gmv'},
      {proposal_id:'linked',revision:2,entity_ref:'旧修订'},
      {proposal_id:'other',revision:3,entity_ref:'其他提案'},
    ]});
    return reply(null);
  },'review',{canAlign:true});
  await user.click(await screen.findByText('核对当前发布与获批修订'));
  expect(await screen.findByText(/发布 release42/)).toBeVisible();
  expect(screen.getByText(/metric:air__gmv.*linked rev 3/)).toBeVisible();
  expect(screen.queryByText(/旧修订|其他提案/)).toBeNull();
});

it('batch approves reviewed snapshots across pages, retaining the conflicting revision and comment',async()=>{
  const writes:unknown[]=[];
  const {user}=await start((path,body)=>{
    if(path.startsWith('items?')) return reply({items:[proposal(path.includes('page=2')?'b':'a')],total:21});
    if(path==='batch-decision'){
      writes.push(body);
      return reply({items:[{proposal_id:'a',ok:true,code:'OK',message:'成功'},
        {proposal_id:'b',ok:false,code:'REVISION_CONFLICT',message:'修订已变化'}]});
    }
    return reply(proposal(path.slice(6)));
  });
  await joinBatch(user);
  await user.click(screen.getByRole('button',{name:'返回审校列表'}));
  await user.click(screen.getByText('下一页'));
  await user.click(await screen.findByTestId('distill-item-b'));
  await user.click(await screen.findByText('驳回'));await user.type(await screen.findByTestId('distill-review-comment'),'已核对字段');
  await joinBatch(user);
  await user.click(screen.getByText('批量批准'));
  const dialog=within(screen.getByRole('dialog'));
  expect(dialog.getByText('name: a1')).toBeVisible();
  expect(dialog.getByText('name: b1')).toBeVisible();
  expect(writes).toEqual([]);
  await user.click(dialog.getByText('确认批准并移交 2 项'));
  expect(await screen.findByText(/REVISION_CONFLICT/)).toBeVisible();
  expect(screen.getByTestId('distill-review-comment')).toHaveValue('已核对字段');
  expect(screen.getByText('移出批量')).toBeEnabled();
  expect(screen.getByText('批量批准')).toBeDisabled();
  expect(writes).toEqual([{protocol_version:2,delivery_mode:'approve_handoff',preview_digest:'signature',idempotency_key:expect.any(String),items:['a','b'].map(id=>({proposal_id:id,action:'approve',expected_revision:1,
    expected_manifest_sha256:id+'manifest1',expected_evidence_sha256:id+'anchors1',comment:id==='a'?'':'已核对字段'}))}]);
});
it('restores unsaved edits and filters across channel changes and blocks stale approval',async()=>{
  let rev=1;
  const paths:string[]=[];
  const {user,visit}=await start(path=>{
    paths.push(path);
    if(path.startsWith('items?')) return reply({items:[proposal('a')],total:1});
    if(path==='items/a') return reply(proposal('a','manual',rev));
    return reply({items:[],total:0});
  },'all',{canAlign:true});
  await screen.findByText('直接编辑源码');
  await user.click(screen.getByRole('button',{name:'筛选'}));
  await user.selectOptions(screen.getByLabelText('提案层级'),'ontology');
  await user.type(screen.getByLabelText('提案关键词'),'订单{Enter}');
  await user.click(await screen.findByTestId('distill-item-a'));await joinBatch(user);
  await editSource();
  await user.type(screen.getByTestId('textarea-distill-yaml'),' changed');
  expect(screen.queryByText('批量批准')).toBeNull();
  expect(screen.queryByTestId('btn-distill-approve')).toBeNull();
  visit('gaps');
  await screen.findByText('没有符合条件的问题。');
  visit('all');
  await editSource();await user.click(screen.getByRole('button',{name:/筛选/}));
  expect(screen.getByLabelText('提案层级')).toHaveValue('ontology');
  expect(screen.getByTestId('textarea-distill-yaml')).toHaveValue('name: a1 changed');
  expect(paths.some(path=>path.includes('layer=ontology') && path.includes('keyword='+encodeURIComponent('订单')))).toBe(true);
  rev=2;
  visit('gaps');
  visit('all');
  expect(await screen.findByText(/已保留旧版人工稿/)).toBeVisible();
  expect(screen.getByTestId('btn-distill-approve')).toBeDisabled();
  await user.click(screen.getByText('核对旧版人工稿'));
  expect(screen.getByText(/name: a1 changed/)).toBeVisible();
});
it.each(['prev', 'review_2', 'p-42'])('only adopts the server preview %s and resets without approval',async previewId=>{
  const writes:unknown[]=[];
  let rev=1;
  const {user}=await start((path,body)=>{
    if(path.startsWith('items?')) return reply({items:[proposal('a','correction',rev)],total:1});
    if(path==='items/a') return reply(proposal('a','correction',rev));
    if(!body) return reply(null);
    writes.push([path,body]);
    if(path.endsWith('re-reason')) return reply({revision:1,status:'ready',preview_id:previewId,
      draft:{expected_revision:1,files:[{file_path:'ontology/a.ontology.yaml',operation:'update',yaml_content:'name: revised'}],evidence_refs:['doc:2']}});
    return reply(proposal('a','correction',++rev));
  });
  await expandTools(user);await user.type(await screen.findByLabelText('重生成提示'),'核对口径');
  await user.click(screen.getByText('重生成预览'));
  expect(await screen.findByText('name: revised')).toBeVisible();
  expect(screen.getByText('doc:2')).toBeVisible();
  expect(writes).toHaveLength(1);
  await user.click(screen.getByText('采纳为新修订'));
  await waitFor(()=>expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 2'));
  expect(screen.getByTestId('detail-status')).toHaveTextContent('pending_review');
  await expandTools(user);await user.click(screen.getByText('恢复初稿'));
  expect(writes).toHaveLength(2);
  await user.click(screen.getByText('确认恢复为新修订'));
  await waitFor(()=>expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 3'));
  expect(writes).toEqual([
    ['items/a/re-reason',{expected_revision:1,expert_hint:'核对口径'}],
    ['items/a/draft',{preview_id:previewId,expected_revision:1}],
    ['items/a/reset-draft',{expected_revision:2}],
  ]);
});
it.each([undefined,'c_head'])('resumes bounded alignment scans and opens both directions without replacing the queue (%s)',async reconcile_side=>{
  const writes:unknown[]=[];
  const {user}=await start((path,body)=>{
    if(path==='alignment') return reply({reconcile_side,processed:2,remaining:7,failed:1,items:[]});
    if(path==='alignment/scan'){
      writes.push(body);
      return reply({processed:2,remaining:5,failed:0,items:[
        {direction:'term_to_b',target:'概念订单',evidence:['B1 表列'],proposal_id:'a',previous_proposal_id:'x',reason:'字段缺失'},
        {direction:'b_to_c',target:'指标票量',evidence:['B2 投影','B3 过滤'],proposal_id:null,reason:'待澄清'}]});
    }
    if(path.startsWith('items?')) return reply({items:[],total:0});
    return reply(proposal(path.slice(6),'b_zone_alignment'));
  },'alignment',{canAlign:true});
  const limit=await screen.findByLabelText('本批目标上限');
  await user.clear(limit);
  await user.type(limit,'2');
  await user.click(screen.getByText('继续扫描'));
  expect(await screen.findByText('B1 表列')).toBeVisible();
  expect(screen.getByText('B2 投影')).toBeVisible();
  expect(screen.getByText('B3 过滤')).toBeVisible();
  expect(screen.getByText(/剩余 5/)).toBeVisible();
  expect(writes).toStrictEqual([reconcile_side ? {limit:2,reconcile_side} : {limit:2}]);
  await user.click(screen.getByText('核对提案 a'));
  expect(await screen.findByText('定义 a')).toBeVisible();
  await user.click(screen.getByText('返回对齐结果'));
  expect(screen.getByLabelText('本批目标上限')).toHaveValue(2);
});
it.each([
  ['running','old','构建中',false],['succeeded','old','已提交',false],['succeeded','new','已生效',true],
  ['succeeded','new','已提交',false],['succeeded','new','已提交',undefined],
] as const)('shows delivery based on %s and the current release %s · %s · %s',async(state,current,label,effective)=>{
  const item={...proposal('a'),status:'approved',committed_sha:'new',commit_status:'committed',
    delivery:{current_commit:current,current_release:'rel',effective,state,build_commit:'new',job_id:'j1'}};
  await start(path=>reply(path.startsWith('items?')?{items:[item],total:1}:item));
  fireEvent.click(await screen.findByText('交付详情'));expect(await screen.findByText('交付进度 · '+label)).toBeVisible();
  expect(screen.queryByText(/仅交付管理清单/)).toBeNull();
  expect(screen.queryByLabelText('已审阅整份修订，加入批量')).toBeNull();
});
it.each(['review-head','merged-head'])('clears failed delivery on refresh after a successful retry at %s',async buildCommit=>{
  const item={...proposal('a'),status:'approved',committed_sha:'review-head',commit_status:'committed'};
  let delivery:components['schemas']['RevisionDelivery']={
    state:'failed',job_id:'failed-job',failure:'INDEX_FAILED',effective:false,eligibility:'unknown',evidence_only:false,
    build_commit:buildCommit,current_commit:'old-head',current_release:'old-release',
  };
  const {user}=await start(path=>{
    if(path.startsWith('items?')) return reply({items:[item],total:1});
    return path==='items/a'?reply({...item,delivery}):reply(null,404);
  });
  const failed=await screen.findByRole('region',{name:'交付进度'});
  expect(failed).toHaveTextContent('交付进度 · 构建失败');
  expect(failed).toHaveTextContent('failed-job INDEX_FAILED');
  expect(failed).toHaveTextContent('当前发布 · old-release old-head');

  delivery={...delivery,state:'succeeded',job_id:'retry-job',failure:null,effective:true,
    current_commit:buildCommit,current_release:'retry-release'};
  await user.click(within(failed).getByRole('button',{name:'刷新交付状态'}));
  await user.click(await screen.findByText('交付详情'));expect(await screen.findByText('交付进度 · 已生效')).toBeVisible();
  const active=screen.getByRole('region',{name:'交付进度'});
  expect(active).toHaveTextContent('Git 提交 · review-head');
  expect(active).toHaveTextContent('构建 · succeeded retry-job');
  expect(active).toHaveTextContent('当前发布 · retry-release '+buildCommit);
  expect(active).not.toHaveTextContent(/INDEX_FAILED|failed-job|old-release|构建失败/);
});
it('opens a gap under the question and keeps the same draft through wide and compact views',async()=>{
  const gap={channel:'gaps',item_id:'g1',proposal_id:'a',question:'如何计算订单',status:'RESOLVED',trigger_count:2,elapsed_ms:0};
  const {user,visit}=await start(path=>{
    if(path==='items/a') return reply({...proposal('a','correction'),revision_sources:[{source_channel:'gaps',source_id:'g1'}]});
    if(path==='gaps/items/g1') return reply(gap);
    return reply({items:[gap],total:1});
  },'gaps');
  await user.type(screen.getByLabelText('问题或编号'),'订单{Enter}');
  await user.click(await screen.findByRole('button',{name:/如何计算订单/}));
  await user.click(await screen.findByText('查看候选定义与修订'));
  await editSource();
  await user.type(screen.getByTestId('textarea-distill-yaml'),' amended');
  await user.click(screen.getByText('宽屏编辑'));
  expect(screen.getByText('返回问题详情')).toHaveFocus();
  expect(screen.getByTestId('textarea-distill-yaml')).toHaveValue('name: a1 amended');
  await user.click(screen.getByText('返回问题详情'));
  expect(screen.getByText('宽屏编辑')).toHaveFocus();
  await user.click(screen.getByText('收起候选定义与修订'));
  expect(screen.getByTestId('textarea-distill-yaml')).not.toBeVisible();
  fireEvent.keyDown(document,{key:'s',ctrlKey:true});
  expect(vi.mocked(fetch).mock.calls.filter(([,init])=>init?.method==='PATCH')).toHaveLength(0);
  await user.click(screen.getByText('查看候选定义与修订'));
  expect(screen.getByTestId('textarea-distill-yaml')).toHaveValue('name: a1 amended');
  visit('all');
  visit('gaps');
  await screen.findByRole('button',{name:/如何计算订单/});
  expect(screen.getByLabelText('问题或编号')).toHaveValue('订单');
});
it('仅审校权限不能批量批准纯证据修订，但能保留选择并填写驳回理由',async()=>{
  const item={...proposal('a'),impact_summary:{evidence_only:true}};
  const writes:unknown[]=[];
  const {user}=await start((path,body)=>{
    if(body) writes.push(body);
    return reply(path.startsWith('items?')?{items:[item],total:1}:item);
  },'all',{canAlign:false,canRetryFeedback:false});
  await joinBatch(user);
  expect(screen.getByText(/a · 批准仅证据修订需要知识资产权限/)).toBeVisible();
  expect(screen.getByText('批量批准')).toBeDisabled();
  await user.click(screen.getByText('批量批准'));
  await user.click(screen.getByText('驳回'));await user.type(screen.getByTestId('distill-review-comment'),'依据待补充');
  expect(screen.getByText('批量驳回')).toBeEnabled();
  expect(writes).toEqual([]);
});

it('limits automated alignment approval and scans to assets managers',async()=>{
  const item={...proposal('a','b_zone_alignment'),alignment_generated:true};
  const paths:string[]=[];
  const {user}=await start(path=>{
    paths.push(path);
    return reply(path.startsWith('items?')?{items:[item],total:1}:item);
  },'alignment');
  expect(await screen.findByTestId('btn-distill-approve')).toBeDisabled();
  expect(screen.queryByText('扫描对齐目标')).toBeNull();
  expect(paths.some(p=>p.startsWith('alignment'))).toBe(false);
  await joinBatch(user);
  expect(screen.getByText('批量批准')).toBeDisabled();
});
it('keeps local YAML and feedback when regeneration fails and disables acceptance while dirty',async()=>{
  const item=proposal('a','conversation');
  const {user}=await start((path,body)=>{
    if(path==='items/a/re-reason')return reply(body?{revision:1,status:'failed',error_code:'TIMEOUT'}:null);
    return reply(path.startsWith('items?')?{items:[item],total:1}:item);
  });
  await editSource();await expandTools(user);
  await user.type(screen.getByTestId('textarea-distill-yaml'),' 类型未确认');
  await user.click(screen.getByText('重生成预览'));
  expect(await screen.findByText(/重生成失败/)).toBeVisible();
  expect(screen.getByTestId('textarea-distill-yaml')).toHaveValue('name: a1 类型未确认');
  expect(screen.getByText('恢复初稿')).toBeDisabled();
  expect(screen.queryByText('采纳为新修订')).toBeNull();
});
it('returns focus to the same row and ignores a late decision for a previous proposal',async()=>{
  let finish!:(r:Response)=>void;
  const wait=new Promise<Response>(resolve=>{finish=resolve;});
  const {user,visit}=await start(path=>{
    if(path.startsWith('items?')) return reply({items:[proposal('a'),proposal('b')],total:2});
    if(path==='batch-decision') return wait;
    return reply(proposal(path.slice(6)));
  });
  await checkFiles(user);
  await user.click(screen.getByTestId('btn-inline-confirm-approve'));
  expect(screen.getByRole('button',{name:'返回审校列表'})).toBeDisabled();
  visit('conversation');
  visit('review');
  await user.click(await screen.findByRole('button', { name: '返回审校列表' }));
  const trigger=()=>screen.getByTestId('distill-item-b');
  await waitFor(()=>expect(trigger()).toBeVisible());
  await user.click(trigger());
  await screen.findByRole('heading',{name:'定义 b'});
  await user.click(screen.getByRole('button', { name: '返回审校列表' }));
  expect(trigger()).toHaveFocus();
  finish(reply({items:[{proposal_id:'a',ok:true}]}));
  await user.click(trigger());
  expect(await screen.findByRole('heading',{name:'定义 b'})).toBeVisible();
  expect(screen.getByTestId('detail-status')).toHaveTextContent('pending_review');
});

it('prevents approval when a required check is unresolved but allows a reasoned batch rejection',async()=>{
  const writes:unknown[]=[];
  const item={...proposal('a'),pending_items:[{item_id:'verify',required:true,status:'UNRESOLVED'}]};
  const {user}=await start((path,body)=>{
    if(path.startsWith('items?'))return reply({items:[item],total:1});
    if(path==='batch-decision'){
      writes.push(body);
      return reply({items:[{proposal_id:'a',ok:true,code:'OK',message:'已驳回'}]});
    }
    return reply(item);
  });
  await user.click(await screen.findByText('驳回'));await user.type(await screen.findByTestId('distill-review-comment'),'待核对');
  await joinBatch(user);
  expect(screen.getByText('批量批准')).toBeDisabled();
  await user.click(screen.getByText('批量驳回'));
  await user.click(screen.getByText('确认仅驳回，不交付 1 项'));
  expect(await screen.findByText(/本批成功 1 项/)).toBeVisible();
  expect(writes).toEqual([{protocol_version:2,delivery_mode:'none',preview_digest:'signature',idempotency_key:expect.any(String),items:[expect.objectContaining({action:'reject',proposal_id:'a',comment:'待核对'})]}]);
});
it('approves eligible rows without sending or clearing blocked selections',async()=>{
  const writes:unknown[]=[];
  const rows=[proposal('a'),{...proposal('b'),blocking_count:1}];
  const {user}=await start((path,body)=>{
    if(path.startsWith('items?')) return reply({items:rows,total:2});
    if(path==='batch-decision'){
      writes.push(body);
      return reply({items:[{proposal_id:'a',ok:true,code:'OK',message:'已批准'}]});
    }
    return reply(rows.find(row=>path==='items/'+row.proposal_id));
  });
  await joinBatch(user);
  await user.click(screen.getByRole('button',{name:'返回审校列表'}));
  await user.click(screen.getByTestId('distill-item-b'));
  await screen.findByRole('heading',{name:'定义 b'});
  await joinBatch(user);
  expect(screen.getByText('批量批准')).toBeEnabled();
  await user.click(screen.getByText('批量批准'));
  const modal=within(screen.getByRole('dialog'));
  expect(modal.getByText(/跳过 1 项/)).toBeVisible();
  expect(modal.queryByText('name: b1')).toBeNull();
  await user.click(modal.getByText('确认批准并移交 1 项'));
  expect(await screen.findByText(/本批成功 1 项，待核对 1 项/)).toBeVisible();
  expect(screen.getByText(/b · 存在未决事项/)).toBeVisible();
  expect(screen.getByText('移出批量')).toBeEnabled();
  expect(writes).toEqual([{protocol_version:2,delivery_mode:'approve_handoff',preview_digest:'signature',idempotency_key:expect.any(String),items:[expect.objectContaining({proposal_id:'a'})]}]);
});
it('saves edited YAML and evidence together when saving from evidence',async()=>{
  const writes:unknown[]=[];
  const item=proposal('a');
  const {user}=await start((path,body)=>{
    if(path.startsWith('items?'))return reply({items:[item],total:1});
    if(path.endsWith('/draft')){
      writes.push(body);
      return reply({...item,current_revision:2,files:[{...item.files[0],yaml_content:'name: a1 changed'}]});
    }
    return reply(item);
  },'all',{canAlign:true});
  await editSource();
  await user.type(screen.getByTestId('textarea-distill-yaml'),' changed');
  await user.click(screen.getByText('更多依据'));
  await user.type(screen.getByTestId('input-evidence-rationale'),'已核对');
  await user.click(screen.getByTestId('btn-distill-save-draft'));
  expect(writes).toEqual([expect.objectContaining({expected_revision:1,decision_rationale:'已核对',
    files:[{operation:'update',file_path:'ontology/a.ontology.yaml',yaml_content:'name: a1 changed'}]})]);
  await waitFor(()=>expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 2'));await editSource();
  expect(screen.getByTestId('textarea-distill-yaml')).toHaveValue('name: a1 changed');
});
it('requires a nonblank alignment reason for individual and batch rejection',async()=>{
  const item=proposal('a','b_zone_alignment');
  const {user}=await start(path=>reply(path.startsWith('items?')?{items:[item],total:1}:item));
  await joinBatch(user);
  await user.click(screen.getByText('驳回'));const comment=screen.getByTestId('distill-review-comment');
  await user.type(comment,'   ');
  expect(screen.getByTestId('btn-distill-reject')).toBeDisabled();
  expect(screen.getByText('批量驳回')).toBeDisabled();
  await user.type(comment,'字段无法证明');
  expect(screen.getByTestId('btn-distill-reject')).toBeEnabled();
  await user.click(screen.getByText('批量驳回'));
  expect(within(screen.getByRole('dialog')).getByText(/字段无法证明/)).toBeVisible();
});
it('reads the frozen file in both modes for a historical revision with the same path',async()=>{
  function revision(rev:number){
    const item=proposal('a','manual',rev);
    return {...item,revision_id:'r'+rev,revision:rev,semantic_diff_status:'ready',semantic_diffs:[{file_path:item.file_paths[0],ref:'concept:air__order',kind:'concept',field_diffs:[{field:'display_name',label:'名称',after:'名称'+rev}]}],
      files:[{...item.files[0],structured_doc:{version:'0.3.0.dev0',name:'a',ontology:[{concept:'Order',type:'ValueType',extends:['String'],description:'订单',annotations:{semantica:{schema_version:1,ref:'concept:air__order',display_name:'名称'+rev}}}]}}]};
  }
  const current={...revision(2),revisions:[revision(1),revision(2)]};
  const {user}=await start(path=>{
    if(path.startsWith('items?')) return reply({items:[current],total:1});
    if(path.endsWith('/revisions/1')) return reply(revision(1));
    const {revision_id,revision:rev,...detail}=current;
    return reply(detail);
  });
  await user.click(await screen.findByText('修订与审批记录'));await user.click(await screen.findByTestId('btn-inspect-rev-1'));
  await screen.findByTestId('historical-revision-banner');
  for(const rev of [1,2]){
    if(rev===2) await user.click(screen.getByTestId('btn-return-current-revision'));
    await user.click(screen.getByText('完整正文'));
    expect(screen.getByText('name: a'+rev)).toBeVisible();
    await user.click(screen.getByText('业务差异'));
    expect(screen.getByText('名称'+rev)).toBeVisible();
  }
});

it.each(['correction','conversation','coldstart','gaps','b_zone_alignment'])('跨篇归并沿用 %s 的人工稿修订，预览不落稿',async source=>{
  const item={...proposal('a',source,3),pending_items:[{item_id:'pending',description:'确认范围',status:'UNRESOLVED'}],
    conflicts:[{conflict_id:'c',status:'open',side_a:{source_ref:'a',claim:'包含'},side_b:{source_ref:'b',claim:'排除'}}]};
  const {user}=await start(path=>{
    if(path.startsWith('items?')) return reply({items:[item],total:1});
    if(path==='items/a') return reply(item);
    if(path==='synthesis-tasks/preview'){
      return reply({target_count:0,target_documents:0,evidence_documents:5,targets:[]});
    }
    if(path==='items/a/re-reason') return reply({revision:3,preview_id:'synth_a',status:'ready',
      draft:{expected_revision:3,files:[{file_path:'ontology/a.ontology.yaml',operation:'update',yaml_content:'name: 归并结果'}],
      evidence_items:[{doc_id:'doc2',version_id:'v2',start_line:2,end_line:4}]}});
    return reply(null);
  },'all',{canAlign:true});
  await expandTools(user);await user.click(await screen.findByRole('button',{name:'跨篇归并'}));
  await user.type(screen.getByLabelText('指定概念'),'订单');
  await user.click(screen.getByText('预览范围'));
  expect(await screen.findByText('范围内没有可迁移的概念')).toBeVisible();
  await user.keyboard('{Escape}');
  expect(await screen.findByText('name: 归并结果')).toBeVisible();
  expect(screen.getByText(/doc2.*v2.*2–4/)).toBeVisible();
  expect(screen.getByText('冲突 1 · 待核实 1')).toBeVisible();
  expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 3');
  const writes=vi.mocked(fetch).mock.calls.filter(([,init])=>(init?.method ?? 'GET')!=='GET');
  expect(writes).toEqual([[root+'synthesis-tasks/preview',expect.objectContaining({method:'POST'})]]);
  expect(JSON.parse(String(writes[0][1]?.body))).toEqual({mode:'selected',proposal_id:'a',expected_revision:3,target:'订单'});
});
it('跨篇依据未完成时，单条和批量批准均不可用',async()=>{
  const item={...proposal('a','migration'),synthesis_blocked:true};
  const {user}=await start(path=>reply(path.startsWith('items?')?{items:[item],total:1}:item));
  await joinBatch(user);
  expect(screen.getByTestId('btn-distill-approve')).toBeDisabled();
  expect(screen.getByText('批量批准')).toBeDisabled();
});
