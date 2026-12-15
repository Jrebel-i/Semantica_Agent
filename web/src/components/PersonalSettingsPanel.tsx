import {
  ArrowLeft,
  ChevronRight,
  Database,
  KeyRound,
  LockKeyhole,
  MessagesSquare,
  Moon,
  ShieldCheck,
  Sun,
} from 'lucide-react';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { SessionData } from '../lib/authApi';
import {
  bindPersonalDtbDevKey,
  bindPersonalLiteLlmSk,
  fetchPersonalCredentials,
  unbindPersonalDtbDevKey,
  unbindPersonalLiteLlmSk,
  type PersonalCredentialsData,
} from '../lib/credentialsApi';
import type { ProjectItem } from '../lib/projectsApi';
import { buildWorkbenchPath } from '../lib/routes';
import { AccessibleModal } from './AccessibleModal';
import { PersonalEnvVarsPanel } from './PersonalEnvVarsPanel';
import { PersonalMcpSaPanel } from './PersonalMcpSaPanel';
import { PersonalModelsPanel } from './PersonalModelsPanel';
import type { PersonalModels } from './usePersonalModels';
import { PersonalSkillsPanel } from './PersonalSkillsPanel';
import { RequestStateView } from './RequestStateView';
import { useTheme } from './ThemeProvider';

type SettingsSectionId = 'account' | 'models' | 'skills' | 'env_vars' | 'mcp_sa';
type CredKind = 'litellm' | 'dtb';

const SETTINGS_NAV_ITEMS: ReadonlyArray<{ id: SettingsSectionId; label: string }> = [
  { id: 'account', label: '账号与凭据' },
  { id: 'models', label: '模型偏好' },
  { id: 'skills', label: '个人技能' },
  { id: 'env_vars', label: '环境变量' },
  { id: 'mcp_sa', label: '本地接入' },
];

interface PersonalSettingsPanelProps {
  models: PersonalModels;
  session: SessionData | null;
  projectId: string | null;
  activeProject: ProjectItem | null;
  onRefreshSession?: () => Promise<void> | void;
  onLogout?: () => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function PersonalSettingsPanel({
  models,
  session,
  projectId,
  activeProject,
  onRefreshSession,
  onLogout,
  onUnauthorized,
}: PersonalSettingsPanelProps) {
  const navigate = useNavigate();
  const { theme, setTheme } = useTheme();
  const initialAgent = useLocation().state?.modelAgent;
  const [section, setSection] = useState<SettingsSectionId>(
    typeof initialAgent === 'string' ? 'models' : 'account',
  );

  const [credData, setCredData] = useState<PersonalCredentialsData | null>(null);
  const [loadingCreds, setLoadingCreds] = useState(true);
  const [credLoadError, setCredLoadError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);
  const [actionBanner, setActionBanner] = useState<{ kind: 'ok' | 'error'; text: string } | null>(
    null,
  );

  const [modalKind, setModalKind] = useState<CredKind | null>(null);
  const [secretInput, setSecretInput] = useState('');
  const [baseUrlInput, setBaseUrlInput] = useState('');
  const [modalError, setModalError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [unbindConfirmKind, setUnbindConfirmKind] = useState<CredKind | null>(null);

  const guardRef = useRef(new RequestGenerationGuard());

  const loadPersonalCredentials = useCallback(async () => {
    const { generation, signal } = guardRef.current.next();
    setLoadingCreds(true);
    setCredLoadError(null);
    const res = await fetchPersonalCredentials(signal);
    if (!guardRef.current.isCurrent(generation) || res.aborted) {
      return;
    }
    setLoadingCreds(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data && typeof res.data.litellm_sk_bound === 'boolean') {
      setCredData(res.data);
      return;
    }
    if (!res.ok) {
      setCredLoadError({
        code: res.code,
        message: res.message,
        requestId: res.requestId,
        isForbidden: res.kind === 'forbidden',
      });
    }
  }, [onUnauthorized]);

  useEffect(() => {
    void loadPersonalCredentials();
  }, [loadPersonalCredentials]);

  const effectiveLlmBound =
    credData?.litellm_sk_bound ?? Boolean(session?.credential_status?.litellm_sk_bound);
  const effectiveLlmMasked =
    credData?.litellm_sk_masked ?? session?.credential_status?.litellm_sk_masked ?? null;
  const effectiveLlmBaseUrl =
    credData?.litellm_base_url ??
    session?.credential_status?.litellm_base_url ??
    credData?.approved_litellm_base_urls?.[0] ??
    'https://litellm-gateway.internal.corp/v1';

  const effectiveDtbBound =
    credData?.dtb_dev_key_bound ?? Boolean(session?.credential_status?.dtb_dev_key_bound);
  const effectiveDtbMasked =
    credData?.dtb_dev_key_masked ?? session?.credential_status?.dtb_dev_key_masked ?? null;

  const approvedGateways =
    credData?.approved_litellm_base_urls && credData.approved_litellm_base_urls.length > 0
      ? credData.approved_litellm_base_urls
      : [effectiveLlmBaseUrl];

  const handleReturnWorkbench = () => {
    navigate(buildWorkbenchPath({ projectId, view: 'ask' }));
  };

  const openManageModal = (kind: CredKind) => {
    setModalKind(kind);
    // Security rule: never echo or pre-fill an existing secret on replace.
    setSecretInput('');
    setBaseUrlInput(effectiveLlmBaseUrl);
    setModalError(null);
  };

  const handleSaveCredential = async (event: FormEvent) => {
    event.preventDefault();
    if (!modalKind) {
      return;
    }
    if (!secretInput.trim()) {
      setModalError('请输入新的凭据值，或点击取消保留当前配置。');
      return;
    }
    setSubmitting(true);
    setModalError(null);
    const res =
      modalKind === 'litellm'
        ? await bindPersonalLiteLlmSk({
            base_url: baseUrlInput,
            api_key: secretInput,
          })
        : await bindPersonalDtbDevKey({ dev_key: secretInput });
    setSubmitting(false);

    if (res.kind === 'unauthorized') {
      setModalKind(null);
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok) {
      setModalError(
        `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      );
      return;
    }

    // A replacement can have the same masked suffix and gateway as the old key.
    if (modalKind === 'litellm') void models.reload();
    const kindLabel = modalKind === 'litellm' ? '对话模型 LiteLLM SK' : '数仓取数 DTB Dev Key';
    setSecretInput('');
    setModalKind(null);
    setActionBanner({
      kind: 'ok',
      text: `${kindLabel}已更新并加密保存（${res.data?.masked_key ?? '••••'}）。`,
    });
    await Promise.all([loadPersonalCredentials(), Promise.resolve(onRefreshSession?.())]);
  };

  const handleConfirmUnbind = async () => {
    if (!unbindConfirmKind) {
      return;
    }
    setSubmitting(true);
    const res =
      unbindConfirmKind === 'litellm'
        ? await unbindPersonalLiteLlmSk()
        : await unbindPersonalDtbDevKey();
    setSubmitting(false);

    if (res.kind === 'unauthorized') {
      setUnbindConfirmKind(null);
      setModalKind(null);
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok) {
      setActionBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
      setUnbindConfirmKind(null);
      return;
    }

    if (unbindConfirmKind === 'litellm') void models.reload();
    const kindLabel =
      unbindConfirmKind === 'litellm' ? '对话模型 LiteLLM SK' : '数仓取数 DTB Dev Key';
    setUnbindConfirmKind(null);
    setModalKind(null);
    setActionBanner({
      kind: 'ok',
      text: `已解绑${kindLabel}，问数工作台能力状态已同步更新。`,
    });
    await Promise.all([loadPersonalCredentials(), Promise.resolve(onRefreshSession?.())]);
  };

  const isKnowledgeOnly = activeProject?.type === 'knowledge_only';
  const initialChar = (
    session?.user.display_name ||
    session?.user.username ||
    'S'
  )[0].toUpperCase();

  return (
    <div data-testid="personal-settings-panel" className="mx-auto max-w-4xl space-y-5">
      {/* Mobile settings header with return to workbench & section selector */}
      <div
        data-testid="settings-mobile-bar"
        className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] pb-3 lg:hidden"
      >
        <button
          type="button"
          data-testid="btn-settings-return-workbench"
          onClick={handleReturnWorkbench}
          className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          <span>返回工作台</span>
        </button>

        <select
          aria-label="切换设置页面"
          data-testid="settings-mobile-select"
          value={section}
          onChange={(e) => setSection(e.target.value as SettingsSectionId)}
          className="max-w-[65%] rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[13px] text-[var(--ink)]"
        >
          {SETTINGS_NAV_ITEMS.map((item) => (
            <option key={item.id} value={item.id}>
              {item.label}
            </option>
          ))}
        </select>
      </div>

      {/* Desktop sub-page navigation & return action */}
      <div className="hidden items-center justify-between gap-3 border-b border-[var(--line)] pb-2 lg:flex">
        <div role="tablist" aria-label="个人设置栏目" className="flex items-center gap-4">
          {SETTINGS_NAV_ITEMS.map((item) => {
            const active = section === item.id;
            return (
              <button
                key={item.id}
                type="button"
                role="tab"
                aria-selected={active}
                data-testid={`settings-tab-${item.id}`}
                onClick={() => setSection(item.id)}
                className={`border-b-2 px-1 pb-2 text-[14px] transition-colors ${
                  active
                    ? 'border-[var(--accent)] font-semibold text-[var(--accent)]'
                    : 'border-transparent text-[var(--muted)] hover:text-[var(--ink)]'
                }`}
              >
                {item.label}
              </button>
            );
          })}
        </div>

        <button
          type="button"
          data-testid="btn-settings-return-desktop"
          onClick={handleReturnWorkbench}
          className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          <span>返回工作台</span>
        </button>
      </div>

      {actionBanner && (
        <div
          data-testid="settings-action-banner"
          role={actionBanner.kind === 'error' ? 'alert' : 'status'}
          className={`rounded-xl border px-3.5 py-2.5 text-[13px] ${
            actionBanner.kind === 'error'
              ? 'border-red-500/30 bg-red-500/10 text-red-900 dark:text-red-200'
              : 'border-[var(--accent)]/40 bg-[var(--tint)] text-[var(--ink)]'
          }`}
        >
          {actionBanner.text}
        </div>
      )}

      {section === 'skills' ? (
        <PersonalSkillsPanel onUnauthorized={onUnauthorized} />
      ) : section === 'env_vars' ? (
        <PersonalEnvVarsPanel onUnauthorized={onUnauthorized} />
      ) : section === 'mcp_sa' ? (
        <PersonalMcpSaPanel
          session={session}
          projectId={projectId}
          onUnauthorized={onUnauthorized}
        />
      ) : section === 'models' ? (
        <PersonalModelsPanel models={models} initialAgent={initialAgent} onBind={() => setSection('account')} />
      ) : (
        <div className="space-y-6">
          {/* Identity Card matching #settings .prefProfile */}
          {session && (
            <section
              data-testid="settings-identity-card"
              className="flex flex-wrap items-center justify-between gap-4 rounded-2xl bg-[var(--tint2)] p-5"
            >
              <div className="flex min-w-0 items-center gap-4">
                <span className="flex h-12 w-12 shrink-0 items-center justify-center rounded-full bg-[#315e47] text-[20px] font-semibold text-[#fffdf6]">
                  {initialChar}
                </span>
                <div className="min-w-0">
                  <h2 className="truncate text-[18px] font-semibold text-[var(--ink)]">
                    {session.user.display_name || session.user.username}
                  </h2>
                  <p className="mt-0.5 truncate text-[13px] text-[var(--muted)]">
                    @{session.user.username} · {session.user.role_name}（
                    <span className="font-mono">{session.user.role_id}</span>）
                  </p>
                </div>
              </div>

              <div className="flex flex-col items-end gap-1.5 text-[13px]">
                <span className="inline-flex items-center gap-1.5 text-[var(--ink)]">
                  <ShieldCheck className="h-4 w-4 text-[var(--accent)]" />
                  <span>
                    {session.user.auth_method === 'password' ? '本地账号登录' : '钉钉登录'}
                  </span>
                </span>
                {onLogout && (
                  <button
                    type="button"
                    onClick={onLogout}
                    className="text-[12px] text-[var(--muted)] underline hover:text-[var(--ink)]"
                  >
                    退出当前会话
                  </button>
                )}
              </div>
            </section>
          )}

          {/* Personal Credentials Box */}
          <section data-testid="settings-credentials-section" className="space-y-3">
            <h2 className="text-[17px] font-semibold">个人凭据</h2>

            {loadingCreds && !credData ? (
              <RequestStateView state={{ kind: 'loading', label: '正在核对凭据绑定状态…' }} />
            ) : credLoadError ? (
              <RequestStateView
                state={{
                  kind: credLoadError.isForbidden ? 'forbidden' : 'error',
                  code: credLoadError.code,
                  message: credLoadError.message,
                  requestId: credLoadError.requestId,
                  onRetry: () => void loadPersonalCredentials(),
                }}
              />
            ) : (
              <div className="divide-y divide-[var(--line)] rounded-2xl border border-[var(--line)] bg-[var(--sheet)]">
                {/* LiteLLM SK Row */}
                <div
                  data-testid="cred-row-litellm"
                  className="flex flex-wrap items-center gap-3 px-5 py-4"
                >
                  <MessagesSquare className="hidden h-4 w-4 shrink-0 text-[var(--muted)] sm:block" />
                  <div className="min-w-[200px] flex-1">
                    <h3 className="text-[15px] font-semibold">对话模型 (LiteLLM SK)</h3>
                    <p className="mt-0.5 text-[13px] text-[var(--muted)]">
                      用于在线问答和同步个人可用模型。
                      {effectiveLlmBound && effectiveLlmMasked && (
                        <span className="ml-2 font-mono text-[12px]" data-testid="masked-litellm-sk">
                          {effectiveLlmMasked}
                        </span>
                      )}
                    </p>
                  </div>
                  <span
                    data-testid="status-litellm-sk"
                    className={`rounded-full px-2.5 py-0.5 text-[12px] font-medium ${
                      effectiveLlmBound
                        ? 'bg-[var(--tint)] text-[var(--accent)]'
                        : 'bg-[var(--rail)] text-[var(--muted)]'
                    }`}
                  >
                    {effectiveLlmBound ? '已绑定' : '未绑定'}
                  </span>
                  <button
                    type="button"
                    data-testid="btn-manage-litellm-sk"
                    onClick={() => openManageModal('litellm')}
                    className={`inline-flex items-center gap-1 rounded-[9px] px-3 py-1.5 text-[13px] font-medium ${
                      effectiveLlmBound
                        ? 'border border-[var(--line)] bg-[var(--paper)] hover:bg-[var(--hover)]'
                        : 'bg-[var(--primary)] text-white hover:bg-[var(--primary-hover)]'
                    }`}
                  >
                    <span>{effectiveLlmBound ? '管理' : '绑定'}</span>
                    <ChevronRight className="h-3.5 w-3.5" />
                  </button>
                </div>

                {/* DTB Dev Key Row */}
                <div
                  data-testid="cred-row-dtb"
                  className="flex flex-wrap items-center gap-3 px-5 py-4"
                >
                  <Database className="hidden h-4 w-4 shrink-0 text-[var(--muted)] sm:block" />
                  <div className="min-w-[200px] flex-1">
                    <h3 className="text-[15px] font-semibold">数仓取数 (DTB Dev Key)</h3>
                    <p className="mt-0.5 text-[13px] text-[var(--muted)]">
                      {isKnowledgeOnly
                        ? '当前为纯知识项目，无需取数凭据。'
                        : '使用本人的 DTB 权限取样和执行只读查询。'}
                      {effectiveDtbBound && effectiveDtbMasked && (
                        <span className="ml-2 font-mono text-[12px]" data-testid="masked-dtb-key">
                          {effectiveDtbMasked}
                        </span>
                      )}
                    </p>
                  </div>
                  <span
                    data-testid="status-dtb-dev-key"
                    className={`rounded-full px-2.5 py-0.5 text-[12px] font-medium ${
                      effectiveDtbBound
                        ? 'bg-[var(--tint)] text-[var(--accent)]'
                        : 'bg-[var(--rail)] text-[var(--muted)]'
                    }`}
                  >
                    {effectiveDtbBound ? '已绑定' : '未绑定'}
                  </span>
                  <button
                    type="button"
                    data-testid="btn-manage-dtb-dev-key"
                    onClick={() => openManageModal('dtb')}
                    className={`inline-flex items-center gap-1 rounded-[9px] px-3 py-1.5 text-[13px] font-medium ${
                      effectiveDtbBound
                        ? 'border border-[var(--line)] bg-[var(--paper)] hover:bg-[var(--hover)]'
                        : 'bg-[var(--primary)] text-white hover:bg-[var(--primary-hover)]'
                    }`}
                  >
                    <span>{effectiveDtbBound ? '管理' : '绑定'}</span>
                    <ChevronRight className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            )}

            <p className="flex items-center gap-1.5 text-[12px] text-[var(--muted)]">
              <LockKeyhole className="h-3.5 w-3.5 shrink-0" />
              <span>个人凭据只供本人使用，按用途隔离存储，缺失时不回退后台或他人密钥。解绑取数凭据后，仍可生成和校验 SQL。</span>
            </p>
          </section>

          {/* Workbench Appearance */}
          <section data-testid="settings-appearance-section" className="space-y-3">
            <h2 className="text-[17px] font-semibold">工作台外观</h2>
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] px-5 py-4">
              <div>
                <h3 className="text-[15px] font-semibold">显示模式</h3>
                <p className="mt-0.5 text-[13px] text-[var(--muted)]">
                  在此浏览器上记住你的选择，切换即时生效。
                </p>
              </div>
              <div
                className="flex items-center rounded-lg border border-[var(--line)] bg-[var(--rail)] p-0.5 text-[13px]"
                role="group"
                aria-label="显示模式"
              >
                <button
                  type="button"
                  onClick={() => setTheme('light')}
                  aria-pressed={theme === 'light'}
                  data-testid="settings-theme-light"
                  className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 transition-colors ${
                    theme === 'light'
                      ? 'bg-[var(--sheet)] font-semibold text-[var(--ink)] shadow-sm'
                      : 'text-[var(--muted)] hover:text-[var(--ink)]'
                  }`}
                >
                  <Sun className="h-3.5 w-3.5" />
                  <span>浅色</span>
                </button>
                <button
                  type="button"
                  onClick={() => setTheme('dark')}
                  aria-pressed={theme === 'dark'}
                  data-testid="settings-theme-dark"
                  className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 transition-colors ${
                    theme === 'dark'
                      ? 'bg-[var(--sheet)] font-semibold text-[var(--ink)] shadow-sm'
                      : 'text-[var(--muted)] hover:text-[var(--ink)]'
                  }`}
                >
                  <Moon className="h-3.5 w-3.5" />
                  <span>深色</span>
                </button>
              </div>
            </div>
          </section>
        </div>
      )}

      {/* Bind / Replace Modal — NEVER echoes existing plaintext secret */}
      <AccessibleModal
        open={modalKind !== null}
        title={modalKind === 'litellm' ? '对话模型凭据 (LiteLLM SK)' : '数仓取数凭据 (DTB Dev Key)'}
        description={
          modalKind === 'litellm'
            ? '用于个人在线对话与模型列表同步，提交后使用 AES-GCM 加密落库。'
            : '仅用于本人授权范围内的只读查询与取样，提交后使用 AES-GCM 加密落库。'
        }
        onClose={() => {
          if (!submitting) {
            setSecretInput('');
            setModalKind(null);
          }
        }}
      >
        <form onSubmit={(e) => void handleSaveCredential(e)} className="space-y-3.5">
          {((modalKind === 'litellm' && effectiveLlmBound) ||
            (modalKind === 'dtb' && effectiveDtbBound)) && (
            <div
              data-testid="modal-bound-masked-state"
              className="flex items-center justify-between gap-2 rounded-xl bg-[var(--tint2)] px-3 py-2.5 text-[13px]"
            >
              <span className="inline-flex items-center gap-2 font-mono">
                <KeyRound className="h-3.5 w-3.5 text-[var(--accent)]" />
                <span>{modalKind === 'litellm' ? effectiveLlmMasked : effectiveDtbMasked}</span>
              </span>
              <span className="rounded-full bg-[var(--tint)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent)]">
                已绑定
              </span>
            </div>
          )}

          {modalKind === 'litellm' && (
            <div>
              <label htmlFor="cred-litellm-base-url" className="block text-[13px] font-medium">
                批准的模型网关地址
              </label>
              <select
                id="cred-litellm-base-url"
                value={baseUrlInput}
                onChange={(e) => setBaseUrlInput(e.target.value)}
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[12px]"
              >
                {approvedGateways.map((gw) => (
                  <option key={gw} value={gw}>
                    {gw}
                  </option>
                ))}
              </select>
            </div>
          )}

          <div>
            <label htmlFor="cred-secret-input" className="block text-[13px] font-medium">
              {((modalKind === 'litellm' && effectiveLlmBound) ||
                (modalKind === 'dtb' && effectiveDtbBound))
                ? '新的密钥值（替换时不回显原值）'
                : '密钥值'}
            </label>
            <input
              id="cred-secret-input"
              data-testid="input-credential-secret"
              type="password"
              autoComplete="off"
              value={secretInput}
              onChange={(e) => setSecretInput(e.target.value)}
              placeholder="输入个人密钥，提交后仅保留脱敏摘要"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[13px]"
            />
          </div>

          {modalError && (
            <div
              role="alert"
              data-testid="modal-credential-error"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {modalError}
            </div>
          )}

          <div className="flex flex-wrap items-center justify-end gap-2 pt-2">
            {((modalKind === 'litellm' && effectiveLlmBound) ||
              (modalKind === 'dtb' && effectiveDtbBound)) && (
              <button
                type="button"
                data-testid="btn-open-unbind-confirm"
                onClick={() => setUnbindConfirmKind(modalKind)}
                className="mr-auto rounded-[9px] border border-red-500/35 px-3 py-1.5 text-[13px] text-red-700 hover:bg-red-500/10 dark:text-red-300"
              >
                解绑凭据
              </button>
            )}

            <button
              type="button"
              data-testid="btn-cancel-credential-modal"
              disabled={submitting}
              onClick={() => {
                setSecretInput('');
                setModalKind(null);
              }}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px] hover:bg-[var(--hover)]"
            >
              取消
            </button>
            <button
              type="submit"
              data-testid="btn-submit-credential-secret"
              disabled={submitting}
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
            >
              {submitting
                ? '提交中…'
                : (modalKind === 'litellm' && effectiveLlmBound) ||
                    (modalKind === 'dtb' && effectiveDtbBound)
                  ? '替换凭据'
                  : '绑定凭据'}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* Dedicated Unbind Impact Confirmation Modal */}
      <AccessibleModal
        open={unbindConfirmKind !== null}
        title={
          unbindConfirmKind === 'litellm'
            ? '确认解绑对话模型凭据？'
            : '确认解绑数仓取数凭据？'
        }
        description={
          unbindConfirmKind === 'litellm'
            ? '解绑后，在线问答发送消息和个人模型同步将暂停（返回 412），重新绑定后可恢复使用。'
            : '解绑后，将无法取样和执行只读 SQL 查询，但仍可正常生成、复制和校验 SQL。'
        }
        onClose={() => !submitting && setUnbindConfirmKind(null)}
      >
        <div data-testid="unbind-confirm-modal" className="space-y-4">
          <div className="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2.5 text-[13px] text-[var(--ink)]">
            {unbindConfirmKind === 'litellm'
              ? '影响说明：缺少个人 LiteLLM SK 时不会回退使用平台或其他用户的密钥，在线问数发送按钮将被禁用。'
              : '影响说明：缺少个人 DTB Dev Key 时不会使用项目 Pull Key 代查业务数据，仅保留 SQL 生成与校验能力。'}
          </div>

          <div className="flex justify-end gap-2">
            <button
              type="button"
              data-testid="btn-cancel-unbind"
              disabled={submitting}
              onClick={() => setUnbindConfirmKind(null)}
              className="rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[13px] hover:bg-[var(--hover)]"
            >
              取消
            </button>
            <button
              type="button"
              data-testid="btn-confirm-unbind"
              disabled={submitting}
              onClick={() => void handleConfirmUnbind()}
              className="rounded-[9px] bg-red-600 px-4 py-1.5 text-[13px] font-medium text-white hover:bg-red-700 disabled:opacity-60"
            >
              {submitting ? '解绑中…' : '确认解绑'}
            </button>
          </div>
        </div>
      </AccessibleModal>
    </div>
  );
}
