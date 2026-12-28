import {Share2} from 'lucide-react';
import {Link, useNavigate} from 'react-router-dom';
import {resolvePersonalModel, type PersonalModels} from './usePersonalModels';
import type {ProjectItem} from '../lib/projectsApi';
import {apiRequest, RequestGenerationGuard} from '../lib/apiClient';
import {useCallback, useEffect, useLayoutEffect, useRef, useState} from 'react';
import type {components} from '../api/schema.generated';
import {ShareDialog,SummaryText} from './ShareDialog';
export {ShareDialog,SummaryText};
import {sharePath,useChatSessions} from './ChatSessions';
import {buildWorkbenchPath} from '../lib/routes';

type Share = components['schemas']['ShareItem'];
import {Button} from './ui/Button';
import {Panel} from './ui/Panel';
import {Notice} from './ui/Notice';
import {SelectField} from './ui/FormControls';

export function ShareMessage({messageId}:{messageId?:string}) {
  const chat = useChatSessions();
  const [open,setOpen] = useState(false);
  const target = chat.current;
  if (!target || !chat.writable || chat.runs.blocked) return null;
  const manage = !messageId && target.shares?.some(s=>s.project_id===target.project_id && Date.parse(s.expires_at)>Date.now());
  if (target.lifecycle==='archived' && (messageId || (!manage && !open))) return null;
  return <>
    <Button variant="ghost" size="sm" leadingIcon={<Share2 size={16} aria-hidden/>}
      disabled={chat.pending || chat.rowPending}
      onClick={()=>setOpen(true)}>
      {messageId?'分享本轮摘要':manage || target.lifecycle==='archived'?'管理链接':'分享'}
    </Button>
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
  const [masked,setMasked] = useState(true);
  const [recheckWarning,setRecheckWarning] = useState(false);
  const cloneBusyRef = useRef(false);
  const cloneDirtyRef = useRef(false);
  const invalidatedRef = useRef(false);
  const recheckNowRef = useRef<(()=>void)|null>(null);
  const invalidateShareRef = useRef<(()=>void)|null>(null);
  const updateCloneState = useCallback((state:{busy:boolean; dirty:boolean})=>{
    const wasBusy = cloneBusyRef.current;
    cloneBusyRef.current = state.busy;
    cloneDirtyRef.current = state.dirty;
    if (wasBusy && !state.busy && !invalidatedRef.current) recheckNowRef.current?.();
  },[]);
  useEffect(()=>{
    invalidatedRef.current = false;
  },[projectId,id]);
  const shareExpiresAt = typeof share==='object' ? share.expires_at : null;
  useEffect(()=>{
    if (!shareExpiresAt) return;
    return expireAt(shareExpiresAt,()=>{
      if (invalidateShareRef.current) {
        invalidateShareRef.current();
      } else {
        invalidatedRef.current = true;
        setMasked(true);
        setRecheckWarning(false);
        setShare('unavailable');
      }
    });
  },[shareExpiresAt]);
  const checking = share!=='unavailable' && share!=='retry';
  useEffect(()=>{
    if (!checking) {
      recheckNowRef.current = null;
      invalidateShareRef.current = null;
      return;
    }
    const guard = new RequestGenerationGuard();
    let refresh:number;
    let timeout:number|undefined;
    function cancel() {
      guard.abort();
      window.clearTimeout(refresh);
      window.clearTimeout(timeout);
      timeout = undefined;
    }
    function fail(state:'retry'|'unavailable') {
      cancel();
      setMasked(true);
      if (state==='unavailable') {
        invalidatedRef.current = true;
        recheckNowRef.current = null;
      }
      if (state==='retry' && (cloneBusyRef.current || cloneDirtyRef.current)) {
        setRecheckWarning(true);
        refresh = window.setTimeout(check,15000);
        return;
      }
      setRecheckWarning(false);
      setShare(state);
    }
    async function check() {
      if (document.hidden || invalidatedRef.current) return;
      window.clearTimeout(refresh);
      setMasked(true);
      setRecheckWarning(false);
      const {generation,signal} = guard.next();
      // A stalled recheck cannot extend the last grant, even on repeated focus.
      timeout ??= window.setTimeout(()=>fail('retry'),8000);
      const result = await apiRequest<Share>(sharePath(projectId,id),{signal,cache:'no-store',onUnauthorized});
      if (signal.aborted || !guard.isCurrent(generation) || invalidatedRef.current) return;
      window.clearTimeout(timeout);
      timeout = undefined;
      if (result.httpStatus===0 || result.httpStatus>=500 || result.httpStatus===429) return fail('retry');
      const row = result.data;
      if (!result.ok || row?.share_id!==id || row.project_id!==projectId || !(Date.parse(row.expires_at)>Date.now())) {
        return fail('unavailable');
      }
      setShare(row);
      setMasked(false);
      setRecheckWarning(false);
      refresh = window.setTimeout(check,15000);
    }
    function visible() {
      if (invalidatedRef.current) return;
      cancel();
      setMasked(true);
      setRecheckWarning(false);
      if (!cloneBusyRef.current && !cloneDirtyRef.current) setShare('loading');
      if (!document.hidden) void check();
    }
    recheckNowRef.current = ()=>{
      if (!document.hidden && !invalidatedRef.current) void check();
    };
    invalidateShareRef.current = ()=>{
      fail('unavailable');
    };
    void check();
    window.addEventListener('focus',check);
    document.addEventListener('visibilitychange',visible);
    return ()=>{
      recheckNowRef.current = null;
      invalidateShareRef.current = null;
      cancel();
      window.removeEventListener('focus',check);
      document.removeEventListener('visibilitychange',visible);
    };
  },[projectId,id,onUnauthorized,checking]);

  if (share==='loading') return <Notice>正在读取分享…</Notice>;
  if (share==='unavailable') return <Notice tone="danger">分享已失效或无权访问。</Notice>;
  if (share==='retry') return <Notice tone="danger" action={<Button onClick={()=>{ setMasked(true); setRecheckWarning(false); setShare('loading'); }}>重新读取分享</Button>}>
    暂时无法核验分享，请稍后重试。
  </Notice>;
  return <Panel title="只读分享快照" description={project.name} className="mx-auto w-full max-w-3xl space-y-4 [overflow-wrap:anywhere]">
    {recheckWarning ? <Notice tone="warning" action={<Button size="sm" onClick={()=>recheckNowRef.current?.()}>重新核验分享</Button>}>
      暂时无法核验分享，已隐藏摘要，请稍后重试。
    </Notice> : masked ? <Notice>正在核验分享…</Notice> : <>
      <SummaryText summary={share}/>
      <p className="text-[var(--muted)]">{new Date(share.expires_at).toLocaleString()} 到期</p>
    </>}
    <CloneForm share={share} project={project} models={models} invalidate={()=>{
      if (invalidateShareRef.current) {
        invalidateShareRef.current();
      } else {
        invalidatedRef.current = true;
        setMasked(true);
        setRecheckWarning(false);
        setShare('unavailable');
      }
    }} onStateChange={updateCloneState}/>
  </Panel>;
}

function CloneForm({project,models,share,invalidate,onStateChange}:CloneProps & {
  share:Share;
  invalidate:()=>void;
  onStateChange?:(state:{busy:boolean; dirty:boolean})=>void;
}) {
  const navigate = useNavigate();
  const {remember,onUnauthorized} = useChatSessions();
  const guard = useRef(new RequestGenerationGuard());
  const [choice,setChoice] = useState<{agent?:string;model?:string;level?:string}>({});
  const defaultDialect = project.default_dialect ?? 'Doris';
  const [dialect,setDialect] = useState(defaultDialect);
  const [cloning,setCloning] = useState(false);
  const [error,setError] = useState('');
  const dirty = Boolean(choice.agent || choice.model || choice.level || error) || dialect !== defaultDialect;
  useLayoutEffect(()=>{
    onStateChange?.({busy:cloning, dirty});
  },[cloning, dirty, onStateChange]);
  useEffect(()=>{
    const requests = guard.current;
    return ()=>{
      requests.abort();
      onStateChange?.({busy:false, dirty:false});
    };
  },[onStateChange]);
  const {runners,runner,options,model,levels,level,staleLevel} = resolvePersonalModel(models,choice);
  const projectId = project.project_id;
  const warehouse = project.type==='warehouse';

  async function clone() {
    if (!runner || !model || staleLevel || cloning || models.pending) return;
    if (Date.parse(share.expires_at)<=Date.now()) return invalidate();
    const {signal} = guard.current.next();
    onStateChange?.({busy:true, dirty});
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
    </p> : <fieldset disabled={cloning || !!models.pending} className="grid min-w-0 items-end gap-3 sm:grid-cols-2">
      <SelectField id="clone-runner" size="medium" label="克隆运行器" value={runner?.agent_id ?? ''}
        onChange={e=>setChoice({agent:e.target.value})}>
        {!runner && <option value="" disabled>运行器已停用，请重选</option>}
        {runners.map(r=><option key={r.agent_id} value={r.agent_id}>{r.display_name}</option>)}
      </SelectField>
      <SelectField id="clone-model" size="medium" label="克隆问数模型" value={model?.model_id ?? ''} disabled={!options.length}
        onChange={e=>setChoice({agent:runner?.agent_id,model:e.target.value})}>
        {!model && <option value="" disabled>{options.length?'模型已不可用，请重选':'未选模型'}</option>}
        {options.map(option=><option key={option.model_id}>{option.model_id}</option>)}
      </SelectField>
      {!options.length && <Link className="text-[var(--accent)] underline"
        to={buildWorkbenchPath({projectId,view:'settings'})} state={{modelAgent:runner?.agent_id}}>模型偏好</Link>}
      {!!levels.length && <SelectField id="clone-level" size="medium" label="克隆思考档位" value={level ?? ''}
        onChange={e=>setChoice({agent:runner?.agent_id,model:model?.model_id,level:e.target.value})}>
        {staleLevel && <option value="" disabled>原档位已不可用，请重选</option>}
        {levels.map(value=><option key={value}>{value}</option>)}
      </SelectField>}
      {staleLevel && !levels.length && <Button onClick={()=>setChoice({...choice,level:undefined})}>改用标准推理</Button>}
      {warehouse && <SelectField id="clone-dialect" size="medium" label="克隆问数方言" value={dialect}
        onChange={e=>setDialect(e.target.value==='Doris'?'Doris':'Presto')}><option>Doris</option><option>Presto</option></SelectField>}
      <Button variant="primary" className="justify-self-end sm:col-span-2" loading={cloning} disabled={!model || staleLevel || project.status!=='active'} onClick={()=>void clone()}>
        {cloning?'正在克隆…':'克隆到我的会话'}
      </Button>
    </fieldset>}
    {error && <Notice tone="danger">{error}</Notice>}
  </div>;
}
