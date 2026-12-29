import { Button } from './ui/Button';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import { readCorrections, type PersonalCorrection } from '../lib/evolutionChatApi';
import type { Turn } from '../lib/chatRun';
import { isPhysicalCheckTurn, useChatSessions } from './ChatSessions';

const MAX_BATCH_IDS = 80;
const MAX_BATCH_QUERY_CHARS = 3800;

function chunkMessageIds(ids: string[]): string[][] {
  const batches: string[][] = [];
  let current: string[] = [];
  let queryLen = 0;
  for (const id of ids) {
    const added = 13 + encodeURIComponent(id).length; // "&message_ids=" + encoded id
    if (current.length > 0 && (current.length >= MAX_BATCH_IDS || queryLen + added > MAX_BATCH_QUERY_CHARS)) {
      batches.push(current);
      current = [];
      queryLen = 0;
    }
    current.push(id);
    queryLen += added;
  }
  if (current.length > 0) batches.push(current);
  return batches;
}

const status = {
  adopted_effective:'已采纳并生效', topic_updated:'关联专题已更新', not_adopted:'本次未采纳',
  rolled_back:'已回滚', superseded:'已被更新版本替代', in_review:'审校处理中', submitted:'已登记待整理',
} satisfies Record<PersonalCorrection['status'],string>;
const adoption = {
  rejected:'建议被驳回', unrelated:'建议与本次变更无关', partially_accepted:'部分采纳', accepted:'已采纳', undecided:'尚未判定',
};
function awaitingRelease(row:PersonalCorrection) {
  return row.status==='in_review' && (row.adoption==='accepted' || row.adoption==='partially_accepted');
}

type Receipts = Map<string,PersonalCorrection[]>;

export function useCorrectionReceipts() {
  const { current, runs, onUnauthorized } = useChatSessions();
  const sessionId = current?.session_id;
  const projectId = current?.project_id;
  // Streaming and composer edits recreate the turns array. Only completed message IDs affect this query.
  const messages = runs.turns.filter(t=>t.status==='completed' && !t.is_evaluation).map(t=>t.message_id).join(',');
  const [byMessage,setByMessage] = useState<Receipts>(new Map());
  const [error,setError] = useState('');
  const [revision,setRevision] = useState(0);
  const refresh = useCallback(()=>setRevision(n=>n+1),[]);
  const guard = useRef(new RequestGenerationGuard());
  const revoke = useRef(runs.revoke);
  revoke.current = runs.revoke;
  useLayoutEffect(()=>{
    setByMessage(new Map());
    setError('');
  },[sessionId,projectId]);
  useLayoutEffect(()=>{
    if (!sessionId || !projectId || !messages || runs.blocked) return;
    const requests = guard.current;
    const {generation,signal} = requests.next();
    const ids = messages.split(',');
    async function load(sid:string,pid:string) {
      const grouped:Receipts = new Map();
      // Keep each GET request safely below common 8 KiB proxy request-line limits.
      for (const batch of chunkMessageIds(ids)) {
        const result = await readCorrections(sid,pid,batch,{signal,onUnauthorized});
        if (!requests.isCurrent(generation) || result.aborted) return;
        if ([401,403].includes(result.httpStatus)) {
          setByMessage(new Map());
          return revoke.current(result.requestId);
        }
        const rows = result.data?.items;
        if (!result.ok || !Array.isArray(rows) || rows.some(row=>!row?.receipt_id || !batch.includes(row.message_id))) {
          setError('纠错回执加载失败'+(result.requestId ? `（请求号 ${result.requestId}）` : ''));
          return;
        }
        for (const row of rows) {
          const list = grouped.get(row.message_id) ?? [];
          list.push(row);
          grouped.set(row.message_id,list);
        }
      }
      setError('');
      setByMessage(grouped);
    }
    void load(sessionId,projectId);
    return ()=>requests.abort();
  },[messages,sessionId,projectId,revision,onUnauthorized,runs.blocked]);
  return {byMessage,refresh,error};
}

export function ChatCorrectionReceipts({rows,turn,round,readOnly}:{rows:PersonalCorrection[];turn:Turn;round:number;readOnly:boolean}) {
  const chat = useChatSessions();
  const busy = chat.pending || chat.rowPending || chat.runs.busy || chat.attachments.busy || !!chat.writeCheck;
  const physicalCheck = isPhysicalCheckTurn(turn);
  const canAsk = !readOnly && !physicalCheck && rows.some(r=>r.status==='adopted_effective' || r.status==='topic_updated');
  return <Panel variant="subtle" aria-label="我的纠错回执" className="space-y-3 text-sm leading-6">
    {rows.map(row=><div key={row.receipt_id} className="space-y-1">
      <StatusBadge tone={row.status==='adopted_effective' || row.status==='topic_updated' ? 'green' :
        row.status==='rolled_back' || row.status==='not_adopted' ? 'amber' : 'neutral'} dot>
        {awaitingRelease(row) ? adoption[row.adoption]+' · 待发布' : status[row.status]}
      </StatusBadge>
      {row.adoption!=='undecided' && !(row.status==='adopted_effective' && row.adoption==='accepted')
        && !awaitingRelease(row) && <> · {adoption[row.adoption]}</>}
      {row.adopted_release_id && <> · 发布版本 {row.adopted_release_id}</>}
      <p className="text-xs text-[var(--muted)]">{row.target_entity_ref ?? '整条回答'} · 回执 {row.receipt_id}</p>
    </div>)}
    {physicalCheck && !readOnly && rows.some(r=>r.status==='adopted_effective' || r.status==='topic_updated') && (
      <p className="text-xs text-[var(--muted)]">独立物理核查轮次不支持直接复制重问，请按最新需要重新明确核查范围。</p>
    )}
    {canAsk && <div className="flex flex-wrap gap-2">
      <Button size="sm" variant="primary" disabled={busy || chat.attachments.unknown}
        onClick={()=>chat.askAgain(turn,round,false)}>用最新知识重新提问</Button>
      <Button size="sm" disabled={busy}
        onClick={()=>chat.askAgain(turn,round,true)}>在新会话提问</Button>
      {chat.attachments.unknown && <p className="w-full">请先重新加载附件，核对草稿后再在本会话提问。</p>}
    </div>}
  </Panel>;
}
