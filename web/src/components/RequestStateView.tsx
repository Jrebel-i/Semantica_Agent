import { useState } from 'react';
import { AlertTriangle, CheckCircle2, Inbox, Loader2, Lock, ShieldAlert } from 'lucide-react';
import type { ApiResult } from '../lib/apiClient';

type Feedback = {
  code?: string;
  message?: string;
  requestId?: string | null;
  onRetry?: () => void;
  onBack?: () => void;
};

export type RequestViewState = Feedback & (
  | { kind: 'loading'; label?: string }
  | { kind: 'empty'; title: string; description: string }
  | { kind: 'filtered-empty'; onClear: () => void }
  | { kind: 'unauthorized'; onReauth?: () => void }
  | { kind: 'forbidden' }
  | { kind: 'not-ready' }
  | { kind: 'archived-readonly' }
  | { kind: 'error' }
);

export type ErrorBannerState = Extract<RequestViewState, { kind: 'error' | 'forbidden' }>;

export function toErrorState({ kind, httpStatus, code, message, requestId }: ApiResult<unknown>): ErrorBannerState {
  return { kind: kind === 'forbidden' || httpStatus === 403 ? 'forbidden' : 'error', code, message, requestId };
}

type Banner = { kind: 'ok' | 'error'; text: string };

export function usePanelFeedback() {
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<ErrorBannerState | null>(null);
  const [banner, setBanner] = useState<Banner | null>(null);
  return { loading, setLoading, loadError, setLoadError, banner, setBanner };
}

export function ActionBanner({ banner, testId, icon }: { banner: Banner | null; testId: string; icon?: boolean }) {
  if (!banner) return null;
  const error = banner.kind === 'error';
  const colors = error ? 'border-red-500/30 bg-red-500/10 text-red-900 dark:text-red-200'
    : 'border-[var(--accent)] bg-[var(--tint)] text-[var(--ink)]';
  return <div data-testid={testId} role={error ? 'alert' : 'status'}
    className={(icon ? 'flex items-center gap-2 ' : '') + 'rounded-xl border px-3.5 py-2.5 text-[13px] ' + colors}>
    {icon ? <><CheckCircle2 className="h-4 w-4 shrink-0 text-[var(--accent)]" /><span>{banner.text}</span></> : banner.text}
  </div>;
}

export type SubmissionError = Pick<ApiResult<unknown>, 'code' | 'message' | 'requestId' | 'fieldErrors'>;

export function SubmissionErrorView({ error, testId }: { error: SubmissionError; testId: string }) {
  return (
    <div role="alert" data-testid={testId} className="rounded-xl border border-red-600/35 bg-red-500/10 p-3 text-[13px]">
      <div className="font-semibold">提交未通过（{error.code}）</div>
      <p className="mt-0.5 text-[var(--muted)]">{error.message}</p>
      {error.fieldErrors.length > 0 && (
        <ul className="mt-1.5 list-disc pl-4 text-[12px] text-[var(--muted)]">
          {error.fieldErrors.map((field, i) => <li key={i}>{field.loc.join('.')}: {field.msg}</li>)}
        </ul>
      )}
      {error.requestId && (
        <div className="mt-1.5 font-mono text-[12px] text-[var(--muted)]">request_id: {error.requestId}</div>
      )}
    </div>
  );
}

const feedback = {
  loading: [Loader2, '正在加载数据…', ''],
  empty: [Inbox, '暂无数据', ''],
  'filtered-empty': [Inbox, '没有匹配结果', '请更换关键词或清除筛选条件。'],
  unauthorized: [Lock, '登录态已失效', '请重新登录后继续操作。'],
  forbidden: [ShieldAlert, '无访问权限', '请切换到获授权的入口，或联系项目管理员。'],
  'not-ready': [AlertTriangle, '暂未就绪', '请稍后重试，或联系管理员检查依赖。'],
  'archived-readonly': [Lock, '项目已归档，当前只读', '请切换项目，或联系管理员恢复并重新核对授权。'],
  error: [AlertTriangle, '请求失败', '请稍后重试。'],
} as const;

export function RequestStateView({ state }: { state: RequestViewState }) {
  const [Icon, title, hint] = feedback[state.kind];
  const loading = state.kind === 'loading';
  const empty = state.kind === 'empty';
  const alert = ['unauthorized', 'forbidden', 'error', 'not-ready'].includes(state.kind);
  const action = state.kind === 'filtered-empty' ? state.onClear : state.kind === 'unauthorized'
    ? state.onReauth : state.onRetry;
  const button = 'mt-3 rounded-lg border border-[var(--line)] px-3 py-1.5 text-[var(--accent)] hover:bg-[var(--hover)]';
  return <div role={alert ? 'alert' : 'status'} data-testid={`state-${state.kind}`}
    className="flex items-start gap-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-5 text-sm">
    <Icon size={18} className={`mt-0.5 shrink-0 ${loading ? 'animate-spin' : ''}`}
      color={state.kind === 'error' ? 'var(--danger)' : alert ? 'var(--warning)' : 'var(--accent)'} />
    <div className="min-w-0">
      <strong>{loading ? state.label ?? title : empty ? state.title : title}{state.code && `（${state.code}）`}</strong>
      {!loading && <p className="mt-1 text-[var(--muted)]">{empty ? state.description : state.message || hint}</p>}
      {state.requestId && <div className="mt-1 font-mono text-xs">request_id: {state.requestId}</div>}
      {action && <button type="button" className={button} onClick={action}>
        {state.kind === 'filtered-empty' ? '清除筛选' : state.kind === 'unauthorized' ? '清除过期态并重试' : '重试'}
      </button>}
      {state.onBack && <button type="button" className={button} onClick={state.onBack}>返回</button>}
    </div>
  </div>;
}
