import { useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { resolvePersonalModel, type PersonalModels } from './usePersonalModels';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { SelectField, TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';

export function ModelFeedback({ models }: { models: PersonalModels }) {
  if (models.pending) {
    return <Notice>{{ read: '正在读取模型偏好…', save: '正在保存…', sync: '正在同步模型…' }[models.pending]}</Notice>;
  }
  if (!models.error) return null;
  return <Notice tone="warning" role="alert" action={models.retry && <Button size="sm" onClick={models.retry}>重试</Button>}>
    {models.error}
  </Notice>;
}

export function PersonalModelsPanel({ models, initialAgent, onBind }: {
  models: PersonalModels;
  initialAgent?: string;
  onBind: () => void;
}) {
  const [agentId, setAgentId] = useState(initialAgent);
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState('all');
  const [previousDefault, setPreviousDefault] = useState<string>();
  const { pool, pending, save } = models;
  const runner = pool?.runners.find(item => item.agent_id === agentId) ?? pool?.runners[0];
  const selected = new Set(runner?.selected_model_ids);
  const saved = runner?.model_ids ?? [...selected];
  const unavailable = saved.length - selected.size;
  const { model } = resolvePersonalModel(models, { agent: runner?.agent_id });
  function saveSelection(ids: string[] | null) {
    if (!runner || pending) return;
    setPreviousDefault(model?.model_id);
    void save(runner.agent_id, ids);
  }
  const items = runner?.models.filter(({ model_id, vision_supported }) =>
    (filter === 'all' || (filter === 'vision' ? vision_supported : selected.has(model_id))) &&
    model_id.toLowerCase().includes(query.trim().toLowerCase()),
  );

  return <Panel title="模型偏好" className="space-y-4"
    description="按运行器选择个人问数可用的模型。勾选后自动保存，已有会话保留自己的选择。"
    actions={pool?.bound ? <Button leadingIcon={<RefreshCw size={16} />} loading={pending === 'sync'}
      disabled={!!pending} onClick={() => { setPreviousDefault(undefined); void models.sync(); }}>同步模型</Button>
      : pool && <Button variant="primary" onClick={onBind}>绑定对话凭据</Button>}>
    <ModelFeedback models={models} />
    {pool?.bound && !runner && <EmptyState title="暂无可用运行器，请联系平台管理员。" />}
    {pool?.bound && runner && <>
      <div className="flex flex-wrap gap-2" role="group" aria-label="运行器">
        {pool.runners.map(item => <Button key={item.agent_id} aria-pressed={item === runner}
          className="max-w-full whitespace-normal break-all aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)]"
          onClick={() => { setAgentId(item.agent_id); setPreviousDefault(undefined); setFilter('all'); setQuery(''); }}>{item.display_name}</Button>)}
      </div>
      <Panel variant="subtle" className="space-y-2">
        <Toolbar actions={<>
          {runner.mode !== 'empty' && <Button size="sm" disabled={!!pending} onClick={() => saveSelection([])}>清空选择</Button>}
          {runner.mode !== 'inherit' && <Button size="sm" disabled={!!pending} onClick={() => saveSelection(null)}>恢复默认</Button>}
        </>}>
          <h3 className="font-semibold">{{ inherit: '跟随平台默认', custom: '自定义模型', empty: '已清空选择' }[runner.mode]}</h3>
          <StatusBadge tone={selected.size ? 'green' : 'amber'}>已选 {selected.size} 个模型</StatusBadge>
        </Toolbar>
        <p aria-live="polite" aria-atomic="true" className="text-[13px] text-[var(--sub)]">
          {model ? `新会话默认模型 · ${model.model_id}` : '当前运行器无法发送消息，请选择可用模型或恢复默认。'}
        </p>
        {!pending && !models.error && model && previousDefault && previousDefault !== model.model_id &&
          <Notice tone="success">默认模型已从 {previousDefault} 切换为 {model.model_id}。</Notice>}
        {unavailable > 0 && <Notice tone="warning">已保留 {unavailable} 个暂不可用的选择，恢复授权后生效。</Notice>}
      </Panel>
      <div className="grid gap-3 sm:grid-cols-[1fr_12rem]">
        <TextField id="model-search" label="搜索模型" type="search" size="medium" placeholder="搜索模型名称" value={query} onValue={setQuery} />
        <SelectField id="model-filter" label="筛选模型" size="medium" value={filter} onChange={e => setFilter(e.target.value)}>
          <option value="all">全部模型</option><option value="selected">已选模型</option><option value="vision">支持图片</option>
        </SelectField>
      </div>
      <div className="divide-y divide-[var(--line)]">
        {items?.length ? items.map(({ model_id, vision_supported, thinking_levels }) => (
          <label key={model_id} className="flex cursor-pointer items-center gap-3 px-2 py-3 hover:bg-[var(--tint2)]">
            <input type="checkbox" aria-label={model_id} value={model_id} checked={selected.has(model_id)} disabled={!!pending}
              className="size-4 shrink-0 accent-[var(--primary)]" onChange={event => {
                const ids = event.target.checked ? [...saved, model_id] : saved.filter(id => id !== model_id);
                saveSelection(ids);
              }} />
            <span className="min-w-0 flex-1 font-medium">{model_id}
              <span className="block text-[13px] font-normal text-[var(--muted)]">
                {vision_supported ? '支持图片' : '纯文本'} · {thinking_levels.join(' / ') || '标准推理'}
              </span>
            </span>
            {model_id === model?.model_id && <StatusBadge tone="green">默认</StatusBadge>}
          </label>
        )) : <EmptyState title={runner.models.length ? '没有匹配的模型，请调整搜索或筛选条件。' : '暂无兼容的授权模型，请同步模型或联系管理员。'} />}
      </div>
    </>}
  </Panel>;
}
