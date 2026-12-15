import { useChatSessions } from './ChatSessions';
import { Link } from 'react-router-dom';
import { buildWorkbenchPath } from '../lib/routes';
import { ModelFeedback } from './PersonalModelsPanel';
import type { PersonalModels } from './usePersonalModels';

const control = 'min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2 py-1.5 disabled:opacity-60';

export function useAskDraft(models: PersonalModels) {
  const {draft, setDraft} = useChatSessions();
  const runners = models.pool?.bound ? models.pool.runners : [];
  const runner = draft.agent ? runners.find((item) => item.agent_id === draft.agent) : runners[0];
  const options = runner?.models.filter((item) => runner.selected_model_ids.includes(item.model_id)) ?? [];
  const model = draft.model ? options.find((item) => item.model_id === draft.model) : options[0];
  const levels = model?.thinking_levels ?? [];
  const staleLevel = !!model && !!draft.level && !levels.includes(draft.level);
  const level = staleLevel ? undefined : draft.level ?? levels[0];
  const blockedImage = !!draft.image && !model?.vision_supported;
  const ready = !!model && !staleLevel && !blockedImage && !models.pending;

  return { draft, setDraft, runners, runner, options, model, levels, level, staleLevel, ready, blockedImage };
}

export function AskModelControls({ models, composer, projectId }: {
  models: PersonalModels;
  composer: ReturnType<typeof useAskDraft>;
  projectId: string | null;
}) {
  const { draft, setDraft, runners, runner, options, model, levels, level, staleLevel, blockedImage } = composer;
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
              <label className={control + ' cursor-pointer focus-within:ring ' + (model?.vision_supported ? '' : 'opacity-50')}>
                添加图片
                <input className="sr-only" type="file" accept="image/*" disabled={!model?.vision_supported}
                  onChange={(event) => {
                    const image = event.target.files?.[0];
                    if (image?.type.startsWith('image/')) setDraft({ ...draft, image });
                    event.target.value = '';
                  }} />
              </label>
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
      {draft.image && (
        <div className="flex flex-wrap items-center gap-2">
          <span className="break-all">{draft.image.name}</span>
          <button type="button" className={control} onClick={() => setDraft({ ...draft, image: undefined })}>移除图片</button>
          {blockedImage && model && <span role="alert">当前模型不支持图片，请移除图片或更换模型后再发送。</span>}
        </div>
      )}
    </div>
  );
}
