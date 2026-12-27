import { KeyRound, Layers3, Moon, ShieldCheck, Sun } from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { loginWithAdminPassword, startDingTalkLogin } from '../lib/authApi';
import type { VersionData, WebBuildMeta } from '../lib/systemApi';
import { useTheme } from './ThemeProvider';
import { WorkbenchTabs } from './WorkbenchTabs';
import { Button } from './ui/Button';
import { TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';

interface LoginPageProps {
  clientBuild: WebBuildMeta | null;
  apiVersion: VersionData | null;
  expiredNotice: { code: string; message: string; requestId: string | null } | null;
  returnTo?: string;
  onExternalRedirect?: (url: string) => void;
  onAuthenticated: () => void;
}

export function LoginPage({ clientBuild, apiVersion, expiredNotice, returnTo, onExternalRedirect, onAuthenticated }: LoginPageProps) {
  const { theme, setTheme } = useTheme();
  const [authTab, setAuthTab] = useState<'password' | 'dingtalk'>('password');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [errorBox, setErrorBox] = useState<LoginPageProps['expiredNotice']>(null);

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setSubmitting(true);
    setErrorBox(null);
    const res = await loginWithAdminPassword({ username, password });
    setSubmitting(false);
    if (res.kind === 'ok' && res.data) {
      setPassword('');
      onAuthenticated();
      return;
    }
    setErrorBox({ code: res.code, message: res.message, requestId: res.requestId });
  };

  const handleDingTalkStart = async () => {
    setSubmitting(true);
    setErrorBox(null);
    const res = await startDingTalkLogin(returnTo);
    setSubmitting(false);
    if (res.kind === 'ok' && res.data?.authorize_url) {
      if (onExternalRedirect) onExternalRedirect(res.data.authorize_url);
      else window.location.assign(res.data.authorize_url);
      return;
    }
    setErrorBox({ code: res.code, message: res.message, requestId: res.requestId });
  };

  return <div className="flex min-h-dvh flex-col bg-[var(--paper)] text-[var(--ink)]">
    <header className="flex min-h-[63px] items-center justify-between gap-3 border-b border-[var(--line)] bg-[var(--sheet)] px-4 sm:px-6">
      <div className="flex items-center gap-2 text-[20px] font-bold tracking-tight">
        <span className="wb-brand-mark"><Layers3 size={18} /></span>Semantica
      </div>
      <div className="flex min-w-0 items-center gap-3">
        <span className="hidden truncate font-mono text-[12px] text-[var(--muted)] sm:inline-block">
          {apiVersion?.build_id ?? clientBuild?.build_id ?? 'dev'}
        </span>
        <div className="wb-segment text-[13px]" role="group" aria-label="背景颜色切换">
          {(['light', 'dark'] as const).map(mode => {
            const label = mode === 'light' ? '浅色' : '深色';
            const Icon = mode === 'light' ? Sun : Moon;
            return <button type="button" key={mode} onClick={() => setTheme(mode)} aria-pressed={theme === mode}
              aria-label={label} className="wb-segment-btn flex items-center gap-1">
              <Icon size={16} /><span className="hidden sm:inline">{label}</span>
            </button>;
          })}
        </div>
      </div>
    </header>
    <main className="flex flex-1 items-center justify-center px-4 py-8">
      <Panel padded={false} className="wb-auth-card">
        <h1 className="text-[24px] font-semibold tracking-tight">登录 Semantica 工作台</h1>
        <p className="mb-5 mt-2 text-[13px] leading-relaxed text-[var(--muted)]">
          平台无默认口令，首次使用需通过运维命令初始化管理员账号。
        </p>
        {expiredNotice && <Notice role="alert" tone="warning" data-testid="login-expired-notice" className="mb-4"
          title={`会话已过期或已注销（${expiredNotice.code}）`}>
          <p>{expiredNotice.message}</p>
          {expiredNotice.requestId && <div className="font-mono text-[12px]">request_id: {expiredNotice.requestId}</div>}
        </Notice>}
        <WorkbenchTabs label="登录方式" tabs={{ password: '管理员密码登录', dingtalk: '钉钉企业 SSO' }}
          active={authTab} disabled={submitting} select={key => {
            setErrorBox(null);
            if (key === 'dingtalk') setPassword('');
            setAuthTab(key === 'dingtalk' ? 'dingtalk' : 'password');
          }}>
          {errorBox && <Notice tone="danger" className="mt-4" data-testid="login-error-box"
            title={`${authTab === 'password' ? '登录失败' : '钉钉登录发起失败'}（${errorBox.code}）`}>
            <p>{errorBox.message}</p>
            {errorBox.requestId && <div className="font-mono text-[12px]">request_id: {errorBox.requestId}</div>}
          </Notice>}
          {authTab === 'password' ? <form onSubmit={handleSubmit} noValidate className="mt-5 space-y-4">
            <TextField id="login-user" label="管理员账号" size="large" autoComplete="username" value={username}
              onValue={setUsername} placeholder="输入初始化的管理员用户名" />
            <TextField id="login-password" label="登录密码" size="large" type="password" autoComplete="current-password"
              value={password} onValue={setPassword} placeholder="输入至少 12 位管理员口令" />
            <Button type="submit" variant="primary" size="lg" className="w-full" loading={submitting}
              data-testid="btn-login-submit" leadingIcon={<KeyRound size={16} />}>
              {submitting ? '正在验证身份…' : '登录工作台'}
            </Button>
          </form> : <div className="mt-5 space-y-4">
            <p className="rounded-xl bg-[var(--tint2)] p-4 text-[14px] leading-relaxed text-[var(--sub)]">
              使用企业钉钉扫码或单点授权登录。系统将校验企业身份与授权状态；首次登录默认进入待准入隔离状态，批准后仅可访问获授权项目。
            </p>
            <Button variant="primary" size="lg" className="w-full" loading={submitting} data-testid="btn-dingtalk-start"
              onClick={handleDingTalkStart} leadingIcon={<ShieldCheck size={16} />}>
              {submitting ? '正在跳转钉钉授权…' : '使用钉钉企业账号登录'}
            </Button>
          </div>}
        </WorkbenchTabs>
      </Panel>
    </main>
  </div>;
}
