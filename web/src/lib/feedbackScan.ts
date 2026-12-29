import type {components} from '../api/schema.generated';
export const maxBatchBytes=1024*1024;
const day=86400000;

type ScanCounters=Pick<components['schemas']['ScanReport'],
  'scanned'|'registered'|'queued'|'deduplicated'|'budget_blocked'|'drafted'|'failed'|'skipped'>;

export function normalizeScanCounters({scanned=0,registered=0,queued=0,deduplicated=0,
  budget_blocked=0,drafted=0,failed=0,skipped=0}:Partial<ScanCounters>):ScanCounters|null {
  const counts={scanned,registered,queued,deduplicated,budget_blocked,drafted,failed,skipped};
  return Object.values(counts).every(n=>Number.isSafeInteger(n) && n>=0) ? counts : null;
}

export function scanWindow(start:string,end:string,limit:number):components['schemas']['Window']|null{
  const from=Date.parse(start+'Z');
  const to=Date.parse(end+'Z');
  if(!Number.isFinite(from) || !Number.isFinite(to) || from>=to || to-from>90*day ||
    !Number.isInteger(limit) || limit<1 || limit>100) return null;
  return {start:new Date(from).toISOString(),end:new Date(to).toISOString(),limit,authorized:true};
}

function timestamp(value:unknown){
  if(typeof value!=='string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:\d\d)$/.test(value)) return false;
  const date=value.slice(0,10);
  return Number.isFinite(Date.parse(value)) && new Date(date).toISOString().startsWith(date);
}

type ScanMode='discovery'|'mapped';
export function parseBatch(text:string,mode:ScanMode='mapped'):components['schemas']['HistoryRecord'][] {
  const items:unknown=JSON.parse(text);
  if(!Array.isArray(items) || items.length<1 || items.length>100) throw new Error('Invalid batch');
  for(const item of items){
    if(!item || typeof item!=='object' || Object.keys(item).length!==4 ||
      typeof item.source_id!=='string' || !/^[A-Za-z0-9_-]{1,64}$/.test(item.source_id) ||
      !timestamp(item.occurred_at) || typeof item.dialect!=='string' ||
      (mode==='discovery' ? !item.dialect.length || Array.from(item.dialect).length>64 : !['Doris','Presto'].includes(item.dialect)) ||
      typeof item.sql!=='string' || !item.sql.trim() || Array.from(item.sql).length>8000){
      throw new Error('Invalid record');
    }
  }
  return items;
}

function readFile(file:File){
  return new Promise<ArrayBuffer>((resolve,reject)=>{
    const reader=new FileReader();
    reader.onload=()=>resolve(reader.result as ArrayBuffer);
    reader.onerror=reject;
    reader.readAsArrayBuffer(file);
  });
}

export async function sqlBatch(input:FormData,file?:File,mode:ScanMode='mapped'){
  const frequency=Number(input.get('min_frequency'));
  if(!Number.isInteger(frequency) || frequency<1 || frequency>100) throw new Error('Invalid frequency');
  let text=String(input.get('batch') ?? '');
  if(file){
    if(file.size>maxBatchBytes || text.trim()) throw new Error('Invalid file');
    text=new TextDecoder('utf-8',{fatal:true}).decode(await readFile(file));
  }
  if(new TextEncoder().encode(text).length>maxBatchBytes) throw new Error('Batch too large');
  return {min_frequency:frequency,records:parseBatch(text,mode)};
}
