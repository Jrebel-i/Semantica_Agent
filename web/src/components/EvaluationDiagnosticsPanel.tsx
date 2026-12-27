import {useCallback, useEffect, useRef, useState, type ReactNode} from 'react';
import type {components} from '../api/schema.generated';
import {RequestGenerationGuard, type ApiRequestOptions, type ApiResult} from '../lib/apiClient';
import {Button} from './ui/Button';
import {Notice} from './ui/Notice';
import {Panel} from './ui/Panel';
import {StatusBadge} from './ui/StatusBadge';
import {ChevronDown} from 'lucide-react';
import {compareRuns, getDiagnostics} from '../lib/evaluationDiagnosticsApi';

type Schema = components['schemas'];
type Category = Schema['Failure']['failure_category'];
type DiffStatus = Schema['Difference']['status'];
type Props = {
  report: Schema['EvalReport'];
  baseline: Schema['EvalReport'] | null;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
  onComparison?: (comparison: Schema['ComparisonReport'] | null) => void;
};
const categories: Record<Category,string> = {
  retrieval_missing:'检索缺失', sql_validation_failed:'SQL 校验失败', execution_failed:'执行失败',
  result_mismatch:'结果不一致', clarification_blocked:'澄清受阻', timeout_or_system_error:'超时或系统错误',
};
const categoryKeys = Object.keys(categories) as Category[];
const diffStatuses = new Set<DiffStatus>([
  'improved', 'regressed', 'unchanged_pass', 'unchanged_fail',
  'case_drifted', 'baseline_only', 'candidate_only', 'unauthorized',
]);
const card = 'space-y-2 border-t border-[var(--line)] pt-3';
const errors: Record<number,string> = {
  401:'登录已失效，请重新登录。', 403:'无权查看评测数据，请核对项目权限。',
  404:'找不到评测运行，请重新选择报告。', 409:'评测尚未完成或条件已变化，请刷新报告后重试。',
};

const isPlain = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const isCount = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
const isScore = (value: unknown): value is number | null =>
  value === null || (typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1);
const isOptBool = (value: unknown): value is boolean | null => value === null || typeof value === 'boolean';
const isCategory = (value: unknown): value is Category =>
  typeof value === 'string' && Object.hasOwn(categories, value);
const isOptCategory = (value: unknown): value is Category | null => value === null || isCategory(value);
const isIncomplete = (report: Schema['EvalReport']) =>
  report.unfinished > 0 || report.items.some(item => item.status === 'pending_confirmation');

function validSide(present: boolean, passed: unknown, score: unknown, category: unknown): boolean {
  if (!isOptBool(passed) || !isScore(score) || !isOptCategory(category)) return false;
  if (!present || score === null) return passed === null && score === null && category === null;
  if (typeof passed !== 'boolean') return false;
  return passed ? (score === 1 && category === null) : (score < 1 && isCategory(category));
}

function validDiagnostics(data: unknown, report: Schema['EvalReport']): data is Schema['Diagnostics'] {
  if (!isPlain(data)) return false;
  if (data.run_id !== report.run_id || data.release_id !== report.release_id) return false;
  if (!isCount(data.total) || !isCount(data.passed) || !isCount(data.unauthorized) ||
      !isCount(data.failed) || !isCount(data.errors) || !isCount(data.unfinished)) return false;
  if (data.unfinished !== 0 || data.total !== report.total) return false;
  if (data.passed + data.failed + data.errors + data.unauthorized !== data.total) return false;
  const expectedErrors = report.items.filter(item => item.status === 'failed').length;
  const expectedUnauthorized = report.items.filter(item => item.status === 'unauthorized').length;
  if (data.errors !== expectedErrors || data.errors !== report.failed ||
      data.unauthorized !== expectedUnauthorized || data.unauthorized !== report.unauthorized) return false;
  if (!isPlain(data.failure_buckets) || !isPlain(data.affected_refs) || !Array.isArray(data.items)) return false;
  const buckets = data.failure_buckets;
  if (Object.keys(buckets).length !== categoryKeys.length ||
      categoryKeys.some(key => !Object.hasOwn(buckets, key) || !isCount(buckets[key]))) {
    return false;
  }
  const results = new Map(report.items.map(item => [item.case_id, item]));
  const seen = new Set<string>();
  const bucketCounts = Object.fromEntries(categoryKeys.map(k => [k, 0])) as Record<Category, number>;
  const refCounts = new Map<string, number>();
  let itemErrors = 0;
  for (const item of data.items) {
    if (!isPlain(item) || typeof item.case_id !== 'string' || seen.has(item.case_id)) return false;
    seen.add(item.case_id);
    const parent = results.get(item.case_id);
    if (!parent || !['failed', 'completed'].includes(parent.status)) return false;
    if (parent.status === 'failed') itemErrors += 1;
    if (item.release_id !== report.release_id || typeof item.question !== 'string' ||
        typeof item.suggested_next_action !== 'string') return false;
    if (typeof item.score !== 'number' || !Number.isFinite(item.score) || item.score < 0 || item.score > 1) return false;
    if (!isCategory(item.failure_category)) return false;
    if (!Array.isArray(item.referenced_entities) ||
        item.referenced_entities.some(ref => typeof ref !== 'string')) return false;
    if (new Set(item.referenced_entities).size !== item.referenced_entities.length) return false;
    for (const ref of item.referenced_entities) refCounts.set(ref, (refCounts.get(ref) ?? 0) + 1);
    bucketCounts[item.failure_category] += 1;
  }
  if (data.items.length !== data.failed + data.errors || itemErrors !== data.errors) return false;
  if (categoryKeys.some(key => buckets[key] !== bucketCounts[key])) return false;
  const reportedRefs = Object.entries(data.affected_refs);
  if (reportedRefs.length !== refCounts.size) return false;
  for (const [ref, count] of reportedRefs) {
    if (!isCount(count) || refCounts.get(ref) !== count) return false;
  }
  return true;
}

function validComparison(
  data: unknown,
  baseline: Schema['EvalReport'],
  report: Schema['EvalReport'],
): data is Schema['ComparisonReport'] {
  if (!isPlain(data) || !isPlain(data.baseline_run) || !isPlain(data.candidate_run) ||
      !isPlain(data.summary) || !Array.isArray(data.items)) return false;
  if (data.baseline_run.run_id !== baseline.run_id || data.baseline_run.release_id !== baseline.release_id ||
      !isCount(data.baseline_run.unauthorized)) return false;
  if (data.candidate_run.run_id !== report.run_id || data.candidate_run.release_id !== report.release_id ||
      !isCount(data.candidate_run.unauthorized)) return false;
  const s = data.summary;
  if (!isCount(s.matched_total) || !isCount(s.improved) || !isCount(s.regressed) ||
      !isCount(s.unchanged_pass) || !isCount(s.unchanged_fail) || !isCount(s.case_drifted) ||
      !isCount(s.baseline_only) || !isCount(s.candidate_only)) return false;
  if (s.matched_total !== s.improved + s.regressed + s.unchanged_pass + s.unchanged_fail) return false;
  const baseMap = new Map(baseline.items.map(item => [item.case_id, item]));
  const candMap = new Map(report.items.map(item => [item.case_id, item]));
  const unionIds = new Set([...baseMap.keys(), ...candMap.keys()]);
  const seen = new Set<string>();
  const tally: Record<DiffStatus, number> = {
    improved: 0, regressed: 0, unchanged_pass: 0, unchanged_fail: 0,
    case_drifted: 0, baseline_only: 0, candidate_only: 0, unauthorized: 0,
  };
  let baseUnauth = 0;
  let candUnauth = 0;
  for (const item of data.items) {
    if (!isPlain(item) || typeof item.case_id !== 'string' || seen.has(item.case_id) ||
        !unionIds.has(item.case_id)) return false;
    seen.add(item.case_id);
    if (typeof item.status !== 'string' || !diffStatuses.has(item.status as DiffStatus)) return false;
    const status = item.status as DiffStatus;
    const baseItem = baseMap.get(item.case_id);
    const candItem = candMap.get(item.case_id);
    const hasBase = status !== 'candidate_only';
    const hasCand = status !== 'baseline_only';
    if (hasBase !== Boolean(baseItem) || hasCand !== Boolean(candItem)) return false;
    if (!validSide(hasBase, item.baseline_passed, item.baseline_score, item.baseline_failure_category)) return false;
    if (!validSide(hasCand, item.candidate_passed, item.candidate_score, item.candidate_failure_category)) return false;
    if (hasBase && hasCand && baseItem!.revision !== candItem!.revision && status !== 'case_drifted') return false;
    if (hasBase && (item.baseline_score === null) !== (baseItem?.status === 'unauthorized')) return false;
    if (hasCand && (item.candidate_score === null) !== (candItem?.status === 'unauthorized')) return false;
    if (status === 'improved' && !(item.baseline_passed === false && item.candidate_passed === true)) return false;
    if (status === 'regressed' && !(item.baseline_passed === true && item.candidate_passed === false)) return false;
    if (status === 'unchanged_pass' && !(item.baseline_passed === true && item.candidate_passed === true)) return false;
    if (status === 'unchanged_fail' && !(item.baseline_passed === false && item.candidate_passed === false)) return false;
    if (status === 'unauthorized' && item.baseline_score !== null && item.candidate_score !== null) return false;
    if (hasBase && item.baseline_score === null) baseUnauth += 1;
    if (hasCand && item.candidate_score === null) candUnauth += 1;
    tally[status] += 1;
  }
  if (seen.size !== unionIds.size) return false;
  if (data.baseline_run.unauthorized !== baseUnauth || data.candidate_run.unauthorized !== candUnauth) return false;
  return tally.improved === s.improved && tally.regressed === s.regressed &&
    tally.unchanged_pass === s.unchanged_pass && tally.unchanged_fail === s.unchanged_fail &&
    tally.case_drifted === s.case_drifted && tally.baseline_only === s.baseline_only &&
    tally.candidate_only === s.candidate_only;
}

function Load<T>({request, validate, onLoaded, children}:{
  request:(signal:AbortSignal)=>Promise<ApiResult<T>>;
  validate:(data:unknown)=>data is T;
  onLoaded?:(data:T | null)=>void;
  children:(data:T)=>ReactNode;
}) {
  const guard = useRef(new RequestGenerationGuard()).current;
  const loadedRef = useRef(onLoaded);
  loadedRef.current = onLoaded;
  const validateRef = useRef(validate);
  validateRef.current = validate;
  const [attempt,retry] = useState(0);
  const [response,setResponse] = useState<{request:typeof request; result:ApiResult<T>}>();
  useEffect(()=>{
    loadedRef.current?.(null);
    const {generation,signal} = guard.next();
    void request(signal).then(result=>{
      if (!guard.isCurrent(generation)) return;
      setResponse({request,result});
      loadedRef.current?.(result.ok && validateRef.current(result.data) ? result.data : null);
    });
    return ()=>guard.abort();
  },[guard,request,attempt]);
  if (response?.request !== request) return <p role="status">正在加载…</p>;
  const {result} = response;
  if (result.ok && validate(result.data)) return <>{children(result.data)}</>;
  return <Notice tone="danger" action={<Button size="sm" onClick={()=>{setResponse(undefined);retry(n=>n+1);}}>重试</Button>}>
    {errors[result.httpStatus] ?? '无法核对评测数据，请重试。'}{result.requestId && ` request_id: ${result.requestId}`}
  </Notice>;
}

function Filters<K extends string>({labels,counts,value,select,label}:{
  labels:Record<K,string>; counts:Record<K,number>; value:string; select:(key:string)=>void; label:string;
}) {
  return <div role="group" aria-label={label} className="flex flex-wrap gap-2">
    <Button size="sm" variant={!value?'primary':'secondary'} aria-pressed={!value} onClick={()=>select('')}>全部</Button>
    {(Object.entries(labels) as [K, string][]).map(([key,name])=><Button key={key} size="sm" variant={value===key?'primary':'secondary'} aria-pressed={value===key}
      onClick={()=>select(key)}>{name} {counts[key]}</Button>)}
  </div>;
}

function Failures({data,results}:{data:Schema['Diagnostics']; results:Map<string,Schema['EvalResult']>}) {
  const [filter,select] = useState('');
  const items = data.items.filter(item=>!filter || item.failure_category===filter);
  const refs = Object.entries(data.affected_refs);
  const buckets = data.failure_buckets as Record<Category, number>;
  return <>
    <div className="flex flex-wrap items-center gap-2 tabular-nums">
      共 {data.total} 题
      <StatusBadge tone="green">通过 {data.passed}</StatusBadge>
      <StatusBadge tone="amber">不通过 {data.failed}</StatusBadge>
      <StatusBadge tone="danger">执行失败 {data.errors}</StatusBadge>
      <StatusBadge tone="neutral">未授权 {data.unauthorized}</StatusBadge>
    </div>
    <Filters label="失败分桶" labels={categories} counts={buckets} value={filter} select={select}/>
    <div className="flex flex-wrap items-center gap-2">影响资产
      {refs.length ? refs.map(([ref,count])=><code key={ref} className="rounded bg-[var(--rail)] px-2 py-1">{ref} · {count}</code>) : '无'}
    </div>
    {!items.length && <p role="status">{filter?'该分桶暂无失败题。':'本次运行没有失败题。'}</p>}
    {items.map(item=>{
      const result = results.get(item.case_id);
      return <article className={card} key={item.case_id}>
        <h4 className="font-semibold">{item.case_id} · {item.question}</h4>
        <p className={result?.status==='failed'?'font-medium text-[var(--danger)]':'font-medium text-[var(--sub)]'}>{categories[item.failure_category]} · {result?.status==='failed'?'执行失败':'已完成 · 不通过'} · 得分 {item.score}</p>
        {result?.error_code && <p>错误码 <code>{result.error_code}</code></p>}
        <p>缺失引用 · {result?.missing_refs.join('、') || '无'}</p>
        <p>缺失澄清选项 · {result?.missing_choices.join('、') || '无'}</p>
        <p className="text-[var(--muted)]">{item.suggested_next_action}</p>
      </article>;
    })}
  </>;
}

const changes = {
  improved:'提升', regressed:'退步', unchanged:'持平', candidate_only:'仅当前',
  baseline_only:'仅基准', case_drifted:'题目修订漂移', unauthorized:'未授权',
};
type Difference = Schema['Difference'];
type FilterKey = keyof typeof changes;

function bucketOf(item:Difference):FilterKey {
  return item.status==='unchanged_pass' || item.status==='unchanged_fail' ? 'unchanged' : item.status;
}

function Side({item,side,release,failed}:{item:Difference; side:'baseline'|'candidate'; release:string; failed:boolean}) {
  const absent = item.status===(side==='baseline'?'candidate_only':'baseline_only');
  const score = item[`${side}_score`];
  const category = item[`${side}_failure_category`];
  return <div className="rounded-lg bg-[var(--rail)] p-3">
    <p className="text-xs text-[var(--muted)]">{side==='baseline'?'基准':'当前'} {release}</p>
    <p>{absent?'无此题':score===null?'未授权':<>
      {failed?'执行失败':item[`${side}_passed`]?'通过':'不通过'} · 得分 {score}{category && ` · ${categories[category]}`}
    </>}</p>
  </div>;
}

function Comparison({data,baseline,report}:{data:Schema['ComparisonReport'];baseline:Schema['EvalReport'];report:Schema['EvalReport']}) {
  const failedIds=(run:Schema['EvalReport'])=>new Set(run.items.filter(item=>item.status==='failed').map(item=>item.case_id));
  const baseErrors=failedIds(baseline);
  const currentErrors=failedIds(report);
  const [filter,select] = useState('');
  const {summary,baseline_run,candidate_run} = data;
  const counts: Record<FilterKey, number> = {
    improved: summary.improved,
    regressed: summary.regressed,
    unchanged: summary.unchanged_pass + summary.unchanged_fail,
    baseline_only: summary.baseline_only,
    candidate_only: summary.candidate_only,
    case_drifted: summary.case_drifted,
    unauthorized: data.items.filter(item => item.status === 'unauthorized').length,
  };
  const rows = data.items
    .map(item => ({item, change: bucketOf(item)}))
    .filter(row => !filter || row.change === filter);
  return <>
    <p>基准 {baseline_run.release_id}（未授权 {baseline_run.unauthorized}） → 当前 {candidate_run.release_id}（未授权 {candidate_run.unauthorized}）</p>
    <p className="text-[var(--muted)]">同题同修订可比 {summary.matched_total} 题。服务端保留单侧题与修订漂移归类，同修订未授权单列展示。</p>
    <Filters label="结果变化" labels={changes} counts={counts} value={filter} select={select}/>
    {!rows.length && <p role="status">暂无符合条件的对比结果。</p>}
    {rows.map(({item,change})=><article key={item.case_id} className={card}>
      <h4 className="font-semibold">{item.case_id} · <StatusBadge tone={change==='regressed'?'danger':change==='improved'?'green':change==='case_drifted'?'amber':'neutral'}>{changes[change]}</StatusBadge></h4>
      <div className="grid gap-2 sm:grid-cols-2">
        <Side item={item} side="baseline" release={baseline_run.release_id} failed={baseErrors.has(item.case_id)}/>
        <Side item={item} side="candidate" release={candidate_run.release_id} failed={currentErrors.has(item.case_id)}/>
      </div>
    </article>)}
  </>;
}

function Regression({report,baseline,onUnauthorized,onComparison}:Props & {baseline:Schema['EvalReport']}) {
  const compare = useCallback((signal:AbortSignal)=>compareRuns(report.project_id,{
    baseline_eval_run_id:baseline.run_id, candidate_eval_run_id:report.run_id,
  },{signal,onUnauthorized}),[report,baseline,onUnauthorized]);
  const validate = useCallback((data:unknown):data is Schema['ComparisonReport']=>
    validComparison(data,baseline,report),[baseline,report]);
  const sameReleaseOrRun = baseline.release_id===report.release_id || baseline.run_id===report.run_id;
  const incomplete = isIncomplete(report) || isIncomplete(baseline);
  useEffect(()=>{
    if (sameReleaseOrRun || incomplete) onComparison?.(null);
  },[sameReleaseOrRun,incomplete,onComparison]);
  return <Panel aria-label="发布版本回归对比" title="发布版本回归对比" className="space-y-3">
    {sameReleaseOrRun ?
      <p role="status">请选择不同发布版本的两次运行。</p> :
      incomplete ?
      <p role="status">评测运行尚未完成，请在基准与当前运行均完成后刷新查看服务端回归对比。</p> :
      <Load request={compare} validate={validate} onLoaded={onComparison}>
        {data=><Comparison data={data} baseline={baseline} report={report}/>}
      </Load>}
  </Panel>;
}

export function EvaluationDiagnosticsPanel({report,baseline,onUnauthorized,onComparison}:Props) {
  const [open,setOpen] = useState(false);
  const diagnose = useCallback((signal:AbortSignal)=>getDiagnostics(report.project_id,report.run_id,{signal,onUnauthorized}),
    [report,onUnauthorized]);
  const validate = useCallback((data:unknown):data is Schema['Diagnostics']=>
    validDiagnostics(data,report),[report]);
  useEffect(()=>{
    if (!baseline || baseline.project_id !== report.project_id) onComparison?.(null);
  },[baseline,report.project_id,onComparison]);
  return <>
    {baseline?.project_id===report.project_id &&
      <Regression report={report} baseline={baseline} onUnauthorized={onUnauthorized} onComparison={onComparison}/>}
    <Panel aria-label="失败诊断" className="space-y-3">
      <Button variant="ghost" aria-expanded={open} trailingIcon={<ChevronDown size={16} className={open?'rotate-180':''}/>}
        onClick={()=>setOpen(!open)}>失败诊断</Button>
      {open && <>
        <p className="text-[var(--muted)]">评测诊断只读，不写入生产 Feedback 或演进队列。</p>
        {isIncomplete(report) ?
          <p role="status">评测运行尚未完成，完成后可查看失败诊断。</p> :
          <Load request={diagnose} validate={validate}>{data=>{
            const results = new Map(report.items.map(item=>[item.case_id,item]));
            return <Failures data={data} results={results}/>;
          }}</Load>}
      </>}
    </Panel>
  </>;
}
