import { PlatformModelBudgets } from './PlatformModelBudgets';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  KeyRound,
  Lock,
  RefreshCw,
  Server,
  Sliders,
} from 'lucide-react';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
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
  type PlatformSkConfigData,
} from '../lib/operationsApi';
import { AccessibleModal } from './AccessibleModal';
import { AgentRunnersModelsSection } from './AgentRunnersModelsSection';
import { SearchBackendStatus, PostgresDetails, type SearchBackends } from './SearchBackendStatus';
import { RequestStateView } from './RequestStateView';

type SecretAction = 'keep' | 'replace' | 'clear';

interface PlatformAdminPanelProps {
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
  onPasswordChanged?: () => Promise<void> | void;
}

const INFRA_STATUS_META: Record<string, { label: string; cls: string }> = {
  unconfigured: {
    label: '未配置',
    cls: 'bg-[var(--rail)] text-[var(--muted)]',
  },
  healthy: {
    label: '可用',
    cls: 'bg-[var(--tint)] text-[var(--accent)]',
  },
  degraded: {
    label: '降级',
    cls: 'bg-amber-500/15 text-amber-900 dark:text-amber-200',
  },
  unhealthy: {
    label: '异常',
    cls: 'bg-red-500/15 text-red-800 dark:text-red-200',
  },
  unknown: {
    label: '未知',
    cls: 'bg-amber-500/15 text-amber-900 dark:text-amber-200',
  },
};

export function PlatformAdminPanel({
  onUnauthorized,
  onPasswordChanged,
}: PlatformAdminPanelProps) {
  const [platformConfig, setPlatformConfig] = useState<PlatformSkConfigData | null>(null);
  const [projects, setProjects] = useState<SearchBackends>([]);
  const [infraServices, setInfraServices] = useState<InfraServiceItem[]>([]);
  const [agentRunners, setAgentRunners] = useState<AgentRunnerItem[]>([]);
  const [modelCapabilities, setModelCapabilities] = useState<ModelCapabilityItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);
  const [banner, setBanner] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);

  // Admin password form state
  const [oldPassword, setOldPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [savingPassword, setSavingPassword] = useState(false);

  // Platform SK form state
  const [baseUrl, setBaseUrl] = useState('');
  const [distillModel, setDistillModel] = useState('');
  const [verifyModel, setVerifyModel] = useState('');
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

  const guardRef = useRef(new RequestGenerationGuard());

  const syncPlatformForm = useCallback((cfg: PlatformSkConfigData) => {
    setBaseUrl(cfg.base_url);
    setDistillModel(cfg.default_distill_model);
    setVerifyModel(cfg.default_verify_model);
    setPlatformSecretAction('keep');
    setPlatformApiKey('');
  }, []);

  const loadAll = useCallback(async () => {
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
      !guardRef.current.isCurrent(generation) ||
      platRes.aborted ||
      infraRes.aborted ||
      runnersRes.aborted ||
      capsRes.aborted
    ) {
      return;
    }
    setLoading(false);

    for (const r of [platRes, infraRes, runnersRes, capsRes]) {
      if (r.kind === 'unauthorized') {
        onUnauthorized?.({
          code: r.code,
          message: r.message,
          requestId: r.requestId,
        });
        return;
      }
    }
    if (!platRes.ok || !platRes.data) {
      setLoadError({
        code: platRes.code,
        message: platRes.message,
        requestId: platRes.requestId,
        isForbidden: platRes.kind === 'forbidden',
      });
      return;
    }
    if (!infraRes.ok || !infraRes.data) {
      setLoadError({
        code: infraRes.code,
        message: infraRes.message,
        requestId: infraRes.requestId,
        isForbidden: infraRes.kind === 'forbidden',
      });
      return;
    }
    if (!runnersRes.ok || !runnersRes.data) {
      setLoadError({
        code: runnersRes.code,
        message: runnersRes.message,
        requestId: runnersRes.requestId,
        isForbidden: runnersRes.kind === 'forbidden',
      });
      return;
    }
    if (!capsRes.ok || !capsRes.data) {
      setLoadError({
        code: capsRes.code,
        message: capsRes.message,
        requestId: capsRes.requestId,
        isForbidden: capsRes.kind === 'forbidden',
      });
      return;
    }

    setPlatformConfig(platRes.data);
    syncPlatformForm(platRes.data);
    setProjects(infraRes.data.search_backends ?? []);
    setInfraServices(infraRes.data.items ?? []);
    setAgentRunners(runnersRes.data.items ?? []);
    setModelCapabilities(capsRes.data.items ?? []);
  }, [onUnauthorized, syncPlatformForm]);

  useEffect(() => {
    void loadAll();
    const guard = guardRef.current;
    return () => {
      guard.abort();
    };
  }, [loadAll]);

  const handleChangePassword = async (event: FormEvent) => {
    event.preventDefault();
    if (!oldPassword || !newPassword) {
      setBanner({ kind: 'error', text: '请输入当前密码与新密码。' });
      return;
    }
    if (newPassword !== confirmPassword) {
      setBanner({ kind: 'error', text: '两次输入的新密码不一致。' });
      return;
    }
    setSavingPassword(true);
    setBanner(null);
    const res = await changeAdminPassword({
      old_password: oldPassword,
      new_password: newPassword,
    });
    setSavingPassword(false);

    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
      return;
    }
    setOldPassword('');
    setNewPassword('');
    setConfirmPassword('');
    setBanner({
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

  const handleSavePlatformSk = async (event: FormEvent) => {
    event.preventDefault();
    if (platformSecretAction === 'replace' && !platformApiKey.trim()) {
      setBanner({ kind: 'error', text: '选择替换密钥时请输入新的 Platform SK。' });
      return;
    }
    setSavingPlatformSk(true);
    setBanner(null);
    const res = await updatePlatformSkConfig({
      base_url: baseUrl.trim(),
      api_key: platformSecretAction === 'replace' ? platformApiKey.trim() : null,
      secret_action: platformSecretAction,
      default_distill_model: distillModel.trim(),
      default_verify_model: verifyModel.trim(),
      expected_version: platformConfig?.version ?? null,
    });
    setSavingPlatformSk(false);

    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
      return;
    }
    setPlatformConfig(res.data);
    syncPlatformForm(res.data);
    const refreshedCaps = await fetchModelCapabilities();
    if (refreshedCaps.ok && refreshedCaps.data) {
      setModelCapabilities(refreshedCaps.data.items ?? []);
    }
    setBanner({
      kind: 'ok',
      text: `Platform SK 与后台模型配置已保存（v${res.data.version}，密钥状态：${res.data.bound ? res.data.masked_key : '未绑定'}）。`,
    });
  };

  const openEditInfraModal = (svc: InfraServiceItem) => {
    setEditingService(svc);
    setEditEndpoint(svc.endpoint);
    setEditParamsJson(JSON.stringify(svc.params ?? {}, null, 2));
    setEditSecretAction('keep');
    setEditAccessSecret('');
    setEditError(null);
  };

  const handleSaveInfraService = async (event: FormEvent) => {
    event.preventDefault();
    if (!editingService) return;
    let parsedParams: Record<string, unknown> = {};
    try {
      const raw = JSON.parse(editParamsJson);
      if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
        parsedParams = raw as Record<string, unknown>;
      } else {
        setEditError('服务参数必须是 JSON 对象。');
        return;
      }
    } catch {
      setEditError('服务参数 JSON 语法无效，请检查格式。');
      return;
    }
    if (editSecretAction === 'replace' && !editAccessSecret.trim()) {
      setEditError('选择替换凭据时请输入新的服务密钥。');
      return;
    }

    setSavingInfra(true);
    setEditError(null);
    const res = await updateInfraService(editingService.service_id, {
      endpoint: editEndpoint.trim(),
      params: parsedParams,
      secret_action: editSecretAction,
      access_secret: editSecretAction === 'replace' ? editAccessSecret.trim() : null,
      expected_version: editingService.version,
    });
    setSavingInfra(false);

    if (res.kind === 'unauthorized') {
      setEditingService(null);
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setEditError(
        `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      );
      return;
    }

    const updated = res.data;
    setEditingService(null);
    setEditAccessSecret('');
    if (updated.service_id === 'embedding') {
      const refreshed = await fetchInfraServices();
      if (refreshed.ok && refreshed.data) setProjects(refreshed.data.search_backends ?? []);
    }
    setInfraServices((prev) =>
      prev.map((item) => (item.service_id === updated.service_id && item.version <= updated.version ? updated : item)),
    );
    setBanner({
      kind: 'ok',
      text: `${updated.display_name} 已通过候选连通验证并保存（v${updated.version}）。`,
    });
  };

  const handleProbeInfra = async (svc: InfraServiceItem) => {
    setProbingServiceId(svc.service_id);
    setBanner(null);
    const res = await runInfraServiceHealthcheck(svc.service_id);
    setProbingServiceId(null);

    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
      return;
    }
    const updated = res.data;
    setInfraServices((prev) =>
      prev.map((item) => (item.service_id === updated.service_id && item.version <= updated.version ? updated : item)),
    );
    setBanner({
      kind: updated.health_status === 'healthy' || updated.health_status === 'unconfigured' ? 'ok' : 'error',
      text: `${updated.display_name} 探测完成：状态 ${INFRA_STATUS_META[updated.health_status]?.label ?? updated.health_status}${updated.last_latency_ms !== null && updated.last_latency_ms !== undefined ? `（${updated.last_latency_ms}ms）` : ''}。`,
    });
  };

  if (loading && !platformConfig) {
    return <RequestStateView state={{ kind: 'loading', label: '正在加载平台与基础设施配置…' }} />;
  }

  if (loadError) {
    return (
      <RequestStateView
        state={{
          kind: loadError.isForbidden ? 'forbidden' : 'error',
          code: loadError.code,
          message: loadError.message,
          requestId: loadError.requestId,
          onRetry: () => void loadAll(),
        }}
      />
    );
  }

  const approvedGateways = platformConfig?.approved_base_urls ?? [];

  return (
    <div data-testid="platform-admin-panel" className="space-y-6">
      {banner && (
        <div
          data-testid="platform-admin-banner"
          role={banner.kind === 'error' ? 'alert' : 'status'}
          className={`rounded-xl border px-3.5 py-2.5 text-[13px] ${
            banner.kind === 'error'
              ? 'border-red-500/30 bg-red-500/10 text-red-900 dark:text-red-200'
              : 'border-[var(--accent)]/40 bg-[var(--tint)] text-[var(--ink)]'
          }`}
        >
          {banner.text}
        </div>
      )}

      {/* 1. Platform SK & Default Background Models */}
      <form
        data-testid="platform-sk-section"
        onSubmit={(e) => void handleSavePlatformSk(e)}
        className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <KeyRound className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="text-[16px] font-semibold">后台模型与 Platform SK 配置</h2>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-[12px]">
            <span
              data-testid="platform-sk-bound-badge"
              className={`rounded-full px-2.5 py-0.5 font-medium ${
                platformConfig?.bound
                  ? 'bg-[var(--tint)] text-[var(--accent)]'
                  : 'bg-[var(--rail)] text-[var(--muted)]'
              }`}
            >
              {platformConfig?.bound
                ? `已绑定 (${platformConfig.masked_key ?? '••••'})`
                : '未绑定 Platform SK'}
            </span>
            <span className="font-mono text-[var(--muted)]">
              v{platformConfig?.version ?? 1}
            </span>
          </div>
        </div>

        <div className="grid gap-3.5 sm:grid-cols-2">
          <div>
            <label htmlFor="plat-base-url" className="block text-[12px] font-medium">
              批准的网关地址
            </label>
            <select
              id="plat-base-url"
              data-testid="select-platform-gateway"
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            >
              {approvedGateways.map((gw) => (
                <option key={gw} value={gw}>
                  {gw}
                </option>
              ))}
            </select>
          </div>

          <div>
            <label htmlFor="plat-secret-action" className="block text-[12px] font-medium">
              Platform SK 密钥动作
            </label>
            <select
              id="plat-secret-action"
              data-testid="select-platform-secret-action"
              value={platformSecretAction}
              onChange={(e) => {
                setPlatformSecretAction(e.target.value as SecretAction);
                setPlatformApiKey('');
              }}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px]"
            >
              <option value="keep">保留现有密钥（修改其他字段不清空）</option>
              <option value="replace">替换或绑定新密钥</option>
              <option value="clear">清除已保存密钥</option>
            </select>
          </div>

          <div>
            <label htmlFor="plat-distill-model" className="block text-[12px] font-medium">
              默认蒸馏/生成模型
            </label>
            <input
              id="plat-distill-model"
              data-testid="input-platform-distill-model"
              type="text"
              value={distillModel}
              onChange={(e) => setDistillModel(e.target.value)}
              placeholder="例如 claude-sonnet-4"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>

          <div>
            <label htmlFor="plat-verify-model" className="block text-[12px] font-medium">
              默认双模型校验模型
            </label>
            <input
              id="plat-verify-model"
              data-testid="input-platform-verify-model"
              type="text"
              value={verifyModel}
              onChange={(e) => setVerifyModel(e.target.value)}
              placeholder="例如 gpt-4.1"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>
        </div>

        {platformSecretAction === 'replace' && (
          <div>
            <label htmlFor="plat-sk-input" className="block text-[12px] font-medium">
              新的 Platform SK（提交后 AES-GCM 加密保存）
            </label>
            <input
              id="plat-sk-input"
              data-testid="input-platform-sk"
              type="password"
              autoComplete="off"
              value={platformApiKey}
              onChange={(e) => setPlatformApiKey(e.target.value)}
              placeholder="输入新密钥"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[12px] text-[var(--muted)]">
            仅供 A 区双模型与离线蒸馏使用；保持动作（keep）更新模型名不会覆盖密钥。
          </span>
          <button
            type="submit"
            data-testid="btn-save-platform-sk"
            disabled={savingPlatformSk}
            className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-55"
          >
            {savingPlatformSk ? '保存中…' : '保存后台模型配置'}
          </button>
        </div>
      </form>

      {platformConfig && <PlatformModelBudgets config={platformConfig} />}

      {/* 2. Agent Runners Registry & LiteLLM Model Capability Probes (S13.2) */}
      <AgentRunnersModelsSection
        runners={agentRunners}
        capabilities={modelCapabilities}
        platformConfigVersion={platformConfig?.version ?? 1}
        onRunnerSaved={(updated) => {
          setAgentRunners((prev) => {
            const exists = prev.some((r) => r.agent_id === updated.agent_id);
            return exists
              ? prev.map((r) => (r.agent_id === updated.agent_id ? updated : r))
              : [...prev, updated];
          });
        }}
        onCapabilityUpdated={(snapshot) => {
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
        onBanner={setBanner}
        onUnauthorized={onUnauthorized}
      />

      {/* 3. Independent Infra Services & Isolated Health Probes */}
      <section data-testid="infra-services-section" className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Server className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="text-[16px] font-semibold">独立基础设施服务与健康实测</h2>
          </div>
          <button
            type="button"
            data-testid="btn-refresh-infra-services"
            onClick={() => void loadAll()}
            className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)]"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>刷新实测状态</span>
          </button>
        </div>

        <SearchBackendStatus projects={projects} />
        <div className="space-y-3">
          {infraServices.map((svc) => {
            const postgres = svc.service_id === 'postgresql';
            const isProbing = probingServiceId === svc.service_id;
            const statusMeta = isProbing
              ? { label: '检测中', cls: 'bg-sky-500/15 text-sky-800 dark:text-sky-200' }
              : (INFRA_STATUS_META[svc.health_status] ?? INFRA_STATUS_META.unconfigured);
            return (
              <article
                key={svc.service_id}
                data-testid={`infra-card-${svc.service_id}`}
                className="space-y-2 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[14px] font-semibold">{svc.display_name}</span>
                    <span className="text-[12px] text-[var(--muted)]">{svc.component}</span>
                    <span
                      data-testid={`infra-status-${svc.service_id}`}
                      className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${statusMeta.cls}`}
                    >
                      {statusMeta.label}
                    </span>
                    {svc.snapshot_stale && (
                      <span
                        data-testid={`infra-stale-${svc.service_id}`}
                        className="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium text-amber-900 dark:text-amber-200"
                      >
                        过期快照
                      </span>
                    )}
                    {svc.requires_rebuild && (
                      <span
                        data-testid={`infra-rebuild-${svc.service_id}`}
                        className="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium text-amber-900 dark:text-amber-200"
                      >
                        需 S07 重建验证
                      </span>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      data-testid={`btn-healthcheck-${svc.service_id}`}
                      disabled={isProbing}
                      onClick={() => void handleProbeInfra(svc)}
                      className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1 text-[12px] font-medium hover:bg-[var(--hover)] disabled:opacity-55"
                    >
                      <Activity className="h-3.5 w-3.5" />
                      <span>{isProbing ? '探测中…' : '立即探测'}</span>
                    </button>
                    {!postgres && (
                      <button
                        type="button"
                        data-testid={`btn-edit-infra-${svc.service_id}`}
                        onClick={() => openEditInfraModal(svc)}
                        className="inline-flex items-center gap-1 rounded-[9px] bg-[var(--primary)] px-3 py-1 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)]"
                      >
                        <Sliders className="h-3.5 w-3.5" />
                        <span>编辑配置</span>
                      </button>
                    )}
                  </div>
                </div>

                {postgres ? (
                  <PostgresDetails params={svc.params} />
                ) : (
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--muted)]">
                    <span className="break-all">
                      端点：<span className="font-mono text-[var(--ink)]">{svc.endpoint || '未配置'}</span>
                    </span>
                    <span>
                      凭据：{svc.secret_bound ? `已加密 (${svc.secret_masked ?? '••••'})` : '未配置'}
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
                    <span className="inline-flex items-center gap-1 font-mono text-[11px]">
                      <CheckCircle2 className="h-3 w-3 text-[var(--accent)]" />
                      <span>
                        隔离资源 {svc.last_probe_resource}（{svc.last_probe_cleaned ? '已回收' : '待回收'}）
                      </span>
                    </span>
                  )}
                </div>

                {svc.last_error && (
                  <div
                    data-testid={`infra-error-${svc.service_id}`}
                    className="flex items-start gap-2 rounded-xl border border-red-500/25 bg-red-500/8 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
                  >
                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                    <span className="break-words">{svc.last_error}</span>
                  </div>
                )}
              </article>
            );
          })}
        </div>
      </section>

      {/* 3. Admin Local Password Change (revokes all old sessions) */}
      <form
        data-testid="admin-password-section"
        onSubmit={(e) => void handleChangePassword(e)}
        className="space-y-3.5 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
      >
        <div className="flex items-center gap-2">
          <Lock className="h-4 w-4 text-[var(--accent)]" />
          <h2 className="text-[16px] font-semibold">平台管理员安全改密</h2>
        </div>
        <p className="text-[12px] text-[var(--muted)]">
          改密后将立即撤销本人所有历史在线会话（包括其他终端与浏览器标签），需使用新口令重新登录。
        </p>

        <div className="grid gap-3 sm:grid-cols-3">
          <div>
            <label htmlFor="admin-old-pw" className="block text-[12px] font-medium">
              当前密码
            </label>
            <input
              id="admin-old-pw"
              data-testid="input-admin-old-password"
              type="password"
              autoComplete="current-password"
              value={oldPassword}
              onChange={(e) => setOldPassword(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px]"
            />
          </div>
          <div>
            <label htmlFor="admin-new-pw" className="block text-[12px] font-medium">
              新密码（至少 12 位）
            </label>
            <input
              id="admin-new-pw"
              data-testid="input-admin-new-password"
              type="password"
              autoComplete="new-password"
              value={newPassword}
              onChange={(e) => setNewPassword(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px]"
            />
          </div>
          <div>
            <label htmlFor="admin-confirm-pw" className="block text-[12px] font-medium">
              确认新密码
            </label>
            <input
              id="admin-confirm-pw"
              data-testid="input-admin-confirm-password"
              type="password"
              autoComplete="new-password"
              value={confirmPassword}
              onChange={(e) => setConfirmPassword(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px]"
            />
          </div>
        </div>

        <div className="flex justify-end">
          <button
            type="submit"
            data-testid="btn-submit-admin-password"
            disabled={savingPassword}
            className="rounded-[9px] border border-red-500/40 bg-red-600 px-4 py-1.5 text-[12px] font-medium text-white hover:bg-red-700 disabled:opacity-55"
          >
            {savingPassword ? '修改中…' : '修改密码并撤销旧会话'}
          </button>
        </div>
      </form>

      {/* Edit Infra Service Modal (Candidate Validation Before Switching) */}
      <AccessibleModal
        open={editingService !== null}
        title={editingService ? `配置 ${editingService.display_name}` : '编辑基础设施'}
        description="提交后服务端先执行隔离候选验证，验证失败自动回退保留原配置，修改普通字段不清空已加密密钥。"
        testId="infra-edit-modal"
        onClose={() => !savingInfra && setEditingService(null)}
      >
        <form onSubmit={(e) => void handleSaveInfraService(e)} className="space-y-3.5">
          <div>
            <label htmlFor="infra-edit-endpoint" className="block text-[12px] font-medium">
              服务 Endpoint URL（禁止在 URL 中嵌入账号密码）
            </label>
            <input
              id="infra-edit-endpoint"
              data-testid="input-infra-endpoint"
              type="text"
              value={editEndpoint}
              onChange={(e) => setEditEndpoint(e.target.value)}
              placeholder="例如 http://service.internal:8080/health"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[12px]"
            />
          </div>

          <div>
            <label htmlFor="infra-edit-params" className="block text-[12px] font-medium">
              服务参数摘要 (JSON)
            </label>
            {editingService?.service_id === 'embedding' && (
              <p className="mb-1 text-[12px] text-[var(--muted)]">
                PostgreSQL 需填写 model、model_version 和 dim（1 至 16000）。
                可指定 batch_size、dictionary_version 和 preprocessing_version。版本变更后需重建候选。
              </p>
            )}
            <textarea
              id="infra-edit-params"
              data-testid="textarea-infra-params"
              rows={4}
              value={editParamsJson}
              onChange={(e) => setEditParamsJson(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[12px]"
            />
          </div>

          <div>
            <label htmlFor="infra-edit-secret-action" className="block text-[12px] font-medium">
              凭据动作
            </label>
            <select
              id="infra-edit-secret-action"
              data-testid="select-infra-secret-action"
              value={editSecretAction}
              onChange={(e) => {
                setEditSecretAction(e.target.value as SecretAction);
                setEditAccessSecret('');
              }}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[12px]"
            >
              <option value="keep">保留已绑定密钥（默认，不回显不清空）</option>
              <option value="replace">替换或绑定新密钥</option>
              <option value="clear">清除服务密钥</option>
            </select>
          </div>

          {editSecretAction === 'replace' && (
            <div>
              <label htmlFor="infra-edit-secret" className="block text-[12px] font-medium">
                新的访问密钥
              </label>
              <input
                id="infra-edit-secret"
                data-testid="input-infra-secret"
                type="password"
                autoComplete="off"
                value={editAccessSecret}
                onChange={(e) => setEditAccessSecret(e.target.value)}
                placeholder="输入新的服务访问凭据"
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[12px]"
              />
            </div>
          )}

          {editError && (
            <div
              role="alert"
              data-testid="infra-edit-error"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {editError}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              data-testid="btn-cancel-infra-edit"
              disabled={savingInfra}
              onClick={() => setEditingService(null)}
              className="rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[12px] hover:bg-[var(--hover)]"
            >
              取消
            </button>
            <button
              type="submit"
              data-testid="btn-submit-infra-save"
              disabled={savingInfra}
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-55"
            >
              {savingInfra ? '验证并保存中…' : '验证并保存'}
            </button>
          </div>
        </form>
      </AccessibleModal>
    </div>
  );
}
