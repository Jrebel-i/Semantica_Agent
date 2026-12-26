import {expect, it} from 'vitest';
import {append, choiceEvidence, isCitation, startTurn} from './chatRun';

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

const option=(key:string)=>({key,title:key,description:'用途',evidence_ref:'metric:'+key});
const options=['a','b','c','d','e'].map(option);
it('retains different topic paragraphs and their line ranges within one result',()=>{
  const p1={...source,zone:'C',ref:'knowledge:sales__orders',anchor:'p1',start_line:3,end_line:4};
  const p2={...p1,id:'p2',anchor:'p2',excerpt:'第二段',start_line:7,end_line:9};
  const turn=append(ready,'s1',{event:'tool.result',data:{...data,seq:2,call_id:'search',
    citations:[p1,p2,{...p1,id:'duplicate'},source,{...source,anchor:null}]}});
  expect(turn.citations).toEqual([p1,p2,source]);
  expect(turn.hiddenCitations).toBeFalsy();
});

it('keeps the first exact zone, reference and paragraph across resumed search results',()=>{
  const otherZone={...source,zone:'C',id:'c'};
  const otherRef={...source,ref:'policy.md#L16',id:'next'};
  const hit=(seq:number,citations:unknown[])=>({event:'tool.result',data:{...data,seq,call_id:String(seq),citations}});
  const p1={...otherZone,ref:'knowledge:sales__orders',anchor:'p1',start_line:2,end_line:3};
  const p2={...p1,id:'p2',anchor:'p2',excerpt:'异常处理',start_line:6,end_line:8};
  const first=append(ready,'s1',hit(2,[source,otherZone,p1]));
  const paused=append(first,'s1',{event:'hitl.clarification',data:{...data,seq:3,question:'口径',clarification_id:'c',revision:0,options}});
  const plan=append(paused,'s1',{event:'plan.proposed',data:{...data,seq:4,clarification_id:'c',revision:1,
    selected_option_key:'a',summary:'方案',can_generate_sql:true}});
  const resumed=append(plan,'s1',{event:'clarification.resumed',data:{...data,seq:5,clarification_id:'c',revision:1}});
  const frame=hit(6,[{...source,id:'repeat'},p2,{...p1,id:'replay'},otherRef,otherRef]);
  const result=append(resumed,'s1',frame);
  expect(result.citations).toEqual([source,otherZone,p1,p2,otherRef]);
  expect(result.hiddenCitations).toBeFalsy();
  expect(append(result,'s1',frame)).toBe(result);
});

const clarify=(items:unknown[])=>append(ready,'s1',{event:'hitl.clarification',data:{
  ...data,seq:2,question:'选择口径',clarification_id:'c',revision:0,options:items,
}});
it.each([
  [options,true],[options.slice(0,2),true],[options.slice(0,1),false],
  [[...options,option('f')],false],[[option('a'),option('a')],false],
  [[option('a'),{...option('b'),evidence_ref:' '}],false],
] as const)('checks clarification options %j',(items,valid)=>{
  expect(Boolean(clarify([...items]).clarification)).toBe(valid);
});

it.each([true,false])('requires the latest plan revision and respects SQL eligibility %s',allowed=>{
  const paused=clarify(options);
  const plan=append(paused,'s1',{event:'plan.proposed',data:{...data,seq:3,clarification_id:'c',revision:1,
    selected_option_key:'a',summary:'方案',can_generate_sql:allowed}});
  const resume=(revision:number)=>append(plan,'s1',{event:'clarification.resumed',data:{...data,seq:4,clarification_id:'c',revision}});
  expect(()=>resume(0)).toThrow();
  const query=(seq:number)=>({event:'sql.validated',data:{...data,seq,sql:'SELECT 1',dialect:'Doris',
    ready_to_execute:true,checks:{syntax_readonly:pass,catalog_schema:pass,partition_filter:pass}}});
  expect(append(plan,'s1',query(4)).sql).toBeUndefined();
  expect(Boolean(append(resume(1),'s1',query(5)).sql)).toBe(allowed);
});

it.each([
  ['A',source.ref,true],['C',source.ref,true],['B',source.ref,false],
  ['A','missing',false],['C',undefined,false],
] as const)('matches clarification evidence by zone %s and exact reference %s',(zone,ref,valid)=>{
  const citation={...source,zone};
  const result=choiceEvidence({...ready,citations:[citation]},ref);
  expect(result).toEqual(valid?citation:undefined);
});
