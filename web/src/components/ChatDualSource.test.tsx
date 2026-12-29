import {render,screen} from '@testing-library/react';
import {expect,it} from 'vitest';
import {append,startTurn} from '../lib/chatRun';
import {buildWorkbenchPath} from '../lib/routes';
import {ChatTranscript} from './ChatTranscript';

function show(fields:Record<string,unknown>){
  const turn=append(startTurn('查票量'),'s',{event:'evidence.ready',data:{session_id:'s',message_id:'m',run_id:'r',seq:1,...fields}});
  render(<ChatTranscript turns={[turn]} projectId="dw" receipts={{byMessage:new Map(),error:'',refresh:()=>{}}}
    warehouse bound archived={false} readOnly showEvidence={()=>{}}/>);
}

it.each([['semantic_query','已审语义口径'],['physical_check','物理核查'],['explanation_only','已审业务口径']])('展示 %s 来源',(answer_mode,label)=>{
  show({answer_mode});
  expect(screen.getByText(label)).toBeVisible();
});

it('元数据卡片区分声明覆盖，仅展示血缘摘要',()=>{
  show({answer_mode:'metadata_discovery',metadata_context:{tables:[{table_fqn:'dw.air.tickets',declared_coverage:false,
    columns:[{name:'cnt',data_type:'bigint',comment:'票数'}],
    lineage:[
      {source_table_fqn:'dw.raw.sales',target_table_fqn:'dw.air.tickets',source_column:null,target_column:null,sql:'SELECT secret'},
      {source_table_fqn:'dw.raw.sales',target_table_fqn:'dw.air.tickets',source_column:'raw_cnt',target_column:'cnt'},
    ]},
    {table_fqn:'dw.air.orders',declared_coverage:true}]}});
  for(const label of ['数仓物理元数据','仅供发现与解释，不生成 SQL','dw.air.tickets','已有 C 区声明','未沉淀 C 区口径','cnt','bigint','票数']) {
    expect(screen.getByText(label)).toBeVisible();
  }
  expect(screen.getByText(/dw\.raw\.sales → dw\.air\.tickets/)).toBeVisible();
  expect(screen.getByText(/dw\.raw\.sales\.raw_cnt → dw\.air\.tickets\.cnt/)).toBeVisible();
  expect(screen.queryByText(/SELECT secret/)).toBeNull();
});

it('硬漂移保留解释并指向当前项目的对齐工作台，execution_restricted 清除已验证 SQL',()=>{
  show({answer_mode:'explanation_only',mapping_unavailable:true,execution_notice:'物理列已缺失'});
  expect(screen.getByText('口径解释（物理映射已隔离）')).toBeVisible();
  expect(screen.getByText('物理列已缺失')).toBeVisible();
  expect(screen.getByRole('link',{name:'B-C 对齐工作台'})).toHaveAttribute('href',buildWorkbenchPath({projectId:'dw',view:'distillation',subView:'alignment'}));
  const restricted=append(
    append(startTurn('查票量'),'s',{event:'sql.validated',data:{session_id:'s',message_id:'m',run_id:'r',seq:1,dialect:'Doris',sql:'SELECT 1',valid:true,ready_to_execute:true,plan_summary:{plan_id:'p',version:1,sha256:'a'.repeat(64),dependency_digest:'b'.repeat(64),dialect:'Doris',sql:'SELECT 1',target_refs:['metric:x'],partition_filters:{},limit:10,expires_at:'2099-01-01T00:00:00Z'}}}),
    's',{event:'run.completed',data:{session_id:'s',message_id:'m',run_id:'r',seq:2,execution_restricted:true}},
  );
  expect(restricted.sql).toBeUndefined();
});
