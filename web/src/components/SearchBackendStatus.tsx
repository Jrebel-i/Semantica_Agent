import type { InfraServiceItem, InfraServicesListData } from '../lib/operationsApi';

export type SearchBackends = NonNullable<InfraServicesListData['search_backends']>;

const names: Record<string, string> = {
  embedding: 'Embedding',
  postgresql: 'PostgreSQL',
  milvus: 'Milvus',
  neo4j: 'Neo4j',
};

function ReleaseModel({ label, data }: {
  label: string;
  data: NonNullable<SearchBackends[number]['shadow']>;
}) {
  return (
    <p className="text-[var(--muted)]">
      {label}　{data.model} {data.model_version} · {data.dim ?? '未知'} 维
      {data.preprocessing_version && ` · 预处理 ${data.preprocessing_version}`}
      {data.dictionary_version && ` · 词典 ${data.dictionary_version}`}
      {data.requires_rebuild && (
        <span className="ml-2 rounded-full bg-amber-500/15 px-2 py-0.5">采用新配置需重建候选，当前发布仍按原配置核验</span>
      )}
    </p>
  );
}

export function SearchBackendStatus({ projects }: { projects: SearchBackends }) {
  if (!projects.length) return null;
  return (
    <section className="space-y-2 rounded-2xl border border-[var(--line)] p-4">
      <h3 className="text-[14px] font-semibold">项目检索依赖</h3>
      {projects.map((project) => (
        <div
          key={project.project_id}
          data-testid={`search-backend-${project.project_id}`}
          className="space-y-1 break-all border-t border-[var(--line)] pt-2 text-[12px]"
        >
          <p className="flex flex-wrap items-center gap-2">
            <strong>{project.project_id}</strong>
            <span className="font-mono">{project.release_id ?? '尚未发布 · 计划配置'}</span>
          </p>
          {project.error ? (
            <p className="text-red-700 dark:text-red-200">{project.error}</p>
          ) : (
            <p>必需服务　{project.required_services.map((id) => names[id] ?? id).join(' · ')}</p>
          )}
          {project.release_id && !project.error && (
            <ReleaseModel label="生效版本" data={project} />
          )}
          {project.shadow && (
            <ReleaseModel label="PostgreSQL 影子版本 · 未切流" data={project.shadow} />
          )}
        </div>
      ))}
    </section>
  );
}

export function PostgresDetails({ params }: Pick<InfraServiceItem, 'params'>) {
  if (!params?.server_version) return null;
  return (
    <p className="break-words text-[12px] text-[var(--muted)]">
      PostgreSQL {String(params.server_version)} · vector {String(params.vector)} · pg_trgm{' '}
      {String(params.pg_trgm)} · 角色与强制行级安全已核验
      {Array.isArray(params.dimensions) && params.dimensions.length > 0 &&
        ` · 已验证维度 ${params.dimensions.join('、')}`}
    </p>
  );
}
