import { ArrowUp, BookOpen, FileText, Search, Table2, TrendingUp } from 'lucide-react';
import {CliPlans} from './CliPlans';
import {CliClarifications} from './CliClarifications';
import {SharedConversation, SummaryText} from './ChatShares';
import { useCorrectionReceipts } from './ChatCorrectionReceipts';
import {ChatTranscript, EvidenceDrawer} from './ChatTranscript';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import type { SessionData } from '../lib/authApi';
import type { ProjectItem } from '../lib/projectsApi';
import { canAccessView } from '../lib/rbac';
import { buildWorkbenchPath } from '../lib/routes';
import { AccessibleModal } from './AccessibleModal';
import { AskModelControls, ModelChoices, SkillControls, useAskDraft } from './AskModelControls';
import { useChatSessions } from './ChatSessions';
import type { PersonalModels } from './usePersonalModels';

import { ChatSessionDialog } from './ChatSessionDialog';
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { Toolbar } from './ui/Toolbar';
import { StatusBadge } from './ui/StatusBadge';
import { SelectField, TextField } from './ui/FormControls';

type ChatPanelProps = {
  project: ProjectItem;
  session: SessionData;
  models: PersonalModels;
};

export function ChatPanel(props:ChatPanelProps) {
  const {shareId} = useChatSessions();
  if (shareId===null) return <PrivateChat {...props}/>;
  if (!shareId) return <Notice tone="danger">分享链接无效。</Notice>;
  return <SharedConversation id={shareId} project={props.project} models={props.models}/>;
}

function PrivateChat({project, session, models}: ChatPanelProps) {
  const chat = useChatSessions();
  const receipts = useCorrectionReceipts();
  const projectId = project.project_id;
  const canConfigure = canAccessView(session, 'settings', projectId);
  const composer = useAskDraft(models, canConfigure);
  const {runs, attachments, current, draft, setDraft, error, evidence, setEvidence} = chat;
  const showEvidence = useCallback((runId:string, trigger:HTMLButtonElement) => setEvidence({runId,trigger}), [setEvidence]);
  const pending = chat.pending || chat.rowTarget===current?.session_id || attachments.busy;
  const {runner, model, level, ready} = composer;
  const [notice, setNotice] = useState('');
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const settingsBtnRef = useRef<HTMLButtonElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const turn = runs.turns.find(t=>t.run_id===evidence?.runId);
  const [dialog, setDialog] = useState<'rename'|'delete'|null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [cliClarifySignal, setCliClarifySignal] = useState(0);
  const [cliPlansSignal, setCliPlansSignal] = useState(0);
  const location = useLocation();
  const lastId = useRef(current?.session_id);
  useEffect(() => {
    if (location.state?.focusSkill) setSettingsOpen(true);
  }, [location.key, location.state?.focusSkill]);
  useEffect(() => {
    if (lastId.current !== current?.session_id) {
      lastId.current = current?.session_id;
      setDialog(null);
      setSettingsOpen(false);
      title.current?.focus();
      setNotice('');
    }
  }, [current?.session_id]);
  const threadEnd = useRef<HTMLDivElement>(null);
  useEffect(()=>{
    if (!draft.source) return;
    threadEnd.current?.scrollIntoView?.({block:'end'});
    inputRef.current?.focus();
  },[draft.source]);
  const savedRunner = models.pool?.runners.find(item => item.agent_id === current?.agent_runner);
  const warehouse = project.type === 'warehouse';
  const dialect = draft.dialect ?? project.default_dialect ?? 'Doris';
  const bound = !!session.credential_status?.litellm_sk_bound && models.pool?.bound !== false;
  const readOnly = project.status !== 'active' || current?.lifecycle === 'archived';
  const disabled = readOnly || pending || runs.busy || !canConfigure;
  const canSave = bound && canConfigure && ready && !pending && !readOnly && !runs.busy && !chat.writeCheck;
  const writeFeedback = <>
    {error && <Notice tone="danger">{error}</Notice>}
    {chat.writeCheck && <Button onClick={chat.verifyWrite}>
      {chat.writeCheck.verified ? '已核实，允许重新提交' : '重新回读会话'}
    </Button>}
  </>;

  const question = draft.text.trim();
  const previous = current && runs.pendingQuestion(current.session_id);
  const retrySkills = previous?.active_personal_skill_ids?.length && !composer.selected.length &&
    previous.content===question && previous.agent_runner===runner?.agent_id && previous.model_id===model?.model_id &&
    previous.thinking_level===level && previous.dialect===(warehouse?dialect:undefined) &&
    JSON.stringify(previous.attachments ?? [])===JSON.stringify(attachments.items.map(file=>file.attachment_id));
  const length = Array.from(question).length;
  const tooLong = length>512;
  const canSend = canSave && !!question && !tooLong && !composer.staleSkills && !attachments.unknown;
  async function save(send=false,file?:File) {
    if (send && !canSend) return;
    if (!canSave || !runner || !model) return;
    if (file && !attachments.validate(file,!!model.vision_supported)) return;
    const configuration = {
      agent_runner: runner.agent_id, model_id: model.model_id, thinking_level: level,
      ...(warehouse && {dialect}),
    };
    setNotice('');
    const selected = current ?? await chat.create({
      project_id: projectId, title: draft.title?.trim() || '新会话', ...configuration,
    });
    if (!selected) return;
    if (file) {
      await attachments.upload(selected.session_id,file);
      return;
    }
    if (send) {
      const accepted = ()=>{
        attachments.clear();
        setDraft({...draft,text:'',skills:[]},selected.session_id);
      };
      if (retrySkills) {
        runs.retry(selected.session_id,accepted);
        return;
      }
      setDraft({...draft,skills:[]},selected.session_id);
      runs.send(selected.session_id,{
        ...configuration,content:question,
        ...(attachments.items.length && {attachments:attachments.items.map(file=>file.attachment_id)}),
        ...(composer.selected.length && {
          active_personal_skill_ids:composer.selected.map(skill=>skill.skill_id),
          active_personal_skill_versions:Object.fromEntries(composer.selected.map(s=>[s.skill_id,s.version])),
        }),
      },accepted);
      return;
    }
    const success = !current || await chat.change({configuration});
    if (success) setNotice('会话设置已保存，草稿仍留在本页。');
  }

  const sendLabel = retrySkills ? '重试上次发送（含原选技能）' : '发送问题';
  const settings = buildWorkbenchPath({projectId, view:'settings'});
  const isWelcome = !readOnly && (!current || (!runs.turns.length && !runs.busy && !current.shared_summary));

  return <div className="ask-layout">
    <section data-testid="ask-credential-readiness" className="ask-canvas mx-auto w-full min-w-0 max-w-4xl text-sm [overflow-wrap:anywhere]">
    <h2 ref={title} tabIndex={-1} className="sr-only">{current?.title ?? '新会话'}</h2>
    <div className="ask-thread space-y-6">
    {current && <Toolbar className="border-b border-[var(--line)] pb-2 text-sm text-[var(--muted)]"
      actions={project.status==='active' && <>
        <Button size="sm" variant="ghost" disabled={pending || runs.busy || readOnly} onClick={()=>setDialog('rename')}>改名</Button>
        <Button size="sm" variant="ghost" disabled={pending || runs.busy || !!chat.writeCheck} onClick={()=>{
          setNotice('');
          void chat.change({lifecycle:readOnly?'active':'archived'});
        }}>{readOnly?'恢复会话':'归档'}</Button>
        <Button size="sm" variant="danger" disabled={pending || runs.busy} onClick={()=>setDialog('delete')}>删除</Button>
        {dialog && <ChatSessionDialog action={dialog} title={current.title} pending={pending} blocked={!!chat.writeCheck}
          close={()=>setDialog(null)} feedback={writeFeedback}
          submit={async name=>!!(dialog==='rename' ? await chat.change({title:name}) : await chat.remove())}/>}
      </>}>
      <p className="min-w-0 truncate">{[savedRunner?.display_name, current.model_id, current.thinking_level, warehouse && current.dialect].filter(Boolean).join(' · ')}</p>
    </Toolbar>}
    {readOnly && <Notice>已归档，只能查看历史配置。</Notice>}
    {current?.shared_summary && !runs.blocked && <div className="space-y-2"><h3>已克隆的问答摘要</h3><SummaryText summary={current.shared_summary}/></div>}
    <ChatTranscript key={current?.session_id} projectId={projectId} receipts={receipts} showEvidence={showEvidence} archived={project.status!=='active'} turns={runs.turns} live={runs.live} warehouse={warehouse} readOnly={readOnly} bound={!!session.credential_status?.dtb_dev_key_bound} />
    {runs.busy && !runs.active && !runs.problem && <p role="status">正在发送问题…</p>}
    {current && runs.active && <Button loading={runs.stopping}
      disabled={chat.pending} onClick={()=>void runs.stop(current.session_id)}>
      {runs.stopping?'正在停止…':'停止生成'}
    </Button>}
    {runs.problem && <Notice tone="danger">{runs.problem}</Notice>}
    {receipts.error && <Notice tone="warning" action={<Button size="sm" onClick={receipts.refresh}>重试加载回执</Button>}>{receipts.error}</Notice>}
    {draft.source && <div ref={threadEnd}/>}
    </div>
    <div className={isWelcome ? 'ask-home' : 'ask-dock'}>
      {isWelcome && <Welcome project={project} />}
      <div className="wb-composer min-w-0 space-y-2 border-[var(--control-border)] bg-[var(--sheet)] p-3 focus-within:ring-2 focus-within:ring-[var(--focus-ring)] sm:p-4" onChange={()=>setNotice('')}>
        {draft.source && <p className="mb-2 w-fit rounded-lg bg-[var(--tint)] px-2 py-1 text-xs text-[var(--accent)]">
          来自第 {draft.source.round} 轮 · 原 {draft.source.release ?? '版本未知'}
        </p>}
        <AskModelControls inputRef={inputRef} settingsBtnRef={settingsBtnRef} bound={bound} showFeedback={bound && canConfigure && project.status === 'active'} canSend={canSend} canUpload={canSave} onSend={()=>void save(true)}
          upload={file=>void save(false,file)} models={models} composer={composer} projectId={projectId} disabled={disabled} settingsOpen={settingsOpen}
          onOpenSettings={()=>setSettingsOpen(true)} settingsIndicator={composer.selected.length > 0 || composer.staleSkills || composer.incompatibleSkills || !!retrySkills}
          sendAction={
            <Button variant="primary" size="lg" disabled={!canSend} aria-label={sendLabel} title={sendLabel} onClick={()=>void save(true)}
              className="ml-auto max-w-full shrink-0 whitespace-normal rounded-full" leadingIcon={<ArrowUp size={18} aria-hidden/>}>
              {sendLabel}
            </Button>
          }>
          {warehouse && <select disabled={disabled} aria-label="问数方言" value={dialect}
            onChange={event=>setDraft({...draft,dialect:event.target.value==='Doris'?'Doris':'Presto'})}>
            <option>Doris</option><option>Presto</option>
          </select>}
        </AskModelControls>
        {tooLong ? <Notice tone="danger">问题最多 512 个字符。</Notice> : length>=450 && <p className="text-right tabular-nums text-[var(--muted)]">{length} / 512</p>}
      </div>
      {!readOnly && (!canConfigure ? <Notice tone="warning" className="mt-2">请联系管理员开通个人工作空间权限。</Notice> : !bound &&
        <Notice tone="warning" className="mt-2">尚未绑定个人模型密钥，暂无法发送问题。
          <Link className="ml-2 underline" state={{section:'credentials'}} to={settings}>前往绑定个人凭据</Link>
        </Notice>)}
      {isWelcome && <PromptExamples project={project} disabled={disabled} onPrompt={text=>{
        setNotice('');
        setDraft({...draft,text});
        inputRef.current?.focus();
      }}/>}
      {chat.pending && <p role="status">正在处理会话…</p>}
      {attachments.busy && <p role="status">正在处理附件…</p>}
      {!dialog && !settingsOpen && writeFeedback}
      {!settingsOpen && !error && notice && <Notice tone="success">{notice}</Notice>}
      {settingsOpen && <AccessibleModal open title="问数设置" maxWidthClass="max-w-2xl" onClose={()=>setSettingsOpen(false)}
        footer={<>
          <Button variant="ghost" onClick={()=>setSettingsOpen(false)}>返回问数</Button>
          <Button variant="primary" data-testid="btn-ask-send" disabled={!canSave} onClick={()=>void save()}>
            {!bound ? '需绑定个人密钥 (412)' : current ? '保存会话设置' : '创建会话'}
          </Button>
        </>}>
        <div className="space-y-5" onChange={()=>setNotice('')}>
          {!current && <TextField id="ask-title" label="会话名称" size="large" disabled={readOnly || pending || runs.busy}
            placeholder="会话名称（选填）" maxLength={128} value={draft.title ?? ''} onValue={title=>setDraft({...draft,title})}/>}
          <Panel variant="subtle" title="会话模型" badge={<StatusBadge tone={bound?'green':'amber'} dot>{bound?'模型密钥已绑定':'待绑定模型密钥'}</StatusBadge>}>
            {models.pool?.bound && composer.runners.length>0 && <div className="grid gap-3 sm:grid-cols-3">
              <ModelChoices composer={composer} disabled={disabled}/>
            </div>}
            {canConfigure && <div className="mt-3 flex flex-wrap gap-4 text-[var(--accent)] underline">
              <Link to={settings}>个人设置</Link>
              <Link to={settings} state={{modelAgent:runner?.agent_id ?? ''}}>模型偏好</Link>
            </div>}
          </Panel>
          <fieldset disabled={disabled} className="min-w-0 space-y-3">
            {canConfigure && <SkillControls composer={composer} projectId={projectId}/>}
            {warehouse && <SelectField id="ask-dialect" label="取数方言" size="medium" value={dialect}
              onChange={event=>setDraft({...draft,dialect:event.target.value==='Doris'?'Doris':'Presto'})}>
              <option>Doris</option><option>Presto</option>
            </SelectField>}
            {warehouse && <details>
              <summary className="cursor-pointer">另起独立物理核查</summary>
              <p className="my-2 font-medium">仅核对物理数据，未核验业务口径</p>
              <p>清空草稿后，按「独立物理核查 三段表名 列名,列名」填写并发送新问题。请列出全部使用的列，包括分区和筛选列。可在列名后用「；」附带分区或筛选条件。</p>
              <Button disabled={!!question || !!retrySkills}
                onClick={()=>{setDraft({...draft,text:'独立物理核查 '}); setSettingsOpen(false); requestAnimationFrame(()=>inputRef.current?.focus());}}>填写物理表列</Button>
            </details>}
            {current && !!retrySkills && <Button onClick={()=>{
              runs.forget(current.session_id);
              setDraft({...draft,skills:[]});
            }}>放弃重试</Button>}
          </fieldset>
          {warehouse && <Toolbar>
            <Button size="sm" data-testid="btn-ask-sql-validate" disabled={!canSave} onClick={()=>setNotice('已具备模型凭据，只有通过校验的 SQL 才会在回答中显示。')}>SQL 校验条件</Button>
            <Button size="sm" data-testid="btn-ask-sql-execute" disabled={readOnly || !session.credential_status?.dtb_dev_key_bound} onClick={()=>setNotice('已绑定只读取数凭据。取数需要先生成并确认查询计划。')}>只读取数{session.credential_status?.dtb_dev_key_bound?'已绑定':'未绑定'}</Button>
          </Toolbar>}
          {writeFeedback}
          {!error && notice && <Notice tone="success">{notice}</Notice>}
          {project.status==='active' && <Toolbar className="border-t border-[var(--line)] pt-4">
            <Button size="sm" onClick={()=>{setSettingsOpen(false); setCliClarifySignal(n=>n+1);}}>处理 CLI 澄清</Button>
            {warehouse && <Button size="sm" onClick={()=>{setSettingsOpen(false); setCliPlansSignal(n=>n+1);}}>确认 CLI 取数</Button>}
            {warehouse && <span className="text-xs text-[var(--muted)]">CLI / MCP 协作 · 确认后请返回原 MCP 会话执行</span>}
          </Toolbar>}
          <p className="text-sm text-[var(--muted)]">支持 UTF-8 文本（TXT、CSV、MD）和 PNG（8 位非隔行，最长边 2048 像素）。单件上限 256 KiB，每轮最多 5 件，共 512 KiB。</p>
        </div>
      </AccessibleModal>}
      {project.status==='active' && <>
        <CliClarifications key={projectId} projectId={projectId} openSignal={cliClarifySignal} hideTrigger onClosed={()=>requestAnimationFrame(()=>settingsBtnRef.current?.focus())}/>
        {warehouse && <CliPlans key={'plans:'+projectId} projectId={projectId} bound={!!session.credential_status?.dtb_dev_key_bound} openSignal={cliPlansSignal} hideTrigger/>}
      </>}
      {!settingsOpen && (composer.staleSkills || composer.incompatibleSkills || composer.skillError) && <Notice className="mt-2" tone="warning">
        {composer.skillError && <p>无法载入个人技能。</p>}
        {composer.staleSkills && <p role="alert">原选技能已变更或不可用，请打开问数设置处理。 <Button size="sm" onClick={()=>setDraft({...draft,skills:[]})}>清空技能选择</Button></p>}
        {composer.incompatibleSkills && <p role="alert">本轮技能需要完整的 UTF-8 文本，合计不超过 256 KiB，请打开问数设置处理。</p>}
      </Notice>}
      {!settingsOpen && current && !!retrySkills && <Button className="mt-2" onClick={()=>{
        runs.forget(current.session_id);
        setDraft({...draft,skills:[]});
      }}>放弃重试</Button>}

    </div>
  </section>
  {turn && <EvidenceDrawer key={turn.run_id} turn={turn} refresh={readOnly?undefined:receipts.refresh} close={()=>chat.closeEvidence()}/>}
  </div>;
}

function Welcome({ project }: { project: ProjectItem }) {
  return <div className="ask-welcome pb-6 text-center">
    <svg className="mx-auto mb-3 w-[310px] max-w-full text-[var(--accent)]" viewBox="0 0 320 112" fill="currentColor" aria-hidden="true">
      <circle cx="145" cy="53" r="25" fill="#edb36c" />
      <path d="M18 89Q44 82 69 67T124 69Q153 44 184 65L301 89Z" opacity=".14" />
      <path d="M14 89Q63 70 100 77T174 71L304 89Z" opacity=".24" />
      <g fill="none" stroke="currentColor" strokeLinecap="round">
        <path d="M20 64Q44 26 91 23" strokeDasharray="3 5" strokeWidth="1.5" />
        <path d="M12 89h296M32 94h112m9 0h119m-198 5h140m-112 5h68M81 45h25m-18-5h27m134 1h22m-12 5h27" opacity=".45" />
      </g>
      <path transform="translate(95 25) rotate(-15)" d="M0-9h6l7 6 11-1-12-14h7L38-5h12q8 0 9 4Q57 2 49 2H37L18 15h-7L24 2H8Z" />
      <g stroke="currentColor" strokeWidth="1.5" fill="var(--paper)">
        <path d="M165 89V52h82v37zM184 89V31h44v58zM188 31v-5h36v5M182 34h48M185 48h42" />
        <path d="M198 89V78a8 8 0 0 1 16 0v11Z" fill="currentColor" />
      </g>
      <text x="206" y="44" textAnchor="middle" fontSize="9" fontWeight="bold" letterSpacing="1">HOTEL</text>
      {[170,177,190,199,208,217,232,239].map(x => <path key={x} transform={`translate(${x} 55)`} d="M0 0h4v5H0zM0 8h4v5H0z" />)}
      {[55,72,155,260,276].map((x,i) => <path key={x} transform={`translate(${x} 89) scale(${i % 2 ? 1 : .7})`}
        d="M-2 0Q2-14 0-28Q5-12 2 0ZM0-27Q-10-35-16-23Q-8-28 0-27Q-11-25-9-15Q-5-23 0-27Q8-22 10-16Q12-25 0-27Q7-31 16-25Q9-37 0-27Q0-40 10-40Q0-42 0-27Q-5-40-12-36Q-4-33 0-27" />)}
    </svg>
    <h1 className="text-2xl font-bold leading-tight tracking-tight sm:text-3xl">今天想了解什么？</h1>
    <p className="mt-2 text-base leading-7 text-[var(--sub)]" title={project.name}>向<span className="mx-1 font-semibold text-[var(--accent)]">{project.name}</span>提问，{project.type === 'warehouse' ? '查数据、看口径，或了解一张表。' : '查找政策和业务知识，了解答案的依据。'}</p>
  </div>;
}

function PromptExamples({ project, disabled, onPrompt }: { project: ProjectItem; disabled: boolean; onPrompt: (text:string)=>void }) {
  const cards = project.type === 'warehouse' ? [
    ['查数据', '帮我梳理可用的数据指标和时间范围', TrendingUp], ['看口径', '解释一个业务指标的定义、口径和适用范围', BookOpen], ['找数据表', '根据我的问题推荐相关的数据表和字段', Table2],
  ] as const : [
    ['查政策', '查找与当前业务相关的政策要求和适用范围', BookOpen], ['看定义', '解释一个业务术语的定义、边界和相关概念', FileText], ['核依据', '查找一个结论对应的原文依据和发布版本', Search],
  ] as const;
  return <div className="mt-5 grid gap-3 text-left sm:grid-cols-3">
    {cards.map(([label,prompt,Icon])=><button type="button" aria-label={label} key={label} disabled={disabled}
      className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4 text-left transition duration-150 enabled:hover:border-[var(--accent)] enabled:hover:bg-[var(--tint2)] motion-safe:enabled:hover:-translate-y-0.5" onClick={()=>onPrompt(prompt)}>
      <span className="flex items-center gap-2 text-base font-semibold text-[var(--accent)]"><Icon size={18}/>{label}</span>
      <span className="mt-2 block text-sm leading-6 text-[var(--sub)]">{prompt}</span>
    </button>)}
  </div>;
}
