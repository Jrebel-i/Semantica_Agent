import { AlertTriangle, CheckCircle2, Copy, KeyRound, Plus, ShieldOff, Terminal } from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { SessionData } from '../lib/authApi';
import {
  createPersonalServiceAccount,
  fetchPersonalServiceAccounts,
  revokePersonalServiceAccount,
  type CreateServiceAccountData,
  type ServiceAccountItem,
  type ServiceAccountListData,
} from '../lib/workspaceApi';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView } from './RequestStateView';

type StatusFilter = 'all' | 'active' | 'expired' | 'revoked';

interface PersonalMcpSaPanelProps {
  session: SessionData | null;
  projectId: string | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const EXPIRY_DAY_OPTIONS = [30, 90, 180, 365] as const;

function buildFallbackCliTemplate(projId: string): string {
  const cleaned = projId.trim() || '<PROJECT_ID>';
  return `claude mcp add --transport http semantica-${cleaned} <YOUR_SEMANTICA_ORIGIN>/mcp/${cleaned} --header "Authorization: Bearer <YOUR_MCP_SA_SECRET>"`;
}

async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    return false;
  }
  return false;
}

export function PersonalMcpSaPanel({
  session,
  projectId,
  onUnauthorized,
}: PersonalMcpSaPanelProps) {
  const [data, setData] = useState<ServiceAccountListData | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);
  const [banner, setBanner] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);

  const [searchInput, setSearchInput] = useState('');
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');
  const [page, setPage] = useState(1);
  const pageSize = 5;

  const [selectedTemplateProjectId, setSelectedTemplateProjectId] = useState<string>(
    projectId ?? '',
  );

  // Issue SA modal state
  const [issueOpen, setIssueOpen] = useState(false);
  const [issueProjectId, setIssueProjectId] = useState('');
  const [nameSuffix, setNameSuffix] = useState('');
  const [selectedScope, setSelectedScope] = useState('knowledge_read');
  const [expiresDays, setExpiresDays] = useState<number>(90);
  const [issueError, setIssueError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  // One-time plaintext secret modal state — cleared IMMEDIATELY upon close
  const [oneTimeSecretData, setOneTimeSecretData] = useState<CreateServiceAccountData | null>(null);

  // Revoke confirmation modal state
  const [revokeTarget, setRevokeTarget] = useState<ServiceAccountItem | null>(null);

  const guardRef = useRef(new RequestGenerationGuard());

  const loadServiceAccounts = useCallback(async () => {
    const { generation, signal } = guardRef.current.next();
    setLoading(true);
    setLoadError(null);
    const res = await fetchPersonalServiceAccounts(
      {
        search: searchInput.trim() || undefined,
        status: statusFilter,
        page,
        pageSize,
      },
      signal,
    );
    if (!guardRef.current.isCurrent(generation) || res.aborted) {
      return;
    }
    setLoading(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data) {
      setData(res.data);
      return;
    }
    if (!res.ok) {
      setLoadError({
        code: res.code,
        message: res.message,
        requestId: res.requestId,
        isForbidden: res.kind === 'forbidden',
      });
    }
  }, [onUnauthorized, page, searchInput, statusFilter]);

  useEffect(() => {
    void loadServiceAccounts();
  }, [loadServiceAccounts]);

  const items = useMemo(() => data?.items ?? [], [data]);
  const issuableProjects = useMemo(() => data?.issuable_projects ?? [], [data]);
  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  useEffect(() => {
    if (issuableProjects.length === 0) {
      return;
    }
    if (
      !selectedTemplateProjectId ||
      !issuableProjects.some((proj) => proj.project_id === selectedTemplateProjectId)
    ) {
      const preferred =
        (projectId && issuableProjects.find((proj) => proj.project_id === projectId)) ||
        issuableProjects[0];
      setSelectedTemplateProjectId(preferred.project_id);
    }
  }, [issuableProjects, projectId, selectedTemplateProjectId]);

  const activeTemplateProject = useMemo(
    () =>
      issuableProjects.find((proj) => proj.project_id === selectedTemplateProjectId) ??
      issuableProjects[0] ??
      null,
    [issuableProjects, selectedTemplateProjectId],
  );

  const selectedIssueProject = useMemo(
    () =>
      issuableProjects.find((proj) => proj.project_id === issueProjectId) ??
      issuableProjects[0] ??
      null,
    [issueProjectId, issuableProjects],
  );

  const selectedIssueScopes = useMemo(
    () => selectedIssueProject?.scopes ?? [],
    [selectedIssueProject],
  );

  const selectedScopeMeta = useMemo(
    () =>
      selectedIssueScopes.find((scope) => scope.code === selectedScope) ??
      selectedIssueScopes.find((scope) => !scope.disabled_reason) ??
      selectedIssueScopes[0] ??
      null,
    [selectedIssueScopes, selectedScope],
  );

  const openIssueModal = () => {
    const initialProj =
      (projectId && issuableProjects.find((p) => p.project_id === projectId)) ||
      issuableProjects[0] ||
      null;
    setIssueProjectId(initialProj?.project_id ?? '');
    const initialScopes = initialProj?.scopes ?? [];
    const firstEnabled = initialScopes.find((s) => !s.disabled_reason) ?? initialScopes[0];
    setSelectedScope(firstEnabled?.code ?? 'knowledge_read');
    setNameSuffix('');
    setExpiresDays(90);
    setIssueError(null);
    setIssueOpen(true);
  };

  const handleChangeIssueProject = (nextProjId: string) => {
    setIssueProjectId(nextProjId);
    const nextProj = issuableProjects.find((p) => p.project_id === nextProjId);
    const nextScopes = nextProj?.scopes ?? [];
    const currentStillValid = nextScopes.find(
      (s) => s.code === selectedScope && !s.disabled_reason,
    );
    if (!currentStillValid) {
      const fallback = nextScopes.find((s) => !s.disabled_reason) ?? nextScopes[0];
      if (fallback) {
        setSelectedScope(fallback.code);
      }
    }
  };

  const handleSubmitIssue = async (event: FormEvent) => {
    event.preventDefault();
    if (!selectedIssueProject) {
      setIssueError('当前没有可签发服务账号的授权项目。');
      return;
    }
    const trimmedSuffix = nameSuffix.trim();
    if (!trimmedSuffix) {
      setIssueError('请输入账号标识后缀（仅限英文字母、数字、短横线或下划线）。');
      return;
    }
    if (!selectedScopeMeta || selectedScopeMeta.disabled_reason) {
      setIssueError(selectedScopeMeta?.disabled_reason ?? '请选择有效的权限范围。');
      return;
    }
    setSubmitting(true);
    setIssueError(null);
    const res = await createPersonalServiceAccount({
      project_id: selectedIssueProject.project_id,
      name_suffix: trimmedSuffix,
      scope: selectedScopeMeta.code,
      expires_days: expiresDays,
    });
    setSubmitting(false);

    if (res.kind === 'unauthorized') {
      setIssueOpen(false);
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setIssueError(
        `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      );
      return;
    }

    setIssueOpen(false);
    setOneTimeSecretData(res.data);
    setPage(1);
    setBanner({
      kind: 'ok',
      text: `已签发服务账号 ${res.data.service_account.client_id}。请在一次性弹窗中保存密钥，关闭后无法找回。`,
    });
    await loadServiceAccounts();
  };

  const handleConfirmRevoke = async () => {
    if (!revokeTarget) {
      return;
    }
    setSubmitting(true);
    const res = await revokePersonalServiceAccount(revokeTarget.sa_id);
    setSubmitting(false);

    if (res.kind === 'unauthorized') {
      setRevokeTarget(null);
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok) {
      setBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
      setRevokeTarget(null);
      return;
    }

    const revokedClientId = revokeTarget.client_id;
    setRevokeTarget(null);
    setBanner({
      kind: 'ok',
      text: `已吊销服务账号 ${revokedClientId}，该凭据的所有后续 MCP 调用将立即被拒绝。`,
    });
    await loadServiceAccounts();
  };

  const handleCloseOneTimeModal = () => {
    // Security rule: remove plaintext client_secret from memory & DOM immediately on close.
    setOneTimeSecretData(null);
  };

  const previewClientId = `sa_${selectedIssueProject?.project_id ?? '<project>'}_${session?.user.username ?? '<user>'}_${nameSuffix.trim() || '<suffix>'}`;
  const cliCommandTemplate =
    activeTemplateProject?.cli_command_template ??
    buildFallbackCliTemplate(projectId ?? 'proj_id');
  const cliEndpointPath =
    activeTemplateProject?.mcp_endpoint_path ?? `/mcp/${(projectId ?? '<project_id>').trim()}`;

  return (
    <div data-testid="personal-mcp-sa-panel" className="space-y-6">
      {/* Header & Action */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-[17px] font-semibold">本地接入（项目 MCP 服务账号）</h2>
          <p className="mt-1 text-[13px] text-[var(--muted)]">
            默认仅列出本人签发的服务账号。权限严格受限于本人在目标项目上的有效角色，关闭一次性弹窗或刷新后不再保留明文密钥。
          </p>
        </div>

        <button
          type="button"
          data-testid="btn-open-issue-sa"
          disabled={issuableProjects.length === 0}
          onClick={openIssueModal}
          className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 py-2 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:cursor-not-allowed disabled:opacity-50"
        >
          <Plus className="h-4 w-4" />
          <span>新建服务账号</span>
        </button>
      </div>

      {banner && (
        <div
          data-testid="mcp-sa-action-banner"
          role={banner.kind === 'error' ? 'alert' : 'status'}
          className={`rounded-xl border px-3.5 py-2.5 text-[13px] ${
            banner.kind === 'error'
              ? 'border-red-500/30 bg-red-500/10 text-red-900 dark:text-red-200'
              : 'border-[var(--accent)]/40 bg-[var(--tint)] text-[var(--ink)]'
          }`}
        >
          {banner.text}
        </div>
      )}

      {/* Search & Status Filter */}
      <div className="flex flex-wrap items-center gap-2.5">
        <input
          type="search"
          aria-label="搜索服务账号"
          data-testid="input-sa-search"
          value={searchInput}
          onChange={(e) => {
            setSearchInput(e.target.value);
            setPage(1);
          }}
          placeholder="搜索 client_id、项目或范围…"
          className="min-w-[200px] flex-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px]"
        />
        <select
          aria-label="状态筛选"
          data-testid="select-sa-status"
          value={statusFilter}
          onChange={(e) => {
            setStatusFilter(e.target.value as StatusFilter);
            setPage(1);
          }}
          className="rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px]"
        >
          <option value="all">全部状态</option>
          <option value="active">仅有效</option>
          <option value="revoked">已吊销</option>
          <option value="expired">已过期</option>
        </select>
      </div>

      {/* Service Accounts List */}
      {loading && !data ? (
        <RequestStateView state={{ kind: 'loading', label: '正在加载本人服务账号…' }} />
      ) : loadError ? (
        <RequestStateView
          state={{
            kind: loadError.isForbidden ? 'forbidden' : 'error',
            code: loadError.code,
            message: loadError.message,
            requestId: loadError.requestId,
            onRetry: () => void loadServiceAccounts(),
          }}
        />
      ) : items.length === 0 ? (
        <div
          data-testid="sa-empty-state"
          className="rounded-2xl border border-dashed border-[var(--line)] bg-[var(--sheet)] p-6 text-center text-[13px] text-[var(--muted)]"
        >
          暂无匹配的项目 MCP 服务账号。点击右上角「新建服务账号」签发一条受权限边界保护的凭据。
        </div>
      ) : (
        <div className="space-y-3">
          <div className="divide-y divide-[var(--line)] rounded-2xl border border-[var(--line)] bg-[var(--sheet)]">
            {items.map((item) => {
              const reqPerms = item.required_permissions ?? [];
              const badgeLabel =
                item.status === 'active'
                  ? '有效'
                  : item.status === 'revoked'
                    ? '已吊销'
                    : '已过期';
              const badgeClass =
                item.status === 'active'
                  ? 'bg-[var(--tint)] text-[var(--accent)]'
                  : item.status === 'revoked'
                    ? 'bg-red-500/12 text-red-700 dark:text-red-300'
                    : 'bg-[var(--rail)] text-[var(--muted)]';
              return (
                <div
                  key={item.sa_id}
                  data-testid={`sa-row-${item.sa_id}`}
                  className="flex flex-wrap items-center justify-between gap-3 px-4 py-3.5 sm:px-5"
                >
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Terminal className="h-4 w-4 shrink-0 text-[var(--accent)]" />
                      <span
                        data-testid={`sa-client-id-${item.sa_id}`}
                        className="break-all font-mono text-[13px] font-semibold text-[var(--ink)]"
                      >
                        {item.client_id}
                      </span>
                      <span
                        data-testid={`sa-status-${item.sa_id}`}
                        className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${badgeClass}`}
                      >
                        {badgeLabel}
                      </span>
                    </div>

                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-[var(--muted)]">
                      <span>
                        项目：{item.project_name}（<span className="font-mono">{item.project_id}</span>）
                      </span>
                      <span>范围：{item.scope_label}</span>
                      <span>
                        密钥摘要：<span className="font-mono">{item.secret_prefix}</span>
                      </span>
                    </div>

                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-[var(--muted)]">
                      <span>到期：{item.expires_at_utc}</span>
                      <span>
                        权限：{reqPerms.length > 0 ? reqPerms.join(', ') : '-'}
                      </span>
                      {item.revoked_at_utc && (
                        <span className="text-red-700 dark:text-red-300">
                          吊销时间：{item.revoked_at_utc}
                        </span>
                      )}
                    </div>
                  </div>

                  <div className="flex shrink-0 items-center gap-2">
                    {item.status === 'active' && (
                      <button
                        type="button"
                        data-testid={`btn-revoke-sa-${item.sa_id}`}
                        onClick={() => setRevokeTarget(item)}
                        className="inline-flex items-center gap-1 rounded-[9px] border border-red-500/35 px-3 py-1.5 text-[12px] font-medium text-red-700 hover:bg-red-500/10 dark:text-red-300"
                      >
                        <ShieldOff className="h-3.5 w-3.5" />
                        <span>吊销</span>
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          {totalPages > 1 && (
            <div className="flex items-center justify-between text-[12px] text-[var(--muted)]">
              <span>
                共 {total} 条 · 第 {page} / {totalPages} 页
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  data-testid="btn-sa-prev-page"
                  disabled={page <= 1}
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                  className="rounded-lg border border-[var(--line)] px-2.5 py-1 hover:bg-[var(--hover)] disabled:opacity-50"
                >
                  上一页
                </button>
                <button
                  type="button"
                  data-testid="btn-sa-next-page"
                  disabled={page >= totalPages}
                  onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                  className="rounded-lg border border-[var(--line)] px-2.5 py-1 hover:bg-[var(--hover)] disabled:opacity-50"
                >
                  下一页
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {/* CLI Command Template Card — STRICTLY placeholders only */}
      <section
        data-testid="mcp-cli-template-card"
        className="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4 sm:p-5"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-[15px] font-semibold">本地 CLI 连接命令模板</h3>
            <p className="mt-0.5 text-[12px] text-[var(--muted)]">
              模板仅含占位符，不包含真实密钥；路径绑定目标项目：<span className="font-mono">{cliEndpointPath}</span>
            </p>
          </div>
          {issuableProjects.length > 0 && (
            <select
              aria-label="选择命令模板项目"
              data-testid="select-cli-template-project"
              value={activeTemplateProject?.project_id ?? ''}
              onChange={(e) => setSelectedTemplateProjectId(e.target.value)}
              className="rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
            >
              {issuableProjects.map((proj) => (
                <option key={proj.project_id} value={proj.project_id}>
                  {proj.name} ({proj.project_id})
                </option>
              ))}
            </select>
          )}
        </div>

        <pre className="overflow-x-auto rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[12px] text-[var(--ink)]">
          <code data-testid="mcp-cli-command-template" className="break-all whitespace-pre-wrap">
            {cliCommandTemplate}
          </code>
        </pre>

        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[12px] text-[var(--muted)]">
            请将 <span className="font-mono">&lt;YOUR_SEMANTICA_ORIGIN&gt;</span> 与{' '}
            <span className="font-mono">&lt;YOUR_MCP_SA_SECRET&gt;</span> 替换为当前访问域名和签发时复制的一次性密钥。
          </span>
          <button
            type="button"
            data-testid="btn-copy-cli-template"
            onClick={() => {
              void copyToClipboard(cliCommandTemplate).then(() => {
                setBanner({
                  kind: 'ok',
                  text: '已复制本地 CLI 连接命令模板（仅含占位符，未写入任何密钥）。',
                });
              });
            }}
            className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)]"
          >
            <Copy className="h-3.5 w-3.5" />
            <span>复制模板</span>
          </button>
        </div>
      </section>

      {/* Issue SA Modal with Pre-Issue Review */}
      <AccessibleModal
        open={issueOpen}
        title="签发项目 MCP 服务账号"
        description="签发前请核对绑定项目、权限范围与有效期；密钥不可跨项目、不可超出本人有效权限。"
        testId="issue-sa-modal"
        onClose={() => !submitting && setIssueOpen(false)}
      >
        <form onSubmit={(e) => void handleSubmitIssue(e)} className="space-y-3.5">
          <div>
            <label htmlFor="sa-issue-project" className="block text-[13px] font-medium">
              绑定项目
            </label>
            <select
              id="sa-issue-project"
              data-testid="select-sa-project"
              value={selectedIssueProject?.project_id ?? ''}
              onChange={(e) => handleChangeIssueProject(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
            >
              {issuableProjects.map((proj) => (
                <option key={proj.project_id} value={proj.project_id}>
                  {proj.name} ({proj.project_id} · {proj.project_type})
                </option>
              ))}
            </select>
          </div>

          <div>
            <label htmlFor="sa-issue-suffix" className="block text-[13px] font-medium">
              账号标识后缀
            </label>
            <input
              id="sa-issue-suffix"
              data-testid="input-sa-name-suffix"
              type="text"
              autoComplete="off"
              value={nameSuffix}
              onChange={(e) => setNameSuffix(e.target.value)}
              placeholder="例如 local_cli 或 cursor_dev"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[13px]"
            />
          </div>

          <div>
            <label htmlFor="sa-issue-scope" className="block text-[13px] font-medium">
              权限范围（自动受本人项目有效权限约束）
            </label>
            <select
              id="sa-issue-scope"
              data-testid="select-sa-scope"
              value={selectedScopeMeta?.code ?? ''}
              onChange={(e) => setSelectedScope(e.target.value)}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
            >
              {selectedIssueScopes.map((scope) => (
                <option
                  key={scope.code}
                  value={scope.code}
                  disabled={Boolean(scope.disabled_reason)}
                >
                  {scope.label}
                  {scope.disabled_reason ? `（不可选：${scope.disabled_reason}）` : ''}
                </option>
              ))}
            </select>
            {selectedScopeMeta && (
              <p className="mt-1 text-[12px] text-[var(--muted)]">
                {selectedScopeMeta.description}
              </p>
            )}
          </div>

          <div>
            <label htmlFor="sa-issue-ttl" className="block text-[13px] font-medium">
              有效期
            </label>
            <select
              id="sa-issue-ttl"
              data-testid="select-sa-expires-days"
              value={String(expiresDays)}
              onChange={(e) => setExpiresDays(Number(e.target.value))}
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
            >
              {EXPIRY_DAY_OPTIONS.map((days) => (
                <option key={days} value={String(days)}>
                  {days} 天
                </option>
              ))}
            </select>
          </div>

          {/* Pre-issue summary check */}
          <div
            data-testid="sa-issue-review-summary"
            className="space-y-1 rounded-xl border border-[var(--line)] bg-[var(--tint2)] p-3 text-[12px]"
          >
            <div className="font-semibold text-[var(--ink)]">签发前核对</div>
            <div>
              目标项目：{selectedIssueProject?.name ?? '-'}（
              <span className="font-mono">{selectedIssueProject?.project_id ?? '-'}</span>）
            </div>
            <div className="break-all">
              client_id：<span className="font-mono">{previewClientId}</span>
            </div>
            <div>
              权限范围：{selectedScopeMeta?.label ?? '-'}（需要权限：
              {(selectedScopeMeta?.required_permissions ?? []).join(', ') || '-'}）
            </div>
            <div>
              有效期：{expiresDays} 天 · 接入端点：
              <span className="font-mono">{selectedIssueProject?.mcp_endpoint_path ?? '-'}</span>
            </div>
          </div>

          {issueError && (
            <div
              role="alert"
              data-testid="issue-sa-error"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {issueError}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              data-testid="btn-cancel-issue-sa"
              disabled={submitting}
              onClick={() => setIssueOpen(false)}
              className="rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[13px] hover:bg-[var(--hover)]"
            >
              取消
            </button>
            <button
              type="submit"
              data-testid="btn-submit-issue-sa"
              disabled={submitting || !selectedScopeMeta || Boolean(selectedScopeMeta.disabled_reason)}
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
            >
              {submitting ? '签发中…' : '确认签发'}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* One-Time Secret Modal — NEVER persists or restores plaintext after close */}
      <AccessibleModal
        open={oneTimeSecretData !== null}
        title="保存一次性服务账号密钥"
        description="明文密钥仅在本弹窗关闭前展示一次。请立即复制并妥善保管。"
        testId="sa-one-time-secret-modal"
        onClose={handleCloseOneTimeModal}
      >
        {oneTimeSecretData && (
          <div className="space-y-3.5">
            <div className="flex items-start gap-2 rounded-xl border border-amber-500/35 bg-amber-500/10 p-3 text-[12px] text-[var(--ink)]">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
              <span>{oneTimeSecretData.one_time_notice}</span>
            </div>

            <div className="space-y-1 text-[12px] text-[var(--muted)]">
              <div>
                账号：<span className="font-mono text-[var(--ink)]">{oneTimeSecretData.service_account.client_id}</span>
              </div>
              <div>
                项目：{oneTimeSecretData.service_account.project_name}（
                <span className="font-mono">{oneTimeSecretData.service_account.project_id}</span>） ·
                范围：{oneTimeSecretData.service_account.scope_label}
              </div>
              <div>到期时间：{oneTimeSecretData.service_account.expires_at_utc}</div>
            </div>

            <div className="space-y-1.5 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="inline-flex items-center gap-1.5 text-[12px] font-medium">
                  <KeyRound className="h-3.5 w-3.5 text-[var(--accent)]" />
                  <span>client_secret（仅本次展示）</span>
                </span>
                <button
                  type="button"
                  data-testid="btn-copy-one-time-secret"
                  onClick={() => void copyToClipboard(oneTimeSecretData.client_secret)}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--line)] px-2.5 py-1 text-[12px] hover:bg-[var(--hover)]"
                >
                  <Copy className="h-3 w-3" />
                  <span>复制密钥</span>
                </button>
              </div>
              <pre className="overflow-x-auto font-mono text-[12px] text-[var(--ink)]">
                <code data-testid="sa-one-time-plaintext-secret" className="break-all whitespace-pre-wrap">
                  {oneTimeSecretData.client_secret}
                </code>
              </pre>
            </div>

            <div className="space-y-1 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3">
              <div className="text-[12px] font-medium">CLI 连接命令模板（仅含占位符）</div>
              <pre className="overflow-x-auto font-mono text-[11px] text-[var(--muted)]">
                <code data-testid="sa-one-time-cli-template" className="break-all whitespace-pre-wrap">
                  {oneTimeSecretData.cli_command_template}
                </code>
              </pre>
            </div>

            <div className="flex justify-end">
              <button
                type="button"
                data-testid="btn-close-one-time-secret"
                onClick={handleCloseOneTimeModal}
                className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
              >
                <CheckCircle2 className="h-4 w-4" />
                <span>我已保存，关闭并清除明文</span>
              </button>
            </div>
          </div>
        )}
      </AccessibleModal>

      {/* Dedicated Revoke Confirmation Modal */}
      <AccessibleModal
        open={revokeTarget !== null}
        title="确认吊销 MCP 服务账号？"
        description="吊销后立即拒绝一切新调用，历史记录仍保留在列表中标明「已吊销」。"
        testId="sa-revoke-confirm-modal"
        onClose={() => !submitting && setRevokeTarget(null)}
      >
        {revokeTarget && (
          <div className="space-y-4">
            <div className="space-y-1 rounded-xl border border-red-500/30 bg-red-500/10 p-3.5 text-[13px] text-[var(--ink)]">
              <div className="font-semibold">即将吊销的账号明细</div>
              <div className="break-all font-mono text-[12px]">{revokeTarget.client_id}</div>
              <div className="text-[12px]">
                项目：{revokeTarget.project_name}（{revokeTarget.project_id}） · 范围：
                {revokeTarget.scope_label}
              </div>
              <div className="text-[12px]">原到期时间：{revokeTarget.expires_at_utc}</div>
              <p className="pt-1 text-[12px] text-[var(--muted)]">
                影响说明：使用此密钥的所有本地 CLI 与 MCP 客户端将在下次调用时立即收到 401 MCP_SA_REVOKED 并失败，此操作不可撤销。
              </p>
            </div>

            <div className="flex justify-end gap-2">
              <button
                type="button"
                data-testid="btn-cancel-revoke-sa"
                disabled={submitting}
                onClick={() => setRevokeTarget(null)}
                className="rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[13px] hover:bg-[var(--hover)]"
              >
                取消
              </button>
              <button
                type="button"
                data-testid="btn-confirm-revoke-sa"
                disabled={submitting}
                onClick={() => void handleConfirmRevoke()}
                className="rounded-[9px] bg-red-600 px-4 py-1.5 text-[13px] font-medium text-white hover:bg-red-700 disabled:opacity-60"
              >
                {submitting ? '吊销中…' : '确认吊销'}
              </button>
            </div>
          </div>
        )}
      </AccessibleModal>
    </div>
  );
}
