import {EvidenceLocation} from './EvidenceLocation';
import {QueryCard} from './QueryCard';
import {ClarificationCard} from './ClarificationCard';
import {TicketVote} from './TicketVote';
import {ChatCorrection} from './ChatCorrection';
import {ShareMessage} from './ChatShares';
import { useState } from 'react';
import type { Turn } from '../lib/chatRun';
import { AccessibleModal } from './AccessibleModal';

const failures = new Map([
  ['RETRIEVAL_FAILED','知识检索失败，请稍后重试。'],
  ['CLARIFICATION_REQUIRED','存在多种口径，请在问题中明确具体口径。'],
  ['EVIDENCE_INSUFFICIENT','本轮证据不足，无法回答。'],
  ['ACCESS_REVOKED','本轮已中断，请重新提问。'],
  ['RUN_INTERRUPTED','本轮已中断，请重新提问。'],
]);

type QueryAccess={warehouse:boolean; readOnly:boolean; bound:boolean; archived:boolean};
export function ChatTranscript({turns,...access}: {turns: Turn[]} & QueryAccess) {
  return turns.map(turn=><ChatTurn key={turn.run_id} turn={turn} {...access} />);
}

function ChatTurn({turn,warehouse,readOnly,bound,archived}: {turn:Turn} & QueryAccess) {
  const [open,setOpen] = useState(false);
  return <article className="space-y-3 border-t border-[var(--line)] pt-4 [overflow-wrap:anywhere]">
    <p className="ml-auto w-fit max-w-[90%] whitespace-pre-wrap rounded-2xl bg-[var(--tint)] px-4 py-2 text-[15px]">{turn.content}</p>
    <ClarificationCard turn={turn}/>
    {!!turn.mounted?.length && <p className="text-[var(--muted)]">本轮已挂载 · {turn.mounted.join('、')}</p>}
    <details className="text-[var(--muted)]">
      <summary className="w-fit cursor-pointer rounded-full border border-[var(--line)] px-3 py-1">
        运行过程 · {turn.tools.size} 次工具调用
      </summary>
      <div className="mt-2 space-y-2 border-l-2 border-[var(--line)] pl-3">
        {turn.release && <p>发布版本 {turn.release} · {turn.backend}</p>}
        {Array.from(turn.tools,([id,tool])=><div key={id}>
          <code>{tool.name}</code> {tool.elapsed!==undefined && <span>{tool.elapsed} ms</span>}
          <p>{tool.summary}</p>
        </div>)}
      </div>
    </details>
    <p className="whitespace-pre-wrap text-[15px] leading-7">{turn.answer}</p>
    {turn.gapId && <p role="status">已登记知识缺口 {turn.gapId}</p>}
    {turn.gapReason && <p role="alert" className="break-words font-medium">{turn.gapReason}</p>}
    {warehouse && turn.status==='completed' && turn.sql && !turn.is_evaluation && !turn.gapId && !turn.awaitingClarification &&
      <QueryCard archived={archived} messageId={turn.message_id} source={turn.sql} release={turn.release} bound={bound} readOnly={readOnly}/>}
    {turn.status==='running' && <p role="status">正在生成…</p>}
    {turn.status==='failed' && <p role="alert">{failures.get(turn.code ?? '') ?? '本轮生成失败，请稍后重试。'}</p>}
    {turn.status==='cancelled' && <p role="status">已停止生成</p>}
    {!!turn.citations.length && <button type="button" className="font-medium text-[var(--accent)] underline" onClick={()=>setOpen(true)}>
      查看引用（{turn.citations.length}）
    </button>}
    {turn.status==='completed' && <TicketVote turn={turn}/>}
    {turn.status==='completed' && <ChatCorrection turn={turn}/>}
    {turn.status==='completed' && <ShareMessage messageId={turn.message_id} release={turn.release}/>}
    <AccessibleModal open={open} title="本轮引用" onClose={()=>setOpen(false)} maxWidthClass="ml-auto max-w-lg">
      <p className="font-medium">{turn.content}</p>
      <p className="mt-1 text-[var(--muted)]">发布版本 {turn.release}</p>
      {turn.citations.map((citation,i)=><section key={i} className="mt-4 border-t border-[var(--line)] pt-4">
        <p className="text-[var(--accent)]">{citation.zone} 区 · <code>{citation.ref}</code></p>
        {typeof citation.doc_id==='string' && <p>文档 {citation.doc_id}</p>}
        {typeof citation.version_id==='string' && <p>原文版本 {citation.version_id}</p>}
        {citation.zone==='C' ? <EvidenceLocation item={citation}/> :
          citation.anchor && <p className="text-[var(--muted)]">{citation.anchor}</p>}
        <blockquote className="mt-2 whitespace-pre-wrap">{citation.excerpt}</blockquote>
        {typeof citation.detail==='string' && citation.detail.trim() && <details className="mt-2">
          <summary tabIndex={0} className="cursor-pointer text-[var(--accent)]">
            {citation.zone==='A'?'查看原文详情':citation.source_path?.endsWith('.md')?'查看专题详情':'查看实体详情'}
          </summary>
          <pre className="mt-2 whitespace-pre-wrap">{citation.detail}</pre>
        </details>}
      </section>)}
    </AccessibleModal>
  </article>;
}
