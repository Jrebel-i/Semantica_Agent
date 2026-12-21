import { ArrowLeft, Check } from 'lucide-react';
import { StatusBadge } from './ui/StatusBadge';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { SessionData } from '../lib/authApi';
import {
  bindPersonalDtbDevKey, bindPersonalLiteLlmSk, fetchPersonalCredentials,
  unbindPersonalDtbDevKey, unbindPersonalLiteLlmSk, type PersonalCredentialsData,
} from '../lib/credentialsApi';
import type { ProjectItem } from '../lib/projectsApi';
import { buildWorkbenchPath } from '../lib/routes';
import { AccessibleModal } from './AccessibleModal';
import { PersonalEnvVarsPanel } from './PersonalEnvVarsPanel';
import { PersonalMcpSaPanel } from './PersonalMcpSaPanel';
import { PersonalModelsPanel } from './PersonalModelsPanel';
import type { PersonalModels } from './usePersonalModels';
import { PersonalSkillsPanel } from './PersonalSkillsPanel';
import { useTheme } from './ThemeProvider';
import { usePageDirty, useUnsavedChanges } from './UnsavedChanges';

const tabs = [
  ['account', '账户与外观'], ['credentials', '个人凭据'], ['models', '模型偏好'],
  ['skills', '个人技能'], ['env_vars', '环境变量'], ['mcp_sa', '本地接入'],
] as const;
type Section = typeof tabs[number][0];
const control = 'max-w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 text-sm hover:bg-[var(--tint)] disabled:opacity-50';
const primary = 'rounded-lg bg-[var(--primary)] px-4 py-2 text-sm font-medium text-white disabled:opacity-50';

interface Props {
  models: PersonalModels;
  session: SessionData | null;
  projectId: string | null;
  activeProject: ProjectItem | null;
  onRefreshSession?: () => Promise<void> | void;
  onLogout?: () => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function PersonalSettingsPanel(props: Props) {
  const { session, projectId, models, onUnauthorized } = props;
  const navigate = useNavigate();
  const { state } = useLocation();
  const initialAgent = state?.modelAgent;
  const [section, setSection] = useState<Section>(
    state?.section === 'credentials' ? 'credentials' : typeof initialAgent === 'string' ? 'models' : state?.skills ? 'skills' : 'account',
  );
  const pageDirty = usePageDirty();
  function switchSection(next: Section, moveFocus = false) {
    if (section === next) return;
    if (pageDirty() && !window.confirm('切换栏目将放弃未保存的更改，继续吗？')) return;
    setSection(next);
    if (moveFocus) document.getElementById(`settings-${next}`)?.focus();
  }
  function returnToAsk() {
    navigate(buildWorkbenchPath({ projectId, view: 'ask' }));
  }
  const back = <><ArrowLeft size={16} aria-hidden="true" />返回问数</>;
  return <div data-testid="personal-settings-panel" className="mx-auto min-w-0 space-y-5 text-[var(--ink)] [overflow-wrap:anywhere]">
    <h1 className="text-[26px] font-semibold tracking-tight">个人设置</h1>
    <div data-testid="settings-mobile-bar" className="flex items-center justify-between gap-2 min-[721px]:hidden">
      <button data-testid="btn-settings-return-workbench" onClick={returnToAsk} className={control + ' flex items-center gap-1'}>{back}</button>
      <select aria-label="切换设置页面" data-testid="settings-mobile-select" className={control}
        value={section} onChange={e => switchSection(e.target.value as Section)}>
        {tabs.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select>
    </div>
    <div className="hidden items-center justify-between gap-3 border-b border-[var(--line)] min-[721px]:flex">
      <div role="tablist" aria-label="个人设置栏目" className="flex min-w-0 gap-6 overflow-x-auto whitespace-nowrap max-[720px]:hidden">
        {tabs.map(([id, label], index) => <button key={id} id={`settings-${id}`} role="tab"
          data-testid={`settings-tab-${id}`} aria-controls="personal-section" aria-selected={section === id}
          tabIndex={section === id ? 0 : -1} onClick={() => switchSection(id, false)}
          className="border-b-[2.5px] border-transparent px-0.5 py-2.5 text-[14px] text-[var(--muted)] outline-offset-[-3px] transition-colors hover:text-[var(--ink)] aria-selected:border-[var(--accent)] aria-selected:font-semibold aria-selected:text-[var(--accent)]"
          onKeyDown={event => {
            const count = tabs.length;
            const next = { ArrowRight: (index + 1) % count, ArrowLeft: (index + count - 1) % count,
              Home: 0, End: count - 1 }[event.key];
            if (next === undefined) return;
            event.preventDefault();
            switchSection(tabs[next][0], true);
          }}>{label}</button>)}
      </div>
      <button data-testid="btn-settings-return-desktop" onClick={returnToAsk}
        className="hidden shrink-0 items-center gap-1 rounded-lg px-2 py-1 text-sm text-[var(--sub)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--accent)] min-[721px]:flex">{back}</button>
    </div>
    <div id="personal-section" role="tabpanel" aria-labelledby={`settings-${section}`} tabIndex={0}>
      {section === 'account' && session && <Account session={session} onLogout={props.onLogout} />}
      {section === 'credentials' && <Credentials {...props} />}
      {section === 'models' && <PersonalModelsPanel models={models} initialAgent={initialAgent} onBind={() => switchSection('credentials')} />}
      {section === 'skills' && <PersonalSkillsPanel onUnauthorized={onUnauthorized}
        onImported={state?.skills && projectId ? skillId => navigate(buildWorkbenchPath({projectId, view:'ask'}), {
          state: {focusSkill: skillId}, replace: true,
        }) : undefined} />}
      {section === 'env_vars' && <PersonalEnvVarsPanel onUnauthorized={onUnauthorized} />}
      {section === 'mcp_sa' && <PersonalMcpSaPanel {...{ session, projectId, onUnauthorized }} />}
    </div>
  </div>;
}

function Account({ session, onLogout }: { session: SessionData; onLogout: Props['onLogout'] }) {
  const { theme, setTheme } = useTheme();
  const { user } = session;
  const name = user.display_name || user.username;
  return <>
    <section data-testid="settings-identity-card" className="flex flex-wrap items-center gap-4 border-b border-[var(--line)] py-6">
      <span className="grid size-14 place-items-center rounded-full bg-[var(--primary)] text-xl text-white">{name?.[0]}</span>
      <div className="min-w-0 flex-1">
        <h2 className="text-xl font-semibold">{name}</h2>
        <p className="text-sm text-[var(--muted)]">@{user.username} · {user.role_name} · {user.auth_method === 'password' ? '本地账号登录' : '钉钉登录'}</p>
        <p className="mt-1 text-sm text-[var(--muted)]">获准项目 · {session.authorized_projects?.map(p => p.name).join('、') || '暂无'}</p>
      </div>
      {onLogout && <button className={control} onClick={onLogout}>退出当前会话</button>}
    </section>
    <section data-testid="settings-appearance-section" className="space-y-3 py-6">
      <h2 className="text-lg font-semibold">工作台外观</h2>
      <div role="group" aria-label="显示模式" className="appearance flex gap-[18px] max-[720px]:gap-2.5">
        {(['light', 'dark'] as const).map(mode => <button key={mode} onClick={() => setTheme(mode)}
          className="min-w-0 w-[180px] rounded-[11px] border border-[var(--line)] p-1.5 pb-px text-sm aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold aria-pressed:text-[var(--accent)]"
          aria-pressed={theme === mode} data-testid={`settings-theme-${mode}`}>
          <span aria-hidden="true" className={mode === 'dark' ? 'swatch night' : 'swatch'}>
            <span><i/><i/><i/></span>
            <span><i/><i/><i/></span>
          </span>
          <span className="flex items-center justify-between p-[7px]">
            {mode === 'light' ? '浅色' : '深色'}
            {theme === mode && <Check aria-hidden="true" size={17}/>}
          </span>
        </button>)}
      </div>
    </section>
  </>;
}

const labels = { litellm: '对话模型 (LiteLLM SK)', dtb: '数仓取数 (DTB Dev Key)' };
type Kind = keyof typeof labels;

function Credentials({ activeProject, models, onRefreshSession, onUnauthorized }: Props) {
  const [data, setData] = useState<PersonalCredentialsData | null>(null);
  const [failure, setFailure] = useState('');
  const [notice, setNotice] = useState('');
  const [kind, setKind] = useState<Kind | null>(null);
  const [secret, setSecret] = useState('');
  const [gateway, setGateway] = useState('');
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const guard = useRef(new RequestGenerationGuard());
  const load = useCallback(async () => {
    const { signal } = guard.current.next();
    setFailure('');
    const result = await fetchPersonalCredentials(signal);
    if (signal.aborted || result.aborted) return;
    if (result.kind === 'unauthorized') return onUnauthorized?.(result);
    if (!result.ok || typeof result.data?.litellm_sk_bound !== 'boolean' || typeof result.data.dtb_dev_key_bound !== 'boolean') {
      setFailure(`无法读取凭据状态。请求号 ${result.requestId ?? '未知'}`);
      return;
    }
    setData(result.data);
  }, [onUnauthorized]);
  useEffect(() => {
    const current = guard.current;
    void load();
    return () => current.abort();
  }, [load]);
  const gateways = data?.approved_litellm_base_urls ?? [];
  const currentUrl = data?.litellm_base_url;
  const initial = currentUrl ?? gateways[0] ?? '';
  const bound = { litellm: data?.litellm_sk_bound, dtb: data?.dtb_dev_key_bound };
  const llm = kind === 'litellm';
  const dirty = !!kind && (!!secret || (llm && gateway !== initial));
  useUnsavedChanges(dirty);
  function requestClose() {
    if (!busy && (!dirty || window.confirm('放弃未保存的凭据更改？'))) close();
  }
  function close() {
    setConfirm(false);
    setKind(null);
    setSecret('');
    setError('');
  }
  async function submit(remove: boolean) {
    if (!kind || busy) return;
    if (!remove && !secret.trim()) return setError('请输入新的凭据值。');
    if (!remove && llm && !gateways.includes(gateway)) return setError('请先选择获批网关。');
    setBusy(true);
    setError('');
    const result = remove
      ? await (llm ? unbindPersonalLiteLlmSk() : unbindPersonalDtbDevKey())
      : await (llm ? bindPersonalLiteLlmSk({ base_url: gateway, api_key: secret }) : bindPersonalDtbDevKey({ dev_key: secret }));
    setBusy(false);
    setConfirm(false);
    if (result.aborted) return;
    if (result.kind === 'unauthorized') return onUnauthorized?.(result);
    if (!result.ok || result.data?.bound !== !remove) {
      setError(`操作未确认，请核对凭据后重试。请求号 ${result.requestId ?? '未知'}`);
      return;
    }
    close();
    setNotice(`${labels[kind]}${remove ? '已解绑' : '已加密保存'}。`);
    if (llm) void models.reload();
    await Promise.all([load(), onRefreshSession?.()]);
  }
  return <section data-testid="settings-credentials-section" className="space-y-4 text-sm">
    <h2 className="text-lg font-semibold">个人凭据</h2>
    <p className="text-[var(--muted)]">个人问数模型凭据仅用于本人问答和模型同步。平台统一配置迁移与核对模型，不使用个人密钥。</p>
    {notice && <p role="status" data-testid="settings-action-banner" className="rounded-lg bg-[var(--tint)] p-3">{notice}</p>}
    {failure ? <p role="alert">{failure} <button className={control} onClick={() => void load()}>重试</button></p> :
      !data ? <p role="status">正在核对凭据绑定状态…</p> : (['litellm', 'dtb'] as const).map(id => {
        const suffix = id === 'litellm' ? 'litellm-sk' : 'dtb-dev-key';
        return <div key={id} data-testid={`cred-row-${id}`} className="flex flex-wrap items-center gap-3 border-b border-[var(--line)] py-4">
          <div className="min-w-40 flex-1">
            <h3 className="font-semibold">{labels[id]}</h3>
            <p className="mt-1 text-[var(--muted)]">{id === 'litellm' ? '使用本人获批的模型网关。' : activeProject?.type === 'knowledge_only' ? '当前为纯知识项目，无需取数凭据。' : '仅按本人权限取样和执行只读查询。'}</p>
          </div>
          <span data-testid={`status-${suffix}`}>
            <StatusBadge tone={bound[id] ? 'green' : 'amber'}>{bound[id] ? '已绑定' : '未绑定'}</StatusBadge>
          </span>
          <button data-testid={`btn-manage-${suffix}`} className={bound[id] ? control : primary}
            onClick={() => { setKind(id); setGateway(initial); setNotice(''); }}>{bound[id] ? '管理' : '绑定'}</button>
        </div>;
      })}
    <AccessibleModal open={!!kind} title={kind ? labels[kind] : ''}
      onClose={requestClose}>
      {kind && <form className="space-y-4" onSubmit={(event: FormEvent) => { event.preventDefault(); void submit(false); }}>
        {llm && <label className="block">批准的模型网关地址
          <select className={control + ' mt-1 block w-full'} value={gateway} onChange={e => setGateway(e.target.value)}>
            {!gateways.includes(initial) && <option value={initial} disabled>{gateways.length ? '原网关不可用，请重新选择' : '暂无获批网关'}</option>}
            {gateways.map(url => <option key={url} value={url}>{url}{url === currentUrl ? '（当前）' : ''}</option>)}
          </select>
        </label>}
        <label className="block">{bound[kind] ? '新的密钥值（替换后原值失效）' : '密钥值'}
          <input data-testid="input-credential-secret" data-initial-focus className={control + ' mt-1 block w-full'} type="password"
            autoComplete="new-password" disabled={busy} value={secret} onChange={e => setSecret(e.target.value)} />
        </label>
        {error && <p role="alert">{error}</p>}
        <div className="flex flex-wrap justify-end gap-2">
          {bound[kind] && <button type="button" className={control + ' mr-auto'} disabled={busy} data-testid="btn-open-unbind-confirm" onClick={() => setConfirm(true)}>解绑凭据</button>}
          <button type="button" data-testid="btn-cancel-credential-modal" className={control} disabled={busy} onClick={requestClose}>取消</button>
          <button className={primary} disabled={busy} data-testid="btn-submit-credential-secret">{bound[kind] ? '替换凭据' : '绑定凭据'}</button>
        </div>
      </form>}
    </AccessibleModal>
    <AccessibleModal open={confirm} title={llm ? '确认解绑对话模型凭据？' : '确认解绑数仓取数凭据？'} onClose={() => !busy && setConfirm(false)}>
      <div data-testid="unbind-confirm-modal">
        <p>{llm ? '解绑后暂停在线问答和模型同步（412），重新绑定后可恢复。' : '解绑后无法取样或执行查询，仍可生成、复制和校验 SQL。'}</p>
        <div className="mt-4 flex justify-end gap-2">
          <button className={control} data-initial-focus data-testid="btn-cancel-unbind" disabled={busy} onClick={() => setConfirm(false)}>取消</button>
          <button className={primary} data-testid="btn-confirm-unbind" disabled={busy} onClick={() => void submit(true)}>确认解绑</button>
        </div>
      </div>
    </AccessibleModal>
  </section>;
}
