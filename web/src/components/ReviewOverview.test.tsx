import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { catalogWarehouse } from '../test/projectFixtures';
import { jsonResponse, okResponse } from '../test/httpFixtures';
import { DistillationReviewPanel } from './DistillationReviewPanel';
import { ProposalContext } from './ReviewImpact';
import { dispatchReviewSummaryRefresh, ReviewOverview, ReviewSummary, useReviewSummary } from './ReviewOverview';

const project = catalogWarehouse('dw');
const counts = { actionable_total: 3, outstanding_total: 5,
  by_stage: { conflict: 1, evidence: 2, delivery: 2 }, by_source: { migration: 1, b_zone_alignment: 1, gaps: 1, mcp_supplement: 2 } };
const row = {
  case_id:null, proposal_id:null, work_id:'ref1', stage:'evidence', work_kind:'alignment', alignment_side:'c_live',
  next_action:'triage', status:'NEEDS_REVIEW', title:'销售单价', source_channels:['b_zone_alignment'], priority:'P2',
  has_conflict:false, signal_count:1, requires_action:true,
};

function start(search='', item: Record<string,unknown>=row, pages=1) {
  window.history.replaceState({}, '', '/p/dw/distillation/all'+search);
  const requests:URL[]=[];
  vi.stubGlobal('fetch', async(input:string) => {
    const url = new URL(input, window.location.origin);
    requests.push(url);
    const ok=(data:unknown)=>okResponse('review', data,'ok');
    if(url.pathname.endsWith('/inbox/summary')) return ok(counts);
    if(url.pathname.endsWith('/inbox') && url.searchParams.get('source') === 'manual') {
      return jsonResponse({code:'UNAVAILABLE', request_id:'filter-error', message:'读取失败'}, 503);
    }
    if(url.pathname.endsWith('/inbox')) {
      const page = Number(url.searchParams.get('page')) || 1;
      const work_id = pages === 1 ? item.work_id : `ref${page}`;
      return ok({...counts,matched_total:pages,total:pages,items:[{work_key:`work:${work_id}`, ...item, work_id}],
        page,total_pages:pages,page_size:20,snapshot_id:'s1'});
    }
    if(url.pathname.endsWith('/alignment')) {
      const side = url.searchParams.get('reconcile_side') || 'c_head';
      return ok({
        reconcile_side: side,
        b_version: 'b_v1',
        generation: 1,
        coverage_complete: true,
        processed: 2,
        remaining: 0,
        failed: 0,
        items: ['ref1', 'ref2'].map((fp) => ({
          alignment_id: fp,
          diff_fingerprint: fp,
          target: 'metric:unit_price',
          target_ref: 'metric:unit_price',
          reconcile_side: side,
          diff_kind: 'column_removed',
          severity: 'hard',
          state: 'open',
          reason: '物理列已移除',
          scope_epoch: 1,
          occurrence_count: 1,
          expected: { column: 'old_price' },
          observed: { column: null },
          evidence: ['C 影响 metric:unit_price'],
        })),
      });
    }
    if(url.pathname.endsWith('/synthesis-runs/run1')) return ok({
      project_id:'dw',task_id:'task',synthesis_run_id:'run1',version:3,target:'退款口径',phase:'blocked',
      release_id:'rel',available_actions:['supplement','keep','resume'],coverage:{denominator:1,verified:0,merged:0,by_status:{CONFLICTED:1},blocked:true},
      usage:{input_tokens:20,output_tokens:10,batches:2},unconfirmed_request_ids:[],review_kind:'conflict',blocker_kind:'conflict',blocker:'退款时间存在分歧',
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
  expect(screen.queryByRole('tablist',{name:'审校范围'})).toBeNull();
  expect(screen.getByRole('status')).toHaveTextContent('待我处理 3');
  expect(requests.some(url=>url.pathname.endsWith('/inbox') && url.searchParams.get('view')==='actionable')).toBe(true);
  const stages=within(screen.getByRole('group',{name:'按处理阶段查看'}));
  fireEvent.click(stages.getByRole('button',{name:/待补证 2/}));
  await waitFor(()=>expect(requests.at(-1)?.searchParams.get('stage')).toBe('evidence'));
  fireEvent.click(screen.getByRole('button',{name:/用户主动补充 2/}));
  await waitFor(()=>expect(requests.at(-1)?.searchParams.get('source')).toBe('mcp_supplement'));
  expect(requests.at(-1)?.searchParams.has('stage')).toBe(false);
  expect(screen.getByRole('link',{name:/提取知识/})).toHaveAttribute('href','/p/dw/distillation/conversation');
  fireEvent.click(await screen.findByTestId('distill-item-ref1'));
  expect(await screen.findByRole('region',{name:'B-C 对齐差异'})).toBeVisible();
  expect(await screen.findByRole('table',{name:'预期与实际差异'})).toBeVisible();
  expect(screen.getByRole('link',{name:'核对 B-C 差异'})).toHaveAttribute('href','/p/dw/distillation/alignment?reconcile_side=c_live&alignment_id=ref1');
});

it('第二页读取对齐详情后保留页码并将焦点还给原事项', async () => {
  const requests = start('', row, 2);
  fireEvent.click(await screen.findByTestId('btn-inbox-next-page'));
  const trigger = await screen.findByTestId('distill-item-ref2');
  fireEvent.click(trigger);
  await screen.findByRole('table',{name:'预期与实际差异'});
  fireEvent.click(screen.getByText('返回审校列表'));
  await waitFor(() => expect(trigger).toHaveFocus());
  expect(requests.filter(url => url.pathname.endsWith('/inbox'))).toHaveLength(2);
});

it('筛选失败恢复上次成功的来源和匹配数量，更多工具支持 Escape 返回焦点', async () => {
  start();
  const card = await screen.findByTestId('distill-item-ref1');
  fireEvent.change(screen.getByLabelText('事项来源'), {target:{value:'manual'}});
  await screen.findByText(/filter-error/);
  expect(screen.getByLabelText('事项来源')).toHaveValue('');
  expect(screen.getByRole('status')).not.toHaveTextContent('手工提案');
  expect(screen.getByRole('status')).toHaveTextContent('匹配 1 项');
  expect(card).toBeEnabled();
  const trigger = screen.getByLabelText('更多工具');
  fireEvent.click(trigger);
  const option = screen.getByText('治理策略');
  option.focus();
  fireEvent.keyDown(option,{key:'Escape'});
  expect(trigger).toHaveFocus();
});

it('迁移历史到工作台可直接填写缺失依据',async()=>{
  const requests=start('?migration=run1',{...row,work_id:'run1',work_kind:'migration',source_channels:['migration'],stage:'conflict'});
  const input = await screen.findByLabelText('补充依据');
  fireEvent.change(input,{target:{value:'未保存的补证'}});
  const discard = vi.fn(() => false);
  vi.stubGlobal('confirm',discard);
  fireEvent.click(screen.getByText('历史提案查询'));
  expect(discard).toHaveBeenCalledOnce();
  expect(input).toHaveValue('未保存的补证');
  const url=requests.find(url=>url.pathname.endsWith('/inbox'));
  expect(url?.searchParams.get('search')).toBe('run1');
  expect(url?.searchParams.get('source')).toBe('migration');
});

it('知识缺口可直接填写业务口径，无需生成空白提案',async()=>{
  start('',{...row,work_id:'g1',work_kind:'feedback',source_channels:['gaps'],feedback_channel:'gaps'});
  fireEvent.click(await screen.findByTestId('distill-item-g1'));
  const input = await screen.findByLabelText('补充业务口径或依据');
  fireEvent.change(input,{target:{value:'未保存的反馈'}});
  const discard = vi.fn(() => false);
  vi.stubGlobal('confirm',discard);
  fireEvent.click(screen.getByText('返回审校列表'));
  expect(input).toHaveValue('未保存的反馈');
  discard.mockReturnValue(true);
  fireEvent.click(screen.getByText('返回审校列表'));
  expect(discard).toHaveBeenCalledTimes(2);
  expect(input).not.toBeInTheDocument();
  expect(screen.queryByTestId('btn-distill-approve')).toBeNull();
});

it('统计未知时保留筛选，重试和同项目通知同步更新计数且不移动焦点', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(jsonResponse({code:'UNAVAILABLE',message:'暂不可用',request_id:'summary-503'},503))
    .mockResolvedValueOnce(okResponse('retry', counts, 'ok'))
    .mockResolvedValueOnce(okResponse('refresh', {...counts, actionable_total: 1}, 'ok'));
  vi.stubGlobal('fetch', fetch);
  function Summary() {
    const summary = useReviewSummary('dw', 'session');
    return <ReviewSummary.Provider value={summary}>
      <ReviewOverview active={{stage:'evidence'}} change={vi.fn()} disabled={false} />
    </ReviewSummary.Provider>;
  }
  render(<Summary />);
  await screen.findByText(/summary-503/);
  expect(screen.getByRole('status')).toHaveTextContent('待办统计未知');
  expect(screen.getByRole('button',{name:/待我处理/})).toHaveTextContent('—');
  expect(screen.queryByRole('button',{name:/ 0$/})).toBeNull();
  fireEvent.click(screen.getByRole('button',{name:'重试'}));
  await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('待我处理 3'));
  const selected = screen.getByRole('button',{name:/待补证 2/});
  selected.focus();
  act(() => dispatchReviewSummaryRefresh('another'));
  expect(fetch).toHaveBeenCalledTimes(2);
  act(() => dispatchReviewSummaryRefresh('dw'));
  await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(/待我处理 1.*待补证 2/));
  expect(selected).toHaveFocus();
});

it('完整交互从顶栏直接打开，手工创建引导至对齐扫描', async () => {
  start();
  fireEvent.click(await screen.findByRole('button', {name:'完整交互'}));
  expect(screen.getByRole('dialog',{name:'完整交互'})).toBeVisible();
  fireEvent.keyDown(document, {key:'Escape'});
  fireEvent.click(screen.getByTestId('btn-open-new-proposal'));
  expect(screen.getByRole('link', {name:'B-C 对齐扫描'})).toHaveAttribute('href','/p/dw/distillation/alignment');
  expect(within(screen.getByRole('dialog')).queryByRole('option',{name:'B-C 对齐'})).toBeNull();
});

it('审校时展示共同来源、废弃原因和下游指标',()=>{
  render(<ProposalContext impact={{merged_sources:[{source:'migration',revision:1,title:'订单定义',summary:'原文口径'},
    {source:'manual',revision:2,title:'商家核对',summary:'人工确认'}],
    retirements:[{ref:'metric:orders',action:'deprecate',reason:'统计口径已更新',replacement_ref:'metric:orders2',affected_refs:['metric:total']}]}}/>);
  expect(screen.getByLabelText('合并来源')).toHaveTextContent(/原文口径.*人工确认/);
  expect(screen.getByLabelText('指标变更影响')).toHaveTextContent(/废弃指标.*统计口径已更新.*orders2.*metric:total/);
});
