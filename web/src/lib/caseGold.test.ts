import {expect,it} from 'vitest';
import {validateGold} from './caseGold';

const gold={question:'已支付订单',expected_answer:'',references:[],clarifications:[],
  dialect:null,gold_sql:null,comparison:null};
const comparison={ordered:false,tolerance:0,columns:['amount']};
const sql={...gold,dialect:'Doris',gold_sql:'SELECT amount FROM orders',comparison};
it.each([
  [{...gold,question:'x'.repeat(512)},false,true],[gold,false,true],[gold,true,true],[sql,true,true],[sql,false,false],
  [{...gold,question:' '},true,false],[{...gold,question:'x'.repeat(513)},true,false],
  [{...gold,expected_answer:'x'.repeat(2001)},true,false],
  [{...gold,references:Array(33).fill('c')},true,false],[{...gold,references:['a','']},true,false],
  [{...gold,clarifications:['x'.repeat(201)]},false,false],[{...gold,result_rows:[]},true,false],
  [{...sql,gold_sql:' '},true,false],[{...sql,comparison:null},true,false],
  [{...sql,dialect:'invalid'},true,false],[{...sql,comparison:{...comparison,tolerance:1.1}},true,false],
  [{...sql,comparison:{...comparison,columns:[]}},true,false],[null,false,false],
] as const)('validates case %# according to project type', (value,warehouse,valid)=>{
  expect(!validateGold(value,warehouse)).toBe(valid);
});

it.each([
  {...gold,references:['first\nsecond']},
  {...gold,clarifications:['first\rsecond']},
  {...sql,comparison:{...comparison,columns:['first\r\nsecond']}},
])('rejects embedded newlines in gold list entries %#',input=>{
  expect(validateGold(input,true)).not.toBe('');
});
