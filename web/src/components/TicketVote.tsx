import {ThumbsUp} from 'lucide-react';
import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest, RequestGenerationGuard} from '../lib/apiClient';
import type {Turn} from '../lib/chatRun';
import {useChatSessions} from './ChatSessions';

type Receipt = components['schemas']['TicketReceipt'];
const labels = {pending:'待审定',approved:'已审定',removed:'已移除'};
const voteIcon=<ThumbsUp size={14} aria-hidden="true"/>;

export function TicketVote({turn}:{turn:Turn}) {
  const {current}=useChatSessions();
  return <Vote key={JSON.stringify([current?.project_id,current?.session_id,turn.message_id])} turn={turn}/>;
}

function Vote({turn}:{turn:Turn}) {
  const {current,pending,onUnauthorized,runs}=useChatSessions();
  const [receipt,setReceipt]=useState<Receipt|null>(null);
  const [saving,setSaving]=useState(false);
  const [requestId,setRequestId]=useState<string|null>(null);
  const [error,setError]=useState('');
  const guard=useRef(new RequestGenerationGuard());
  useEffect(()=>{
    const requests=guard.current;
    return ()=>requests.abort();
  },[]);
  const ticket=turn.ticket ?? receipt;
  if(ticket) return <span role="status" className="wb-chip">已点赞 · {ticket.ticket_id} · {labels[ticket.status]}</span>;
  if(turn.is_evaluation || (turn.awaitingClarification && !turn.resolved_clarification?.trim()) || turn.gapId || !current || current.lifecycle!=='active') return null;
  return <>
    <button type="button" className="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-[var(--muted)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--accent)] disabled:opacity-50" disabled={pending || saving} onClick={async()=>{
      setSaving(true);
      setError('');
      const {signal}=guard.current.next();
      const path='/api/v1/chat/sessions/'+encodeURIComponent(current.session_id)+'/messages/'+
        encodeURIComponent(turn.message_id)+'/upvote-ticket?'+new URLSearchParams({project_id:current.project_id});
      const res=await apiRequest<Receipt>(path,{method:'POST',signal,onUnauthorized,cache:'no-store'});
      if(signal.aborted) return;
      setRequestId(res.requestId);
      setSaving(false);
      if([401,403].includes(res.httpStatus)) return runs.revoke(res.requestId);
      if(!res.ok || !res.data?.ticket_id || !Object.hasOwn(labels,res.data.status)) {
        if(res.httpStatus===422) return setError('本轮未通过收录检查，请确认口径与脱敏要求。');
        if(res.httpStatus===409) return setError('工单状态已变化，请重新打开会话。');
        return setError('未能确认工单收录，请稍后重试。');
      }
      setReceipt(res.data);
    }}>{voteIcon}{saving?'正在收录…':'点赞收录工单'}</button>
    {error && <p role="alert" className="w-full text-xs text-[var(--danger)]">{error}{requestId && ' request_id: '+requestId}</p>}
  </>;
}
