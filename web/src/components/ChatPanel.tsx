import {CliPlans} from './CliPlans';
import {CliClarifications} from './CliClarifications';
import {OwnerShares, SharedConversation, SummaryText} from './ChatShares';
import {ChatTranscript} from './ChatTranscript';
import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import type { SessionData } from '../lib/authApi';
import type { ProjectItem } from '../lib/projectsApi';
import { canAccessView } from '../lib/rbac';
import { buildWorkbenchPath } from '../lib/routes';
import { AccessibleModal } from './AccessibleModal';
import { AskModelControls, DraftAttachments, useAskDraft } from './AskModelControls';
import { useChatSessions } from './ChatSessions';
import type { PersonalModels } from './usePersonalModels';

const control = 'min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2 disabled:opacity-50';

type ChatPanelProps = {
  project: ProjectItem;
  session: SessionData;
  models: PersonalModels;
};

export function ChatPanel(props:ChatPanelProps) {
  const {shareId} = useChatSessions();
  if (shareId===null) return <PrivateChat {...props}/>;
  if (!shareId) return <p role="alert">分享链接无效。</p>;
  return <SharedConversation id={shareId} project={props.project} models={props.models}/>;
}

function PrivateChat({project, session, models}: ChatPanelProps) {
  const chat = useChatSessions();
  const composer = useAskDraft(models);
  const {runs, attachments, current, draft, setDraft, error} = chat;
  const pending = chat.pending || attachments.busy;
  const {runner, model, level, ready} = composer;
  const [notice, setNotice] = useState('');
  const title = useRef<HTMLHeadingElement>(null);
  const rename = useRef<HTMLButtonElement>(null);
  const [dialog, setDialog] = useState<'rename'|'delete'|null>(null);
  const [name, setName] = useState('');
  const lastId = useRef(current?.session_id);
  useEffect(() => {
    if (lastId.current !== current?.session_id) {
      title.current?.focus();
      lastId.current = current?.session_id;
      setNotice('');
    }
  }, [current?.session_id]);
  const projectId = project.project_id;
  const warehouse = project.type === 'warehouse';
  const dialect = draft.dialect ?? project.default_dialect ?? 'Doris';
  const bound = session.credential_status?.litellm_sk_bound && models.pool?.bound !== false;
  const canConfigure = canAccessView(session, 'settings', projectId);
  const readOnly = project.status !== 'active' || current?.lifecycle === 'archived';
  const canSave = bound && ready && !pending && !readOnly && !runs.busy;

  const question = draft.text.trim();
  const previous = current && runs.pendingQuestion(current.session_id);
  const retrySkills = previous?.active_personal_skill_ids?.length && !composer.selected.length &&
    previous.content===question && previous.agent_runner===runner?.agent_id && previous.model_id===model?.model_id &&
    previous.thinking_level===level && previous.dialect===(warehouse?dialect:undefined) &&
    JSON.stringify(previous.attachments ?? [])===JSON.stringify(attachments.items.map(file=>file.attachment_id));
  const tooLong = Array.from(question).length>512;
  async function save(send=false,file?:File) {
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

  return <section data-testid="ask-credential-readiness"
    className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4 text-[13px] sm:p-5">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 ref={title} tabIndex={-1} className="min-w-0 break-all text-[17px] font-semibold">{current?.title ?? '新会话'}</h2>
      {project.status==='active' && <CliClarifications key={projectId} projectId={projectId}/>}
      {warehouse && project.status==='active' && <CliPlans key={'plans:'+projectId} projectId={projectId} bound={!!session.credential_status?.dtb_dev_key_bound}/>}
      {canConfigure && <Link className={control} to={buildWorkbenchPath({projectId, view:'settings'})}>问数设置</Link>}
    </div>
    {current && project.status === 'active' && (
      <div className="flex flex-wrap gap-2">
        <button ref={rename} className={control} disabled={pending || runs.busy} onClick={()=>{setName(current.title); setDialog('rename');}}>改名</button>
        <button className={control} disabled={pending || runs.busy} onClick={()=>{
          setNotice('');
          void chat.change({lifecycle:readOnly?'active':'archived'});
        }}>{readOnly?'恢复会话':'归档'}</button>
        <button className={control+' text-red-700 dark:text-red-300'} disabled={pending || runs.busy} onClick={()=>setDialog('delete')}>删除</button>
        <AccessibleModal open={dialog!==null} title={dialog==='rename'?'会话改名':'永久删除会话？'}
          onClose={()=>{if (!pending) setDialog(null);}}>
          <form className="space-y-4" onSubmit={async event=>{
            event.preventDefault();
            if (pending) return;
            const success = dialog==='rename' ? await chat.change({title:name.trim()}) : await chat.remove();
            if (success) setDialog(null);
          }}>
            {dialog==='rename' ?
              <input className={control+' w-full'} value={name} maxLength={128} aria-label="新名称"
                onChange={event=>setName(event.target.value)}/> :
              <p className="break-all">将永久删除“{current.title}”及其未发送草稿，无法恢复。</p>}
            {error && <p role="alert">{error}</p>}
            <div className="flex flex-wrap justify-end gap-2">
              <button type="button" disabled={pending} className={control} onClick={()=>setDialog(null)}>取消</button>
              <button className={control} disabled={pending || (dialog==='rename' && !name.trim())}>
                {dialog==='rename'?'保存名称':'确认永久删除'}
              </button>
            </div>
          </form>
        </AccessibleModal>
      </div>
    )}
    {readOnly ? <p>已归档，只能查看历史配置。</p> : !bound ?
      <p>请在问数设置中绑定个人模型密钥。</p> : !canConfigure ?
      <p>请联系管理员开通个人工作空间权限。</p> : null}
    {current && <p className="break-all text-[var(--muted)]">
      {[current.agent_runner, current.model_id, current.thinking_level, warehouse && current.dialect].filter(Boolean).join(' · ')}
    </p>}
    {current?.shared_summary && !runs.blocked && <div className="space-y-2"><h3>已克隆的问答摘要</h3><SummaryText summary={current.shared_summary}/></div>}
    <ChatTranscript archived={project.status!=='active'} turns={runs.turns} warehouse={warehouse} readOnly={readOnly} bound={!!session.credential_status?.dtb_dev_key_bound} />
    <OwnerShares focusSession={()=>{(rename.current ?? title.current)?.focus();}} />
    {runs.busy && !runs.active && !runs.problem && <p role="status">正在发送问题…</p>}
    {current && runs.active && <button type="button" className={control}
      disabled={runs.stopping || chat.pending} onClick={()=>void runs.stop(current.session_id)}>
      {runs.stopping?'正在停止…':'停止生成'}
    </button>}
    {runs.problem && <p role="alert">{runs.problem}</p>}
    <fieldset disabled={readOnly || pending || runs.busy} className="min-w-0" onChange={()=>setNotice('')}>
      {!current && <input className={control+' w-full'} aria-label="会话名称" placeholder="会话名称（选填）" maxLength={128}
        value={draft.title ?? ''} onChange={event=>setDraft({...draft,title:event.target.value})} />}
      {bound && canConfigure && <AskModelControls upload={file=>void save(false,file)} models={models} composer={composer} projectId={projectId} />}
      {warehouse && bound && canConfigure && <details className="my-2 text-sm">
        <summary className="cursor-pointer">另起独立物理核查</summary>
        <p className="my-2 font-medium">仅核对物理数据，未核验业务口径</p>
        <p>清空草稿后，按「独立物理核查 三段表名 列名,列名」填写并发送新问题。请列出全部使用的列。</p>
        <button type="button" className={control} disabled={!!question || !!retrySkills}
          onClick={()=>setDraft({...draft,text:'独立物理核查 '})}>填写物理表列</button>
      </details>}
      <DraftAttachments />
      {tooLong && <p role="alert">问题最多 512 个字符。</p>}
      <div className="mt-4 flex flex-wrap items-center gap-2">
        {warehouse && <select aria-label="问数方言" value={dialect} className={control}
          onChange={event=>setDraft({...draft,dialect:event.target.value==='Doris'?'Doris':'Presto'})}>
          <option>Doris</option><option>Presto</option>
        </select>}
        {bound && canConfigure && <button type="button" disabled={!canSave || !question || tooLong || composer.staleSkills || attachments.unknown}
          className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50"
          onClick={()=>void save(true)}>
          {retrySkills?'重试上次发送（含原选技能）':'发送问题'}
        </button>}
        {current && !!retrySkills && <button type="button" className={control} onClick={()=>{
          runs.forget(current.session_id);
          setDraft({...draft,skills:[]});
        }}>放弃重试</button>}
        <button type="button" data-testid="btn-ask-send" disabled={!canSave} onClick={()=>void save()}
          className={control}>
          {!bound ? '需绑定个人密钥 (412)' : current ? '保存会话设置' : '创建会话'}
        </button>
      </div>
    </fieldset>
    {chat.pending && <p role="status">正在处理会话…</p>}
    {attachments.busy && <p role="status">正在处理附件…</p>}
    {error && !dialog ? <p role="alert">{error}</p> : notice && <p role="status">{notice}</p>}
    {warehouse && <div className="flex flex-wrap gap-3 text-[var(--muted)]">
      <button data-testid="btn-ask-sql-validate" disabled={!canSave} onClick={()=>setNotice('已具备模型凭据，只有通过校验的 SQL 才会在回答中显示。')}>SQL 校验条件</button>
      <button data-testid="btn-ask-sql-execute" disabled={readOnly || !session.credential_status?.dtb_dev_key_bound} onClick={()=>setNotice('已绑定只读取数凭据。取数需要先生成并确认查询计划。')}>只读取数{session.credential_status?.dtb_dev_key_bound?'已绑定':'未绑定'}</button>
    </div>}
  </section>;
}
