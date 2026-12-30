import { FormActions, FormError, SelectField, TextField, TextareaField } from './ui/FormControls';
import { Button } from './ui/Button';
import { Panel } from './ui/Panel';
import { PageHeader } from './ui/PageHeader';
import { StatusBadge, type StatusBadgeProps } from './ui/StatusBadge';
import { Notice } from './ui/Notice';
import { Toolbar } from './ui/Toolbar';
import { migrationModelIssues, ModelReadiness, PlatformModelBudgets } from './PlatformModelBudgets';
import {
  Activity,
  CheckCircle2,
  RefreshCw,
  Sliders,
} from 'lucide-react';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { isPlatformAdmin } from '../lib/rbac';
import type { SessionData } from '../lib/authApi';
import { useOperationAccess } from './useOperationAccess';
import { useUnsavedChanges } from './UnsavedChanges';
import { useDraftDismissal } from './useDraftDismissal';
import { modelLabel, operationFailure } from './operationLabels';
import { RequestGenerationGuard } from '../lib/apiClient';
import {
  changeAdminPassword,
  fetchAgentRunners,
  fetchInfraServices,
  fetchModelCapabilities,
  fetchPlatformSkConfig,
  runInfraServiceHealthcheck,
  updateInfraService,
  updatePlatformSkConfig,
  type AgentRunnerItem,
  type InfraServiceItem,
  type ModelCapabilityItem,
  modelSlotError,
  type PlatformSkConfigData,
} from '../lib/operationsApi';
import { AccessibleModal } from './AccessibleModal';
import { AgentRunnersModelsSection } from './AgentRunnersModelsSection';
import { SearchBackendStatus, PostgresDetails, type SearchBackends } from './SearchBackendStatus';
import { ActionBanner, RequestStateView, toErrorState, usePanelFeedback } from './RequestStateView';

type SecretAction = 'keep' | 'replace' | 'clear';

interface PlatformAdminPanelProps {
  session: SessionData;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
  onPasswordChanged?: () => Promise<void> | void;
}

const INFRA_STATUS_META: Record<string, { label: string; tone: StatusBadgeProps['tone'] }> = {
  unconfigured: { label: '未配置', tone: 'neutral' },
  healthy: { label: '可用', tone: 'green' },
  degraded: { label: '降级', tone: 'amber' },
  unhealthy: { label: '异常', tone: 'danger' },
  unknown: { label: '未知', tone: 'amber' },
};

export function PlatformAdminPanel(props: PlatformAdminPanelProps) {
  if (!isPlatformAdmin(props.session)) return <p role="alert">无平台管理权限。</p>;
  return <PlatformConfiguration key={props.session.session_id} {...props} />;
}

function PlatformConfiguration({
  session,
  onUnauthorized,
  onPasswordChanged,
}: PlatformAdminPanelProps) {
  const [platformConfig, setPlatformConfig] = useState<PlatformSkConfigData | null>(null);
  const [projects, setProjects] = useState<SearchBackends>([]);
  const [infraServices, setInfraServices] = useState<InfraServiceItem[]>([]);
  const [agentRunners, setAgentRunners] = useState<AgentRunnerItem[]>([]);
  const [modelCapabilities, setModelCapabilities] = useState<ModelCapabilityItem[]>([]);
  const { loading, setLoading, loadError, setLoadError, banner, setBanner } = usePanelFeedback();

  // Admin password form state
  const [oldPassword, setOldPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [savingPassword, setSavingPassword] = useState(false);

  // Platform SK form state
  const [baseUrl, setBaseUrl] = useState('');
  const [distillModel, setDistillModel] = useState<string|null>(null);
  const [verifyModel, setVerifyModel] = useState<string|null>(null);
  const [secondaryVerifyModel, setSecondaryVerifyModel] = useState<string|null>(null);
  const configGeneration=useRef(0);
  const [platformSecretAction, setPlatformSecretAction] = useState<SecretAction>('keep');
  const [platformApiKey, setPlatformApiKey] = useState('');
  const [savingPlatformSk, setSavingPlatformSk] = useState(false);

  // Infra probing & edit modal state
  const [probingServiceId, setProbingServiceId] = useState<string | null>(null);
  const [editingService, setEditingService] = useState<InfraServiceItem | null>(null);
  const [editEndpoint, setEditEndpoint] = useState('');
  const [editParamsJson, setEditParamsJson] = useState('{}');
  const [editSecretAction, setEditSecretAction] = useState<SecretAction>('keep');
  const [editAccessSecret, setEditAccessSecret] = useState('');
  const [editError, setEditError] = useState<string | null>(null);
  const [savingInfra, setSavingInfra] = useState(false);
  const [confirmPlatformSkAction, setConfirmPlatformSkAction] = useState<'clear' | 'replace' | null>(null);
  const [confirmInfraSecretAction, setConfirmInfraSecretAction] = useState<'clear' | 'replace' | null>(null);
  const platformSkFormRef = useRef<HTMLFormElement | null>(null);
  const infraFormRef = useRef<HTMLFormElement | null>(null);
  const pendingPlatformSkFocusRestoreRef = useRef(false);
  const pendingInfraFocusRestoreRef = useRef(false);

  const guardRef = useRef(new RequestGenerationGuard());

  const {deny,denied}=useOperationAccess(onUnauthorized);
  useUnsavedChanges(!denied && !!(oldPassword || newPassword || confirmPassword || platformSecretAction!=='keep' ||
    (platformConfig && (baseUrl!==platformConfig.base_url || distillModel!==null || verifyModel!==null || secondaryVerifyModel!==null))));
  const infraExit = useDraftDismissal(!denied && !!editingService && !!(editEndpoint || editParamsJson!=='{}' || editSecretAction!=='keep'),savingInfra,()=>{
    setConfirmInfraSecretAction(null);
    setEditingService(null);
    setEditAccessSecret('');
    setEditEndpoint('');
    setEditParamsJson('{}');
    setEditSecretAction('keep');
  });

  const migrationIssues = platformConfig ? migrationModelIssues(platformConfig) : [];
  const syncPlatformForm = useCallback((cfg: PlatformSkConfigData) => {
    setBaseUrl(cfg.base_url);
    setDistillModel(null);
    setVerifyModel(null);
    setSecondaryVerifyModel(null);
    setPlatformSecretAction('keep');
    setPlatformApiKey('');
  }, []);

  const loadAll = useCallback(async () => {
    const epoch=++configGeneration.current;
    const { generation, signal } = guardRef.current.next();
    setLoading(true);
    setLoadError(null);
    const [platRes, infraRes, runnersRes, capsRes] = await Promise.all([
      fetchPlatformSkConfig(signal),
      fetchInfraServices(signal),
      fetchAgentRunners(signal),
      fetchModelCapabilities(signal),
    ]);
    if (
      epoch!==configGeneration.current || !guardRef.current.isCurrent(generation) ||
      platRes.aborted ||
      infraRes.aborted ||
      runnersRes.aborted ||
      capsRes.aborted
    ) {
      return;
    }
    setLoading(false);

    for (const r of [platRes, infraRes, runnersRes, capsRes]) {
      if (deny(r)) return;
    }
    if (!platRes.ok || !platRes.data) return setLoadError(toErrorState(platRes));
    if (!infraRes.ok || !infraRes.data) return setLoadError(toErrorState(infraRes));
    if (!runnersRes.ok || !runnersRes.data) return setLoadError(toErrorState(runnersRes));
    if (!capsRes.ok || !capsRes.data) return setLoadError(toErrorState(capsRes));

    setPlatformConfig(platRes.data);
    syncPlatformForm(platRes.data);
    setProjects(infraRes.data.search_backends ?? []);
    setInfraServices(infraRes.data.items ?? []);
    setAgentRunners(runnersRes.data.items ?? []);
    const cfg=platRes.data;
    const caps=capsRes.data;
    setModelCapabilities(caps.platform_config_version===cfg.version && caps.platform_gateway_base_url===cfg.base_url ?
      (caps.items ?? []).filter(row=>row.gateway_config_version===cfg.version && row.gateway_base_url===cfg.base_url) : []);
  }, [deny, syncPlatformForm]);

  useEffect(() => {
    void loadAll();
    const guard = guardRef.current;
    return () => {
      guard.abort();
    };
  }, [loadAll]);

  useLayoutEffect(() => {
    if (savingPlatformSk || !pendingPlatformSkFocusRestoreRef.current) return;
    pendingPlatformSkFocusRestoreRef.current = false;
    if (document.querySelector('[role="dialog"][aria-modal="true"]')) return;
    const active = document.activeElement as HTMLElement | null;
    if (active && active !== document.body && active !== document.documentElement) {
      return;
    }
    const btn = platformSkFormRef.current?.querySelector<HTMLElement>(
      '[data-testid="btn-save-platform-sk"]',
    );
    if (btn && btn.isConnected && !btn.matches(':disabled')) {
      btn.focus();
    }
  }, [savingPlatformSk]);

  useLayoutEffect(() => {
    if (savingInfra || !pendingInfraFocusRestoreRef.current) return;
    pendingInfraFocusRestoreRef.current = false;
    if (!editingService) return;
    const editDialog = infraFormRef.current?.closest<HTMLElement>('[role="dialog"][aria-modal="true"]');
    const openModals = document.querySelectorAll('[role="dialog"][aria-modal="true"]');
    if (!editDialog || openModals.length !== 1 || openModals[0] !== editDialog) return;
    const active = document.activeElement as HTMLElement | null;
    if (
      active &&
      active !== document.body &&
      active !== document.documentElement &&
      active !== editDialog &&
      (!editDialog.contains(active) || active.matches('input, select, textarea'))
    ) {
      return;
    }
    const target =
      infraFormRef.current?.querySelector<HTMLElement>(
        '[data-testid="btn-submit-infra-save"]',
      ) ??
      infraFormRef.current?.querySelector<HTMLElement>(
        'input:not([disabled]), select:not([disabled]), textarea:not([disabled]), button:not([disabled])',
      );
    if (target && target.isConnected && !target.matches(':disabled')) {
      target.focus();
    }
  }, [savingInfra, editingService]);

  const [refreshingInfra,setRefreshingInfra]=useState(false);
  const [passwordBanner, setPasswordBanner] = useState<typeof banner>(null);
  const [infraBanner, setInfraBanner] = useState<typeof banner>(null);
  const [probeBanner, setProbeBanner] = useState<typeof banner>(null);
  const refreshInfra = async () => {
    if (refreshingInfra || savingInfra || probingServiceId) return;
    const {signal}=guardRef.current.next();
    setRefreshingInfra(true);
    const res=await fetchInfraServices(signal);
    if(signal.aborted || deny(res)) return;
    setRefreshingInfra(false);
    if(!res.ok || !res.data) return setInfraBanner({kind:'error',text:operationFailure(res)});
    setInfraBanner({kind:'ok',text:'已刷新服务状态，未发起新探测。'});
    setProbeBanner(null);
    setProjects(res.data.search_backends ?? []);
    setInfraServices(res.data.items ?? []);
  };

  const handleChangePassword = async (event: FormEvent) => {
    event.preventDefault();
    if (session.user.auth_method !== 'password' || savingPassword) return;
    if (!oldPassword || !newPassword) {
      setPasswordBanner({ kind: 'error', text: '请输入当前密码与新密码。' });
      return;
    }
    if (newPassword !== confirmPassword) {
      setPasswordBanner({ kind: 'error', text: '两次输入的新密码不一致。' });
      return;
    }
    setSavingPassword(true);
    setPasswordBanner(null);
    const res = await changeAdminPassword({
      old_password: oldPassword,
      new_password: newPassword,
    });
    setSavingPassword(false);
    setOldPassword('');
    setNewPassword('');
    setConfirmPassword('');
    if (deny(res)) return;
    if (!res.ok || !res.data) {
      setPasswordBanner({kind:'error',text:operationFailure(res)});
      return;
    }
    setPasswordBanner({
      kind: 'ok',
      text: `管理员密码已修改，已撤销 ${res.data.revoked_sessions_count} 个旧登录态，即将返回登录页…`,
    });
    if (onPasswordChanged) {
      await Promise.resolve(onPasswordChanged());
    } else {
      onUnauthorized?.({
        code: 'AUTH_TOKEN_EXPIRED',
        message: '管理员密码已修改并撤销全部旧会话，请使用新密码重新登录。',
        requestId: res.requestId,
      });
    }
  };

  const getValidatedPlatformSlots = () => {
    if (!platformConfig) return null;
    if (platformSecretAction === 'replace' && !platformApiKey.trim()) {
      setBanner({ kind: 'error', text: '选择替换密钥时请输入新的 Platform SK。' });
      return null;
    }
    const slots = {
      default_distill_model: (distillModel ?? platformConfig.default_distill_model ?? '').trim(),
      default_verify_model: (verifyModel ?? platformConfig.default_verify_model ?? '').trim(),
      secondary_verify_model: (secondaryVerifyModel ?? platformConfig.secondary_verify_model ?? '').trim(),
    };
    const problem = modelSlotError(slots);
    if (problem) {
      setBanner({ kind: 'error', text: problem });
      return null;
    }
    return slots;
  };

  const executeSavePlatformSk = async () => {
    if (savingPlatformSk || !platformConfig) return;
    const slots = getValidatedPlatformSlots();
    if (!slots) return;
    const epoch=++configGeneration.current;
    setSavingPlatformSk(true);
    setBanner(null);
    const res = await updatePlatformSkConfig({
      base_url: baseUrl.trim(),
      api_key: platformSecretAction === 'replace' ? platformApiKey.trim() : null,
      secret_action: platformSecretAction,
      ...slots,
      expected_version: platformConfig?.version ?? null,
    });
    if (deny(res) || epoch!==configGeneration.current) return;
    setSavingPlatformSk(false);
    setPlatformApiKey('');
    if (!res.ok || !res.data) {
      setBanner({kind:'error',text:(res.httpStatus === 409 ? '配置版本已变化，请重新加载后核对。' : '') + operationFailure(res)});
      return;
    }
    const cfg=res.data;
    setPlatformConfig(cfg);
    syncPlatformForm(cfg);
    setModelCapabilities([]);
    const refreshedCaps = await fetchModelCapabilities();
    if (deny(refreshedCaps) || epoch!==configGeneration.current) return;
    const caps=refreshedCaps.data;
    if (refreshedCaps.ok && caps?.platform_config_version===cfg.version && caps.platform_gateway_base_url===cfg.base_url) {
      // Probes completed after this refresh started take precedence for their model.
      setModelCapabilities(probed=>[...probed,...(caps.items ?? []).filter(row=>row.gateway_config_version===cfg.version &&
        row.gateway_base_url===cfg.base_url && !probed.some(newer=>newer.model_id===row.model_id))]);
    } else {
      return setBanner({kind:'error', text:'平台配置已保存，能力快照刷新失败。'+operationFailure(refreshedCaps)});
    }
    setBanner({
      kind: 'ok',
      text: `Platform SK 与后台模型配置已保存（v${res.data.version}，密钥状态：${res.data.bound ? '已绑定' : '未绑定'}）。`,
    });
  };

  const handleSavePlatformSk = async (event: FormEvent) => {
    event.preventDefault();
    if (savingPlatformSk || !platformConfig) return;
    const slots = getValidatedPlatformSlots();
    if (!slots) return;
    if (platformSecretAction === 'clear' || (platformSecretAction === 'replace' && platformConfig.bound)) {
      setConfirmPlatformSkAction(platformSecretAction);
      return;
    }
    await executeSavePlatformSk();
  };

  const openEditInfraModal = (svc: InfraServiceItem) => {
    setConfirmInfraSecretAction(null);
    setEditingService(svc);
    setEditEndpoint('');
    setEditParamsJson('{}');
    setEditSecretAction('keep');
    setEditAccessSecret('');
    setEditError(null);
  };

  const validateInfraInputs = (): Record<string, unknown> | null => {
    let parsedParams: Record<string, unknown> = {};
    try {
      const raw = JSON.parse(editParamsJson);
      if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
        parsedParams = raw as Record<string, unknown>;
      } else {
        setEditError('服务参数必须是 JSON 对象。');
        return null;
      }
    } catch {
      setEditError('服务参数 JSON 语法无效，请检查格式。');
      return null;
    }
    if (editSecretAction === 'replace' && !editAccessSecret.trim()) {
      setEditError('选择替换凭据时请输入新的服务密钥。');
      return null;
    }
    return parsedParams;
  };

  const executeSaveInfraService = async () => {
    if (!editingService || savingInfra) return;
    const parsedParams = validateInfraInputs();
    if (!parsedParams) return;

    setSavingInfra(true);
    setEditError(null);
    const res = await updateInfraService(editingService.service_id, {
      endpoint: editEndpoint.trim() || editingService.endpoint,
      params: parsedParams,
      secret_action: editSecretAction,
      access_secret: editSecretAction === 'replace' ? editAccessSecret.trim() : null,
      expected_version: editingService.version,
    });
    setSavingInfra(false);
    setEditAccessSecret('');
    if (deny(res)) return;
    if (!res.ok || !res.data || res.data.service_id!==editingService.service_id) {
      setEditError((res.httpStatus === 409 ? '配置版本已变化，请刷新服务状态后重新编辑。' : '') + operationFailure(res));
      return;
    }

    const updated = res.data;
    setEditingService(null);
    setEditEndpoint('');
    setEditParamsJson('{}');
    setEditSecretAction('keep');
    setProbeBanner(null);
    if (updated.service_id === 'embedding') {
      const refreshed = await fetchInfraServices();
      if (deny(refreshed)) return;
      if (refreshed.ok && refreshed.data) setProjects(refreshed.data.search_backends ?? []);
    }
    setInfraServices((prev) =>
      prev.map((item) => (item.service_id === updated.service_id && item.version <= updated.version ? updated : item)),
    );
    setInfraBanner({
      kind: 'ok',
      text: updated.endpoint?.trim()
        ? `${updated.display_name} 已通过候选连通验证并保存（v${updated.version}）。`
        : `${updated.display_name} 配置已保存（v${updated.version}，当前未配置端点，未执行连通探测）。`,
    });
  };

  const handleSaveInfraService = async (event: FormEvent) => {
    event.preventDefault();
    if (!editingService || savingInfra) return;
    const parsedParams = validateInfraInputs();
    if (!parsedParams) return;
    if (editSecretAction === 'clear' || (editSecretAction === 'replace' && editingService.secret_bound)) {
      setConfirmInfraSecretAction(editSecretAction);
      return;
    }
    await executeSaveInfraService();
  };

  const handleProbeInfra = async (svc: InfraServiceItem) => {
    setProbingServiceId(svc.service_id);
    setProbeBanner(null);
    const res = await runInfraServiceHealthcheck(svc.service_id);
    setProbingServiceId(null);
    if (deny(res)) return;
    if (!res.ok || !res.data || res.data.service_id!==svc.service_id) {
      setProbeBanner({kind:'error',text:`${svc.display_name} 探测失败。` + operationFailure(res)});
      return;
    }
    const updated = res.data;
    setInfraServices((prev) =>
      prev.map((item) => (item.service_id === updated.service_id && item.version <= updated.version ? updated : item)),
    );
    setProbeBanner({
      kind: updated.health_status === 'healthy' ? 'ok' : 'error',
      text: `${updated.display_name} 探测完成：状态 ${INFRA_STATUS_META[updated.health_status]?.label ?? '未知'}${updated.last_latency_ms !== null && updated.last_latency_ms !== undefined ? `（${updated.last_latency_ms}ms）` : ''}。${res.requestId ? ' request_id: '+res.requestId : ''}`,
    });
  };

  if (denied) return <RequestStateView state={denied}/>;
  if (loading && !platformConfig) {
    return <RequestStateView state={{ kind: 'loading', label: '正在加载平台与基础设施配置…' }} />;
  }

  if (loadError) return <RequestStateView state={{
    ...loadError, message: '平台配置暂时无法读取，请重试。', onRetry: () => void loadAll(),
  }} />;

  const approvedGateways = platformConfig?.approved_base_urls ?? [];
  const hasEffectiveInfraEndpoint = Boolean(
    editEndpoint.trim() || editingService?.endpoint?.trim(),
  );

  return (
    <div data-testid="platform-admin-panel" className="space-y-6 [overflow-wrap:anywhere] [&_select]:max-w-full [&_div]:min-w-0">
      <PageHeader as="h2" compact title="平台与基础设施" badge={<StatusBadge tone="info">全平台</StatusBadge>}
        subtitle="平台默认模型和预算适用于所有项目的后台任务。个人问数与评测使用个人设置中的模型和凭据。" />
      <nav aria-label="平台配置快速目录" className="border-b border-[var(--line)] pb-2">
        <Toolbar>
          <a className="wb-btn" href="#platform-models">后台模型与预算</a>
          <a className="wb-btn" href="#platform-runners">Agent 运行器</a>
          <a className="wb-btn" href="#platform-probes">模型能力探测</a>
          <a className="wb-btn" href="#platform-infra">基础设施配置</a>
          {session.user.auth_method === 'password' && <a className="wb-btn" href="#platform-password">管理员密码</a>}
        </Toolbar>
      </nav>
      <Panel id="platform-models" tabIndex={-1} className="scroll-mt-4 space-y-5" title="后台模型与 Platform SK 配置"
        badge={<StatusBadge dot tone={platformConfig?.bound ? 'green' : 'amber'} data-testid="platform-sk-bound-badge">
          {platformConfig?.bound ? '已绑定' : '未绑定 Platform SK'}</StatusBadge>}
        actions={<code>v{platformConfig?.version}</code>}>
      <form ref={platformSkFormRef} data-testid="platform-sk-section" onSubmit={e => void handleSavePlatformSk(e)} className="space-y-4">
        <fieldset disabled={savingPlatformSk} className="grid min-w-0 gap-4 grid-cols-2">
          <SelectField
            id="plat-base-url" data-testid="select-platform-gateway" label="批准的网关地址" mono
            value={approvedGateways.indexOf(baseUrl)}
            onChange={e => setBaseUrl(approvedGateways[Number(e.target.value)])}
          >
            {!approvedGateways.includes(baseUrl) && <option value={-1} disabled>未选择可用网关</option>}
            {approvedGateways.map((gw,index) => (
              <option key={gw} value={index}>
                网关 {index+1}{gw===platformConfig?.base_url?'（当前生效）':''}
              </option>
            ))}
          </SelectField>

          <SelectField
            id="plat-secret-action" data-testid="select-platform-secret-action" label="Platform SK 密钥动作"
            value={platformSecretAction}
            onChange={(e) => {
              setPlatformSecretAction(e.target.value as SecretAction);
              setPlatformApiKey('');
            }}
          >
            <option value="keep">保留现有密钥（修改其他字段不清空）</option>
            <option value="replace">替换或绑定新密钥</option>
            <option value="clear">清除已保存密钥</option>
          </SelectField>

          <div className="col-span-2 grid min-w-0 grid-cols-3 gap-3 [overflow-wrap:anywhere]">
          <TextField
            id="plat-distill-model" data-testid="input-platform-distill-model" label="默认蒸馏/生成模型" mono
            disabled={savingPlatformSk} value={distillModel ?? ''} onValue={setDistillModel}
            placeholder={distillModel===null && platformConfig?.default_distill_model ? '保留当前模型' : '迁移需要推理模型'}
          >
            {platformConfig?.default_distill_model && <p>当前 · {modelLabel(platformConfig.default_distill_model)} <Button variant="ghost" size="sm" onClick={()=>setDistillModel('')}>清除生成模型</Button></p>}
          </TextField>

          <TextField
            id="plat-verify-model" data-testid="input-platform-verify-model" label="默认核验模型 1" mono
            disabled={savingPlatformSk} value={verifyModel ?? ''} onValue={setVerifyModel}
            placeholder={verifyModel===null && platformConfig?.default_verify_model ? '保留当前模型' : '迁移需要核验模型 1'}
          >
            {platformConfig?.default_verify_model && <p>当前 · {modelLabel(platformConfig.default_verify_model)} <Button variant="ghost" size="sm" onClick={()=>setVerifyModel('')}>清除校验模型</Button></p>}
          </TextField>
          <TextField
            id="plat-secondary-verify-model" data-testid="input-platform-secondary-verify-model"
            label="默认核验模型 2" mono
            maxLength={128} disabled={savingPlatformSk} value={secondaryVerifyModel ?? ''}
            onValue={setSecondaryVerifyModel}
            placeholder={secondaryVerifyModel === null && platformConfig?.secondary_verify_model ? '保留当前模型' : '迁移需要核验模型 2'}
          >
            {platformConfig?.secondary_verify_model && <p>当前 · {modelLabel(platformConfig.secondary_verify_model)} <Button variant="ghost" size="sm" onClick={() => setSecondaryVerifyModel('')}>清除核验模型 2</Button></p>}
          </TextField>
          </div>
        </fieldset>
        {platformConfig && <Notice>
          <ModelReadiness config={{...platformConfig,
            default_distill_model:distillModel ?? platformConfig.default_distill_model,
            default_verify_model:verifyModel ?? platformConfig.default_verify_model,
            secondary_verify_model:secondaryVerifyModel ?? platformConfig.secondary_verify_model,
          }} dirty={distillModel!==null || verifyModel!==null || secondaryVerifyModel!==null || baseUrl!==platformConfig.base_url || platformSecretAction!=='keep'}/>
          文档迁移需要 1 个推理模型和 2 个独立核验模型，三个模型须互不相同。可先保存部分配置。
          {platformConfig.verification_policy && <p>已保存的独立核验模型 {platformConfig.verification_policy.independent_verifier_count} · 需通过 2 票</p>}
          {migrationIssues.length > 0 && <p>已保存配置暂不能迁移 · {migrationIssues.join('、')}。</p>}
        </Notice>}
        {platformSecretAction === 'clear' && <Notice tone="warning">保存后将清除全平台后台任务使用的 Platform SK。</Notice>}
        {platformSecretAction === 'replace' && (
          <TextField
            id="plat-sk-input" data-testid="input-platform-sk" label="新的 Platform SK（提交后 AES-GCM 加密保存）" mono
            type="password" autoComplete="off" disabled={savingPlatformSk} value={platformApiKey} onValue={setPlatformApiKey}
            placeholder="输入新密钥"
          />
        )}

        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[12px] text-[var(--muted)]">
            仅供 A 区迁移与离线蒸馏使用。选择保留现有密钥后，修改模型不会覆盖密钥。
          </span>
          <Button type="submit" variant="primary" data-testid="btn-save-platform-sk" loading={savingPlatformSk}>
            {savingPlatformSk ? '保存中…' : '保存后台模型配置'}
          </Button>
        </div>
        <ActionBanner banner={banner} testId="platform-admin-banner" icon />
      </form>
      {platformConfig && <PlatformModelBudgets config={platformConfig} />}
      </Panel>

      {/* 2. Agent Runners Registry & LiteLLM Model Capability Probes (S13.2) */}
      <AgentRunnersModelsSection
        runners={agentRunners}
        capabilities={modelCapabilities}
        platformConfigVersion={platformConfig?.version ?? 1}
        gateway={platformConfig?.base_url ?? ''}
        configGeneration={configGeneration}
        savingConfig={savingPlatformSk}
        onRunnerSaved={(updated) => {
          setAgentRunners((prev) => {
            const exists = prev.some((r) => r.agent_id === updated.agent_id);
            return exists
              ? prev.map((r) => (r.agent_id === updated.agent_id ? updated : r))
              : [...prev, updated];
          });
        }}
        onCapabilityUpdated={(snapshot) => {
          if(snapshot.gateway_config_version!==platformConfig?.version || snapshot.gateway_base_url!==platformConfig.base_url) return;
          setModelCapabilities((prev) => {
            const exists = prev.some(
              (c) =>
                c.model_id === snapshot.model_id &&
                c.gateway_base_url === snapshot.gateway_base_url,
            );
            return exists
              ? prev.map((c) =>
                  c.model_id === snapshot.model_id &&
                  c.gateway_base_url === snapshot.gateway_base_url
                    ? snapshot
                    : c,
                )
              : [...prev, snapshot];
          });
        }}
        deny={deny}
      />

      {/* 3. Independent Infra Services & Isolated Health Probes */}
      <Panel id="platform-infra" tabIndex={-1} data-testid="infra-services-section" className="scroll-mt-4 space-y-3"
        title="基础设施配置" description="刷新读取已有状态。立即探测检查当前服务，编辑配置后需验证并保存。"
        actions={<Button data-testid="btn-refresh-infra-services" loading={refreshingInfra}
          disabled={!!probingServiceId || savingInfra} onClick={() => void refreshInfra()}
          leadingIcon={<RefreshCw size={16} />}>刷新实测状态</Button>}>
        <SearchBackendStatus projects={projects} />
        <ActionBanner banner={infraBanner} testId="infra-config-banner" icon />
        <ActionBanner banner={probeBanner} testId="infra-probe-banner" icon />
        <div className="divide-y divide-[var(--line)]">
          {infraServices.map((svc) => {
            const postgres = svc.service_id === 'postgresql';
            const isProbing = probingServiceId === svc.service_id;
            const statusMeta = isProbing
              ? { label: '检测中', tone: 'info' as const }
              : (INFRA_STATUS_META[svc.health_status] ?? INFRA_STATUS_META.unknown);
            return (
              <article
                key={svc.service_id}
                data-testid={`infra-card-${svc.service_id}`}
                className="space-y-2 py-4"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[14px] font-semibold">{svc.display_name}</span>
                    <span className="text-[12px] text-[var(--muted)]">{svc.component}</span>
                    <StatusBadge dot tone={statusMeta.tone} data-testid={`infra-status-${svc.service_id}`}>{statusMeta.label}</StatusBadge>
                    {svc.snapshot_stale && <StatusBadge tone="amber" data-testid={`infra-stale-${svc.service_id}`}>过期快照</StatusBadge>}
                    {svc.requires_rebuild && <StatusBadge tone="amber" data-testid={`infra-rebuild-${svc.service_id}`}>需 S07 重建验证</StatusBadge>}
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <Button size="sm" data-testid={`btn-healthcheck-${svc.service_id}`} loading={isProbing}
                      disabled={refreshingInfra || !!probingServiceId || savingInfra} leadingIcon={<Activity size={16} />}
                      onClick={() => void handleProbeInfra(svc)}>{isProbing ? '探测中…' : '立即探测'}</Button>
                    {!postgres && <Button size="sm" variant="ghost" disabled={refreshingInfra || !!probingServiceId || savingInfra}
                      data-testid={`btn-edit-infra-${svc.service_id}`} leadingIcon={<Sliders size={16} />}
                      onClick={() => openEditInfraModal(svc)}>编辑配置</Button>}
                  </div>
                </div>

                {postgres ? (
                  <PostgresDetails params={svc.params} />
                ) : (
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--muted)]">
                    <span className="break-all">
                      端点：<span className="font-mono text-[var(--ink)]">{svc.endpoint ? '已配置' : '未配置'}</span>
                    </span>
                    <span>
                      凭据：{svc.secret_bound ? '已加密' : '未配置'}
                    </span>
                    <span className="font-mono">v{svc.version}</span>
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--muted)]">
                  <span>
                    最后检查时间：{svc.last_checked_at_utc ?? '尚未实测'}
                  </span>
                  <span data-testid={`infra-latency-${svc.service_id}`}>
                    实测延迟：{svc.last_latency_ms !== null && svc.last_latency_ms !== undefined ? `${svc.last_latency_ms} ms` : '-'}
                  </span>
                  {svc.last_probe_resource && (
                    <span className="inline-flex items-center gap-1 font-mono text-[12px]">
                      <CheckCircle2 className="h-3 w-3 text-[var(--accent)]" />
                      <span>
                        隔离资源（{svc.last_probe_cleaned ? '已回收' : '待回收'}）
                      </span>
                    </span>
                  )}
                </div>

                {svc.last_error && (
                  <Notice tone="danger" data-testid={`infra-error-${svc.service_id}`}>
                    {svc.last_error.includes('pg_trgm') ? '请核对 pg_trgm 扩展' : '服务检查未通过，请核对配置和运行事件。'}
                  </Notice>
                )}
              </article>
            );
          })}
        </div>
      </Panel>

      {session.user.auth_method === 'password' && <Panel id="platform-password" tabIndex={-1} className="scroll-mt-4"
        title="平台管理员安全改密" description="修改密码后将撤销本人所有旧会话，包括其他终端与浏览器标签。请使用新密码重新登录。">
        <form data-testid="admin-password-section" onSubmit={e => void handleChangePassword(e)} className="space-y-4">
        <fieldset disabled={savingPassword} className="grid min-w-0 gap-3 grid-cols-3">
          <TextField
            id="admin-old-pw" data-testid="input-admin-old-password" label="当前密码" size="medium"
            type="password" autoComplete="current-password" value={oldPassword} onValue={setOldPassword}
          />
          <TextField
            id="admin-new-pw" data-testid="input-admin-new-password" label="新密码（至少 12 位）" size="medium"
            type="password" autoComplete="new-password" value={newPassword} onValue={setNewPassword}
          />
          <TextField
            id="admin-confirm-pw" data-testid="input-admin-confirm-password" label="确认新密码" size="medium"
            type="password" autoComplete="new-password" value={confirmPassword} onValue={setConfirmPassword}
          />
        </fieldset>
        <ActionBanner banner={passwordBanner} testId="password-banner" icon />
        <div className="flex justify-end">
          <Button variant="danger" type="submit" data-testid="btn-submit-admin-password" loading={savingPassword}>
            {savingPassword ? '修改中…' : '修改密码并撤销旧会话'}
          </Button>
        </div>
        </form>
      </Panel>}

      {/* Edit Infra Service Modal (Candidate Validation Before Switching) */}
      <AccessibleModal
        open={editingService !== null}
        title={editingService ? `配置 ${editingService.display_name}` : '编辑基础设施'}
        description={
          hasEffectiveInfraEndpoint
            ? '提交后服务端先执行隔离候选验证，验证失败自动回退保留原配置，修改普通字段不清空已加密密钥。'
            : '当前未配置服务端点，提交后不会执行连通性探测；修改普通字段不清空已加密密钥。'
        }
        testId="infra-edit-modal"
        onClose={infraExit.dismiss}
      >
        <form ref={infraFormRef} onSubmit={(e) => void handleSaveInfraService(e)} className="space-y-3.5">
          <TextField
            id="infra-edit-endpoint" data-testid="input-infra-endpoint"
            label="服务 Endpoint URL（禁止在 URL 中嵌入账号密码）" mono roomy
            value={editEndpoint} onValue={setEditEndpoint}
            placeholder="留空保留现有端点，输入新地址可替换"
          />

          <TextareaField id="infra-edit-params" data-testid="textarea-infra-params" mono
            label="服务参数 (JSON) · 空对象保留原配置，填写后整体替换" value={editParamsJson} onValue={setEditParamsJson}
            hint={editingService?.service_id === 'embedding' && 'PostgreSQL 需填写 model、model_version 和 dim（1 至 16000）。可指定 batch_size、dictionary_version 和 preprocessing_version。版本变更后需重建候选。'} />

          <SelectField
            id="infra-edit-secret-action" data-testid="select-infra-secret-action" label="凭据动作" roomy
            value={editSecretAction}
            onChange={(e) => {
              setEditSecretAction(e.target.value as SecretAction);
              setEditAccessSecret('');
            }}
          >
            <option value="keep">保留已绑定密钥（默认，不回显不清空）</option>
            <option value="replace">替换或绑定新密钥</option>
            <option value="clear">清除服务密钥</option>
          </SelectField>

          {editSecretAction === 'replace' && (
            <TextField
              id="infra-edit-secret" data-testid="input-infra-secret" label="新的访问密钥" mono roomy
              type="password" autoComplete="off" value={editAccessSecret} onValue={setEditAccessSecret}
              placeholder="输入新的服务访问凭据"
            />
          )}

          <FormError message={editError} testId="infra-edit-error" />

          <FormActions
            compact cancelId="btn-cancel-infra-edit" submitId="btn-submit-infra-save"
            onCancel={infraExit.dismiss} pending={savingInfra}
          >
            {savingInfra ? '验证并保存中…' : '验证并保存'}
          </FormActions>
        </form>
      </AccessibleModal>

      <AccessibleModal
        open={confirmPlatformSkAction !== null}
        tone="danger"
        title={confirmPlatformSkAction === 'clear' ? '确认清除 Platform SK？' : '确认替换 Platform SK？'}
        description={
          confirmPlatformSkAction === 'clear'
            ? '清除后全平台后台任务将无法使用 Platform SK，直到重新绑定新密钥。'
            : '替换后将立即覆盖当前已绑定的 Platform SK，请确认新密钥在目标网关可用。'
        }
        testId="confirm-platform-sk-modal"
        onClose={() => {
          if (!savingPlatformSk) setConfirmPlatformSkAction(null);
        }}
        footer={
          <>
            <Button
              data-initial-focus
              disabled={savingPlatformSk}
              data-testid="btn-cancel-confirm-platform-sk"
              onClick={() => setConfirmPlatformSkAction(null)}
            >
              取消
            </Button>
            <Button
              variant="danger"
              loading={savingPlatformSk}
              data-testid="btn-confirm-platform-sk"
              onClick={() => {
                pendingPlatformSkFocusRestoreRef.current = true;
                setConfirmPlatformSkAction(null);
                void executeSavePlatformSk();
              }}
            >
              {confirmPlatformSkAction === 'clear' ? '确认清除' : '确认替换'}
            </Button>
          </>
        }
      >
        <p className="text-[13px] text-[var(--sub)]">
          {confirmPlatformSkAction === 'clear'
            ? '此操作仅清除平台后台任务的加密密钥，不影响个人问数凭据。'
            : '提交后服务端将使用 AES-GCM 加密保存新密钥并递增配置版本。'}
        </p>
      </AccessibleModal>

      <AccessibleModal
        open={confirmInfraSecretAction !== null && editingService !== null}
        tone="danger"
        title={confirmInfraSecretAction === 'clear' ? '确认清除服务密钥？' : '确认替换服务密钥？'}
        description={
          confirmInfraSecretAction === 'clear'
            ? `清除后 ${editingService?.display_name ?? '该服务'} 将不再携带已绑定的访问凭据。`
            : hasEffectiveInfraEndpoint
              ? `替换后将先使用新密钥对 ${editingService?.display_name ?? '该服务'} 执行隔离候选连通性验证，验证通过后再替换原密钥。`
              : `${editingService?.display_name ?? '该服务'} 当前未配置端点，不会执行连通性探测，确认后将直接替换已保存密钥。`
        }
        testId="confirm-infra-secret-modal"
        onClose={() => {
          if (!savingInfra) setConfirmInfraSecretAction(null);
        }}
        footer={
          <>
            <Button
              data-initial-focus
              disabled={savingInfra}
              data-testid="btn-cancel-confirm-infra-secret"
              onClick={() => setConfirmInfraSecretAction(null)}
            >
              取消
            </Button>
            <Button
              variant="danger"
              loading={savingInfra}
              data-testid="btn-confirm-infra-secret"
              onClick={() => {
                pendingInfraFocusRestoreRef.current = true;
                setConfirmInfraSecretAction(null);
                void executeSaveInfraService();
              }}
            >
              {confirmInfraSecretAction === 'clear' ? '确认清除' : '确认替换'}
            </Button>
          </>
        }
      >
        <p className="text-[13px] text-[var(--sub)]">
          {confirmInfraSecretAction === 'clear'
            ? hasEffectiveInfraEndpoint
              ? '若目标服务要求鉴权，候选验证或后续健康检查将失败。'
              : '当前未配置服务端点，确认后将直接清除已保存密钥，不会执行连通性探测。'
            : hasEffectiveInfraEndpoint
              ? '仅在隔离候选连通性验证通过后，新密钥才会生效并覆盖原配置。'
              : '由于当前未配置服务端点，提交后不会发起连通性探测，新密钥将直接保存并覆盖原密钥。'}
        </p>
      </AccessibleModal>

      {infraExit.confirmation}
    </div>
  );
}
