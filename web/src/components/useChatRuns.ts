import {useEffect, useRef, useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest, requestEventStream, RequestGenerationGuard, type ApiRequestOptions} from '../lib/apiClient';
import {append, choiceEvidence, isPaused, restoreTurn, startTurn, type Turn, type StoredRun} from '../lib/chatRun';
import {readSse} from '../lib/sseParser';
import {operationText} from './operationLabels';

type Question = components['schemas']['SendMessage'];

export type TextFeed = {latest:Turn; render?:(answer:string)=>void};
type Row = Turn | TextFeed;
const snapshot = (row:Row)=>'latest' in row?row.latest:row;

// The stream always validates every frame before publishing. Only a pure text
// change on a running turn can skip re-rendering the rest of the workbench.
function streamUpdates(commit:(row:Row)=>void, feed?:TextFeed) {
  return (turn:Turn, frames?:{event:string}[])=>{
    if (feed?.render && turn.status==='running' && frames?.every(f=>f.event==='message.delta')) {
      feed.latest=turn;
      feed.render(turn.answer);
      return;
    }
    feed=turn.status==='running'?{latest:turn}:undefined;
    commit(feed??turn);
  };
}

const contextErrors = new Map([
  ['CHAT_SKILL_CHANGED','个人技能版本已变更，请重新选择。'],
  ['CHAT_SKILL_NOT_FOUND','个人技能已不可用，请重新选择。'],
  ['CHAT_ATTACHMENT_NOT_FOUND','附件已失效，请重新选择或重新打开会话。'],
  ['CHAT_VISION_REQUIRED','请移除图片或选择支持图片的模型。'],
  ['CHAT_SKILL_LIMIT','技能总大小不能超过 256 KiB，请减少所选技能。'],
  ['CHAT_SKILL_INCOMPLETE','请重新上传完整的 UTF-8 文本技能包。'],
]);

export function useChatRuns(projectId:string|null, onUnauthorized:ApiRequestOptions['onUnauthorized']) {
  const guard = useRef(new RequestGenerationGuard());
  // Keep the same key if the server accepted the POST but its response never arrived.
  const unacknowledged = useRef(new Map<string,{key:string;question:Question}>());
  const [skillRevision,setSkillRevision] = useState(0);
  const [rows,setTurns] = useState<Row[]>([]);
  const turns = rows.map(snapshot);
  const live = rows.find(row=>'latest' in row);
  const [problem,setProblem] = useState('');
  const [blocked,setBlocked] = useState(false);
  const [stopping,setStopping] = useState(false);
  const [busy,setBusy] = useState(false);
  useEffect(()=>{
    const requests = guard.current;
    return ()=>requests.abort();
  },[]);

  function revoke(requestId?: string | null) {
    guard.current.abort();
    unacknowledged.current.clear();
    setTurns([]);
    setBusy(false);
    setStopping(false);
    setBlocked(true);
    const safeId = requestId ? operationText(requestId) : '';
    setProblem(safeId ? `已无权访问此会话。(request_id: ${safeId})` : '已无权访问此会话。');
  }

  function load(id:string, runs:StoredRun[]) {
    guard.current.abort();
    setStopping(false);
    setProblem('');
    setBlocked(false);
    setBusy(false);
    try {
      const restored = runs.map(run=>restoreTurn(run,id));
      const pending = unacknowledged.current.get(id)?.question;
      const acknowledged = pending && runs.some(run=>run.client_request_id===pending.client_request_id);
      if (acknowledged) unacknowledged.current.delete(id);
      const active = restored.find(turn=>turn.status==='running');
      if (active) void follow(id,restored,active);
      else setTurns(restored);
      return acknowledged ? pending : undefined;
    } catch {
      setBlocked(true);
      setTurns([]);
      setProblem('历史记录不完整，请重新打开会话。');
    }
  }

  function sessionPath(id:string, endpoint='') {
    return '/api/v1/chat/sessions/'+encodeURIComponent(id)+endpoint+'?'+new URLSearchParams({project_id:projectId!});
  }

  async function stop(id:string) {
    if (!active || stopping) return;
    const {signal} = guard.current.next();
    setStopping(true);
    const response = await apiRequest<StoredRun>(sessionPath(id,'/stop'),{
      signal,onUnauthorized,method:'POST',body:{run_id:active.run_id},
    });
    if (signal.aborted) return;
    if ([401,403,404].includes(response.httpStatus)) return revoke();
    setStopping(false);
    setBusy(false);
    const run = response.data;
    if (response.ok && run?.run_id===active.run_id && run.message_id===active.message_id) {
      try {
        const final = restoreTurn(run,id);
        if (final.code==='ACCESS_REVOKED') return revoke();
        if (final.status!=='running' && !isPaused(final)) {
          setTurns(turns.map(t=>t===active?final:t));
          setProblem('');
          return;
        }
      } catch {
        // Keep the last confirmed frames until the user reloads.
      }
    }
    setProblem('无法确认停止，请重新打开会话查看状态。');
  }

  async function follow(id:string, history:Turn[], turn:Turn, question?:Question, accepted?:()=>void) {
    const {signal} = guard.current.next();

    setProblem('');
    setBusy(true);
    // Resume at the stored cursor without making the first delta redraw history.
    const initial = history.at(-1)===turn ? {latest:turn} : undefined;
    if (!question) setTurns(initial?[...history.slice(0,-1),initial]:history);
    const display = streamUpdates(next=>{
      accepted?.();
      accepted = undefined;
      setTurns([...history.filter(t=>t.run_id!==turn.run_id),next]);
    },initial);
    for (let attempt=0; attempt<3; attempt++) {
      const cursor = turn.run_id ? sessionPath(id,'/runs/'+encodeURIComponent(turn.run_id)+'/events')+'&after='+turn.seq : null;
      const response = await requestEventStream(cursor ?? sessionPath(id,'/messages'), {
        signal,onUnauthorized,method:cursor?'GET':'POST',body:cursor?undefined:question,
      });
      if (signal.aborted) return;
      if (!cursor && response.httpStatus>=400 && response.httpStatus<500) {
        unacknowledged.current.delete(id);
      }
      const contextError = contextErrors.get(response.code);
      if (!cursor && !response.ok && response.kind!=='unauthorized' && response.kind!=='forbidden' && contextError) {
        setBusy(false);
        if (response.code==='CHAT_SKILL_CHANGED' || response.code==='CHAT_SKILL_NOT_FOUND') {
          setSkillRevision(value=>value+1);
        }
        setProblem(contextError);
        return;
      }
      if ([401,403,404].includes(response.httpStatus)) return revoke();
      if (response.httpStatus===0) continue;
      if (!response.ok || !response.data?.body) {
        if (response.httpStatus===412) setProblem('请检查个人模型密钥与问数配置。');
        else if (response.code==='CHAT_BUSY') setProblem('会话正在生成，请重新打开会话。');
        else if (response.code==='CHAT_SANDBOX_UNAVAILABLE') setProblem('隔离运行环境未就绪，请稍后重试。');
        else setProblem('请求失败，请重新打开会话。');
        setBusy(false);
        return;
      }
      const run_id = response.data.headers.get('X-Chat-Run-Id');
      const message_id = response.data.headers.get('X-Chat-Message-Id');
      if (!turn.run_id && run_id && message_id) {
        turn = {...turn,run_id,message_id};
        display(turn);
      }
      try {
        for await (const frames of readSse(response.data.body,signal)) {
          if (signal.aborted) return;
          for (const frame of frames) {
            turn = append(turn,id,frame);
            if (turn.code==='ACCESS_REVOKED') return revoke();
          }
          display(turn,frames);
          if (turn.status!=='running' && !isPaused(turn)) {
            setBusy(false);
            return;
          }
        }
        if (signal.aborted) return;
        // A replay may include several old pauses before the current plan.
        if (isPaused(turn)) {
          setBusy(false);
          return;
        }
      } catch {
        if (signal.aborted) return;
        // Sequence gaps or malformed frames require a fresh authorized snapshot.
        const result = await apiRequest<components['schemas']['ChatSessionItem']>(sessionPath(id),{
          signal,onUnauthorized,cache:'no-store',
        });
        if (signal.aborted) return;
        if ([401,403,404].includes(result.httpStatus)) return revoke();
        const row = result.data;
        if (!result.ok || row?.project_id!==projectId || row?.session_id!==id) break;
        try {
          const restored = (row.runs ?? []).map(run=>restoreTurn(run,id));
          const match = restored.find(t=>t.run_id===turn.run_id && t.message_id===turn.message_id);
          if (!match || match.seq<turn.seq) break;
          history = restored;
          turn = match;
          display(turn);
          if (turn.status!=='running') {
            setBusy(false);
            return;
          }
        } catch {
          break;
        }
      }
    }
    setProblem(turn.run_id?'连接中断，请重新打开会话。':'连接中断，请重试发送。');
    setBusy(false);
  }

  async function clarify(id:string, selectedKey?:string) {
    const choice=active?.clarification;
    if(!active || !choice || !isPaused(active) || busy || stopping || blocked) return;
    const key=selectedKey ?? choice.selected_option_key;
    const option=choice.options.find(row=>row.key===key);
    if(!option || !choiceEvidence(active,option.evidence_ref) ||
       (!selectedKey && active.status!=='planned')) return;
    const {signal}=guard.current.next();
    setBusy(true);
    setProblem('');
    const endpoint='/clarifications/'+encodeURIComponent(choice.clarification_id)+(selectedKey?'/resolve':'/continue');
    const response=await requestEventStream(sessionPath(id,endpoint),{
      method:'POST',signal,onUnauthorized,body:{expected_revision:choice.revision,...(selectedKey && {selected_option_key:selectedKey})},
    });
    if(signal.aborted) return;
    if([401,403,404].includes(response.httpStatus)) return revoke();
    if(response.ok && response.data?.body){
      // Both endpoints replay from seq 1. Only newly committed events move the paused turn.
      const display=streamUpdates(value=>setTurns(turns.map(turn=>turn===active?value:turn)));
      let next=active;
      try{
        for await(const frames of readSse(response.data.body,signal)){
          if(signal.aborted) return;
          for(const frame of frames){
            next=append(next,id,frame);
            if(next.code==='ACCESS_REVOKED') return revoke();
          }
          if(next.seq===active.seq) continue;
          display(next,frames);
          if(next.status!=='running' && !isPaused(next)){
            setBusy(false);
            return;
          }
        }
        if(!signal.aborted && next.seq>active.seq && isPaused(next)){
          setBusy(false);
          return;
        }
      } catch {
        // A lost or malformed response may already have committed. Reconcile without reposting.
      }
    }
    if(signal.aborted) return;
    const snapshot=await apiRequest<components['schemas']['ChatSessionItem']>(sessionPath(id),{
      signal,onUnauthorized,cache:'no-store',
    });
    if(signal.aborted) return;
    if([401,403,404].includes(snapshot.httpStatus)) return revoke();
    const row=snapshot.data;
    if(snapshot.ok && row?.project_id===projectId && row?.session_id===id &&
       row.runs?.some(run=>run.run_id===active.run_id && run.message_id===active.message_id)){
      load(id,row.runs);
      if(!response.ok) setProblem('口径操作未确认，已重新读取会话，请核对最新方案。');
      return;
    }
    setBusy(false);
    setBlocked(true);
    setProblem('无法确认口径，请重新打开会话。');
  }

  function retry(id:string, accepted:()=>void) {
    const question = unacknowledged.current.get(id)?.question;
    if (!question || busy || active || blocked) return;
    void follow(id,turns,startTurn(question.content),question,()=>{
      unacknowledged.current.delete(id);
      accepted();
    });
  }

  function send(id:string, payload:Omit<Question,'client_request_id'>, accepted:()=>void) {
    if (busy || active || blocked) return;
    const key = JSON.stringify(payload);
    if (unacknowledged.current.get(id)?.key!==key) {
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      const client_request_id = Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('');
      unacknowledged.current.set(id,{key,question:{...payload,client_request_id}});
    }
    retry(id,accepted);
  }

  const forget = (id:string)=>unacknowledged.current.delete(id);
  const pendingQuestion = (id:string)=>unacknowledged.current.get(id)?.question;
  function settle() {
    guard.current.abort();
    setBusy(false);
    setStopping(false);
    setTurns(prev => prev.map(snapshot).map(t => (t.status==='running' || isPaused(t))
      ? {...t, status:'cancelled', awaitingClarification:false} : t));
  }
  const active = turns.find(t=>t.status==='running' || isPaused(t));
  return {pause: () => guard.current.abort(), settle, turns,live,clarify,clarifying:busy && !!active && isPaused(active),skillRevision,load,send,retry,forget,pendingQuestion,stop,revoke,blocked,busy:blocked || busy || !!active,problem,active,stopping};
}
