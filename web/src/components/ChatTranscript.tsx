import { BookOpen, Layers3 } from 'lucide-react';
import {EvidenceLocation} from './EvidenceLocation';
import {QueryCard} from './QueryCard';
import {ClarificationCard} from './ClarificationCard';
import {TicketVote} from './TicketVote';
import {ChatCorrection, useChatCorrection} from './ChatCorrection';
import {ChatCorrectionReceipts, type useCorrectionReceipts} from './ChatCorrectionReceipts';
import type {PersonalCorrection} from '../lib/evolutionChatApi';
import {ShareMessage} from './ChatShares';
import { memo, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { TextFeed } from './useChatRuns';
import { isPaused, type Turn } from '../lib/chatRun';
import { AccessibleModal } from './AccessibleModal';

const failures = new Map([
  ['RETRIEVAL_FAILED','知识检索失败，请稍后重试。'],
  ['CLARIFICATION_REQUIRED','存在多种口径，请在问题中明确具体口径。'],
  ['EVIDENCE_INSUFFICIENT','本轮证据不足，无法回答。'],
  ['ACCESS_REVOKED','本轮已中断，请重新提问。'],
  ['RUN_INTERRUPTED','本轮已中断，请重新提问。'],
]);

type QueryAccess={live?:TextFeed; showEvidence:(id:string,trigger:HTMLButtonElement)=>void; warehouse:boolean; readOnly:boolean; bound:boolean; archived:boolean};
export function ChatTranscript({turns,live,receipts,...access}: {turns: Turn[];receipts:ReturnType<typeof useCorrectionReceipts>} & QueryAccess) {
  return turns.map((turn,index)=><ChatTurn key={turn.run_id} turn={turn} round={index+1}
    rows={receipts.byMessage.get(turn.message_id)} refresh={receipts.refresh}
    live={live?.latest.run_id===turn.run_id?live:undefined} {...access} />);
}

function StreamingText({feed}:{feed:TextFeed}) {
  const [answer,render]=useState(feed.latest.answer);
  useLayoutEffect(()=>{
    feed.render=render;
    render(feed.latest.answer);
    return ()=>{delete feed.render};
  },[feed]);
  return answer;
}

const ChatTurn=memo(function ChatTurn({turn,live,warehouse,readOnly,bound,archived,showEvidence,round,rows,refresh}:
  {turn:Turn;round:number;rows?:PersonalCorrection[];refresh:()=>void} & QueryAccess) {
  return <article className="space-y-3 border-t border-[var(--line)] pt-4 [overflow-wrap:anywhere]">
    <p className="ml-auto w-fit max-w-[90%] whitespace-pre-wrap rounded-[16px_16px_3px_16px] bg-[var(--tint)] px-4 py-2.5 text-[15px]">{turn.content}</p>
    {(turn.clarification || isPaused(turn)) && <ClarificationCard turn={turn}/>}
    {!!turn.mounted?.length && <p className="text-[var(--muted)]">本轮已挂载 · {turn.mounted.join('、')}</p>}
    <div className="flex items-center gap-2 text-[15px]">
      <span className="grid size-[25px] shrink-0 place-items-center rounded-[7px] bg-[var(--primary)] text-white" aria-hidden="true">
        <Layers3 size={14} strokeWidth={2.4} />
      </span>
      <strong>Semantica</strong>
    </div>
    <details className="text-xs text-[var(--muted)]">
      <summary className="inline-flex w-fit cursor-pointer items-center gap-1 rounded-md py-0.5 transition-colors hover:text-[var(--sub)]">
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
    <p className="whitespace-pre-wrap text-[15px] leading-[1.85]">{live?<StreamingText feed={live}/>:turn.answer}</p>
    {turn.gapId && <p role="status">已登记知识缺口 {turn.gapId}</p>}
    {turn.gapReason && <p role="alert" className="break-words font-medium">{turn.gapReason}</p>}
    {warehouse && turn.status==='completed' && turn.sql && !turn.is_evaluation && !turn.gapId && !turn.awaitingClarification &&
      <QueryCard archived={archived} messageId={turn.message_id} source={turn.sql} release={turn.release} bound={bound} readOnly={readOnly}/>}
    {turn.status==='running' && <p role="status">正在生成…</p>}
    {turn.status==='failed' && <p role="alert">{failures.get(turn.code ?? '') ?? '本轮生成失败，请稍后重试。'}</p>}
    {turn.status==='cancelled' && <p role="status">已停止生成</p>}
    {(!!turn.citations.length || turn.status==='completed') && (
      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 pt-1 text-[13px]">
        <button type="button" title="查看依据"
          className="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-[var(--muted)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--accent)]"
          onClick={e=>showEvidence(turn.run_id,e.currentTarget)}>
          <BookOpen size={14} aria-hidden="true"/>查看引用（{turn.citations.length}）
        </button>
        {turn.status==='completed' && !archived && <TicketVote turn={turn}/>}
        {turn.status==='completed' && !readOnly && <ChatCorrection turn={turn} refresh={refresh}/>}
        {!readOnly && turn.status==='completed' && !turn.is_evaluation && turn.release && turn.sql?.original?.request_type!=='physical_check' && !turn.content.trim().startsWith('独立物理核查') && <ShareMessage messageId={turn.message_id}/>}
      </div>
    )}
    {rows && turn.status==='completed' && <ChatCorrectionReceipts rows={rows} turn={turn} round={round} readOnly={readOnly}/>}
  </article>;
});

export function EvidenceDrawer({turn,close,refresh}:{turn:Turn;close:()=>void;refresh?:()=>void}) {
  const correction = useChatCorrection(turn,refresh);
  const [overlay,setOverlay] = useState(()=>window.innerWidth<=1120);
  useEffect(()=>{
    // Keep the lower modal mounted while the correction owns keyboard focus.
    if (correction.open) return;
    const resize = ()=>setOverlay(window.innerWidth<=1120);
    resize();
    window.addEventListener('resize',resize);
    return ()=>window.removeEventListener('resize',resize);
  },[correction.open]);
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(()=>{
    if (!overlay) heading.current?.focus({preventScroll:true});
  },[overlay,turn.run_id]);
  useEffect(()=>{
    if (overlay) return;
    function dismiss(event:KeyboardEvent) {
      if (event.key!=='Escape' || event.defaultPrevented || document.querySelector('[aria-modal="true"]')) return;
      event.preventDefault();
      close();
    }
    window.addEventListener('keydown',dismiss);
    return ()=>window.removeEventListener('keydown',dismiss);
  },[overlay,close]);
  const content = <div className="text-sm leading-6 [overflow-wrap:anywhere]">
      <p className="font-medium">{turn.content}</p>
      <p className="mt-2"><span className={turn.release ? 'wb-chip' : 'wb-chip wb-chip-gray'}>发布版本 {turn.release ?? '不可用'}</span></p>
      {(!turn.citations.length || turn.hiddenCitations) && <p className="mt-3">部分或全部历史依据不可用，可能已撤回、被隔离或不属于本轮发布。仅显示当前获准的引用。</p>}
      {turn.citations.map(citation=><section key={citation.id} className="mt-4 border-t border-[var(--line)] pt-4">
        {citation.display_name && <h3 className="font-semibold">{citation.display_name}</h3>}
        <p className="text-[var(--accent)]">{citation.zone} 区 · <code>{citation.ref}</code></p>
        {typeof citation.doc_id==='string' && <p>文档 {citation.doc_id}</p>}
        {typeof citation.version_id==='string' && <p>原文版本 {citation.version_id}</p>}
        {citation.zone==='C' ? <EvidenceLocation item={citation}/> :
          citation.anchor && <p className="text-[var(--muted)]">{citation.anchor}</p>}
        <blockquote className="my-3 whitespace-pre-wrap border-l-[3px] border-[var(--accent)] pl-3 leading-[1.9] text-[var(--sub)]">{citation.excerpt}</blockquote>
        {citation.zone==='C' && correction.trigger(citation.ref)}
        {typeof citation.detail==='string' && citation.detail.trim() && <details className="mt-2">
          <summary tabIndex={0} className="cursor-pointer text-[var(--accent)]">
            {citation.zone==='A'?'查看原文详情':citation.source_path?.endsWith('.md')?'查看专题详情':'查看实体详情'}
          </summary>
          <pre className="mt-2 whitespace-pre-wrap">{citation.detail}</pre>
        </details>}
      </section>)}
    </div>;
  const drawer = overlay ? <AccessibleModal open title="本轮引用" onClose={close} maxWidthClass="ask-evidence-overlay">{content}</AccessibleModal>
    : <aside aria-label="本轮引用" className="ask-evidence">
    <div className="sticky top-0 flex h-[63px] items-center justify-between border-b border-[var(--line)] bg-[var(--paper)] px-5">
      <h2 ref={heading} tabIndex={-1} className="font-semibold focus:outline-none [&:focus-visible]:outline-none">本轮引用</h2>
      <button type="button" className="rounded-lg px-2 py-1 text-xs font-medium text-[var(--muted)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--accent)]" onClick={close}>关闭依据</button>
    </div>
    <div className="p-5">{content}</div>
  </aside>;
  return <>{drawer}{correction.dialog}</>;
}
