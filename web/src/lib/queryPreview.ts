import type {Execution} from './queryPlan';
export type QueryResult=NonNullable<Execution['result']>;

export function usablePreview(result:QueryResult,total:number|null){
  const {columns,preview,expires_at}=result;
  return typeof expires_at==='string' && Number.isFinite(Date.parse(expires_at)) &&
    Array.isArray(columns) && columns.length>0 && columns.every(c=>typeof c==='string' && c.trim()) &&
    new Set(columns).size===columns.length && total!==null && Number.isSafeInteger(total) && total>=0 &&
    Array.isArray(preview) && preview.length<=Math.min(total,20) &&
    preview.every(row=>row && columns.every(c=>Object.hasOwn(row,c) && (row[c]===null || typeof row[c]==='string')));
}

export function chartColumns({columns,preview}:QueryResult){
  return columns.filter(name=>{
    const values=preview.map(row=>row[name]).filter(value=>value!==null);
    return values.length>0 && values.every(value=>/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(value)
      && Number.isFinite(Number(value)));
  });
}

export type Analysis=NonNullable<Execution['analysis']>;
export function usableAnalysis(summary:Analysis,id:string,total:number|null,names:string[]){
  if(summary.query_exec_id!==id || total===null || total!==summary.total_rows) return false;
  if(summary.status==='running' || summary.status==='failed') return true;
  return summary.status==='completed' && summary.error_code===null &&
    Array.isArray(summary.columns) && summary.columns.length===names.length && summary.columns.every((c,i)=>{
      if(!c || c.name!==names[i] || !Number.isSafeInteger(c.count) || !Number.isSafeInteger(c.nulls) ||
        c.count<0 || c.nulls<0 || c.count+c.nulls!==total) return false;
      const stats=[c.sum,c.min,c.max,c.mean];
      return stats.every(v=>v===null) || (c.count>0 && stats.every(v=>
        typeof v==='string' && v.length<=512 && /^-?[0-9]+(?:\.[0-9]+)?$/.test(v)));
    });
}
