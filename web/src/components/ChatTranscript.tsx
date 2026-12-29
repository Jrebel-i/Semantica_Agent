import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';
import { BookOpen, Layers3 } from 'lucide-react';
import {EvidenceLocation} from './EvidenceLocation';
import {QueryCard} from './QueryCard';
import {ClarificationCard} from './ClarificationCard';
import {TicketVote} from './TicketVote';
import {ChatCorrection, useChatCorrection} from './ChatCorrection';
import {ChatCorrectionReceipts, type useCorrectionReceipts} from './ChatCorrectionReceipts';
import type {PersonalCorrection} from '../lib/evolutionChatApi';
import { isPhysicalCheckTurn } from './ChatSessions';
import {ShareMessage} from './ChatShares';
import { memo, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { TextFeed } from './useChatRuns';
import { buildWorkbenchPath } from '../lib/routes';
import { isPaused, type Turn } from '../lib/chatRun';
import { ChatMarkdownView } from './ChatMarkdownView';
import { AccessibleModal } from './AccessibleModal';

const failures = new Map([
  ['RETRIEVAL_FAILED','知识检索失败，请稍后重试。'],
  ['CLARIFICATION_REQUIRED','存在多种口径，请在问题中明确具体口径。'],
  ['EVIDENCE_INSUFFICIENT','本轮证据不足，无法回答。'],
  ['ACCESS_REVOKED','本轮已中断，请重新提问。'],
  ['RUN_INTERRUPTED','本轮已中断，请重新提问。'],
]);

function lineageSummary(edge:Record<string,string|null>) {
  const source=edge.source_table_fqn ?? edge.source_table ?? edge.source_fqn ?? edge.upstream_table ?? edge.upstream_fqn;
  const target=edge.target_table_fqn ?? edge.target_table ?? edge.target_fqn ?? edge.downstream_table ?? edge.downstream_fqn;
  const from=[source,edge.source_column].filter(Boolean).join('.');
  const to=[target,edge.target_column].filter(Boolean).join('.');
  if(from && to) return `${from} → ${to}`;
  if(from) return `上游 ${from}`;
  if(to) return `下游 ${to}`;
  return edge.table_fqn;
}

function AnswerSource({turn,projectId,warehouse}:{turn:Turn;projectId?:string;warehouse:boolean}) {
  const {answer_mode:mode,metadata_context:context,execution_notice:notice,mapping_unavailable:isolated}=turn;
  return <>
    {mode && <div className="flex flex-wrap items-center gap-2 text-sm">
      {mode==='semantic_query' && <StatusBadge tone="green">已审语义口径</StatusBadge>}
      {mode==='metadata_discovery' && <><StatusBadge tone="amber">数仓物理元数据</StatusBadge><span>仅供发现与解释，不生成 SQL</span></>}
      {mode==='physical_check' && <StatusBadge tone="info">物理核查</StatusBadge>}
      {mode==='explanation_only' && <StatusBadge tone={isolated?'amber':'neutral'}>{isolated?'口径解释（物理映射已隔离）':'已审业务口径'}</StatusBadge>}
    </div>}
    {notice && <Notice tone="warning"><span>{notice}</span>{projectId && warehouse && isolated && <a className="ml-2 underline" href={buildWorkbenchPath({projectId,view:'distillation',subView:'alignment'})}>B-C 对齐工作台</a>}</Notice>}
    {context?.tables?.map((table,i)=><section key={`${table.table_fqn}-${i}`} aria-label={table.table_fqn}
      className="space-y-2 rounded-xl border border-[var(--line)] p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <code className="font-semibold">{table.table_fqn}</code>
        {table.declared_coverage!=null && <StatusBadge tone={table.declared_coverage?'green':'neutral'}>
          {table.declared_coverage?'已有 C 区声明':'未沉淀 C 区口径'}
        </StatusBadge>}
      </div>
      {table.comment && <p>{table.comment}</p>}
      {!!table.partition_columns?.length && <p>分区字段 · {table.partition_columns.join('、')}</p>}
      {!!table.columns?.length && <ul className="max-h-48 overflow-y-auto">
        {table.columns.map((column,j)=><li key={j} className="flex flex-wrap gap-x-3 py-0.5">
          <code>{column.name}</code><code className="text-[var(--muted)]">{column.data_type}</code><span>{column.comment}</span>
        </li>)}
      </ul>}
      {!!table.lineage?.length && <p>血缘 · {table.lineage.slice(0,3).map(lineageSummary).join('、')}
        {table.lineage.length>3 && ` 等 ${table.lineage.length} 条`}</p>}
      {table.truncated && <p className="text-[var(--muted)]">仅展示部分元数据</p>}
    </section>)}
  </>;
}

type QueryAccess={projectId?:string; live?:TextFeed; showEvidence:(id:string,trigger:HTMLButtonElement)=>void; warehouse:boolean; readOnly:boolean; bound:boolean; archived:boolean};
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
  return <ChatMarkdownView content={answer} />;
}

const ChatTurn=memo(function ChatTurn({turn,projectId,live,warehouse,readOnly,bound,archived,showEvidence,round,rows,refresh}:
  {turn:Turn;round:number;rows?:PersonalCorrection[];refresh:()=>void} & QueryAccess) {
  return <article className="mx-auto max-w-3xl space-y-4 border-[var(--line)] [&+article]:border-t [&+article]:pt-6 [overflow-wrap:anywhere]">
    <p className="ml-auto w-fit max-w-[90%] whitespace-pre-wrap rounded-2xl rounded-br-sm bg-[var(--tint)] px-4 py-3 text-base leading-7">{turn.content}</p>
    {(turn.clarification || isPaused(turn)) && <ClarificationCard turn={turn}/>}
    {!!turn.mounted?.length && <p className="text-[var(--muted)]">本轮已挂载 · {turn.mounted.join('、')}</p>}
    <div className="flex items-center gap-2 text-base">
      <span className="grid size-7 shrink-0 place-items-center rounded-lg bg-[var(--primary)] text-[var(--on-primary)]" aria-hidden="true">
        <Layers3 size={14} strokeWidth={2.4} />
      </span>
      <strong>Semantica</strong>
    </div>
    <AnswerSource turn={turn} projectId={projectId} warehouse={warehouse}/>
    <details className="text-sm text-[var(--muted)]">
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
    {live ? <StreamingText feed={live} /> : <ChatMarkdownView content={turn.answer} />}
    {turn.gapId && <Notice>已登记知识缺口 {turn.gapId}</Notice>}
    {turn.gapReason && <Notice tone="danger">{turn.gapReason}</Notice>}
    {warehouse && turn.status==='completed' && turn.sql && !turn.is_evaluation && !turn.gapId && !turn.awaitingClarification &&
      <QueryCard archived={archived} messageId={turn.message_id} source={turn.sql} release={turn.release} bound={bound} readOnly={readOnly}/>}
    {turn.status==='running' && <StatusBadge role="status" tone="info" dot>正在生成…</StatusBadge>}
    {turn.status==='failed' && <Notice tone="danger">{failures.get(turn.code ?? '') ?? '本轮生成失败，请稍后重试。'}</Notice>}
    {turn.status==='cancelled' && <StatusBadge role="status" tone="neutral">已停止生成</StatusBadge>}
    {(!!turn.citations.length || turn.status==='completed') && (
      <Toolbar>
        <Button variant="ghost" size="sm" title="查看依据" leadingIcon={<BookOpen size={16} aria-hidden/>}
          onClick={e=>showEvidence(turn.run_id,e.currentTarget)}>
          查看引用（{turn.citations.length}）
        </Button>
        {turn.status==='completed' && !archived && <TicketVote turn={turn}/>}
        {turn.status==='completed' && !readOnly && <ChatCorrection turn={turn} refresh={refresh}/>}
        {!readOnly && turn.status==='completed' && !turn.is_evaluation && turn.release && turn.answer_mode!=='physical_check' && !isPhysicalCheckTurn(turn) && <ShareMessage messageId={turn.message_id}/>}
      </Toolbar>
    )}
    {rows && turn.status==='completed' && <ChatCorrectionReceipts rows={rows} turn={turn} round={round} readOnly={readOnly || (turn.answer_mode==='physical_check' && !isPhysicalCheckTurn(turn))}/>}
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
      <p className="mt-2"><StatusBadge tone={turn.release?'green':'neutral'} className="whitespace-normal">发布版本 {turn.release ?? '不可用'}</StatusBadge></p>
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
      <Button variant="ghost" size="sm" onClick={close}>关闭依据</Button>
    </div>
    <div className="p-5">{content}</div>
  </aside>;
  return <>{drawer}{correction.dialog}</>;
}
