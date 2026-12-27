import {useEffect, useRef, useState} from 'react';
import {apiRequest, RequestGenerationGuard} from '../lib/apiClient';
import {type Clarification, isClarification} from '../lib/chatRun';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';

import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';

export function ClarificationCard({ item, busy, choose, onConfirmed }: {
  item: Clarification;
  busy: boolean;
  choose: (key: string) => void;
  onConfirmed?: (node: HTMLParagraphElement) => void;
}) {
  const selected = item.options.find(option => option.key === item.selected_option_key);
  return <Panel title={item.question} className="space-y-3" description="仅确认业务口径，不授权执行。">
    {selected && <Notice tone="success">
      <p tabIndex={-1} ref={node => { if (node) onConfirmed?.(node); }}>已确认 · {selected.title}</p>
      <p>可直接改选其他口径。改选后，旧的 SQL 校验将失效。</p>
    </Notice>}
    {item.options.map(option => <Button key={option.key} disabled={busy || selected === option}
      aria-pressed={selected === option} onClick={() => choose(option.key)}
      className="block w-full whitespace-normal p-3 text-left aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)] aria-pressed:disabled:opacity-100">
      <strong>{option.title}</strong> {option.badge && <StatusBadge tone="info">{option.badge}</StatusBadge>}
      <span className="block text-[var(--sub)]">{option.description}</span>
      <code className="text-[var(--muted)]">{option.evidence_ref}</code>
    </Button>)}
  </Panel>;
}

export function CliClarifications({projectId,openSignal,hideTrigger,onClosed}:{projectId:string;openSignal?:number;hideTrigger?:boolean;onClosed?:()=>void}){
  const {onUnauthorized}=useChatSessions();
  const requests=useRef(new RequestGenerationGuard());
  const confirmed=useRef<string|null>(null);
  const [open,setOpen]=useState(false);
  const [items,setItems]=useState<Clarification[]>([]);
  const [problem,setProblem]=useState('');
  const [busy,setBusy]=useState(false);
  useEffect(()=>{
    const guard=requests.current;
    return ()=>guard.abort();
  },[]);

  async function refresh(selection?:{item:Clarification;key:string}){
    const {signal}=requests.current.next();
    setOpen(true);
    setBusy(true);
    setProblem('');
    const suffix=selection?'/'+encodeURIComponent(selection.item.clarification_id)+'/resolve':'';
    const path='/api/v1/chat/clarifications'+suffix+'?'+new URLSearchParams({project_id:projectId});
    const result=await apiRequest<unknown>(path,{
      signal,onUnauthorized,cache:'no-store',
      ...(selection && {method:'POST',body:{selected_option_key:selection.key,expected_revision:selection.item.revision}}),
    });
    if(signal.aborted) return;
    setBusy(false);
    const data=result.data;
    if(result.ok){
      if(!selection && Array.isArray(data) && data.every(isClarification)) return setItems(data);
      if(selection && isClarification(data) && data.clarification_id===selection.item.clarification_id &&
        data.revision>selection.item.revision && data.selected_option_key===selection.key){
        confirmed.current=data.clarification_id;
        return setItems(items.map(item=>item===selection.item?data:item));
      }
    }
    setItems([]);
    if(result.httpStatus===410) setProblem('业务澄清已过期，请返回原 MCP 会话重新发起。');
    else if([401,403,404].includes(result.httpStatus)) setProblem('当前无法访问该澄清。');
    else if(result.httpStatus===409) setProblem('澄清状态已变化，请重新加载。');
    else setProblem('暂时无法确认澄清状态，请重新加载。');
  }

  function close(){
    requests.current.abort();
    confirmed.current=null;
    setOpen(false);
    setItems([]);
    onClosed?.();
  }

  const lastSignal=useRef(openSignal ?? 0);
  useEffect(()=>{
    if(openSignal && openSignal!==lastSignal.current){
      lastSignal.current=openSignal;
      void refresh();
    }
  },[openSignal]);

  return <>
    {!hideTrigger && <Button onClick={()=>void refresh()}>处理 CLI 澄清</Button>}
    <AccessibleModal open={open} title="CLI 业务澄清" description="仅确认当前项目的业务口径，不授权执行。确认后请返回原 MCP 会话继续。" onClose={close}>
      <div className="space-y-4 [overflow-wrap:anywhere]">
        {busy && <Notice>正在同步口径…</Notice>}
        {problem && <Notice tone="danger" action={<Button onClick={()=>void refresh()}>重新加载</Button>}>{problem}</Notice>}
        {!busy && !problem && !items.length && <EmptyState title="暂无待处理的 CLI 澄清。" />}
        {items.map(item => <ClarificationCard key={item.clarification_id} item={item} busy={busy}
          choose={key => void refresh({ item, key })} onConfirmed={node => {
            if (confirmed.current === item.clarification_id) {
              confirmed.current = null;
              node.focus();
            }
          }} />)}
      </div>
    </AccessibleModal>
  </>;
}
