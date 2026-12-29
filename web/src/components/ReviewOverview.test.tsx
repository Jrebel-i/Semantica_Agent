import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { catalogWarehouse } from '../test/projectFixtures';
import { okResponse } from '../test/httpFixtures';
import { DistillationReviewPanel } from './DistillationReviewPanel';
import { ProposalContext } from './ReviewImpact';
import { ReviewSummary, useReviewSummary } from './ReviewOverview';

const project = catalogWarehouse('dw');
const counts = { actionable_total: 3, outstanding_total: 5,
  by_stage: { conflict: 1, evidence: 2, delivery: 2 }, by_source: { migration: 1, b_zone_alignment: 1, gaps: 1, mcp_supplement: 2 } };
const row = {
  case_id:null, proposal_id:null, work_id:'ref1', stage:'evidence', work_kind:'alignment', alignment_side:'c_live',
  next_action:'triage', status:'NEEDS_REVIEW', title:'销售单价', source_channels:['b_zone_alignment'], priority:'P2',
  has_conflict:false, signal_count:1, requires_action:true,
};

function start(search='', item: Record<string,unknown>=row) {
  window.history.replaceState({}, '', '/p/dw/distillation/all'+search);
  const requests:URL[]=[];
  vi.stubGlobal('fetch', async(input:string) => {
    const url = new URL(input, window.location.origin);
    requests.push(url);
    const ok=(data:unknown)=>okResponse('review', data,'ok');
    if(url.pathname.endsWith('/inbox/summary')) return ok(counts);
    if(url.pathname.endsWith('/inbox')) return ok({...counts,total:1,items:[item],page:1,total_pages:1,page_size:20,snapshot_id:'s1'});
    if(url.pathname.endsWith('/synthesis-runs/run1')) return ok({
      project_id:'dw',task_id:'task',synthesis_run_id:'run1',version:3,target:'退款口径',phase:'blocked',
      release_id:'rel',available_actions:['resume'],coverage:{denominator:1,verified:0,merged:0,by_status:{CONFLICTED:1},blocked:true},
      usage:{input_tokens:20,output_tokens:10,batches:2},unconfirmed_request_ids:[],review_kind:'conflict',blocker:'退款时间存在分歧',
    });
    if(url.pathname.endsWith('/gaps/items/g1')) return ok({
      channel:'gaps', item_id:'g1', question:'有效订单怎么算', source_kind:'mcp_gap', status:'pending_triage', proposal_id:null,
      trigger_count:1, missing_concepts:['有效订单'], searched_scope:[], candidate_b_tables:[], evidence_refs:[], remaining:[],
      reason:'缺定义',release_id:'v1',target_entity_ref:'',expert_hint:'',created_at:'2026-12-11T18:30:00Z',requires_manual_review:true,
    });
    return ok({page:1,total:0,total_pages:0,items:[],page_size:10,version:3});
  });
  function Workbench() {
    const summary=useReviewSummary('dw','session');
    return <ReviewSummary.Provider value={summary}><DistillationReviewPanel project={project} subView="all"
      currentUserId="admin" canRetryFeedback canAlign /></ReviewSummary.Provider>;
  }
  render(<Workbench/>);
  return requests;
}

afterEach(()=>{vi.unstubAllGlobals();window.history.replaceState({},'','/');});

it('默认待办包含未成稿事项，可按阶段和主动补充筛选，B-C 链接保留版本与定位', async()=>{
  const requests=start();
  await screen.findByTestId('distill-item-ref1');
  expect(screen.getByRole('tab',{selected:true})).toHaveTextContent('统一待办');
  expect(requests.some(url=>url.pathname.endsWith('/inbox') && url.searchParams.get('view')==='actionable')).toBe(true);
  const stages=within(screen.getByRole('group',{name:'按处理阶段查看'}));
  fireEvent.click(stages.getByRole('button',{name:/待补证 2/}));
  await waitFor(()=>expect(requests.at(-1)?.searchParams.get('stage')).toBe('evidence'));
  fireEvent.click(screen.getByRole('button',{name:/用户主动补充 2/}));
  await waitFor(()=>expect(requests.at(-1)?.searchParams.get('source')).toBe('mcp_supplement'));
  expect(requests.at(-1)?.searchParams.has('stage')).toBe(false);
  expect(screen.getByRole('link',{name:/提取知识/})).toHaveAttribute('href','/p/dw/distillation/conversation');
  fireEvent.click(await screen.findByTestId('distill-item-ref1'));
  expect(screen.getByRole('link',{name:'核对 B-C 差异'})).toHaveAttribute('href','/p/dw/distillation/alignment?reconcile_side=c_live&alignment_id=ref1');
});

it('迁移历史到工作台可直接填写缺失依据',async()=>{
  const requests=start('?migration=run1',{...row,work_id:'run1',work_kind:'migration',source_channels:['migration'],stage:'conflict'});
  expect(await screen.findByLabelText('补充依据')).toBeVisible();
  const url=requests.find(url=>url.pathname.endsWith('/inbox'));
  expect(url?.searchParams.get('search')).toBe('run1');
  expect(url?.searchParams.get('source')).toBe('migration');
});

it('知识缺口可直接填写业务口径，无需生成空白提案',async()=>{
  start('',{...row,work_id:'g1',work_kind:'feedback',source_channels:['gaps'],feedback_channel:'gaps'});
  fireEvent.click(await screen.findByTestId('distill-item-g1'));
  expect(await screen.findByLabelText('补充业务口径或依据')).toBeVisible();
  expect(screen.queryByTestId('btn-distill-approve')).toBeNull();
});

it('审校时展示共同来源、废弃原因和下游指标',()=>{
  render(<ProposalContext impact={{merged_sources:[{source:'migration',revision:1,title:'订单定义',summary:'原文口径'},
    {source:'manual',revision:2,title:'商家核对',summary:'人工确认'}],
    retirements:[{ref:'metric:orders',action:'deprecate',reason:'统计口径已更新',replacement_ref:'metric:orders2',affected_refs:['metric:total']}]}}/>);
  expect(screen.getByLabelText('合并来源')).toHaveTextContent(/原文口径.*人工确认/);
  expect(screen.getByLabelText('指标变更影响')).toHaveTextContent(/废弃指标.*统计口径已更新.*orders2.*metric:total/);
});
