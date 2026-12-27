import { labelOf } from '../lib/reviewLabels';
import { ReviewAuditDetails } from './ReviewAuditDetails';
import { ReviewMarkdownView } from './ReviewMarkdownView';
import { StatusBadge } from './ui/StatusBadge';

export interface EvidenceExcerptCardProps {
  excerpt?: string | null;
  sourceType?: string | null;
  title?: string | null;
  docId?: string | null;
  targetRef?: string | null;
  versionId?: string | null;
  startLine?: number | null;
  endLine?: number | null;
  scope?: string | null;
  effectiveFrom?: string | null;
  effectiveTo?: string | null;
  compact?: boolean;
  showTechnicalHeader?: boolean;
  testId?: string;
}

const sources = {
  zone_a: '知识文档', zone_b: '数仓元数据', zone_c: 'C 区语义', policy: '业务制度',
  business_policy: '业务制度', manual: '人工补充', conversation: '对话记录', sql_log: '历史 SQL',
};
const fields = {
  display_name: '中文名', name: '名称', description: '业务描述', definition: '业务定义',
  expression: '计算公式', formula: '计算公式', business_formula: '业务公式', sql: 'SQL',
  dataset: '所属数据集', scope: '适用范围', filters: '过滤条件', required_filters: '必要筛选',
  effective_from: '生效日期', effective_to: '失效日期', effective_window: '有效期',
  fields: '字段', field: '字段', type: '类型', data_type: '数据类型', source: '来源',
  operator: '运算符', value: '值', unit: '单位', grain: '粒度', exceptions: '例外',
  dependencies: '依赖项', null_rounding: '空值与舍入', bindings: '绑定', synonyms: '同义词',
  column: '物理列', table: '物理表', filter_predicate: '过滤谓词', conditions: '适用条件',
  depends_on_metrics: '依赖指标', concept_refs: '关联概念', join_keys: '关联键', role_alias: '角色',
  metric_variants: '指标变体', supported_dimensions: '支持维度', unsupported_dimensions: '禁用维度',
  concept_ref: '概念', relationship_path: '关系路径', composite_keys: '复合键', ref: '标识',
};

export function BusinessValue({ value, field = '', depth = 0 }: { value: unknown; field?: string; depth?: number }) {
  if (value == null) return <span>—</span>;
  if (typeof value === 'object') {
    if (depth >= 6) return <code>{JSON.stringify(value)}</code>;
    if (Array.isArray(value)) return value.length ? (
      <ul className="flex flex-wrap gap-1.5">
        {value.map((item, i) => <li key={i} className="min-w-0 rounded-md bg-[var(--sheet)] px-2 py-1 text-[13px] ring-1 ring-inset ring-[var(--line)]">
          <BusinessValue value={item} field={field} depth={depth + 1} />
        </li>)}
      </ul>
    ) : <span>空列表</span>;
    const entries = Object.entries(value);
    return entries.length ? (
      <dl className="space-y-2">
        {entries.map(([key, item]) => (
          <div className="grid grid-cols-[minmax(0,25%)_minmax(0,1fr)] gap-2" key={key}>
            <dt className="text-[13px] text-[var(--sub)]">{labelOf(fields, key, key)}</dt>
            <dd><BusinessValue value={item} field={key} depth={depth + 1} /></dd>
          </div>
        ))}
      </dl>
    ) : <span>空对象</span>;
  }
  if (/sql|expression|formula|filter_predicate|公式|表达式/i.test(field)) {
    return <pre className="overflow-x-auto rounded-md bg-[var(--rail)] p-2 font-mono text-[13px]"><code>{String(value)}</code></pre>;
  }
  return <span className="whitespace-pre-wrap">{typeof value === 'boolean' ? (value ? '是' : '否') : String(value)}</span>;
}

type ParsedExcerpt =
  | { kind: 'json'; data: Record<string, unknown> }
  | { kind: 'raw_json' }
  | { kind: 'markdown' };

export function parseExcerpt(text: string): ParsedExcerpt {
  const trimmed = text.trimStart();
  if (!trimmed.startsWith('{') && !trimmed.startsWith('[')) return { kind: 'markdown' };
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return { kind: 'json', data: parsed as Record<string, unknown> };
    }
    return { kind: 'raw_json' };
  } catch {
    // Frozen JSON objects/arrays may end mid-payload; preserve verbatim without Markdown parsing,
    // while keeping Markdown lines beginning with `[label](url)` or `[1] note` in Markdown mode.
    const looksLikeJsonArray = /^\[\s*(?:\{|\[|"|(?:(?:-?\d+(?:\.\d+)?)|true|false|null)\s*(?:,|$))/.test(trimmed);
    return trimmed.startsWith('{') || looksLikeJsonArray ? { kind: 'raw_json' } : { kind: 'markdown' };
  }
}

function BusinessExcerpt({ data, raw }: { data: Record<string, unknown>; raw: string }) {
  const name = [data['中文名'], data.display_name, data.name].find(v => typeof v === 'string' && v.trim());
  const rows = Object.entries(data).filter(([key]) => key !== 'ref' && (Object.hasOwn(fields, key) || /[\u4e00-\u9fff]/.test(key)));
  const visible = rows.filter(([key, value]) => !(typeof name === 'string' && ['中文名', 'display_name', 'name'].includes(key) && value === name));
  return (
    <>
      {typeof name === 'string' && <h5 className="font-semibold">{name}</h5>}
      {(visible.length > 0 || !rows.length) && <BusinessValue value={rows.length ? Object.fromEntries(visible) : data} />}
      <details className="text-[13px]">
        <summary className="cursor-pointer text-[var(--accent)]">查看原始结构</summary>
        <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--rail)] p-3">{raw}</pre>
      </details>
    </>
  );
}

export function EvidenceExcerptCard({
  excerpt, sourceType, title, docId, targetRef, versionId, startLine, endLine, scope,
  effectiveFrom, effectiveTo, compact, showTechnicalHeader, testId,
}: EvidenceExcerptCardProps) {
  const raw = excerpt ?? '';
  const parsed = parseExcerpt(raw);
  const lines = startLine != null || endLine != null
    ? `第 ${startLine ?? endLine}${endLine != null && startLine != null && endLine !== startLine ? `–${endLine}` : ''} 行` : undefined;
  const audit = [
    { label: '文档编号', value: docId }, { label: '目标引用', value: targetRef },
    { label: '版本编号', value: versionId }, { label: '原文位置', value: lines },
  ];
  return (
    <div data-testid={testId} className={`wb-card text-sm [overflow-wrap:anywhere] ${compact ? 'space-y-2 p-3' : 'space-y-3 p-4'}`}>
      <header className="flex flex-wrap items-center gap-2 text-[13px] text-[var(--sub)]">
        <StatusBadge tone="green">{labelOf(sources, sourceType?.toLowerCase(), sourceType || '证据摘录')}</StatusBadge>
        {(title || docId) && <strong className="text-sm text-[var(--ink)]">{title || docId}</strong>}
        {scope && <span>适用范围 · {scope}</span>}
        {(effectiveFrom || effectiveTo) && <span>有效期 · {effectiveFrom || '未注明'} 至 {effectiveTo || '未注明'}</span>}
      </header>
      {showTechnicalHeader && <p className="font-mono text-xs text-[var(--sub)]">{audit.map(item => item.value).filter(Boolean).join(' · ')}</p>}
      {parsed.kind === 'json' ? (
        <BusinessExcerpt data={parsed.data} raw={raw} />
      ) : parsed.kind === 'raw_json' ? (
        <pre className="max-h-72 overflow-auto whitespace-pre-wrap rounded-lg border border-[var(--line)] bg-[var(--rail)] p-3 font-mono text-xs">{raw}</pre>
      ) : raw.trim() ? (
        <ReviewMarkdownView text={raw} compact={compact} />
      ) : (
        <p className="text-[var(--sub)]">暂无证据摘录</p>
      )}
      {!showTechnicalHeader && <ReviewAuditDetails title="证据溯源" subtitle="" items={audit} />}
    </div>
  );
}
