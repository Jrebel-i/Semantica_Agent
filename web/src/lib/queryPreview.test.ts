import {expect,it} from 'vitest';
import {chartColumns,usablePreview,usableAnalysis} from './queryPreview';

const data={columns:['city','net'],preview:[{city:'上海',net:'2.00'}],expires_at:'2030-01-01T00:00:00Z'};
it.each([
  [data,1,true],[{...data,preview:[]},0,true],[data,0,false],[data,null,false],
  [{...data,columns:['city','city']},1,false],[{...data,expires_at:'invalid'},1,false],
  [{...data,preview:[{city:'上海'}]},1,false],[{...data,columns:[]},1,false],
  [{...data,preview:Array(21).fill(data.preview[0])},30,false],
])('checks result columns, count and expiry metadata %#',(value,total,valid)=>{
  expect(usablePreview(value,total)).toBe(valid);
});
it.each([
  [['1','-2.000',null],['net']],[['0','0'],['net']],[['1e3','100'],['net']],
  [[' ','0'],[]],[['3','NaN'],[]],[[null,null],[]],[['1e9999'],[]],
])('offers only numeric chart axes %#',(numbers,columns)=>{
  const preview=numbers.map(net=>({city:'上海',net}));
  expect(chartColumns({...data,preview})).toEqual(columns);
});

const column={name:'net',count:2,nulls:1,sum:'-2.5',min:'-3',max:'0.5',mean:'-1.25'};
it.each([
  [{},true],[{sum:'3.1E+1234'},false],[{sum:'1'.repeat(513)},false],[{sum:'9007199254740993.1234'},true],[{name:'other'},false],[{count:-1,nulls:4},false],
  [{count:1.5,nulls:1.5},false],[{min:'NaN'},false],[{max:null},false],[{sum:''},false],
  [{sum:null,min:null,max:null,mean:null},true],
])('checks exact aggregate values and count consistency %#',(change,expected)=>{
  expect(usableAnalysis({query_exec_id:'e',status:'completed',error_code:null,total_rows:3,columns:[{...column,...change}]},
    'e',3,['net'])).toBe(expected);
});
