import { Image, Paperclip, SlidersHorizontal } from 'lucide-react';
import { useEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { fetchPersonalSkills, type PersonalSkillItem } from '../lib/workspaceApi';
import { useChatSessions } from './ChatSessions';
import { Link, useLocation } from 'react-router-dom';
import { buildWorkbenchPath } from '../lib/routes';
import { ModelFeedback } from './PersonalModelsPanel';
import { resolvePersonalModel, type PersonalModels } from './usePersonalModels';

const control = 'min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2 py-1.5 disabled:opacity-60';

export function useAskDraft(models: PersonalModels, canConfigure: boolean) {
  const {draft, setDraft, attachments, onUnauthorized, runs} = useChatSessions();
  const [skills,setSkills] = useState<(Pick<PersonalSkillItem,'name'|'skill_id'|'version'|'total_size_bytes'> & {binary:boolean})[]>([]);
  const [skillError,setSkillError] = useState(false);
  useEffect(()=>{
    if (!canConfigure) return;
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
        .map(({name,skill_id,version,files,total_size_bytes}) => ({
          name, skill_id, version, total_size_bytes, binary: !!files?.some(file => !file.is_text),
        })));
    });
    return ()=>controller.abort();
  },[canConfigure,onUnauthorized,runs.skillRevision]);
  const selected = draft.skills ?? [];
  const staleSkills = selected.some(s=>!skills.some(row=>row.skill_id===s.skill_id && row.version===s.version));
  const { runners, runner, options, model, levels, staleLevel, level } = resolvePersonalModel(models, draft);
  const blockedImage = attachments.items.some(a=>a.media_type==='image/png') && !model?.vision_supported;
  const mounted = skills.filter(skill => selected.some(s => s.skill_id === skill.skill_id));
  const incompatibleSkills = mounted.some(skill => skill.binary) ||
    mounted.reduce((sum, skill) => sum + (skill.total_size_bytes ?? 0), 0) > 256 * 1024;
  const ready = !!model && !staleLevel && !blockedImage && !incompatibleSkills && !models.pending;

  return { skills, selected, staleSkills, incompatibleSkills, skillError, draft, setDraft, runners, runner, options, model, levels, level, staleLevel, ready, blockedImage };
}

type DraftProps = { composer: ReturnType<typeof useAskDraft>; projectId: string };

export function SkillControls({composer, projectId}: DraftProps) {
  const {skills, selected, staleSkills, skillError, draft, setDraft, model} = composer;
  const {attachments, pending, runs} = useChatSessions();
  const {state, key} = useLocation();
  const imported = useRef<HTMLInputElement>(null);
  const focused = useRef<string | null>(null);
  useEffect(() => {
    const input = imported.current;
    if (!input || focused.current === key || pending || attachments.busy || runs.busy) return;
    if (input.closest('fieldset:disabled')) return;
    const selector = input.closest('details');
    if (selector) selector.open = true;
    const target = input.disabled ? input.closest('label') : input;
    target?.focus();
    if (target && document.activeElement === target) focused.current = key;
  }, [key, skills, pending, attachments.busy, runs.busy]);
  return <>
      <details>
        <summary className="cursor-pointer">本轮个人技能 · 已选 {selected.length}/5</summary>
        {skills.map(({skill_id,name,version})=>{
          const pinned = selected.find(s => s.skill_id === skill_id);
          const checked = pinned?.version === version;
          return <label key={skill_id} tabIndex={-1} className="mt-2 flex items-center gap-2 break-all">
            <input ref={state?.focusSkill === skill_id ? imported : undefined} type="checkbox" checked={checked}
              disabled={!pinned && (staleSkills || selected.length >= 5)}
              onChange={() => {
                const others = selected.filter(s => s.skill_id !== skill_id);
                setDraft({...draft, skills:checked ? others : [...others,{skill_id,version}]});
              }}/>
            {name} v{version}{pinned && !checked && `（当前固定 v${pinned.version}，勾选切换）`}
          </label>;
        })}
        <Link className="mt-2 block underline" state={{skills:true}} to={buildWorkbenchPath({projectId,view:'settings'})}>导入个人技能</Link>
      </details>
      {skillError && <p role="status">无法载入个人技能。</p>}
      {staleSkills && <p role="alert">原选技能已变更或不可用。
        <button className={control} onClick={()=>setDraft({...draft,skills:[]})}>清空技能选择</button>
      </p>}
      {(staleSkills || skillError || composer.incompatibleSkills || (selected.length > 0 && !model)) && <div className="space-y-2">
        {composer.incompatibleSkills && <p role="alert">本轮技能需要完整的 UTF-8 文本，合计不超过 256 KiB。请取消勾选或重新导入。</p>}
        <Link className="underline" state={{skills:true}} to={buildWorkbenchPath({projectId,view:'settings'})}>管理个人技能与版本</Link>
      </div>}
  </>;
}

export function AskModelControls({models, composer, projectId, bound, showFeedback = bound, upload, onSend, canSend, canUpload, inputRef, settingsBtnRef, children, sendAction, disabled, settingsOpen, onOpenSettings, settingsIndicator}: DraftProps & {
  bound: boolean;
  showFeedback?: boolean;
  models: PersonalModels;
  upload: (file: File) => void;
  onSend: () => void;
  canSend: boolean;
  canUpload: boolean;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  settingsBtnRef?: RefObject<HTMLButtonElement | null>;
  children?: ReactNode;
  sendAction?: ReactNode;
  disabled: boolean;
  settingsOpen?: boolean;
  onOpenSettings?: () => void;
  settingsIndicator?: boolean;
}) {
  const {draft, setDraft, runners, runner, options, model, levels, level, staleLevel, blockedImage} = composer;
  const {attachments} = useChatSessions();
  return <>
      <textarea ref={inputRef} disabled={disabled} aria-label="问数草稿" placeholder="输入你想了解的问题…" rows={2} value={draft.text}
        className="block w-full resize-none border-0 bg-transparent text-[15px] leading-relaxed outline-none"
        onKeyDown={event => {
          if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing) return;
          event.preventDefault();
          if (canSend) onSend();
        }}
        onChange={event => setDraft({...draft, text:event.target.value})} />
      <DraftAttachments disabled={disabled} />
      <div className="composeBar mt-2 flex items-end gap-1.5 text-[var(--sub)]">
        <div className="flex shrink-0 items-center">
          {(['添加附件','添加图片'] as const).map((label,i)=>(
            <label key={label} title={label} className="wb-icon-btn cursor-pointer focus-within:ring has-[:disabled]:cursor-not-allowed has-[:disabled]:opacity-50">
              {i ? <Image size={17}/> : <Paperclip size={17}/>}
              <input aria-label={label} className="sr-only" type="file" accept={i?'.png':'.txt,.csv,.md'}
                disabled={!canUpload || attachments.unknown || (i===1 && !model?.vision_supported)}
                onChange={event=>{
                  const file = event.target.files?.[0];
                  if (file) upload(file);
                  event.target.value = '';
                }}/>
            </label>
          ))}
          <button ref={settingsBtnRef} type="button" aria-haspopup="dialog" aria-expanded={settingsOpen} aria-label="问数设置" title="问数设置"
            className="wb-icon-btn gap-1 px-2" onClick={onOpenSettings}>
            <SlidersHorizontal size={16} aria-hidden="true"/><span className="hidden sm:inline">问数设置</span>
            {settingsIndicator && <span aria-label="有待处理的问数设置" className="size-1.5 rounded-full bg-[var(--warning)]"/>}
          </button>
        </div>
        <div className="ml-auto flex min-w-0 flex-1 flex-wrap items-center justify-end gap-1">
          {models.pool?.bound === true && runners.length ? (
            <>
              <select aria-label="问数运行器" disabled={disabled} className="font-medium text-[var(--accent)]" value={runner?.agent_id ?? ''}
                onChange={(event) => setDraft({ ...draft, agent: event.target.value, model: undefined, level: undefined })}>
                {!runner && <option value="">运行器已停用，请重选</option>}
                {runners.map((item) => <option key={item.agent_id} value={item.agent_id}>{item.display_name}</option>)}
              </select>
              <select aria-label="问数模型" disabled={disabled || !options.length} value={model?.model_id ?? ''}
                onChange={(event) => setDraft({ ...draft, model: event.target.value, level: undefined })}>
                {!model && <option value="">{draft.model ? '模型已不可用，请重选' : '未选模型'}</option>}
                {options.map(({ model_id }) => <option key={model_id} value={model_id}>{model_id}</option>)}
              </select>
              <select aria-label="思考档位" disabled={disabled || !levels.length} value={level ?? ''}
                onChange={(event) => setDraft({ ...draft, level: event.target.value })}>
                {staleLevel && <option value="" disabled>原档位已不可用，请重选</option>}
                {!staleLevel && !levels.length && <option value="">不可调整思考档位</option>}
                {levels.map((value) => <option key={value} value={value}>{value}</option>)}
              </select>
              {staleLevel && !levels.length && (
                <button type="button" disabled={disabled} className={control} onClick={() => setDraft({ ...draft, level: undefined })}>
                  改用标准推理
                </button>
              )}
            </>
          ) : null}
          {models.pool?.bound === true && runners.length === 0 && <span className="min-w-0 truncate text-xs">暂无可用运行器，请联系管理员。</span>}
          {!bound && <span className="hidden min-w-0 truncate text-xs text-[var(--muted)] sm:inline" title="绑定个人密钥后可选模型">绑定个人密钥后可选模型</span>}
          {children}
        </div>
        {sendAction}
      </div>
      {showFeedback && <ModelFeedback models={models} />}
      {runner && !model && options.length > 0 && (
        <p role="status">原模型已不可用，请重新选择问数模型。</p>
      )}
      {runner && !model && !options.length && (
        <p role="status" className="break-all">
          {runner.display_name}{runner.mode === 'empty' ? ' 已清空选择' : ' 没有可用模型'}，无法发送。请在模型偏好中选择模型或恢复默认。
        </p>
      )}
      {blockedImage && <div role="alert">当前模型不支持图片，请移除图片或更换模型后再发送。
        {runner && options.some(option => option.vision_supported) ? <button type="button" className={control}
          onClick={() => setDraft({...draft, model: options.find(option => option.vision_supported)?.model_id, level: undefined})}>切换到支持图片的模型</button> :
          <Link className="underline" state={{modelAgent:runner?.agent_id ?? ''}} to={buildWorkbenchPath({projectId,view:'settings'})}>选择支持图片的模型</Link>}
      </div>}
  </>;
}

function DraftAttachments({disabled = false}: {disabled?: boolean}) {
  const {current,attachments,runs} = useChatSessions();
  if (runs.blocked || (!attachments.items.length && !attachments.error && !attachments.unknown)) return null;
  return <div className="mt-2 space-y-2">
      {current && attachments.items.map(file=><div key={file.attachment_id} className="flex flex-wrap items-center gap-2">
        <span className="break-all">{file.filename}</span>
        <span>{file.size_bytes} B · 待发送</span>
        <button type="button" className={control} disabled={disabled || attachments.unknown}
          onClick={()=>void attachments.remove(current.session_id,file.attachment_id)}>
          {file.media_type==='image/png'?'移除图片':'移除 '+file.filename}
        </button>
      </div>)}
      {attachments.error && <p role="alert">{attachments.error}</p>}
      {current && attachments.unknown && <button type="button" className={control} onClick={()=>attachments.load(current.session_id)}>重新加载附件</button>}
  </div>;
}
