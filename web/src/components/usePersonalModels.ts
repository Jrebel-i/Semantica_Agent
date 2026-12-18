import { useCallback, useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import { fetchModelPool, saveModelBinding, syncModelPool, type PersonalModelPool } from '../lib/workspaceApi';

const syncWarning = '模型同步失败，保留上次可用模型列表。';
type Operation = 'read' | 'sync' | 'save';
interface Snapshot {
  scope: string | null;
  pool: PersonalModelPool | null;
  error?: string;
}

// Ask and settings share a snapshot so returning during a save cannot race a new GET.
export function usePersonalModels(
  scope: string | null,
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void,
) {
  const unauthorized = useRef(onUnauthorized);
  unauthorized.current = onUnauthorized;
  const guard = useRef(new RequestGenerationGuard());
  const [state, setState] = useState<Snapshot>({ scope: null, pool: null });
  const [pending, setPending] = useState<Operation | null>(null);
  const request = useCallback(async (operation: Operation, perform: typeof fetchModelPool) => {
    const { generation, signal } = guard.current.next();
    setPending(operation);
    let res = await perform(signal);
    if (!guard.current.isCurrent(generation) || res.aborted) return;
    const stale = operation !== 'read' && (res.httpStatus === 409 || res.httpStatus === 422);
    if (stale) {
      setState({ scope, pool: null });
      setPending('read');
      res = await fetchModelPool(signal);
    }
    if (!guard.current.isCurrent(generation) || res.aborted) return;
    setPending(null);
    if (res.kind === 'unauthorized') {
      unauthorized.current?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data && typeof res.data.bound === 'boolean' && Array.isArray(res.data.runners)) {
      // A returned catalog already reflects current grants, even when discovery failed.
      setState({ scope, pool: res.data, error: stale ? '模型配置已变化，已重新读取，请确认选择。' : undefined });
    } else if (res.kind === 'forbidden' || res.httpStatus === 412 || operation === 'read' || stale ||
        (operation === 'sync' && res.httpStatus > 0 && res.httpStatus < 500)) {
      const error = res.kind === 'forbidden' ? '无权访问模型偏好。'
        : res.httpStatus === 412 ? '请先绑定个人对话凭据。' : '模型偏好读取失败。';
      setState({ scope, pool: null, error });
    } else {
      const error = operation === 'sync' ? syncWarning : '模型偏好保存失败，请重试。';
      setState((prev) => ({ ...prev, error }));
    }
  }, [scope]);

  useEffect(() => {
    const current = guard.current;
    setState({ scope, pool: null });
    if (scope) void request('read', fetchModelPool);
    else setPending(null);
    return () => current.abort();
  }, [scope, request]);

  const pool = state.scope === scope ? state.pool : null;
  const error = scope === null ? '无权访问模型偏好。' : state.scope === scope ? state.error : undefined;
  return {
    pool,
    pending,
    error: error ?? (pool?.sync_error ? syncWarning : undefined),
    retry: scope && !pool && error ? () => request('read', fetchModelPool) : undefined,
    reload: () => request('read', fetchModelPool),
    sync: () => request('sync', syncModelPool),
    save: (agent: string, ids: string[] | null) =>
      request('save', (signal) => saveModelBinding(agent, ids, signal)),
  };
}

export type PersonalModels = ReturnType<typeof usePersonalModels>;

export function resolvePersonalModel(
  models: PersonalModels,
  draft: { agent?: string; model?: string; level?: string },
) {
  const runners = models.pool?.bound ? models.pool.runners : [];
  const runner = draft.agent ? runners.find((item) => item.agent_id === draft.agent) : runners[0];
  const selected = new Set(runner?.selected_model_ids);
  const options = runner?.models.filter(item => selected.has(item.model_id)) ?? [];
  const model = draft.model ? options.find((item) => item.model_id === draft.model) : options[0];
  const levels = model?.thinking_levels ?? [];
  const staleLevel = !!model && !!draft.level && !levels.includes(draft.level);
  const level = staleLevel ? undefined : draft.level ?? levels[0];
  return { runners, runner, options, model, levels, staleLevel, level };
}
