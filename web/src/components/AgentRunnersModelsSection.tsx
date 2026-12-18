import {
  AlertTriangle,
  CheckCircle2,
  Cpu,
  Eye,
  Plus,
  ShieldCheck,
  Sliders,
  Sparkles,
} from 'lucide-react';
import { modelLabel, operationFailure } from './operationLabels';
import { useDraftDismissal } from './useDraftDismissal';
import type { AccessResult } from './useOperationAccess';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import {
  createAgentRunner,
  probeModelCapability,
  updateAgentRunner,
  verifyAgentRunner,
  type AgentRunnerItem,
  type ModelCapabilityItem,
} from '../lib/operationsApi';
import { AccessibleModal } from './AccessibleModal';

type ProtocolFamily = 'pi_rpc' | 'anthropic_claude' | 'openai_codex';

interface AgentRunnersModelsSectionProps {
  runners: AgentRunnerItem[];
  capabilities: ModelCapabilityItem[];
  platformConfigVersion: number;
  gateway:string;
  configGeneration:{readonly current:number};
  savingConfig:boolean;
  onRunnerSaved: (runner: AgentRunnerItem) => void;
  onCapabilityUpdated: (snapshot: ModelCapabilityItem) => void;
  onBanner: (banner: { kind: 'ok' | 'error'; text: string } | null) => void;
  deny: (response: AccessResult) => boolean;
}

const READINESS_META: Record<string, { label: string; cls: string }> = {
  pending_verification: { label: '待验证', cls: 'bg-[var(--rail)] text-[var(--muted)]' },
  unverified: { label: '未验证', cls: 'bg-[var(--rail)] text-[var(--muted)]' },
  ready: { label: '已就绪', cls: 'bg-[var(--tint)] text-[var(--accent)]' },
  failed: { label: '验证失败', cls: 'bg-red-500/15 text-red-800 dark:text-red-200' },
  unknown: { label: '未知', cls: 'bg-amber-500/15 text-amber-900 dark:text-amber-200' },
};

const VISION_BADGE: Record<string, { label: string; cls: string }> = {
  supported: { label: '视觉：支持图片', cls: 'bg-[var(--tint)] text-[var(--accent)]' },
  unsupported: { label: '视觉：纯文本', cls: 'bg-[var(--rail)] text-[var(--muted)]' },
  unknown: { label: '视觉：未知', cls: 'bg-amber-500/15 text-amber-900 dark:text-amber-200' },
};

const THINKING_BADGE: Record<string, { label: string; cls: string }> = {
  supported: { label: '思考：支持', cls: 'bg-[var(--tint)] text-[var(--accent)]' },
  unsupported: { label: '思考：仅标准推理', cls: 'bg-[var(--rail)] text-[var(--muted)]' },
  unknown: { label: '思考：未知', cls: 'bg-amber-500/15 text-amber-900 dark:text-amber-200' },
};

const protocols:Record<ProtocolFamily,string>={pi_rpc:'Pi RPC',anthropic_claude:'Claude Code 协议',openai_codex:'Codex 协议'};

function parseModelsCsv(raw: string): string[] {
  return raw
    .split(/[\n,]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function summarizeProtocolCapabilities(caps: Record<string, unknown> | undefined): string {
  if (!caps) return '待握手探测';
  return `已通过基础握手 · ${Object.keys(caps).length} 项能力`;
}

export function AgentRunnersModelsSection({
  runners,
  capabilities,
  platformConfigVersion,
  configGeneration,
  gateway,
  savingConfig,
  onRunnerSaved,
  onCapabilityUpdated,
  onBanner,
  deny,
}: AgentRunnersModelsSectionProps) {
  // Register modal state
  const [registerOpen, setRegisterOpen] = useState(false);
  const [regId, setRegId] = useState('');
  const [regName, setRegName] = useState('');
  const [regPackage, setRegPackage] = useState('');
  const [regVersion, setRegVersion] = useState('0.1.0');
  const [regProtocol, setRegProtocol] = useState<ProtocolFamily>('pi_rpc');
  const [regModelsCsv, setRegModelsCsv] = useState('');
  const [regDigest, setRegDigest] = useState('');
  const [regError, setRegError] = useState<string | null>(null);
  const [savingRegister, setSavingRegister] = useState(false);

  // Edit / Upgrade modal state
  const [editingRunner, setEditingRunner] = useState<AgentRunnerItem | null>(null);
  const [editName, setEditName] = useState('');
  const [editVersion, setEditVersion] = useState('');
  const [editDigest, setEditDigest] = useState('');
  const [editModelsCsv, setEditModelsCsv] = useState<string|null>(null);
  const [editEnabled, setEditEnabled] = useState(true);
  const [editRunnerError, setEditRunnerError] = useState<string | null>(null);
  const [savingEdit, setSavingEdit] = useState(false);

  // Verify startup + handshake modal state
  const [verifyingRunner, setVerifyingRunner] = useState<AgentRunnerItem | null>(null);
  const [verifyVersion, setVerifyVersion] = useState('');
  const [verifyDigest, setVerifyDigest] = useState('');
  const [verifyError, setVerifyError] = useState<string | null>(null);
  const [runningVerify, setRunningVerify] = useState(false);

  // Model capability probing state (isolated against late responses)
  const [probeInput,setProbeInput]=useState('');
  const [quickSelection,setQuickSelection]=useState<string|null>(null);
  const selectedModelId=quickSelection ?? probeInput;
  const [explicitAuthorized, setExplicitAuthorized] = useState(false);
  const [dirty,setDirty]=useState(false);
  const exit=useDraftDismissal(dirty && !!(registerOpen || editingRunner || verifyingRunner),savingRegister || savingEdit || runningVerify,()=>{
    setRegisterOpen(false);setEditingRunner(null);setVerifyingRunner(null);setDirty(false);
  });
  const [probingModels, setProbingModels] = useState<string[]>([]);
  const probeSeqByModelRef = useRef<Map<string, number>>(new Map());
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(()=>{
    setProbingModels([]);
    setQuickSelection(null);
  },[platformConfigVersion,gateway]);

  const quickModels = Array.from(
    new Set([
      ...runners.flatMap((r) => r.default_models ?? []),
      ...capabilities.map((c) => c.model_id),
    ]),
  );

  const openRegisterModal = () => {
    setRegId('');
    setRegName('');
    setRegPackage('');
    setRegVersion('0.1.0');
    setRegProtocol('pi_rpc');
    setRegModelsCsv('');
    setRegDigest('');
    setRegError(null);
    setDirty(false);
    setRegisterOpen(true);
  };

  const handleRegisterSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!/^(@[a-z0-9~-][a-z0-9._~-]*\/)?[a-z0-9~-][a-z0-9._~-]*$/.test(regPackage.trim())) {
      setRegError('请填写受控的 NPM 包名，不支持命令行、路径或安装参数。');
      return;
    }
    if (!/^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/.test(regVersion.trim())) {
      setRegError('请填写固定 SemVer 版本号。');
      return;
    }
    setSavingRegister(true);
    setRegError(null);
    const res = await createAgentRunner({
      agent_id: regId.trim(),
      display_name: regName.trim(),
      npm_package: regPackage.trim(),
      pinned_version: regVersion.trim(),
      protocol_family: regProtocol,
      default_models: parseModelsCsv(regModelsCsv),
      candidate_image_digest: regDigest.trim() || null,
      enabled: true,
    });
    setSavingRegister(false);

    if (deny(res)) return;
    if (!res.ok || !res.data) {
      setRegError(operationFailure(res));
      return;
    }
    onRunnerSaved(res.data);
    setRegisterOpen(false);
    onBanner({
      kind: 'ok',
      text: `运行器 ${res.data.display_name} 已注册（需通过启动与握手验证后才可选）。`,
    });
  };

  const openEditModal = (runner: AgentRunnerItem) => {
    setDirty(false);
    setEditingRunner(runner);
    setEditName(runner.display_name);
    setEditVersion(runner.pinned_version);
    setEditDigest(runner.candidate_image_digest ?? runner.active_image_digest ?? '');
    setEditModelsCsv(null);
    setEditEnabled(runner.enabled);
    setEditRunnerError(null);
  };

  const handleEditSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!editingRunner) return;
    const original=editingRunner.default_models ?? [];
    setSavingEdit(true);
    setEditRunnerError(null);
    const res = await updateAgentRunner(editingRunner.agent_id, {
      expected_version: editingRunner.version,
      display_name: editName.trim(),
      pinned_version: editVersion.trim() || null,
      candidate_image_digest: editDigest.trim() || null,
      default_models: editModelsCsv===null ? original : parseModelsCsv(editModelsCsv),
      enabled: editEnabled,
    });
    setSavingEdit(false);

    if (deny(res)) return;
    if (!res.ok || !res.data) {
      setEditRunnerError(operationFailure(res));
      return;
    }
    onRunnerSaved(res.data);
    setEditingRunner(null);
    onBanner({
      kind: 'ok',
      text: `运行器 ${res.data.display_name} 配置已更新（v${res.data.version}）。`,
    });
  };

  const openVerifyModal = (runner: AgentRunnerItem) => {
    setDirty(false);
    setVerifyingRunner(runner);
    setVerifyVersion(runner.candidate_version ?? runner.pinned_version);
    setVerifyDigest(runner.candidate_image_digest ?? runner.active_image_digest ?? '');
    setVerifyError(null);
  };

  const handleVerifySubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!verifyingRunner) return;
    setRunningVerify(true);
    setVerifyError(null);
    const res = await verifyAgentRunner(verifyingRunner.agent_id, {
      expected_version: verifyingRunner.version,
      candidate_version: verifyVersion.trim() || null,
      candidate_image_digest: verifyDigest.trim() || null,
    });
    setRunningVerify(false);

    if (deny(res)) return;
    if (!res.ok || !res.data) {
      setVerifyError(operationFailure(res));
      return;
    }
    onRunnerSaved(res.data.runner);
    setVerifyingRunner(null);
    if (res.data.stale_ignored) {
      onBanner({
        kind: 'error',
        text: `运行器 ${res.data.runner.agent_id} 探测结果已过期，未覆盖最新配置。`,
      });
      return;
    }
    const {runner, verification_status} = res.data;
    const verified = verification_status === 'ready';
    const availability = !runner.enabled ? '仍处于禁用状态' : !runner.selectable
      ? '当前不可选' : verified ? '当前可选' : `仍使用 ${runner.active_version}`;
    const result = verified ? '已通过启动与协议握手' : READINESS_META[verification_status].label;
    onBanner({
      kind: verified ? 'ok' : 'error',
      text: `运行器 ${runner.display_name} ${result}，${availability}。${!verified && res.requestId ? ' request_id: '+res.requestId : ''}`,
    });
  };

  const handleProbeModel = async (event: FormEvent) => {
    event.preventDefault();
    if (savingConfig || !explicitAuthorized || probingModels.includes(selectedModelId.trim())) return;
    const epoch=configGeneration.current;
    const targetModel = selectedModelId.trim();
    if (!targetModel) {
      onBanner({ kind: 'error', text: '请输入要探测的模型标识。' });
      return;
    }

    const nextSeq = (probeSeqByModelRef.current.get(targetModel) ?? 0) + 1;
    probeSeqByModelRef.current.set(targetModel, nextSeq);
    setProbingModels((prev) => (prev.includes(targetModel) ? prev : [...prev, targetModel]));
    onBanner(null);

    const res = await probeModelCapability(targetModel, {
      explicit_authorized: explicitAuthorized,
      expected_config_version: platformConfigVersion,
    });

    if (!mountedRef.current || deny(res)) return;
    if (probeSeqByModelRef.current.get(targetModel)!==nextSeq) return;
    setProbingModels(prev=>prev.filter(item=>item!==targetModel));
    if(epoch!==configGeneration.current) return;
    if (!res.ok || !res.data) {
      onBanner({
        kind: 'error',
        text: operationFailure(res),
      });
      return;
    }

    const snapshot=res.data.snapshot;
    if (res.data.stale_ignored || (snapshot && (snapshot.model_id!==targetModel ||
        snapshot.gateway_config_version!==platformConfigVersion || snapshot.gateway_base_url!==gateway))) {
      onBanner({
        kind: 'error',
        text: `模型 ${modelLabel(targetModel)} 的迟到探测结果未覆盖新配置（已丢弃过期写入）。`,
      });
      return;
    }

    if (res.data.snapshot) {
      onCapabilityUpdated(res.data.snapshot);
    }

    const diagnostic = res.data.probe_status !== 'ok' && res.requestId ? ` request_id: ${res.requestId}` : '';
    const visionLabel = VISION_BADGE[res.data.vision_status]?.label ?? res.data.vision_status;
    const thinkingLabel =
      THINKING_BADGE[res.data.thinking_status]?.label ?? res.data.thinking_status;
    onBanner({
      kind: res.data.probe_status === 'ok' ? 'ok' : 'error',
      text: `模型 ${modelLabel(targetModel)} 探测完成：${visionLabel}，${thinkingLabel}（测量时间：${res.data.measured_at_utc}）。${diagnostic}`,
    });
  };

  return (
    <div className="space-y-6">
      {/* 1. Agent Runners Registry & Startup/Handshake Readiness */}
      {exit.confirmation}
      <section data-testid="agent-runners-section" className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Cpu className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="text-[16px] font-semibold">Agent 运行器注册与就绪状态</h2>
          </div>
          <button
            type="button"
            data-testid="btn-open-register-runner"
            onClick={openRegisterModal}
            className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)]"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>注册自定义运行器</span>
          </button>
        </div>

        <div className="space-y-3">
          {runners.map((runner) => {
            const readyMeta = READINESS_META[runner.readiness_status] ?? READINESS_META.unverified;
            const defaultModels = runner.default_models ?? [];
            return (
              <article
                key={runner.agent_id}
                data-testid={`runner-card-${runner.agent_id}`}
                className="min-w-0 space-y-2.5 [overflow-wrap:anywhere] rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[14px] font-semibold">{runner.display_name}</span>
                    <span className="rounded-md bg-[var(--rail)] px-2 py-0.5 font-mono text-[11px] text-[var(--muted)]">
                      {protocols[runner.protocol_family]}
                    </span>
                    <span className="rounded-md bg-[var(--rail)] px-2 py-0.5 text-[11px] text-[var(--muted)]">
                      {runner.builtin ? '内置' : '自定义'}
                    </span>
                    <span
                      data-testid={`runner-readiness-${runner.agent_id}`}
                      className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${readyMeta.cls}`}
                    >
                      {readyMeta.label}
                    </span>
                    <span
                      data-testid={`runner-selectable-${runner.agent_id}`}
                      className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                        runner.selectable
                          ? 'bg-[var(--tint)] text-[var(--accent)]'
                          : 'bg-[var(--rail)] text-[var(--muted)]'
                      }`}
                    >
                      {runner.selectable ? '可选' : runner.enabled ? '未就绪不可选' : '已禁用'}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      data-testid={`btn-open-verify-${runner.agent_id}`}
                      onClick={() => openVerifyModal(runner)}
                      className="inline-flex items-center gap-1 rounded-[9px] bg-[var(--primary)] px-3 py-1 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)]"
                    >
                      <ShieldCheck className="h-3.5 w-3.5" />
                      <span>验证启动与握手</span>
                    </button>
                    <button
                      type="button"
                      data-testid={`btn-edit-runner-${runner.agent_id}`}
                      onClick={() => openEditModal(runner)}
                      className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1 text-[12px] font-medium hover:bg-[var(--hover)]"
                    >
                      <Sliders className="h-3.5 w-3.5" />
                      <span>配置与升级</span>
                    </button>
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--muted)]">
                  <span className="break-all">
                    NPM 包：<span className="font-mono text-[var(--ink)]">{runner.npm_package}</span>
                  </span>
                  <span>
                    声明版本：<span className="font-mono text-[var(--ink)]">{runner.pinned_version}</span>
                  </span>
                  <span>
                    生效版本：
                    <span
                      data-testid={`runner-active-version-${runner.agent_id}`}
                      className="font-mono text-[var(--ink)]"
                    >
                      {runner.active_version ?? '未发布'}
                    </span>
                  </span>
                  {runner.candidate_version && (
                    <span>
                      候选版本 {runner.candidate_version} · {READINESS_META[runner.candidate_status].label}
                      {runner.selectable && runner.active_version &&
                        ['unknown', 'failed'].includes(runner.candidate_status) && ` · 仍使用 ${runner.active_version}`}
                    </span>
                  )}
                  {runner.rollback_version && (
                    <span>
                      回滚目标：<span className="font-mono text-[var(--ink)]">{runner.rollback_version}</span>
                    </span>
                  )}
                  <span className="font-mono">v{runner.version}</span>
                </div>

                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--muted)]">
                  <span className="break-all">
                    生效镜像摘要：
                    <span className="font-mono text-[var(--ink)]">
                      {runner.active_image_digest ?? '尚未通过验证'}
                    </span>
                  </span>
                  {runner.candidate_image_digest && runner.candidate_image_digest !== runner.active_image_digest && (
                    <span className="break-all">候选镜像摘要：<code>{runner.candidate_image_digest}</code></span>
                  )}
                  <span>
                    协议能力：
                    <span className="text-[var(--ink)]">
                      {summarizeProtocolCapabilities(
                        runner.handshake_verified ? runner.protocol_capabilities : undefined,
                      )}
                    </span>
                  </span>
                </div>

                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--muted)]">
                  <span>
                    默认模型：
                    <span className="font-mono text-[var(--ink)]">
                      {defaultModels.length > 0 ? defaultModels.map(modelLabel).join(', ') : '未勾选'}
                    </span>
                  </span>
                  <span>
                    实测时间：{runner.last_verified_at_utc ?? '尚未实测'}
                    {runner.last_latency_ms !== null && runner.last_latency_ms !== undefined
                      ? ` (${runner.last_latency_ms} ms)`
                      : ''}
                  </span>
                </div>

                {runner.last_diagnostic && (
                  <div
                    data-testid={`runner-diagnostic-${runner.agent_id}`}
                    className={`flex items-start gap-2 rounded-xl border px-3 py-2 text-[12px] ${
                      runner.candidate_status === 'ready' && runner.readiness_status === 'ready'
                        ? 'border-[var(--line)] bg-[var(--paper)] text-[var(--muted)]'
                        : 'border-red-500/25 bg-[var(--rose)] text-red-900 dark:text-red-200'
                    }`}
                  >
                    {runner.candidate_status === 'ready' ? (
                      <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
                    ) : (
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                    )}
                    <span className="break-words">{'未通过验证，请核对版本与握手协议。'}</span>
                  </div>
                )}
              </article>
            );
          })}
        </div>
      </section>

      {/* 2. LiteLLM Model Capability Probe */}
      <section
        data-testid="model-capabilities-section"
        className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="text-[16px] font-semibold">LiteLLM 模型视觉与思考能力实测探测</h2>
          </div>
          <span className="text-[12px] text-[var(--muted)]">
            使用管理员个人 LiteLLM SK 与固定无敏感测试样例；不修改个人模型选择
          </span>
        </div>

        <form onSubmit={(e) => void handleProbeModel(e)} className="space-y-3">
          <div className="flex flex-wrap items-end gap-3">
            <div className="min-w-[220px] flex-1">
              <label htmlFor="probe-model-id" className="block text-[12px] font-medium">
                目标模型标识
              </label>
              <input
                id="probe-model-id"
                data-testid="input-probe-model-id"
                type="text"
                value={probeInput}
                onChange={e=>{setQuickSelection(null);setProbeInput(e.target.value);}}
                placeholder={quickSelection?'使用已选模型，输入可替换':'输入模型标识'}
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
              />
            </div>

            <label className="inline-flex items-center gap-2 pb-1.5 text-[12px]">
              <input
                type="checkbox"
                data-testid="checkbox-probe-authorized"
                checked={explicitAuthorized}
                onChange={(e) => setExplicitAuthorized(e.target.checked)}
              />
              <span>管理员显式授权探测</span>
            </label>

            <button
              type="submit"
              data-testid="btn-probe-model"
              disabled={savingConfig || !explicitAuthorized || !selectedModelId.trim() || probingModels.includes(selectedModelId.trim())}
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-55"
            >
              {probingModels.includes(selectedModelId.trim()) ? '探测中…' : '立即探测能力'}
            </button>
          </div>

          {quickModels.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
              <span className="text-[var(--muted)]">快速选择：</span>
              {quickModels.map((mid) => (
                <button
                  key={mid}
                  type="button"
                  data-testid={`chip-probe-model-${modelLabel(mid)}`}
                  aria-pressed={selectedModelId===mid}
                  onClick={()=>{
                    setQuickSelection(mid);
                    setProbeInput(modelLabel(mid)===mid ? mid : '');
                  }}
                  className={`rounded-full border px-2.5 py-0.5 font-mono ${
                    selectedModelId === mid
                      ? 'border-[var(--accent)] bg-[var(--tint)] text-[var(--accent)]'
                      : 'border-[var(--line)] bg-[var(--paper)] text-[var(--muted)] hover:bg-[var(--hover)]'
                  }`}
                >
                  {modelLabel(mid)}
                </button>
              ))}
            </div>
          )}
        </form>

        <div className="space-y-2.5">
          {capabilities.length === 0 ? (
            <p className="text-[12px] text-[var(--muted)]">
              暂无已保存的模型能力探测记录；点击“立即探测能力”记录真实测量时间与支持能力。
            </p>
          ) : (
            capabilities.map((cap) => {
              const vBadge = VISION_BADGE[cap.vision_status] ?? VISION_BADGE.unknown;
              const tBadge = THINKING_BADGE[cap.thinking_status] ?? THINKING_BADGE.unknown;
              const levels = cap.thinking_levels ?? [];
              return (
                <article
                  key={cap.snapshot_id}
                  data-testid={`capability-card-${modelLabel(cap.model_id)}`}
                  className="space-y-1.5 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-[13px] font-semibold">{modelLabel(cap.model_id)}</span>
                      <span
                        data-testid={`cap-vision-${modelLabel(cap.model_id)}`}
                        className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-medium ${vBadge.cls}`}
                      >
                        <Eye className="h-3 w-3" />
                        <span>{vBadge.label}</span>
                      </span>
                      <span
                        data-testid={`cap-thinking-${modelLabel(cap.model_id)}`}
                        className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${tBadge.cls}`}
                      >
                        {tBadge.label}
                        {levels.length > 0 ? ` (${levels.join('/')})` : ''}
                      </span>
                      {cap.snapshot_stale && (
                        <span
                          data-testid={`cap-stale-${modelLabel(cap.model_id)}`}
                          className="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium text-amber-900 dark:text-amber-200"
                        >
                          过期快照，请重新探测
                        </span>
                      )}
                    </div>
                    <span className="font-mono text-[11px] text-[var(--muted)]">
                      cfg v{cap.gateway_config_version}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-[var(--muted)]">
                    <span data-testid={`cap-probed-at-${modelLabel(cap.model_id)}`}>
                      实测时间：{cap.probed_at_utc}
                    </span>
                    <span>
                      延迟：{cap.latency_ms !== null && cap.latency_ms !== undefined ? `${cap.latency_ms} ms` : '-'}
                    </span>

                  </div>

                  {cap.diagnostic && (
                    <div
                      data-testid={`cap-diagnostic-${modelLabel(cap.model_id)}`}
                      className="break-words text-[11px] text-red-800 dark:text-red-200"
                    >
                      探测异常，请核对网关配置与模型授权。
                    </div>
                  )}
                </article>
              );
            })
          )}
        </div>
      </section>

      {/* Register Custom Runner Modal */}
      <AccessibleModal
        open={registerOpen}
        title="注册自定义 Agent 运行器"
        description="只接受受控 NPM 包、固定版本与协议族。服务端核验镜像并验证启动与握手后，已启用的版本才可选。"
        testId="register-runner-modal"
        onClose={exit.dismiss}
      >
        <form onChange={()=>setDirty(true)} onSubmit={(e) => void handleRegisterSubmit(e)} className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="reg-runner-id" className="block text-[12px] font-medium">
                运行器标识 (agent_id)
              </label>
              <input
                id="reg-runner-id"
                data-testid="input-reg-runner-id"
                type="text"
                value={regId}
                onChange={(e) => setRegId(e.target.value)}
                placeholder="例如 custom-pi"
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
              />
            </div>
            <div>
              <label htmlFor="reg-runner-name" className="block text-[12px] font-medium">
                显示名称
              </label>
              <input
                id="reg-runner-name"
                data-testid="input-reg-runner-name"
                type="text"
                value={regName}
                onChange={(e) => setRegName(e.target.value)}
                placeholder="例如 Custom Agent Runner"
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px]"
              />
            </div>
            <div>
              <label htmlFor="reg-runner-pkg" className="block text-[12px] font-medium">
                NPM 包名
              </label>
              <input
                id="reg-runner-pkg"
                data-testid="input-reg-runner-pkg"
                type="text"
                value={regPackage}
                onChange={(e) => setRegPackage(e.target.value)}
                placeholder="例如 @acme/custom-agent"
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
              />
            </div>
            <div>
              <label htmlFor="reg-runner-ver" className="block text-[12px] font-medium">
                固定版本号 (SemVer)
              </label>
              <input
                id="reg-runner-ver"
                data-testid="input-reg-runner-ver"
                type="text"
                value={regVersion}
                onChange={(e) => setRegVersion(e.target.value)}
                placeholder="例如 0.1.0"
                className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
              />
            </div>
          </div>

          <div>
            <label htmlFor="reg-runner-proto" className="block text-[12px] font-medium">
              协议兼容族
            </label>
            <select
              id="reg-runner-proto"
              data-testid="select-reg-runner-proto"
              value={regProtocol}
              onChange={(e) => setRegProtocol(e.target.value as ProtocolFamily)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px]"
            >
              {Object.entries(protocols).map(([value,label])=><option key={value} value={value}>{label}</option>)}
            </select>
          </div>

          <div>
            <label htmlFor="reg-runner-models" className="block text-[12px] font-medium">
              默认推荐模型列表（逗号分隔）
            </label>
            <input
              id="reg-runner-models"
              data-testid="input-reg-runner-models"
              type="text"
              value={regModelsCsv}
              onChange={(e) => setRegModelsCsv(e.target.value)}
              placeholder="输入模型标识，用逗号分隔"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>

          <div>
            <label htmlFor="reg-runner-digest" className="block text-[12px] font-medium">
              候选镜像摘要（可选，sha256:...）
            </label>
            <input
              id="reg-runner-digest"
              data-testid="input-reg-runner-digest"
              type="text"
              value={regDigest}
              onChange={(e) => setRegDigest(e.target.value)}
              placeholder="sha256:..."
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>

          {regError && (
            <div
              role="alert"
              data-testid="reg-runner-error"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {regError}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={exit.dismiss}
              disabled={savingRegister}
              className="rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[12px] hover:bg-[var(--hover)]"
            >
              取消
            </button>
            <button
              type="submit"
              data-testid="btn-submit-register-runner"
              disabled={savingRegister}
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-55"
            >
              {savingRegister ? '注册中…' : '提交注册'}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* Edit / Upgrade Runner Modal */}
      <AccessibleModal
        open={editingRunner !== null}
        title={editingRunner ? `配置与升级 ${editingRunner.display_name}` : '编辑运行器'}
        description="修改版本或镜像摘要仅暂存候选版本，不会覆盖正在服务的已验证版本。"
        testId="edit-runner-modal"
        onClose={exit.dismiss}
      >
        <form onChange={()=>setDirty(true)} onSubmit={(e) => void handleEditSubmit(e)} className="space-y-3">
          <div>
            <label htmlFor="edit-runner-name" className="block text-[12px] font-medium">
              显示名称
            </label>
            <input
              id="edit-runner-name"
              data-testid="input-edit-runner-name"
              type="text"
              value={editName}
              onChange={(e) => setEditName(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px]"
            />
          </div>
          <div>
            <label htmlFor="edit-runner-ver" className="block text-[12px] font-medium">
              目标 NPM 版本 (SemVer)
            </label>
            <input
              id="edit-runner-ver"
              data-testid="input-edit-runner-ver"
              type="text"
              value={editVersion}
              onChange={(e) => setEditVersion(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>
          <div>
            <label htmlFor="edit-runner-digest" className="block text-[12px] font-medium">
              候选镜像摘要 (sha256:...)
            </label>
            <input
              id="edit-runner-digest"
              data-testid="input-edit-runner-digest"
              type="text"
              value={editDigest}
              onChange={(e) => setEditDigest(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>
          <div>
            <p className="text-xs text-[var(--muted)]">当前 · {editingRunner?.default_models?.map(modelLabel).join('、') || '未设置'}{' '}
              <button type="button" disabled={savingEdit} onClick={()=>{setDirty(true);setEditModelsCsv('');}}>清空模型列表</button>
            </p>
            <label htmlFor="edit-runner-models" className="block text-[12px] font-medium">
              默认模型列表（逗号分隔）
            </label>
            <input
              id="edit-runner-models"
              data-testid="input-edit-runner-models"
              type="text"
              value={editModelsCsv ?? ''}
              placeholder={editModelsCsv===null?'保留当前列表，输入后整体替换':'将替换当前列表'}
              onChange={(e) => setEditModelsCsv(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>
          <label className="inline-flex items-center gap-2 text-[12px]">
            <input
              type="checkbox"
              data-testid="checkbox-edit-runner-enabled"
              checked={editEnabled}
              onChange={(e) => setEditEnabled(e.target.checked)}
            />
            <span>启用此运行器（禁用后阻止新会话）</span>
          </label>

          {editRunnerError && (
            <div
              role="alert"
              data-testid="edit-runner-error"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {editRunnerError}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={exit.dismiss}
              disabled={savingEdit}
              className="rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[12px] hover:bg-[var(--hover)]"
            >
              取消
            </button>
            <button
              type="submit"
              data-testid="btn-submit-edit-runner"
              disabled={savingEdit}
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-55"
            >
              {savingEdit ? '保存中…' : '保存运行器配置'}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* Verify Startup + Handshake Modal */}
      <AccessibleModal
        open={verifyingRunner !== null}
        title={verifyingRunner ? `验证 ${verifyingRunner.display_name} 启动与握手` : '验证运行器'}
        description="执行启动和协议握手验证。验证成功后切换生效版本，禁用状态保持不变。"
        testId="verify-runner-modal"
        onClose={exit.dismiss}
      >
        <form onChange={()=>setDirty(true)} onSubmit={(e) => void handleVerifySubmit(e)} className="space-y-3">
          <div>
            <label htmlFor="verify-runner-ver" className="block text-[12px] font-medium">
              待验证版本 (SemVer)
            </label>
            <input
              id="verify-runner-ver"
              data-testid="input-verify-runner-ver"
              type="text"
              value={verifyVersion}
              onChange={(e) => setVerifyVersion(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>
          <div>
            <label htmlFor="verify-runner-digest" className="block text-[12px] font-medium">
              待验证镜像摘要 (sha256:&lt;64位十六进制&gt;)
            </label>
            <input
              id="verify-runner-digest"
              data-testid="input-verify-runner-digest"
              type="text"
              value={verifyDigest}
              onChange={(e) => setVerifyDigest(e.target.value)}
              placeholder="sha256:..."
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
          </div>

          {verifyError && (
            <div
              role="alert"
              data-testid="verify-runner-error"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {verifyError}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={exit.dismiss}
              disabled={runningVerify}
              className="rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[12px] hover:bg-[var(--hover)]"
            >
              取消
            </button>
            <button
              type="submit"
              data-testid="btn-submit-verify-runner"
              disabled={runningVerify}
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-55"
            >
              {runningVerify ? '验证中…' : '执行启动与握手验证'}
            </button>
          </div>
        </form>
      </AccessibleModal>
    </div>
  );
}
