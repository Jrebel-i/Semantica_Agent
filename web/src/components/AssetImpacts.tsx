import { useState } from 'react';
import type { BuildPage } from '../lib/buildsApi';

const labels = { hidden: '专题已隐藏', quarantine: '禁止取数', recovered: '已按依据恢复' };

export function AssetImpacts({ items, verified }: { items: BuildPage['impacts']; verified?: BuildPage['impacts_verified'] }) {
  const [expanded, setExpanded] = useState<string | null>(null);
  if (verified === false) return <p role="alert">当前发布清单摘要无法核验，影响状态未知</p>;
  if (!items?.length) return null;
  return (
    <section aria-label="资产影响" className="space-y-2 [overflow-wrap:anywhere]">
      <h3 className="font-semibold">资产影响 · {items.length}</h3>
      {items.map(asset => (
        <article key={asset.ref} className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3">
          <button type="button" className="w-full cursor-pointer text-left font-medium" aria-expanded={expanded === asset.ref}
            onClick={() => setExpanded(expanded === asset.ref ? null : asset.ref)}>
            {asset.ref} · {labels[asset.status]} · {asset.causes.filter(c => !c.recovery_basis).length} 项未解除
          </button>
          {expanded === asset.ref && <ul className="divide-y divide-[var(--line)]">
            {asset.causes.map(cause => (
              <li key={cause.id} className="space-y-1 py-2">
                <strong>{cause.recovery_basis ? '已解除' : '未解除'} · {cause.reason}</strong>
                {cause.ref !== asset.ref && <p>上游资产 · {cause.ref}</p>}
                <p>定义摘要 · {cause.definition_sha256}</p>
                <p>触发依据 · {cause.trigger_evidence}</p>
                <p>恢复依据 · {cause.recovery_basis ?? '待复核、验证并重新发布'}</p>
              </li>
            ))}
          </ul>}
        </article>
      ))}
    </section>
  );
}
