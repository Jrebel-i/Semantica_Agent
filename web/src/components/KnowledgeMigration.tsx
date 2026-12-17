import {MigrationTasks} from './MigrationTasks';
import {useState} from 'react';
import {AccessibleModal} from './AccessibleModal';
import {field,primary,useMigration,type Access,type Schema} from './useMigration';

type Props=Omit<Access,'onDenied'> & {
  documents?:string[];
  folder?:string;
  proposal?:{proposal_id:string;current_revision:number};
  disabled?:boolean;
  onReview?:()=>void;
};

export function KnowledgeMigration(props:Props){
  const [open,setOpen]=useState(false);
  const [denied,setDenied]=useState(false);
  const title=props.proposal?'跨篇归并':'知识迁移';
  function close(){
    setOpen(false);
    if(!denied) props.onReview?.();
  }
  return <>
    <button className={field} disabled={props.disabled} onClick={()=>{setDenied(false);setOpen(true);}}>{title}</button>
    <AccessibleModal open={open} title={title} onClose={close} maxWidthClass="max-w-3xl">
      <div className="space-y-4 text-sm [overflow-wrap:anywhere]">
        {denied?<p role="alert">没有知识迁移权限，请核对项目授权。</p>:
          <Workspace {...props} onDenied={()=>setDenied(true)}/>}
      </div>
    </AccessibleModal>
  </>;
}

function Workspace(props:Props & Access){
  const {proposal,documents=[],folder}=props;
  const [mode,setMode]=useState(proposal?'concept':'full');
  const [target,setTarget]=useState('');
  const [baseline,setBaseline]=useState('');
  const [preview,setPreview]=useState<Schema['MigrationPreview']|null>(null);
  const [key,setKey]=useState('');
  const {send,busy,error,setError}=useMigration(props);
  const [task,setTask]=useState<string|null>(null);
  const [returning,setReturning]=useState(false);
  function returnToScope(){
    invalidate();
    setReturning(true);
    setTask(null);
  }
  if(task!==null) return <MigrationTasks access={props} initial={task}
    back={returnToScope}
    selectBaseline={proposal?undefined:id=>{setBaseline(id);setMode('incremental');returnToScope();}}/>;
  const scope:Schema['MigrationScope']={
    mode:mode==='full'||mode==='incremental'?mode:'selected',
    ...(mode==='concept'?{target:target.trim()}:{}),
    ...(mode==='folder'?{folder_path:folder}:{}),
    ...(mode==='documents'?{doc_ids:documents}:{}),
    ...(mode==='incremental'?{baseline_task_id:baseline}:{}),
    ...(proposal?{proposal_id:proposal.proposal_id,expected_revision:proposal.current_revision}:{}),
  };
  const missing=(mode==='concept'&&!target.trim())||(mode==='documents'&&!documents.length)
    ||(mode==='folder'&&!folder)||(mode==='incremental'&&!baseline);
  function invalidate(){
    setPreview(null);
    setError('');
  }
  async function inspect(){
    invalidate();
    const data=await send<Schema['MigrationPreview']>('tasks/preview',scope);
    if(data){
      setPreview(data);
      setKey(crypto.randomUUID());
    }
  }
  async function start(){
    if(!preview || busy) return;
    const result=await send<Schema['MigrationReceipt']>('tasks',{
      ...scope,preview_digest:preview.preview_digest,idempotency_key:key,
    });
    if(result) setTask(result.task_id);
  }
  return <>
    <button className={field} autoFocus={returning} disabled={busy} onClick={()=>setTask('')}>迁移任务</button>
    <fieldset className="space-y-3" disabled={busy} onChange={invalidate}>
      {proposal?<p>当前人工稿 · 修订 {proposal.current_revision}。归并后需核对差异并手动采纳。</p>:
        <label className="flex flex-wrap items-center gap-2">迁移范围
          <select className={field} value={mode} onChange={e=>setMode(e.target.value)}>
            <option value="full">全量</option><option value="incremental">增量</option>
            <option value="documents">已勾选文档（{documents.length}）</option>
            <option value="folder">当前文件夹</option><option value="concept">指定概念</option>
          </select>
        </label>}
      {mode==='concept' && <label className="flex flex-wrap items-center gap-2">指定概念
        <input className={field} maxLength={256} value={target} onChange={e=>setTarget(e.target.value)}/>
      </label>}
      {mode==='documents' && <p>{documents.length?documents.join('、'):'请先在文档列表勾选要迁移的文档。'}</p>}
      {mode==='folder' && <p>{folder?'包含子目录 · '+folder:'请先在文档树选择文件夹。'}</p>}
      {mode==='incremental' && <p>基准任务 · {baseline || '请选择已完成的全量或增量任务'} <button className={field} onClick={()=>setTask('')}>选择基准</button></p>}
      <p className="text-[var(--muted)]">所选范围决定分析目标。取证可能引用同一发布版本内的其他授权文档。</p>
      <button className={field} disabled={missing} onClick={()=>void inspect()}>预览范围</button>
    </fieldset>
    {error && <p role="alert">{error}</p>}
    {busy && <p role="status">正在核对范围…</p>}
    {preview && <section className="space-y-2 rounded-xl bg-[var(--tint)] p-3">
      <h3 className="font-semibold">目标文档 {preview.target_documents} 篇 · 授权取证 {preview.evidence_documents} 篇</h3>
      <p>跨篇核对流程、指标与业务例外。迁移结果按陈述列出去向，未绑定的指标不能取数。</p>
      <p>发布基准 {preview.release_id} · {preview.backend}</p>
      <p>每次最多 {preview.batch_limit} 批 · 任务输入上限 {preview.input_limit} / 输出上限 {preview.output_limit} tokens</p>
      {preview.target_count?<><p>{preview.target_count} 个概念{preview.target_count>preview.targets.length?'（仅展示前 '+preview.targets.length+' 个）':''}</p>
        <p className="max-h-28 overflow-auto">{preview.targets.join('、')}</p>
        <button className={primary} disabled={busy || !key} onClick={()=>void start()}>开始迁移</button></>:
        <p role="status">{mode==='incremental'?'没有需要迁移的变更':'范围内没有可迁移的概念'}</p>}
    </section>}
  </>;
}
