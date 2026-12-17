import {expect,it} from 'vitest';
import {isPlanSummary} from './queryPlan';

const summary={version:'v1',sha256:'c'.repeat(64),release_id:'rel1',dialect:'Doris',
  request_type:'physical_check',target_names:[],target_refs:[],dependency_digest:'b'.repeat(64),
  mapping_commit:null,batch:null,expires_at:123456789,selected_refs:[],refs:[],preview_limit:20,
  row_limit:null,filters:[],time_filters:[],tables:['dw.sales.orders'],partitions:[],result_target:'个人工作区'};

it.each([
  [{},true],[{row_limit:0},true],[{row_limit:-1},false],[{preview_limit:50},false],
  [{partitions:[{}]},false],[{sha256:'a'.repeat(63)},false],[{batch:[]},false],
  [{request_type:'unknown'},false],[{dependency_digest:''},false],[{request_type:'business_metric'},false],
  [{selected_refs:['metric:gmv']},false],
  [{request_type:'business_metric',target_names:['GMV'],target_refs:['metric:gmv'],selected_refs:['metric:gmv']},true],
  [{expires_at:Infinity},false],[{dialect:'other'},false],[{version:''},false],
] as const)('checks the scope before confirmation %#',(patch,valid)=>{
  expect(isPlanSummary({...summary,...patch})).toBe(valid);
});
