import { Panel } from './ui/Panel';
import { TableContainer } from './ui/TableContainer';
import { StatusBadge } from './ui/StatusBadge';
import { modelLabel } from './operationLabels';
import { modelSlotError, type PlatformSkConfigData } from '../lib/operationsApi';

function hasBudget(config: PlatformSkConfigData, name: string, verifier: boolean) {
  const row = config.model_budgets?.find(item => item.model === name);
  return !!row && row.input_limit > 0 && (!verifier || (row.audit_input_limit ?? row.input_limit) > 0);
}

export function ModelReadiness({config,dirty=false}: {config: PlatformSkConfigData; dirty?: boolean}) {
  const slots = [config.default_distill_model, config.default_verify_model, config.secondary_verify_model].map(name => name?.trim() || '');
  const count = slots.filter(Boolean).length;
  const distinct = count === 3 && !modelSlotError(config);
  const funded = slots.every((name,i) => name && hasBudget(config,name,i>0));
  const ready = !dirty && migrationModelIssues(config).length === 0;
  return <div aria-live="polite" className="flex flex-wrap items-center gap-2 tabular-nums">
    <StatusBadge tone={distinct?'green':'amber'}>{distinct?'三模型互不相同':count<3?`模型槽位 ${count}/3`:'模型重复'}</StatusBadge>
    <StatusBadge tone={funded?'green':'amber'}>{funded?'预算齐备':'预算未齐备'}</StatusBadge>
    <StatusBadge tone={ready?'green':dirty?'neutral':'amber'}>semantic_v2 {dirty?'保存后核对':ready?'已就绪':'未就绪'}</StatusBadge>
  </div>;
}

// Saving incomplete slots is allowed. Only a confirmed, current policy can start a migration.
export function migrationModelIssues(config: PlatformSkConfigData, dirty = false) {
  const policy = config.verification_policy;
  const issues: string[] = [];
  if (!config.bound) issues.push('未绑定平台凭据');
  if (!config.base_url) issues.push('未配置平台网关');
  const problem = modelSlotError(config);
  if (problem) issues.push(problem);
  const slots = [
    ['推理模型', config.default_distill_model],
    ['核对模型', config.default_verify_model],
    ['核对模型 2', config.secondary_verify_model],
  ] as const;
  slots.forEach(([role, model], index) => {
    const name = model?.trim();
    if (!name) {
      issues.push('未配置' + role);
      return;
    }
    if (!hasBudget(config,name,index>0)) {
      issues.push(role + '缺少可用预算');
    }
  });
  if (!policy || policy.stage1_protocol !== 'semantic_v2' || policy.stage2_protocol !== 'semantic_v2') {
    issues.push('请由平台运维确认两个阶段均启用 semantic_v2');
  }
  // Policy details refer to the saved configuration. Never render free-form model diagnostics.
  if (!dirty && policy) {
    if (policy.quorum_required !== 2 || policy.independent_verifier_count !== 2) {
      issues.push('需要两个独立核验模型全部通过');
    }
    if (!issues.length && (!policy.semantic_v2_ready || policy.blockers?.length)) {
      issues.push('平台核验策略未就绪，请核对网关、预算与部署配置');
    }
  }
  return issues;
}

export function PlatformModelBudgets({ config }: { config: PlatformSkConfigData }) {
  const generation = config.default_distill_model;
  const verification = config.default_verify_model;
  const budgets = Array.isArray(config.model_budgets) ? config.model_budgets : [];
  const secondary = config.secondary_verify_model ?? '';
  const models = new Set([generation, verification, secondary, ...budgets.map(row => row?.model)].filter(Boolean));

  return (
    <Panel variant="section" title="后台模型预算" aria-label="后台模型预算" badge={<StatusBadge tone="neutral">只读</StatusBadge>}
      className="space-y-3 border-t border-[var(--line)] pt-4 text-[13px] [overflow-wrap:anywhere]">
      <p className="text-[var(--muted)]">
        按已保存的模型核对完整请求。多模型路由需在部署时配置共同的安全下界。
        迁移需分别为推理模型和两个核验模型配置预算。
      </p>
      <TableContainer aria-label="已保存模型的部署预算">
        <table className="min-w-[780px] tabular-nums">
          <thead><tr>{['用途与模型','调用状态','输入与窗口','输出与预留','预算依据'].map(label => <th scope="col" key={label}>{label}</th>)}</tr></thead>
          <tbody>
        {Array.from(models, model => {
          const row = budgets.find(item => item?.model === model &&
            item.source === 'deployment' && item.count_method === 'utf8_bytes' &&
            /^[0-9a-f]{64}$/.test(item.version) && Number.isSafeInteger(item.input_limit) &&
            [item.target_input, item.output_reserve, item.output, item.margin, item.window]
              .every(limit => Number.isSafeInteger(limit) && limit > 0));
          const roles = [generation === model && '生成', verification === model && '校验 1', secondary === model && '校验 2'].filter(Boolean);
          return (
            <tr key={model}>
              <th scope="row">{roles.join(' / ') || '其他模型'} · <code>{modelLabel(model)}</code></th>
              {!row ? (
                <td colSpan={4}><StatusBadge tone="danger">缺少可信预算，已阻止调用。请核对部署配置。</StatusBadge></td>
              ) : (
                <>
                  <td>{row.input_limit > 0 && (model === generation || (row.audit_input_limit ?? row.input_limit) > 0) ? (
                    <StatusBadge tone="green">有效输入 {row.input_limit} 字节</StatusBadge>
                  ) : <StatusBadge tone="danger">窗口不足，已阻止调用。请调整部署配置。</StatusBadge>}</td>
                  <td>窗口 {row.window} · 目标输入 {row.target_input} · 安全余量 {row.margin}</td>
                  <td>输出上限 {row.output} · 输出预留 {row.output_reserve}</td>
                  <td><details><summary className="cursor-pointer text-[var(--accent)]">部署配置 · <code>{row.count_method}</code></summary>
                  {row.audit_input_limit != null && Number.isSafeInteger(row.audit_input_limit) && row.audit_input_limit > 0 && (
                    <p>审计输入 {row.audit_input_limit} 字节
                      {row.audit_output_reserve != null && ` · 输出预留 ${row.audit_output_reserve}`}
                      {row.audit_response_bytes != null && ` · 响应上限 ${row.audit_response_bytes} 字节`}
                    </p>
                  )}
                  <p className="max-w-[24ch] text-[12px] text-[var(--muted)]">预算版本 <code className="select-all">{row.version}</code></p>
                  </details></td>
                </>
              )}
            </tr>
          );
        })}
          </tbody>
        </table>
      </TableContainer>
    </Panel>
  );
}
