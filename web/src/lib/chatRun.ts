import type { components } from '../api/schema.generated';

type RunEvent = components['schemas']['RunEvent'];
export type StoredRun = components['schemas']['RunItem'];
type Citation = {id:string; zone:string; ref:string; release_id:string; excerpt:string; anchor?:unknown; source?:unknown; doc_id?:unknown; version_id?:unknown; detail?:unknown};
type Tool = {name:string; summary?:string; elapsed?:number};
export type Turn = Omit<StoredRun, 'events'> & {
  seq:number;
  answer:string;
  release?:string;
  backend?:string;
  mounted?:string[];
  tools:Map<string, Tool>;
  citations:Citation[];
  code?:string;
  gapId?:string;
  awaitingClarification?:boolean;
  sql?:{text:string; dialect:string};
};

export function isCitation(value:unknown, release?:string): value is Citation {
  if (!value || typeof value !== 'object' || !release) return false;
  const row = value as Record<string, unknown>;
  return row.release_id === release && typeof row.zone==='string' && ['A','B','C'].includes(row.zone) &&
    ['id','zone','ref','excerpt'].every(key=>typeof row[key]==='string' && row[key].trim());
}

export function startTurn(content:string):Turn {
  return {content, is_evaluation:false, run_id:'', message_id:'', seq:0, status:'running', answer:'', tools:new Map(), citations:[]};
}

export function append(turn:Turn, sessionId:string, {event,data}:RunEvent):Turn {
  if (turn.status !== 'running') return turn;
  const {seq, run_id, message_id, session_id, call_id} = data;
  if (session_id !== sessionId || typeof run_id !== 'string' || !run_id ||
      typeof message_id !== 'string' || !message_id ||
      (turn.run_id && (turn.run_id !== run_id || turn.message_id !== message_id)) ||
      typeof seq !== 'number' || !Number.isSafeInteger(seq)) throw new Error('Invalid chat event');
  if (seq <= turn.seq) return turn;
  if (seq !== turn.seq+1) throw new Error('Missing chat event');
  const next = {...turn, seq, run_id, message_id};
  if (event==='session.ready' && seq===1) {
    if (typeof data.release_id==='string') next.release = data.release_id;
    if (typeof data.backend==='string') next.backend = data.backend;
    next.mounted = [];
    if (Array.isArray(data.attachments)) {
      for (const file of data.attachments) {
        if (typeof file?.filename==='string') next.mounted.push(file.filename);
      }
    }
    if (Array.isArray(data.skills)) {
      for (const skill of data.skills) {
        if (typeof skill?.name==='string' && Number.isInteger(skill.version)) {
          next.mounted.push(skill.name+' v'+skill.version);
        }
      }
    }
  } else if (event==='message.delta' && typeof data.delta==='string') {
    next.answer += data.delta;
  } else if ((event==='tool.call' || event==='tool.result') && typeof call_id==='string') {
    const tool = {...turn.tools.get(call_id), name:typeof data.tool==='string' ? data.tool : call_id};
    if (event==='tool.result') {
      if (typeof data.summary==='string') tool.summary = data.summary;
      if (typeof data.elapsed_ms==='number') tool.elapsed = data.elapsed_ms;
      if (Array.isArray(data.citations)) {
        next.citations = turn.citations.concat(data.citations.filter(c=>isCitation(c,turn.release)));
      }
    }
    next.tools = new Map(turn.tools).set(call_id,tool);
  } else if (event==='hitl.clarification') {
    next.awaitingClarification=true;
  } else if (event==='gap.reported' && typeof data.gap_id==='string') {
    next.gapId = data.gap_id;
    next.sql = undefined;
  } else if (event==='sql.validated' && !turn.gapId && data.ready_to_execute===true &&
      typeof data.sql==='string' && (data.dialect==='Presto' || data.dialect==='Doris')) {
    const checks = data.checks as Record<string,{passed?:boolean}> | undefined;
    if (['syntax_readonly','catalog_schema','partition_filter'].every(key=>checks?.[key]?.passed===true)) {
      next.sql = {text:data.sql,dialect:data.dialect};
    }
  } else if (event==='run.failed' || event==='run.cancelled' || event==='run.completed') {
    next.status = event==='run.completed'?'completed':event==='run.failed'?'failed':'cancelled';
    if (typeof data.code==='string') next.code = data.code;
  }
  return next;
}

export function restoreTurn(run:StoredRun, sessionId:string) {
  let turn = {...startTurn(run.content), run_id:run.run_id, message_id:run.message_id};
  for (const frame of run.events) turn = append(turn,sessionId,frame);
  if (turn.status!==run.status) throw new Error('Inconsistent chat history');
  return {...turn,ticket:run.ticket,is_evaluation:run.is_evaluation,resolved_clarification:run.resolved_clarification};
}
