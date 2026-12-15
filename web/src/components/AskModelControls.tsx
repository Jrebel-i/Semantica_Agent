import { useEffect, useState } from 'react';
import { fetchPersonalSkills, type PersonalSkillItem } from '../lib/workspaceApi';
import { useChatSessions } from './ChatSessions';
import { Link } from 'react-router-dom';
import { buildWorkbenchPath } from '../lib/routes';
import { ModelFeedback } from './PersonalModelsPanel';
import type { PersonalModels } from './usePersonalModels';

const control = 'min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2 py-1.5 disabled:opacity-60';

export function useAskDraft(models: PersonalModels) {
  const {draft, setDraft, attachments, onUnauthorized, runs} = useChatSessions();
  const [skills,setSkills] = useState<Pick<PersonalSkillItem,'name'|'skill_id'|'version'>[]>([]);
  const [skillError,setSkillError] = useState(false);
  useEffect(()=>{
    setSkillError(false);
    const controller = new AbortController();
    void fetchPersonalSkills(controller.signal).then(result=>{
      if (controller.signal.aborted) return;
      if (result.kind==='unauthorized') onUnauthorized?.(result);
      if (!result.ok || !Array.isArray(result.data?.items)) {
        setSkills([]);
        setSkillError(true);
        return;
      }
      setSkills(result.data.items
        .filter(row=>row?.enabled===true && typeof row.skill_id==='string' && typeof row.name==='string' && Number.isInteger(row.version))
        .map(({name,skill_id,version})=>({name,skill_id,version})));
    });
    return ()=>controller.abort();
  },[onUnauthorized,runs.skillRevision]);
  const selected = draft.skills ?? [];
  const staleSkills = selected.some(s=>!skills.some(row=>row.skill_id===s.skill_id && row.version===s.version));
  const runners = models.pool?.bound ? models.pool.runners : [];
  const runner = draft.agent ? runners.find((item) => item.agent_id === draft.agent) : runners[0];
  const options = runner?.models.filter((item) => runner.selected_model_ids.includes(item.model_id)) ?? [];
  const model = draft.model ? options.find((item) => item.model_id === draft.model) : options[0];
  const levels = model?.thinking_levels ?? [];
  const staleLevel = !!model && !!draft.level && !levels.includes(draft.level);
  const level = staleLevel ? undefined : draft.level ?? levels[0];
  const blockedImage = attachments.items.some(a=>a.media_type==='image/png') && !model?.vision_supported;
  const ready = !!model && !staleLevel && !blockedImage && !models.pending;

  return { skills, selected, staleSkills, skillError, draft, setDraft, runners, runner, options, model, levels, level, staleLevel, ready, blockedImage };
}

export function AskModelControls({ models, composer, projectId, upload }: {
  upload: (file:File)=>void;
  models: PersonalModels;
  composer: ReturnType<typeof useAskDraft>;
  projectId: string | null;
}) {
  const { skills, selected, staleSkills, skillError, draft, setDraft, runners, runner, options, model, levels, level, staleLevel, blockedImage } = composer;
  const {attachments} = useChatSessions();
  return (
    <div className="mt-4 space-y-3 text-[13px]">
      <textarea aria-label="问数草稿" placeholder="输入你的问题" rows={2} value={draft.text}
        className={control + ' w-full resize-y text-[15px]'}
        onChange={(event) => setDraft({ ...draft, text: event.target.value })} />
      <ModelFeedback models={models} />
      {models.pool?.bound && (
        <div className="flex flex-wrap items-center gap-2">
          {runners.length ? (
            <>
              <select aria-label="问数运行器" className={control} value={runner?.agent_id ?? ''}
                onChange={(event) => setDraft({ ...draft, agent: event.target.value, model: undefined, level: undefined })}>
                {!runner && <option value="">运行器已停用，请重选</option>}
                {runners.map((item) => <option key={item.agent_id} value={item.agent_id}>{item.display_name}</option>)}
              </select>
              <select aria-label="问数模型" className={control} disabled={!options.length} value={model?.model_id ?? ''}
                onChange={(event) => setDraft({ ...draft, model: event.target.value, level: undefined })}>
                {!model && <option value="">{draft.model ? '模型已不可用，请重选' : '未选模型'}</option>}
                {options.map(({ model_id }) => <option key={model_id} value={model_id}>{model_id}</option>)}
              </select>
              <select aria-label="思考档位" className={control} disabled={!levels.length} value={level ?? ''}
                onChange={(event) => setDraft({ ...draft, level: event.target.value })}>
                {staleLevel && <option value="" disabled>原档位已不可用，请重选</option>}
                {!staleLevel && !levels.length && <option value="">不可调整思考档位</option>}
                {levels.map((value) => <option key={value} value={value}>{value}</option>)}
              </select>
              {staleLevel && !levels.length && (
                <button type="button" className={control} onClick={() => setDraft({ ...draft, level: undefined })}>
                  改用标准推理
                </button>
              )}
              {['添加附件','添加图片'].map((label,i)=>(
                <label key={label} className={control+' cursor-pointer focus-within:ring'}>
                  {label}
                  <input className="sr-only" type="file" accept={i?'.png':'.txt,.csv,.md'}
                    disabled={!composer.ready || attachments.unknown || (i===1 && !model?.vision_supported)}
                    onChange={event=>{
                      const file = event.target.files?.[0];
                      if (file) upload(file);
                      event.target.value = '';
                    }}/>
                </label>
              ))}
            </>
          ) : <span>暂无可用运行器，请联系管理员。</span>}
          <Link className="font-medium text-[var(--accent)] underline underline-offset-4"
            to={buildWorkbenchPath({ projectId, view: 'settings' })}
            state={{ modelAgent: runner?.agent_id ?? '' }}>模型偏好</Link>
        </div>
      )}
      {runner && !model && options.length > 0 && (
        <p role="status">原模型已不可用，请重新选择问数模型。</p>
      )}
      {runner && !model && !options.length && (
        <p role="status" className="break-all">
          {runner.display_name}{runner.mode === 'empty' ? ' 已清空选择' : ' 没有可用模型'}，无法发送。请在模型偏好中选择模型或恢复默认。
        </p>
      )}
      <p className="text-[var(--muted)]">支持 UTF-8 文本（TXT、CSV、MD）和 PNG（8 位非隔行，最长边 2048 像素）。单件上限 256 KiB，每轮最多 5 件，共 512 KiB。</p>
      {skills.length>0 && <details className="rounded-lg border border-[var(--line)] p-2">
        <summary className="cursor-pointer">本轮个人技能 · 已选 {selected.length}/5</summary>
        {skills.map(({skill_id,name,version})=>{
          const checked = selected.some(s=>s.skill_id===skill_id && s.version===version);
          return <label key={skill_id} className="mt-2 flex items-center gap-2 break-all">
            <input type="checkbox" checked={checked} disabled={staleSkills || (!checked && selected.length>=5)}
              onChange={()=>setDraft({...draft,skills:checked?selected.filter(s=>s.skill_id!==skill_id):[...selected,{skill_id,version}]})}/>
            {name} v{version}
          </label>;
        })}
      </details>}
      {skillError && <p role="status">无法载入个人技能。</p>}
      {staleSkills && <p role="alert">原选技能已变更或不可用。
        <button className={control} onClick={()=>setDraft({...draft,skills:[]})}>清空技能选择</button>
      </p>}
      {blockedImage && model && <p role="alert">当前模型不支持图片，请移除图片或更换模型后再发送。</p>}
    </div>
  );
}

export function DraftAttachments() {
  const {current,attachments,runs} = useChatSessions();
  if (runs.blocked) return null;
  return <div className="mt-2 space-y-2">
      {current && attachments.items.map(file=><div key={file.attachment_id} className="flex flex-wrap items-center gap-2">
        <span className="break-all">{file.filename}</span>
        <span>{file.size_bytes} B · 待发送</span>
        <button type="button" className={control} disabled={attachments.unknown}
          onClick={()=>void attachments.remove(current.session_id,file.attachment_id)}>
          {file.media_type==='image/png'?'移除图片':'移除 '+file.filename}
        </button>
      </div>)}
      {attachments.error && <p role="alert">{attachments.error}</p>}
      {current && attachments.unknown && <button type="button" className={control} onClick={()=>attachments.load(current.session_id)}>重新加载附件</button>}
  </div>;
}
