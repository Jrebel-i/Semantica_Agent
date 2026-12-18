import {QueryResultView} from './QueryResultView';
import {useEffect,useRef,useState} from 'react';
import type {Turn} from '../lib/chatRun';
import type {PlanSummary} from '../lib/queryPlan';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';
import {useMessageQuery} from './useMessageQuery';

const control='rounded-lg border border-[var(--line)] px-3 py-2 hover:bg-[var(--hover)] disabled:opacity-50';
const sqlStyle='whitespace-pre-wrap rounded-lg bg-[var(--paper)] p-3 text-[13px]';
type Props={archived:boolean;source:NonNullable<Turn['sql']>; release?:string; messageId:string; bound:boolean; readOnly:boolean};

export function QueryScope({summary:s}:{summary:PlanSummary}){
  return <dl className="grid grid-cols-1 gap-x-6 gap-y-2 sm:grid-cols-2 [&>dt]:text-[var(--muted)]">
    {s.request_type==='physical_check' ? <dd className="col-span-2 font-semibold text-[var(--ink)]">仅核对物理数据，未核验业务口径</dd> : <>
      <dt>业务指标</dt><dd>{s.target_names.join('、')}</dd>
      <dt>选定口径</dt><dd>{s.selected_refs.join('、')}</dd>
    </>}
    <dt>时间条件</dt><dd>{s.time_filters.join('、') || '未指定'}</dd>
    <dt>业务过滤</dt><dd>{s.filters.join('、') || '无'}</dd>
    <dt>核验引用</dt><dd>{s.refs.join('、') || '无'}</dd>
    <dt>表与分区</dt><dd>{s.tables.join('、')} · {s.partitions.join('、') || '无分区条件'}</dd>
    <dt>引擎与行限</dt><dd>{s.dialect} · {s.row_limit===null?'SQL 未设行限':s.row_limit+' 行'} · 预览最多 {s.preview_limit} 行</dd>
    <dt>结果目标</dt><dd>{s.result_target} · 扫描预算未知</dd>
    <dt>发布与映射</dt><dd>{s.release_id} · {s.mapping_commit ?? '无'} · 批次 {s.batch ?? '无'}</dd>
    <dt>计划版本</dt><dd>{s.version} · {new Date(s.expires_at*1000).toLocaleString()} 到期</dd>
  </dl>;
}

export function QueryCard(props:Props){
  const {current,pending}=useChatSessions();
  if(!current) return null;
  const path='/api/v1/chat/sessions/'+encodeURIComponent(current.session_id)+'/messages/'+encodeURIComponent(props.messageId)+'/';
  return <MessageQuery key={current.project_id+path} {...props} readOnly={props.readOnly || pending} path={path} projectId={current.project_id}/>;
}

function MessageQuery({source,bound,release,readOnly,path,projectId,archived}:Props & {path:string;projectId:string}){
  const query=useMessageQuery(path,projectId);
  const {plan,rows,busy,notice,refresh,active}=query;
  const [draft,setDraft]=useState<string|null>(null);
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
  const blocked=busy || readOnly || refresh || active;
  const used=rows.some(r=>r.status==='unknown' || r.version===summary?.version);
  const confirmable=!!plan && !expired && !editing && !blocked && !used && !notice && bound;
  const original=source.original;
  const changed=summary && ((release && summary.release_id!==release) || (original &&
    (original.mapping_commit!==summary.mapping_commit || original.batch!==summary.batch ||
    original.refs.join()!==summary.refs.join() || original.selected_refs.join()!==summary.selected_refs.join())));
  return <section className="wb-card space-y-3 rounded-[13px] border border-[var(--line)] bg-[var(--sheet)] p-4 sm:p-5">
    <h3 ref={heading} tabIndex={-1} className="font-medium">只读取数 · {editing?engine:dialect}</h3>
    {changed && <p role="status">发布、映射或引用已变化，请对照原回答（{release}）重新核对。</p>}
    {(!summary || editing) && original && <p className="font-medium">{original.request_type==='physical_check'?'仅核对物理数据，未核验业务口径':'原业务指标 · '+original.target_names.join('、')}</p>}
    {!editing && summary && <QueryScope summary={summary}/>}
    {editing ? <>
      <p>重新校验将废止旧计划。请保留原问题的业务过滤条件。</p>
      <select aria-label="校验引擎" disabled={blocked} className={control+' bg-[var(--paper)]'} value={engine} onChange={e=>setEngine(e.target.value)}>
        <option>Presto</option><option>Doris</option>
      </select>
      <textarea ref={editor} aria-label="待校验 SQL" spellCheck={false} rows={6} disabled={blocked}
        className={sqlStyle+' w-full font-mono'} value={draft} onChange={e=>{setDraft(e.target.value);setCopy('');}}/>
    </> : <details>
      <summary className="cursor-pointer">{dialect} SQL · {summary?'已通过只读、表字段和分区校验':'原回答'}</summary>
      <pre className={sqlStyle}>{sql}</pre>
    </details>}
    {(changed || sql!==source.text) && <details>
      <summary className="cursor-pointer">原回答的 SQL 与口径</summary>
      {original && <QueryScope summary={original}/>}
      <pre className={sqlStyle}>{source.text}</pre>
    </details>}
    <div className="flex flex-wrap gap-2">
      <button className={control} onClick={async()=>{
        try{await navigator.clipboard.writeText(draft ?? sql);setCopy('已复制 SQL');}
        catch{setCopy('复制失败，请手动复制。');}
      }}>复制 SQL</button>
      {editing?<button className={control} disabled={blocked || !draft.trim()} onClick={async()=>{
        setCopy('');
        if(await query.revalidate(draft,engine)){setDraft(null);heading.current?.focus();}
      }}>重新校验</button>:<button className={control} disabled={blocked} onClick={()=>{
        setEngine(dialect);setDraft(sql);setCopy('');
      }}>编辑 SQL</button>}
      <button className={control} disabled={!confirmable} onClick={()=>setReview(true)}>核对取数计划</button>
      {refresh && <button className={control} onClick={()=>void query.load()}>刷新状态</button>}
    </div>
    {copy && <p role="status">{copy}</p>}
    {notice?<p role="alert">{notice}</p>:<>
      {!busy && !plan && !editing && <p>当前没有有效计划，请重新校验。</p>}
      {expired && !editing && <p role="status">计划已过期，请重新校验。</p>}
      {!bound && <p>请绑定个人只读取数凭据后再取数，可先编辑、校验或复制 SQL。</p>}
    </>}
    {rows.map((row,i)=><QueryResultView key={row.query_exec_id+':'+row.status} row={row}
      projectId={projectId} archived={archived} latest={i===0}/>)}
    <AccessibleModal open={review} title="核对只读取数计划" maxWidthClass="max-w-2xl" onClose={()=>setReview(false)}>
      {summary && <div className="space-y-3">
        <QueryScope summary={summary}/>
        <pre className={sqlStyle}>{sql}</pre>
        <p>仅授权使用本人凭据执行这个版本一次。</p>
        {expired && <p role="alert">计划已过期，请关闭后重新校验。</p>}
        <button className={control} disabled={!confirmable} onClick={()=>{
          if(Date.now()>=expires) return setNow(Date.now());
          setReview(false);
          heading.current?.focus();
          void query.execute(plan);
        }}>确认取数</button>
      </div>}
    </AccessibleModal>
  </section>;
}
