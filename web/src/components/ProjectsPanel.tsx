import { Archive, Database, Plus, RefreshCw, RotateCcw, ShieldCheck } from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import {
  createProject,
  retryProjectProvisioning,
  updateProject,
  type ProjectItem,
  type ProjectType,
  type SqlDialect,
} from '../lib/projectsApi';
import { buildWorkbenchPath } from '../lib/routes';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView } from './RequestStateView';

interface ProjectsPanelProps {
  projects: ProjectItem[];
  isLoading: boolean;
  errorState: {
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null;
  canManageProjects: boolean;
  onRefresh: () => Promise<void> | void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const BACKEND_LABEL = {
  legacy: 'Neo4j + Milvus',
  postgresql: 'PostgreSQL',
};

const PROVISION_ERRORS: Partial<Record<string, string>> = {
  PROJECT_PG_UNAVAILABLE: '当前环境无法开通 PostgreSQL，请联系管理员检查部署配置。',
  PROJECT_PG_CHECK_FAILED: 'PostgreSQL 开通检查失败，请检查存储配置后按原 ID 续建。',
  PROJECT_PROVISION_FAILED: '初始化失败，请检查存储配置后按原 ID 续建。',
};

const STEP_LABEL = {
  done: '已开通',
  pending: '待开通',
  failed: '开通失败',
};

const STATUS_LABEL: Record<ProjectItem['status'], string> = {
  provisioning: '初始化中',
  active: '已就绪',
  init_failed: '初始化失败',
  archived: '已归档（只读）',
};

const TYPE_LABEL: Record<ProjectItem['type'], string> = {
  warehouse: '数仓项目',
  knowledge_only: '纯知识项目',
};

export function ProjectsPanel({
  projects,
  isLoading,
  errorState,
  canManageProjects,
  onRefresh,
  onUnauthorized,
}: ProjectsPanelProps) {
  const [modalOpen, setModalOpen] = useState(false);
  const [projectIdInput, setProjectIdInput] = useState('');
  const [nameInput, setNameInput] = useState('');
  const [descriptionInput, setDescriptionInput] = useState('');
  const [typeInput, setTypeInput] = useState<ProjectType>('warehouse');
  const [backend, setBackend] = useState<ProjectItem['storage_backend']>('legacy');
  const [dialectInput, setDialectInput] = useState<SqlDialect>('Doris');
  const [gitRepoInput, setGitRepoInput] = useState('');
  const [dtbSecretInput, setDtbSecretInput] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
  } | null>(null);
  const [actionBusyId, setActionBusyId] = useState<string | null>(null);
  const [actionBanner, setActionBanner] = useState<{
    kind: 'ok' | 'error';
    text: string;
  } | null>(null);

  const resetCreateForm = () => {
    setProjectIdInput('');
    setNameInput('');
    setDescriptionInput('');
    setTypeInput('warehouse');
    setBackend('legacy');
    setDialectInput('Doris');
    setGitRepoInput('');
    setDtbSecretInput('');
    setFormError(null);
  };

  const handleCreateSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitting(true);
    setFormError(null);

    const payload =
      typeInput === 'knowledge_only'
        ? {
            id: projectIdInput,
            name: nameInput,
            description: descriptionInput,
            type: 'knowledge_only' as const,
            git_repo_url: gitRepoInput,
            dtb_pull_configured: false,
          }
        : {
            id: projectIdInput,
            name: nameInput,
            description: descriptionInput,
            type: 'warehouse' as const,
            default_dialect: dialectInput,
            git_repo_url: gitRepoInput,
            dtb_pull_configured: false,
            ...(dtbSecretInput.trim() ? { dtb_pull_secret: dtbSecretInput } : {}),
          };

    const res = await createProject({ ...payload, storage_backend: backend });
    setSubmitting(false);

    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }

    // Always refresh list so partially failed (`init_failed`) projects appear for resume.
    await onRefresh();

    if (res.ok && res.data) {
      setActionBanner({
        kind: 'ok',
        text: `项目 ${res.data.project_id} 创建完成，${BACKEND_LABEL[res.data.storage_backend ?? 'legacy']} · ${STATUS_LABEL[res.data.status]}`,
      });
      setModalOpen(false);
      resetCreateForm();
      return;
    }

    setFormError({
      code: res.code,
      message: PROVISION_ERRORS[res.code] ?? res.message,
      requestId: res.requestId,
    });
  };

  const handleRetryProvisioning = async (projectId: string) => {
    setActionBusyId(projectId);
    setActionBanner(null);
    const res = await retryProjectProvisioning(projectId);
    setActionBusyId(null);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    await onRefresh();
    if (res.ok && res.data) {
      setActionBanner({
        kind: 'ok',
        text: `项目 ${res.data.project_id} 续建完成，${BACKEND_LABEL[res.data.storage_backend ?? 'legacy']} · ${STATUS_LABEL[res.data.status]}`,
      });
    } else {
      setActionBanner({
        kind: 'error',
        text: `${res.code}: ${PROVISION_ERRORS[res.code] ?? res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
    }
  };

  const handleTransitionStatus = async (projectId: string, nextStatus: 'archived' | 'active') => {
    setActionBusyId(projectId);
    setActionBanner(null);
    const res = await updateProject(projectId, { status: nextStatus });
    setActionBusyId(null);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    await onRefresh();
    if (res.ok && res.data) {
      setActionBanner({
        kind: 'ok',
        text:
          nextStatus === 'archived'
            ? `项目 ${res.data.project_id} 已归档，新写入已暂停`
            : `项目 ${res.data.project_id} 已重查权限与隔离所有权并恢复就绪`,
      });
    } else {
      setActionBanner({
        kind: 'error',
        text: `${res.code}: ${PROVISION_ERRORS[res.code] ?? res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
    }
  };

  return (
    <section data-testid="projects-panel" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4">
        <div>
          <h2 className="text-[16px] font-semibold">隔离项目空间管理</h2>
          <p className="mt-1 text-[13px] text-[var(--muted)]">
            按项目查看检索后端与初始化进度。纯知识项目禁用 DTB 与数仓能力。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => void onRefresh()}
            disabled={isLoading}
            className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px] font-medium hover:bg-[var(--hover)]"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${isLoading ? 'animate-spin' : ''}`} />
            <span>刷新列表</span>
          </button>

          {canManageProjects && (
            <button
              type="button"
              data-testid="btn-open-create-project"
              onClick={() => {
                setFormError(null);
                setModalOpen(true);
              }}
              className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 py-2 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
            >
              <Plus className="h-4 w-4" />
              <span>新建隔离项目</span>
            </button>
          )}
        </div>
      </div>

      {actionBanner && (
        <div
          data-testid="projects-action-banner"
          role={actionBanner.kind === 'error' ? 'alert' : 'status'}
          className={`rounded-xl border px-3.5 py-2.5 text-[13px] ${
            actionBanner.kind === 'error'
              ? 'border-red-500/30 bg-red-500/10 text-red-900 dark:text-red-200'
              : 'border-[var(--accent)]/40 bg-[var(--tint)] text-[var(--ink)]'
          }`}
        >
          {actionBanner.text}
        </div>
      )}

      {isLoading && projects.length === 0 ? (
        <RequestStateView state={{ kind: 'loading', label: '正在加载项目空间…' }} />
      ) : errorState ? (
        <RequestStateView
          state={
            errorState.isForbidden
              ? {
                  kind: 'forbidden',
                  code: errorState.code,
                  message: errorState.message,
                  requestId: errorState.requestId,
                }
              : {
                  kind: 'error',
                  code: errorState.code,
                  message: errorState.message,
                  requestId: errorState.requestId,
                  onRetry: () => void onRefresh(),
                }
          }
        />
      ) : projects.length === 0 ? (
        <RequestStateView
          state={{
            kind: 'empty',
            title: '尚未创建隔离项目',
            description: '点击右上角「新建隔离项目」创建数仓项目或纯知识项目。',
          }}
        />
      ) : (
        <div className="space-y-3" data-testid="projects-list">
          {projects.map((proj) => {
            const pgStep = proj.provision_state.postgresql;
            const busy = actionBusyId === proj.project_id;
            return (
              <article
                key={proj.project_id}
                data-testid={`project-card-${proj.project_id}`}
                className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4"
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <h3 className="text-[15px] font-semibold">{proj.name}</h3>
                      <span className="rounded-md border border-[var(--line)] bg-[var(--paper)] px-2 py-0.5 font-mono text-[12px]">
                        {proj.project_id}
                      </span>
                      <span
                        className={`rounded-full px-2.5 py-0.5 text-[12px] font-medium ${
                          proj.type === 'warehouse'
                            ? 'bg-[var(--tint)] text-[var(--accent)]'
                            : 'bg-[var(--tint2)] text-[var(--ink)]'
                        }`}
                      >
                        {TYPE_LABEL[proj.type]}
                      </span>
                      <span
                        data-testid={`project-status-${proj.project_id}`}
                        className={`rounded-full px-2.5 py-0.5 text-[12px] font-medium ${
                          proj.status === 'active'
                            ? 'bg-emerald-500/15 text-emerald-800 dark:text-emerald-200'
                            : proj.status === 'init_failed'
                              ? 'bg-red-500/15 text-red-800 dark:text-red-200'
                              : 'bg-amber-500/15 text-amber-800 dark:text-amber-200'
                        }`}
                      >
                        {STATUS_LABEL[proj.status]}
                      </span>
                    </div>
                    {proj.description && (
                      <p className="mt-1 text-[13px] text-[var(--muted)]">{proj.description}</p>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    {proj.status === 'active' && (
                      <Link
                        to={buildWorkbenchPath({
                          projectId: proj.project_id,
                          view: 'knowledge',
                          subView: 'semantics',
                        })}
                        className="rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)]"
                      >
                        进入工作台
                      </Link>
                    )}

                    {canManageProjects && (proj.status === 'init_failed' ||
                      (proj.storage_backend === 'postgresql' && proj.status === 'provisioning')) && (
                      <button
                        type="button"
                        data-testid={`btn-retry-provision-${proj.project_id}`}
                        disabled={busy}
                        onClick={() => void handleRetryProvisioning(proj.project_id)}
                        className="inline-flex items-center gap-1 rounded-[9px] bg-[var(--primary)] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
                      >
                        <RotateCcw className="h-3.5 w-3.5" />
                        <span>按原 ID 续建</span>
                      </button>
                    )}

                    {canManageProjects && proj.status === 'active' && (
                      <button
                        type="button"
                        data-testid={`btn-archive-project-${proj.project_id}`}
                        disabled={busy}
                        onClick={() => void handleTransitionStatus(proj.project_id, 'archived')}
                        className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)] disabled:opacity-60"
                      >
                        <Archive className="h-3.5 w-3.5" />
                        <span>归档</span>
                      </button>
                    )}

                    {canManageProjects && proj.status === 'archived' && (
                      <button
                        type="button"
                        data-testid={`btn-restore-project-${proj.project_id}`}
                        disabled={busy}
                        onClick={() => void handleTransitionStatus(proj.project_id, 'active')}
                        className="inline-flex items-center gap-1 rounded-[9px] bg-[var(--primary)] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
                      >
                        <ShieldCheck className="h-3.5 w-3.5" />
                        <span>恢复项目</span>
                      </button>
                    )}
                  </div>
                </div>

                <dl className="mt-3 grid gap-2 border-t border-[var(--line)] pt-3 text-[12px] sm:grid-cols-2 lg:grid-cols-4">
                  {proj.storage_backend === 'postgresql' ? (
                    <div className="sm:col-span-2">
                      <dt className="text-[var(--muted)]">检索后端</dt>
                      <dd className="mt-0.5 font-medium">
                        PostgreSQL · {pgStep ? STEP_LABEL[pgStep] : '开通状态未知'}
                      </dd>
                    </div>
                  ) : (
                    <>
                      <div>
                        <dt className="text-[var(--muted)]">物理图库 (Neo4j)</dt>
                        <dd className="mt-0.5 font-mono font-medium">
                          {proj.neo4j_db || '未提供'} ({STEP_LABEL[proj.provision_state.graph_db]})
                        </dd>
                      </div>
                      <div>
                        <dt className="text-[var(--muted)]">向量集合 (Milvus)</dt>
                        <dd className="mt-0.5 font-mono font-medium">
                          {proj.milvus_collection || '未提供'} ({STEP_LABEL[proj.provision_state.vector_collection]})
                        </dd>
                      </div>
                    </>
                  )}
                  <div>
                    <dt className="text-[var(--muted)]">数仓与 DTB 配置</dt>
                    <dd className="mt-0.5 font-medium">
                      {proj.type === 'warehouse' ? (
                        <span className="inline-flex items-center gap-1">
                          <Database className="h-3 w-3 text-[var(--accent)]" />
                          <span>
                            {proj.default_dialect ?? 'Doris'} · DTB{' '}
                            {proj.dtb_pull_configured ? '已配置' : '未配置'}
                          </span>
                        </span>
                      ) : (
                        <span className="text-[var(--muted)]">无 DTB / 无数仓绑定</span>
                      )}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[var(--muted)]">初始化进度</dt>
                    <dd className="mt-0.5 text-[var(--muted)]">
                      {proj.status === 'init_failed'
                        ? '请联系管理员检查存储配置后按原 ID 续建'
                        : STATUS_LABEL[proj.status]}
                    </dd>
                  </div>
                </dl>
              </article>
            );
          })}
        </div>
      )}

      <AccessibleModal
        open={modalOpen}
        title="新建隔离项目"
        description="选择检索后端并初始化项目隔离。项目标识不支持自动替换非法字符。"
        onClose={() => setModalOpen(false)}
      >
        <form onSubmit={(e) => void handleCreateSubmit(e)} className="space-y-3.5">
          {formError && (
            <div
              data-testid="create-project-error"
              role="alert"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3.5 py-2.5 text-[12px] text-red-900 dark:text-red-200"
            >
              <div className="font-semibold">
                {formError.code}: {formError.message}
              </div>
              {formError.requestId && (
                <div className="mt-0.5 font-mono">request_id: {formError.requestId}</div>
              )}
            </div>
          )}

          <div>
            <label htmlFor="create-project-id" className="block text-[13px] font-medium">
              项目标识 (project_id)
            </label>
            <input
              id="create-project-id"
              type="text"
              required
              value={projectIdInput}
              onChange={(e) => setProjectIdInput(e.target.value)}
              placeholder="例如 air_dw（仅小写字母、数字和下划线）"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[13px]"
            />
          </div>

          <div>
            <label htmlFor="create-project-name" className="block text-[13px] font-medium">
              项目名称
            </label>
            <input
              id="create-project-name"
              type="text"
              required
              value={nameInput}
              onChange={(e) => setNameInput(e.target.value)}
              placeholder="例如 航线数仓空间"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
            />
          </div>

          <div>
            <span className="block text-[13px] font-medium">项目类型</span>
            <div className="mt-1.5 grid grid-cols-2 gap-2">
              <button
                type="button"
                data-testid="btn-type-warehouse"
                onClick={() => setTypeInput('warehouse')}
                className={`rounded-[9px] border px-3 py-2 text-left text-[13px] ${
                  typeInput === 'warehouse'
                    ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                    : 'border-[var(--line)] bg-[var(--paper)]'
                }`}
              >
                数仓项目 (warehouse)
              </button>
              <button
                type="button"
                data-testid="btn-type-knowledge"
                onClick={() => setTypeInput('knowledge_only')}
                className={`rounded-[9px] border px-3 py-2 text-left text-[13px] ${
                  typeInput === 'knowledge_only'
                    ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                    : 'border-[var(--line)] bg-[var(--paper)]'
                }`}
              >
                纯知识项目 (knowledge_only)
              </button>
            </div>
          </div>

          <div>
            <label htmlFor="create-project-backend" className="block text-[13px] font-medium">
              检索后端
            </label>
            <select
              id="create-project-backend"
              value={backend}
              onChange={(e) => setBackend(e.target.value as ProjectItem['storage_backend'])}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
            >
              <option value="legacy">{BACKEND_LABEL.legacy}</option>
              <option value="postgresql">{BACKEND_LABEL.postgresql}</option>
            </select>
            {backend === 'postgresql' && (
              <p role="status" className="mt-1 text-[13px] text-amber-800 dark:text-amber-200">
                仅供隔离验证。PostgreSQL 构建和检索尚未开放。
              </p>
            )}
          </div>

          {typeInput === 'warehouse' && (
            <div className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--rail)] p-3">
              <div>
                <label htmlFor="create-project-dialect" className="block text-[13px] font-medium">
                  默认 SQL 方言
                </label>
                <select
                  id="create-project-dialect"
                  value={dialectInput}
                  onChange={(e) => setDialectInput(e.target.value as SqlDialect)}
                  className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
                >
                  <option value="Doris">Doris</option>
                  <option value="Presto">Presto</option>
                </select>
              </div>

              <div>
                <label htmlFor="create-project-dtb-secret" className="block text-[13px] font-medium">
                  DTB 拉取凭据（可选，仅加密登记不回显）
                </label>
                <input
                  id="create-project-dtb-secret"
                  type="password"
                  value={dtbSecretInput}
                  onChange={(e) => setDtbSecretInput(e.target.value)}
                  placeholder="留空或填写项目拉取凭据"
                  className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
                />
              </div>
            </div>
          )}

          <div>
            <label htmlFor="create-project-git" className="block text-[13px] font-medium">
              Git 仓库地址（可选）
            </label>
            <input
              id="create-project-git"
              type="text"
              value={gitRepoInput}
              onChange={(e) => setGitRepoInput(e.target.value)}
              placeholder="https://git.example.invalid/org/semantica-project.git"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[13px]"
            />
          </div>

          <div>
            <label htmlFor="create-project-desc" className="block text-[13px] font-medium">
              描述（可选）
            </label>
            <input
              id="create-project-desc"
              type="text"
              value={descriptionInput}
              onChange={(e) => setDescriptionInput(e.target.value)}
              placeholder="项目业务边界说明"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
            />
          </div>

          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={() => setModalOpen(false)}
              className="rounded-[9px] border border-[var(--line)] px-3.5 py-2 text-[13px] hover:bg-[var(--hover)]"
            >
              取消
            </button>
            <button
              type="submit"
              data-testid="btn-submit-create-project"
              disabled={submitting}
              className="rounded-[9px] bg-[var(--primary)] px-4 py-2 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
            >
              {submitting ? '初始化中…' : '创建并初始化隔离存储'}
            </button>
          </div>
        </form>
      </AccessibleModal>
    </section>
  );
}
