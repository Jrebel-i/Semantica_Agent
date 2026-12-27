import { labelOf, RISK_FLAG_LABELS, SEMANTIC_CHANGE_LABELS, SEMANTIC_KIND_LABELS } from '../lib/reviewLabels';
import { ReviewAuditDetails } from './ReviewAuditDetails';
import { ReviewMarkdownView } from './ReviewMarkdownView';
import { object, records } from './semanticBrowser';
import { StatusBadge } from './ui/StatusBadge';

type Row = Record<string, unknown>;
export interface SemanticChangeCardProps {
  diff: Row;
  fact?: Row;
}

const checkLabels = {
  formula: '计算公式', unit: '单位', units: '单位', scope: '适用范围', effective_window: '有效期',
  required_filters: '必要筛选', exceptions: '例外', dependencies: '依赖项', null_rounding: '空值与舍入',
};

function CheckResult({ value }: { value: unknown }) {
  const check = object(value);
  const status = typeof value === 'string' ? value : check.status;
  const passed = typeof value === 'boolean' ? value : check.passed;
  if (status === 'not_applicable') return <StatusBadge tone="neutral">不适用</StatusBadge>;
  if (passed === false || status === 'failed') return <StatusBadge tone="danger">未通过</StatusBadge>;
  if (status === 'unverified') return <StatusBadge tone="amber">未核验</StatusBadge>;
  if (passed === true || status === 'verified' || status === 'passed') return <StatusBadge tone="green">通过</StatusBadge>;
  return <StatusBadge tone="neutral">待确认</StatusBadge>;
}

function EquivalenceChecks({ checks }: { checks: unknown }) {
  const entries = Object.entries(object(checks));
  return (
    <section className="space-y-2">
      <h5 className="font-semibold">等价性核验</h5>
      {!entries.length && <span>暂无核验结果</span>}
      <dl className="flex flex-wrap gap-2">
        {entries.map(([key, value]) => {
          const note = object(value).note ?? object(value).detail;
          return (
            <div key={key} className="flex flex-wrap items-center gap-2 rounded-lg bg-[var(--rail)] px-2 py-1 text-[13px]">
              <dt>{labelOf(checkLabels, key, key)}</dt>
              <dd><CheckResult value={value} />{typeof note === 'string' && <span className="ml-2">{note}</span>}</dd>
            </div>
          );
        })}
      </dl>
    </section>
  );
}

function TopicComparison({ row }: { row: Row }) {
  return (
    <div className="grid min-w-0 gap-2 min-[721px]:grid-cols-2">
      {(['before', 'after'] as const).map(side => {
        const before = side === 'before';
        const value = row[`${side}_section`];
        const section = object(value);
        const text = typeof value === 'string' ? value : section.text ?? section.markdown;
        return (
          <div key={side} className={`min-w-0 space-y-2 rounded-lg p-3 ${before
            ? 'bg-[var(--diff-del-bg)] text-[var(--diff-del-fg)]'
            : 'bg-[var(--diff-add-bg)] text-[var(--diff-add-fg)]'}`}>
            <div className="flex items-center gap-2 text-[13px] font-semibold">
              <span className="select-none">{before ? '−' : '+'}</span>
              {before ? '原段落' : '新段落'}
            </div>
            {Array.isArray(section.heading_path) && <p className="text-xs">{section.heading_path.join(' / ')}</p>}
            <ReviewMarkdownView compact text={typeof text === 'string' ? text : '—'} />
          </div>
        );
      })}
    </div>
  );
}

function topicAudit(row: Row) {
  return (['before', 'after'] as const).flatMap(side => {
    const label = side === 'before' ? '原段落' : '新段落';
    const section = object(row[`${side}_section`]);
    return [
      { label: `${label}指纹`, value: String(row[`${side}_content_sha256`] ?? section.content_sha256 ?? '') },
      { label: `${label}锚点`, value: String(section.section_anchor ?? '') },
      { label: `${label}行号`, value: [section.start_line, section.end_line].filter(v => v != null).join('–') },
    ];
  });
}

export function SemanticChangeCard({ diff, fact }: SemanticChangeCardProps) {
  const flags = [...new Set([diff.risk_flags, fact?.risk_flags].flatMap(value => Array.isArray(value) ? value.map(String) : []))];
  const highRisk = flags.length > 0 || diff.risk_level === 'L3' || fact?.risk_level === 'L3';
  return (
    <section className="space-y-3 rounded-lg bg-[var(--tint2)] p-3 text-sm [overflow-wrap:anywhere]">
      <header className="flex flex-wrap items-center gap-2">
        <StatusBadge tone="neutral">{labelOf(SEMANTIC_KIND_LABELS, diff.kind, '语义资产')}</StatusBadge>
        <StatusBadge tone={diff.change === 'removed' ? 'danger' : 'green'}>{labelOf(SEMANTIC_CHANGE_LABELS, diff.change, '变更')}</StatusBadge>
        <h4 className="font-semibold">{String(diff.display_name ?? diff.summary ?? diff.ref ?? '')}</h4>
      </header>
      {highRisk && <p className="wb-note wb-note-amber px-3 py-2 font-semibold text-[var(--warning)]">
        高风险{flags.length > 0 && ` · ${flags.map(flag => labelOf(RISK_FLAG_LABELS, flag, flag)).join('、')}`}
      </p>}
      {diff.equivalence_checks != null && <EquivalenceChecks checks={diff.equivalence_checks} />}
      {records(diff.topic_sections).map((section, i) => (
        <section className="space-y-2" key={i}>
          <TopicComparison row={section} />
          <ReviewAuditDetails title="段落溯源" subtitle="" items={topicAudit(section)} />
        </section>
      ))}
      <ReviewAuditDetails title="文件与引用" subtitle="" items={[
        { label: '文件路径', value: String(diff.file_path ?? '') }, { label: '资产引用', value: String(diff.ref ?? '') },
      ]} />
    </section>
  );
}
