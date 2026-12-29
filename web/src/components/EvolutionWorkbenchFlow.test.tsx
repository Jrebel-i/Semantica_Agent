import { openClues, openSource } from '../test/reviewFixtures';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { projectFixture } from '../test/projectFixtures';
import { jsonResponse, okResponse } from '../test/httpFixtures';
import type { BatchRequest, InboxRow } from '../lib/distillationApi';
import { DistillationReviewPanel } from './DistillationReviewPanel';
import { BatchPreviewDrawer } from './BatchPreviewDrawer';
import { buildPatchFilesPayload, createEmptyDraft, setFieldEdit } from '../lib/reviewDraft';
import { waitingLabels } from '../lib/reviewLabels';
import { filesConfirmed } from '../lib/reviewFileChecks';
import type { DistillationProposalDetail } from '../lib/distillationApi';
import { locateSemanticField } from './SemanticFile';
import { UnsavedChanges } from './UnsavedChanges';

const project=projectFixture({project_id:'dw',type:'warehouse',name:'航旅'});
const path='ontology/air.ontology.yaml';
const ref='concept:air__order';
const concept=(id:string,description:string)=>({description,annotations:{semantica:{ref:id}}});
const doc={ontology:[concept('concept:other','保持不变'),concept(ref,'订单定义')]};
const anchor={ref,file_path:path,file_sha256:'sha1'};
function proposal(id='a') {
  const file={file_path:path,operation:'update',layer:'ontology',structured_doc:doc,yaml_content:'name: air',content_sha256:'sha1',diff_text:'+ 订单定义'};
  return {project_id:'dw',proposal_id:id,title:'定义 '+id,source:'manual',status:'pending_review',current_revision:1,
    manifest_sha256:'manifest',evidence_sha256:'evidence',base_commits:{},file_count:2,files:[file,{...file,file_path:'ontology/b.ontology.yaml',content_sha256:'sha2',yaml_content:'name: b'}],
    file_paths:[path,'ontology/b.ontology.yaml'],affected_metrics:[],revisions:[],decisions:[],field_pairs:[],evidence_refs:[],ambiguous_candidates:[],
    semantic_diff_status:'ready',semantic_diffs:[{...anchor,kind:'concept',change:'modified',risk_flags:['removed_required_filters'],field_diffs:[{field:'description',label:'业务描述',before:'旧',after:'订单定义',editor_target:{...anchor,field:'description'}}]},
      {kind:'pending_metric',change:'promoted',ref:'metric:gmv',file_path:path,equivalence_checks:{units:true}}]};
}
function row(id:string,caseId:string|null=null):InboxRow {
  return {work_key:id?`proposal:${id}`:`case:${caseId}`,case_id:caseId,proposal_id:id||null,generation:caseId?3:null,priority:'P1',next_action:'review_proposal',requires_action:true,signal_count:6,
    title:'事项 '+(id||caseId),target_ref:ref,source_channels:['correction','gaps'],status:'OPEN',has_conflict:false,updated_at:new Date().toISOString(),unique_reporters:2};
}
const inbox=(items:InboxRow[])=>({items,total:items.length,page:1,page_size:20,total_pages:1,snapshot_id:'frozen',actionable_total:items.length,by_stage:{},outstanding_total:items.length,by_source:{gaps:1,correction:1},non_additive:true,truncated:false});
const ok=(data:unknown)=>okResponse('r',data,'ok');
const ui=(id='dw')=><DistillationReviewPanel project={{...project,project_id:id}} subView="all" canAlign canReadBuilds/>;
function start(handler:(url:string,body:unknown)=>Response|Promise<Response>|undefined=()=>undefined){
  const fetch=vi.fn(async(url:string,init:RequestInit)=>{
    const route=url.replace('/api/v1/distillation/dw/','');
    return handler(route,init.body?JSON.parse(String(init.body)):null) ?? ok(route.startsWith('inbox')?inbox([row('a'),row('b')]):proposal(route.split('/').at(-1)));
  });
  vi.stubGlobal('fetch',fetch);
  const view=render(ui());openClues();return {...view,fetch};
}
function startGuarded(handler:(url:string,body:unknown)=>Response|Promise<Response>|undefined=()=>undefined){
  const fetch=vi.fn(async(url:string,init:RequestInit)=>{
    const route=url.replace('/api/v1/distillation/dw/','');
    return handler(route,init.body?JSON.parse(String(init.body)):null) ?? ok(route.startsWith('inbox')?inbox([row('a'),row('b')]):proposal(route.split('/').at(-1)));
  });
  vi.stubGlobal('fetch',fetch);
  const router=createMemoryRouter([{path:'/',element:<UnsavedChanges>{ui()}</UnsavedChanges>}]);
  const view=render(<RouterProvider router={router}/>);openClues();return {...view,fetch};
}
const click=(label:string)=>fireEvent.click(screen.getByRole('button',{name:label}));
async function open(){fireEvent.click(await screen.findByTestId('distill-item-a'));await screen.findByText('定义 a');}
afterEach(()=>{vi.unstubAllGlobals();window.history.replaceState({},'','/');});

it('去重、冻结分页，409 后刷新及切项时保留编辑',async()=>{
  const app=start(url=>{
    if(url.includes('page=2')) return jsonResponse({code:'INBOX_SNAPSHOT_EXPIRED',message:'过期'},409);
    if(url.startsWith('inbox')) return ok({...inbox([row('a'),row('a'),row('b')]),total:25,total_pages:2});
  });
  await open();
  expect(screen.getAllByTestId('distill-item-a')).toHaveLength(1);
  expect(screen.getByTestId('distill-item-a')).toHaveTextContent(/用户纠错.*知识缺口/);
  const editor=openSource(path);
  fireEvent.change(editor,{target:{value:'草稿内容'}});
  expect(screen.getByTestId('distill-item-a')).toBeVisible();
  expect(editor).toHaveValue('草稿内容');
  click('下一页');
  expect(await screen.findByText(/草稿已保留/)).toBeVisible();
  expect(app.fetch.mock.calls.some(([url])=>url.includes('snapshot_id=frozen') && url.includes('page=2'))).toBe(true);
  click('刷新列表');
  await waitFor(()=>expect(screen.queryByText(/草稿已保留/)).toBeNull());
  await waitFor(()=>expect(screen.getByTestId('distill-item-b')).toBeEnabled());
  expect(openSource(path)).toHaveValue('草稿内容');
  fireEvent.keyDown(document,{key:'j'});await screen.findByText('定义 b');
  fireEvent.keyDown(document,{key:'k'});await screen.findByText('定义 a');
  openSource(path);
  expect(screen.getByTestId('textarea-distill-yaml')).toHaveValue('草稿内容');
});

it('输入框、IME 及可编辑区域忽略快捷键，逐文件显式确认后使用签名发布',async()=>{
  const writes:BatchRequest[]=[];
  start((url,body)=>{
    if(url.startsWith('batch-decision')){
      writes.push(body as BatchRequest);
      return ok(url.endsWith('preview')?preview():{items:[{proposal_id:'a',ok:true}]});
    }
  });
  await open();
  click('驳回');const comment=screen.getByTestId('distill-review-comment');
  const editable=document.createElement('div');editable.setAttribute('contenteditable','true');comment.parentElement!.append(editable);
  fireEvent.change(comment,{target:{value:'不可批准'}});
  for(const target of [comment,screen.getByLabelText('事项来源'),editable]) for(const key of ['j','k','e','v','s','Enter']) fireEvent.keyDown(target,{key,ctrlKey:['s','Enter'].includes(key)});
  editable.remove();
  fireEvent.keyDown(document,{key:'v',isComposing:true});
  fireEvent.keyDown(document,{key:'v',keyCode:229});
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.getByText('定义 a')).toBeVisible();
  fireEvent.keyDown(document,{key:'v'});
  expect(screen.getByTestId('btn-distill-approve')).toBeDisabled();
  expect(screen.queryByTestId('inline-final-check')).toBeNull();
  click('取消驳回');
  fireEvent.keyDown(document,{key:'v'});
  const dialog=within(screen.getByTestId('inline-final-check'));
  const checks=dialog.getAllByRole('checkbox');
  const publish=dialog.getByTestId('btn-inline-confirm-approve');
  fireEvent.scroll(dialog.getByText('name: air'));
  expect(checks).toHaveLength(2);
  checks.forEach(check=>expect(check).not.toBeChecked());
  fireEvent.click(checks[0]);expect(publish).toBeDisabled();
  fireEvent.keyDown(document,{key:'Enter',ctrlKey:true});expect(writes).toHaveLength(1);
  fireEvent.click(checks[1]);await waitFor(()=>expect(publish).toBeEnabled());expect(screen.queryByRole('dialog')).toBeNull();
  expect(writes).toHaveLength(1);
  fireEvent.keyDown(document,{key:'Enter',ctrlKey:true});
  await waitFor(()=>expect(writes).toHaveLength(2));
  expect(writes[1]).toEqual({...writes[0],protocol_version:2,delivery_mode:'approve_publish',preview_digest:'server',idempotency_key:expect.any(String)});
});

const item={proposal_id:'a',revision:1,manifest_sha256:'manifest',evidence_sha256:'evidence'};
const preview=()=>({preview_digest:'server',expires_at:Math.ceil(Date.now()/1000)+300,mergeable_groups:[{members:[item]}],standalone_evidence_only:[],requires_disclosure:[],blocked_items:[],conflict_items:[],reject_items:[]});
it('六个分桶分别展示，含冲突时不提交，改交付方式后重新预览',async()=>{
  const rows='abcdef'.split('').map(proposal_id=>({...item,proposal_id}));
  const fetch=vi.fn(async()=>ok({...preview(),standalone_evidence_only:[rows[1]],requires_disclosure:[rows[2]],blocked_items:[{...rows[3],revision:2,manifest_sha256:'new',code:'REVISION_CONFLICT'}],
    conflict_items:[{...rows[4],paths:[path],proposals:['e'],refs:[ref],code:'CONFLICT'}],reject_items:[rows[5]]}));
  vi.stubGlobal('fetch',fetch);
  render(<BatchPreviewDrawer canCommit canPublish projectId="dw" items={rows.map(r=>({proposal_id:r.proposal_id,action:r.proposal_id==='f'?'reject':'approve',expected_revision:1,expected_manifest_sha256:'manifest',expected_evidence_sha256:'evidence',comment:'意见'}))}
    initialMode="approve_commit" done={vi.fn()} denied={vi.fn()} close={vi.fn()}/>);
  await screen.findByText(/可合并提交组/);
  for(const name of ['可合并提交组','独立证据修订','需确认披露','阻塞','冲突','驳回']) expect(screen.getByText(name+' · 1')).toBeVisible();
  expect(screen.getByText(/d rev 2 REVISION_CONFLICT/)).toBeVisible();
  expect(screen.getByText('确认批准并提交 6 项')).toBeDisabled();
  fireEvent.change(screen.getByLabelText('交付方式'),{target:{value:'approve_publish'}});
  await screen.findByText('确认批准并发布 6 项');expect(fetch).toHaveBeenCalledTimes(2);
});

it.each([false,true])('按路径、ref、字段、摘要定位，兄弟实体不变，过期=%s',async stale=>{
  let reads=0;
  const bodies:unknown[]=[];
  start((url,body)=>{
    if(url==='items/a' && ++reads===2 && stale){const detail=proposal();detail.files[0].content_sha256='changed';return ok(detail);}
    if(url.endsWith('/draft')){bodies.push(body);return ok({...proposal(),current_revision:2});}
  });
  await open();expect(screen.getByText(/移除必要筛选/)).toBeVisible();expect(screen.getByText(/等价性核验/)).toBeVisible();
  click('编辑 业务描述');
  const input=screen.getByLabelText('编辑 业务描述');expect(input).toHaveValue('订单定义');
  fireEvent.change(input,{target:{value:'新定义'}});
  fireEvent.keyDown(input,{key:'s',ctrlKey:true});expect(bodies).toHaveLength(0);
  expect(screen.getByTestId('btn-distill-save-draft')).toBeDisabled();
  expect(input).toHaveValue('新定义');
  click('应用到草稿');
  fireEvent.keyDown(document,{key:'s',ctrlKey:true});
  if(stale){await screen.findByText(/文件摘要、修订/);expect(bodies).toHaveLength(0);expect(screen.getByText('新定义')).toBeVisible();return;}
  await screen.findByText(/已保存 rev 2/);
  expect(bodies).toEqual([{expected_revision:1,summary_note:expect.any(String),conflicts:[],pending_items:[],clarifications:{},decision_rationale:'',files:[{file_path:path,operation:'update',structured_doc:{ontology:[doc.ontology[0],concept(ref,'新定义')]}},
    {file_path:'ontology/b.ontology.yaml',operation:'update',yaml_content:'name: b'}]}]);
});
it.each([[ref,'description',true],['concept:missing','description',false],[ref,'constructor',false],[ref,'unknown',false]] as const)('定位 %s %s', (id,key,found)=>{
  expect(!!locateSemanticField(doc,id,key)).toBe(found);
  expect(locateSemanticField({ontology:[doc.ontology[1],doc.ontology[1]]},id,key)).toBeUndefined();
});

it.each([true,false])('立场与制度分列，按是否有稿提交互斥裁决或事项动作 %s',async hasProposal=>{
  const summary=row(hasProposal?'a':'','c1');
  const writes:unknown[]=[];
  start((url,body)=>{
    if(url.startsWith('inbox')) return ok(inbox([summary]));
    if(url==='cases/c1') return ok({...summary,claim_groups:[{claim:'排除取消订单',unique_reporters:2,trigger_count:5,signal_ids:['s1'],authority_signal_ids:['s1']},
      {claim:'包含取消订单',unique_reporters:1,trigger_count:1,signal_ids:['s2'],authority_signal_ids:[]}],signals:[{signal_id:'s1',summary:'制度条款'},{signal_id:'s2',summary:'个人建议'}]});
    if(url==='items/a')return ok({...proposal(),conflicts:[{conflict_id:'conflict',side_a:{claim:'包含'},side_b:{claim:'排除取消订单'}}]});
    if(body){writes.push([url,body]);return ok(hasProposal?{...proposal(),current_revision:2}:{case_id:'c1',generation:4,status:'DEFERRED'});}
  });
  fireEvent.click(await screen.findByTestId('distill-item-'+(hasProposal?'a':'c1')));
  await screen.findByText('包含取消订单');
  expect(screen.getByText(/独立 2 人 · 触发 5 次/)).toBeVisible();expect(screen.getByText('权威制度 · 制度条款')).toBeVisible();
  if(hasProposal){
    fireEvent.click(await screen.findByText('采用来源 B 口径'));
    await screen.findByText(/已保存 rev 2/);
    expect(writes).toEqual([['items/a/draft',{expected_revision:1,summary_note:'逐项裁决',resolution_ops:[{op:'resolve_conflict',conflict_id:'conflict',chosen_side:'side_b',resolution_rationale:'排除取消订单'}]}]]);
  }else{
    fireEvent.change(screen.getByLabelText('处置方式'),{target:{value:'defer'}});click('确认处置');
    await screen.findByRole('heading',{name:'知识来源'});
    expect(writes).toEqual([['cases/c1/action',{action:'defer',expected_generation:3,reason:''}]]);
  }
});

it('精确深链独立于队列，切项目后迟到详情无法覆盖新选择',async()=>{
  history.replaceState({},'','/p/dw/distillation/all?proposal=exact');
  let resolve!:(r:Response)=>void;
  const pending=new Promise<Response>(done=>{resolve=done;});
  const app=start(url=>url==='items/exact'?pending:url.includes('/other/inbox')?ok(inbox([])):undefined);
  await screen.findByTestId('distill-item-b');
  expect(app.fetch.mock.calls.some(([url])=>url.endsWith('/items/exact'))).toBe(true);
  fireEvent.click(screen.getByTestId('distill-item-b'));await screen.findByText('定义 b');
  app.rerender(ui('other'));openClues();await screen.findByText('暂无匹配事项');
  await act(async()=>resolve(ok(proposal('exact'))));
  expect(screen.queryByText('定义 exact')).toBeNull();expect(screen.queryByText('定义 b')).toBeNull();
});

it('切到另一条修订后丢弃迟到的响应，切回时使用新的选择代号',async()=>{
  let resolve!:(r:Response)=>void;
  const pending=new Promise<Response>(done=>{resolve=done;});
  let reads=0;
  start(url=>url==='items/a' && ++reads===1?pending:undefined);
  fireEvent.click(await screen.findByTestId('distill-item-a'));
  fireEvent.click(screen.getByTestId('distill-item-b'));await screen.findByText('定义 b');
  fireEvent.click(screen.getByTestId('distill-item-a'));await screen.findByText('定义 a');
  await act(async()=>resolve(ok({...proposal(),title:'旧请求',current_revision:5})));
  expect(screen.queryByText('旧请求')).toBeNull();expect(screen.getByText('定义 a')).toBeVisible();
});

it('从阅读器加入批量，摘要变动后清除核对记录',async()=>{
  const a=proposal();
  start(url=>url==='items/a'?ok(a):undefined);
  await open();
  expect(screen.queryByText('批量批准')).toBeNull();
  fireEvent.click(screen.getByTestId('btn-distill-approve'));
  const dialog=within(screen.getByTestId('inline-final-check'));
  for(const check of dialog.getAllByRole('checkbox')) fireEvent.click(check);
  click('加入批量审校');expect(screen.getByText('批量批准')).toBeEnabled();
  fireEvent.click(screen.getByTestId('distill-item-b'));await screen.findByText('定义 b');
  a.files[1].content_sha256='changed';await open();
  expect(screen.queryByText('批量批准')).toBeNull();
});

it('切处理范围使用契约 view，筛选时重置分页快照',async()=>{
  const app=start();
  fireEvent.click(await screen.findByText('筛选'));
  const filter=await screen.findByLabelText('处理范围');
  for(const view of ['actionable','waiting_others','waiting_system']){
    fireEvent.change(filter,{target:{value:view}});
    await waitFor(()=>expect(app.fetch.mock.calls.at(-1)?.[0]).toContain('view='+view));
    expect(app.fetch.mock.calls.at(-1)?.[0]).not.toContain('snapshot_id');
  }
  await waitFor(()=>expect(screen.getByTestId('distill-item-a')).toBeEnabled());
});

it.each(Object.entries(waitingLabels))('已生效且取数受限时独立展示等待原因 %s', async (waiting_reason, label) => {
  start(url => {
    if (url === 'items/a') return ok({ ...proposal(), status: 'approved',
      delivery: { effective: true, eligibility: 'blocked', current_release: 'r12', group_id: 'g', waiting_reason } });
  });
  await open();
  const header = within(await screen.findByRole('region', { name: '提案概览' }));
  expect(header.getByLabelText('发布进度').querySelector('[aria-current="step"]')).toHaveTextContent('已生效');
  expect(header.getByText(/取数资格受限/)).toBeVisible();
  expect(header.getByText(label)).toBeVisible();
  const reconcile = screen.queryByRole('button', { name: '对账恢复提交' });
  if (waiting_reason === 'group_needs_reconcile') expect(reconcile).toBeEnabled();
  else expect(reconcile).toBeNull();
});

it('已生效的提案仍可受取数限制，无需对账时不显示补记操作', async () => {
  start(url => {
    if (url === 'items/a') return ok({ ...proposal(), status: 'approved',
      delivery: { effective: true, eligibility: 'blocked', current_release: 'r12', group_id: 'g' } });
  });
  await open();
  const header = within(await screen.findByRole('region', { name: '提案概览' }));
  expect(header.getByRole('list', { name: '发布进度' }).querySelector('[aria-current="step"]')).toHaveTextContent('已生效');
  expect(header.getByText(/取数资格受限/)).toBeVisible();
  expect(screen.queryByText('对账恢复提交')).toBeNull();
});

it.each(['断网','服务异常','缺失快照'])('首次%s后重试仍走事项列表',async failure=>{
  let attempts=0;
  const app=start(url=>{
    if(url.startsWith('inbox?') && ++attempts===1){
      if(failure==='断网') throw new TypeError('offline');
      return failure==='服务异常'?jsonResponse({},500):ok({items:[]});
    }
  });
  fireEvent.click(await screen.findByText('重试'));
  await screen.findByTestId('distill-item-a');
  expect(attempts).toBe(2);
  expect(app.fetch.mock.calls.slice(1).every(([url])=>url.includes('/inbox'))).toBe(true);
});

it('键盘切项时左侧队列和右侧详情保持同步，隐藏面板不处理快捷键',async()=>{
  const app=start();await open();
  fireEvent.keyDown(document,{key:'j'});await screen.findByText('定义 b');
  expect(screen.getByTestId('distill-item-b')).toBeVisible();
  expect(screen.getByTestId('distill-item-b')).toHaveAttribute('aria-pressed','true');
  fireEvent.keyDown(document,{key:'k'});
  expect(await screen.findByText('定义 a')).toBeVisible();
  expect(screen.getByTestId('distill-item-a')).toHaveAttribute('aria-pressed','true');
  openSource(path);
  fireEvent.change(screen.getByTestId('textarea-distill-yaml'),{target:{value:'未保存'}});
  app.container.hidden=true;
  for(const key of ['s','j','k','e','d','v','Enter']) fireEvent.keyDown(document,{key,ctrlKey:key==='s'||key==='Enter'});
  expect(app.fetch.mock.calls.filter(([,init])=>init.method!=='GET')).toHaveLength(0);
  app.container.hidden=false;
  expect(screen.getByTestId('textarea-distill-yaml')).toHaveValue('未保存');
});

it('仅逐条核验需要个人核验的主动补充，排除传统缺口与明确免核验的纠错',async()=>{
  const revision_sources=[
    {source_channel:'gaps',source_kind:'mcp_supplement',source_id:'supp',requires_personal_verification:true},
    {source_channel:'gaps',source_kind:'mcp_gap',source_id:'gap'},
    {source_channel:'correction',source_id:'skip',requires_personal_verification:false},
  ];
  const writes:unknown[]=[];
  const item={channel:'gaps',item_id:'supp',source_kind:'mcp_supplement',question:'建议补充订单定义',proposal_id:'a',status:'open',expert_hint:''};
  const detail={...proposal(),source:'gaps',semantic_diff_status:undefined,revision_sources};
  vi.stubGlobal('fetch',vi.fn(async(url:string,init:RequestInit)=>{
    if(url.includes('/gaps/items?')) return ok({items:[item],total:1});
    if(url.endsWith('/gaps/items/supp')) return ok(item);
    if(url.endsWith('/items/a')) return ok(detail);
    if(url.endsWith('/items/a/draft')){writes.push(JSON.parse(String(init.body)));return ok({...detail,current_revision:2});}
    return ok(null);
  }));
  render(<DistillationReviewPanel project={project} subView="gaps"/>);
  fireEvent.click(await screen.findByText(item.question));
  fireEvent.click(await screen.findByText('查看候选定义与修订'));
  const group=await screen.findByTestId('verify-source-supp');
  expect(screen.queryByTestId('verify-source-gap')).toBeNull();
  expect(screen.queryByTestId('verify-source-skip')).toBeNull();
  fireEvent.click(within(group).getByRole('radio',{name:'部分采纳'}));
  click('保存核验结果');
  await screen.findByText(/已保存 rev 2/);
  expect(writes).toEqual([expect.objectContaining({resolution_ops:[
    {op:'verify_correction',source_refs:['supp'],conclusion:'partially_accepted'},
  ]})]);
});

it.each([false,true])('同立场多人、相反立场按冻结信号一次核验，全部驳回=%s',async reject=>{
  const a=row('a','c');
  const signals=['甲建议','乙建议','丙建议'].map((summary,i)=>({summary,signal_id:`s${i}`}));
  const revision_sources=signals.map(({signal_id},i)=>({source_channel:'correction',source_id:`r${i}`,signal_id}));
  const writes:unknown[]=[];
  start((url,body)=>{
    if(url.startsWith('inbox')) return ok(inbox([a,row('b')]));
    if(url==='cases/c') return ok({...a,signals:[...signals].reverse(),claim_groups:[
      {claim:'包含',signal_ids:['s0','s1'],authority_signal_ids:[]},{claim:'排除',signal_ids:['s2'],authority_signal_ids:[]}]});
    if(url==='items/a') return ok({...proposal(),revision_sources});
    if(url==='items/a/draft'){writes.push(body);return ok({...proposal(),current_revision:2});}
  });
  await open();
  const pick=(id:string,label:string)=>fireEvent.click(within(screen.getByTestId(`verify-source-${id}`)).getByRole('radio',{name:label}));
  await screen.findByTestId('verify-source-r0');
  await waitFor(()=>expect(screen.getByTestId('verify-source-r0')).toHaveTextContent(/纠错 #1.*包含.*甲建议/));
  pick('r0',reject?'不采纳':'采纳');
  expect(screen.getByText('保存核验结果')).toBeDisabled();
  pick('r1',reject?'不采纳':'部分采纳');
  pick('r2',reject?'不采纳':'无关');
  expect(writes).toHaveLength(0);
  click('保存核验结果');await screen.findByText(/已保存 rev 2/);
  expect(writes).toEqual([expect.objectContaining({expected_revision:1,resolution_ops:reject?
    [{op:'verify_correction',source_refs:['r0','r1','r2'],conclusion:'rejected'}]:
    ['accepted','partially_accepted','unrelated'].map((conclusion,i)=>({op:'verify_correction',source_refs:[`r${i}`],conclusion}))})]);
});

it('裁决、核验和无稿处置在切项和过期刷新后恢复，重置只清当前事项',async()=>{
  const rows=[row('a','c'),row('','d')];
  start(url=>{
    if(url.includes('page=2')) return jsonResponse({},409);
    if(url.startsWith('inbox')) return ok({...inbox(rows),total_pages:2});
    if(url.startsWith('cases/')) return ok({...rows[url.endsWith('c')?0:1],signals:[],claim_groups:[]});
    if(url==='items/a') return ok({...proposal(),revision_sources:[{source_channel:'correction',source_id:'r'}]});
  });
  await open();
  const change=async(label:string|RegExp,value:string)=>fireEvent.change(await screen.findByLabelText(label),{target:{value}});
  await change('核验说明','保留说明');
  fireEvent.click(within(await screen.findByTestId('verify-source-r')).getByRole('radio',{name:'采纳'}));
  fireEvent.keyDown(document,{key:'j'});
  await change('处置方式','merge');await change('目标事项','目的地');await change('处置方式','assign_domain_owner');
  await change('负责人','张三');await change('业务域','航旅');await change('处置理由','核实');
  click('下一页');fireEvent.click(await screen.findByText('刷新列表'));
  await waitFor(()=>expect(screen.queryByText('刷新列表')).toBeNull());
  fireEvent.keyDown(document,{key:'k'});await screen.findByText('定义 a');
  expect(await screen.findByLabelText('核验说明')).toHaveValue('保留说明');
  expect(within(screen.getByTestId('verify-source-r')).getByRole('radio',{name:'采纳'})).toBeChecked();
  click('重置核验');expect(screen.getByLabelText('核验说明')).toHaveValue('');
  fireEvent.click(screen.getByTestId('distill-item-d'));
  expect(await screen.findByLabelText('负责人')).toHaveValue('张三');expect(screen.getByLabelText('业务域')).toHaveValue('航旅');
  expect(screen.getByLabelText('处置理由')).toHaveValue('核实');await change('处置方式','merge');expect(screen.getByLabelText('目标事项')).toHaveValue('目的地');
  click('重置处置');expect(screen.getByLabelText('处置理由')).toHaveValue('');
});

it.each([1,2])('映射的 %i 个有序字段只更新唯一匹配项及复合键',count=>{
  const fields=['orders.code','orders.type'].slice(0,count);
  const next=['orders.id','orders.kind'].slice(0,count);
  const objectMapping=(values:string[])=>count===1?{expression:values[0]}:{referent_mappings:values.map((expression,i)=>({relationship:`key${i}`,expression}))};
  const binding={ref:'binding:air__order_code',concept_ref:'concept:air__order_code',fields,composite_keys:count===1?[]:['code','type']};
  const sibling={...binding,ref:'binding:other',fields:['orders.other']};
  const objects=[{expression:'orders.other'},objectMapping(fields)];
  const mapping={ontology_ref:{name:'air'},concept_mappings:[{concept:'OrderCode',object_mappings:objects}],nonportable_extensions:[{data:{bindings:[sibling,binding]}}]};
  const locate=()=>locateSemanticField(mapping,binding.ref,'fields');
  const detail=proposal() as unknown as DistillationProposalDetail;
  const mappingPath='mappings/air_order.mapping.yaml';
  detail.files[0]={...detail.files[0],layer:'mapping',file_path:mappingPath,structured_doc:mapping};
  const draft = setFieldEdit(createEmptyDraft(), {
    ref: binding.ref, path: mappingPath, key: 'fields', text: JSON.stringify(next), sha: 'sha1',
  });
  objects.push(objectMapping(fields));
  expect(locate()).toBeUndefined();
  expect(buildPatchFilesPayload(detail, draft).ok).toBe(false);
  objects.pop();
  objects.pop();
  expect(locate()).toBeUndefined();
  expect(buildPatchFilesPayload(detail, draft).ok).toBe(false);
  objects.push(objectMapping(fields));
  const saved = buildPatchFilesPayload(detail, draft);
  expect(binding.fields).toEqual(fields);
  expect(locate()?.apply?.(next)).toBe(true);
  expect(saved.ok && saved.files[0].structured_doc).toEqual(mapping);
  expect(objects).toEqual([{expression:'orders.other'},objectMapping(next)]);
  expect(sibling.fields).toEqual(['orders.other']);expect(binding.fields).toEqual(next);
  expect(binding.composite_keys).toEqual(count===1?[]:['id','kind']);
});

it.each([true,false])('批量预览限制纯证据和缺构建权限的交付方式，纯证据=%s',async evidence=>{
  vi.stubGlobal('fetch',vi.fn(async()=>ok(preview())));
  render(<BatchPreviewDrawer canCommit canPublish={evidence} needsPublish={evidence} projectId="dw"
    items={[{proposal_id:'a',action:'approve',expected_revision:1,expected_manifest_sha256:'manifest',expected_evidence_sha256:'evidence',comment:''}]}
    initialMode={evidence?'approve_publish':'approve_commit'} done={vi.fn()} denied={vi.fn()} close={vi.fn()}/>);
  await screen.findByText(/可合并提交组/);
  for(const name of ['批准并移交','批准并提交','批准并发布']){
    const option=screen.getByRole('option',{name});
    if((name==='批准并发布')===evidence) expect(option).toBeEnabled();else expect(option).toBeDisabled();
  }
});

it('批量确认集合必须与文件路径和摘要全集一致',()=>{
  const detail=proposal() as unknown as DistillationProposalDetail;
  const keys=detail.files.map(f=>JSON.stringify([f.file_path,f.content_sha256]));
  for(const value of [undefined,[],[keys[0]],[keys[0],keys[0]],[...keys,'extra']]) expect(filesConfirmed(detail,value)).toBe(false);
  expect(filesConfirmed(detail,keys.reverse())).toBe(true);
});

it.each([false,true])('人工对账防双击，失败可重试，切项忽略迟到结果=%s',async leave=>{
  let finish!:(r:Response)=>void;
  const pending=new Promise<Response>(resolve=>{finish=resolve;});
  let calls=0;
  const app=start(url=>{
    if(url==='items/a') return ok({...proposal(),status:'approved',delivery:{effective:false,eligibility:'blocked',waiting_reason:'group_needs_reconcile',group_id:'g'}});
    if(url==='commit-groups/g/reconcile') return ++calls===1?pending:ok({group_id:'g'});
  });
  await open();const button=screen.getByText('对账恢复提交');fireEvent.click(button);fireEvent.click(button);
  expect(button).toBeDisabled();expect(calls).toBe(1);
  if(leave){history.replaceState({},'','/p/dw/distillation/all?proposal=b');app.rerender(ui());await screen.findByText('定义 b');}
  await act(async()=>finish(jsonResponse({code:'FAILED',message:'对账失败'},500)));
  if(leave){expect(screen.queryByText(/对账失败/)).toBeNull();expect(screen.getByText('定义 b')).toBeVisible();return;}
  await screen.findByText(/对账失败/);click('对账恢复提交');await waitFor(()=>expect(calls).toBe(2));
  await waitFor(()=>expect(screen.getByText('对账恢复提交')).toBeEnabled());
});

it('批量提交等待响应时禁止重复点击，无资产或构建权限不能切到对应交付方式',async()=>{
  let finish!:(r:Response)=>void;
  const pending=new Promise<Response>(resolve=>{finish=resolve;});
  let calls=0;
  const app=start(url=>{
    if(url==='batch-decision/preview') return ok(preview());
    if(url==='batch-decision'){calls++;return pending;}
  });
  app.rerender(<DistillationReviewPanel project={project} subView="all"/>);openClues();
  await open();fireEvent.click(screen.getByTestId('btn-distill-approve'));
  within(screen.getByTestId('inline-final-check')).getAllByRole('checkbox').forEach(el=>fireEvent.click(el));
  click('加入批量审校');click('批量批准');
  const button=await screen.findByText('确认批准并移交 1 项');
  for(const name of ['批准并发布','批准并提交']) expect(screen.getByRole('option',{name})).toBeDisabled();
  fireEvent.click(button);fireEvent.click(button);expect(calls).toBe(1);expect(button).toBeDisabled();
  await act(async()=>finish(ok({items:[{proposal_id:'a',ok:true}]})));
  await screen.findByText(/本批成功 1 项/);
});

it('B4: 409 刷新同步重载详情；仅 revision 变化也能检出旧右栏草稿、禁用覆写、支持恢复或舍弃并释放未保存保护',async()=>{
  let rev=1;
  let sources=[{source_channel:'correction',source_id:'r'},{source_channel:'correction',source_id:'old_src'}];
  startGuarded(url=>{
    if(url.includes('page=2')) return jsonResponse({},409);
    if(url.startsWith('inbox')) return ok({...inbox([row('a','c')]),total_pages:2});
    if(url==='cases/c') return ok({...row('a','c'),signals:[],claim_groups:[]});
    if(url==='items/a') return ok({...proposal(),current_revision:rev,revision_sources:sources});
  });
  await open();
  fireEvent.change(await screen.findByLabelText('核验说明'),{target:{value:'旧版核验说明'}});
  fireEvent.click(within(screen.getByTestId('verify-source-r')).getByRole('radio',{name:'采纳'}));
  fireEvent.click(within(screen.getByTestId('verify-source-old_src')).getByRole('radio',{name:'不采纳'}));
  // 离开保护已激活
  const guardBefore=new Event('beforeunload',{cancelable:true});
  window.dispatchEvent(guardBefore);
  expect(guardBefore.defaultPrevented).toBe(true);

  // 仅 proposal revision 变化（case generation 不变），409 刷新必须重载 items/a 并过滤掉已失效的 old_src
  rev=2;
  sources=[{source_channel:'correction',source_id:'r'}];
  click('下一页');
  fireEvent.click(await screen.findByText('刷新列表'));
  await screen.findByText(/已保留旧版核验草稿/);
  // B4-2: 旧稿待恢复期间右栏输入与重置按钮均禁用，防止覆盖旧稿
  expect(await screen.findByLabelText('核验说明')).toBeDisabled();
  expect(screen.getByText('重置核验')).toBeDisabled();
  expect(screen.getByText('核对旧版核验草稿')).toBeVisible();
  click('恢复到当前版本');
  expect(await screen.findByLabelText('核验说明')).toHaveValue('旧版核验说明');
  expect(screen.getByLabelText('核验说明')).toBeEnabled();
  expect(within(screen.getByTestId('verify-source-r')).getByRole('radio',{name:'采纳'})).toBeChecked();

  // 再次修订变化后直接核对已恢复草稿中 old_src 已被过滤，再舍弃旧稿验证 beforeunload 释放
  rev=3;
  click('下一页');
  fireEvent.click(await screen.findByText('刷新列表'));
  await screen.findByText(/已保留旧版核验草稿/);
  fireEvent.click(screen.getByText('核对旧版核验草稿'));
  const restoredPreview=screen.getByText(/"note": "旧版核验说明"/);
  expect(restoredPreview.textContent).toContain('"r": "accepted"');
  expect(restoredPreview.textContent).not.toContain('old_src');
  click('舍弃旧版核验草稿');
  await waitFor(()=>expect(screen.queryByText(/已保留旧版核验草稿/)).toBeNull());
  expect(screen.getByLabelText('核验说明')).toHaveValue('');
  const guardAfter=new Event('beforeunload',{cancelable:true});
  window.dispatchEvent(guardAfter);
  expect(guardAfter.defaultPrevented).toBe(false);
});

it('B4-1: 仅修改主稿时，刷新加载中、详情请求失败与修订变更进入 older 均维持 beforeunload 离开保护，舍弃后释放',async()=>{
  let mode:'ok'|'pending'|'fail'|'rev2'='ok';
  let releasePending!:((r:Response)=>void);
  const checkBeforeUnload=()=>{
    const ev=new Event('beforeunload',{cancelable:true});
    window.dispatchEvent(ev);
    return ev.defaultPrevented;
  };
  startGuarded(url=>{
    if(url.includes('page=2')) return jsonResponse({},409);
    if(url.startsWith('inbox')) return ok({...inbox([row('a')]),total_pages:2});
    if(url==='items/a'){
      if(mode==='pending') return new Promise<Response>(resolve=>{releasePending=resolve;});
      if(mode==='fail') return jsonResponse({code:'INTERNAL',message:'加载失败'},500);
      return ok({...proposal(),current_revision:mode==='rev2'?2:1});
    }
  });
  await open();
  openSource(path);
  fireEvent.change(screen.getByTestId('textarea-distill-yaml'),{target:{value:'仅修改主稿内容'}});
  expect(checkBeforeUnload()).toBe(true);

  // 1) 409 刷新触发 loadDetail：请求 pending 期间 detail 已清空，仍须维持离开保护
  mode='pending';
  click('下一页');
  fireEvent.click(await screen.findByText('刷新列表'));
  await waitFor(()=>expect(screen.queryByTestId('textarea-distill-yaml')).toBeNull());
  expect(checkBeforeUnload()).toBe(true);

  // 2) 请求失败后仍无 detail，缓存主稿未恢复前仍须维持离开保护
  await act(async()=>releasePending(jsonResponse({code:'INTERNAL',message:'加载失败'},500)));
  await screen.findByText(/加载失败/);
  expect(checkBeforeUnload()).toBe(true);

  // 3) 再次刷新命中 rev=2 进入 older 状态，离开保护保持激活；显式舍弃后释放
  mode='rev2';
  click('下一页');
  fireEvent.click(await screen.findByText('刷新列表'));
  await screen.findByText(/已保留旧版人工稿/);
  expect(checkBeforeUnload()).toBe(true);
  click('舍弃旧版人工稿，使用当前修订');
  await waitFor(()=>expect(screen.queryByText(/已保留旧版人工稿/)).toBeNull());
  expect(checkBeforeUnload()).toBe(false);
});

it('B4-1: 旧修订已加入批量并填写意见时，修订变化进入 older 不预填旧意见，舍弃后彻底释放离开保护',async()=>{
  let rev=1;
  const checkBeforeUnload=()=>{
    const ev=new Event('beforeunload',{cancelable:true});
    window.dispatchEvent(ev);
    return ev.defaultPrevented;
  };
  startGuarded(url=>{
    if(url.includes('page=2')) return jsonResponse({},409);
    if(url.startsWith('inbox')) return ok({...inbox([row('a')]),total_pages:2});
    if(url==='items/a') return ok({...proposal(),current_revision:rev});
  });
  await open();
  fireEvent.click(screen.getByTestId('btn-distill-approve'));
  within(screen.getByTestId('inline-final-check')).getAllByRole('checkbox').forEach(el=>fireEvent.click(el));
  click('加入批量审校');
  click('驳回');fireEvent.change(screen.getByTestId('distill-review-comment'),{target:{value:'旧驳回理由'}});
  expect(screen.getByTestId('btn-distill-approve')).toBeDisabled();
  expect(checkBeforeUnload()).toBe(true);

  rev=2;
  click('下一页');
  fireEvent.click(await screen.findByText('刷新列表'));
  await screen.findByText(/已保留旧版人工稿/);
  expect(screen.queryByTestId('distill-review-comment')).toBeNull();
  expect(checkBeforeUnload()).toBe(true);
  click('舍弃旧版人工稿，使用当前修订');
  await waitFor(()=>expect(screen.queryByText(/已保留旧版人工稿/)).toBeNull());
  click('驳回');
  expect(screen.getByTestId('distill-review-comment')).toHaveValue('');
  expect(checkBeforeUnload()).toBe(false);
});

it('B5: 独立 Mapping 不依赖概念名推断，校验单字段 relationship_path，拒绝跨概念歧义',()=>{
  const binding={ref:'binding:air__gmv',concept_ref:'concept:air__gmv',fields:['orders.gmv_amt']};
  const other={ref:'binding:air__cnt',concept_ref:'concept:air__cnt',fields:['orders.cnt']};
  const objects=[{expression:'orders.gmv_amt'}];
  const mapping={
    ontology_ref:{name:'air'},
    concept_mappings:[
      {concept:'NetOrderRevenue',object_mappings:objects},
      {concept:'OrderCount',object_mappings:[{expression:'orders.cnt'}]},
    ],
    nonportable_extensions:[{data:{bindings:[binding,other]}}],
  };
  const found=locateSemanticField(mapping,binding.ref,'fields');
  expect(found?.apply?.(['orders.net_gmv'])).toBe(true);
  expect(objects).toEqual([{expression:'orders.net_gmv'}]);
  expect(binding.fields).toEqual(['orders.net_gmv']);
  expect(other.fields).toEqual(['orders.cnt']);

  // B5-1: 单字段 expression 携带 relationship_path 但无本体文件时，无法证明 identify_by 匹配 -> 必须拒绝
  const withPath={ref:'binding:air__gmv',concept_ref:'concept:air__gmv',fields:['orders.net_gmv'],relationship_path:['has_id']};
  const mappingWithPath={...mapping,nonportable_extensions:[{data:{bindings:[withPath,other]}}]};
  expect(locateSemanticField(mappingWithPath,withPath.ref,'fields')).toBeUndefined();
  // 同行本体文件提供匹配的 identify_by 时放行，不匹配时拒绝
  const matchingOnt={name:'air',ontology:[{concept:'NetOrderRevenue',identify_by:['has_id'],annotations:{semantica:{ref:'concept:air__gmv'}}}]};
  const mismatchedOnt={name:'air',ontology:[{concept:'NetOrderRevenue',identify_by:['other_id'],annotations:{semantica:{ref:'concept:air__gmv'}}}]};
  expect(locateSemanticField(mappingWithPath,withPath.ref,'fields',[mismatchedOnt])).toBeUndefined();
  expect(locateSemanticField(mappingWithPath,withPath.ref,'fields',[matchingOnt])?.apply?.(['orders.gmv2'])).toBe(true);

  // 跨概念共享相同字段且无本体文件时必须拒绝
  const shared={ref:'binding:air__gmv2',concept_ref:'concept:air__gmv',fields:['orders.amt']};
  const shared2={ref:'binding:air__rev',concept_ref:'concept:air__rev',fields:['orders.amt']};
  const ambiguous={
    ontology_ref:{name:'air'},
    concept_mappings:[
      {concept:'Alpha',object_mappings:[{expression:'orders.amt'}]},
      {concept:'Beta',object_mappings:[{expression:'orders.amt'}]},
    ],
    nonportable_extensions:[{data:{bindings:[shared,shared2]}}],
  };
  expect(locateSemanticField(ambiguous,shared.ref,'fields')).toBeUndefined();
});
