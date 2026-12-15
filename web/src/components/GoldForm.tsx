import {useState} from 'react';
import {type Gold,validateGold} from '../lib/caseGold';

const field='mt-1 block w-full min-w-0 rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2';
type Props={
  gold?:Gold;
  warehouse:boolean;
  disabled:boolean;
  onSave:(gold:Gold)=>void;
};

export function GoldForm({gold,warehouse,disabled,onSave}:Props){
  const [dialect,setDialect]=useState(warehouse?gold?.dialect??'':'');
  const [error,setError]=useState('');
  function save(form:HTMLFormElement){
    const data=new FormData(form);
    const text=(key:string)=>String(data.get(key)??'').trim();
    const lines=(key:string)=>text(key)?text(key).split('\n').map(part=>part.trim()):[];
    const payload:Gold={
      question:text('question'),expected_answer:text('expected_answer'),
      references:lines('references'),clarifications:lines('clarifications'),
      dialect:dialect==='Presto' || dialect==='Doris'?dialect:null,
      gold_sql:dialect?text('gold_sql'):null,
      comparison:dialect?{ordered:data.has('ordered'),columns:lines('columns'),tolerance:Number(text('tolerance'))}:null,
    };
    const message=validateGold(payload,warehouse);
    setError(message);
    if(!message) onSave(payload);
  }
  return <form onSubmit={e=>{e.preventDefault();save(e.currentTarget);}} autoComplete="off">
    <fieldset disabled={disabled} className="min-w-0 space-y-3">
      <p>{gold?'修改后生成新修订，须重新审定。':'新题将进入待审列表。'} 请先脱敏，不要填写凭据、附件或结果行。</p>
      <label className="block">问题<textarea className={field} name="question" defaultValue={gold?.question} required/></label>
      <label className="block">期望回答<textarea className={field} name="expected_answer" defaultValue={gold?.expected_answer}/></label>
      <p className="text-xs text-[var(--muted)]">引用和澄清每行一项，每项最多 200 字，各最多 32 项。审定时需有期望回答或引用。</p>
      <label className="block">期望引用<textarea className={field} name="references" defaultValue={gold?.references?.join('\n')}/></label>
      <label className="block">可接受澄清<textarea className={field} name="clarifications" defaultValue={gold?.clarifications?.join('\n')}/></label>
      {warehouse && <>
        <label className="block">SQL 方言<select className={field} value={dialect} onChange={e=>setDialect(e.target.value)}>
          <option value="">不设置 SQL 金标</option><option>Presto</option><option>Doris</option>
        </select></label>
        {dialect && <>
          <label className="block">金标 SQL<textarea name="gold_sql" required spellCheck={false}
            className={field+' font-mono'} rows={4} defaultValue={gold?.gold_sql??''}/></label>
          <label className="block">比较列<textarea name="columns" required className={field} placeholder="每行一列"
            defaultValue={gold?.comparison?.columns.join('\n')}/></label>
          <label className="block">数值容差<input name="tolerance" type="number" min="0" max="1" step="any" required
            className={field} defaultValue={gold?.comparison?.tolerance??0}/></label>
          <label className="block"><input name="ordered" type="checkbox" defaultChecked={gold?.comparison?.ordered}/> 按顺序比较</label>
        </>}
      </>}
      {error && <p role="alert">{error}</p>}
      <button className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50">{gold?'保存新修订':'保存为待审题'}</button>
    </fieldset>
  </form>;
}
