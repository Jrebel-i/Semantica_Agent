import {CheckCircle2, Circle} from 'lucide-react';
import {useEffect,useRef} from 'react';
import {choiceEvidence,isPaused,type Turn} from '../lib/chatRun';
import {useChatSessions} from './ChatSessions';
import {Button} from './ui/Button';
import {Notice} from './ui/Notice';
import {Panel} from './ui/Panel';
import {StatusBadge} from './ui/StatusBadge';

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
  if(!choice) return isPaused(turn)?<Notice tone="danger">澄清选项不完整，请停止本轮或重新打开会话。</Notice>:null;
  const editable=isPaused(turn) && current?.lifecycle==='active';
  const disabled=pending || runs.clarifying || runs.stopping || runs.blocked;
  const selected=choice.options.find(option=>option.key===choice.selected_option_key);
  return <Panel className="space-y-3 [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center gap-2 text-[13px] text-[var(--sub)]">
      <StatusBadge tone={selected?'green':'amber'}>{selected?'已选口径':editable?'待选择口径':'口径选项'}</StatusBadge>
      仅本轮生效 · 发布版本 {turn.release ?? '不可用'}
    </div>
    <h3 className="text-[16px] font-semibold">{choice.question}</h3>
    {editable && <p className="text-[13px] text-[var(--sub)]">{turn.plan?'点击其他口径可改选，方案将同步更新。':'请选择口径以预览方案。'}</p>}
    <div role="group" aria-label="口径规则对比" className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,15rem),1fr))] gap-3">
      {choice.options.map(option=>{
        const source=choiceEvidence(turn,option.evidence_ref);
        const checked=option===selected;
        const Indicator=checked?CheckCircle2:Circle;
        return <div key={option.key} className="flex min-w-0 flex-col gap-2">
          <Button className="flex-1 flex-col items-stretch justify-start whitespace-normal p-3 text-left disabled:opacity-100 aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)]"
            aria-pressed={checked} disabled={!editable || disabled || checked || !source}
            onClick={()=>{
              selecting.current=true;
              if(current) void runs.clarify(current.session_id,option.key);
            }}>
            <span className="flex flex-wrap items-center gap-2">
              <Indicator aria-hidden size={17} className="text-[var(--accent)]"/>
              <strong className="text-[14px]">{option.title}</strong>
              {option.badge && <span className="text-[var(--sub)]">{option.badge}</span>}
              {checked && <StatusBadge tone="green">已选</StatusBadge>}
            </span>
            <span className="font-normal leading-6 text-[var(--sub)]">{option.description}</span>
          </Button>
          {source?<details className="px-1 text-[13px] text-[var(--sub)]">
            <summary className="cursor-pointer py-1 font-medium text-[var(--accent)]">查看{option.title}依据</summary>
            <p>{[source.ref,source.release_id,typeof source.version_id==='string'?source.version_id:null].filter(Boolean).join(' · ')}</p>
            <blockquote className="mt-2 whitespace-pre-wrap border-l-2 border-[var(--accent)] pl-3">{source.excerpt}</blockquote>
          </details>:<Notice tone="warning">未匹配本轮引用，无法选择。</Notice>}
        </div>;
      })}
    </div>
    {turn.plan && <Panel variant="subtle" className="space-y-2">
      <p ref={planTitle} tabIndex={-1} className="font-semibold">本轮方案 · {selected?.title}</p>
      <p className="whitespace-pre-wrap">{turn.plan.summary}</p>
      {!turn.plan.canGenerateSql && <p>仅解释口径，不生成 SQL。</p>}
      {editable && <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-[13px] text-[var(--sub)]">确认本轮口径，继续回答不会执行取数。</p>
        <Button variant="primary" size="lg" disabled={disabled || !choiceEvidence(turn,selected?.evidence_ref)}
          onClick={()=>current && void runs.clarify(current.session_id)}>继续回答</Button>
      </div>}
    </Panel>}
    {editable && runs.clarifying && <Notice>正在更新本轮口径…</Notice>}
  </Panel>;
}
