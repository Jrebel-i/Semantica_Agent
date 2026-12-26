import {Share2} from 'lucide-react';
import {Link, useNavigate} from 'react-router-dom';
import {resolvePersonalModel, type PersonalModels} from './usePersonalModels';
import type {ProjectItem} from '../lib/projectsApi';
import {apiRequest, RequestGenerationGuard} from '../lib/apiClient';
import {useEffect, useState, useRef} from 'react';
import type {components} from '../api/schema.generated';
import {ShareDialog,SummaryText} from './ShareDialog';
export {ShareDialog,SummaryText};
import {sharePath,useChatSessions} from './ChatSessions';
import {buildWorkbenchPath} from '../lib/routes';

type Share = components['schemas']['ShareItem'];
const action = 'rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50';
const control = 'max-w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2 disabled:opacity-50';
const shareIcon=<Share2 size={14} aria-hidden="true"/>;

export function ShareMessage({messageId}:{messageId?:string}) {
  const chat = useChatSessions();
  const [open,setOpen] = useState(false);
  const target = chat.current;
  if (!target || !chat.writable || chat.runs.blocked) return null;
  const manage = !messageId && target.shares?.some(s=>s.project_id===target.project_id && Date.parse(s.expires_at)>Date.now());
  if (target.lifecycle==='archived' && (messageId || (!manage && !open))) return null;
  return <>
    <button type="button"
      className={messageId
        ? 'inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-[var(--muted)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--accent)] disabled:opacity-50'
        : 'inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-sm text-[var(--sub)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--ink)] disabled:opacity-50'}
      disabled={chat.pending || chat.rowPending}
      onClick={()=>setOpen(true)}>
      {messageId ? shareIcon : <Share2 size={15} aria-hidden="true"/>}{messageId?'分享本轮摘要':manage || target.lifecycle==='archived'?'管理链接':'分享'}
    </button>
    {open && <ShareDialog target={target} turns={chat.runs.turns} messageId={messageId} close={()=>setOpen(false)}/>}
  </>;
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
    <p>{project.name}</p>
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
