import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';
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
  if(ticket) return <StatusBadge role="status" tone={ticket.status==='removed'?'neutral':'green'} className="whitespace-normal">已点赞 · {ticket.ticket_id} · {labels[ticket.status]}</StatusBadge>;
  if(turn.is_evaluation || (turn.awaitingClarification && !turn.resolved_clarification?.trim()) || turn.gapId || !current || current.lifecycle!=='active') return null;
  return <>
    <Button variant="ghost" size="sm" leadingIcon={voteIcon} loading={saving} disabled={pending} onClick={async()=>{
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
    }}>{saving?'正在收录…':'点赞收录工单'}</Button>
    {error && <Notice tone="danger" className="w-full">{error}{requestId && ' request_id: '+requestId}</Notice>}
  </>;
}
