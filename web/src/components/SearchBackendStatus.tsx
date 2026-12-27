import type { InfraServiceItem, InfraServicesListData } from '../lib/operationsApi';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';

export type SearchBackends = NonNullable<InfraServicesListData['search_backends']>;

const names: Record<string, string> = {
  embedding: 'Embedding',
  postgresql: 'PostgreSQL',
};

function ReleaseModel({ data }: { data: SearchBackends[number] }) {
  return (
    <div className="space-y-2 text-[var(--sub)]">
      <p>生效版本　{data.model} {data.model_version} · {data.dim ?? '未知'} 维
      {data.preprocessing_version && ` · 预处理 ${data.preprocessing_version}`}
      {data.dictionary_version && ` · 词典 ${data.dictionary_version}`}
      </p>
      {data.requires_rebuild && (
        <Notice tone="warning">采用新配置需重建候选，当前发布仍按原配置核验</Notice>
      )}
    </div>
  );
}

export function SearchBackendStatus({ projects }: { projects: SearchBackends }) {
  if (!projects.length) return null;
  return (
    <Panel className="space-y-3 text-[13px] [overflow-wrap:anywhere]">
      <h3 className="text-[15px] font-semibold">项目检索依赖</h3>
      {projects.map((project) => (
        <div
          key={project.project_id}
          data-testid={`search-backend-${project.project_id}`}
          className="space-y-2 border-t border-[var(--line)] pt-3"
        >
          <Toolbar>
            <strong>{project.project_id}</strong>
            <StatusBadge tone={project.error ? 'danger' : project.backend !== 'postgresql' ? 'amber' : 'green'}>
              存储后端 · {project.backend === 'postgresql' ? 'PostgreSQL' : '未核验'}
            </StatusBadge>
            <span className="font-mono">{project.release_id ? `当前生效发布 · ${project.release_id}` : '尚未发布 · 计划配置'}</span>
          </Toolbar>
          {project.error ? (
            <Notice tone="danger">无法核验检索依赖，请检查发布状态。</Notice>
          ) : (
            <p>必需服务　{project.required_services.map((id) => names[id] ?? '未知服务').join(' · ')}</p>
          )}
          {project.release_id && !project.error && (
            <ReleaseModel data={project} />
          )}
        </div>
      ))}
    </Panel>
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
