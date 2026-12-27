import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard,type ApiRequestOptions} from '../lib/apiClient';
import {validateGold,type Gold} from '../lib/caseGold';
import {AccessibleModal} from './AccessibleModal';
import {useDraftDismissal} from './useDraftDismissal';
import {GoldForm} from './GoldForm';
import {Button} from './ui/Button';
import {TextareaField} from './ui/FormControls';
import {Notice} from './ui/Notice';
import {Panel} from './ui/Panel';

type Props={
  project:components['schemas']['ProjectItem'];
  base:string;
  batch:boolean;
  onClose:()=>void;
  onSaved:(count:number)=>void;
  onDenied:(id:string|null)=>void;
  onUnauthorized?:ApiRequestOptions['onUnauthorized'];
};
type Report=components['schemas']['Report'];
const maxBytes=1024*1024;

export function CaseImport({project,base,batch,onClose,onSaved,onDenied,onUnauthorized}:Props){
  const warehouse=project.type==='warehouse';
  const guard=useRef(new RequestGenerationGuard());
  const reader=useRef<FileReader|null>(null);
  const [text,setText]=useState('');
  const [busy,setBusy]=useState(false);
  const [dirty,setDirty]=useState(false);
  const exit=useDraftDismissal(dirty || !!text,busy,onClose);
  const [problem,setProblem]=useState('');
  const [requestId,setRequestId]=useState<string|null>(null);
  const [errors,setErrors]=useState<Report['errors']>([]);
  const [preview,setPreview]=useState<Gold[]|null>(null);
  useEffect(()=>{
    const requests=guard.current;
    return ()=>{
      requests.abort();
      reader.current?.abort();
    };
  },[]);

  function reset(){
    setRequestId(null);
    setProblem('');
    setErrors([]);
    setPreview(null);
  }

  function loadFile(file:File){
    reset();
    if(file.size>maxBytes) return setProblem('文件超过 1 MiB，请拆分批次。');
    const input=new FileReader();
    reader.current=input;
    setBusy(true);
    input.onerror=()=>{setBusy(false);setProblem('文件读取失败，请重新选择。');};
    input.onload=()=>{
      setBusy(false);
      try{
        setText(new TextDecoder('utf-8',{fatal:true}).decode(input.result as ArrayBuffer));
      }catch{
        setProblem('请使用 UTF-8 编码的 JSON 文件。');
      }
    };
    input.readAsArrayBuffer(file);
  }

  function check(){
    reset();
    if(new TextEncoder().encode(text).length>maxBytes) return setProblem('批次超过 1 MiB，请拆分批次。');
    let records:unknown;
    try{records=JSON.parse(text);}catch{return setProblem('JSON 格式不正确，请检查数组、双引号和逗号。');}
    if(!Array.isArray(records) || records.length<1 || records.length>100) return setProblem('请提供含 1–100 题的 JSON 数组。');
    const items=records.map(record=>record && typeof record==='object' && !Array.isArray(record)
      ?{expected_answer:'',references:[],clarifications:[],dialect:null,gold_sql:null,comparison:null,...record}:record);
    const invalid=items.map((row,i)=>({row:i+1,message:validateGold(row,warehouse)})).filter(err=>err.message);
    if(invalid.length) return setErrors(invalid);
    void submit(items,true);
  }

  async function submit(items:Gold[],previewOnly=false){
    if(busy || project.status!=='active' || (batch && !previewOnly && items!==preview)) return;
    reset();
    const body={items,preview:previewOnly};
    if(new TextEncoder().encode(JSON.stringify(body)).length>maxBytes) return setProblem('请求超过 1 MiB，请拆分批次。');
    const {signal}=guard.current.next();
    setBusy(true);
    const res=await apiRequest<Report>(base,{signal,onUnauthorized,method:'POST',cache:'no-store',body});
    if(signal.aborted) return;
    setBusy(false);
    setRequestId(res.requestId);
    if([401,403].includes(res.httpStatus)) return onDenied(res.requestId);
    const data=res.data;
    if(!res.ok || !data || !Array.isArray(data.errors) || !Array.isArray(data.items)){
      return setProblem(previewOnly?'预览失败，请核对输入并重试。':'无法确认是否保存，请关闭并刷新题库核对。');
    }
    if(data.errors.length) return setErrors(data.errors);
    if(data.valid_count!==items.length || data.items.length!==(previewOnly?0:items.length) ||
      data.items.some(row=>row.project_id!==project.project_id || row.status!=='pending_review')){
      return setProblem('导入回执不匹配，请刷新题库核对。');
    }
    if(previewOnly) setPreview(items);
    else onSaved(data.items.length);
  }

  return <><AccessibleModal open title={batch?'批量导入题目':'新增评测题'} maxWidthClass="max-w-2xl"
    onClose={exit.dismiss}>
    <section onChange={()=>{if(!batch)setDirty(true);}} className="space-y-3 text-sm [overflow-wrap:anywhere]">
      {batch?<fieldset disabled={busy} className="min-w-0 space-y-3">
        <Notice>上传或粘贴脱敏的 UTF-8 JSON 数组，每次 1–100 题，最多 1 MiB。成功读取文件后会替换输入。任一行有误则整批不写入。</Notice>
        <details>
          <summary className="cursor-pointer text-[var(--accent)]">查看题目格式</summary>
          <pre className="mt-2 whitespace-pre-wrap rounded-lg bg-[var(--rail)] p-3 text-[13px]">{JSON.stringify([{
            question:'有效订单如何定义',expected_answer:'已支付订单',references:['concept:orders'],clarifications:[],
            ...(warehouse && {dialect:'Doris',gold_sql:'SELECT amount FROM orders',comparison:{ordered:false,tolerance:0,columns:['amount']}}),
          }],null,2)}</pre>
        </details>
        <label className="block">上传题目文件<input className="mt-1 block w-full" type="file" accept=".json,application/json"
          onChange={e=>{
            const file=e.target.files?.[0];
            e.target.value='';
            if(file) loadFile(file);
          }}/></label>
        <TextareaField id="case-json" label="题目 JSON 数组" mono value={text} rows={7} spellCheck={false} autoComplete="off"
          onValue={value=>{reset();setText(value);}}/>
        <div className="flex flex-wrap justify-end gap-2">
          <Button disabled={!text.trim()} onClick={check}>预览导入</Button>
          <Button variant="primary" disabled={!preview} onClick={()=>preview && void submit(preview)}>确认导入</Button>
        </div>
        {preview && <Panel variant="subtle" className="space-y-2">
          <p role="status">可导入 {preview.length} 题，确认后进入待审列表。</p>
          <ol className="max-h-48 list-decimal overflow-y-auto pl-6">{preview.map((row,i)=><li key={i}>{row.question}</li>)}</ol>
        </Panel>}
      </fieldset>:<GoldForm disabled={busy} warehouse={warehouse} onSave={gold=>void submit([gold])}/>}
      {busy && <p role="status">正在处理…</p>}
      {problem && <Notice tone="danger">{problem}{requestId && ' request_id: '+requestId}</Notice>}
      {!!errors.length && <Notice tone="danger">
        <p>未写入题库，请修正以下内容。{requestId && ' request_id: '+requestId}</p>
        {errors.map((err,i)=><p key={i}>第 {err.row} 行 · {err.message}</p>)}
      </Notice>}
    </section>
  </AccessibleModal>{exit.confirmation}</>;
}
