import {useEffect,useRef,useState} from 'react';
import type {Turn} from '../lib/chatRun';
import type {Execution,PlanSummary} from '../lib/queryPlan';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';
import {useMessageQuery} from './useMessageQuery';

const control='rounded-lg border border-[var(--line)] px-3 py-2 hover:bg-[var(--hover)] disabled:opacity-50';
const sqlStyle='whitespace-pre-wrap rounded-lg bg-[var(--paper)] p-3 text-[13px]';
const statuses={queued:'排队中',submitting:'正在提交',polling:'查询中',failed:'取数失败',completed:'已完成',unknown:'提交结果未知，禁止重复取数'};
type Props={source:NonNullable<Turn['sql']>; release?:string; messageId:string; bound:boolean; readOnly:boolean};

function Scope({summary:s}:{summary:PlanSummary}){
  return <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 [&>dt]:text-[var(--muted)]">
    <dt>时间条件</dt><dd>{s.time_filters.join('、') || '未指定'}</dd>
    <dt>业务过滤</dt><dd>{s.filters.join('、') || '无'}</dd>
    <dt>选定口径</dt><dd>{s.selected_refs.join('、') || '未指定'}</dd>
    <dt>核验引用</dt><dd>{s.refs.join('、') || '无'}</dd>
    <dt>表与分区</dt><dd>{s.tables.join('、')} · {s.partitions.join('、') || '无分区条件'}</dd>
    <dt>引擎与行限</dt><dd>{s.dialect} · {s.row_limit===null?'SQL 未设行限':s.row_limit+' 行'} · 预览最多 {s.preview_limit} 行</dd>
    <dt>结果目标</dt><dd>{s.result_target} · 扫描预算未知</dd>
    <dt>发布与映射</dt><dd>{s.release_id} · {s.mapping_commit ?? '无'} · 批次 {s.batch ?? '无'}</dd>
    <dt>计划版本</dt><dd>{s.version} · {new Date(s.expires_at*1000).toLocaleString()} 到期</dd>
  </dl>;
}

function ExecutionHistory({rows}:{rows:Execution[]}){
  return rows.map(row=><details key={row.query_exec_id} className="border-t border-[var(--line)] pt-2">
    <summary className="cursor-pointer">取数 {row.version} · {statuses[row.status]}{row.row_count!==null && ' · '+row.row_count+' 行'} · {row.elapsed_ms} ms</summary>
    <p>{row.dialect} · {row.created_at} · 记录 {row.query_exec_id}</p>
    {row.error_code && <p>错误码 {row.error_code}</p>}
    <pre className={sqlStyle}>{row.sql}</pre>
  </details>);
}

export function QueryCard(props:Props){
  const {current,pending}=useChatSessions();
  if(!current) return null;
  const path='/api/v1/chat/sessions/'+encodeURIComponent(current.session_id)+'/messages/'+encodeURIComponent(props.messageId)+'/';
  return <MessageQuery key={current.project_id+path} {...props} readOnly={props.readOnly || pending} path={path} projectId={current.project_id}/>;
}

function MessageQuery({source,bound,release,readOnly,path,projectId}:Props & {path:string;projectId:string}){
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
  return <section className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--tint)] p-3">
    <h3 ref={heading} tabIndex={-1} className="font-medium">只读取数 · {editing?engine:dialect}</h3>
    {changed && <p role="status">发布、映射或引用已变化，请对照原回答（{release}）重新核对。</p>}
    {!editing && summary && <Scope summary={summary}/>}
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
      {original && <Scope summary={original}/>}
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
    <ExecutionHistory rows={rows}/>
    <AccessibleModal open={review} title="核对只读取数计划" maxWidthClass="max-w-2xl" onClose={()=>setReview(false)}>
      {summary && <div className="space-y-3">
        <Scope summary={summary}/>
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
