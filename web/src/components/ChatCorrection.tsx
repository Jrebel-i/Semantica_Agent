import {Flag} from 'lucide-react';
import type {components} from '../api/schema.generated';
import {useLayoutEffect, useRef, useState} from 'react';
import {createPortal} from 'react-dom';
import {RequestGenerationGuard} from '../lib/apiClient';
import {registerCorrection} from '../lib/evolutionChatApi';
import type {Turn} from '../lib/chatRun';
import {EvidenceLocation} from './EvidenceLocation';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';

const control = 'mt-1 block w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2 text-[14px]';
type Receipt = components['schemas']['FeedbackReceipt'];
const flagIcon=<Flag size={14} aria-hidden="true"/>;

const reasons = ['口径/公式有误','缺少排除或过滤条件','业务术语/别名不准','字段或表映射不对','统计时间窗口/粒度有误'];
const registration = {created:'已新建纠错',merged:'已合并到已有事项',replayed:'已返回原回执，未重复登记'};

export function ChatCorrection({turn,refresh}:{turn:Turn;refresh:()=>void}) {
  const correction = useChatCorrection(turn,refresh);
  return <>{correction.trigger()}{correction.dialog}</>;
}

export function useChatCorrection(turn:Turn,refresh?:()=>void) {
  const {current,pending,onUnauthorized,runs} = useChatSessions();
  const [open,setOpen] = useState(false);
  const [lockedRef,setLockedRef] = useState<string>();
  const [selection,setTarget] = useState('');
  const target = lockedRef ?? selection;
  const writing = useRef(false);
  const [reason,setReason] = useState('');
  const [expected,setExpected] = useState('');
  const [sending,setSending] = useState(false);
  const [error,setError] = useState('');
  const [receipt,setReceipt] = useState<Receipt|null>(null);
  const guard = useRef(new RequestGenerationGuard());
  useLayoutEffect(()=>{
    const requests = guard.current;
    return ()=>{
      requests.abort();
      writing.current = false;
      setSending(false);
    };
  },[current?.project_id,current?.session_id]);
  const eligible = current?.lifecycle==='active' && !turn.is_evaluation && turn.status==='completed' && !!refresh;
  const refs = Array.from(new Set(turn.citations.filter(c=>c.zone==='C').map(c=>c.ref)));
  const ready = !pending && !sending && reason.trim() && expected.trim() && (!target || refs.includes(target));
  function trigger(ref?:string) {
    if (!eligible) return null;
    return <>
      <button type="button" className="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-[var(--muted)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--accent)] disabled:opacity-50" disabled={pending}
        onClick={()=>{
          if (ref!==lockedRef) {
            setReason('');
            setExpected('');
            setError('');
            setReceipt(null);
          }
          setLockedRef(ref);
          setOpen(true);
        }}>{flagIcon}{ref?'纠正这条定义':'就地提纠错'}</button>
      {receipt && ref===lockedRef && <p role="status" className="w-full text-xs text-[var(--accent)]">
        {registration[receipt.registration_kind] ?? '已登记纠错'} {receipt.receipt_id ?? receipt.item_id} · {receipt.auto_draft_triggered?'已触发初稿生成':'未触发新的初稿生成'}
      </p>}
    </>;
  }
  const dialog = eligible && open && createPortal(<AccessibleModal open title="对本轮回答提纠错" maxWidthClass="ml-auto max-w-lg" onClose={()=>{if (!writing.current) setOpen(false);}}>
      <form className="space-y-4" onSubmit={async event=>{
        event.preventDefault();
        if (!ready || writing.current) return;
        writing.current=true;
        setSending(true);
        setError('');
        const {signal} = guard.current.next();
        const result = await registerCorrection(current.session_id,current.project_id,{
          message_id:turn.message_id,...(target && {target_entity_ref:target}),
          reason:reason.trim(),expected_definition:expected.trim(),
        },{signal,onUnauthorized});
        if (signal.aborted) return;
        writing.current=false;
        setSending(false);
        if ([401,403].includes(result.httpStatus)) return runs.revoke(result.requestId);
        if (!result.ok || !result.data?.item_id || result.data.channel!=='correction') {
          const rid = result.requestId ? `（请求号 ${result.requestId}）` : '';
          setError((result.httpStatus===422?'请检查纠错内容与目标。':'未能确认纠错，请稍后重试。')+rid);
          return;
        }
        setReceipt(result.data);
        refresh();
        setOpen(false);
        setReason('');
        setExpected('');
        setTarget('');
      }}>
        <p className="font-medium">{turn.content}</p>
        <p>发布版本 {turn.release} · 仅提交纠错说明供人工审校。请勿填写结果行、附件内容或凭据。</p>
        <fieldset disabled={sending} className="min-w-0 space-y-3">
          {!!refs.length && <label className="block">纠错目标
            <select aria-label="纠错目标" disabled={!!lockedRef} className={control} value={target} onChange={event=>setTarget(event.target.value)}>
              <option value="">整条回答</option>
              {refs.map(ref=><option key={ref}>{ref}</option>)}
            </select>
            {turn.citations.filter(c=>c.zone==='C' && c.ref===target).map(c=><span className="block" key={c.id}><EvidenceLocation item={c}/></span>)}
          </label>}
          <div className="flex flex-wrap gap-2">
            {reasons.map(text=>{
              const next = reason.trim() ? `${reason}、${text}` : text;
              return <button key={text} type="button" disabled={next.length>400}
                className="rounded-full bg-[var(--tint)] px-3 py-1.5 text-xs text-[var(--accent)] disabled:opacity-50"
                onClick={()=>setReason(next)}>{text}</button>;
            })}
          </div>
          <label className="block">纠错原因
            <textarea rows={3} value={reason} maxLength={400} required className={control}
              placeholder="说明哪里有误，最多 400 字" onChange={e=>setReason(e.target.value)}/>
          </label>
          <label className="block">期望定义
            <textarea rows={4} value={expected} maxLength={512} required className={control}
              placeholder="填写建议口径，最多 512 字" onChange={e=>setExpected(e.target.value)}/>
          </label>
          <p className="text-xs text-[var(--muted)]">请先脱敏。原因 {reason.length}/400 字 · 期望定义 {expected.length}/512 字，可分行填写。</p>
          {error && <p role="alert">{error}</p>}
          <button disabled={!ready} className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50">
            {sending?'正在提交…':'提交纠错'}
          </button>
        </fieldset>
      </form>
    </AccessibleModal>,document.body);
  return {trigger,dialog,open};
}
