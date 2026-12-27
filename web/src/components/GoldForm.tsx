import {useId,useState} from 'react';
import {type Gold,validateGold} from '../lib/caseGold';
import {Button} from './ui/Button';
import {SelectField,TextareaField,TextField} from './ui/FormControls';
import {Notice} from './ui/Notice';
import {Panel} from './ui/Panel';

type Props={
  gold?:Gold;
  warehouse:boolean;
  disabled:boolean;
  onSave:(gold:Gold)=>void;
};

export function GoldForm({gold,warehouse,disabled,onSave}:Props){
  const id=useId();
  const [fields,setFields]=useState({
    question:gold?.question ?? '',answer:gold?.expected_answer ?? '',
    references:gold?.references?.join('\n') ?? '',clarifications:gold?.clarifications?.join('\n') ?? '',
    sql:gold?.gold_sql ?? '',columns:gold?.comparison?.columns.join('\n') ?? '',
    tolerance:String(gold?.comparison?.tolerance ?? 0),
  });
  const [dialect,setDialect]=useState(warehouse?gold?.dialect??'':'');
  const [ordered,setOrdered]=useState(gold?.comparison?.ordered ?? false);
  const [error,setError]=useState('');
  function field(name:keyof typeof fields){
    return {id:`${id}-${name}`,value:fields[name],onValue:(value:string)=>setFields({...fields,[name]:value})};
  }
  function save(){
    const lines=(value:string)=>value.trim()?value.trim().split('\n').map(part=>part.trim()):[];
    const payload:Gold={
      question:fields.question.trim(),expected_answer:fields.answer.trim(),
      references:lines(fields.references),clarifications:lines(fields.clarifications),
      dialect:dialect==='Presto' || dialect==='Doris'?dialect:null,
      gold_sql:dialect?fields.sql.trim():null,
      comparison:dialect?{ordered,columns:lines(fields.columns),tolerance:Number(fields.tolerance)}:null,
    };
    const message=validateGold(payload,warehouse);
    setError(message);
    if(!message) onSave(payload);
  }
  return <form onSubmit={e=>{e.preventDefault();save();}} onChange={()=>setError('')} autoComplete="off">
    <fieldset disabled={disabled} className="min-w-0 space-y-4">
      <Notice tone={gold?'warning':'info'}>{gold?'修改后生成新修订，须重新审定。':'新题将进入待审列表。'} 请先脱敏，不要填写凭据、附件或结果行。</Notice>
      <Panel variant="section" title="问题与回答" className="space-y-3">
        <TextareaField {...field('question')} label="问题" required rows={2} hint="必填，最多 512 字。"/>
        <TextareaField {...field('answer')} label="期望回答" rows={3} hint="最多 2000 字。审定时至少填写期望回答或期望引用之一。"/>
      </Panel>
      <Panel variant="section" title="引用与澄清" description="每行一项，每项最多 200 字，各最多 32 项。">
        <div className="grid gap-3 sm:grid-cols-2">
          <TextareaField {...field('references')} label="期望引用" rows={3} mono/>
          <TextareaField {...field('clarifications')} label="可接受澄清" rows={3}/>
        </div>
      </Panel>
      {warehouse && <Panel variant="subtle" title="SQL 与结果比对" className="space-y-3">
        <SelectField id={`${id}-dialect`} label="SQL 方言" value={dialect} onChange={e=>setDialect(e.target.value)}>
          <option value="">不设置 SQL 金标</option><option>Presto</option><option>Doris</option>
        </SelectField>
        {dialect && <>
          <TextareaField {...field('sql')} label="金标 SQL" required spellCheck={false} mono hint="必填，最多 8000 字。"/>
          <div className="grid gap-3 sm:grid-cols-2">
            <TextareaField {...field('columns')} label="比较列" required rows={2} hint="每行一列，填写 1–32 列。"/>
            <TextField {...field('tolerance')} label="数值容差" type="number" min="0" max="1" step="any" required hint="范围 0–1，0 表示精确比较。"/>
          </div>
          <label className="flex items-center gap-2"><input className="size-4 accent-[var(--primary)]" type="checkbox" checked={ordered} onChange={e=>setOrdered(e.target.checked)}/> 按顺序比较</label>
        </>}
      </Panel>}
      {error && <Notice tone="danger">{error}</Notice>}
      <div className="flex justify-end"><Button variant="primary" type="submit">{gold?'保存新修订':'保存为待审题'}</Button></div>
    </fieldset>
  </form>;
}
