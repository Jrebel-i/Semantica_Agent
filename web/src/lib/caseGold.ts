import type {components} from '../api/schema.generated';
export type Gold=components['schemas']['Gold'];

function validList(value:unknown){
  return Array.isArray(value) && value.length<=32 &&
    value.every(text=>typeof text==='string' && text.trim() && !/[\r\n\u2028\u2029]/.test(text) && Array.from(text).length<=200);
}

export function validateGold(value:unknown,warehouse:boolean):string {
  if(!value || typeof value!=='object' || Array.isArray(value)) return '题目必须是 JSON 对象。';
  const row=value as Gold;
  if(typeof row.question!=='string' || !row.question.trim() || Array.from(row.question).length>512) return '问题须为 1–512 字。';
  if(typeof row.expected_answer!=='string' || Array.from(row.expected_answer).length>2000) return '期望回答须为文本，最多 2000 字。';
  if(!validList(row.references) || !validList(row.clarifications)) return '引用和澄清各最多 32 项，每项 1–200 字且不能换行。';
  if(Object.keys(row).some(key=>!['question','expected_answer','references','clarifications','dialect','gold_sql','comparison'].includes(key))){
    return '题目包含额外字段，请只保留金标字段。';
  }
  const rule=row.comparison;
  if(row.dialect==null && row.gold_sql==null && rule==null) return '';
  if(!warehouse) return '纯知识题不能包含 SQL 或比较规则。';
  if(!['Doris','Presto'].includes(row.dialect ?? '') || typeof row.gold_sql!=='string' ||
    !row.gold_sql.trim() || Array.from(row.gold_sql).length>8000) return '请填写方言和 1–8000 字的金标 SQL。';
  if(!rule || typeof rule.ordered!=='boolean' || !Number.isFinite(rule.tolerance) ||
    rule.tolerance<0 || rule.tolerance>1 || Object.keys(rule).length!==3){
    return '请提供比较顺序与 0–1 的数值容差。';
  }
  if(!validList(rule.columns) || !rule.columns.length) return '比较列须为 1–32 项，每项 1–200 字且不能换行。';
  return '';
}
