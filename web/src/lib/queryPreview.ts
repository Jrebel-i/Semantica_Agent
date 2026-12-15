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
