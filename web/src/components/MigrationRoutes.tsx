import {ArrowRight, TriangleAlert} from 'lucide-react';
import {operationText} from './operationLabels';
import {StatusBadge} from './ui/StatusBadge';
import {TableContainer} from './ui/TableContainer';
import {Button} from './ui/Button';
import type {migrationLocations} from './migrationLocations';
import type {Schema} from './useMigration';

export type RouteContext={locations:ReturnType<typeof migrationLocations>;onSelectFile?:(path:string)=>void};

type Rule = Schema['SynthesisRuleLink'];
type Fact = Schema['SynthesisFilterFactView'];
const statuses = {
  bound: ['已绑定','green'], reused: ['已复用','info'], not_required: ['不需要绑定','neutral'],
  missing_evidence: ['没有对应依据','amber'], candidate_pending: ['候选待核实','amber'], unknown: ['映射状态未知','neutral'],
} as const;

export function MappingStatus({status}: {status: Rule['mapping_status']}) {
  if (!status) return null;
  const [label,tone] = statuses[status];
  return <StatusBadge tone={tone}>{label}</StatusBadge>;
}

export function MappingChain({mapping,name}: {mapping: Schema['SynthesisMappingLink']; name?: string|null}) {
  const field = [mapping.semantic_model,mapping.logical_field].filter(Boolean).join('.');
  return <div className="min-w-0 space-y-1 border-l-2 border-[var(--line)] pl-3 text-[13px]">
    <div className="flex flex-wrap items-center gap-2">
      <span>{operationText(mapping.concept_display_name || name || '概念未知')}</span>
      <ArrowRight size={15} aria-hidden="true" className="shrink-0 text-[var(--muted)]"/>
      <strong>{operationText(field || '逻辑字段未知')}</strong>
      {mapping.role_alias && <span>角色 · {operationText(mapping.role_alias)}</span>}
      <StatusBadge tone={mapping.reused?'info':'green'}>{mapping.reused?'已复用':'新增'}</StatusBadge>
    </div>
    <code className="text-xs text-[var(--sub)]">{operationText(mapping.binding_ref)}</code>
    {(mapping.source_table || mapping.filter_predicate) ? <details>
      <summary className="cursor-pointer text-[var(--accent)]">查看物理依据</summary>
      {mapping.source_table && <p>来源表 · <code>{operationText(mapping.source_table)}</code></p>}
      {mapping.filter_predicate && <p>筛选 · <code>{operationText(mapping.filter_predicate)}</code></p>}
    </details> : <p>物理依据不可用</p>}
  </div>;
}

function SourcePosition({fact}: {fact: Fact}) {
  if (fact.source_spans?.length) return fact.source_spans.map((span,i)=><p key={i}>
    {span.doc_id} · {span.version_id} · 第 {span.start_line}–{span.end_line} 行
  </p>);
  return fact.source_lines?.length ? `第 ${fact.source_lines.join('、')} 行` : '未知';
}

function FilterFacts({facts,anchor,target,locations,onSelectFile}: RouteContext & {facts:Fact[];anchor:string;target?:string|null}) {
  const topics=[...new Set(facts.flatMap(f=>f.topic_paragraph?[f.topic_paragraph]:[]))];
  const fields=[...new Set(facts.flatMap(f=>f.structured_target?[f.structured_target]:[]))];
  const model=locations.model(target);
  const jump=(path?:string)=>path && onSelectFile && <Button size="sm" onClick={()=>onSelectFile(path)}>查看文件差异 · {path}</Button>;
  const linkClass='text-[var(--accent)] underline underline-offset-2';
  return <><TableContainer aria-label="逐行筛选核对" className="max-w-full">
    <table aria-label="筛选条件与专题正文" className="min-w-[1000px] table-fixed tabular-nums [overflow-wrap:anywhere]">
      <thead><tr>{['用途','业务说明与条件','结构化去向','专题段落','原文位置','核对结论'].map((label,i)=>
        <th key={label} scope="col" className={['w-[12%]','w-[20%]','w-[17%]','w-[15%]','w-[15%]','w-[21%]'][i]}>{label}</th>)}</tr></thead>
      <tbody>{facts.map(fact=><tr key={fact.fact_id} className="align-top">
        <th scope="row" className="font-medium">{operationText(fact.purpose_label)}</th>
        <td>{operationText(fact.public_text)}{fact.predicate ? <details>
          <summary className="cursor-pointer text-[var(--accent)]">查看物理条件</summary>
          <code className="text-xs text-[var(--sub)]">{operationText(fact.predicate)}</code>
        </details> : <p>物理依据不可用</p>}</td>
        <td>{fact.structured_target ? <a className={linkClass} href={`#${anchor}-field-${fields.indexOf(fact.structured_target)}`}>{operationText(fact.structured_target)}</a>
          : fact.topic_paragraph?'仅专题':'未编入'}</td>
        <td>{fact.topic_paragraph ? <a className={linkClass} href={`#${anchor}-topic-${topics.indexOf(fact.topic_paragraph)}`}>{fact.topic_paragraph}</a> : '未记录'}</td>
        <td><SourcePosition fact={fact}/></td>
        <td><div className="flex flex-wrap gap-1">
          {fact.issues?.length ? fact.issues.map((issue,i)=><StatusBadge key={i} className="max-w-full whitespace-normal text-balance"
            tone={['待确认强制性','未找到引用方'].includes(issue)?'amber':'danger'}>{operationText(issue)}</StatusBadge>)
            : fact.issues ? <StatusBadge tone="green">已完整交付</StatusBadge> : <StatusBadge tone="neutral">核对结论未知</StatusBadge>}
        </div></td>
      </tr>)}</tbody>
    </table>
  </TableContainer>
  {fields.map((field,i)=><div key={field} id={`${anchor}-field-${i}`} tabIndex={-1} className="space-y-1 scroll-mt-2">
    <p>结构化字段 · {target && `${target} · `}<code>{operationText(field)}</code></p>
    {jump(model) || <p>需在提案文件差异中核对结构化字段</p>}
  </div>)}
  {topics.map((ref,i)=>{
    const paragraph=locations.paragraph(ref);
    return <div key={ref} id={`${anchor}-topic-${i}`} tabIndex={-1} className="space-y-1 scroll-mt-2">
      <p className="text-xs text-[var(--sub)]">专题段落 · {ref}</p>
      <p className="whitespace-pre-wrap">{paragraph?.text || '需在提案文件差异中核对完整段落'}</p>
      {jump(paragraph?.path)}
    </div>;
  })}
  </>;
}

export function TopicAndFilters({link,anchor,...context}: RouteContext & {link:Rule;anchor:string}) {
  const topic = link.topic_details;
  const paragraph = topic ? topic.knowledge_ref + (topic.section_anchor ? '#'+topic.section_anchor : '') : link.paragraph;
  return <>
    {paragraph && <div id={anchor} tabIndex={-1} className="space-y-1 scroll-mt-2">
      {topic && <div className="flex flex-wrap items-center gap-2">
        {topic.title && <strong>{operationText(topic.title)}</strong>}
        {topic.standalone && <StatusBadge icon={<TriangleAlert size={14} aria-hidden="true"/>} tone="amber">归属待核对</StatusBadge>}
      </div>}
      <p className="text-xs text-[var(--sub)]">专题段落 · {paragraph}</p>
      {link.paragraph && link.paragraph!==paragraph && <p>专题段落 · {link.paragraph}</p>}
      {topic?.write_reason && <p>写入原因 · {operationText(topic.write_reason)}</p>}
      {!!topic?.owner_names?.length && <p>引用方 · {topic.owner_names.map(operationText).join('、')}</p>}
    </div>}
    {!!link.filter_facts?.length && <FilterFacts facts={link.filter_facts} target={link.target_ref} anchor={anchor} {...context}/>}
  </>;
}
