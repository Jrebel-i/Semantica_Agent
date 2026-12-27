import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { components } from '../api/schema.generated';
import { apiRequest, querySuffix, reportUnauthorized, RequestGenerationGuard, type ApiRequestOptions, type ApiResult } from './apiClient';

type Schema = components['schemas'];
export type PolicyInput = Partial<Schema['PolicyInput']>;
export type VerifyInput = Schema['VerifyInput'];
export type Unauthorized = ApiRequestOptions['onUnauthorized'];
const root = (id: string) => `/api/v1/distillation/${encodeURIComponent(id)}`;
const governance = (id: string) => `${root(id)}/governance`;
const casePath = (id: string, caseId: string) => `${root(id)}/cases/${encodeURIComponent(caseId)}`;

const object = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v);
const idString = (v: unknown): v is string => typeof v === 'string' && !!v.trim();
const nullableId = (v: unknown) => v === null || idString(v);
const timestamp = (v: unknown) => idString(v) && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/.test(v) &&
  Number.isFinite(Date.parse(v));
const count = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0;
const counts = (row: Record<string, unknown>, keys: string[]) => keys.every(key => count(row[key]));

function policy(v: unknown): v is Schema['PolicyData'] {
  return object(v) && (v.approval_mode === 'manual_all' || v.approval_mode === 'tiered_auto') &&
    typeof v.tier0_auto_enabled === 'boolean' && typeof v.auto_alignment_enabled === 'boolean' &&
    (v.allow_mcp_knowledge_contributions === undefined || typeof v.allow_mcp_knowledge_contributions === 'boolean') &&
    (v.auto_alignment_actor_user_id == null ? !v.auto_alignment_enabled :
      idString(v.auto_alignment_actor_user_id) && v.auto_alignment_actor_user_id.length <= 64) &&
    count(v.policy_version) && v.policy_version > 0 && count(v.daily_llm_call_budget) && v.daily_llm_call_budget <= 1000000 &&
    count(v.auto_alignment_daily_cap) && v.auto_alignment_daily_cap <= 10000 &&
    (v.updated_at == null || timestamp(v.updated_at)) && (v.updated_by_user_id == null || idString(v.updated_by_user_id));
}
function domain(v: unknown): v is Schema['DomainData'] {
  return object(v) && idString(v.domain_key) && idString(v.ontology_file_path) && nullableId(v.owner_user_id) &&
    (v.description === null || typeof v.description === 'string') && nullableId(v.updated_by_user_id) && timestamp(v.updated_at);
}
function alignment(v: unknown): v is Schema['AlignmentJob'] {
  return object(v) && idString(v.job_id) && idString(v.b_version) && idString(v.state) &&
    ['pending_dispatch', 'queued', 'running', 'needs_reconcile', 'failed', 'succeeded'].includes(v.state) &&
    typeof v.partial === 'boolean' && counts(v, ['failed', 'processed', 'remaining']) &&
    (v.error_code == null || idString(v.error_code));
}
function funnel(v: unknown, days: number): v is Schema['Funnel'] {
  return object(v) && count(v.days) && v.days === days && v.days > 0 &&
    counts(v, ['total_turns', 'retrieval_hit', 'clarification_triggered', 'sql_validated', 'sql_executed',
      'corrections_submitted', 'cases_clustered', 'proposals_drafted', 'proposals_published', 'verified_resolved',
      'published_unverified_count', 'regressed_count']) &&
    typeof v.recurrence_rate === 'number' && v.recurrence_rate >= 0 && v.recurrence_rate <= 1 &&
    object(v.daily_budget) && counts(v.daily_budget, ['limit', 'used', 'inflight', 'remaining']);
}
function verification(v: unknown, caseId: string): v is Schema['Verification'] {
  return object(v) && idString(v.verification_id) && idString(v.case_id) && v.case_id === caseId &&
    nullableId(v.proposal_id) && idString(v.release_id) && idString(v.status) &&
    ['PUBLISHED_UNVERIFIED', 'VERIFIED_RESOLVED', 'REGRESSED'].includes(v.status) &&
    (v.basis === null || typeof v.basis === 'string') && count(v.recurrence_count) && timestamp(v.created_at) &&
    nullableId(v.verified_by_user_id) && (v.verified_at === null || timestamp(v.verified_at));
}
function collection<T>(v: unknown, valid: (item: unknown) => item is T, key: (item: T) => string): v is { items: T[] } {
  return object(v) && Array.isArray(v.items) && v.items.every(valid) && new Set(v.items.map(key)).size === v.items.length;
}
async function checked<T>(path: string, options: ApiRequestOptions, valid: (v: unknown) => v is T): Promise<ApiResult<T>> {
  const result = await apiRequest<unknown>(path, { ...options, cache: 'no-store', strictEnvelope: true });
  if (!result.ok) return { ...result, data: null };
  if (!valid(result.data)) return { ...result, kind: 'error', ok: false, data: null,
    code: 'INVALID_RESPONSE', message: '响应格式或关联信息异常。' };
  return { ...result, data: result.data };
}
export const getPolicy = (id: string, signal?: AbortSignal) => checked(`${governance(id)}/policy`, { signal }, policy);
export const putPolicy = (id: string, body: PolicyInput, signal?: AbortSignal) =>
  checked(`${governance(id)}/policy`, { method: 'PUT', body, signal }, (v): v is Schema['PolicyData'] =>
    policy(v) &&
    (body.approval_mode === undefined || v.approval_mode === body.approval_mode) &&
    (body.tier0_auto_enabled === undefined || v.tier0_auto_enabled === body.tier0_auto_enabled) &&
    (body.allow_mcp_knowledge_contributions === undefined || v.allow_mcp_knowledge_contributions === body.allow_mcp_knowledge_contributions) &&
    (body.daily_llm_call_budget === undefined || v.daily_llm_call_budget === body.daily_llm_call_budget) &&
    (body.auto_alignment_enabled === undefined || v.auto_alignment_enabled === body.auto_alignment_enabled) &&
    (body.auto_alignment_daily_cap === undefined || v.auto_alignment_daily_cap === body.auto_alignment_daily_cap) &&
    (body.auto_alignment_actor_user_id === undefined || (v.auto_alignment_actor_user_id ?? null) === body.auto_alignment_actor_user_id));
export const getDomains = (id: string, signal?: AbortSignal) =>
  checked(`${governance(id)}/domains`, { signal }, (v): v is Schema['Domains'] => collection(v, domain, row => row.domain_key));
export const putDomain = (id: string, key: string, body: Schema['DomainInput'], signal?: AbortSignal) =>
  checked(`${governance(id)}/domains/${encodeURIComponent(key)}`, { method: 'PUT', body, signal },
    (v): v is Schema['DomainData'] => domain(v) && v.domain_key === key && v.owner_user_id === body.owner_user_id);
export const getFunnel = (id: string, days: number, signal?: AbortSignal) =>
  checked(`${governance(id)}/funnel${querySuffix({ days })}`, { signal }, (v): v is Schema['Funnel'] => funnel(v, days));
export const getAutoAlignment = (id: string, signal?: AbortSignal) =>
  checked(`${governance(id)}/auto-alignment`, { signal }, (v): v is Schema['AlignmentJob'] | null => v === null || alignment(v));
export const triggerAutoAlignment = (id: string, signal?: AbortSignal) =>
  checked(`${governance(id)}/auto-alignment/trigger`, { method: 'POST', signal }, alignment);
export const getVerifications = (id: string, caseId: string, signal?: AbortSignal) =>
  checked(`${casePath(id, caseId)}/verifications`, { signal }, (v): v is Schema['History'] =>
    collection(v, (item): item is Schema['Verification'] => verification(item, caseId), row => row.verification_id));
export const verifyCase = (id: string, caseId: string, body: VerifyInput, signal?: AbortSignal, proposalId?: string | null) =>
  checked(`${casePath(id, caseId)}/verify`, { method: 'POST', body, signal }, (v): v is Schema['Verification'] =>
    verification(v, caseId) && v.release_id === body.release_id && v.status === body.outcome &&
    (proposalId == null || v.proposal_id === proposalId));

function describe(result: ApiResult<unknown>) {
  const reason = result.code === 'AUTO_ALIGNMENT_DAILY_CAP' ? '今日自动对齐次数已达上限，请明日再试。'
    : result.code === 'AUTO_ALIGNMENT_POLICY_BLOCKED' ? '请刷新策略，核对自动对齐开关、额度和执行人授权。'
    : result.httpStatus === 403 ? '权限不足，请检查项目权限及执行人授权。'
    : result.httpStatus === 409 ? '操作冲突，请刷新并核对最新状态及发布版本。' : '请重新读取并核对服务端状态。';
  return `${result.message} ${reason}（${result.code}，request_id ${result.requestId || '未返回'}）`;
}

const TARGET_USER_FORBIDDEN_CODES = new Set(['DOMAIN_OWNER_INVALID', 'AUTO_ALIGNMENT_ACTOR_REVOKED']);
type Request<T> = (signal: AbortSignal) => Promise<ApiResult<T>>;
// The owner is keyed by resource. Failed reads invalidate write access even when a previous value is visible.
export function useGovernanceRequest<T>(read: Request<T>, onUnauthorized?: Unauthorized,
  { pending = '', revision, onDenied }: { pending?: string; revision?: string; onDenied?: (result: ApiResult<unknown>) => void } = {}) {
  const [guard] = useState(() => new RequestGenerationGuard());
  const writing = useRef(false);
  const [data, setData] = useState<T | null>();
  const [busy, setBusy] = useState(true);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState('');
  const [uncertain, setUncertain] = useState(pending);
  const [requestId, setRequestId] = useState<string | null>(null);
  const callbacks = useRef({ read, onUnauthorized, onDenied });
  useLayoutEffect(() => { callbacks.current = { read, onUnauthorized, onDenied }; });
  const denied = useCallback((result: ApiResult<unknown>, allowTargetUser403 = false) => {
    if (
      callbacks.current.onDenied &&
      (result.httpStatus === 401 ||
        (result.httpStatus === 403 && !(allowTargetUser403 && TARGET_USER_FORBIDDEN_CODES.has(result.code))))
    ) {
      setData(undefined);
      setReady(false);
      callbacks.current.onDenied(result);
      return true;
    }
    return reportUnauthorized(result, callbacks.current.onUnauthorized);
  }, []);
  useLayoutEffect(() => () => guard.abort(), [guard]);
  const refresh = useCallback(async () => {
    if (writing.current) return;
    const { signal, generation } = guard.next();
    setReady(false);
    setBusy(true);
    setError('');
    const result = await callbacks.current.read(signal);
    if (!guard.isCurrent(generation)) return;
    setBusy(false);
    if (result.aborted || denied(result, false)) return;
    if (!result.ok) return setError(describe(result));
    setRequestId(result.requestId);
    setData(result.data);
    setReady(true);
  }, [guard, denied]);
  useEffect(() => { void refresh(); }, [refresh, revision]);
  const locked = busy || !ready || !!uncertain;
  async function write<R>(request: Request<R>, merge: (value: R) => T) {
    if (writing.current || locked) return;
    writing.current = true;
    const { signal, generation } = guard.next();
    setBusy(true);
    setError('');
    const result = await request(signal);
    if (!guard.isCurrent(generation)) return;
    writing.current = false;
    if (!result.aborted && !result.ok && (result.httpStatus === 0 || result.httpStatus >= 500 ||
      (result.httpStatus >= 200 && result.httpStatus < 300))) {
      setUncertain(describe(result));
      await refresh();
      return;
    }
    setBusy(false);
    if (result.aborted || denied(result, true)) return;
    if (!result.ok || result.data == null) return setError(describe(result));
    setRequestId(result.requestId);
    setData(merge(result.data));
    return result.data;
  }
  return { data, ready, busy, locked, error, uncertain, requestId, write, refresh, confirm: () => { if (ready && !busy) setUncertain(''); } };
}
