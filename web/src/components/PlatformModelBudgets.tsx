import { modelLabel } from './operationLabels';
import type { PlatformSkConfigData } from '../lib/operationsApi';

export function PlatformModelBudgets({ config }: { config: PlatformSkConfigData }) {
  const generation = config.default_distill_model || 'qwen-plus';
  const verification = config.default_verify_model || generation;
  const budgets = Array.isArray(config.model_budgets) ? config.model_budgets : [];
  const models = new Set([generation, verification, ...budgets.map(row => row?.model).filter(Boolean)]);

  return (
    <section aria-label="后台模型预算" className="space-y-3 text-[13px] [overflow-wrap:anywhere]">
      <h3 className="text-[15px] font-semibold">后台模型预算</h3>
      <p className="text-[var(--muted)]">
        只读 · 按已保存的模型核对完整请求。多模型路由需在部署时配置共同的安全下界。
        {!config.default_distill_model && '生成模型留空时，A 区使用 qwen-plus。'}
        {!config.default_verify_model && '校验模型留空时沿用生成模型。'}
      </p>
      <div className="grid gap-3 md:grid-cols-2">
        {Array.from(models, model => {
          const row = budgets.find(item => item?.model === model &&
            item.source === 'deployment' && item.count_method === 'utf8_bytes' &&
            /^[0-9a-f]{64}$/.test(item.version) && Number.isSafeInteger(item.input_limit) &&
            [item.target_input, item.output_reserve, item.output, item.margin, item.window]
              .every(limit => Number.isSafeInteger(limit) && limit > 0));
          const roles = [generation === model && '生成', verification === model && '校验'].filter(Boolean);
          return (
            <article key={model} className="min-w-0 space-y-2 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3">
              <h4 className="font-semibold">{roles.join(' / ') || '其他模型'} · {modelLabel(model)}</h4>
              {!row ? (
                <p>缺少可信预算，已阻止调用。请核对部署配置。</p>
              ) : (
                <>
                  {row.input_limit > 0 ? (
                    <p className="font-medium text-[var(--accent)]">有效输入 {row.input_limit} 字节</p>
                  ) : <p>窗口不足，已阻止调用。请调整部署配置。</p>}
                  <p>窗口 {row.window} · 目标输入 {row.target_input} · 安全余量 {row.margin}</p>
                  <p>输出上限 {row.output} · 输出预留 {row.output_reserve}</p>
                  <p>来源 · 部署配置 · 计数方式 <code>{row.count_method}</code></p>
                  <p className="text-xs text-[var(--muted)]">预算版本 <code>{row.version}</code></p>
                </>
              )}
            </article>
          );
        })}
      </div>
    </section>
  );
}
