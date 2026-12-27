import {act, cleanup, render, screen, within} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach, expect, it, vi} from 'vitest';
import type {components} from '../api/schema.generated';
import {MemoryRouter} from 'react-router-dom';
import {TicketPanel} from './TicketPanel';
import {EvaluationReport, type Report, type Result} from './EvaluationReport';

type Schema = components['schemas'];
const categories = ['retrieval_missing','sql_validation_failed','execution_failed','result_mismatch',
  'clarification_blocked','timeout_or_system_error'] as const;
const errorCodes: Record<typeof categories[number], string> = {
  retrieval_missing:'EVIDENCE_INSUFFICIENT',
  sql_validation_failed:'EVAL_MAPPING_UNAVAILABLE',
  execution_failed:'EVAL_QUERY_FAILED',
  result_mismatch:'EVAL_EXPECTED_REJECTION_MISSING',
  clarification_blocked:'EVAL_CLARIFICATION_MISSING',
  timeout_or_system_error:'EVAL_TIMEOUT',
};
const metric = {value:null, denominator:0};

function makeResult(case_id:string, overrides:Partial<Result>={}):Result {
  return {
    case_id, question:`原题${case_id}`, revision:1, status:'completed',
    error_code:null, missing_refs:[], missing_choices:[],
    answer_ok:true, clarification_ok:null, result_ok:null, recall:1,
    recall_denominator:1, clarification_denominator:0, consistency_denominator:0,
    query:null, query_exec_ids:[], retryable:false, ...overrides,
  };
}

const current: Report = {
  project_id:'proj_a',run_id:'new',release_id:'v2',backend:'postgresql',data_version:'test',agent_runner:'pi',
  model_id:'qa',created_at:'2026-12-10T12:00:00Z',k:8,total:7,failed:6,unfinished:0,unauthorized:1,
  recall:metric,clarification:metric,consistency:metric,
  items:[...categories,'unauthorized'].map((cat,i)=>makeResult(`Q${i}`,{
    status:i===6?'unauthorized':'failed',
    error_code:i===6?null:errorCodes[cat as typeof categories[number]],
    missing_refs:i===6?[]:['concept:carrier'],missing_choices:i===6?[]:['执飞'],
    answer_ok:null,recall:null,recall_denominator:0,
  })),
};

const passedReport: Report = {
  ...current, failed:0,
  items:[...categories,'unauthorized'].map((_,i)=>makeResult(`Q${i}`,{
    status:i===6?'unauthorized':'completed',
    answer_ok:i===6?null:true, recall:i===6?null:1, recall_denominator:i===6?0:1,
  })),
};

const diagnostics: Schema['Diagnostics'] = {
  run_id:'new',release_id:'v2',total:7,passed:0,failed:0,errors:6,unfinished:0,unauthorized:1,
  affected_refs:{'metric:net_amt':6},failure_buckets:Object.fromEntries(categories.map(key=>[key,1])),
  items:categories.map((failure_category,i)=>({case_id:`Q${i}`,failure_category,question:`脱敏题${i}`,
    score:0,release_id:'v2',referenced_entities:['metric:net_amt'],suggested_next_action:'核对版本'})),
};

// Realistic 2-release pair covering all 7 compare categories + backend R2-N2 exact edge cases:
// Q0 improved, Q1 regressed, Q2 unchanged_pass, Q3 unchanged_fail,
// Q4 candidate_only (authorized), Q5 baseline_only (authorized),
// Q6 matched unauthorized, Q7 case_drifted (both authorized, rev 1->2),
// Q8 case_drifted with candidate unauthorized (R2-N2: MUST stay case_drifted & keep 修订变化!),
// Q9 candidate_only unauthorized (R2-N2: MUST stay candidate_only!),
// Q10 baseline_only unauthorized (mirror of R2-N2: MUST stay baseline_only!),
// Q11 same-revision gold-digest case_drifted (B3: server drift must suppress local 提升!),
// Q12 case_drifted with BOTH sides unauthorized (R2-N2 dual unauthorized drift),
// Q13 case_drifted with baseline unauthorized (R2-N2 baseline unauthorized drift mirror).
const baseCompareReport: Report = {
  ...current, run_id:'old', release_id:'v1', total:12, failed:0, unfinished:0, unauthorized:4,
  items:[
    makeResult('Q0',{answer_ok:false,recall:0}),
    makeResult('Q1',{answer_ok:true,recall:1}),
    makeResult('Q2',{answer_ok:true,recall:1}),
    makeResult('Q3',{answer_ok:false,recall:0}),
    makeResult('Q5',{answer_ok:true,recall:1}),
    makeResult('Q6',{status:'unauthorized',answer_ok:null,recall:null}),
    makeResult('Q7',{revision:1,answer_ok:true}),
    makeResult('Q8',{revision:1,answer_ok:true}),
    makeResult('Q10',{status:'unauthorized',answer_ok:null,recall:null}),
    makeResult('Q11',{revision:1,answer_ok:false,recall:0}),
    makeResult('Q12',{revision:1,status:'unauthorized',answer_ok:null,recall:null}),
    makeResult('Q13',{revision:1,status:'unauthorized',answer_ok:null,recall:null}),
  ],
};
const candCompareReport: Report = {
  ...current, run_id:'new', release_id:'v2', total:12, failed:0, unfinished:0, unauthorized:4,
  items:[
    makeResult('Q0',{answer_ok:true,recall:1}),
    makeResult('Q1',{answer_ok:false,recall:0}),
    makeResult('Q2',{answer_ok:true,recall:1}),
    makeResult('Q3',{answer_ok:false,recall:0}),
    makeResult('Q4',{answer_ok:true,recall:1}),
    makeResult('Q6',{status:'unauthorized',answer_ok:null,recall:null}),
    makeResult('Q7',{revision:2,answer_ok:true}),
    makeResult('Q8',{revision:2,status:'unauthorized',answer_ok:null,recall:null}),
    makeResult('Q9',{status:'unauthorized',answer_ok:null,recall:null}),
    makeResult('Q11',{revision:1,answer_ok:true,recall:1}),
    makeResult('Q12',{revision:2,status:'unauthorized',answer_ok:null,recall:null}),
    makeResult('Q13',{revision:2,answer_ok:true,recall:1}),
  ],
};
const comparison: Schema['ComparisonReport'] = {
  baseline_run:{run_id:'old',release_id:'v1',completed_at:current.created_at,unauthorized:4,pass_rate:5/8,avg_score:5/8},
  candidate_run:{run_id:'new',release_id:'v2',completed_at:current.created_at,unauthorized:4,pass_rate:6/8,avg_score:6/8},
  summary:{
    matched_total:4,improved:1,regressed:1,unchanged_pass:1,unchanged_fail:1,
    candidate_only:2,baseline_only:2,case_drifted:5,pass_rate_delta:0,avg_score_delta:0,
  },
  items:[
    {case_id:'Q0',status:'improved',baseline_passed:false,candidate_passed:true,baseline_score:0,candidate_score:1,baseline_failure_category:'retrieval_missing',candidate_failure_category:null},
    {case_id:'Q1',status:'regressed',baseline_passed:true,candidate_passed:false,baseline_score:1,candidate_score:0,baseline_failure_category:null,candidate_failure_category:'result_mismatch'},
    {case_id:'Q2',status:'unchanged_pass',baseline_passed:true,candidate_passed:true,baseline_score:1,candidate_score:1,baseline_failure_category:null,candidate_failure_category:null},
    {case_id:'Q3',status:'unchanged_fail',baseline_passed:false,candidate_passed:false,baseline_score:0,candidate_score:0,baseline_failure_category:'retrieval_missing',candidate_failure_category:'result_mismatch'},
    {case_id:'Q4',status:'candidate_only',baseline_passed:null,candidate_passed:true,baseline_score:null,candidate_score:1,baseline_failure_category:null,candidate_failure_category:null},
    {case_id:'Q5',status:'baseline_only',baseline_passed:true,candidate_passed:null,baseline_score:1,candidate_score:null,baseline_failure_category:null,candidate_failure_category:null},
    {case_id:'Q6',status:'unauthorized',baseline_passed:null,candidate_passed:null,baseline_score:null,candidate_score:null,baseline_failure_category:null,candidate_failure_category:null},
    {case_id:'Q7',status:'case_drifted',baseline_passed:true,candidate_passed:true,baseline_score:1,candidate_score:1,baseline_failure_category:null,candidate_failure_category:null},
    {case_id:'Q8',status:'case_drifted',baseline_passed:true,candidate_passed:null,baseline_score:1,candidate_score:null,baseline_failure_category:null,candidate_failure_category:null},
    {case_id:'Q9',status:'candidate_only',baseline_passed:null,candidate_passed:null,baseline_score:null,candidate_score:null,baseline_failure_category:null,candidate_failure_category:null},
    {case_id:'Q10',status:'baseline_only',baseline_passed:null,candidate_passed:null,baseline_score:null,candidate_score:null,baseline_failure_category:null,candidate_failure_category:null},
    {case_id:'Q11',status:'case_drifted',baseline_passed:false,candidate_passed:true,baseline_score:0,candidate_score:1,baseline_failure_category:'retrieval_missing',candidate_failure_category:null},
    {case_id:'Q12',status:'case_drifted',baseline_passed:null,candidate_passed:null,baseline_score:null,candidate_score:null,baseline_failure_category:null,candidate_failure_category:null},
    {case_id:'Q13',status:'case_drifted',baseline_passed:null,candidate_passed:true,baseline_score:null,candidate_score:1,baseline_failure_category:null,candidate_failure_category:null},
  ],
};

function view(report=current,baseline:Report|null=null,onUnauthorized?:()=>void){
  return <EvaluationReport report={report} baseline={baseline} disabled={false} canRun confirmable
    onUnauthorized={onUnauthorized} review={vi.fn()} retry={vi.fn()}/>;
}
function reply(data:unknown,status=200){
  return Response.json({code:status===200?'OK':'ERROR',data,message:'内部详情',request_id:'trace1'},{status});
}
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

const project = {project_id:'proj_a',name:'数仓甲',type:'warehouse',status:'active'} as Schema['ProjectItem'];
const ticket = {ticket_id:'T1',project_id:'proj_a',status:'approved',question:'净额怎么计算',voter:'审定员',
  created_at:'2026-12-15T00:05:00Z',release_id:'v2',references:['metric:net_amt#p1','metric:net_amt#p2'],tables:[],case_id:null,evolution_id:null};
const ticket2 = {...ticket,ticket_id:'T2',question:'退票率怎么计算',references:['metric:refund_rate']};

function tickets(status=200, list=[ticket]){
  vi.stubGlobal('fetch',vi.fn(async(_url:string,init:RequestInit)=>init.method==='GET'?
    reply({items:list,page:1,page_size:20,total:list.length,total_pages:1}):
    reply({ticket_id:'T1',evolution_id:'evo42',feedback_id:'fb42'},status)));
  return <TicketPanel project={project} canEvolve/>;
}

it.each(['','metric:net_amt'])('transfers an approved ticket once with optional target %s',async target=>{
  const user=userEvent.setup();
  render(target?<MemoryRouter>{tickets()}</MemoryRouter>:tickets());
  await user.click(await screen.findByText(ticket.question));
  expect(screen.queryByRole('button',{name:'转为评测题'})).toBeNull();
  // Verify de-anchored & deduplicated datalist option
  const options=document.querySelectorAll('#ticket-targets-T1 option');
  expect(Array.from(options).map(o=>(o as HTMLOptionElement).value)).toEqual(['metric:net_amt']);
  if(target) await user.type(screen.getByLabelText(/目标语义引用/),` ${target} `);
  await user.dblClick(screen.getByRole('button',{name:'转入演化'}));
  expect(await screen.findByText(/evo42/)).toBeVisible();
  expect(screen.getByText(/fb42/)).toBeVisible();
  expect(screen.getByRole('link',{name:'前往演进工作台'})).toHaveAttribute('href','/p/proj_a/distillation/all');
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenLastCalledWith('/api/v1/tickets/proj_a/T1/evolution',expect.objectContaining({
    method:'POST',body:target?JSON.stringify({target_entity_ref:target}):undefined,
  }));
});

it.each([401,403,404,409])('does not acknowledge a rejected ticket transfer (%i)',async status=>{
  const user=userEvent.setup();
  render(tickets(status));
  await user.click(await screen.findByText(ticket.question));
  await user.click(screen.getByRole('button',{name:'转入演化'}));
  expect(await screen.findByRole('alert')).toHaveTextContent(status<404?'无权':'工单状态已变化');
  expect(screen.queryByText(/fb42/)).toBeNull();
  expect(screen.queryByText(ticket.question)).toBeNull();
});

it('keeps ticket list and input intact on 422 and isolates target input across tickets and filters',async()=>{
  const user=userEvent.setup();
  render(tickets(422,[ticket,ticket2]));
  await user.click(await screen.findByText(ticket.question));
  const input1=screen.getByLabelText(/目标语义引用/) as HTMLInputElement;
  await user.type(input1,'metric:bad_ref');
  await user.click(screen.getByRole('button',{name:'转入演化'}));
  expect(await screen.findByRole('alert')).toHaveTextContent('目标语义引用无效');
  expect(input1.value).toBe('metric:bad_ref');
  await user.click(screen.getByText(ticket2.question));
  expect((screen.getByLabelText(/目标语义引用/) as HTMLInputElement).value).toBe('');
  await user.selectOptions(screen.getByLabelText('工单状态'),'approved');
  await user.click(await screen.findByText(ticket.question));
  expect((screen.getByLabelText(/目标语义引用/) as HTMLInputElement).value).toBe('');
});

it('preserves server structural statuses (R2-N2), revision labels (B1), and server-verified drift (B3)',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',vi.fn(async()=>reply(comparison)));
  render(view(candCompareReport,baseCompareReport));
  const panel=within(await screen.findByRole('region',{name:'发布版本回归对比'}));
  expect(fetch).toHaveBeenCalledWith('/api/v1/evaluations/proj_a/runs/compare',expect.objectContaining({
    method:'POST',body:JSON.stringify({baseline_eval_run_id:'old',candidate_eval_run_id:'new'}),
  }));
  for(const [label,ids] of Object.entries({
    '提升 1':['Q0'],'退步 1':['Q1'],'持平 2':['Q2','Q3'],
    '仅当前 2':['Q4','Q9'],'仅基准 2':['Q5','Q10'],
    '题目修订漂移 5':['Q7','Q8','Q11','Q12','Q13'],'未授权 1':['Q6'],
  })){
    await user.click(await panel.findByRole('button',{name:label}));
    const rows=panel.getAllByRole('article');
    expect(rows).toHaveLength(ids.length);
    rows.forEach((row,index)=>{
      expect(row).toHaveTextContent(`${ids[index]} · ${label.split(' ')[0]}`);
      expect(row).toHaveTextContent('基准 v1');
      expect(row).toHaveTextContent('当前 v2');
    });
    if(label==='题目修订漂移 5'){
      expect(rows[1]).toHaveTextContent(/当前 v2.*未授权/); // Q8 candidate unauthorized
      expect(rows[3]).toHaveTextContent(/基准 v1.*未授权.*当前 v2.*未授权/); // Q12 both unauthorized
      expect(rows[4]).toHaveTextContent(/基准 v1.*未授权.*当前 v2.*通过/); // Q13 baseline unauthorized
    }
  }
  // B1: Different revisions keep "修订变化 · 1 → 2" EVEN AFTER server compare returns!
  expect(screen.getByText('原题Q7').closest('details')).toHaveTextContent('修订变化 · 1 → 2');
  expect(screen.getByText('原题Q8').closest('details')).toHaveTextContent('修订变化 · 1 → 2');
  expect(screen.getByText('原题Q12').closest('details')).toHaveTextContent('修订变化 · 1 → 2');
  expect(screen.getByText('原题Q13').closest('details')).toHaveTextContent('修订变化 · 1 → 2');
  // B3: Q11 has same revision=1, server marked case_drifted -> shows 金标已漂移 without 提升!
  expect(screen.getByText('已对齐 4 题（已按服务端核验）')).toBeVisible();
  const q11=screen.getByText('原题Q11').closest('details')!;
  expect(q11).toHaveTextContent('金标已漂移（服务端核验）');
  expect(q11).not.toHaveTextContent('提升');
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('keeps structural labels alongside unauthorized markers on EvaluationReport',()=>{
  const denied=current.items[6];
  render(view({...current,items:[denied,{...denied,case_id:'new-only'}]},
    {...baseCompareReport,release_id:'v2',items:[{...denied,revision:2},{...denied,case_id:'old-only'}]}));
  expect(screen.getByText('已对齐 0 题')).toBeVisible();
  expect(screen.getByText(/仅基准 · 基准未授权 · old-only/)).toBeVisible();
  expect(screen.getByText('新增题')).toBeVisible();
  expect(screen.getByText('修订变化 · 2 → 1')).toBeVisible();
});

it.each([
  ['null compare item', {...comparison, items:[null]}],
  ['unknown compare case_id', {...comparison, items:[...comparison.items, {...comparison.items[0], case_id:'UNKNOWN'}]}],
  ['missing compare summary counts', {...comparison, summary:{}}],
  ['improved with null candidate_score', {...comparison, items:comparison.items.map((it,i)=>i===0?{...it,candidate_score:null}:it)}],
  ['improved with null candidate_passed', {...comparison, items:comparison.items.map((it,i)=>i===0?{...it,candidate_passed:null}:it)}],
  ['improved with false candidate_passed', {...comparison, items:comparison.items.map((it,i)=>i===0?{...it,candidate_passed:false}:it)}],
  ['mismatched candidate unauthorized', {...comparison, candidate_run:{...comparison.candidate_run, unauthorized:999}}],
  ['mismatched run_id', {...comparison, candidate_run:{...comparison.candidate_run, run_id:'wrong'}}],
  ['different revisions marked unchanged_pass', {
    ...comparison,
    summary:{...comparison.summary, matched_total:5, unchanged_pass:2, case_drifted:4},
    items:comparison.items.map(it=>it.case_id==='Q7'?{...it,status:'unchanged_pass' as const}:it),
  }],
  ['different revisions marked unauthorized', {
    ...comparison,
    summary:{...comparison.summary, case_drifted:4},
    items:comparison.items.map(it=>it.case_id==='Q8'?{...it,status:'unauthorized' as const}:it),
  }],
  ['passed true with zero score', {
    ...comparison,
    items:comparison.items.map(it=>it.case_id==='Q0'?{...it,candidate_score:0}:it),
  }],
])('rejects malformed or contradictory comparison payload (%s) without crashing (B2)',async(_label, bad)=>{
  vi.stubGlobal('fetch',vi.fn(async()=>reply(bad)));
  render(view(candCompareReport,baseCompareReport));
  const panel=within(await screen.findByRole('region',{name:'发布版本回归对比'}));
  expect(await panel.findByRole('alert')).toHaveTextContent('无法核对评测数据');
});

it.each([
  ['null diagnostics item', {...diagnostics, items:[null]}],
  ['non-integer affected_refs', {...diagnostics, affected_refs:{'metric:net_amt':{bad:1}}}],
  ['contradictory affected_refs count', {...diagnostics, affected_refs:{'metric:net_amt':999}}],
  ['mismatched total/passed', {...diagnostics, passed:99, unauthorized:0}],
  ['failed/errors mismatch vs parent report', {...diagnostics, failed:6, errors:0}],
  ['missing bucket key', {...diagnostics, failure_buckets:{retrieval_missing:1}}],
  ['duplicate referenced_entities in one item', {
    ...diagnostics,
    affected_refs:{'metric:net_amt':7},
    items:diagnostics.items.map((it,i)=>i===0?{...it,referenced_entities:['metric:net_amt','metric:net_amt']}:it),
  }],
  ['wrong release_id', {...diagnostics, release_id:'v999'}],
])('rejects malformed or contradictory diagnostics payload (%s) without crashing (B2)',async(_label, bad)=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',vi.fn(async()=>reply(bad)));
  render(view());
  await user.click(screen.getByRole('button',{name:'失败诊断'}));
  const panel=within(await screen.findByRole('region',{name:'失败诊断'}));
  expect(await panel.findByRole('alert')).toHaveTextContent('无法核对评测数据');
});

it('rejects diagnostics contradicting parent report summary or missing a zero-count bucket key (B2)',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',vi.fn(async()=>reply(diagnostics)));
  render(view({...current,failed:0,unauthorized:0}));
  await user.click(screen.getByRole('button',{name:'失败诊断'}));
  expect(await within(screen.getByRole('region',{name:'失败诊断'})).findByRole('alert')).toHaveTextContent('无法核对评测数据');

  cleanup();
  const missingZeroBuckets=Object.fromEntries(categories.slice(1).map(k=>[k,0]));
  vi.stubGlobal('fetch',vi.fn(async()=>reply({
    ...diagnostics,items:[],affected_refs:{},failure_buckets:missingZeroBuckets,failed:0,errors:0,passed:6,
  })));
  render(view(passedReport));
  await user.click(screen.getByRole('button',{name:'失败诊断'}));
  expect(await within(screen.getByRole('region',{name:'失败诊断'})).findByRole('alert')).toHaveTextContent('无法核对评测数据');
});

it('waits without calling diagnostics or compare while runs are unfinished or pending_confirmation (N2) and blocks same run',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',vi.fn(async()=>reply(null,500)));
  render(view({...candCompareReport,unfinished:1},baseCompareReport));
  expect(screen.getByText(/评测运行尚未完成/)).toBeVisible();
  await user.click(screen.getByRole('button',{name:'失败诊断'}));
  expect(screen.getByText(/评测运行尚未完成，完成后可查看失败诊断/)).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();

  cleanup();
  const pendingConf={...candCompareReport,unfinished:0,items:candCompareReport.items.map((it,i)=>i===0?{...it,status:'pending_confirmation' as const}:it)};
  render(view(pendingConf,baseCompareReport));
  expect(screen.getByText(/评测运行尚未完成/)).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();

  cleanup();
  render(view(candCompareReport,candCompareReport));
  expect(screen.getByText('请选择不同发布版本的两次运行。')).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
});

it.each([403,404,409])('retries diagnostics after HTTP %i without exposing error details',async status=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',vi.fn().mockResolvedValueOnce(reply(null,status)).mockResolvedValueOnce(reply({
    ...diagnostics,items:[],affected_refs:{},failure_buckets:Object.fromEntries(categories.map(k=>[k,0])),failed:0,errors:0,passed:6,
  })));
  render(view(passedReport));
  await user.click(screen.getByRole('button',{name:'失败诊断'}));
  const alert=await screen.findByRole('alert');
  expect(alert).toHaveTextContent(status===409?'评测尚未完成':status===403?'无权查看':'找不到评测运行');
  expect(alert).not.toHaveTextContent('内部详情');
  await user.click(screen.getByRole('button',{name:'重试'}));
  expect(await screen.findByText('本次运行没有失败题。')).toBeVisible();
});

it('invokes onUnauthorized on active 401 and discards late 401 when switching runs/projects',async()=>{
  const user=userEvent.setup();
  const onUnauthorized=vi.fn();
  vi.stubGlobal('fetch',vi.fn(async()=>reply(null,401)));
  render(view(passedReport,null,onUnauthorized));
  await user.click(screen.getByRole('button',{name:'失败诊断'}));
  expect(await screen.findByRole('alert')).toHaveTextContent('登录已失效');
  expect(onUnauthorized).toHaveBeenCalledTimes(1);

  cleanup();
  onUnauthorized.mockClear();
  const pending:Array<(response:Response)=>void>=[];
  const signals:AbortSignal[]=[];
  vi.stubGlobal('fetch',vi.fn((path:string,init:RequestInit)=>{
    if(pending.length<2){
      signals.push(init.signal!);
      return new Promise<Response>(resolve=>pending.push(resolve));
    }
    return Promise.resolve(path.endsWith('/compare')?reply(null,409):reply({...diagnostics,run_id:'third'}));
  }));
  const app=render(view(candCompareReport,baseCompareReport,onUnauthorized));
  await user.click(screen.getByRole('button',{name:'失败诊断'}));
  expect(screen.getAllByText('正在加载…')).toHaveLength(2);
  app.rerender(view({...current,run_id:'third'},baseCompareReport,onUnauthorized));
  expect(await screen.findByRole('alert')).toHaveTextContent('评测尚未完成');
  await user.click(screen.getByRole('button',{name:'失败诊断'}));
  expect(await screen.findByText(/脱敏题0/)).toBeVisible();
  expect(signals.every(signal=>signal.aborted)).toBe(true);
  await act(async()=>{
    pending[0](reply(comparison));
    pending[1](reply(null,401));
  });
  expect(onUnauthorized).not.toHaveBeenCalled();
  expect(screen.getByRole('alert')).toHaveTextContent('评测尚未完成');
  expect(screen.getByText(/脱敏题0/)).toBeVisible();
  app.rerender(view({...current,run_id:'third',project_id:'proj_b'},null,onUnauthorized));
  expect(screen.queryByText(/脱敏题0/)).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('loads isolated diagnostics on demand and filters all six buckets independently of unauthorized cases',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',vi.fn(async()=>reply(diagnostics)));
  render(view());
  expect(fetch).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button',{name:'失败诊断'}));
  const panel=within(screen.getByRole('region',{name:'失败诊断'}));
  expect(await panel.findByText(/不写入生产 Feedback/)).toBeVisible();
  expect(await panel.findByText('未授权 1')).toBeVisible();
  expect(panel.getByText('metric:net_amt · 6')).toBeVisible();
  expect(panel.getAllByRole('article')).toHaveLength(6);
  for(const [i,label] of ['检索缺失','SQL 校验失败','执行失败','结果不一致','澄清受阻','超时或系统错误'].entries()){
    await user.click(panel.getByRole('button',{name:label+' 1'}));
    const card=panel.getByRole('article');
    for(const text of [`脱敏题${i}`,label,'执行失败',errorCodes[categories[i]],'concept:carrier','执飞','核对版本']){
      expect(card).toHaveTextContent(text);
    }
    expect(card).not.toHaveTextContent('原题');
    expect(panel.getByText('未授权 1')).toBeVisible();
  }
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith('/api/v1/evaluations/proj_a/runs/new/diagnostics',expect.objectContaining({method:'GET'}));
});
