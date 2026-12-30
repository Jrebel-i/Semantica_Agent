import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { SelectField, TextField } from './ui/FormControls';
import {MigrationTasks} from './MigrationTasks';
import {useLayoutEffect,useRef,useState} from 'react';
import {ModelPolicy,PlatformModels,usePlatformModels} from './MigrationModels';
import {AccessibleModal} from './AccessibleModal';
import {clearEvidenceDrafts,confirmDiscardEvidenceDrafts} from './MigrationEvidence';
import {useMigration,type Access,type Schema} from './useMigration';

type Props=Omit<Access,'onDenied'> & {
  inline?: { dirty: {current:boolean}; startAtScope?: boolean };
  pendingKeys?: Map<string,string>;
  documents?:string[];
  documentPaths?:Record<string,string>;
  platformAdmin?:boolean;
  folder?:string;
  proposal?:{proposal_id:string;current_revision:number};
  disabled?:boolean;
  onAccessLost?:Access['onDenied'];
  onReview?:()=>void;
};

export function KnowledgeMigration(props:Props){
  const dirtyModels=useRef(false);
  const localPending=useRef(new Map<string,string>());
  const pending=props.pendingKeys ?? localPending.current;
  const [open,setOpen]=useState(false);
  const [denied,setDenied]=useState(false);
  const title=props.proposal?'跨篇归并':'知识迁移';
  function close(){
    if(dirtyModels.current && !window.confirm('平台模型修改尚未保存，确认放弃修改并关闭？')) return;
    if(!confirmDiscardEvidenceDrafts('当前有未保存的排除理由草稿，关闭弹窗将放弃未保存内容，继续吗？',props.projectId)) return;
    setOpen(false);
    if(!denied) props.onReview?.();
  }
  const workspace = <div className="min-w-0 space-y-4 text-sm tabular-nums [overflow-wrap:anywhere]">
    {denied?<Notice tone="danger">没有知识迁移权限，请核对项目授权。</Notice>:
      <Workspace key={JSON.stringify([props.projectId,props.platformAdmin,props.documents,props.folder,props.proposal?.proposal_id,props.proposal?.current_revision])}
        {...props} dirtyModels={props.inline?.dirty ?? dirtyModels} pending={pending} onDenied={result=>{
          pending.clear();
          clearEvidenceDrafts(props.projectId);
          setDenied(true);
          props.onAccessLost?.(result);
        }}/>}
  </div>;
  if (props.inline) return workspace;
  return <>
    <Button disabled={props.disabled} onClick={()=>{setDenied(false);setOpen(true);}}>{title}</Button>
    <AccessibleModal open={open} title={title} onClose={close} maxWidthClass="max-w-6xl">
      {workspace}
    </AccessibleModal>
  </>;
}

function Workspace(props:Props & Access & {pending:Map<string,string>;dirtyModels:{current:boolean}}){
  const {proposal,documents=[],folder,platformAdmin,pending,dirtyModels}=props;
  const configGeneration=useRef(0);
  const previewGeneration=useRef(-1);
  const [mode,setMode]=useState(proposal?'concept':(documents.length||props.inline?.startAtScope)?'documents':folder?'folder':'full');
  const [target,setTarget]=useState('');
  const [baseline,setBaseline]=useState('');
  const [preview,setPreview]=useState<Schema['MigrationPreview']|null>(null);
  const [key,setKey]=useState('');
  const {send,busy,cancel,error,setError,uncertain,conflict}=useMigration(props);
  const [launching,setLaunching]=useState(false);
  const models=usePlatformModels(props,!!platformAdmin,()=>{
    configGeneration.current++;
    cancel();
    invalidate();
  });
  const locked=models.busy || models.blocked;
  useLayoutEffect(()=>{
    dirtyModels.current=models.dirty;
    return ()=>{dirtyModels.current=false;};
  },[dirtyModels,models.dirty]);
  const [task,setTask]=useState<string|null>(props.inline && !props.inline.startAtScope ? '' : null);
  const [returning,setReturning]=useState(!!props.inline?.startAtScope);
  function returnToScope(){
    invalidate();
    setReturning(true);
    setTask(null);
  }
  const retry=preview && uncertain && pending.has(preview.preview_digest);
  const configuration = <Panel variant="subtle" className="space-y-3">
    <ModelPolicy/>
    {platformAdmin?<PlatformModels models={models} editingScope={task===null} disabled={launching || !!retry}/>:
      <p>当前推理与核对模型由平台统一配置。若缺少平台凭据、模型或预算，请联系平台管理员。</p>}
  </Panel>;
  if(task!==null) return <>
    {props.inline && configuration}
    <MigrationTasks access={props} initial={task}
      back={returnToScope}
      selectBaseline={proposal?undefined:id=>{setBaseline(id);setMode('incremental');returnToScope();}}/>
  </>;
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
    previewGeneration.current=-1;
    setPreview(null);
    setError('');
  }
  async function inspect(){
    if(locked || busy || missing) return;
    invalidate();
    const generation=configGeneration.current;
    const data=await send<Schema['MigrationPreview']>('tasks/preview',scope);
    if(data && generation===configGeneration.current){
      previewGeneration.current=generation;
      setPreview(data);
      setKey(pending.get(data.preview_digest) ?? crypto.randomUUID());
    }
  }
  async function start(){
    if(!preview || busy || locked || !key || conflict || previewGeneration.current!==configGeneration.current) return;
    setLaunching(true);
    pending.set(preview.preview_digest,key);
    const result=await send<Schema['MigrationReceipt']>('tasks',{
      ...scope,preview_digest:preview.preview_digest,idempotency_key:key,
    });
    setLaunching(false);
    if(result){
      pending.delete(preview.preview_digest);
      setTask(result.task_id);
    }
  }
  return <>
    <Panel title="范围预览" className="space-y-4" actions={<Button autoFocus={returning} disabled={busy} onClick={()=>setTask('')}>迁移任务</Button>}>
    <fieldset className="min-w-0 space-y-3" disabled={busy || !!retry} onChange={invalidate}>
      {proposal?<p>当前人工稿 · 修订 {proposal.current_revision}。归并后需核对差异并手动采纳。</p>:
        <SelectField id="migration-scope" label="迁移范围" size="medium" value={mode} onChange={e=>setMode(e.target.value)}>
            <option value="full">全量</option><option value="incremental">增量</option>
            <option value="documents">已勾选文档（{documents.length}）</option>
            <option value="folder">当前文件夹</option><option value="concept">指定概念</option>
        </SelectField>}
      {mode==='concept' && <TextField id="migration-target" label="指定概念" size="medium" maxLength={256} value={target} onValue={setTarget}/>}
      {mode==='documents' && <p>{documents.length?documents.map(id=>props.documentPaths?.[id] || id).join('、'):'请先在文档列表勾选要迁移的文档。'}</p>}
      {mode==='folder' && <p>{folder?'包含子目录 · '+folder:'请先在文档树选择文件夹。'}</p>}
      {mode==='incremental' && <p>基准任务 · {baseline || '请选择已完成的全量或增量任务'} <Button onClick={()=>setTask('')}>选择基准</Button></p>}
      <p className="text-[var(--muted)]">跨篇合成即使只选一篇，仍可能补读同一发布版本内的其他授权文档。单篇核验请打开文档原文。</p>
    </fieldset>
    {configuration}
    <Button variant={(preview?.target_count && !conflict) || locked ? 'secondary' : 'primary'} loading={busy && !launching}
      disabled={busy || !!retry || missing || locked} onClick={()=>void inspect()}>预览范围</Button>
    </Panel>
    {retry?<Notice tone="danger">发起结果未确认，请核对迁移任务或重试原请求。</Notice>:error && <Notice tone="danger">{error}</Notice>}
    {busy && <Notice>{launching ? '正在启动迁移…' : '正在核对范围…'}</Notice>}
    {preview && <Panel title="确认启动" className="space-y-3">
      <h3 className="font-semibold">目标文档 {preview.target_documents} 篇 · 授权取证 {preview.evidence_documents} 篇</h3>
      <p>跨篇核对流程、指标与业务例外。迁移结果按陈述列出去向，未绑定的指标不能取数。</p>
      <p>{mode==='incremental'?'增量 · 基准任务 '+baseline:mode==='full'?'全量 · 全部授权目标':'指定范围'} · 发布基准 {preview.release_id}</p>
      <p>补读范围 · 同一发布的授权取证文档共 {preview.evidence_documents} 篇，包含目标文档。</p>
      <p>每次最多 {preview.batch_limit} 批 · 任务输入上限 {preview.input_limit} / 输出上限 {preview.output_limit} tokens</p>
      {preview.target_count?<><p>{preview.target_count} 个概念{preview.target_count>preview.targets.length?'（仅展示前 '+preview.targets.length+' 个）':''}</p>
        <p className="max-h-28 overflow-auto">{preview.targets.join('、')}</p>
        <Button variant={conflict ? 'secondary' : 'primary'} loading={launching} disabled={busy || locked || conflict || !key} onClick={()=>void start()}>{retry?'重试原请求':'开始迁移'}</Button></>:
        <Notice>{mode==='incremental'?'没有需要迁移的变更':'范围内没有可迁移的概念'}</Notice>}
    </Panel>}
  </>;
}
