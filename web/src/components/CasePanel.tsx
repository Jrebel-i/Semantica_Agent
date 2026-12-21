import {ClipboardCheck, Plus, Upload} from 'lucide-react';
import {EmptyState} from './ui/EmptyState';
import {StatusBadge} from './ui/StatusBadge';
import {useDraftDismissal} from './useDraftDismissal';
import {CaseImport} from './CaseImport';
import {GoldForm} from './GoldForm';
import type {Gold} from '../lib/caseGold';
import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard,type ApiRequestOptions} from '../lib/apiClient';
import {AccessibleModal} from './AccessibleModal';

type Item=components['schemas']['CaseItem'];
type Page=components['schemas']['EvalCasePage'];
type Props={onRelease?:(id:string|null)=>void;onEligibility?:(eligible:boolean)=>void;onDenied?:(id:string|null)=>void;selection?:{ids:string[];change:(ids:string[],row?:Item)=>void};project:components['schemas']['ProjectItem'];onUnauthorized?:ApiRequestOptions['onUnauthorized']};
type Action='approve'|'disable'|'enable'|'edit';
const labels={pending_review:'待审未启用',approved:'已启用',disabled:'已停用'};
const control='h-[36px] rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 text-[13px] transition-colors hover:bg-[var(--hover)] disabled:opacity-50';
const primary='inline-flex h-[36px] items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 text-[13px] font-medium text-white transition-colors hover:bg-[var(--primary-hover)] disabled:opacity-50';

export function CasePanel(props:Props){
  return <CaseList key={props.project.project_id} {...props}/>;
}

function CaseList({project,onUnauthorized,selection,onDenied,onEligibility,onRelease}:Props){
  const [dirty,setDirty]=useState(false);
  const [denied,setDenied]=useState(false);
  const base='/api/v1/eval/'+encodeURIComponent(project.project_id)+'/cases';
  const writable=project.status==='active';
  const warehouse=project.type==='warehouse';
  const guard=useRef(new RequestGenerationGuard());
  const [keyword,setKeyword]=useState('');
  const [query,setQuery]=useState({page:'1',page_size:'20',keyword:'',status:''});
  const [page,setPage]=useState<Page|null>(null);
  const [item,setItem]=useState<Item|null>(null);
  const [editing,setEditing]=useState(false);
  const [creating,setCreating]=useState<'single'|'batch'|null>(null);
  const [notice,setNotice]=useState('');
  const [writing,setWriting]=useState(false);
  const exit=useDraftDismissal(dirty,writing,close);
  const [loading,setLoading]=useState(true);
  const [requestId,setRequestId]=useState<string|null>(null);
  const [problem,setProblem]=useState('');
  const [conflict,setConflict]=useState(false);
  const missingGold=!item?.gold.expected_answer.trim() && !item?.gold.references?.length;
  const filter=useRef<HTMLSelectElement>(null);

  useEffect(()=>{
    const requests=guard.current;
    const {signal}=requests.next();
    setPage(null);
    setLoading(true);
    setProblem('');
    const params=new URLSearchParams(query);
    if(!query.status) params.delete('status');
    void apiRequest<Page>(base+'?'+params,{signal,onUnauthorized,cache:'no-store'}).then(res=>{
      if(signal.aborted) return;
      setLoading(false);
      setRequestId(res.requestId);
      if([401,403].includes(res.httpStatus)) return deny(res.requestId);
      if(!res.ok || !res.data || !Array.isArray(res.data.items) ||
        res.data.items.some(row=>row.project_id!==project.project_id)){
        return setProblem('题库加载失败，请刷新重试。');
      }
      if(!res.data.items.length && Number(query.page)>1 && res.data.total_pages<Number(query.page)){
        return setQuery({...query,page:String(Math.max(1,res.data.total_pages))});
      }
      onRelease?.(res.data.current_release_id ?? null);
      setPage(res.data);
    });
    return ()=>requests.abort();
  },[query,base,onUnauthorized,project.project_id,onRelease]);

  useEffect(()=>{
    // A filtered or paginated page cannot establish the absence of enabled cases elsewhere.
    const complete=!query.keyword && !query.status && page && page.total_pages<=1;
    const available=!!page && (!complete || page.items.some(row=>row.status==='approved'));
    onEligibility?.(available);
    return ()=>onEligibility?.(false);
  },[page,query,onEligibility]);

  useEffect(()=>{
    // The dialog trigger may disappear when a write changes the filtered list.
    if(notice) filter.current?.focus();
  },[notice]);

  function deny(id:string|null){
    setRequestId(id);
    guard.current.abort();
    setDenied(true);
    setDirty(false);
    setPage(null);
    setItem(null);
    setCreating(null);
    onDenied?.(id);
  }

  function close(){
    if(writing) return;
    setDirty(false);
    setItem(null);
    setEditing(false);
    setProblem('');
    if(conflict){
      setNotice('题库已请求刷新，请核对最新修订。');
      setQuery({...query});
    }
    setConflict(false);
  }

  async function change(action:Action,gold?:Gold){
    if(writing || !item || !writable || conflict) return;
    setWriting(true);
    setNotice('');
    setProblem('');
    const {signal}=guard.current.next();
    const result=await apiRequest<Item>(base+'/'+encodeURIComponent(item.case_id),{
      method:'PUT',body:{action,expected_revision:item.revision,gold},signal,onUnauthorized,cache:'no-store',
    });
    if(signal.aborted) return;
    setWriting(false);
    setRequestId(result.requestId);
    if([401,403].includes(result.httpStatus)) return deny(result.requestId);
    if([404,409].includes(result.httpStatus)){
      setConflict(true);
      return setProblem('题目版本已变化，请复制需要保留的内容，关闭后重新核对最新修订。');
    }
    if(result.httpStatus===422) return setProblem('请核对金标、引用和项目类型，移除敏感内容后再试。');
    const row=result.data;
    if(!result.ok || !row || row.project_id!==project.project_id || row.case_id!==item.case_id || row.revision<=item.revision ||
      row.status!==({edit:'pending_review',approve:'approved',enable:'approved',disable:'disabled'} as const)[action]){
      return setProblem('操作未确认，请刷新题库核对。');
    }
    setDirty(false);
    selection?.change(selection.ids.filter(id=>id!==row.case_id));
    setEditing(false);
    // A changed question may leave the search, and updated_at determines page order.
    if(query.status || query.keyword || (page && page.total_pages>1)){
      setItem(null);
      setNotice('题目已更新，已保留原筛选条件。');
      setQuery({...query});
      return;
    }
    setItem(row);
    setPage(current=>current && {...current,items:[row,...current.items.filter(old=>old.case_id!==row.case_id)]});
  }

  const trace=requestId?' request_id: '+requestId:'';
  if(denied) return <p role="alert">无权操作当前项目题库。{trace}</p>;
  return <section className="space-y-4 text-sm [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0 flex-1">
        <h2 className="text-[16px] font-semibold">题库管理 · {project.name}</h2>
        <p className="mt-0.5 text-[13px] text-[var(--muted)]">新题待审、未运行，审定后启用。题库状态不代表评测结果，停用不影响历史报告。</p>
      </div>
      {page && writable && <div className="flex shrink-0 flex-wrap items-center gap-2">
        <button className={primary} onClick={()=>{setCreating('single');setNotice('');}}><Plus size={14} aria-hidden="true"/>新增题目</button>
        <button className={control+' inline-flex items-center gap-1.5'} onClick={()=>{setCreating('batch');setNotice('');}}><Upload size={14} aria-hidden="true"/>批量导入</button>
      </div>}
    </div>
    <form onSubmit={e=>{e.preventDefault();setQuery({...query,page:'1',keyword:keyword.trim()});}}>
      <fieldset className="flex min-w-0 flex-wrap items-center gap-2" disabled={writing}>
        <input className={control+' min-w-[200px] flex-1'} type="search" aria-label="搜索题库" placeholder="搜索问题或题号"
          value={keyword} maxLength={160} onChange={e=>setKeyword(e.target.value)}/>
        <select ref={filter} className={control} aria-label="题目状态" value={query.status}
          onChange={e=>setQuery({...query,page:'1',keyword:keyword.trim(),status:e.target.value})}>
          <option value="">全部状态</option>
          {Object.entries(labels).map(([key,label])=><option key={key} value={key}>{label}</option>)}
        </select>
        <button className={primary}>搜索</button>
        <button className={control} type="button" onClick={()=>setQuery({...query})}>刷新题库</button>
      </fieldset>
    </form>
    {notice && <p role="status" className="rounded-xl bg-[var(--tint)] px-3.5 py-2.5 text-[13px] text-[var(--accent)]">{notice}</p>}
    {page && writable && !query.keyword && !query.status && page.total_pages<=1 && !page.items.some(row=>row.status==='approved') &&
      <p className="text-[13px] text-[var(--muted)]">未运行 · 请先审定并启用题目。</p>}
    {creating && writable && <CaseImport base={base} project={project} batch={creating==='batch'}
      onUnauthorized={onUnauthorized} onClose={()=>setCreating(null)}
      onDenied={deny}
      onSaved={count=>{
        setCreating(null);
        setKeyword('');
        setNotice('已新增 '+count+' 题，待审未启用。');
        setQuery({...query,page:'1',keyword:'',status:''});
      }}/>}
    {loading && <p role="status" className="text-[13px] text-[var(--muted)]">正在读取题库…</p>}
    {!item && problem && <p role="alert" className="rounded-xl bg-[var(--rose)] px-3.5 py-2.5 text-[13px] text-[var(--danger)]">{problem}{trace}</p>}
    {page && <>
      {!page.items.length && (
        <div role="status">
          <EmptyState icon={<ClipboardCheck size={24} />} title="没有符合条件的题目。"
            description={writable ? '点击右上角「新增题目」或「批量导入」创建评测用例，也可从历史工单转入。' : '当前筛选条件下暂无评测用例。'} />
        </div>
      )}
      {page.items.length > 0 && <div className="space-y-2">
      {page.items.map(row=><div key={row.case_id} className="flex items-center gap-3">
        {selection && row.status==='approved' && <input className="size-4 shrink-0 accent-[var(--primary)]" type="checkbox"
          aria-label={'选择 '+row.case_id} checked={selection.ids.includes(row.case_id)}
          disabled={selection.ids.length>=100 && !selection.ids.includes(row.case_id)}
          onChange={e=>selection.change(e.target.checked?[...selection.ids,row.case_id]:selection.ids.filter(id=>id!==row.case_id),row)}/>}
        <button className="flex w-full flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] px-4 py-3.5 text-left transition-colors hover:bg-[var(--tint2)]/60"
        onClick={()=>{setItem(row);setNotice('');}}>
        <span className="min-w-0 flex-1">
          <span className="text-xs text-[var(--muted)]">{row.case_id} · 修订 {row.revision} · {row.ticket_id?'工单 '+row.ticket_id:'人工录入'}</span>
          <strong className="mt-1 block text-[15px] font-medium text-[var(--ink)]">{row.gold.question}</strong>
        </span>
        <StatusBadge tone={row.status==='approved'?'green':row.status==='pending_review'?'amber':'neutral'}>
          {labels[row.status]} ›
        </StatusBadge>
      </button></div>)}
      </div>}
      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--line)] pt-3 text-xs text-[var(--muted)]">
        <span>共 {page.total} 题{page.total_pages>0 && ' · 第 '+page.page+' / '+page.total_pages+' 页'}</span>
        <div className="flex items-center gap-2">
          <button className={control} disabled={page.page<=1} onClick={()=>setQuery({...query,page:String(page.page-1)})}>上一页</button>
          <button className={control} disabled={page.page>=page.total_pages} onClick={()=>setQuery({...query,page:String(page.page+1)})}>下一页</button>
        </div>
      </div>
    </>}
    <AccessibleModal open={!!item} title="核对题目金标" maxWidthClass="max-w-2xl" onClose={exit.dismiss}>
      {item && <section onChange={()=>setDirty(true)} className="space-y-3 [overflow-wrap:anywhere]">
        <p role="status">{item.case_id} · 修订 {item.revision} · {labels[item.status]} · {item.ticket_id?'来源工单 '+item.ticket_id:'人工录入'}</p>
        {editing?<GoldForm gold={item.gold} warehouse={warehouse} disabled={writing || conflict} onSave={gold=>void change('edit',gold)}/>:<>
        <h3 className="font-semibold">{item.gold.question}</h3>
        <dl className="space-y-2 whitespace-pre-wrap">
          <dt>期望回答</dt><dd>{item.gold.expected_answer || '未填写'}</dd>
          <dt>期望引用</dt><dd>{item.gold.references?.join('\n') || '未填写'}</dd>
          <dt>可接受澄清</dt><dd>{item.gold.clarifications?.join('\n') || '未填写'}</dd>
          {warehouse && item.gold.gold_sql && <>
            <dt>{item.gold.dialect} 金标 SQL</dt><dd><code>{item.gold.gold_sql}</code></dd>
            {item.gold.comparison && <>
              <dt>结果比较</dt><dd>{item.gold.comparison.columns.join('、')} · {item.gold.comparison.ordered?'按顺序':'忽略顺序'} · 容差 {item.gold.comparison.tolerance}</dd>
            </>}
          </>}
        </dl>
        <p className="text-xs text-[var(--muted)]">更新于 {item.updated_at}</p>
        {item.reviewer_id && <p>审定人 {item.reviewer_id} · {item.reviewed_at}</p>}

        {item.status==='pending_review' && missingGold && <p>请先补充期望回答或引用，再审定。</p>}
        {writable && <fieldset className="flex min-w-0 flex-wrap gap-2" disabled={writing || conflict}>
          <button className={control} onClick={()=>setEditing(true)}>编辑金标</button>
          {item.status==='pending_review' && <button className={primary} disabled={missingGold} onClick={()=>void change('approve')}>审定并启用</button>}
          {item.status==='approved' && <button className={control} onClick={()=>void change('disable')}>停用</button>}
          {item.status==='disabled' && <button className={primary} onClick={()=>void change('enable')}>重新启用</button>}
        </fieldset>}
        </>}
        {problem && <p role="alert">{problem}{trace}</p>}
      </section>}
    </AccessibleModal>
    {exit.confirmation}
  </section>;
}
