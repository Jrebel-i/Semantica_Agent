import {expect,it} from 'vitest';
import {isWarehouseOnlySubView} from './projectsApi';
import {normalizeScanCounters,parseBatch,scanWindow,sqlBatch} from './feedbackScan';

const counters={scanned:10,registered:6,queued:4,deduplicated:3,budget_blocked:2,drafted:1,failed:2,skipped:1};
it.each([0,2])('保留登记与预算阻塞数 %i',budget_blocked=>{
  const report={...counters,budget_blocked};
  expect(normalizeScanCounters(report)).toEqual(report);
});
it.each([{registered:-1},{budget_blocked:0.5},{registered:NaN},{budget_blocked:Infinity}])('拒绝异常扫描计数 %j',invalid=>{
  expect(normalizeScanCounters({...counters,...invalid})).toBeNull();
});
it('对旧扫描记录使用契约定义的零值',()=>{
  expect(normalizeScanCounters({scanned:3})).toMatchObject({scanned:3,registered:0,budget_blocked:0});
});

const entry={source_id:'d-1',occurred_at:'2026-01-01T12:00:00Z',dialect:'Doris',sql:'SELECT count(*) FROM t'};
it.each([
  ['X',true],['Spark',true],['界'.repeat(64),true],['x'.repeat(65),false],['',false],[null,false],[12,false],
] as const)('validates mixed dialect %j by scan mode',async(dialect,valid)=>{
  const input=new FormData();
  const records=[entry,{...entry,source_id:'d-2',dialect}];
  input.set('batch',JSON.stringify(records));
  input.set('min_frequency','2');
  const discovery=sqlBatch(input,undefined,'discovery');
  if(valid) await expect(discovery).resolves.toEqual({records,min_frequency:2});
  else await expect(discovery).rejects.toThrow('Invalid record');
  await expect(sqlBatch(input)).rejects.toThrow('Invalid record');
  await expect(sqlBatch(input,undefined,'mapped')).rejects.toThrow('Invalid record');
});
it.each([
  [[entry],true],[[{...entry,occurred_at:'2026-02-02T11:52:30.001+08:00',dialect:'Presto'}],true],
  [[],false],[{},false],[[null],false],[Array(101).fill(entry),false],[[{...entry,sql:' '}],false],
  [[{...entry,sql:'x'.repeat(8001)}],false],[[{...entry,dialect:'other'}],false],
  [[{...entry,source_id:'x@y'}],false],[[{...entry,source_id:'x'.repeat(65)}],false],
  [[{...entry,credentials:'extra'}],false],[[{...entry,occurred_at:'2026-02-02T01:01'}],false],
  [[{...entry,occurred_at:'2026-02-30T01:01:00Z'}],false],
] as const)('validates the exact SQL import shape %j',(records,valid)=>{
  if(valid) expect(parseBatch(JSON.stringify(records))).toEqual(records);
  else expect(()=>parseBatch(JSON.stringify(records))).toThrow();
});
it.each([
  ['2026-04-01T00:00',100,true],['2026-04-01T00:01',1,false],
  ['2026-01-01T00:00',1,false],['2025-12-01T00:00',1,false],
  ['2026-01-02T00:00',101,false],['2026-01-02T00:00',1.5,false],
  ['2026-01-02T00:00',1,true],['',1,false],
] as const)('checks the UTC window ending at %s and limit %s',(end,limit,valid)=>{
  const result=scanWindow('2026-01-01T00:00',end,limit);
  expect(Boolean(result)).toBe(valid);
  if(valid) expect(result?.start).toBe('2026-01-01T00:00:00.000Z');
});
it.each([['coldstart',true],['conversation',false],['all',false]] as const)('guards warehouse scan %s', (subView,expected)=>{
  expect(isWarehouseOnlySubView('distillation',subView)).toBe(expected);
});
