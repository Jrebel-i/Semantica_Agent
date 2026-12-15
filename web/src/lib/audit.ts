import type {components} from '../api/schema.generated';

export type AuditPage=components['schemas']['AuditPage'];

export function validAuditPage(data:AuditPage|null,page:number):data is AuditPage{
  return !!data && data.page===page && data.page_size===20 &&
    typeof data.cutoff==='string' && !!data.cutoff.trim() && data.total_pages===Math.ceil(data.total/data.page_size) &&
    [data.total,data.traces_dropped].every(n=>Number.isSafeInteger(n) && n>=0) &&
    Array.isArray(data.items) && data.items.length<=Math.min(data.total,data.page_size) &&
    data.items.every(row=>row && ['iam','query'].includes(row.category) &&
      [row.request_id,row.audit_id,row.action,row.outcome,row.created_at].every(v=>typeof v==='string') &&
      Number.isFinite(Date.parse(row.created_at)) &&
      [row.actor_user_id,row.project_id,row.target_id,row.release_id].every(v=>v===null || typeof v==='string'));
}
