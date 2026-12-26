import {Flag} from 'lucide-react';
import type {components} from '../api/schema.generated';
import {useEffect, useRef, useState} from 'react';
import {apiRequest, RequestGenerationGuard} from '../lib/apiClient';
import type {Turn} from '../lib/chatRun';
import {EvidenceLocation} from './EvidenceLocation';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';

const control = 'mt-1 block w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2 text-[14px]';
type Receipt = components['schemas']['FeedbackReceipt'];
const flagIcon=<Flag size={14} aria-hidden="true"/>;

export function ChatCorrection({turn}:{turn:Turn}) {
  const {current,pending,onUnauthorized,runs} = useChatSessions();
  const [open,setOpen] = useState(false);
  const [target,setTarget] = useState('');
  const [reason,setReason] = useState('');
  const [expected,setExpected] = useState('');
  const [sending,setSending] = useState(false);
  const [error,setError] = useState('');
  const [receipt,setReceipt] = useState<Receipt|null>(null);
  const guard = useRef(new RequestGenerationGuard());
  useEffect(()=>{
    const requests = guard.current;
    return ()=>requests.abort();
  },[]);
  if (!current || current.lifecycle!=='active') return null;
  const refs = Array.from(new Set(turn.citations.filter(c=>c.zone==='C').map(c=>c.ref)));
  const ready = !pending && !sending && reason.trim() && expected.trim() && (!target || refs.includes(target));
  return <>
    <button type="button" className="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-[var(--muted)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--accent)] disabled:opacity-50" disabled={pending}
      onClick={()=>setOpen(true)}>{flagIcon}就地提纠错</button>
    {receipt && <p role="status" className="w-full text-xs text-[var(--accent)]">已登记纠错 {receipt.item_id} · {receipt.auto_draft_triggered?'已触发初稿生成':'未触发新的初稿生成'}</p>}
    {open && <AccessibleModal open title="对本轮回答提纠错" maxWidthClass="ml-auto max-w-lg" onClose={()=>{if (!sending) setOpen(false);}}>
      <form className="space-y-4" onSubmit={async event=>{
        event.preventDefault();
        if (!ready) return;
        setSending(true);
        setError('');
        const {signal} = guard.current.next();
        const path = '/api/v1/chat/sessions/'+encodeURIComponent(current.session_id)+'/corrections?'+
          new URLSearchParams({project_id:current.project_id});
        const result = await apiRequest<Receipt>(path,{
          method:'POST',signal,onUnauthorized,cache:'no-store',
          body:{message_id:turn.message_id,...(target && {target_entity_ref:target}),
            reason:reason.trim(),expected_definition:expected.trim()} satisfies components['schemas']['Correction'],
        });
        if (signal.aborted) return;
        setSending(false);
        if (result.httpStatus===403) return runs.revoke();
        if (!result.ok || !result.data?.item_id || result.data.channel!=='correction') {
          setError(result.httpStatus===422?'请检查纠错内容与目标。':'未能确认纠错，请稍后重试。');
          return;
        }
        setReceipt(result.data);
        setOpen(false);
        setReason('');
        setExpected('');
        setTarget('');
      }}>
        <p className="font-medium">{turn.content}</p>
        <p>发布版本 {turn.release} · 仅提交纠错说明供人工审校。请勿填写结果行、附件内容或凭据。</p>
        <fieldset disabled={sending} className="min-w-0 space-y-3">
          {!!refs.length && <label className="block">纠错目标
            <select aria-label="纠错目标" className={control} value={target} onChange={event=>setTarget(event.target.value)}>
              <option value="">整条回答</option>
              {refs.map(ref=><option key={ref}>{ref}</option>)}
            </select>
            {turn.citations.filter(c=>c.zone==='C' && c.ref===target).map(c=><span className="block" key={c.id}><EvidenceLocation item={c}/></span>)}
          </label>}
          <label className="block">纠错原因
            <textarea rows={3} value={reason} maxLength={400} required className={control}
              placeholder="说明哪里有误，最多 400 字" onChange={e=>setReason(e.target.value)}/>
          </label>
          <label className="block">期望定义
            <textarea rows={4} value={expected} maxLength={512} required className={control}
              placeholder="填写建议口径，最多 512 字" onChange={e=>setExpected(e.target.value)}/>
          </label>
          {error && <p role="alert">{error}</p>}
          <button disabled={!ready} className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50">
            {sending?'正在提交…':'提交纠错'}
          </button>
        </fieldset>
      </form>
    </AccessibleModal>}
  </>;
}
