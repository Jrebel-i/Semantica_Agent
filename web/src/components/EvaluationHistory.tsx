import {Button} from './ui/Button';
import {Panel} from './ui/Panel';
import {Notice} from './ui/Notice';
import {PageControls} from './ui/PageControls';
import {StatusBadge} from './ui/StatusBadge';
import {TableContainer} from './ui/TableContainer';
import {EmptyState} from './ui/EmptyState';
import {RefreshCw} from 'lucide-react';
import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {modelLabel} from './operationLabels';
import {apiRequest,type ApiRequestOptions} from '../lib/apiClient';

type Summary=components['schemas']['EvalSummary'];
type Page=components['schemas']['PaginatedData_EvalSummary_'];

type Props={base:string;projectId:string;busy:boolean;active?:string;baseline?:string;
  pageNumber?:number;onPageNumberChange?:(page:number)=>void;
  restoreRunId?:string|null;restoreScroll?:number|null;onRestored?:()=>void;
  open:(summary:Summary,compare:boolean,scrollTop?:number)=>void;
  deny:(requestId:string|null)=>void;onUnauthorized?:ApiRequestOptions['onUnauthorized']};

export function EvaluationHistory({base,projectId,busy,active,baseline,pageNumber,onPageNumberChange,restoreRunId,restoreScroll,onRestored,open,deny,onUnauthorized}:Props){
  const [page,setPage]=useState<Page|null>(null);
  const [localPage,setLocalPage]=useState(1);
  const [refreshTick,setRefreshTick]=useState(0);
  const [error,setError]=useState('');
  const currentPage=pageNumber ?? localPage;
  const rowButtons=useRef(new Map<string,HTMLButtonElement>());
  const tableRef=useRef<HTMLDivElement>(null);
  const setCurrentPage=(next:number)=>{
    if(onPageNumberChange) onPageNumberChange(next);
    else setLocalPage(next);
  };
  useEffect(()=>{
    const controller=new AbortController();
    const {signal}=controller;
    setPage(null);
    setError('');
    void apiRequest<Page>(base+'?page='+currentPage+'&page_size=20',{signal,cache:'no-store',onUnauthorized}).then(res=>{
      if(signal.aborted) return;
      if([401,403].includes(res.httpStatus)) return deny(res.requestId);
      if(!res.ok || !res.data || res.data.page!==currentPage || !Array.isArray(res.data.items) ||
        res.data.items.some(item=>item.project_id!==projectId || !item.agent_runner || !item.model_id || !item.release_id || !item.run_id)) return setError('运行记录暂时不可用，请刷新记录。'+(res.requestId?' request_id: '+res.requestId:''));
      setPage(res.data);
    });
    return ()=>controller.abort();
  },[base,projectId,currentPage,refreshTick,onUnauthorized,deny]);

  useEffect(()=>{
    if(!page || (!restoreRunId && restoreScroll===null)) return;
    if(typeof restoreScroll==='number' && tableRef.current) tableRef.current.scrollTop=restoreScroll;
    if(restoreRunId) rowButtons.current.get(restoreRunId)?.focus({preventScroll:true});
    onRestored?.();
  },[page,restoreRunId,restoreScroll,onRestored]);

  return <Panel variant="section" title="我的评测记录" description="查看一次运行，或选择另一发布版本作为对比基准。"
    actions={<Button leadingIcon={<RefreshCw size={16}/>} disabled={busy} onClick={()=>setRefreshTick(n=>n+1)}>刷新记录</Button>}>
    {error?<Notice tone="danger">{error}</Notice>:!page?<p role="status">正在读取运行记录…</p>:
      !page.items.length?<EmptyState title="暂无运行记录。" description="请先在题库管理中运行已启用的题目。"/>:<>
      <TableContainer ref={tableRef} aria-label="执行历史" stickyHeader className="mb-3 max-h-[65dvh]">
        <table className="min-w-[820px]">
          <thead><tr><th>运行与时间</th><th>发布版本</th><th>Agent / 模型</th><th>题数</th><th>异常与进度</th><th>对比</th></tr></thead>
          <tbody>{page.items.map(row=><tr key={row.run_id} className={active===row.run_id?'bg-[var(--tint)]':''}>
            <td><Button ref={node=>{if(node) rowButtons.current.set(row.run_id,node);else rowButtons.current.delete(row.run_id);}}
              variant="ghost" className={`whitespace-normal px-0 text-left text-[var(--accent)] ${active===row.run_id?'font-semibold':'font-medium'}`} disabled={busy || baseline===row.run_id}
              aria-label={'查看运行 '+row.run_id} aria-pressed={active===row.run_id} onClick={()=>open(row,false,tableRef.current?.scrollTop ?? 0)}>{row.run_id}</Button>
              <time className="block text-xs text-[var(--muted)]">{row.created_at}</time></td>
            <td>{row.release_id}</td><td>{row.agent_runner} / {modelLabel(row.model_id)}</td><td>{row.total}</td>
            <td><div className="flex flex-wrap gap-1">
              <StatusBadge tone={row.failed?'danger':'neutral'}>执行失败 {row.failed}</StatusBadge>
              <StatusBadge tone={row.unauthorized?'amber':'neutral'}>未授权或待确认 {row.unauthorized}</StatusBadge>
              <StatusBadge tone={row.unfinished?'info':'neutral'}>未完成 {row.unfinished}</StatusBadge>
            </div></td>
            <td><Button size="sm" disabled={busy || active===row.run_id || baseline===row.run_id}
              aria-label={'设为基准 '+row.run_id} onClick={()=>open(row,true)}>{baseline===row.run_id?'已设为基准':active===row.run_id?'当前报告':'设为基准'}</Button></td>
          </tr>)}</tbody>
        </table>
      </TableContainer>
      <PageControls prefix="runs" page={page.page} totalPages={page.total_pages} total={page.total} busy={busy}
        setPage={update=>setCurrentPage(update(page.page))}/>
    </>}
  </Panel>;
}
