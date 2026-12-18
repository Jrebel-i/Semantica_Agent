import { useState } from 'react';
import type { PersonalModels } from './usePersonalModels';

const button = 'rounded-lg border border-[var(--line)] px-3 py-2 hover:bg-[var(--hover)] disabled:opacity-50';
const control = 'min-w-0 rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-3 py-2';

export function ModelFeedback({ models }: { models: PersonalModels }) {
  if (models.pending) {
    return <p role="status">{{ read: '正在读取模型偏好…', save: '正在保存…', sync: '正在同步模型…' }[models.pending]}</p>;
  }
  if (!models.error) return null;
  return (
    <div role="alert" className="flex items-center gap-2 text-amber-800 dark:text-amber-200">
      <span>{models.error}</span>
      {models.retry && <button type="button" onClick={models.retry} className={button}>重试</button>}
    </div>
  );
}

export function PersonalModelsPanel({ models, initialAgent, onBind }: {
  models: PersonalModels;
  initialAgent?: string;
  onBind: () => void;
}) {
  const [agentId, setAgentId] = useState(initialAgent);
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState('all');
  const { pool, pending, save } = models;
  const runner = pool?.runners.find((item) => item.agent_id === agentId) ?? pool?.runners[0];
  const selected = new Set(runner?.selected_model_ids);
  const saved = runner?.model_ids ?? [...selected];
  const unavailable = saved.length - selected.size;
  const items = runner?.models.filter(({ model_id, vision_supported }) =>
    (filter === 'all' || (filter === 'vision' ? vision_supported : selected.has(model_id))) &&
    model_id.toLowerCase().includes(query.trim().toLowerCase()),
  );

  return (
    <section className="space-y-4 text-[14px]">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-[17px] font-semibold">模型偏好</h2>
          <p className="mt-1 text-[var(--muted)]">同步个人目录后按 Agent 筛选兼容模型。勾选自动保存，仅影响个人问数。</p>
        </div>
        {pool?.bound ? (
          <button type="button" className={button} disabled={!!pending} onClick={models.sync}>同步模型</button>
        ) : pool && <button type="button" className={button} onClick={onBind}>绑定对话凭据</button>}
      </div>
      <ModelFeedback models={models} />
      {pool?.bound && !runner && <p>暂无可用运行器，请联系平台管理员。</p>}
      {pool?.bound && runner && (
        <>
          <div className="flex flex-wrap gap-2" role="group" aria-label="运行器">
            {pool.runners.map((item) => (
              <button key={item.agent_id} type="button" aria-pressed={item === runner}
                className={button + ' max-w-full break-all aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)]'}
                onClick={() => { setAgentId(item.agent_id); setFilter('all'); setQuery(''); }}>{item.display_name}</button>
            ))}
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h3 className="text-[15px] font-semibold">
                {{ inherit: '跟随平台默认', custom: '自定义模型', empty: '已清空选择' }[runner.mode]}
              </h3>
              <p className="text-[13px] text-[var(--muted)]">
                {selected.size ? `已选 ${selected.size} 个模型` : '当前运行器无法发送消息，请选择可用模型或恢复默认。'}
              </p>
            </div>
            {unavailable > 0 && <p className="text-[13px] text-[var(--muted)]">
              已保留 {unavailable} 个暂不可用的选择，恢复授权后生效。
            </p>}
            <div className="flex gap-2">
              {runner.mode !== 'empty' && <button type="button" disabled={!!pending} className={button}
                onClick={() => save(runner.agent_id, [])}>清空选择</button>}
              {runner.mode !== 'inherit' && <button type="button" disabled={!!pending} className={button}
                onClick={() => save(runner.agent_id, null)}>恢复默认</button>}
            </div>
          </div>
          <div className="flex gap-2">
            <input type="search" aria-label="搜索模型" placeholder="搜索模型名称" className={control + ' flex-1'}
              value={query} onChange={(event) => setQuery(event.target.value)} />
            <select aria-label="筛选模型" className={control} value={filter} onChange={(event) => setFilter(event.target.value)}>
              <option value="all">全部模型</option>
              <option value="selected">已选模型</option>
              <option value="vision">支持图片</option>
            </select>
          </div>
          <div className="divide-y divide-[var(--line)] rounded-xl border border-[var(--line)] bg-[var(--sheet)]">
            {items?.length ? items.map(({ model_id, vision_supported, thinking_levels }) => (
              <label key={model_id} className="flex items-center gap-3 px-4 py-3">
                <input type="checkbox" aria-label={model_id} value={model_id} checked={selected.has(model_id)} disabled={!!pending}
                  className="accent-[var(--primary)]" onChange={(event) => {
                    const ids = event.target.checked ? [...saved, model_id] : saved.filter((id) => id !== model_id);
                    void save(runner.agent_id, ids);
                  }} />
                <span className="min-w-0 break-all text-[15px] font-medium">{model_id}
                  <span className="block text-[13px] font-normal text-[var(--muted)]">
                    {vision_supported ? '支持图片' : '纯文本'} · {thinking_levels.join(' / ') || '标准推理'}
                  </span>
                </span>
              </label>
            )) : <p className="p-4 text-[var(--muted)]">{runner.models.length
              ? '没有匹配的模型，请调整搜索或筛选条件。' : '暂无兼容的授权模型，请同步模型或联系管理员。'}</p>}
          </div>
        </>
      )}
    </section>
  );
}
