import { useState } from 'react';
import type { ZoneCEntityDetail, ZoneCFileDetail } from '../lib/semanticsApi';
import { TopicPreview } from './KnowledgeTopics';
import { mappingStatuses } from './MappingLedgerPanel';
import { downloadText } from './OssieContractPanel';
import { ScenarioReverse } from './ScenarioPanel';
import { object, records, sections } from './semanticBrowser';

export const action =
  'rounded-lg border border-[var(--line)] px-3 py-2 text-sm hover:bg-[var(--hover)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold disabled:opacity-50';
const link = 'text-left font-medium text-[var(--accent)] hover:underline';
const code = 'max-h-[56vh] overflow-auto rounded-lg bg-[var(--rail)] p-3 text-xs leading-6';
export const filename = (path: string) => path.split('/').at(-1);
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
    <section data-testid="asset-dependencies" className="space-y-3 text-sm">
      <p>{e.description}</p>
      {e.tree_commit_sha && (
        <p>
          目录提交 · {e.tree_commit_sha} {warehouse && e.batch_id && ` · B 区 ${e.batch_id}`}
        </p>
      )}
      {e.definition_sha256 && <p>定义摘要 · {e.definition_sha256}</p>}
      {e.tree_commit_sha && ['concept', 'knowledge', 'metric', 'pending_metric'].includes(e.entity_kind) && (
        <ScenarioReverse
          projectId={projectId}
          warehouse={warehouse}
          commit={e.tree_commit_sha}
          target={e.entity_ref}
          onUnauthorized={onUnauthorized}
        />
      )}
      {warehouse && e.entity_kind !== 'knowledge' && !e.sql_eligible && (
        <p>{mappingStatuses[e.binding_status]} · 不可用于自动生成 SQL</p>
      )}
      {e.physical_issues?.map((issue) => (
        <p key={issue}>{issue}</p>
      ))}
      {warehouse &&
        e.bindings?.map((b) => (
          <button key={b.binding_ref} className={link + ' block'} onClick={() => follow(b.binding_ref)}>
            角色 {b.role_alias} · {b.dataset}.{b.field} → {b.table_ref}.{b.column} {b.filter_predicate}
          </button>
        ))}
      {e.entity_kind === 'pending_metric' && (
        <p>
          待绑定，不能取数 · {String(payload.pending_reason)} · 业务公式 {String(payload.business_formula)}
        </p>
      )}
      {e.entity_kind === 'metric' && (
        <pre data-testid="detail-metric-sql" className={code}>
          {String(object(payload.expression).sql ?? '')}
        </pre>
      )}
      {!!e.dependency_links?.length && (
        <div>
          依赖指标{' '}
          {e.dependency_links.map((d) => (
            <button key={d.entity_ref} className={link} onClick={() => open(d.entity_ref)}>
              {d.display_name} · {d.entity_ref}
            </button>
          ))}
        </div>
      )}
      {!!e.sources?.length && (
        <div>
          来源{' '}
          {e.sources.map((ref) => (
            <button key={ref} className={link + ' mr-2'} onClick={() => follow(ref)}>
              {ref} →
            </button>
          ))}
        </div>
      )}
      {!!e.reverse_references?.length && (
        <div>
          反向依赖{' '}
          {e.reverse_references.map((d) => (
            <button key={d.entity_ref} className={link + ' mr-2'} onClick={() => follow(d.entity_ref)}>
              {d.display_name} →
            </button>
          ))}
        </div>
      )}
      {warehouse && e.tree_commit_sha && (
        <button className={link} onClick={() => ledger(e.entity_ref)}>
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
  const markdown = file.file_path.endsWith('.md');
  const valid = file.validation?.valid && !!doc;
  const groups = valid ? sections(doc) : [];
  const selected = groups.flatMap((group) => group.rows).find((row) => row.key === entry);
  const mismatch = entity && (entity.file_path !== file.file_path || entity.commit_sha !== file.commit_sha);
  return (
    <article className="min-w-0 space-y-4 text-sm leading-relaxed [overflow-wrap:anywhere]">
      <header className="space-y-1">
        <h3 className="text-[21px] font-semibold">{title(file)}</h3>
        <code>{file.file_path}</code>
        <p className="text-xs text-[var(--muted)]">
          当前文件提交 commit_sha · {file.commit_sha} · template_version {file.template_version}
        </p>
        <p className="text-xs text-[var(--muted)]">SHA-256 · {file.content_sha256}</p>
        {valid && <p>{String(doc.description ?? '')}</p>}
      </header>
      <div className="flex flex-wrap gap-2">
        {valid && (
          <button className={action} aria-pressed={!source} onClick={() => setSource(false)}>
            {entry ? '条目摘录' : markdown ? '阅读专题' : '结构视图'}
          </button>
        )}
        <button className={action} aria-pressed={source || !valid} onClick={() => setSource(true)}>
          完整文件源码
        </button>
        {valid && !mismatch && entity?.entity_kind === 'scenario' && entry.startsWith('scenario:') && (
          <button className={action} disabled={archived} onClick={editScenario}>
            编辑场景
          </button>
        )}
        <button className={action} onClick={() => downloadText(file.file_path, file.yaml_content)}>
          下载当前文件源码
        </button>
        <button
          className={action}
          data-testid="btn-edit-selected-entity"
          disabled={archived || !!mismatch}
          onClick={edit}
        >
          编辑完整文件草稿
        </button>
      </div>
      {!valid && (
        <div role="alert">
          校验失败，已保留完整原文。
          {file.validation?.issues?.map((issue, i) => (
            <p key={i}>
              <code>{issue.path}</code> · {issue.message}
            </p>
          ))}
        </div>
      )}
      {source || !valid ? (
        <pre className={code} tabIndex={0}>
          {file.yaml_content}
        </pre>
      ) : entry ? (
        <>
          {mismatch ? (
            <p role="alert">条目与文件版本不同，请返回并重新选择。</p>
          ) : (
            <>
              <h4 className="font-semibold">
                {selected?.title ?? entity?.display_name} · {entry}
              </h4>
              {selected?.owner && <p>所属作用域 · {selected.owner}</p>}
              {entity && <EntityLinks {...props} entity={entity} />}
              {records(selected?.value.relationships).map((rel) => (
                <details key={String(rel.name)}>
                  <summary className="cursor-pointer">
                    关系 · {String(rel.name)} → {String(records(rel.roles)[0]?.concept)}
                  </summary>
                  <pre className={code}>{JSON.stringify(rel, null, 2)}</pre>
                </details>
              ))}
              <pre className={code}>
                {entity?.yaml_content ?? (selected ? JSON.stringify(selected.value, null, 2) : '未找到条目')}
              </pre>
            </>
          )}
        </>
      ) : markdown ? (
        <>
          <TopicPreview text={file.yaml_content} />
          {typeof doc.ref === 'string' && (
            <button className={link} onClick={() => open(String(doc.ref))}>
              查看专题引用
            </button>
          )}
        </>
      ) : (
        <>
          {['ontology_ref', 'semantic_model_ref'].map((key) => {
            const name = object(doc[key]).name;
            return (
              typeof name === 'string' && (
                <button
                  className={link + ' mr-4'}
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
          {groups.map((group) => (
            <section key={group.label} className="divide-y divide-[var(--line)]">
              <h4 className="pb-2 font-semibold">
                {group.label} · {group.rows.length}
              </h4>
              {group.rows.map(({ key, title, owner, value, ref }) => (
                <button
                  key={key}
                  data-location={key}
                  onClick={() => open(key)}
                  className="block w-full space-y-1 py-3 text-left hover:bg-[var(--hover)]"
                >
                  <span className={link}>{title}</span> {owner && <span>· {owner}</span>}
                  <code className="block text-xs text-[var(--muted)]">{ref}</code>
                  <span className="block">
                    {[
                      value.description,
                      value.business_formula,
                      value.pending_reason,
                      object(value.expression).sql,
                      value.source,
                      value.role_alias,
                      value.filter_predicate,
                      records(value.relationships).length
                        ? `${records(value.relationships).length} 条关系`
                        : '',
                      Array.isArray(value.fields) && typeof value.fields[0] === 'string'
                        ? value.fields.join(', ')
                        : '',
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </span>
                </button>
              ))}
            </section>
          ))}
        </>
      )}
    </article>
  );
}
