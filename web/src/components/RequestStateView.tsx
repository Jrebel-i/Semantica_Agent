import { AlertTriangle, Inbox, Loader2, Lock, RefreshCw, ShieldAlert } from 'lucide-react';

export type RequestViewState =
  | { kind: 'loading'; label?: string }
  | { kind: 'empty'; title: string; description: string }
  | { kind: 'unauthorized'; code?: string; message?: string; requestId?: string | null; onReauth?: () => void }
  | { kind: 'forbidden'; code?: string; message?: string; requestId?: string | null }
  | {
      kind: 'error';
      code?: string;
      message: string;
      requestId?: string | null;
      onRetry?: () => void;
    };

export function RequestStateView({ state }: { state: RequestViewState }) {
  if (state.kind === 'loading') {
    return (
      <div
        role="status"
        data-testid="state-loading"
        className="flex items-center justify-center gap-2.5 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-8 text-[14px] text-[var(--muted)]"
      >
        <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
        <span>{state.label ?? '正在加载数据…'}</span>
      </div>
    );
  }

  if (state.kind === 'empty') {
    return (
      <div
        data-testid="state-empty"
        className="flex flex-col items-center justify-center rounded-2xl border border-dashed border-[var(--line)] bg-[var(--sheet)] px-6 py-10 text-center"
      >
        <Inbox className="h-7 w-7 text-[var(--muted)]" />
        <div className="mt-3 text-[15px] font-semibold text-[var(--ink)]">{state.title}</div>
        <p className="mt-1 max-w-md text-[13px] leading-relaxed text-[var(--muted)]">
          {state.description}
        </p>
      </div>
    );
  }

  if (state.kind === 'unauthorized') {
    return (
      <div
        role="alert"
        data-testid="state-unauthorized"
        className="rounded-2xl border border-amber-600/40 bg-amber-500/10 p-5 text-[var(--ink)]"
      >
        <div className="flex items-start gap-3">
          <Lock className="mt-0.5 h-5 w-5 shrink-0 text-amber-700 dark:text-amber-300" />
          <div className="min-w-0 flex-1">
            <div className="text-[15px] font-semibold">
              登录态已失效（{state.code ?? 'AUTH_TOKEN_EXPIRED'}）
            </div>
            <p className="mt-1 text-[13px] text-[var(--muted)]">
              {state.message || '当前会话凭证已失效，本地会话状态已清理，请重新登录后继续操作。'}
            </p>
            {state.requestId && (
              <div className="mt-2 font-mono text-[12px] text-[var(--muted)]">
                request_id: {state.requestId}
              </div>
            )}
            {state.onReauth && (
              <button
                type="button"
                onClick={state.onReauth}
                className="mt-3 rounded-[9px] bg-[var(--primary)] px-3.5 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
              >
                清除过期态并重试
              </button>
            )}
          </div>
        </div>
      </div>
    );
  }

  if (state.kind === 'forbidden') {
    return (
      <div
        role="alert"
        data-testid="state-forbidden"
        className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5 text-[var(--ink)]"
      >
        <div className="flex items-start gap-3">
          <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-amber-700 dark:text-amber-300" />
          <div className="min-w-0 flex-1">
            <div className="text-[15px] font-semibold">
              无访问权限（{state.code ?? 'IAM_PERMISSION_DENIED'}）
            </div>
            <p className="mt-1 text-[13px] text-[var(--muted)]">
              {state.message || '当前身份缺少访问此项目的权限，请通过左侧导航切换到有权限的入口。'}
            </p>
            {state.requestId && (
              <div className="mt-2 font-mono text-[12px] text-[var(--muted)]">
                request_id: {state.requestId}
              </div>
            )}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      role="alert"
      data-testid="state-error"
      className="rounded-2xl border border-red-600/35 bg-red-500/10 p-5 text-[var(--ink)]"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex min-w-0 flex-1 items-start gap-3">
          <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-red-700 dark:text-red-300" />
          <div className="min-w-0">
            <div className="text-[15px] font-semibold">
              请求失败{state.code ? `（${state.code}）` : ''}
            </div>
            <p className="mt-1 break-words text-[13px] text-[var(--muted)]">{state.message}</p>
            {state.requestId && (
              <div className="mt-2 font-mono text-[12px] text-[var(--muted)]">
                request_id: {state.requestId}
              </div>
            )}
          </div>
        </div>
        {state.onRetry && (
          <button
            type="button"
            onClick={state.onRetry}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>重试</span>
          </button>
        )}
      </div>
    </div>
  );
}
