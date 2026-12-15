import {useEffect,useRef} from 'react';
import {choiceEvidence,isPaused,type Turn} from '../lib/chatRun';
import {useChatSessions} from './ChatSessions';

const choiceStyle='w-full rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 text-left enabled:hover:bg-[var(--hover)] aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)]';

export function ClarificationCard({turn}:{turn:Turn}){
  const {current,pending,runs}=useChatSessions();
  const choice=turn.clarification;
  const planTitle=useRef<HTMLParagraphElement>(null);
  const selecting=useRef(false);
  useEffect(()=>{
    if(!selecting.current || runs.clarifying) return;
    selecting.current=false;
    if(document.activeElement===document.body || document.activeElement?.matches('button:disabled')){
      planTitle.current?.focus();
    }
  },[runs.clarifying,choice?.revision]);
  if(!choice) return isPaused(turn)?<p role="alert">澄清选项不完整，请停止本轮或重新打开会话。</p>:null;
  const editable=isPaused(turn) && current?.lifecycle==='active';
  const disabled=pending || runs.clarifying || runs.stopping || runs.blocked;
  const selected=choice.options.find(option=>option.key===choice.selected_option_key);
  return <section className="space-y-3 rounded-2xl border border-[var(--line)] p-3">
    <h3 className="font-semibold">{choice.question}</h3>
    <p className="text-[var(--muted)]">仅本轮生效 · 发布版本 {turn.release}</p>
    <div className="grid gap-3 sm:grid-cols-2">
      {choice.options.map(option=>{
        const source=choiceEvidence(turn,option.evidence_ref);
        const checked=option===selected;
        return <div key={option.key} className="min-w-0 space-y-2">
          <button className={choiceStyle} type="button" aria-pressed={checked}
            disabled={!editable || disabled || checked || !source}
            onClick={()=>{
              selecting.current=true;
              if(current) void runs.clarify(current.session_id,option.key);
            }}>
            <strong>{option.title}</strong>{checked && ' · 已选'}
            {option.badge && <span className="ml-2 text-[var(--accent)]">{option.badge}</span>}
            <span className="mt-1 block">{option.description}</span>
          </button>
          {source?<details className="px-1">
            <summary className="cursor-pointer text-[var(--accent)]">查看{option.title}依据</summary>
            <p>{[source.ref,source.release_id,typeof source.version_id==='string'?source.version_id:null].filter(Boolean).join(' · ')}</p>
            <blockquote className="whitespace-pre-wrap">{source.excerpt}</blockquote>
          </details>:<p>未匹配本轮引用，无法选择。</p>}
        </div>;
      })}
    </div>
    {turn.plan && <div className="space-y-2 rounded-xl bg-[var(--tint)] p-3">
      <p ref={planTitle} tabIndex={-1} className="font-semibold">本轮方案 · {selected?.title}</p>
      <p className="whitespace-pre-wrap">{turn.plan.summary}</p>
      {!turn.plan.canGenerateSql && <p>仅解释口径，不生成 SQL。</p>}
      {editable && <>
        <p>可直接改选其他口径，新方案将替换旧方案。继续回答不会执行取数。</p>
        <button className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50"
          disabled={disabled || !choiceEvidence(turn,selected?.evidence_ref)}
          onClick={()=>current && void runs.clarify(current.session_id)}>继续回答</button>
      </>}
    </div>}
    {editable && !turn.plan && <p>请选择口径以预览方案。</p>}
    {editable && runs.clarifying && <p role="status">正在更新本轮口径…</p>}
  </section>;
}
