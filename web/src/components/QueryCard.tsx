import {QueryResultView} from './QueryResultView';
import {useEffect,useRef,useState} from 'react';
import type {Turn} from '../lib/chatRun';
import type {PlanSummary} from '../lib/queryPlan';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';
import {useUnsavedChanges} from './UnsavedChanges';
import {useMessageQuery} from './useMessageQuery';
import {Button} from './ui/Button';
import {Notice} from './ui/Notice';
import {Panel} from './ui/Panel';
import {StatusBadge} from './ui/StatusBadge';

const sqlStyle='max-h-80 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--rail)] p-3 font-mono text-[13px] leading-[21px] [overflow-wrap:anywhere]';
type Props={archived:boolean;source:NonNullable<Turn['sql']>; release?:string; messageId:string; bound:boolean; readOnly:boolean};

export function QueryScope({summary:s}:{summary:PlanSummary}){
  const fields=[
    ['时间范围',s.time_filters.join('、') || '未指定'],
    ['数据粒度','粒度未知，请核对 SQL 的选择列与分组条件'],
    ['SQL 方言与行数限制',`${s.dialect} · ${s.row_limit===null?'SQL 未设行限':s.row_limit+' 行'}`],
    ['预览范围',`预览最多 ${s.preview_limit} 行`],
    ['业务过滤',s.filters.join('、') || '无'],
    ['表与分区',`${s.tables.join('、')} · ${s.partitions.join('、') || '无分区条件'}`],
    ['核验引用',s.refs.join('、') || '无'],
    ['结果目标',`${s.result_target} · 扫描预算未知`],
    ['发布与映射',`${s.release_id} · ${s.mapping_commit ?? '无'} · 批次 ${s.batch ?? '无'}`],
    ['计划版本',`${s.version} · ${new Date(s.expires_at*1000).toLocaleString()} 到期`],
  ];
  return <div className="space-y-3 text-[13px] leading-5 [overflow-wrap:anywhere]">
    {s.request_type==='physical_check' ? <Notice tone="warning">仅核对物理数据，未核验业务口径</Notice> :
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <strong className="text-[15px]">{s.target_names.join('、')}</strong>
        <span className="text-[var(--sub)]">选定口径 · <span>{s.selected_refs.join('、')}</span></span>
      </div>}
    <dl className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,14rem),1fr))] gap-x-5 gap-y-3 rounded-xl bg-[var(--tint2)] p-3">
      {fields.map(([label,value])=><div key={label} className="min-w-0">
        <dt className="text-[12px] text-[var(--sub)]">{label}</dt>
        <dd className="font-medium tabular-nums">{value}</dd>
      </div>)}
    </dl>
  </div>;
}

export function QueryCard(props:Props){
  const {current,pending}=useChatSessions();
  if(!current) return null;
  const path='/api/v1/chat/sessions/'+encodeURIComponent(current.session_id)+'/messages/'+encodeURIComponent(props.messageId)+'/';
  return <MessageQuery key={current.project_id+path} {...props} readOnly={props.readOnly || pending} path={path} projectId={current.project_id}/>;
}

function MessageQuery({source,bound,release,readOnly,path,projectId,archived}:Props & {path:string;projectId:string}){
  const query=useMessageQuery(path,projectId,bound);
  const {plan,rows,busy,notice,credentialBlocked,refresh,active}=query;
  const [draft,setDraft]=useState<string|null>(null);
  const [editBase,setEditBase]=useState<{sql:string; dialect:string}|null>(null);
  const [engine,setEngine]=useState(source.dialect);
  const [copy,setCopy]=useState('');
  const [review,setReview]=useState(false);
  const [now,setNow]=useState(Date.now);
  const editor=useRef<HTMLTextAreaElement>(null);
  const heading=useRef<HTMLHeadingElement>(null);
  const summary=plan?.summary;
  const expires=(summary?.expires_at ?? 0)*1000;
  const expired=!!summary && expires<=now;
  useEffect(()=>{
    if(!expires) return;
    const timer=window.setTimeout(()=>setNow(Date.now()),Math.max(0,expires-Date.now()));
    return ()=>window.clearTimeout(timer);
  },[expires]);
  const editing=draft!==null;
  useEffect(()=>{if(editing) editor.current?.focus();},[editing]);
  const sql=plan?.sql ?? source.text;
  const dialect=summary?.dialect ?? source.dialect;
  const baseline=editBase ?? {sql, dialect};
  const dirty=editing && (draft!==baseline.sql || engine!==baseline.dialect);
  useUnsavedChanges(dirty);
  const blocked=busy || readOnly || refresh || active;
  const unknown=rows.some(r=>r.status==='unknown');
  const used=rows.some(r=>r.version===summary?.version);
  const effectiveBound=bound && !credentialBlocked;
  const confirmable=!!plan && !expired && !editing && !blocked && !used && !unknown && !notice && effectiveBound;
  function startEdit(){
    setReview(false);
    setEditBase({sql, dialect});
    setEngine(dialect);
    setDraft(sql);
    setCopy('');
  }
  function cancelEdit(){
    if(busy) return;
    if(dirty && !window.confirm('放弃未保存的 SQL 修改？')) return;
    setDraft(null);
    setEditBase(null);
    setEngine(dialect);
    setCopy('');
    heading.current?.focus();
  }
  async function validate(){
    const statement=draft ?? sql;
    const selectedEngine=editing?engine:dialect;
    setCopy('');
    if(await query.revalidate(statement,selectedEngine)){
      setDraft(null);
      setEditBase(null);
      heading.current?.focus();
    }else{
      setEditBase(prev=>prev ?? {sql:statement, dialect:selectedEngine});
      setEngine(selectedEngine);
      setDraft(statement);
    }
  }
  const original=source.original;
  const changed=summary && ((release && summary.release_id!==release) || (original &&
    (original.mapping_commit!==summary.mapping_commit || original.batch!==summary.batch ||
    original.refs.join()!==summary.refs.join() || original.selected_refs.join()!==summary.selected_refs.join())));
  const status=editing?'待重新校验':refresh?'待刷新':busy?'处理中':notice || unknown?'需核对':!plan?'待校验':expired?'已过期':used?'已提交':'校验通过';
  return <Panel className="space-y-3 [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 ref={heading} tabIndex={-1} className="text-[16px] font-semibold">只读取数 · {editing?engine:dialect}</h3>
      <StatusBadge tone={confirmable?'green':busy || used?'info':'amber'} dot>{status}</StatusBadge>
    </div>
    {changed && <Notice tone="warning">发布、映射或引用已变化，请对照原回答（{release}）重新核对。</Notice>}
    {(!summary || editing) && original && <p className="font-medium">{original.request_type==='physical_check'?'仅核对物理数据，未核验业务口径':'原业务指标 · '+original.target_names.join('、')}</p>}
    {!editing && summary && <QueryScope summary={summary}/>}
    {editing ? <>
      <Notice tone="warning">{dirty?'SQL 已修改，旧确认已失效。':'编辑期间无法执行。'}请保留原问题的业务过滤条件，重新校验后再确认。</Notice>
      <label className="flex flex-wrap items-center gap-2 text-[13px] font-medium">SQL 方言
      <select aria-label="校验引擎" disabled={blocked} className="wb-field min-h-9 w-auto" value={engine} onChange={e=>setEngine(e.target.value)}>
        <option>Presto</option><option>Doris</option>
      </select></label>
      <textarea ref={editor} aria-label="待校验 SQL" spellCheck={false} rows={7} disabled={blocked}
        className="wb-field resize-y py-3 font-mono leading-[21px]" value={draft} onChange={e=>{setDraft(e.target.value);setCopy('');}}/>
    </> : <details>
      <summary className="cursor-pointer py-1 text-[13px] font-medium text-[var(--accent)]">{dialect} SQL · {summary?'已通过只读、表字段和分区校验':'原回答'}</summary>
      <pre tabIndex={0} className={sqlStyle}>{sql}</pre>
    </details>}
    {(changed || sql!==source.text) && <details>
      <summary className="cursor-pointer">原回答的 SQL 与口径</summary>
      {original && <QueryScope summary={original}/>}
      <pre tabIndex={0} className={sqlStyle}>{source.text}</pre>
    </details>}
    <div className="flex flex-wrap gap-2">
      <Button variant="ghost" onClick={async()=>{
        try{await navigator.clipboard.writeText(draft ?? sql);setCopy('已复制 SQL');}
        catch{setCopy('复制失败，请手动复制。');}
      }}>复制 SQL</Button>
      {!editing ? (
        <Button disabled={blocked} onClick={startEdit}>编辑 SQL</Button>
      ) : (
        <Button disabled={busy} onClick={cancelEdit}>取消编辑</Button>
      )}
      {!refresh && (editing || !plan || expired || used || notice) && <Button variant="primary" loading={editing && busy}
        disabled={blocked || !(draft ?? sql).trim()} onClick={()=>void validate()}>重新校验</Button>}
      <Button variant={confirmable?'primary':'secondary'} disabled={!confirmable} onClick={()=>setReview(true)}>核对取数计划</Button>
      {refresh && <Button variant="primary" onClick={()=>void query.load()}>刷新状态</Button>}
    </div>
    {copy && <Notice tone={copy==='已复制 SQL'?'success':'warning'}>{copy}</Notice>}
    {notice?<Notice tone="danger">{notice}</Notice>:<>
      {!busy && !plan && !editing && <Notice tone="warning">当前没有有效计划，请重新校验。</Notice>}
      {expired && !editing && <Notice tone="warning">计划已过期，请重新校验。</Notice>}
    </>}
    {!effectiveBound && notice!=='请绑定个人只读取数凭据后，再重新打开会话。' && <Notice tone="warning">{credentialBlocked?'请绑定个人只读取数凭据后，再重新打开会话。':'请绑定个人只读取数凭据后再取数，可先编辑、校验或复制 SQL。'}</Notice>}
    {rows.map((row,i)=><QueryResultView key={row.query_exec_id+':'+row.status} row={row}
      projectId={projectId} archived={archived} latest={i===0}/>)}
    <AccessibleModal open={review} title="核对只读取数计划" maxWidthClass="max-w-2xl" onClose={()=>setReview(false)}>
      {summary && <div className="space-y-3">
        <QueryScope summary={summary}/>
        <pre tabIndex={0} className={sqlStyle}>{sql}</pre>
        <p>仅授权使用本人凭据执行这个版本一次。</p>
        {expired && <Notice tone="danger">计划已过期，请关闭后重新校验。</Notice>}
        <Button variant="primary" size="lg" disabled={!confirmable} onClick={()=>{
          if(Date.now()>=expires) return setNow(Date.now());
          setReview(false);
          heading.current?.focus();
          void query.execute(plan);
        }}>确认取数</Button>
      </div>}
    </AccessibleModal>
  </Panel>;
}
