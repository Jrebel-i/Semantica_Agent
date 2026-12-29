import { PageHeader } from './ui/PageHeader';
import { Toolbar } from './ui/Toolbar';
import { Notice } from './ui/Notice';
import { Button } from './ui/Button';
import { ArrowRight, ChevronRight, Download, Pencil } from 'lucide-react';
import { StatusBadge } from './ui/StatusBadge';
import { useState } from 'react';
import type { ZoneCEntityDetail, ZoneCFileDetail } from '../lib/semanticsApi';
import { TopicPreview } from './KnowledgeTopics';
import { mappingStatuses } from './MappingLedgerPanel';
import { downloadText } from './OssieContractPanel';
import { ScenarioReverse } from './ScenarioPanel';
import { fileFolder, labels, object, records, sections } from './semanticBrowser';

const link = 'text-left font-medium text-[var(--accent)] hover:underline';
const code =
  'max-h-[60vh] overflow-auto rounded-xl border border-[var(--line)] bg-[var(--rail)] px-4 py-3.5 font-mono text-[13px] leading-[1.7] text-[var(--ink)]';
export const filename = (path: string) => path.split('/').at(-1);
type Doc=Record<string,unknown>;
function mappingFields(doc:Doc, binding:Doc, ontologies:Doc[]) {
  const fields=binding.fields;
  if(!Array.isArray(fields) || !fields.length || typeof binding.concept_ref!=='string') return;
  const bindings=records(object(records(doc.nonportable_extensions)[0]?.data).bindings);
  const same=(value:unknown)=>JSON.stringify(value)===JSON.stringify(fields);
  const siblings=bindings.filter(b=>b.concept_ref===binding.concept_ref);
  if(siblings.filter(b=>same(b.fields)).length!==1) return;
  const ontology=object(doc.ontology_ref).name;
  const frozen=ontologies.filter(o=>o.name===ontology);
  const definitions=frozen.flatMap(o=>records(o.ontology))
    .filter(c=>object(object(c.annotations).semantica).ref===binding.concept_ref);
  if(frozen.length && (definitions.length!==1 || typeof definitions[0].concept!=='string')) return;
  const concept=definitions[0]?.concept ?? (typeof binding.concept==='string' ? binding.concept : undefined);
  const identifyBy=Array.isArray(definitions[0]?.identify_by) ? definitions[0].identify_by : null;
  // Never guess concept name from snake_case ref: without an ontology file in the revision,
  // require global uniqueness of the ordered fields tuple across the entire mapping file.
  if(!concept && bindings.filter(b=>same(b.fields)).length!==1) return;
  const relPath=Array.isArray(binding.relationship_path) && binding.relationship_path.length ? binding.relationship_path : null;
  const matches=records(doc.concept_mappings).filter(cm=>typeof cm.concept==='string' && (!concept || cm.concept===concept))
    .flatMap(cm=>records(cm.object_mappings)).filter(obj=>{
      const refs=records(obj.referent_mappings);
      if(relPath){
        if(refs.length){
          if(JSON.stringify(refs.map(r=>r.relationship))!==JSON.stringify(relPath)) return false;
        }else if(!identifyBy || identifyBy.length!==1 || JSON.stringify(identifyBy)!==JSON.stringify(relPath)){
          return false;
        }
      }
      return true;
    }).map(obj=>{
      const refs=records(obj.referent_mappings);
      return refs.length ? refs : [obj];
    });
  const targets=matches.filter(entries=>same(entries.map(e=>e.expression)));
  if(targets.length!==1) return;
  return {owner:binding,key:'fields',apply:(value:unknown)=>{
    if(!Array.isArray(value) || value.length!==fields.length || new Set(value).size!==value.length ||
      !value.every(v=>typeof v==='string' && /^[^.]+\.[^.]+$/.test(v) && v.split('.')[0]===value[0].split('.')[0])) return false;
    const peerCollision=siblings.some(b=>b!==binding && JSON.stringify(b.fields)===JSON.stringify(value));
    if(peerCollision) return false;
    if(!concept && bindings.some(b=>b!==binding && JSON.stringify(b.fields)===JSON.stringify(value))) return false;
    targets[0].forEach((entry,i)=>{entry.expression=value[i];});
    binding.fields=value;
    if(value.length>1 || (Array.isArray(binding.composite_keys) && binding.composite_keys.length))
      binding.composite_keys=value.map(v=>v.split('.')[1]);
    return true;
  }};
}

// Look up the entity inside a private copy of the frozen file. Never fall back to the first entry.
export function locateSemanticField(doc: Doc, ref: string, field: string, ontologies:Doc[]=[]):
  {owner:Doc;key:string;apply?:(value:unknown)=>boolean} | undefined {
  if (!ref || !field || ['__proto__','constructor','prototype','annotations','nonportable_extensions'].includes(field)) return;
  const ontology=object(doc.ontology_ref).name;
  const model=object(doc.semantic_model_ref).name;
  if(ontology && model && ref===`mapping:${ontology}.${model}` && ['name','ontology_ref','semantic_model_ref'].includes(field) && Object.hasOwn(doc,field))
    return {owner:doc,key:field};
  const entries = sections(doc).flatMap(group => group.rows.map(row => {
    const name = row.value.name;
    const inferred = group.label === '数据集' ? `dataset:${doc.name}.${name}` :
      group.label === '字段' ? `field:${doc.name}.${row.owner}.${name}` : '';
    return { ...row, ref: row.ref || inferred };
  })).filter(row => row.ref === ref);
  if (entries.length !== 1) return;
  const entry = entries[0].value;
  if(field==='fields' && ref.startsWith('binding:')) return mappingFields(doc,entry,ontologies);
  const candidates = [entry, object(object(entry.annotations).semantica),
    ...records(entry.nonportable_extensions).filter(ext => ext.vendor_name === 'SEMANTICA').map(ext => object(ext.data))];
  if (field === 'column' && ref.startsWith('field:') && typeof object(entry.expression).sql === 'string')
    return { owner: object(entry.expression), key: 'sql' };
  if (field === 'nonportable_dialects' && ref.startsWith('field:') && Object.hasOwn(object(entry.expression),field))
    return {owner:object(entry.expression),key:field};
  if (field === 'join_keys' && ref.startsWith('join:') && Array.isArray(entry.from_columns) && Array.isArray(entry.to_columns)) {
    const from=entry.from_columns;
    const to=entry.to_columns;
    if (from.length!==to.length) return;
    return {owner:{join_keys:from.map((source,i)=>({from:source,to:to[i]}))} as Record<string,unknown>,key:field,
      apply:(value:unknown)=>{
        if(!Array.isArray(value) || !value.length || !value.every(pair=>typeof pair?.from==='string' && typeof pair?.to==='string')) return false;
        entry.from_columns=value.map(pair=>pair.from);
        entry.to_columns=value.map(pair=>pair.to);
        return true;
      }};
  }
  const owners = candidates.filter(value => Object.hasOwn(value, field));
  if (owners.length === 1) return { owner: owners[0], key: field };
}

export function title(file: ZoneCFileDetail) {
  const doc = file.structured_doc;
  return String(doc?.display_name || doc?.name || filename(file.file_path));
}

type Props = {
  projectId: string;
  file: ZoneCFileDetail;
  entry: string;
  entity?: ZoneCEntityDetail;
  warehouse: boolean;
  archived: boolean;
  edit: () => void;
  open: (key: string) => void;
  ledger: (ref: string) => void;
  modelReference: (folder: 'ontology' | 'semantic_models', name: string) => void;
  editScenario: () => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
};

function EntityLinks({
  entity: e,
  projectId,
  warehouse,
  ledger,
  open,
  onUnauthorized,
}: Pick<Props, 'projectId' | 'warehouse' | 'ledger' | 'open' | 'onUnauthorized'> & {
  entity: ZoneCEntityDetail;
}) {
  const payload = e.structured_payload;
  const follow = (ref: string) =>
    warehouse && !ref.startsWith('knowledge:') && e.entity_kind !== 'knowledge' && e.tree_commit_sha
      ? ledger(ref)
      : open(ref);
  return (
    <section data-testid="asset-dependencies" className="space-y-4 text-sm">
      {e.description && (
        <div className="space-y-1">
          <h5 className="text-[13px] font-semibold text-[var(--muted)]">业务定义</h5>
          <p className="text-[15px] leading-[1.85] text-[var(--ink)]">{e.description}</p>
        </div>
      )}

      {(e.tree_commit_sha || e.definition_sha256) && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg bg-[var(--tint2)] px-3.5 py-2 font-mono text-[12px] text-[var(--muted)]">
          {e.tree_commit_sha && (
            <span>
              目录提交 · {e.tree_commit_sha}
              {warehouse && e.batch_id ? ` · B 区 ${e.batch_id}` : ''}
            </span>
          )}
          {e.definition_sha256 && <span>定义摘要 · {e.definition_sha256}</span>}
        </div>
      )}

      {warehouse && e.entity_kind !== 'knowledge' && !e.sql_eligible && (
        <div className="rounded-lg bg-[var(--warm)] px-3.5 py-2.5 text-[13px] text-[var(--warning)]">
          {mappingStatuses[e.binding_status]} · {e.binding_status === 'unverified'
            ? '请核对下方问题。问数时将校验关联路径和最新表结构，缺少证明本身不会阻断取数。'
            : '不可用于自动生成 SQL'}
        </div>
      )}

      {!!e.physical_issues?.length && (
        <div className="space-y-1 rounded-lg bg-[var(--warm)] px-3.5 py-2.5 text-[13px] text-[var(--warning)]">
          {e.physical_issues.map((issue) => (
            <p key={issue}>{issue}</p>
          ))}
        </div>
      )}

      {e.entity_kind === 'pending_metric' && (
        <div className="rounded-lg bg-[var(--warm)] px-3.5 py-2.5 text-[13px] text-[var(--warning)]">
          待绑定，不能取数 · {String(payload.pending_reason)} · 业务公式 {String(payload.business_formula)}
        </div>
      )}

      {e.entity_kind === 'metric' && (
        <div className="space-y-1.5">
          <h5 className="text-[13px] font-semibold text-[var(--muted)]">计算口径</h5>
          <pre tabIndex={0} data-testid="detail-metric-sql" className={code}>
            {String(object(payload.expression).sql ?? '')}
          </pre>
        </div>
      )}

      {warehouse && !!e.bindings?.length && (
        <div className="space-y-1.5">
          <h5 className="text-[13px] font-semibold text-[var(--muted)]">物理字段绑定</h5>
          <div className="divide-y divide-[var(--line)] rounded-xl border border-[var(--line)] bg-[var(--sheet)]">
            {e.bindings.map((b) => (
              <button
                key={b.binding_ref}
                type="button"
                className="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left font-mono text-[13px] text-[var(--accent)] hover:bg-[var(--tint2)]"
                onClick={() => follow(b.binding_ref)}
              >
                <span>
                  角色 {b.role_alias} · {b.dataset}.{b.field} → {b.table_ref}.{b.column} {b.filter_predicate}
                </span>
                <ChevronRight size={14} className="shrink-0 text-[var(--muted)]" />
              </button>
            ))}
          </div>
        </div>
      )}

      {e.tree_commit_sha && ['concept', 'knowledge', 'metric', 'pending_metric'].includes(e.entity_kind) && (
        <ScenarioReverse
          projectId={projectId}
          warehouse={warehouse}
          commit={e.tree_commit_sha}
          target={e.entity_ref}
          onUnauthorized={onUnauthorized}
        />
      )}

      {!!e.dependency_links?.length && (
        <div className="space-y-1.5">
          <h5 className="text-[13px] font-semibold text-[var(--muted)]">依赖指标</h5>
          <div className="flex flex-wrap gap-2">
            {e.dependency_links.map((d) => (
              <Button
                key={d.entity_ref}
                type="button"
                size="sm"
                className="max-w-full whitespace-normal text-left"
                onClick={() => open(d.entity_ref)}
              >
                {d.display_name} · {d.entity_ref}
              </Button>
            ))}
          </div>
        </div>
      )}

      {!!e.sources?.length && (
        <div className="space-y-1.5">
          <h5 className="text-[13px] font-semibold text-[var(--muted)]">来源</h5>
          <div className="flex flex-wrap gap-2">
            {e.sources.map((ref) => (
              <Button
                key={ref}
                type="button"
                size="sm"
                className="max-w-full whitespace-normal text-left"
                onClick={() => follow(ref)}
              >
                {ref} →
              </Button>
            ))}
          </div>
        </div>
      )}

      {!!e.reverse_references?.length && (
        <div className="space-y-1.5">
          <h5 className="text-[13px] font-semibold text-[var(--muted)]">反向依赖</h5>
          <div className="flex flex-wrap gap-2">
            {e.reverse_references.map((d) => (
              <Button
                key={d.entity_ref}
                type="button"
                size="sm"
                className="max-w-full whitespace-normal text-left"
                onClick={() => follow(d.entity_ref)}
              >
                {d.display_name} →
              </Button>
            ))}
          </div>
        </div>
      )}

      {warehouse && e.tree_commit_sha && (
        <button type="button" className={link} onClick={() => ledger(e.entity_ref)}>
          查看该版本影响范围（{e.impact_refs?.length ?? 0}）→
        </button>
      )}
    </section>
  );
}

export function SemanticFile(props: Props) {
  const { file, entry, entity, edit, open, archived, modelReference, editScenario } = props;
  const [source, setSource] = useState(false);
  const doc = file.structured_doc;
  const folder = fileFolder(file.file_path);
  const markdown = file.file_path.endsWith('.md');
  const valid = file.validation?.valid && !!doc;
  const groups = valid ? sections(doc) : [];
  const selected = groups.flatMap((group) => group.rows).find((row) => row.key === entry);
  const relationships = records(selected?.value.relationships);
  const mismatch = entity && (entity.file_path !== file.file_path || entity.commit_sha !== file.commit_sha);
  const shortCommit =
    file.commit_sha && file.commit_sha.length > 12 ? `${file.commit_sha.slice(0, 12)}…` : file.commit_sha;

  return (
    <article className="min-w-0 space-y-4 text-sm leading-relaxed [overflow-wrap:anywhere]">
      <header className="space-y-3 border-b border-[var(--line)] pb-4">
        <PageHeader as="h2" title={title(file)}
          eyebrow={folder && labels[folder]}
          badge={<StatusBadge dot tone={valid ? 'green' : file.validation?.valid === false ? 'danger' : 'amber'}>
            {valid ? '校验通过' : file.validation?.valid === false ? '校验失败' : '校验状态未知'}
          </StatusBadge>}
          subtitle={<code className="break-all">{file.file_path}</code>}
        />
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--sub)]">
          {!markdown && typeof doc?.version === 'string' && <span>Ossie {doc.version}</span>}
          <details className="group text-[12px] text-[var(--muted)]">
            <summary className="inline-flex cursor-pointer list-none items-center gap-1 font-mono hover:text-[var(--sub)] [&::-webkit-details-marker]:hidden">
              <span>
                当前文件提交 · {shortCommit} · 模板 v{file.template_version}
              </span>
              <ChevronRight size={12.5} className="transition-transform group-open:rotate-90" />
            </summary>
            <p className="mt-1.5 break-all rounded-lg bg-[var(--tint2)] px-3 py-2 font-mono text-[12px] text-[var(--sub)]">
              {file.commit_sha.length > 12 && <>commit_sha · {file.commit_sha} · </>}
              template_version {file.template_version} · SHA-256 · {file.content_sha256}
            </p>
          </details>
        </div>
        <Toolbar actions={
          <div className="flex flex-wrap items-center gap-1.5">
            {valid && !mismatch && entity?.entity_kind === 'scenario' && entry.startsWith('scenario:') && (
              <Button
                type="button"
                variant="ghost" size="sm"
                disabled={archived}
                onClick={editScenario}
              >
                编辑场景
              </Button>
            )}
            <Button
              type="button"
              variant="ghost" size="sm"
              onClick={() => downloadText(file.file_path, file.yaml_content)}
            >
              <Download size={13.5} />
              <span>下载当前文件源码</span>
            </Button>
            <Button
              type="button"
              size="sm"
              data-testid="btn-edit-selected-entity"
              disabled={archived || !!mismatch}
              onClick={edit}
            >
              <Pencil size={13} />
              <span>编辑完整文件草稿</span>
            </Button>
          </div>
        }>
          <div role="group" aria-label="文件视图" className="wb-segment max-w-full flex-wrap text-[13px]">
            {valid && (
              <Button
                type="button"
                variant="ghost" size="sm" className="wb-segment-btn aria-pressed:font-semibold"
                aria-pressed={!source}
                onClick={() => setSource(false)}
              >
                {entry ? '条目摘录' : markdown ? '阅读专题' : '结构视图'}
              </Button>
            )}
            <Button
              type="button"
              variant="ghost" size="sm" className="wb-segment-btn aria-pressed:font-semibold"
              aria-pressed={source || !valid}
              onClick={() => setSource(true)}
            >
              完整文件源码
            </Button>
          </div>
        </Toolbar>
      </header>

      {valid && !!doc.description && !entry && (
        <p className="text-[15px] leading-[1.85] text-[var(--sub)]">{String(doc.description)}</p>
      )}

      {!valid && (
        <Notice tone="danger">
          <p className="font-medium">{file.validation?.valid === false ? '校验失败' : '无法读取结构'}，已保留完整原文。</p>
          {file.validation?.issues?.map((issue, i) => (
            <p key={i} className="mt-1 text-[12px]">
              <code>{issue.path}</code> · {issue.message}
            </p>
          ))}
        </Notice>
      )}

      {source || !valid ? (
        <pre className={code} tabIndex={0}>
          {file.yaml_content}
        </pre>
      ) : entry ? (
        <>
          {mismatch ? (
            <p role="alert" className="rounded-xl bg-[var(--rose)] p-3.5 text-[13px] text-[var(--danger)]">
              条目与文件版本不同，请返回并重新选择。
            </p>
          ) : (
            <div className="space-y-4">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h4 className="text-[19px] font-semibold text-[var(--ink)]">
                    {selected?.title ?? entity?.display_name}
                  </h4>
                  {selected?.owner && <StatusBadge tone="neutral">{selected.owner}</StatusBadge>}
                </div>
                <code className="block text-[13px] text-[var(--muted)]">{entry}</code>
              </div>

              {entity && <EntityLinks {...props} entity={entity} />}

              {!!relationships.length && (
                <div className="space-y-2">
                  <h5 className="text-[13px] font-semibold text-[var(--muted)]">概念关系</h5>
                  {relationships.map((rel) => (
                    <div
                      key={String(rel.name)}
                      className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--sheet)] px-4 py-3"
                    >
                      <div className="flex flex-wrap items-center gap-2">
                        <strong className="text-[14px] text-[var(--ink)]">{String(rel.name)}</strong>
                        <ArrowRight size={15} className="text-[var(--muted)]" />
                        {records(rel.roles).map((role, i) => (
                          <span
                            key={i}
                            className="rounded-md border border-[var(--line)] bg-[var(--tint2)] px-2 py-0.5 text-[13px]"
                          >
                            {String(role.concept)}
                            {role.name ? ` · ${role.name}` : ''}
                          </span>
                        ))}
                        {rel.multiplicity || rel.cardinality ? (
                          <StatusBadge tone="green">
                            {String(rel.multiplicity ?? rel.cardinality)}
                          </StatusBadge>
                        ) : null}
                      </div>
                      {!!rel.description && (
                        <p className="text-[13px] text-[var(--sub)]">{String(rel.description)}</p>
                      )}
                    </div>
                  ))}
                </div>
              )}

              <details
                className="group rounded-xl border border-[var(--line)] bg-[var(--sheet)]"
                open={!relationships.length && !!entity?.yaml_content}
              >
                <summary className="flex cursor-pointer list-none items-center justify-between px-3.5 py-2.5 text-[13px] font-medium text-[var(--accent)] [&::-webkit-details-marker]:hidden">
                  <span>查看条目原文</span>
                  <ChevronRight size={14} className="transition-transform group-open:rotate-90" />
                </summary>
                <pre tabIndex={0} className="max-h-[50vh] overflow-auto border-t border-[var(--line)] bg-[var(--rail)] px-4 py-3 font-mono text-[12px] leading-[1.65] text-[var(--ink)]">
                  {entity?.yaml_content ?? (selected ? JSON.stringify(selected.value, null, 2) : '未找到条目')}
                </pre>
              </details>
            </div>
          )}
        </>
      ) : markdown ? (
        <>
          <TopicPreview text={file.yaml_content} />
          {typeof doc.ref === 'string' && (
            <button type="button" className={link} onClick={() => open(String(doc.ref))}>
              查看专题引用
            </button>
          )}
        </>
      ) : (
        <>
          {(['ontology_ref', 'semantic_model_ref'] as const).some(
            (key) => typeof object(doc[key]).name === 'string',
          ) && (
            <div className="flex flex-wrap items-center gap-3 rounded-lg bg-[var(--tint2)] px-3.5 py-2 text-[13px]">
              {(['ontology_ref', 'semantic_model_ref'] as const).map((key) => {
                const name = object(doc[key]).name;
                return (
                  typeof name === 'string' && (
                    <button
                      type="button"
                      className={link}
                      key={key}
                      data-location={key}
                      onClick={() =>
                        modelReference(key === 'ontology_ref' ? 'ontology' : 'semantic_models', name)
                      }
                    >
                      {key === 'ontology_ref' ? '本体' : '语义模型'} · {name} → 查找引用文件
                    </button>
                  )
                );
              })}
            </div>
          )}

          <div>
            {groups.map((group, groupIndex) => (
              <details key={group.label} className="fileGroup" open={groupIndex === 0}>
                <summary>
                  <ChevronRight size={16} />
                  <strong>{group.label}</strong>
                  <StatusBadge tone="neutral">{group.rows.length}</StatusBadge>
                </summary>
                <div className="mb-3 min-[721px]:ml-4">
                  {group.rows.map(({ key, title: rowTitle, owner, value, ref }) => {
                    const count = records(value.relationships).length;
                    const hint = [
                      value.description,
                      value.business_formula,
                      value.pending_reason,
                      object(value.expression).sql,
                      value.source,
                      value.role_alias,
                      value.filter_predicate,
                      Array.isArray(value.fields) && typeof value.fields[0] === 'string'
                        ? value.fields.join(', ')
                        : '',
                    ]
                      .filter(Boolean)
                      .join(' · ');
                    return (
                      <button
                        type="button"
                        key={key}
                        data-location={key}
                        onClick={() => open(key)}
                        className="docEntry rounded-lg transition-colors"
                      >
                        <span className="min-w-0 flex-1 space-y-0.5">
                          <div className="flex flex-wrap items-baseline gap-1.5">
                            <strong className="text-[14px] text-[var(--ink)]">{rowTitle}</strong>
                            {owner && (
                              <span className="text-[12px] text-[var(--muted)]">· {owner}</span>
                            )}
                          </div>
                          {ref && (
                            <code className="block text-[12px] text-[var(--muted)]">{ref}</code>
                          )}
                          {hint && (
                            <span className="block text-[13px] leading-relaxed text-[var(--sub)]">
                              {hint}
                            </span>
                          )}
                        </span>
                        {count > 0 && (
                          <span className="shrink-0 text-[12px] text-[var(--muted)]">
                            {count} 条关系
                          </span>
                        )}
                        <ChevronRight size={15} className="shrink-0 text-[var(--muted)]" />
                      </button>
                    );
                  })}
                </div>
              </details>
            ))}
          </div>
        </>
      )}
    </article>
  );
}

