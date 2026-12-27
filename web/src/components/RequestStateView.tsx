import { useState } from 'react';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { Notice } from './ui/Notice';
import { AlertTriangle, Inbox, Loader2, Lock, ShieldAlert } from 'lucide-react';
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
  return <Notice tone={banner.kind === 'error' ? 'danger' : 'success'} icon={!!icon} data-testid={testId}>
    {banner.text}
  </Notice>;
}

export type SubmissionError = Pick<ApiResult<unknown>, 'code' | 'message' | 'requestId' | 'fieldErrors'>;

export function SubmissionErrorView({ error, testId }: { error: SubmissionError; testId: string }) {
  return (
    <div role="alert" data-testid={testId} className="wb-note wb-note-bad text-[13px]">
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
  const heading = <>{loading ? state.label ?? title : empty ? state.title : title}{state.code && `（${state.code}）`}</>;
  const description = <>
    {!loading && <p>{empty ? state.description : state.message || hint}</p>}
    {state.requestId && <div className="mt-1 font-mono text-[12px]">request_id: {state.requestId}</div>}
  </>;
  const actions = (action || state.onBack) && <>
    {action && <Button size="sm" onClick={action}>
      {state.kind === 'filtered-empty' ? '清除筛选' : state.kind === 'unauthorized' ? '清除过期态并重试' : '重试'}
    </Button>}
    {state.onBack && <Button size="sm" onClick={state.onBack}>返回</Button>}
  </>;
  if (empty || state.kind === 'filtered-empty') return <div role="status" data-testid={`state-${state.kind}`}>
    <EmptyState icon={<Icon size={22} />} title={heading} description={description} action={actions} />
  </div>;
  const tone = loading ? '' : state.kind === 'error' || state.kind === 'forbidden' ? 'wb-note-bad' : 'wb-note-amber';
  return <div role={alert ? 'alert' : 'status'} data-testid={`state-${state.kind}`}
    className={`wb-note ${tone} flex items-start gap-3 text-sm`}>
    <Icon aria-hidden size={18} className={`mt-0.5 shrink-0 ${loading ? 'animate-spin text-[var(--accent)]' : ''}`} />
    <div className="min-w-0 flex-1">
      <strong>{heading}</strong>
      {loading && <div aria-hidden className="mt-2 h-1.5 w-2/3 max-w-xs animate-pulse rounded-full bg-[var(--line)]" />}
      <div className="text-[var(--sub)]">{description}</div>
      {actions && <div className="mt-3 flex flex-wrap gap-2">{actions}</div>}
    </div>
  </div>;
}
