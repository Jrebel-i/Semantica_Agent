import {ClipboardCheck, Plus, Upload, RefreshCw} from 'lucide-react';
import {Button} from './ui/Button';
import {IconButton} from './ui/IconButton';
import {TextField,SelectField} from './ui/FormControls';
import {Notice} from './ui/Notice';
import {PageControls} from './ui/PageControls';
import {Panel} from './ui/Panel';
import {TableContainer} from './ui/TableContainer';
import {Toolbar} from './ui/Toolbar';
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
type Props={onPage?:(page:Page,meta?:{refreshed:boolean;completeApproved:boolean})=>void;onEligibility?:(eligible:boolean)=>void;onDenied?:(id:string|null)=>void;selection?:{ids:string[];change:(ids:string[],rows?:Item[])=>void};project:components['schemas']['ProjectItem'];onUnauthorized?:ApiRequestOptions['onUnauthorized']};
type Action='approve'|'disable'|'enable'|'edit';
const labels={pending_review:'待审未启用',approved:'已启用',disabled:'已停用'};


export function CasePanel(props:Props){
  return <CaseList key={props.project.project_id} {...props}/>;
}

function CaseList({project,onUnauthorized,selection,onDenied,onEligibility,onPage}:Props){
  const [dirty,setDirty]=useState(false);
  const [denied,setDenied]=useState(false);
  const base='/api/v1/eval/'+encodeURIComponent(project.project_id)+'/cases';
  const writable=project.status==='active';
  const warehouse=project.type==='warehouse';
  const guard=useRef(new RequestGenerationGuard());
  const refreshRequested=useRef(false);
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
    const wasRefresh=refreshRequested.current;
    setPage(null);
    setLoading(true);
    setProblem('');
    const params=new URLSearchParams(query);
    if(!query.status) params.delete('status');
    void apiRequest<Page>(base+'?'+params,{signal,onUnauthorized,cache:'no-store'}).then(res=>{
      if(signal.aborted) return;
      refreshRequested.current=false;
      setLoading(false);
      setRequestId(res.requestId);
      if([401,403].includes(res.httpStatus)) return deny(res.requestId);
      if(!res.ok || !res.data || !Array.isArray(res.data.items) ||
        res.data.items.some(row=>row.project_id!==project.project_id)){
        return setProblem('题库加载失败，请刷新重试。');
      }
      if(!res.data.items.length && Number(query.page)>1 && res.data.total_pages<Number(query.page)){
        if(wasRefresh) refreshRequested.current=true;
        return setQuery({...query,page:String(Math.max(1,res.data.total_pages))});
      }
      const completeApproved=!query.keyword && (query.status==='' || query.status==='approved') && res.data.total_pages<=1;
      onPage?.(res.data,{refreshed:wasRefresh,completeApproved});
      setPage(res.data);
    });
    return ()=>requests.abort();
  },[query,base,onUnauthorized,project.project_id,onPage]);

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
      refreshRequested.current=true;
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
  const enabled=page?.items.filter(row=>row.status==='approved') ?? [];
  const additions=enabled.filter(row=>!selection?.ids.includes(row.case_id));
  const overLimit=(selection?.ids.length ?? 0)+additions.length>100;
  if(denied) return <Notice tone="danger">无权操作当前项目题库。{trace}</Notice>;
  return <Panel variant="section" className="space-y-4 text-sm [overflow-wrap:anywhere]"
    title={`题库管理 · ${project.name}`} badge={page && <StatusBadge tone="neutral">共 {page.total} 题</StatusBadge>}
    description="新题待审、未运行，审定后启用。题库状态不代表评测结果，停用不影响历史报告。"
    actions={page && writable && <>
      <Button variant="primary" leadingIcon={<Plus size={16}/>} onClick={()=>{setCreating('single');setNotice('');}}>新增题目</Button>
      <Button leadingIcon={<Upload size={16}/>} onClick={()=>{setCreating('batch');setNotice('');}}>批量导入</Button>
    </>}>
    <form onSubmit={e=>{e.preventDefault();setQuery({...query,page:'1',keyword:keyword.trim()});}}>
      <fieldset className="min-w-0" disabled={writing}>
        <Toolbar className="items-end [&>div]:items-end" actions={selection && enabled.length>0 && <>
          {overLimit && <span>最多选 100 题，请逐题勾选</span>}
          <Button disabled={overLimit} onClick={()=>{
            if(additions.length) selection.change([...selection.ids,...additions.map(row=>row.case_id)],additions);
            else selection.change(selection.ids.filter(id=>!enabled.some(row=>row.case_id===id)));
          }}>{additions.length?'全选本页已启用题':'取消本页选择'}</Button>
        </>} selectionBar={selection && selection.ids.length>0 && <>
          <strong>跨页已选 {selection.ids.length} / 100 题</strong>
          <Button size="sm" variant="ghost" onClick={()=>selection.change([])}>清空选择</Button>
        </>}>
          <TextField id="case-search" label="搜索题库" size="medium" type="search" placeholder="搜索问题或题号" value={keyword} maxLength={160} onValue={setKeyword}/>
          <SelectField id="case-status" label="题目状态" size="medium" ref={filter} value={query.status}
            onChange={e=>setQuery({...query,page:'1',keyword:keyword.trim(),status:e.target.value})}>
            <option value="">全部状态</option>
            {Object.entries(labels).map(([key,label])=><option key={key} value={key}>{label}</option>)}
          </SelectField>
          <Button type="submit">搜索</Button>
          <IconButton label="刷新题库" onClick={()=>{refreshRequested.current=true;setQuery({...query});}}><RefreshCw size={16}/></IconButton>
        </Toolbar>
      </fieldset>
    </form>
    {notice && <Notice tone="success">{notice}</Notice>}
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
    {!item && problem && <Notice tone="danger">{problem}{trace}</Notice>}
    {page && <>
      {!page.items.length && (
        <div role="status">
          <EmptyState icon={<ClipboardCheck size={24} />} title="没有符合条件的题目。"
            description={writable ? '点击右上角「新增题目」或「批量导入」创建评测用例，也可从历史工单转入。' : '当前筛选条件下暂无评测用例。'} />
        </div>
      )}
      {page.items.length > 0 && <TableContainer aria-label="评测题库">
        <table className="min-w-[580px]">
          <thead><tr>{selection && <th className="w-16">选择</th>}<th>问题与修订</th><th className="w-1/5">来源</th><th className="w-36">审定状态</th></tr></thead>
          <tbody>{page.items.map(row=>{
            const checked=selection?.ids.includes(row.case_id);
            return <tr key={row.case_id} className={checked?'bg-[var(--tint)]':''}>
              {selection && <td>{row.status==='approved' && <input className="size-4 accent-[var(--primary)]" type="checkbox"
                aria-label={'选择 '+row.case_id} checked={checked} disabled={selection.ids.length>=100 && !checked}
                onChange={e=>selection.change(e.target.checked?[...selection.ids,row.case_id]:selection.ids.filter(id=>id!==row.case_id),e.target.checked?[row]:[])}/>}</td>}
              <td><Button variant="ghost" className="block w-full whitespace-normal px-0 text-left" onClick={()=>{setItem(row);setNotice('');}}>
                <strong className={`block text-[14px] text-[var(--accent)] ${checked?'font-semibold':'font-medium'}`}>{row.gold.question}</strong>
                <span className="text-xs text-[var(--muted)]">{row.case_id} · 修订 {row.revision}</span>
              </Button></td>
              <td>{row.ticket_id?'工单 '+row.ticket_id:'人工录入'}</td>
              <td><StatusBadge dot tone={row.status==='approved'?'green':row.status==='pending_review'?'amber':'neutral'}>{labels[row.status]}</StatusBadge></td>
            </tr>;
          })}</tbody>
        </table>
      </TableContainer>}
      <PageControls prefix="cases" page={page.page} totalPages={page.total_pages} busy={writing}
        setPage={update=>setQuery({...query,page:String(update(page.page))})}/>
    </>}
    <AccessibleModal open={!!item} title="核对题目金标" maxWidthClass="max-w-2xl" onClose={exit.dismiss}>
      {item && <section onChange={()=>setDirty(true)} className="space-y-3 [overflow-wrap:anywhere]">
        <p role="status">{item.case_id} · 修订 {item.revision} · {labels[item.status]} · {item.ticket_id?'来源工单 '+item.ticket_id:'人工录入'}</p>
        {editing?<GoldForm gold={item.gold} warehouse={warehouse} disabled={writing || conflict} onSave={gold=>void change('edit',gold)}/>:<>
        <h3 className="font-semibold">{item.gold.question}</h3>
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-3 whitespace-pre-wrap rounded-lg bg-[var(--tint2)] p-4 [&_dt]:text-[var(--sub)]">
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
          <Button onClick={()=>setEditing(true)}>编辑金标</Button>
          {item.status==='pending_review' && <Button variant="primary" disabled={missingGold} onClick={()=>void change('approve')}>审定并启用</Button>}
          {item.status==='approved' && <Button variant="danger" onClick={()=>void change('disable')}>停用</Button>}
          {item.status==='disabled' && <Button variant="primary" onClick={()=>void change('enable')}>重新启用</Button>}
        </fieldset>}
        </>}
        {problem && <Notice tone="danger">{problem}{trace}</Notice>}
      </section>}
    </AccessibleModal>
    {exit.confirmation}
  </Panel>;
}
