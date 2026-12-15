import { useState } from 'react';
import { Link } from 'react-router-dom';
import { buildWorkbenchPath } from '../lib/routes';
import { ModelFeedback } from './PersonalModelsPanel';
import type { PersonalModels } from './usePersonalModels';

const control = 'min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2 py-1.5 disabled:opacity-60';

interface Draft {
  scope: string;
  text: string;
  image?: File;
  agent?: string;
  model?: string;
  level?: string;
}

export function useAskDraft(scope: string, models: PersonalModels) {
  const [draft, setDraft] = useState<Draft>({ scope, text: '' });
  if (draft.scope !== scope) setDraft({ scope, text: '' });
  const runners = models.pool?.bound ? models.pool.runners : [];
  const runner = runners.find((item) => item.agent_id === draft.agent) ?? runners[0];
  const options = runner?.models.filter((item) => runner.selected_model_ids.includes(item.model_id)) ?? [];
  const model = options.find((item) => item.model_id === draft.model) ?? options[0];
  const levels = model?.thinking_levels ?? [];
  const level = draft.level && levels.includes(draft.level) ? draft.level : levels[0];
  const blockedImage = !!draft.image && !model?.vision_supported;
  const ready = !!model && !blockedImage && !models.pending;

  return { draft, setDraft, runners, runner, options, model, levels, level, ready, blockedImage };
}

export function AskModelControls({ models, composer, projectId }: {
  models: PersonalModels;
  composer: ReturnType<typeof useAskDraft>;
  projectId: string | null;
}) {
  const { draft, setDraft, runners, runner, options, model, levels, level, blockedImage } = composer;
  return (
    <div className="mt-4 space-y-3 text-[13px]">
      <textarea aria-label="问数草稿" placeholder="输入你的问题" rows={2} value={draft.text}
        className={control + ' w-full resize-y text-[15px]'}
        onChange={(event) => setDraft({ ...draft, text: event.target.value })} />
      <ModelFeedback models={models} />
      {models.pool?.bound && (
        <div className="flex flex-wrap items-center gap-2">
          {runner ? (
            <>
              <select aria-label="问数运行器" className={control} value={runner.agent_id}
                onChange={(event) => setDraft({ ...draft, agent: event.target.value, model: undefined, level: undefined })}>
                {runners.map((item) => <option key={item.agent_id} value={item.agent_id}>{item.display_name}</option>)}
              </select>
              <select aria-label="问数模型" className={control} disabled={!model} value={model?.model_id ?? ''}
                onChange={(event) => setDraft({ ...draft, model: event.target.value, level: undefined })}>
                {!model && <option value="">未选模型</option>}
                {options.map(({ model_id }) => <option key={model_id} value={model_id}>{model_id}</option>)}
              </select>
              <select aria-label="思考档位" className={control} disabled={!levels.length} value={level ?? ''}
                onChange={(event) => setDraft({ ...draft, level: event.target.value })}>
                {!levels.length && <option value="">不可调整思考档位</option>}
                {levels.map((value) => <option key={value} value={value}>{value}</option>)}
              </select>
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
      {runner && !model && (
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
