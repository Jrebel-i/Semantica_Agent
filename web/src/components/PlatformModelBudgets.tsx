import { Panel } from './ui/Panel';
import { TableContainer } from './ui/TableContainer';
import { StatusBadge } from './ui/StatusBadge';
import { modelLabel } from './operationLabels';
import type { PlatformSkConfigData } from '../lib/operationsApi';

export function PlatformModelBudgets({ config }: { config: PlatformSkConfigData }) {
  const generation = config.default_distill_model || 'qwen-plus';
  const verification = config.default_verify_model || generation;
  const budgets = Array.isArray(config.model_budgets) ? config.model_budgets : [];
  const secondary = config.secondary_verify_model ?? '';
  const models = new Set([generation, verification, secondary, ...budgets.map(row => row?.model)].filter(Boolean));

  return (
    <Panel variant="section" title="后台模型预算" aria-label="后台模型预算" badge={<StatusBadge tone="neutral">只读</StatusBadge>}
      className="space-y-3 border-t border-[var(--line)] pt-4 text-[13px] [overflow-wrap:anywhere]">
      <p className="text-[var(--muted)]">
        按已保存的模型核对完整请求。多模型路由需在部署时配置共同的安全下界。
        {!config.default_distill_model && '生成模型留空时，A 区使用 qwen-plus。'}
        {!config.default_verify_model && '校验模型留空时沿用生成模型。'}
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
          const roles = [generation === model && '生成', verification === model && (secondary ? '校验 1' : '校验'), secondary === model && '校验 2'].filter(Boolean);
          return (
            <tr key={model}>
              <th scope="row">{roles.join(' / ') || '其他模型'} · <code>{modelLabel(model)}</code></th>
              {!row ? (
                <td colSpan={4}><StatusBadge tone="danger">缺少可信预算，已阻止调用。请核对部署配置。</StatusBadge></td>
              ) : (
                <>
                  <td>{row.input_limit > 0 ? (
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
