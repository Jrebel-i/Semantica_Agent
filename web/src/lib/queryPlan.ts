import type {components} from '../api/schema.generated';

export type Validation=components['schemas']['ValidationResult'];
export type Execution=components['schemas']['QueryExecution'];
export type PlanSummary={
  version:string; sha256:string; dialect:'Doris'|'Presto'; release_id:string;
  mapping_commit:string|null; batch:string|null; expires_at:number;
  selected_refs:string[]; refs:string[]; preview_limit:20; filters:string[];
  time_filters:string[]; row_limit:number|null; tables:string[]; partitions:string[]; result_target:string;
};
export type Plan={sql:string; summary:PlanSummary};

export function isPlanSummary(value:unknown):value is PlanSummary {
  if(!value || typeof value!=='object') return false;
  const v=value as Record<string,unknown>;
  return (v.dialect==='Presto' || v.dialect==='Doris') && v.preview_limit===20 &&
    typeof v.sha256==='string' && /^[a-f0-9]{64}$/.test(v.sha256) &&
    ['version','release_id','result_target'].every(k=>typeof v[k]==='string' && v[k].trim()) &&
    [v.mapping_commit,v.batch].every(s=>s===null || typeof s==='string') &&
    typeof v.expires_at==='number' && Number.isSafeInteger(v.expires_at) && v.expires_at>0 &&
    (v.row_limit===null || (typeof v.row_limit==='number' && Number.isSafeInteger(v.row_limit) && v.row_limit>=0)) &&
    ['selected_refs','refs','filters','time_filters','tables','partitions'].every(k=>
      Array.isArray(v[k]) && v[k].every((s:unknown)=>typeof s==='string'));
}

export function checkedPlan(value:Validation|null):Plan|null {
  if(!value?.valid || !value.normalized_sql?.trim() || !isPlanSummary(value.plan_summary) ||
    value.dialect!==value.plan_summary.dialect ||
    !['syntax','catalog_schema','partition_filter'].every(key=>value.checks?.[key]?.passed===true)) return null;
  return {sql:value.normalized_sql,summary:value.plan_summary};
}

export function inFlight(row:Execution){
  return row.status==='queued' || row.status==='submitting' || row.status==='polling';
}
