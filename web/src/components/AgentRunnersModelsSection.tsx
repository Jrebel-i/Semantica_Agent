import { Plus, ShieldCheck, Sliders, Activity } from 'lucide-react';
import { SystemIdentifier } from './SystemIdentifier';
import { ActionBanner } from './RequestStateView';
import { Button } from './ui/Button';
import { Panel } from './ui/Panel';
import { EmptyState } from './ui/EmptyState';
import { Notice } from './ui/Notice';
import { TableContainer } from './ui/TableContainer';
import { StatusBadge, type StatusBadgeProps } from './ui/StatusBadge';
import { FormActions, FormError, SelectField, TextField } from './ui/FormControls';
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
  deny: (response: AccessResult) => boolean;
}

type Feedback = { kind: 'ok' | 'error'; text: string } | null;
type BadgeMap = Record<string, { label: string; tone: StatusBadgeProps['tone'] }>;
const READINESS_META: BadgeMap = {
  pending_verification: { label: '待验证', tone: 'neutral' },
  unverified: { label: '未验证', tone: 'neutral' },
  ready: { label: '已就绪', tone: 'green' },
  failed: { label: '验证失败', tone: 'danger' },
  unknown: { label: '未知', tone: 'amber' },
};

const VISION_BADGE: BadgeMap = {
  supported: { label: '视觉：支持图片', tone: 'green' },
  unsupported: { label: '视觉：纯文本', tone: 'neutral' },
  unknown: { label: '视觉：未知', tone: 'amber' },
};

const THINKING_BADGE: BadgeMap = {
  supported: { label: '思考：支持', tone: 'green' },
  unsupported: { label: '思考：仅标准推理', tone: 'neutral' },
  unknown: { label: '思考：未知', tone: 'amber' },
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
  const [runnerBanner, onBanner] = useState<Feedback>(null);
  const [probeBanner, setProbeBanner] = useState<Feedback>(null);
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
    setProbeBanner(null);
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
      setProbeBanner({ kind: 'error', text: '请输入要探测的模型标识。' });
      return;
    }

    const nextSeq = (probeSeqByModelRef.current.get(targetModel) ?? 0) + 1;
    probeSeqByModelRef.current.set(targetModel, nextSeq);
    setProbingModels((prev) => (prev.includes(targetModel) ? prev : [...prev, targetModel]));
    setProbeBanner(null);

    const res = await probeModelCapability(targetModel, {
      explicit_authorized: explicitAuthorized,
      expected_config_version: platformConfigVersion,
    });

    if (!mountedRef.current || deny(res)) return;
    if (probeSeqByModelRef.current.get(targetModel)!==nextSeq) return;
    setProbingModels(prev=>prev.filter(item=>item!==targetModel));
    if(epoch!==configGeneration.current) return;
    if (!res.ok || !res.data) {
      setProbeBanner({
        kind: 'error',
        text: `${modelLabel(targetModel)} · ${operationFailure(res)}`,
      });
      return;
    }

    const snapshot=res.data.snapshot;
    if (res.data.stale_ignored || (snapshot && (snapshot.model_id!==targetModel ||
        snapshot.gateway_config_version!==platformConfigVersion || snapshot.gateway_base_url!==gateway))) {
      setProbeBanner({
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
    setProbeBanner({
      kind: res.data.probe_status === 'ok' ? 'ok' : 'error',
      text: `模型 ${modelLabel(targetModel)} 探测完成：${visionLabel}，${thinkingLabel}（测量时间：${res.data.measured_at_utc}）。${diagnostic}`,
    });
  };

  return (
    <div className="space-y-6">
      {/* 1. Agent Runners Registry & Startup/Handshake Readiness */}
      <Panel id="platform-runners" tabIndex={-1} data-testid="agent-runners-section" className="scroll-mt-4 space-y-3"
        title="Agent 运行器注册与就绪状态" description="核对生效版本与候选版本。候选验证失败时，原有可用版本继续提供服务。"
        actions={<Button variant="primary" data-testid="btn-open-register-runner" onClick={openRegisterModal}
          leadingIcon={<Plus size={16} />}>注册自定义运行器</Button>}>
        <ActionBanner banner={runnerBanner} testId="runner-banner" icon />
        {!runners.length && <EmptyState title="暂无已注册运行器" />}
        <div className="divide-y divide-[var(--line)]">
          {runners.map((runner) => {
            const readyMeta = READINESS_META[runner.readiness_status] ?? READINESS_META.unverified;
            const defaultModels = runner.default_models ?? [];
            return (
              <article
                key={runner.agent_id}
                data-testid={`runner-card-${runner.agent_id}`}
                className="min-w-0 space-y-2 py-4 [overflow-wrap:anywhere]"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[14px] font-semibold">{runner.display_name}</span>
                    <StatusBadge tone="neutral">{protocols[runner.protocol_family]}</StatusBadge>
                    <StatusBadge tone="neutral">{runner.builtin ? '内置' : '自定义'}</StatusBadge>
                    <StatusBadge dot tone={readyMeta.tone} data-testid={`runner-readiness-${runner.agent_id}`}>{readyMeta.label}</StatusBadge>
                    <StatusBadge tone={runner.selectable ? 'green' : runner.enabled ? 'amber' : 'neutral'}
                      data-testid={`runner-selectable-${runner.agent_id}`}>
                      {runner.selectable ? '可选' : runner.enabled ? '未就绪不可选' : '已禁用'}
                    </StatusBadge>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <Button size="sm" data-testid={`btn-open-verify-${runner.agent_id}`} onClick={() => openVerifyModal(runner)}
                      leadingIcon={<ShieldCheck size={16} />}>验证启动与握手</Button>
                    <Button variant="ghost" size="sm" data-testid={`btn-edit-runner-${runner.agent_id}`} onClick={() => openEditModal(runner)}
                      leadingIcon={<Sliders size={16} />}>配置与升级</Button>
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
                  <details>
                    <summary className="cursor-pointer py-2 text-[var(--accent)]">运行器编号与镜像摘要</summary>
                    <dl className="grid gap-2 text-[var(--ink)]">
                      <SystemIdentifier label="运行器编号" value={runner.agent_id} />
                      {runner.active_image_digest
                        ? <SystemIdentifier key={runner.active_image_digest} label="生效镜像摘要" value={runner.active_image_digest} />
                        : <div><dt>生效镜像摘要</dt><dd>尚未通过验证</dd></div>}
                      {runner.candidate_image_digest && runner.candidate_image_digest !== runner.active_image_digest &&
                        <SystemIdentifier key={runner.candidate_image_digest} label="候选镜像摘要" value={runner.candidate_image_digest} />}
                    </dl>
                  </details>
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
                  <Notice data-testid={`runner-diagnostic-${runner.agent_id}`}
                    tone={runner.candidate_status === 'ready' && runner.readiness_status === 'ready' ? 'info' : 'warning'}>
                    {runner.candidate_status === 'ready' && runner.readiness_status === 'ready'
                      ? '验证已通过，详细诊断请在运行事件中核对。' : '未通过验证，请核对版本与握手协议。'}
                  </Notice>
                )}
              </article>
            );
          })}
        </div>
      </Panel>

      <Panel id="platform-probes" tabIndex={-1} data-testid="model-capabilities-section" className="scroll-mt-4 space-y-4"
        title="LiteLLM 模型视觉与思考能力探测" description="使用管理员个人 LiteLLM SK 与固定无敏感测试样例，不修改个人模型选择。">

        <form onSubmit={(e) => void handleProbeModel(e)} className="space-y-3">
          <div className="flex flex-wrap items-end gap-3">
            <div className="min-w-[220px] flex-1">
              <TextField id="probe-model-id" data-testid="input-probe-model-id" label="目标模型标识" mono size="medium"
                value={probeInput} onValue={value=>{setQuickSelection(null);setProbeInput(value);}}
                placeholder={quickSelection?'使用已选模型，输入可替换':'输入模型标识'} />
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

            <Button type="submit" data-testid="btn-probe-model" loading={probingModels.includes(selectedModelId.trim())}
              disabled={savingConfig || !explicitAuthorized || !selectedModelId.trim()} leadingIcon={<Activity size={16} />}>
              {probingModels.includes(selectedModelId.trim()) ? '探测中…' : '立即探测能力'}
            </Button>
          </div>

          {quickModels.length > 0 && (
            <div className="flex flex-wrap items-center gap-2 text-[13px]">
              <span className="text-[var(--muted)]">快速选择：</span>
              {quickModels.map((mid) => (
                <Button size="sm" variant="ghost"
                  key={mid}
                  data-testid={`chip-probe-model-${modelLabel(mid)}`}
                  aria-pressed={selectedModelId===mid}
                  onClick={()=>{
                    setQuickSelection(mid);
                    setProbeInput(modelLabel(mid)===mid ? mid : '');
                  }}
                  className="max-w-full font-mono aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)]"
                >
                  <span className="truncate">{modelLabel(mid)}</span>
                </Button>
              ))}
            </div>
          )}
        </form>

        <ActionBanner banner={probeBanner} testId="model-probe-banner" icon />
        {capabilities.length === 0 ? <EmptyState title="暂无已保存的模型能力探测记录" description="授权后点击立即探测能力，查看实测结果。" /> :
          <TableContainer stickyHeader aria-label="模型实测能力" className="max-h-[420px]">
            <table className="min-w-[760px]">
              <thead><tr>{['模型','视觉','思考','配置版本','实测时间','延迟'].map(label=><th key={label} scope="col">{label}</th>)}</tr></thead>
              <tbody>{capabilities.map((cap) => {
              const vBadge = VISION_BADGE[cap.vision_status] ?? VISION_BADGE.unknown;
              const tBadge = THINKING_BADGE[cap.thinking_status] ?? THINKING_BADGE.unknown;
              const levels = cap.thinking_levels ?? [];
              return (
                <tr key={cap.snapshot_id} data-testid={`capability-card-${modelLabel(cap.model_id)}`}>
                  <th scope="row"><code>{modelLabel(cap.model_id)}</code>
                    {cap.snapshot_stale && <StatusBadge tone="amber" data-testid={`cap-stale-${modelLabel(cap.model_id)}`}>过期快照，请重新探测</StatusBadge>}
                    {cap.diagnostic && <Notice tone="warning" data-testid={`cap-diagnostic-${modelLabel(cap.model_id)}`}>探测异常，请核对网关配置与模型授权。</Notice>}
                  </th>
                  <td><StatusBadge tone={vBadge.tone} data-testid={`cap-vision-${modelLabel(cap.model_id)}`}>{vBadge.label}</StatusBadge></td>
                  <td><StatusBadge tone={tBadge.tone} data-testid={`cap-thinking-${modelLabel(cap.model_id)}`}>
                    {tBadge.label}{levels.length > 0 ? ` (${levels.join('/')})` : ''}
                  </StatusBadge></td>
                  <td className="font-mono">cfg v{cap.gateway_config_version}</td>
                  <td data-testid={`cap-probed-at-${modelLabel(cap.model_id)}`}>{cap.probed_at_utc}</td>
                  <td className="tabular-nums">{cap.latency_ms != null ? `${cap.latency_ms} ms` : '—'}</td>
                </tr>
              );
            })}</tbody>
            </table>
          </TableContainer>}
      </Panel>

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
            <TextField
              id="reg-runner-id" data-testid="input-reg-runner-id" label="运行器标识 (agent_id)" mono
              value={regId} onValue={setRegId}
              placeholder="例如 custom-pi"
            />
            <TextField
              id="reg-runner-name" data-testid="input-reg-runner-name" label="显示名称"
              value={regName} onValue={setRegName}
              placeholder="例如 Custom Agent Runner"
            />
            <TextField
              id="reg-runner-pkg" data-testid="input-reg-runner-pkg" label="NPM 包名" mono
              value={regPackage} onValue={setRegPackage}
              placeholder="例如 @acme/custom-agent"
            />
            <TextField
              id="reg-runner-ver" data-testid="input-reg-runner-ver" label="固定版本号 (SemVer)" mono
              value={regVersion} onValue={setRegVersion}
              placeholder="例如 0.1.0"
            />
          </div>

          <SelectField
            id="reg-runner-proto" data-testid="select-reg-runner-proto" label="协议兼容族"
            value={regProtocol}
            onChange={(e) => setRegProtocol(e.target.value as ProtocolFamily)}
          >
            {Object.entries(protocols).map(([value,label])=><option key={value} value={value}>{label}</option>)}
          </SelectField>

          <TextField
            id="reg-runner-models" data-testid="input-reg-runner-models" label="默认推荐模型列表（逗号分隔）" mono
            value={regModelsCsv} onValue={setRegModelsCsv}
            placeholder="输入模型标识，用逗号分隔"
          />

          <TextField
            id="reg-runner-digest" data-testid="input-reg-runner-digest" label="候选镜像摘要（可选，sha256:...）" mono
            value={regDigest} onValue={setRegDigest}
            placeholder="sha256:..."
          />

          <FormError message={regError} testId="reg-runner-error" />

          <FormActions compact submitId="btn-submit-register-runner" onCancel={exit.dismiss} pending={savingRegister}>
            {savingRegister ? '注册中…' : '提交注册'}
          </FormActions>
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
          <TextField
            id="edit-runner-name" data-testid="input-edit-runner-name" label="显示名称"
            value={editName} onValue={setEditName}
          />
          <TextField
            id="edit-runner-ver" data-testid="input-edit-runner-ver" label="目标 NPM 版本 (SemVer)" mono
            value={editVersion} onValue={setEditVersion}
          />
          <TextField
            id="edit-runner-digest" data-testid="input-edit-runner-digest" label="候选镜像摘要 (sha256:...)" mono
            value={editDigest} onValue={setEditDigest}
          />
          <div>
            <p className="text-xs text-[var(--muted)]">当前 · {editingRunner?.default_models?.map(modelLabel).join('、') || '未设置'}{' '}
              <Button size="sm" variant="ghost" disabled={savingEdit} onClick={()=>{setDirty(true);setEditModelsCsv('');}}>清空模型列表</Button>
            </p>
            <TextField id="edit-runner-models" label="默认模型列表（逗号分隔）" mono data-testid="input-edit-runner-models"
              value={editModelsCsv ?? ''} onValue={setEditModelsCsv}
              placeholder={editModelsCsv===null?'保留当前列表，输入后整体替换':'将替换当前列表'} />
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

          <FormError message={editRunnerError} testId="edit-runner-error" />

          <FormActions compact submitId="btn-submit-edit-runner" onCancel={exit.dismiss} pending={savingEdit}>
            {savingEdit ? '保存中…' : '保存运行器配置'}
          </FormActions>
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
          <TextField
            id="verify-runner-ver" data-testid="input-verify-runner-ver" label="待验证版本 (SemVer)" mono
            value={verifyVersion} onValue={setVerifyVersion}
          />
          <TextField
            id="verify-runner-digest" data-testid="input-verify-runner-digest"
            label="待验证镜像摘要 (sha256:&lt;64位十六进制&gt;)" mono
            value={verifyDigest} onValue={setVerifyDigest}
            placeholder="sha256:..."
          />

          <FormError message={verifyError} testId="verify-runner-error" />

          <FormActions compact submitId="btn-submit-verify-runner" onCancel={exit.dismiss} pending={runningVerify}>
            {runningVerify ? '验证中…' : '执行启动与握手验证'}
          </FormActions>
        </form>
      </AccessibleModal>
      {exit.confirmation}
    </div>
  );
}
