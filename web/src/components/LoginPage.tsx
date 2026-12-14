import { AlertTriangle, KeyRound, Layers3, Lock, Moon, ShieldCheck, Sun } from 'lucide-react';
import { useState, type FormEvent } from 'react';
import {
  loginWithAdminPassword,
  startDingTalkLogin,
  type SessionData,
} from '../lib/authApi';
import type { VersionData, WebBuildMeta } from '../lib/systemApi';
import { useTheme } from './ThemeProvider';

interface LoginPageProps {
  clientBuild: WebBuildMeta | null;
  apiVersion: VersionData | null;
  expiredNotice: { code: string; message: string; requestId: string | null } | null;
  returnTo?: string;
  onExternalRedirect?: (url: string) => void;
  onAuthenticated: (loginSession: SessionData) => void;
}

export function LoginPage({
  clientBuild,
  apiVersion,
  expiredNotice,
  returnTo,
  onExternalRedirect,
  onAuthenticated,
}: LoginPageProps) {
  const { theme, setTheme } = useTheme();
  const [authTab, setAuthTab] = useState<'password' | 'dingtalk'>('password');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [errorBox, setErrorBox] = useState<{
    code: string;
    message: string;
    requestId: string | null;
  } | null>(null);

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setSubmitting(true);
    setErrorBox(null);
    const res = await loginWithAdminPassword({ username, password });
    setSubmitting(false);

    if (res.kind === 'ok' && res.data) {
      setPassword('');
      onAuthenticated({
        session_id: res.data.session_id,
        expires_at_utc: res.data.expires_at_utc,
        user: res.data.user,
        authorized_projects: [],
        credential_status: {
          litellm_sk_bound: false,
          litellm_sk_masked: null,
          dtb_dev_key_bound: false,
          dtb_dev_key_masked: null,
        },
      });
      return;
    }

    setErrorBox({
      code: res.code,
      message: res.message,
      requestId: res.requestId,
    });
  };

  const handleDingTalkStart = async () => {
    setSubmitting(true);
    setErrorBox(null);
    const res = await startDingTalkLogin(returnTo);
    setSubmitting(false);

    if (res.kind === 'ok' && res.data?.authorize_url) {
      if (onExternalRedirect) {
        onExternalRedirect(res.data.authorize_url);
      } else {
        window.location.assign(res.data.authorize_url);
      }
      return;
    }

    setErrorBox({
      code: res.code,
      message: res.message,
      requestId: res.requestId,
    });
  };

  return (
    <div className="flex min-h-dvh flex-col bg-[var(--paper)] text-[var(--ink)]">
      <header className="flex h-16 items-center justify-between border-b border-[var(--line)] px-4 sm:px-6">
        <div className="flex items-center gap-2.5 font-semibold tracking-tight">
          <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--primary)] text-white">
            <Layers3 className="h-4 w-4" />
          </span>
          <span className="text-[18px]">Semantica</span>
        </div>

        <div className="flex items-center gap-2.5">
          <span className="hidden rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 font-mono text-[12px] text-[var(--muted)] sm:inline-block">
            {apiVersion?.build_id ?? clientBuild?.build_id ?? 'dev'}
          </span>
          <div
            className="flex items-center rounded-lg border border-[var(--line)] bg-[var(--rail)] p-0.5 text-[12px]"
            role="group"
            aria-label="背景颜色切换"
          >
            <button
              type="button"
              onClick={() => setTheme('light')}
              aria-pressed={theme === 'light'}
              aria-label="浅色"
              className={`flex items-center gap-1 rounded-md px-2 py-1 transition-colors ${
                theme === 'light'
                  ? 'bg-[var(--sheet)] font-semibold text-[var(--ink)] shadow-sm'
                  : 'text-[var(--muted)] hover:text-[var(--ink)]'
              }`}
            >
              <Sun className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">浅色</span>
            </button>
            <button
              type="button"
              onClick={() => setTheme('dark')}
              aria-pressed={theme === 'dark'}
              aria-label="深色"
              className={`flex items-center gap-1 rounded-md px-2 py-1 transition-colors ${
                theme === 'dark'
                  ? 'bg-[var(--sheet)] font-semibold text-[var(--ink)] shadow-sm'
                  : 'text-[var(--muted)] hover:text-[var(--ink)]'
              }`}
            >
              <Moon className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">深色</span>
            </button>
          </div>
        </div>
      </header>

      <main className="flex flex-1 items-center justify-center px-4 py-8">
        <div className="w-full max-w-md rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-6 shadow-sm">
          <h1 className="text-[22px] font-semibold tracking-tight lg:text-[24px]">
            登录 Semantica 工作台
          </h1>
          <p className="mt-1 text-[13px] text-[var(--muted)]">
            平台无默认口令，首次使用需通过运维命令初始化管理员账号。
          </p>

          {expiredNotice && (
            <div
              role="alert"
              data-testid="login-expired-notice"
              className="mt-4 rounded-xl border border-amber-600/40 bg-amber-500/10 p-3 text-[13px]"
            >
              <div className="flex items-start gap-2">
                <Lock className="mt-0.5 h-4 w-4 shrink-0 text-amber-700 dark:text-amber-300" />
                <div className="min-w-0">
                  <div className="font-semibold">
                    会话已过期或已注销（{expiredNotice.code}）
                  </div>
                  <p className="mt-0.5 text-[var(--muted)]">{expiredNotice.message}</p>
                  {expiredNotice.requestId && (
                    <div className="mt-1 font-mono text-[12px] text-[var(--muted)]">
                      request_id: {expiredNotice.requestId}
                    </div>
                  )}
                </div>
              </div>
            </div>
          )}

          <div
            role="tablist"
            aria-label="登录方式"
            className="mt-5 grid grid-cols-2 gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--rail)] p-1"
          >
            <button
              type="button"
              role="tab"
              aria-selected={authTab === 'password'}
              onClick={() => setAuthTab('password')}
              className={`rounded-lg px-3 py-1.5 text-[13px] font-medium transition-colors ${
                authTab === 'password'
                  ? 'bg-[var(--sheet)] text-[var(--accent)] shadow-sm'
                  : 'text-[var(--muted)] hover:text-[var(--ink)]'
              }`}
            >
              管理员密码登录
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={authTab === 'dingtalk'}
              onClick={() => setAuthTab('dingtalk')}
              className={`rounded-lg px-3 py-1.5 text-[13px] font-medium transition-colors ${
                authTab === 'dingtalk'
                  ? 'bg-[var(--sheet)] text-[var(--accent)] shadow-sm'
                  : 'text-[var(--muted)] hover:text-[var(--ink)]'
              }`}
            >
              钉钉企业 SSO
            </button>
          </div>

          {authTab === 'password' ? (
            <form onSubmit={(e) => void handleSubmit(e)} noValidate className="mt-5 space-y-4">
              {errorBox && (
                <div
                  role="alert"
                  data-testid="login-error-box"
                  className="rounded-xl border border-red-600/35 bg-red-500/10 p-3 text-[13px]"
                >
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-red-700 dark:text-red-300" />
                    <div className="min-w-0">
                      <div className="font-semibold">登录失败（{errorBox.code}）</div>
                      <p className="mt-0.5 text-[var(--muted)]">{errorBox.message}</p>
                      {errorBox.requestId && (
                        <div className="mt-1 font-mono text-[12px] text-[var(--muted)]">
                          request_id: {errorBox.requestId}
                        </div>
                      )}
                    </div>
                  </div>
                </div>
              )}

              <label className="block text-[13px]">
                <span className="font-medium">管理员账号</span>
                <input
                  type="text"
                  autoComplete="username"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder="输入初始化的管理员用户名"
                  className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[14px]"
                />
              </label>

              <label className="block text-[13px]">
                <span className="font-medium">登录密码</span>
                <input
                  type="password"
                  autoComplete="current-password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="输入至少 12 位管理员口令"
                  className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[14px]"
                />
              </label>

              <button
                type="submit"
                disabled={submitting}
                data-testid="btn-login-submit"
                className="flex w-full items-center justify-center gap-2 rounded-[9px] bg-[var(--primary)] px-4 py-2.5 text-[14px] font-medium text-white hover:bg-[var(--primary-hover)]"
              >
                <KeyRound className="h-4 w-4" />
                <span>{submitting ? '正在验证身份…' : '登录工作台'}</span>
              </button>
            </form>
          ) : (
            <div className="mt-5 space-y-4">
              {errorBox && (
                <div
                  role="alert"
                  data-testid="login-error-box"
                  className="rounded-xl border border-red-600/35 bg-red-500/10 p-3 text-[13px]"
                >
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-red-700 dark:text-red-300" />
                    <div className="min-w-0">
                      <div className="font-semibold">钉钉登录发起失败（{errorBox.code}）</div>
                      <p className="mt-0.5 text-[var(--muted)]">{errorBox.message}</p>
                      {errorBox.requestId && (
                        <div className="mt-1 font-mono text-[12px] text-[var(--muted)]">
                          request_id: {errorBox.requestId}
                        </div>
                      )}
                    </div>
                  </div>
                </div>
              )}

              <div className="rounded-xl border border-[var(--line)] bg-[var(--rail)] p-4 text-[13px] leading-relaxed text-[var(--muted)]">
                使用企业钉钉扫码或单点授权登录。系统将校验企业身份与授权状态；首次登录默认进入待准入隔离状态，批准后仅可访问获授权项目。
              </div>

              <button
                type="button"
                disabled={submitting}
                data-testid="btn-dingtalk-start"
                onClick={() => void handleDingTalkStart()}
                className="flex w-full items-center justify-center gap-2 rounded-[9px] bg-[var(--primary)] px-4 py-2.5 text-[14px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
              >
                <ShieldCheck className="h-4 w-4" />
                <span>{submitting ? '正在跳转钉钉授权…' : '使用钉钉企业账号登录'}</span>
              </button>
            </div>
          )}
        </div>
      </main>
    </div>
  );
}
