import { AccessibleModal } from './AccessibleModal';
import { ArrowRight, ChevronDown, Inbox, RefreshCw } from 'lucide-react';
import { Button } from './ui/Button';
import { SelectField, TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { PageControls } from './ui/PageControls';
import { Panel } from './ui/Panel';
import { Toolbar } from './ui/Toolbar';
import { Link, useInRouterContext } from 'react-router-dom';
import {transferTicket} from '../lib/evaluationDiagnosticsApi';
import { buildWorkbenchPath } from '../lib/routes';
import { EmptyState } from './ui/EmptyState';
import { StatusBadge } from './ui/StatusBadge';
import { PageHeader } from './ui/PageHeader';
import {Fragment,useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard,type ApiRequestOptions} from '../lib/apiClient';

type Ticket=components['schemas']['TicketItem'];
type Page=components['schemas']['PaginatedData_TicketItem_'];
type Action='remove'|'approve'|'promote-to-eval'|'evolution';
type Props={
  project:components['schemas']['ProjectItem'];
  canEvolve:boolean;
  canEvaluate?:boolean;
  onUnauthorized?:ApiRequestOptions['onUnauthorized'];
};

const labels={pending:'待审定',approved:'已审定',removed:'已移除 · 已停止召回'};
const filters={pending:'待审定',approved:'已审定',removed:'已移除',pending_eval:'未转题',in_eval:'已转题'};


export function TicketPanel(props:Props){
  return <ProjectTickets key={props.project.project_id} {...props}/>;
}

function ProjectTickets({project,canEvolve,canEvaluate=false,onUnauthorized}:Props){
  const evolutionPath=buildWorkbenchPath({projectId:project.project_id,view:'distillation',subView:'all'});
  const target=useRef<HTMLInputElement>(null);
  const [receipts,setReceipts]=useState(new Map<string,components['schemas']['EvolutionReceipt']>());
  const inRouter = useInRouterContext();
  const root='/api/v1/tickets/'+encodeURIComponent(project.project_id);
  const [keyword,setKeyword]=useState('');
  const [query,setQuery]=useState({page:'1',page_size:'20',keyword:'',status:''});
  const [page,setPage]=useState<Page|null>(null);
  const [selected,setSelected]=useState('');
  const [loading,setLoading]=useState(false);
  const [writing,setWriting]=useState(false);
  const [requestId,setRequestId]=useState<string|null>(null);
  const trace=requestId?' request_id: '+requestId:'';
  const [error,setError]=useState('');
  const [removing,setRemoving]=useState<Ticket|null>(null);
  const [denied,setDenied]=useState(false);
  const active=useRef<HTMLButtonElement>(null);
  const filter=useRef<HTMLSelectElement>(null);
  const guard=useRef(new RequestGenerationGuard());
  useEffect(()=>{
    setReceipts(new Map());
  },[project.project_id]);
  useEffect(()=>{
    const requests=guard.current;
    const {signal}=requests.next();
    setRemoving(null);
    setWriting(false);
    setPage(null);
    setSelected('');
    setLoading(true);
    setError('');
    const params=new URLSearchParams(query);
    if(!query.status) params.delete('status');
    void apiRequest<Page>(root+'?'+params,{signal,onUnauthorized,cache:'no-store'}).then(res=>{
      if(signal.aborted) return;
      setLoading(false);
      setRequestId(res.requestId);
      if([401,403].includes(res.httpStatus)) {setDenied(true);return setError('无权查看当前项目工单。');}
      if(!res.ok || !Array.isArray(res.data?.items) || res.data.items.some(row=>row.project_id!==project.project_id)){
        return setError('工单加载失败，请刷新重试。');
      }
      setPage(res.data);
    });
    return ()=>requests.abort();
  },[query,project.project_id,root,onUnauthorized]);

  async function change(ticket:Ticket,action:Action){
    if(writing || project.status!=='active') return;
    if(action==='promote-to-eval' && (!canEvaluate || ticket.status!=='approved' || ticket.case_id)) return;
    if(action==='evolution' && (!canEvolve || ticket.status!=='approved' || ticket.evolution_id)) return;
    const {signal}=guard.current.next();
    setWriting(true);
    setError('');
    const remove=action==='remove';
    const path=root+'/'+encodeURIComponent(ticket.ticket_id)+(remove?'':'/'+action);
    const ref=target.current?.value.trim();
    const res=action==='evolution'
      ? await transferTicket(project.project_id,ticket.ticket_id,ref?{target_entity_ref:ref}:undefined,{signal,onUnauthorized})
      : await apiRequest<Ticket>(path,{method:remove?'DELETE':'POST',signal,cache:'no-store',onUnauthorized});
    if(signal.aborted) return;
    setWriting(false);
    setRequestId(res.requestId);
    setRemoving(null);
    if([401,403].includes(res.httpStatus)){
      setPage(null);
      setDenied(true);
      return setError('无权操作当前项目工单。');
    }
    if([404,409].includes(res.httpStatus)){
      setPage(null);
      return setError('工单状态已变化，请刷新后再操作。');
    }
    if(action==='evolution' && res.httpStatus===422){
      return setError('目标语义引用无效或不在本工单引用范围内，请核对后重试。');
    }
    const data=typeof res.data==='object'?res.data:null;
    if(action==='evolution' && res.ok && data && 'feedback_id' in data && data.ticket_id===ticket.ticket_id &&
      typeof data.evolution_id==='string' && data.evolution_id.trim() && typeof data.feedback_id==='string' && data.feedback_id.trim()){
      setReceipts(prev=>new Map(prev).set(ticket.ticket_id,data));
      setPage(prev=>prev && {...prev,items:prev.items.map(old=>old.ticket_id===ticket.ticket_id?
        {...old,evolution_id:data.evolution_id}:old)});
      return;
    }
    const row=action!=='evolution' && data && 'project_id' in data ? data : null;
    if(!res.ok || !row || row.ticket_id!==ticket.ticket_id || row.project_id!==project.project_id){
      setPage(null);
      return setError('工单操作未确认，请刷新后重试。');
    }
    if((query.status==='pending_eval' && (row.case_id || row.status==='removed')) ||
      (['pending','approved','removed'].includes(query.status) && query.status!==row.status)){
      const previous=page?.items.length===1 && page.page>1;
      setPage(null);
      return setQuery({...query,page:previous?String(Number(query.page)-1):query.page});
    }
    setPage(prev=>prev && {...prev,items:prev.items.map(old=>old.ticket_id===row.ticket_id?row:old)});
  }

  useEffect(()=>{
    if(!writing && selected && !removing) (active.current ?? filter.current)?.focus();
  },[writing]);

  if(denied) return <Notice tone="danger">{error}{trace}</Notice>;
  return <section className="space-y-4 text-[14px] [overflow-wrap:anywhere]" onKeyDown={e=>{
    if(e.key==='Escape' && selected && !writing && !removing){active.current?.focus();setSelected('');}
  }}>
    <PageHeader title="历史工单" subtitle={project.name} actions={
      canEvaluate && inRouter ? (
        <Link className="inline-flex items-center gap-1 py-1.5 font-medium text-[var(--accent)] hover:underline"
          to={buildWorkbenchPath({ projectId: project.project_id, view: 'evaluation' })}>
          效果评估 <ArrowRight size={16} aria-hidden />
        </Link>
      ) : undefined
    } />
    <form onSubmit={e=>{
      e.preventDefault();
      setQuery({...query,page:'1',keyword:keyword.trim()});
    }}>
      <fieldset disabled={writing} className="min-w-0">
        <Toolbar className="items-end [&>div]:items-end" actions={page && <StatusBadge tone="neutral">共 {page.total} 条</StatusBadge>}>
          <TextField id="ticket-search" label="搜索工单" type="search" size="medium" maxLength={160}
            placeholder="搜索工单号或问题" value={keyword} onValue={setKeyword}/>
          <SelectField id="ticket-status" label="工单状态" size="medium" ref={filter} value={query.status}
            onChange={e=>setQuery({...query,page:'1',keyword:keyword.trim(),status:e.target.value})}>
            <option value="">全部点赞</option>
            {Object.entries(filters).map(([key,value])=><option key={key} value={key}>{value}</option>)}
          </SelectField>
          <Button variant="primary" type="submit">搜索</Button>
          <Button leadingIcon={<RefreshCw size={16}/>} onClick={()=>setQuery({...query})}>刷新工单</Button>
        </Toolbar>
      </fieldset>
    </form>
    {loading && <p role="status">正在加载工单…</p>}
    {error && <Notice tone="danger">{error}{trace}</Notice>}
    {page && <>
      {!page.items.length && <div role="status">
        <EmptyState icon={<Inbox size={24} />} title="没有符合条件的工单。"
          description={query.keyword || query.status ? '请尝试其他关键词或清除筛选条件。' : '在问数空间为已完成且有依据的回答点赞，即可收录工单。'} />
      </div>}
      {page.items.map((row,index)=>{
        const day=row.created_at.slice(0,10);
        const open=selected===row.ticket_id;
        const receipt=receipts.get(row.ticket_id);
        return <Fragment key={row.ticket_id}>
          {day!==page.items[index-1]?.created_at.slice(0,10) && <h2 className="font-semibold">
            <time dateTime={day}>{day}</time> <span className="text-xs text-[var(--muted)]">UTC</span>
          </h2>}
          <article className="rounded-xl border border-[var(--line)] bg-[var(--sheet)]">
            <Button variant="ghost" ref={open?active:null} aria-expanded={open} className="w-full flex-wrap justify-between gap-3 whitespace-normal rounded-xl p-4 text-left aria-expanded:bg-[var(--tint2)]"
              disabled={writing} onClick={()=>setSelected(open?'':row.ticket_id)}>
                <span className="min-w-0 flex-[1_1_18rem]">
                <span className="text-xs text-[var(--muted)]">{row.created_at.slice(11,16)} · {row.ticket_id} · {row.voter} 点赞</span>
                <strong className="mt-1 block text-[14px] text-[var(--ink)]">{row.question}</strong>
              </span>
              <span className="flex flex-wrap items-center gap-2 text-xs text-[var(--muted)]">
                <StatusBadge tone={row.status === 'approved' ? 'green' : row.status === 'pending' ? 'amber' : 'neutral'}>
                  {labels[row.status]}
                </StatusBadge>
                <StatusBadge tone={row.case_id?'info':'neutral'}>{row.case_id?'已转题':'未转题'}</StatusBadge>
                {row.evolution_id && <StatusBadge tone="info">已转入演化</StatusBadge>}
                <ChevronDown aria-hidden size={16} className={open?'rotate-180':''}/>
              </span>
            </Button>
            {open && <section className="space-y-3 border-t border-[var(--line)] p-4">
              <p>澄清口径 · <span>{row.clarification || '未记录'}</span></p>
              <p>发布版本 · {row.release_id}</p>
              <div className="flex flex-wrap gap-2">引用
                {row.references.map(ref=><code key={ref}>{ref}</code>)}
              </div>
              {project.type==='warehouse' && <TicketSql ticket={row}/>}
              <div className="grid gap-3 lg:grid-cols-2">
                {(row.case_id || (row.status==='approved' && canEvaluate && project.status==='active')) &&
                  <Panel variant="subtle" title="评测题库" className="space-y-3">
                    {row.case_id?<p role="status">评测题 {row.case_id} · 转入时待审未启用，当前状态请到题库核对。</p>:<>
                      <p>生成待审题。补充金标并审定后才能运行评测。</p>
                      <Button variant="primary" disabled={writing} onClick={()=>void change(row,'promote-to-eval')}>转为评测题</Button>
                    </>}
                  </Panel>}
                {(row.evolution_id || (row.status==='approved' && canEvolve && project.status==='active')) &&
                  <Panel variant="subtle" title="知识演化" className="space-y-3">
                    {row.evolution_id?<div role="status" className="space-y-2">
                      <p>演化 {row.evolution_id} · 待处理</p>
                      {receipt?.evolution_id===row.evolution_id && <p>反馈 {receipt.feedback_id}</p>}
                      {canEvolve && (inRouter ?
                        <Link className="text-[var(--accent)] underline" to={evolutionPath}>前往演进工作台</Link> :
                        <a className="text-[var(--accent)] underline" href={evolutionPath}>前往演进工作台</a>)}
                    </div>:<fieldset disabled={writing} className="min-w-0 space-y-3">
                      <p>提交到演化队列，可指定本工单引用的语义资产。</p>
                      <label className="block">目标语义引用（可选）
                        <input ref={target} list={`ticket-targets-${row.ticket_id}`} className="wb-field mt-1 min-h-9" maxLength={160} placeholder="如 metric:net_amt"/>
                      </label>
                      <datalist id={`ticket-targets-${row.ticket_id}`}>
                        {[...new Set(row.references.map(r=>r.split('#')[0]).filter(Boolean))].map(r=><option key={r} value={r}/>)}
                      </datalist>
                      <Button onClick={()=>void change(row,'evolution')}>转入演化</Button>
                    </fieldset>}
                  </Panel>}
              </div>
              {project.status==='active' && row.status!=='removed' && <Toolbar actions={<Button variant="danger" disabled={writing} onClick={()=>setRemoving(row)}>移除工单</Button>}>
                {row.status==='pending' && <Button variant="primary" disabled={writing} onClick={()=>void change(row,'approve')}>审定并允许召回</Button>}
              </Toolbar>}
            </section>}
          </article>
        </Fragment>;
      })}
      <PageControls prefix="tickets" page={page.page} totalPages={page.total_pages} busy={writing}
        setPage={update=>setQuery({...query,page:String(update(page.page))})}/>
    </>}
    <AccessibleModal open={!!removing} title="移除这条工单？" tone="danger" onClose={()=>{if(!writing) setRemoving(null);}}
      footer={<>
        <Button data-initial-focus disabled={writing} onClick={()=>setRemoving(null)}>取消</Button>
        <Button variant="danger" loading={writing} onClick={()=>removing && void change(removing,'remove')}>
          {writing?'正在移除…':'确认移除'}
        </Button>
      </>}>
      <p className="mb-3 [overflow-wrap:anywhere]">{removing?.question}</p>
      <p>移除后立即停止召回，历史报告保留版本摘要。</p>
    </AccessibleModal>
  </section>;
}

function TicketSql({ticket}:{ticket:Ticket}){
  const [notice,setNotice]=useState('');
  const {verified_sql:sql,verified_dialect:dialect}=ticket;
  return <>
    {!!ticket.tables.length && <div className="flex flex-wrap gap-2">引用表
      {ticket.tables.map(table=><code key={table}>{table}</code>)}
    </div>}
    {sql?.startsWith('【仅展示】') && (dialect==='Presto' || dialect==='Doris') && <details>
      <summary className="cursor-pointer text-[var(--accent)]">查看脱敏 SQL</summary>
      <div className="my-2 flex flex-wrap items-center gap-2">{dialect} · 不可执行
        <Button size="sm" onClick={async()=>{
          try{
            await navigator.clipboard.writeText(sql);
            setNotice('已复制脱敏 SQL。');
          }catch{
            setNotice('复制失败，请选取下方文本手动复制。');
          }
        }}>复制 SQL</Button>
        <span role="status">{notice}</span>
      </div>
      <pre className="overflow-x-auto rounded-lg bg-[var(--paper)] p-3">{sql}</pre>
    </details>}
  </>;
}
