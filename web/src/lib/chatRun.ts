import {isPlanSummary,type PlanSummary} from './queryPlan';
import type { components } from '../api/schema.generated';

type RunEvent = components['schemas']['RunEvent'] & {rawEvent?:string};
type MetadataTable = {
  table_fqn:string;
  comment?:string;
  partition_columns?:string[];
  columns?:Array<{name:string;data_type:string;comment?:string}>;
  lineage?:Array<Record<string,string|null>> | null;
  declared_coverage?:boolean|null;
  truncated?:boolean;
};
type AnswerSource = {
  answer_mode?:'semantic_query'|'metadata_discovery'|'physical_check'|'explanation_only'|null;
  metadata_context?:{batch_id?:string|null;tables?:MetadataTable[]}|null;
  execution_notice?:string|null;
  mapping_unavailable?:boolean|null;
  execution_restricted?:boolean|null;
};
export type StoredRun = components['schemas']['RunItem'] & AnswerSource;

function record(value:unknown):value is Record<string,unknown> {
  return !!value && typeof value==='object' && !Array.isArray(value);
}
function text(value:unknown):value is string {
  return typeof value==='string' && !!value.trim();
}

// Keep only display fields. Lineage records may also contain ETL or SQL text.
const lineageKeys=['source_table_fqn','target_table_fqn','source_table','target_table','source_fqn','target_fqn','upstream_table','downstream_table','upstream_fqn','downstream_fqn','table_fqn','source_column','target_column'];
function metadataTable(value:unknown):MetadataTable[] {
  if(!record(value) || !text(value.table_fqn)) return [];
  const table:MetadataTable={table_fqn:value.table_fqn};
  if(text(value.comment)) table.comment=value.comment;
  if(typeof value.truncated==='boolean') table.truncated=value.truncated;
  if(typeof value.declared_coverage==='boolean' || value.declared_coverage===null) table.declared_coverage=value.declared_coverage;
  if(Array.isArray(value.partition_columns)) table.partition_columns=value.partition_columns.filter(text);
  if(Array.isArray(value.columns)) table.columns=value.columns.flatMap((column:unknown)=>{
    if(!record(column) || !text(column.name) || !text(column.data_type)) return [];
    return [{name:column.name,data_type:column.data_type,...(text(column.comment) && {comment:column.comment})}];
  });
  if(value.lineage===null) table.lineage=null;
  if(Array.isArray(value.lineage)) table.lineage=value.lineage.flatMap((edge:unknown)=>{
    if(!record(edge)) return [];
    const summary:Record<string,string|null>={};
    for(const key of lineageKeys) {
      const name=edge[key];
      if(name===null || (text(name) && /^[\p{L}\p{N}_.$`-]+$/u.test(name))) summary[key]=name;
    }
    return Object.values(summary).some(text)?[summary]:[];
  });
  return [table];
}

function applySource(turn:Turn, data:Record<string,unknown>) {
  const {answer_mode,execution_notice,mapping_unavailable,execution_restricted,metadata_context}=data;
  if(answer_mode==='semantic_query' || answer_mode==='metadata_discovery' || answer_mode==='physical_check' || answer_mode==='explanation_only') {
    turn.answer_mode=answer_mode;
  }
  if(text(execution_notice) || execution_notice===null) turn.execution_notice=execution_notice;
  if(typeof mapping_unavailable==='boolean') turn.mapping_unavailable=mapping_unavailable;
  if(typeof execution_restricted==='boolean') turn.execution_restricted=execution_restricted;
  const context=record(metadata_context)?metadata_context:{};
  const tables=context.tables ?? data.b_zone_tables;
  if(Array.isArray(tables) || text(context.batch_id) || context.batch_id===null) {
    const batchChanged=context.batch_id!==undefined && context.batch_id!==turn.metadata_context?.batch_id;
    turn.metadata_context=batchChanged?{}:{...turn.metadata_context};
    if(text(context.batch_id) || context.batch_id===null) turn.metadata_context.batch_id=context.batch_id;
    if(Array.isArray(tables)) turn.metadata_context.tables=tables.flatMap(metadataTable);
  }
}

function restrictSql(turn:Turn) {
  if(turn.mapping_unavailable || turn.execution_restricted || turn.answer_mode==='metadata_discovery' || turn.answer_mode==='explanation_only') turn.sql=undefined;
}
type Citation = {id:string; zone:string; ref:string; display_name?:string; release_id:string; excerpt:string; anchor?:string|null; source_path?:string|null; start_line?:number|null; end_line?:number|null; doc_id?:unknown; version_id?:unknown; detail?:unknown};
type Tool = {name:string; summary?:string; elapsed?:number};
export type Clarification = Omit<components['schemas']['CliCard'],'selected_option_key'> & {
  selected_option_key?:string|null;
};
export type Turn = Omit<StoredRun, 'events'> & {
  seq:number;
  answer:string;
  release?:string;
  backend?:string;
  mounted?:string[];
  tools:Map<string, Tool>;
  hiddenCitations?:boolean;
  citations:Citation[];
  code?:string;
  gapId?:string;
  gapReason?:string;
  clarification?:Clarification;
  plan?:{summary:string;canGenerateSql:boolean};
  awaitingClarification?:boolean;
  sql?:{text:string; dialect:string; original?:PlanSummary};
};

export function isCitation(value:unknown, release?:string): value is Citation {
  if (!value || typeof value !== 'object' || !release) return false;
  const row = value as Record<string, unknown>;
  if (row.display_name!==undefined && (typeof row.display_name!=='string' || !row.display_name.trim())) return false;
  if (['anchor','source_path'].some(key=>row[key]!=null && typeof row[key]!=='string')) return false;
  if (['start_line','end_line'].some(key=>row[key]!=null && !Number.isSafeInteger(row[key]))) return false;
  return row.release_id === release && typeof row.zone==='string' && ['A','B','C'].includes(row.zone) &&
    ['id','zone','ref','excerpt'].every(key=>typeof row[key]==='string' && row[key].trim());
}

export function isClarification(value:unknown):value is Clarification {
  if(!value || typeof value!=='object') return false;
  const row=value as Record<string,unknown>;
  const options=row.options;
  return typeof row.clarification_id==='string' && !!row.clarification_id.trim() &&
    typeof row.question==='string' && !!row.question.trim() &&
    typeof row.revision==='number' && Number.isSafeInteger(row.revision) && row.revision>=0 &&
    Array.isArray(options) && options.length>=2 && options.length<=5 &&
    options.every(option=>['key','title','description','evidence_ref'].every(key=>
      typeof option?.[key]==='string' && option[key].trim()) &&
      (option.badge==null || typeof option.badge==='string')) &&
    new Set(options.map(option=>option.key)).size===options.length &&
    (row.selected_option_key==null || options.some(option=>option.key===row.selected_option_key));
}

export function choiceEvidence(turn:Turn, ref?:string){
  return turn.citations.find(c=>c.ref===ref && (c.zone==='A' || c.zone==='C'));
}

export function isPaused(turn:Turn){
  return turn.status==='clarifying' || turn.status==='planned';
}

export function startTurn(content:string):Turn {
  return {content, is_evaluation:false, run_id:'', message_id:'', seq:0, status:'running', answer:'', tools:new Map(), citations:[]};
}

export function append(turn:Turn, sessionId:string, {event,data,rawEvent}:RunEvent):Turn {
  if (turn.status !== 'running' && !isPaused(turn)) return turn;
  const {seq, run_id, message_id, session_id, call_id} = data;
  if (session_id !== sessionId || typeof run_id !== 'string' || !run_id ||
      typeof message_id !== 'string' || !message_id ||
      (turn.run_id && (turn.run_id !== run_id || turn.message_id !== message_id)) ||
      typeof seq !== 'number' || !Number.isSafeInteger(seq)) throw new Error('Invalid chat event');
  if (seq <= turn.seq) return turn;
  if (seq !== turn.seq+1) throw new Error('Missing chat event');
  const next = {...turn, seq, run_id, message_id};
  if (event==='evidence.ready' || (event==='unknown' && rawEvent==='evidence.ready') || event==='tool.result' || event==='run.completed') {
    applySource(next,data);
  }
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
        const visible = data.citations.filter(c=>isCitation(c,turn.release));
        next.hiddenCitations ||= visible.length!==data.citations.length || data.citations_hidden===true;
        const key = (c:Citation) => JSON.stringify([c.zone, c.ref, c.anchor || '']);
        const seen = new Set(turn.citations.map(key));
        next.citations = [...turn.citations];
        for (const citation of visible) {
          const id = key(citation);
          if (seen.has(id)) continue;
          seen.add(id);
          next.citations.push(citation);
        }
      }
    }
    next.tools = new Map(turn.tools).set(call_id,tool);
  } else if (event==='hitl.clarification') {
    next.status='clarifying';
    next.clarification=isClarification(data)?data:undefined;
    next.awaitingClarification=true;
    next.plan=undefined;
    next.sql=undefined;
  } else if(event==='plan.proposed'){
    const choice=turn.clarification;
    if(!isPaused(turn) || !choice || choice.clarification_id!==data.clarification_id ||
       typeof data.revision!=='number' || !Number.isSafeInteger(data.revision) || data.revision<=choice.revision ||
       typeof data.summary!=='string' || typeof data.can_generate_sql!=='boolean' ||
       typeof data.selected_option_key!=='string' || !choice.options.some(option=>option.key===data.selected_option_key)){
      throw new Error('Invalid clarification plan');
    }
    next.status='planned';
    next.clarification={...choice,revision:data.revision,selected_option_key:data.selected_option_key};
    next.plan={summary:data.summary,canGenerateSql:data.can_generate_sql};
    next.sql=undefined;
  } else if(event==='clarification.resumed'){
    const choice=turn.clarification;
    if(turn.status!=='planned' || !choice || choice.clarification_id!==data.clarification_id ||
       choice.revision!==data.revision) throw new Error('Unconfirmed clarification revision');
    next.status='running';
    next.awaitingClarification=false;
    next.resolved_clarification=choice.options.find(option=>option.key===choice.selected_option_key)?.title;
  } else if (event==='gap.reported' && typeof data.gap_id==='string') {
    next.gapId = data.gap_id;
    if(typeof data.reason==='string') next.gapReason=data.reason;
    next.sql = undefined;
  } else if (event==='sql.validated' && !turn.gapId && !turn.awaitingClarification && turn.plan?.canGenerateSql!==false && data.ready_to_execute===true &&
      typeof data.sql==='string' && (data.dialect==='Presto' || data.dialect==='Doris')) {
    const checks = data.checks as Record<string,{passed?:boolean}> | undefined;
    if (['syntax_readonly','catalog_schema','partition_filter'].every(key=>checks?.[key]?.passed===true)) {
      next.sql = {text:data.sql,dialect:data.dialect};
      if(isPlanSummary(data.plan_summary)) next.sql.original=data.plan_summary;
    }
  } else if (event==='run.failed' || event==='run.cancelled' || event==='run.completed') {
    next.status = event==='run.completed'?'completed':event==='run.failed'?'failed':'cancelled';
    if (typeof data.code==='string') next.code = data.code;
  }
  restrictSql(next);
  return next;
}

export function restoreTurn(run:StoredRun, sessionId:string) {
  let turn = {...startTurn(run.content), run_id:run.run_id, message_id:run.message_id};
  for (const frame of run.events) turn = append(turn,sessionId,frame);
  if (turn.status!==run.status) throw new Error('Inconsistent chat history');
  applySource(turn,run);
  restrictSql(turn);
  return {...turn,ticket:run.ticket,is_evaluation:run.is_evaluation,resolved_clarification:run.resolved_clarification};
}
