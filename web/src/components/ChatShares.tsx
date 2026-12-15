import {Link, useNavigate} from 'react-router-dom';
import {resolvePersonalModel, type PersonalModels} from './usePersonalModels';
import type {ProjectItem} from '../lib/projectsApi';
import {apiRequest, RequestGenerationGuard} from '../lib/apiClient';
import {useEffect, useState, useRef} from 'react';
import type {components} from '../api/schema.generated';
import {AccessibleModal} from './AccessibleModal';
import {sharePath,useChatSessions} from './ChatSessions';
import {buildWorkbenchPath} from '../lib/routes';

type Share = components['schemas']['ShareItem'];
type Summary = components['schemas']['SharedSummary'];

const control = 'max-w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2 disabled:opacity-50';
const action = 'rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50';

export function SummaryText({summary}:{summary:Summary}) {
  return <div className="space-y-2 rounded-xl bg-[var(--tint)] p-4 [overflow-wrap:anywhere]">
    <p className="whitespace-pre-wrap font-semibold">{summary.question_summary}</p>
    <p className="whitespace-pre-wrap leading-6">{summary.answer_summary}</p>
    <p className="text-[var(--muted)]">发布版本 {summary.release_id}</p>
  </div>;
}

export function ShareMessage({messageId,release}:{messageId:string; release?:string}) {
  const chat = useChatSessions();
  const [open,setOpen] = useState(false);
  if (!chat.current || chat.current.lifecycle!=='active' || !release) return null;
  return <>
    <button type="button" className="ml-2 text-[var(--accent)] underline" disabled={chat.pending || chat.runs.busy}
      onClick={()=>setOpen(true)}>分享本轮摘要</button>
    {open && <ShareEditor messageId={messageId} release={release} close={()=>setOpen(false)}/>}
  </>;
}

function ShareEditor({messageId,release,close}:{messageId:string;release:string;close:()=>void}) {
  const {change,pending,error} = useChatSessions();
  const [question,setQuestion] = useState('');
  const [answer,setAnswer] = useState('');
  const [days,setDays] = useState<1|7|30>(7);
  const [preview,setPreview] = useState(false);
  const summary = {question_summary:question.trim(),answer_summary:answer.trim()};
  const valid = summary.question_summary && summary.answer_summary &&
    Array.from(question).length<=160 && Array.from(answer).length<=400;
  return <AccessibleModal open title={preview?'确认分享内容':'分享本轮摘要'} onClose={()=>{if (!pending) close();}}>
    <form className="space-y-4" onSubmit={async event=>{
      event.preventDefault();
      if (!valid || pending) return;
      if (!preview) return setPreview(true);
      if (await change({share:{message_id:messageId,...summary,expires_days:days}})) close();
    }}>
      <p>仅当前项目获准成员可查看。请手写可分享的摘要，勿包含明细、链接、附件、凭据、SQL 或敏感信息。</p>
      {preview ? <>
        <SummaryText summary={{...summary,release_id:release}}/>
        <p>有效期 {days} 天。分享内容固定，后续消息不会追加。成员可将摘要克隆到自己的会话。</p>
        {error && <p role="alert">{error}</p>}
      </> : <>
        <label className="block">问题摘要
          <textarea className={control+' mt-1 w-full'} rows={2} maxLength={160} value={question} placeholder="最多 160 字"
            onChange={e=>setQuestion(e.target.value)}/>
        </label>
        <label className="block">回答摘要
          <textarea className={control+' mt-1 w-full'} rows={4} maxLength={400} value={answer} placeholder="最多 400 字"
            onChange={e=>setAnswer(e.target.value)}/>
        </label>
        <label>分享有效期
          <select aria-label="分享有效期" className={control+' ml-2'} value={days} onChange={e=>setDays(Number(e.target.value) as 1|7|30)}>
            {[1,7,30].map(value=><option key={value} value={value}>{value} 天</option>)}
          </select>
        </label>
      </>}
      <div className="flex flex-wrap justify-end gap-2">
        <button type="button" className={control} disabled={pending} onClick={()=>preview?setPreview(false):close()}>
          {preview?'返回编辑':'取消'}
        </button>
        <button className={action} disabled={!valid || pending}>{preview?'确认分享':'预览分享'}</button>
      </div>
    </form>
  </AccessibleModal>;
}

export function OwnerShares({focusSession}:{focusSession:()=>void}) {
  const {current,runs} = useChatSessions();
  const list = useRef<HTMLDivElement>(null);
  const [focusIndex,setFocusIndex] = useState<number|null>(null);
  useEffect(()=>{
    if (focusIndex===null) return;
    const links = list.current?.querySelectorAll<HTMLButtonElement>('[data-share-copy]');
    if (links?.length) links[Math.min(focusIndex,links.length-1)].focus();
    else focusSession();
    setFocusIndex(null);
  },[focusIndex,focusSession]);
  if (!current || runs.blocked) return null;
  const shares = current.shares?.filter(share=>share.project_id===current.project_id &&
    Date.parse(share.expires_at)>Date.now());
  if (!shares?.length) return null;
  return <div ref={list} className="space-y-2">
    {shares.map((share,index)=><ShareLink key={share.share_id} share={share} onRemoved={()=>setFocusIndex(index)}/>)}
  </div>;
}

function ShareLink({share,onRemoved}:{share:Share;onRemoved:()=>void}) {
  const {pending,revokeShare} = useChatSessions();
  const [confirm,setConfirm] = useState(false);
  const [expired,setExpired] = useState(false);
  useEffect(()=>expireAt(share.expires_at,()=>setExpired(true)),[share.expires_at]);
  const [status,setStatus] = useState('');
  if (expired) return null;
  const url = new URL(buildWorkbenchPath({projectId:share.project_id,view:'ask'}),window.location.origin);
  url.searchParams.set('share',share.share_id);
  return <section className="space-y-2 rounded-xl border border-[var(--line)] p-3 [overflow-wrap:anywhere]">
    <p>已分享 · {share.question_summary}</p>
    <p className="text-[var(--muted)]">{new Date(share.expires_at).toLocaleString()} 到期</p>
    <button type="button" data-share-copy className={control} onClick={async ()=>{
      try {
        await navigator.clipboard.writeText(url.href);
        setStatus('分享链接已复制');
      } catch {
        setStatus(url.href);
      }
    }}>复制分享链接</button>
    <button type="button" className={control+' ml-2'} disabled={pending} onClick={()=>setConfirm(true)}>撤销分享</button>
    <AccessibleModal open={confirm} title="撤销分享？" onClose={()=>{if (!pending) setConfirm(false);}}>
      <p>链接将立即失效，已克隆的独立会话不受影响。</p>
      <button className={control+' mt-3'} disabled={pending} onClick={async ()=>{
        if (await revokeShare(share.share_id)) onRemoved();
        setConfirm(false);
      }}>确认撤销</button>
    </AccessibleModal>
    {status && <p role="status">{status}</p>}
  </section>;
}

// Long shares can outlive a browser's maximum timer delay.
function expireAt(value:string, expire:()=>void) {
  let timer:number;
  function check() {
    const remaining = Date.parse(value)-Date.now();
    if (remaining>0) timer = window.setTimeout(check,Math.min(remaining,86400000));
    else expire();
  }
  check();
  return ()=>window.clearTimeout(timer);
}

type CloneProps = {project:ProjectItem; models:PersonalModels};

export function SharedConversation({id,project,models}:CloneProps & {id:string}) {
  const projectId = project.project_id;
  const {onUnauthorized} = useChatSessions();
  const [share,setShare] = useState<Share|'loading'|'unavailable'|'retry'>('loading');
  const checking = share!=='unavailable' && share!=='retry';
  useEffect(()=>{
    if (!checking) return;
    const guard = new RequestGenerationGuard();
    let stopExpiry = ()=>{};
    let refresh:number;
    let timeout:number|undefined;
    function cancel() {
      guard.abort();
      window.clearTimeout(refresh);
      window.clearTimeout(timeout);
      timeout = undefined;
      stopExpiry();
    }
    function fail(state:'retry'|'unavailable') {
      cancel();
      setShare(state);
    }
    async function check() {
      if (document.hidden) return;
      window.clearTimeout(refresh);
      const {signal} = guard.next();
      // A stalled recheck cannot extend the last grant, even on repeated focus.
      timeout ??= window.setTimeout(()=>fail('retry'),8000);
      const result = await apiRequest<Share>(sharePath(projectId,id),{signal,cache:'no-store',onUnauthorized});
      if (signal.aborted) return;
      window.clearTimeout(timeout);
      timeout = undefined;
      if (result.httpStatus===0 || result.httpStatus>=500 || result.httpStatus===429) return fail('retry');
      const row = result.data;
      if (!result.ok || row?.share_id!==id || row.project_id!==projectId || !(Date.parse(row.expires_at)>Date.now())) {
        return fail('unavailable');
      }
      setShare(row);
      stopExpiry();
      stopExpiry = expireAt(row.expires_at,()=>fail('unavailable'));
      refresh = window.setTimeout(check,15000);
    }
    function visible() {
      cancel();
      setShare('loading');
      if (!document.hidden) void check();
    }
    void check();
    window.addEventListener('focus',check);
    document.addEventListener('visibilitychange',visible);
    return ()=>{
      cancel();
      window.removeEventListener('focus',check);
      document.removeEventListener('visibilitychange',visible);
    };
  },[projectId,id,onUnauthorized,checking]);

  if (share==='loading') return <p role="status">正在读取分享…</p>;
  if (share==='unavailable') return <p role="alert">分享已失效或无权访问。</p>;
  if (share==='retry') return <div className="space-y-2">
    <p role="alert">暂时无法核验分享，请稍后重试。</p>
    <button className={control} onClick={()=>setShare('loading')}>重新读取分享</button>
  </div>;
  return <section className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4 text-[14px]">
    <h2 className="text-[17px] font-semibold">只读分享快照</h2>
    <SummaryText summary={share}/>
    <p className="text-[var(--muted)]">{new Date(share.expires_at).toLocaleString()} 到期</p>
    <CloneForm share={share} project={project} models={models} invalidate={()=>setShare('unavailable')}/>
  </section>;
}

function CloneForm({project,models,share,invalidate}:CloneProps & {share:Share; invalidate:()=>void}) {
  const navigate = useNavigate();
  const {remember,onUnauthorized} = useChatSessions();
  const guard = useRef(new RequestGenerationGuard());
  const [choice,setChoice] = useState<{agent?:string;model?:string;level?:string}>({});
  const [dialect,setDialect] = useState(project.default_dialect ?? 'Doris');
  const [cloning,setCloning] = useState(false);
  const [error,setError] = useState('');
  useEffect(()=>{
    const requests = guard.current;
    return ()=>requests.abort();
  },[]);
  const {runners,runner,options,model,levels,level,staleLevel} = resolvePersonalModel(models,choice);
  const projectId = project.project_id;
  const warehouse = project.type==='warehouse';

  async function clone() {
    if (!runner || !model || staleLevel || cloning || models.pending) return;
    if (Date.parse(share.expires_at)<=Date.now()) return invalidate();
    const {signal} = guard.current.next();
    setCloning(true);
    setError('');
    const body:components['schemas']['ChatConfiguration'] = {
      agent_runner:runner.agent_id,model_id:model.model_id,thinking_level:level,...(warehouse && {dialect}),
    };
    const result = await apiRequest<components['schemas']['ChatSessionItem']>(sharePath(projectId,share.share_id,true),{
      method:'POST',body,signal,onUnauthorized,cache:'no-store',
    });
    if (signal.aborted) return;
    setCloning(false);
    if ([401,403,404,410].includes(result.httpStatus)) return invalidate();
    const row = result.data;
    if (!result.ok || !row?.session_id || row.project_id!==projectId || row.shared_summary?.release_id!==share.release_id ||
        row.shared_summary.question_summary!==share.question_summary || row.shared_summary.answer_summary!==share.answer_summary) {
      setError('克隆未确认，请核对个人模型配置与会话列表。');
      return;
    }
    remember(row.session_id);
    navigate(buildWorkbenchPath({projectId,view:'ask'}),{replace:true});
  }

  return <div className="space-y-3 border-t border-[var(--line)] pt-4">
    <p>克隆后可在自己的会话中继续追问。仅复制摘要，使用本人的模型与权限。</p>
    {!runners.length ? <p>{models.pending?'正在读取个人配置…':'暂无可用运行器，请检查个人模型配置。'}
      <Link className="ml-2 text-[var(--accent)] underline" to={buildWorkbenchPath({projectId,view:'settings'})}>问数设置</Link>
    </p> : <fieldset disabled={cloning || !!models.pending} className="flex min-w-0 flex-wrap items-center gap-2">
      <select className={control} aria-label="克隆运行器" value={runner?.agent_id ?? ''}
        onChange={e=>setChoice({agent:e.target.value})}>
        {!runner && <option value="" disabled>运行器已停用，请重选</option>}
        {runners.map(r=><option key={r.agent_id} value={r.agent_id}>{r.display_name}</option>)}
      </select>
      <select className={control} aria-label="克隆问数模型" value={model?.model_id ?? ''} disabled={!options.length}
        onChange={e=>setChoice({agent:runner?.agent_id,model:e.target.value})}>
        {!model && <option value="" disabled>{options.length?'模型已不可用，请重选':'未选模型'}</option>}
        {options.map(option=><option key={option.model_id}>{option.model_id}</option>)}
      </select>
      {!options.length && <Link className="text-[var(--accent)] underline"
        to={buildWorkbenchPath({projectId,view:'settings'})} state={{modelAgent:runner?.agent_id}}>模型偏好</Link>}
      {!!levels.length && <select className={control} aria-label="克隆思考档位" value={level ?? ''}
        onChange={e=>setChoice({agent:runner?.agent_id,model:model?.model_id,level:e.target.value})}>
        {staleLevel && <option value="" disabled>原档位已不可用，请重选</option>}
        {levels.map(value=><option key={value}>{value}</option>)}
      </select>}
      {staleLevel && !levels.length && <button className={control} onClick={()=>setChoice({...choice,level:undefined})}>改用标准推理</button>}
      {warehouse && <select aria-label="克隆问数方言" className={control} value={dialect}
        onChange={e=>setDialect(e.target.value==='Doris'?'Doris':'Presto')}><option>Doris</option><option>Presto</option></select>}
      <button className={action} disabled={!model || staleLevel || project.status!=='active'} onClick={()=>void clone()}>
        {cloning?'正在克隆…':'克隆到我的会话'}
      </button>
    </fieldset>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
