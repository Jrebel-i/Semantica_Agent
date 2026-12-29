import { useId, useState } from 'react';
import type { BuildPage } from '../lib/buildsApi';
import { ChevronDown } from 'lucide-react';
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';

const categories = new Map([
  ['b1_missing_column', ['B1 缺列', '去核对 B1 表列，修正缺失列的绑定。']],
  ['b1_type_drift', ['B1 类型漂移', '去核对 B1 字段类型与转换规则。']],
  ['b2_lineage_changed', ['B2 血缘变化', '去复核 B2 血缘和上游来源。']],
  ['b3_transform_changed', ['B3 加工变化', '去核对 B3 加工逻辑、过滤条件与聚合方式。']],
  ['grain_proof', ['D2 粒度证明失效', '去确认 D2 粒度声明，重新验证唯一键。']],
  ['join_proof', ['JOIN 证明失效', '去补充关联证明，复核关联键与基数。']],
  ['business_conflict', ['业务冲突', '请业务负责人在知识审校中裁决冲突口径。']],
  ['source_withdrawn', ['A 区来源撤回', '请补充获授权的替代来源并重新送审。']],
  ['unknown', ['影响范围未知', '请先核实触发依据和受影响资产，再提交重验。']],
  ['deprecated', ['资产已废弃', '请确认替代口径或移除已废弃引用。']],
  ['evidence_damaged', ['证据锚点受损', '请核对 A 区原文变更并重新补证送审。']],
  ['missing_exception', ['缺少例外条款', '请补齐例外条款并送审。']],
  ['physical', ['物理绑定异常', '去核对 B1 表列与字段绑定。']],
]);
const unknown = ['影响范围未知', '请核实未识别的原因代码并联系维护者。'];

interface AssetImpactsProps {
  items: BuildPage['impacts'];
  verified?: BuildPage['impacts_verified'];
  rootCauseGroups?: BuildPage['root_cause_groups'];
  rootCauseCount?: BuildPage['root_cause_count'];
}

export function AssetImpacts({ items, verified, rootCauseGroups, rootCauseCount }: AssetImpactsProps) {
  const [showAssets, setShowAssets] = useState(false);
  const [expandedRoot, setExpandedRoot] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const prefix = useId();
  if (verified === false) return <Notice tone="danger">当前发布清单摘要无法核验，影响状态未知</Notice>;
  if (!items?.length && !rootCauseGroups?.length) return null;
  const grouped = !!rootCauseGroups?.length && !showAssets;
  const title = grouped ? `根因故障 · ${rootCauseCount ?? rootCauseGroups.length}` : `资产影响 · ${items?.length ?? 0}`;
  return (
    <Panel variant="section" title={title} aria-label="资产影响" className="space-y-2 [overflow-wrap:anywhere]"
      actions={!!rootCauseGroups?.length && <div className="flex flex-wrap gap-2">
        <Button size="sm" aria-pressed={grouped} variant={grouped ? 'primary' : 'secondary'} onClick={() => setShowAssets(false)}>按根因聚合</Button>
        <Button size="sm" aria-pressed={!grouped} variant={grouped ? 'secondary' : 'primary'} onClick={() => setShowAssets(true)}>按受影响资产明细</Button>
      </div>}>
      {grouped ? rootCauseGroups.map((group, index) => {
        const groupKey = `${group.cause_code}::${group.root_ref}::${index}`;
        const open = expandedRoot === groupKey;
        const id = `${prefix}-root-${index}`;
        const badgeLabel = group.label || categories.get(group.cause_code)?.[0] || group.cause_code;
        return (
          <article key={groupKey} className="wb-card space-y-2 p-3">
            <div className="flex flex-wrap items-center gap-2">
              <StatusBadge tone="danger">{badgeLabel}</StatusBadge>
              <code>{group.root_ref}</code>
            </div>
            <p>{group.summary}</p>
            <Button size="sm" aria-expanded={open} aria-controls={id} onClick={() => setExpandedRoot(open ? null : groupKey)}>
              受影响资产数 · {group.affected_count}<ChevronDown aria-hidden size={16} className={open ? 'rotate-180' : ''} />
            </Button>
            <ul id={id} hidden={!open} className="space-y-1 font-mono">
              {open && group.affected_refs.map(ref => <li key={ref}>{ref}</li>)}
            </ul>
          </article>
        );
      }) : !items?.length ? <p>暂无资产明细</p> : items.map((asset, index) => {
        const remaining = asset.causes.filter(c => !c.recovery_basis?.trim()).length;
        const recovered = asset.status === 'recovered' && remaining === 0 && asset.causes.length > 0;
        const label = recovered ? '已按依据恢复' : asset.status === 'hidden' ? '专题已隐藏' : '禁止取数';
        const open = expanded === asset.ref;
        const id = `${prefix}-${index}`;
        return (
          <article key={asset.ref} className="wb-card p-3">
            <Button variant="ghost" className="w-full flex-wrap justify-start whitespace-normal text-left" aria-expanded={open}
              aria-controls={id} onClick={() => setExpanded(open ? null : asset.ref)}>
              <StatusBadge className="min-w-0 whitespace-normal" tone={recovered ? 'green' : 'danger'}>
                {asset.ref} · {label} · {remaining} 项未解除 / 共 {asset.causes.length} 项
              </StatusBadge>
              <ChevronDown aria-hidden size={16} className={`ml-auto ${open ? 'rotate-180' : ''}`} />
            </Button>
            {!recovered && <Notice role="note" tone="warning">{remaining ? `仍有 ${remaining} 项原因未解除` : '恢复状态尚未核实'}，暂禁止恢复取数</Notice>}
            <ul id={id} hidden={!open} className="divide-y divide-[var(--line)]">
              {open && asset.causes.map(cause => {
                const [category, action] = categories.get(cause.cause_code) ?? unknown;
                const basis = cause.recovery_basis?.trim();
                return (
                  <li key={cause.id} className="space-y-1 py-2">
                    <StatusBadge tone={basis ? 'neutral' : 'danger'}>{category}</StatusBadge>
                    <strong className="ml-2">{basis ? '已解除' : '未解除'} · {cause.reason}</strong>
                    {cause.ref !== asset.ref && <p>上游资产 · {cause.ref}</p>}
                    <p>定义摘要 · {cause.definition_sha256}</p>
                    <p>触发依据 · {cause.trigger_evidence}</p>
                    <p>恢复依据 · {basis || '待复核、验证并重新发布'}</p>
                    {!basis && <p className="text-[var(--accent)]">{action}</p>}
                  </li>
                );
              })}
            </ul>
          </article>
        );
      })}
    </Panel>
  );
}
