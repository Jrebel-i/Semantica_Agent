import {expect, it} from 'vitest';
import {append, isCitation, startTurn} from './chatRun';

const source = {id:'cite-a',zone:'A',release_id:'v1',ref:'policy.md#L15',excerpt:'原文'};
it.each([
  [source,true], [{...source,zone:'C',ref:'concept:policy'},true],
  [{...source,release_id:'v2'},false], [{...source,zone:'unknown'},false],
  [{...source,ref:' '},false], [{...source,excerpt:null},false], [null,false],
] as const)('accepts only well formed citations of the pinned release %j', (value,expected)=>{
  expect(isCitation(value,'v1')).toBe(expected);
});

const data = {session_id:'s1',run_id:'r1',message_id:'m1',seq:1,release_id:'v1'};
const ready = append(startTurn('测试'),'s1',{event:'session.ready',data});
it.each([{session_id:'s2'},{run_id:'r2'},{message_id:'m2'},{seq:3}])('rejects a mismatched frame %j', overrides=>{
  expect(()=>append(ready,'s1',{event:'message.delta',data:{...data,seq:2,delta:'错乱',...overrides}})).toThrow();
});

const pass = {passed:true};
it.each([
  [{syntax_readonly:pass,catalog_schema:pass,partition_filter:pass},true],
  [{syntax_readonly:pass,catalog_schema:pass,partition_filter:{passed:false}},false],
  [{catalog_schema:pass,partition_filter:pass},false],
  [null,false],
] as const)('keeps SQL only after all server checks pass %j',(checks,valid)=>{
  const result = append(ready,'s1',{event:'sql.validated',data:{...data,seq:2,sql:'SELECT 1',
    dialect:'Presto',ready_to_execute:true,checks}});
  expect(result.sql).toEqual(valid?{text:'SELECT 1',dialect:'Presto'}:undefined);
});

it('removes previously validated SQL on a reported gap and ignores any later SQL',()=>{
  const validated = (seq:number)=>({event:'sql.validated',data:{...data,seq,sql:'SELECT 1',
    dialect:'Presto',ready_to_execute:true,checks:{syntax_readonly:pass,catalog_schema:pass,partition_filter:pass}}});
  const query=append(ready,'s1',validated(2));
  expect(query.sql).toBeDefined();
  const gap=append(query,'s1',{event:'gap.reported',data:{...data,seq:3,gap_id:'g1'}});
  expect(gap.sql).toBeUndefined();
  expect(append(gap,'s1',validated(4)).sql).toBeUndefined();
});
