import type {components} from '../api/schema.generated';

export type Validation=components['schemas']['ValidationResult'];
export type Execution=components['schemas']['QueryExecution'];
export type PlanSummary=components['schemas']['PlanSummary'];
export type Plan={sql:string; summary:PlanSummary};

export function isPlanSummary(value:unknown):value is PlanSummary {
  if(!value || typeof value!=='object') return false;
  const v=value as Record<string,unknown>;
  if(!Array.isArray(v.target_refs) || !Array.isArray(v.target_names) || !Array.isArray(v.selected_refs) ||
    v.target_names.length!==v.target_refs.length || !v.target_names.every(x=>typeof x==='string' && x.trim()) ||
    typeof v.dependency_digest!=='string' || !/^[a-f0-9]{64}$/.test(v.dependency_digest)) return false;
  const selected=v.selected_refs;
  if(v.request_type==='physical_check'){
    if(v.target_refs.length || selected.length) return false;
  }else if(v.request_type!=='business_metric' || !v.target_refs.length ||
    !v.target_refs.every(r=>typeof r==='string' && r.startsWith('metric:') && selected.includes(r))) return false;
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
