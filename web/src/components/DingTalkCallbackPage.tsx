import { AlertTriangle, Clock, Layers3 } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { clearStoredAccessToken } from '../lib/apiClient';
import {
  completeDingTalkCallback,
  fetchCurrentSession,
  startDingTalkLogin,
  type SessionData,
  type SessionUser,
} from '../lib/authApi';

interface DingTalkCallbackPageProps {
  search: string;
  onAuthenticated: (session: SessionData, returnTo?: string | null) => void;
  onReturnToLogin: () => void;
}

type CallbackPhase =
  | { kind: 'exchanging' }
  | { kind: 'pending'; user: SessionUser; reason: string }
  | { kind: 'error'; code: string; message: string; requestId: string | null };

export function DingTalkCallbackPage({
  search,
  onAuthenticated,
  onReturnToLogin,
}: DingTalkCallbackPageProps) {
  const [phase, setPhase] = useState<CallbackPhase>({ kind: 'exchanging' });
  const mountedRef = useRef(true);
  const startedRef = useRef(false);
  const onAuthenticatedRef = useRef(onAuthenticated);
  onAuthenticatedRef.current = onAuthenticated;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (startedRef.current) {
      return;
    }
    startedRef.current = true;

    const params = new URLSearchParams(search);
    const authCode = (params.get('authCode') || params.get('code') || '').trim();
    const state = (params.get('state') || '').trim();

    const pendingReturn = window.history.state?.pendingReturn;
    // A pending identity has no token. Reload must start a new one-time exchange.
    if (!search && typeof pendingReturn === 'string') {
      void startDingTalkLogin(pendingReturn).then((res) => {
        if (!mountedRef.current) return;
        if (res.ok && res.data?.authorize_url) {
          window.location.replace(res.data.authorize_url);
        } else {
          setPhase({ kind: 'error', code: res.code, message: res.message, requestId: res.requestId });
        }
      });
      return;
    }
    // Scrub one-use parameters, but keep the pending page retryable if start failed.
    window.history.replaceState({}, '', '/login/callback');
    if (!authCode || !state) {
      setPhase({
        kind: 'error',
        code: 'AUTH_DINGTALK_CALLBACK_INVALID',
        message: '钉钉回调缺少 authCode 或 state 参数，请返回登录页重新发起登录。',
        requestId: null,
      });
      return;
    }

    void completeDingTalkCallback({ auth_code: authCode, state }).then(async (res) => {
      if (!mountedRef.current) {
        return;
      }
      if (res.kind !== 'ok' || !res.data) {
        setPhase({
          kind: 'error',
          code: res.code,
          message: res.message,
          requestId: res.requestId,
        });
        return;
      }
      if (res.data.status === 'pending') {
        clearStoredAccessToken();
        window.history.replaceState({ pendingReturn: res.data.return_to || '/' }, '', '/login/callback');
        setPhase({
          kind: 'pending',
          user: res.data.user,
          reason:
            res.data.pending_reason ||
            '账号已登记，等待平台管理员或项目负责人审批准入与分配授权项目。',
        });
        return;
      }

      const sessionRes = await fetchCurrentSession();
      if (!mountedRef.current) {
        return;
      }
      if (sessionRes.kind === 'ok' && sessionRes.data) {
        onAuthenticatedRef.current(sessionRes.data, res.data.return_to ?? null);
        return;
      }
      setPhase({
        kind: 'error',
        code: sessionRes.code,
        message: sessionRes.message,
        requestId: sessionRes.requestId,
      });
    });
  }, [search]);

  return (
    <div className="flex min-h-dvh flex-col bg-[var(--paper)] text-[var(--ink)]">
      <header className="flex h-16 items-center border-b border-[var(--line)] px-4 sm:px-6">
        <div className="flex items-center gap-2.5 font-semibold tracking-tight">
          <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--primary)] text-white">
            <Layers3 className="h-4 w-4" />
          </span>
          <span className="text-[18px]">Semantica</span>
        </div>
      </header>

      <main className="flex flex-1 items-center justify-center px-4 py-8">
        <div className="w-full max-w-md rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-6 shadow-sm">
          {phase.kind === 'exchanging' && (
            <div role="status" className="space-y-2 text-center">
              <div className="text-[16px] font-semibold">正在验证钉钉企业身份…</div>
              <p className="text-[13px] text-[var(--muted)]">
                正在校验授权状态、一次性 state 与企业允许名单，请稍候。
              </p>
            </div>
          )}

          {phase.kind === 'pending' && (
            <div data-testid="dingtalk-pending-card" className="space-y-4">
              <div className="flex items-start gap-3">
                <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-amber-500/15 text-amber-700 dark:text-amber-300">
                  <Clock className="h-5 w-5" />
                </span>
                <div>
                  <h1 className="text-[18px] font-semibold">等待管理员准入审批</h1>
                  <p className="mt-1 text-[13px] text-[var(--muted)]">{phase.reason}</p>
                </div>
              </div>

              <div className="rounded-xl border border-[var(--line)] bg-[var(--rail)] p-3 text-[13px]">
                <div>
                  <span className="text-[var(--muted)]">成员名称：</span>
                  <span className="font-medium">{phase.user.display_name}</span>
                </div>
                <div className="mt-1 font-mono text-[12px] text-[var(--muted)]">
                  @{phase.user.username} · 状态：待准入（pending）
                </div>
              </div>

              <p className="text-[13px]">获批后刷新本页，重新验证钉钉身份。</p>
              <button
                type="button"
                data-testid="btn-back-to-login"
                onClick={onReturnToLogin}
                className="w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-4 py-2 text-[13px] font-medium hover:bg-[var(--hover)]"
              >
                返回登录页
              </button>
            </div>
          )}

          {phase.kind === 'error' && (
            <div role="alert" data-testid="dingtalk-callback-error" className="space-y-4">
              <div className="flex items-start gap-2.5 text-red-700 dark:text-red-300">
                <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0" />
                <div className="min-w-0">
                  <h1 className="text-[16px] font-semibold">
                    {phase.code === 'AUTH_USER_DISABLED' ? '平台准入已撤销' : `钉钉登录校验未通过（${phase.code}）`}
                  </h1>
                  <p className="mt-1 text-[13px] text-[var(--muted)]">
                    {phase.code === 'AUTH_USER_DISABLED'
                      ? '请联系平台管理员重新批准准入，获批后返回登录页，重新使用钉钉登录。'
                      : phase.message}
                  </p>
                  {phase.requestId && (
                    <div className="mt-1 font-mono text-[12px] text-[var(--muted)]">
                      request_id: {phase.requestId}
                    </div>
                  )}
                </div>
              </div>

              <button
                type="button"
                data-testid="btn-back-to-login"
                onClick={onReturnToLogin}
                className="w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-4 py-2 text-[13px] font-medium hover:bg-[var(--hover)]"
              >
                返回登录页
              </button>
            </div>
          )}
        </div>
      </main>
    </div>
  );
}
