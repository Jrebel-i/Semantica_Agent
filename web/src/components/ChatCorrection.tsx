import {Flag} from 'lucide-react';
import type {components} from '../api/schema.generated';
import {useId, useLayoutEffect, useRef, useState} from 'react';
import {createPortal} from 'react-dom';
import {RequestGenerationGuard} from '../lib/apiClient';
import {registerCorrection} from '../lib/evolutionChatApi';
import type {Turn} from '../lib/chatRun';
import {EvidenceLocation} from './EvidenceLocation';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';

import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { SelectField, TextareaField } from './ui/FormControls';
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
  const formId = useId();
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
      <Button size="sm" variant="ghost" leadingIcon={flagIcon} disabled={pending}
        onClick={()=>{
          if (ref!==lockedRef) {
            setReason('');
            setExpected('');
            setError('');
            setReceipt(null);
          }
          setLockedRef(ref);
          setOpen(true);
        }}>{ref?'纠正这条定义':'就地提纠错'}</Button>
      {receipt && ref===lockedRef && <Notice tone="success" className="w-full">
        {registration[receipt.registration_kind] ?? '已登记纠错'} {receipt.receipt_id ?? receipt.item_id} · {receipt.auto_draft_triggered?'已触发初稿生成':'未触发新的初稿生成'}
      </Notice>}
    </>;
  }
  const dialog = eligible && open && createPortal(<AccessibleModal open title="对本轮回答提纠错" maxWidthClass="ml-auto max-w-lg" onClose={()=>{if (!writing.current) setOpen(false);}}
    footer={<>
      <Button disabled={sending} onClick={()=>setOpen(false)}>取消</Button>
      <Button form={formId} type="submit" variant="primary" loading={sending} disabled={!ready}>{sending?'正在提交…':'提交纠错'}</Button>
    </>}>
      <form id={formId} className="space-y-4" onSubmit={async event=>{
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
        <Panel variant="subtle" className="space-y-2 [overflow-wrap:anywhere]">
          <p className="font-medium">{turn.content}</p>
          <p className="text-sm leading-6 text-[var(--sub)]">发布版本 {turn.release} · 仅提交纠错说明供人工审校。请勿填写结果行、附件内容或凭据。</p>
        </Panel>
        <fieldset disabled={sending} className="min-w-0 space-y-3">
          {!!refs.length && <div>
            <SelectField id={`${formId}-target`} size="medium" label="纠错目标" disabled={!!lockedRef} value={target} onChange={event=>setTarget(event.target.value)}>
              <option value="">整条回答</option>
              {refs.map(ref=><option key={ref}>{ref}</option>)}
            </SelectField>
            {turn.citations.filter(c=>c.zone==='C' && c.ref===target).map(c=><span className="block" key={c.id}><EvidenceLocation item={c}/></span>)}
          </div>}
          <div className="flex flex-wrap gap-2" role="group" aria-label="常见纠错原因">
            {reasons.map(text=>{
              const next = reason.trim() ? `${reason}、${text}` : text;
              return <Button key={text} size="sm" variant="ghost" disabled={next.length>400}
                className="rounded-full bg-[var(--tint2)] text-[var(--accent)]"
                onClick={()=>setReason(next)}>{text}</Button>;
            })}
          </div>
          <TextareaField id={`${formId}-reason`} label="纠错原因" rows={3} value={reason} onValue={setReason}
            size="large" maxLength={400} required placeholder="说明哪里有误，最多 400 字" hint={`${reason.length}/400 字`}/>
          <TextareaField id={`${formId}-expected`} label="期望定义" rows={4} value={expected} onValue={setExpected}
            size="large" maxLength={512} required placeholder="填写建议口径，最多 512 字" hint={`请先脱敏。${expected.length}/512 字，可分行填写。`}/>
          {error && <Notice tone="danger">{error}</Notice>}
        </fieldset>
      </form>
    </AccessibleModal>,document.body);
  return {trigger,dialog,open};
}
