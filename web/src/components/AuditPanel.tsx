import {Fragment,useEffect,useRef,useState} from 'react';
import {Button} from './ui/Button';
import {EmptyState} from './ui/EmptyState';
import {TextField,SelectField} from './ui/FormControls';
import {Notice} from './ui/Notice';
import {PageControls} from './ui/PageControls';
import {PageHeader} from './ui/PageHeader';
import {Panel} from './ui/Panel';
import {TableContainer} from './ui/TableContainer';
import {Toolbar} from './ui/Toolbar';
import {SystemIdentifier} from './SystemIdentifier';
import {apiRequest,requestAuditCsv,RequestGenerationGuard,type ApiRequestOptions,type ApiResult} from '../lib/apiClient';
import {StatusBadge} from './ui/StatusBadge';
import {validAuditPage,type AuditPage} from '../lib/audit';

const root='/api/v1/admin/audit-logs';
const changed='审计记录已变化，请重新查询。';
const AUDIT_CSV_COLUMNS=[
  'audit_id','category','action','outcome','request_id',
  'created_at','actor_user_id','project_id','target_id','release_id',
] as const;

function parseCsvRows(raw:string):string[][]|null{
  const text=raw.replace(/^\uFEFF/,'').replace(/(?:\r?\n)+$/,'');
  if(!text.trim()) return null;
  const rows:string[][]=[];
  let row:string[]=[];
  let cell='';
  let quoted=false;
  let afterQuote=false;
  for(let i=0;i<text.length;i+=1){
    const ch=text[i];
    if(quoted){
      if(ch==='"'){
        if(text[i+1]==='"'){cell+='"';i+=1;}
        else{quoted=false;afterQuote=true;}
      }else cell+=ch;
    }else if(afterQuote){
      if(ch===','){row.push(cell);cell='';afterQuote=false;}
      else if(ch==='\r' || ch==='\n'){
        if(ch==='\r' && text[i+1]==='\n') i+=1;
        row.push(cell);rows.push(row);row=[];cell='';afterQuote=false;
      }else return null;
    }else if(ch==='"'){
      if(cell.length>0) return null;
      quoted=true;
    }else if(ch===','){
      row.push(cell);cell='';
    }else if(ch==='\r' || ch==='\n'){
      if(ch==='\r' && text[i+1]==='\n') i+=1;
      row.push(cell);rows.push(row);row=[];cell='';
    }else cell+=ch;
  }
  if(quoted) return null;
  row.push(cell);
  rows.push(row);
  return rows;
}

function isValidAuditCsv(raw:string,expectedTotal:number):boolean{
  const rows=parseCsvRows(raw);
  if(!rows || rows.length<2) return false;
  const [header,...records]=rows;
  if(header.length!==AUDIT_CSV_COLUMNS.length || header.some((col,idx)=>col!==AUDIT_CSV_COLUMNS[idx])) return false;
  if(records.length!==expectedTotal) return false;
  return records.every(record=>
    record.length===AUDIT_CSV_COLUMNS.length &&
    record[0].trim().length>0 &&
    (record[1]==='query' || record[1]==='iam') &&
    record[2].trim().length>0 &&
    record[3].trim().length>0 &&
    record[4].trim().length>0 &&
    record[5].trim().length>0 && !Number.isNaN(Date.parse(record[5])),
  );
}

async function readBlobText(blob:Blob):Promise<string>{
  if(typeof blob.text==='function') return blob.text();
  return new Promise<string>((resolve,reject)=>{
    const reader=new FileReader();
    reader.onload=()=>resolve(typeof reader.result==='string'?reader.result:'');
    reader.onerror=()=>reject(reader.error ?? new Error('read failed'));
    reader.readAsText(blob);
  });
}

function Records({data,trace,disabled}:{data:AuditPage;trace:(id:string)=>void;disabled:boolean}){
  const [selected,setSelected]=useState<string|null>(null);
  return <>
    <p className="text-[12px] text-[var(--muted)]">当前 API 实例启动以来，链路上报丢弃 {data.traces_dropped} 条。审计事件独立保存。</p>
    {!data.items.length ? <EmptyState title="暂无符合条件的审计事件。" /> :
      <TableContainer aria-label="审计台账" stickyHeader className="max-h-[60vh]">
        <table className="whitespace-nowrap">
          <thead><tr>{['审计编号','类别','动作','结果','请求号','发生时间'].map(label => <th scope="col" key={label}>{label}</th>)}</tr></thead>
          <tbody>{data.items.map(row => {
            const open=selected===row.audit_id;
            return <Fragment key={row.audit_id}>
              <tr className={open ? 'bg-[var(--tint)]' : ''}>
                <td><Button size="sm" variant="ghost" aria-expanded={open} aria-label={`查看审计详情 ${row.audit_id}`}
                  onClick={()=>setSelected(open ? null : row.audit_id)}>
                  <code className="max-w-[14ch] truncate text-[var(--accent)] underline underline-offset-4">{row.audit_id}</code>
                </Button></td>
                <td>{row.category==='iam'?'权限':'取数'}</td>
                <td className="font-medium">{row.action}</td>
                <td><StatusBadge tone={['authorized','success'].includes(row.outcome)?'green':
                  ['denied','failed'].includes(row.outcome)?'danger':'neutral'}>{row.outcome}</StatusBadge></td>
                <td><Button variant="ghost" size="sm" disabled={disabled} aria-label={'追溯请求 '+row.request_id}
                  onClick={()=>trace(row.request_id)}><code className="max-w-[16ch] truncate underline underline-offset-4">{row.request_id}</code></Button></td>
                <td><time className="tabular-nums text-[var(--sub)]" dateTime={row.created_at}>
                  {new Date(row.created_at).toISOString().slice(0,19).replace('T',' ')} UTC
                </time></td>
              </tr>
              {open && <tr><td colSpan={6} className="whitespace-normal">
                <Panel variant="section" title="审计详情">
                  <dl className="grid max-w-[80vw] gap-3 sm:grid-cols-2 xl:grid-cols-3">
                    <SystemIdentifier label="审计编号" value={row.audit_id} />
                    <SystemIdentifier label="请求号" value={row.request_id} />
                    <SystemIdentifier label="操作者" value={row.actor_user_id} />
                    <SystemIdentifier label="项目" value={row.project_id} />
                    <SystemIdentifier label="目标" value={row.target_id} />
                    <SystemIdentifier label="发布版本" value={row.release_id} />
                  </dl>
                </Panel>
              </td></tr>}
            </Fragment>;
          })}</tbody>
        </table>
      </TableContainer>}
  </>;
}

const fields={keyword:'关键词',request_id:'请求号',actor_user_id:'操作者编号',project_id:'项目编号',action:'动作',outcome:'结果',target_id:'目标编号'};
const empty={keyword:'',request_id:'',actor_user_id:'',project_id:'',action:'',outcome:'',target_id:'',category:''};
export function AuditPanel({onUnauthorized}:Pick<ApiRequestOptions,'onUnauthorized'>){
  const focusPage=useRef(false);
  const request=useRef<HTMLInputElement>(null);
  const guard=useRef(new RequestGenerationGuard()).current;
  const [data,setData]=useState<AuditPage|null>(null);
  const [draft,setDraft]=useState(empty);
  const [applied,setApplied]=useState<{filters:typeof empty;page:number;cutoff?:string}>({filters:empty,page:1});
  const [problem,setProblem]=useState('');
  const [notice,setNotice]=useState('');
  const [saving,setSaving]=useState(false);
  const dirty=Object.keys(empty).some(key=>draft[key as keyof typeof empty]!==applied.filters[key as keyof typeof empty]);
  const filters=new URLSearchParams(Object.entries(applied.filters).filter(([,value])=>value)).toString();
  const [requestId,setRequestId]=useState<string|null>(null);
  const [denied,setDenied]=useState(false);
  function blocked(res:ApiResult<unknown>){
    setRequestId(res.requestId);
    if(res.httpStatus===409 && res.code==='AUDIT_SNAPSHOT_CHANGED'){
      setData(null);
      setProblem(changed);
      return true;
    }
    if(res.httpStatus!==401 && res.httpStatus!==403) return false;
    setData(null);
    setDenied(true);
    setProblem('当前账号无权查看审计台账。');
    if(res.httpStatus===401) onUnauthorized?.({code:'UNAUTHORIZED',message:'登录已失效，请重新登录。',requestId:null});
    return true;
  }
  useEffect(()=>{
    const {signal}=guard.next();
    setData(null);
    setProblem('');
    setNotice('');
    setSaving(false);
    const params=new URLSearchParams(filters);
    if(applied.cutoff) params.set('cutoff',applied.cutoff);
    params.set('page',String(applied.page));
    params.set('page_size','20');
    void apiRequest<AuditPage>(root+'?'+params,{signal,cache:'no-store'}).then(res=>{
      if(signal.aborted || blocked(res)) return;
      if(res.ok && validAuditPage(res.data,applied.page)){
        if(applied.cutoff && applied.cutoff!==res.data.cutoff) setProblem(changed);
        else setData(res.data);
      }
      else setProblem(res.httpStatus===422?'筛选条件无效，请检查后重新提交。':'无法核对审计记录，请重新加载。');
    });
    return ()=>guard.abort();
  },[guard,onUnauthorized,applied,filters]);

  function navigate(page:number){
    focusPage.current=true;
    setData(null);
    setApplied({filters:applied.filters,page,cutoff:data?.cutoff});
  }

  function restoreFocus(node:HTMLParagraphElement|null){
    if(!node || !focusPage.current) return;
    focusPage.current=false;
    if(document.activeElement===document.body) node.focus();
  }

  async function download(){
    if(saving || dirty || !data?.total) return;
    setSaving(true);
    setNotice('');
    const {signal}=guard.next();
    const params=new URLSearchParams(filters);
    params.set('cutoff',data.cutoff);
    const res=await requestAuditCsv(root+'/export?'+params,signal);
    if(signal.aborted) return;
    if(blocked(res)){setSaving(false);return;}
    if(res.code==='AUDIT_EXPORT_LIMIT'){setSaving(false);return setNotice('超过 10,000 条，请缩小筛选范围。');}
    if(!res.ok || !res.data){setSaving(false);return setNotice('导出失败，未保存文件。请重试。');}
    let valid=false;
    try{
      const raw=await readBlobText(res.data);
      if(signal.aborted) return;
      valid=isValidAuditCsv(raw,data.total);
    }catch{valid=false;}
    setSaving(false);
    if(!valid) return setNotice('导出失败，文件内容校验未通过，未保存文件。请重试。');
    const link=document.createElement('a');
    link.href=URL.createObjectURL(res.data);
    link.download='audit-logs.csv';
    try{link.click();setNotice('已发起审计 CSV 下载。');}
    catch{setNotice('无法发起下载，请检查浏览器设置。');}
    finally{URL.revokeObjectURL(link.href);}
  }

  if(denied) return <Notice tone="danger">{problem}{requestId && ' request_id: '+requestId}</Notice>;
  return <section className="min-w-0 space-y-4 text-[13px]">
    <PageHeader compact as="h2" title="取数与权限审计" subtitle="选择审计编号查看详情。选择请求号可清空其他条件，追溯同一请求。" />
    <form onSubmit={e=>{e.preventDefault();if(!saving) setApplied({filters:draft,page:1});}}>
      <fieldset disabled={saving} className="min-w-0 space-y-3 border-b border-[var(--line)] pb-4">
        <legend className="text-[13px] text-[var(--muted)]">关键词模糊匹配编号、动作和结果，其他条件精确匹配。导出包含所有匹配记录，最多 10,000 条。</legend>
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {Object.entries(fields).map(([key,label])=><TextField key={key} id={`audit-${key}`} label={label}
            ref={key==='request_id'?request:undefined} autoComplete="off" maxLength={64} value={draft[key as keyof typeof fields]}
            onValue={value=>setDraft({...draft,[key]:value})} />)}
          <SelectField id="audit-category" label="事件类别" value={draft.category} onChange={e=>setDraft({...draft,category:e.target.value})}>
            <option value="">全部</option><option value="iam">权限</option><option value="query">取数</option>
          </SelectField>
        </div>
        <Toolbar actions={<Button loading={saving} disabled={!data?.total || dirty} onClick={()=>void download()}>导出 CSV</Button>}>
          <Button variant="primary" type="submit">应用筛选</Button>
          <Button onClick={()=>{setDraft(empty);setApplied({filters:empty,page:1});}}>清空筛选</Button>
        </Toolbar>
      </fieldset>
    </form>
    <p>审计与导出范围 · {applied.filters.project_id || '全部项目'} · 已应用筛选条件</p>
    {(problem || notice) && requestId && <p className="text-xs text-[var(--muted)]">request_id: {requestId}</p>}
    {dirty && <Notice tone="warning">筛选条件已修改，请先应用筛选。</Notice>}
    {problem && <Notice tone="danger" action={<Button disabled={dirty} onClick={()=>navigate(1)}>重新加载</Button>}>
      <p tabIndex={-1} ref={restoreFocus}>{problem}</p>
    </Notice>}
    {!data && !problem && <p role="status">正在加载审计台账…</p>}
    {(notice || saving) && <Notice tone={saving ? 'info' : notice.startsWith('已发起') ? 'success' : 'warning'}>{saving?'正在导出…':notice}</Notice>}
    {data && <>
      <p tabIndex={-1} ref={restoreFocus}>共 {data.total} 条 · 第 {data.page} 页</p>
      <Records data={data} disabled={saving || dirty} trace={id=>{
        const filters={...empty,request_id:id};
        setDraft(filters);
        setApplied({filters,page:1});
        request.current?.focus();
      }}/>
      <PageControls prefix="audit" page={data.page} totalPages={data.total_pages} busy={saving || dirty}
        setPage={update=>navigate(update(data.page))} />
    </>}
  </section>;
}
