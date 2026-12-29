import { WorkbenchTabs } from './WorkbenchTabs';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';
import { PageControls } from './ui/PageControls';
import { CheckCircle2, Copy, KeyRound, Plus, ShieldOff, Terminal } from 'lucide-react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { buildMcpTemplates, buildProjectAgentsMd, isSupportedMcpOrigin, mcpEndpoint, safeProjectName } from '../lib/mcpTemplates';
import { listProjects, type SqlDialect } from '../lib/projectsApi';
import { firstProjectValues } from '../lib/rbac';
import { isValidProjectId } from '../lib/routes';
import { FormError, SelectField, TextField } from './ui/FormControls';
import { useUnsavedChanges } from './UnsavedChanges';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { components } from '../api/schema.generated';
import type { SessionData } from '../lib/authApi';
import {
  createPersonalServiceAccount,
  fetchPersonalServiceAccounts,
  revokePersonalServiceAccount,
  verifyPersonalServiceAccount,
  type CreateServiceAccountData,
  type IssuableProjectOption,
  type ServiceAccountItem,
  type ServiceAccountListData,
} from '../lib/workspaceApi';
import { CliContributionsPanel } from './CliContributionsPanel';
import { AccessibleModal } from './AccessibleModal';
import { ActionBanner, RequestStateView, toErrorState, usePanelFeedback } from './RequestStateView';

type StatusFilter = 'all' | 'active' | 'expired' | 'revoked';

interface PersonalMcpSaPanelProps {
  session: SessionData | null;
  projectId: string | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const EXPIRY_DAY_OPTIONS = [30, 90, 180, 365] as const;

const verificationErrors = new Map([
  ['MCP_SA_INVALID','密钥无效，请核对本人服务账号。'],
  ['MCP_SA_REVOKED','服务账号已吊销，请重新签发。'],
  ['MCP_SA_EXPIRED','服务账号已过期，请重新签发。'],
  ['MCP_SA_PROJECT_MISMATCH','项目不匹配，请使用目标项目的密钥。'],
  ['MCP_SA_PROJECT_INACTIVE','项目已归档或不可用。'],
  ['MCP_SA_OWNER_INACTIVE','账号所属用户已停用或不可用。'],
  ['MCP_SA_PERMISSION_DOWNGRADED','本人项目权限已变更，请核对授权。'],
  ['MCP_SA_SCOPE_INSUFFICIENT','账号权限范围不足，请核对签发范围。'],
  ['CREDENTIAL_DTB_KEY_MISSING','请先绑定个人 DTB Dev Key。'],
  ['NETWORK_ERROR','网络连接失败，请重试。'],
]);

function accountProjectName(account: ServiceAccountItem) {
  return safeProjectName(account.project_name ?? '',account.project_id);
}

const step = 'border-t border-[var(--line)] pt-4 text-[15px] font-semibold text-[var(--ink)]';
const codeBlock = 'max-h-64 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--rail)] p-3 font-mono text-[13px] leading-relaxed [overflow-wrap:anywhere]';

type Checks = { account: ServiceAccountItem; identity: boolean; project: boolean; scope: boolean; expiresAt: number };

type OnboardingProject = IssuableProjectOption & { defaultDialect?: SqlDialect };

function ProjectRules({project}: {project: OnboardingProject}) {
  const [dialect, setDialect] = useState<SqlDialect | null>(project.defaultDialect ?? null);
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [preview, setPreview] = useState(false);
  const [message, setMessage] = useState('');
  const {project_id, project_type, name} = project;
  useEffect(() => {
    if (project_type !== 'warehouse' || project.defaultDialect) return;
    const controller = new AbortController();
    void listProjects(controller.signal).then(result => {
      if (controller.signal.aborted || result.aborted) return;
      const row = result.ok && result.data?.items?.find(p => p.project_id === project_id &&
        p.type === project_type && p.status === 'active');
      if (row && (row.default_dialect === 'Doris' || row.default_dialect === 'Presto')) setDialect(row.default_dialect);
      else setError(true);
    });
    return () => controller.abort();
  }, [project_id, project_type, project.defaultDialect, attempt]);

  if (!name?.trim()) return <p role="alert">项目名称缺失，无法生成规则。</p>;
  if (error) return <p role="alert">无法核对项目默认方言。 <Button size="sm" onClick={() => {
    setError(false); setAttempt(n => n + 1);
  }}>重试</Button></p>;
  if (project_type === 'warehouse' && !dialect) return <p role="status">正在核对项目默认方言…</p>;
  const rules = buildProjectAgentsMd({project_id, project_type, name, default_sql_dialect:dialect}, location.origin);
  function download() {
    try {
      const link = document.createElement('a');
      const url = URL.createObjectURL(new Blob([rules], {type:'text/markdown;charset=utf-8'}));
      try {
        link.download = 'AGENTS.md';
        link.href = url;
        link.click();
        setMessage('已请求下载，请检查浏览器下载记录。');
      } finally {
        setTimeout(() => URL.revokeObjectURL(url), 0);
      }
    } catch { setMessage('下载失败，请复制项目规则。'); }
  }
  return <>
    <p>{name} · {dialect ?? '纯知识项目'}。工作区已有 AGENTS.md 时请合并规则，勿覆盖原文件。</p>
    <div className="flex flex-wrap gap-2">
      <Button size="sm" aria-expanded={preview} onClick={() => setPreview(!preview)}>{preview ? '收起预览' : '预览'}</Button>
      <Button size="sm" onClick={async () => setMessage(await copyToClipboard(rules) ? '已复制项目规则。' : '复制失败，请展开预览手动复制。')}>复制 AGENTS.md</Button>
      <Button size="sm" onClick={download}>下载 AGENTS.md</Button>
    </div>
    {message && <p role="status">{message}</p>}
    {preview && <pre tabIndex={0} data-testid="agents-preview" className={codeBlock}>{rules}</pre>}
  </>;
}

function Onboarding({project, checks}: {project: OnboardingProject; checks: Checks | null}) {
  const templates = useMemo(() => buildMcpTemplates(project.project_id, location.origin, project.project_type),
    [project.project_id, project.project_type]);
  const [index, setIndex] = useState(0);
  const current = templates[index];
  const script = templates[templates.length - 1].config;
  const [message, setMessage] = useState('');
  const [scriptMessage, setScriptMessage] = useState('');
  const generation = useRef(0);
  async function copy(text: string) {
    const request = ++generation.current;
    const ok = await copyToClipboard(text);
    if (request === generation.current) setMessage(ok ? '已复制，仅含变量占位符。' : '复制失败，请手动复制。');
  }
  function select(next: number) {
    generation.current++;
    setMessage('');
    setIndex(next);
  }
  const status = (passed?: boolean) => !checks ? '待验证' : passed ? '通过' : '未确认';
  return <div className="min-w-0 space-y-3 text-[13px] leading-relaxed text-[var(--sub)] [overflow-wrap:anywhere]">
    {import.meta.env.DEV && <p>开发环境请确认当前站点已代理 /mcp 路径。默认 Vite 开发服务不转发该路径，工作台验证通过后仍需在同源部署环境自检。</p>}
    <h3 className={step}>步骤 2 · 选择客户端并复制配置</h3>
    <p>用本机凭据管理器注入 <code>SEMANTICA_MCP_TOKEN</code>，只填令牌，勿加 Bearer 前缀。确认客户端能展开变量，勿把密钥写入仓库、命令历史或对话。</p>
    <WorkbenchTabs label="MCP 客户端" tabs={Object.fromEntries(templates.map(({ name }, i) => [i, name]))}
      active={String(index)} select={key => select(Number(key))}>
      <p>{current.hint}</p>
      <Toolbar actions={<Button leadingIcon={<Copy size={15} />} data-testid="btn-copy-cli-template" onClick={() => void copy(current.config)}>复制模板</Button>}>
        <span className="font-medium">{current.title}</span>
      </Toolbar>
      <pre className={codeBlock} tabIndex={0}><code data-testid="mcp-cli-command-template">{current.config}</code></pre>
      {current.command && <><Button size="sm" onClick={() => void copy(current.command)}>复制 Claude Code 命令</Button>
        <pre className={codeBlock} tabIndex={0}>{current.command}</pre></>}
      {message && <Notice>{message}</Notice>}
    </WorkbenchTabs>
    <h3 className={step}>步骤 3 · 获取项目专属 AGENTS.md</h3>
    <ProjectRules project={project} />
    <h3 className={step}>步骤 4 · 分层连接自检</h3>
    <h4 className="font-semibold">第一层 · 工作台验证账号</h4>
    <p>在下方本人账号列表选择本项目的「验证账号」，核对密钥、账号有效期和授权。通过后还需在本机测试连接。</p>
    <div role="status" data-testid="sa-checks" className="flex flex-wrap gap-3 rounded-lg bg-[var(--tint2)] p-3">
      {checks && <code>{checks.account.client_id}</code>}
      {([['账号', checks?.identity], ['项目', checks?.project], ['范围', checks?.scope]] as const).map(([label, passed]) =>
        <StatusBadge key={label} tone={!checks ? 'neutral' : passed ? 'green' : 'amber'}>{label}{status(passed)}</StatusBadge>)}
    </div>
    <h4 className="font-semibold">第二层 · 本机客户端</h4>
    <p>在线问数使用 10 项工具。外部 Agent 最多可用 14 项工具，含知识纠错、主动补充、本人回执查询和完整交互回传。知识贡献与交互回传需分别获得项目和本人 SA 授权，回传还需用户同意本轮内容。</p>
    <p>服务端拒绝带 Origin 的请求，浏览器不可直连 MCP。用 Bash、curl 和 jq 在本机检查协议协商、基础工具、首搜及 DELETE。首搜无结果表示连接成功，可换词再查。连接失败请检查地址和网络，鉴权失败请检查项目、SA 范围及有效期。</p>
    <Button size="sm" onClick={async () => setScriptMessage(await copyToClipboard(script) ? '已复制本机自检脚本。' : '复制失败，请在通用 HTTP 标签手动复制。')}>复制本机自检脚本</Button>
    {scriptMessage && <p role="status">{scriptMessage}</p>}
  </div>;
}

function active(item: ServiceAccountItem) {
  return item.status === 'active' && !item.revoked_at_utc && Date.parse(item.expires_at_utc) > Date.now();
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

export function PersonalMcpSaPanel(props: PersonalMcpSaPanelProps) {
  const {session, projectId} = props;
  // Neither pending requests nor one-time credentials may cross a login or workspace boundary.
  return <ServiceAccounts key={JSON.stringify([session?.session_id, session?.user.user_id, projectId])} {...props} />;
}

function ServiceAccounts({
  session,
  projectId,
  onUnauthorized,
}: PersonalMcpSaPanelProps) {
  const supportedOrigin = isSupportedMcpOrigin(location.origin);
  const [data, setData] = useState<ServiceAccountListData | null>(null);
  const { loading, setLoading, loadError, setLoadError, banner, setBanner } = usePanelFeedback();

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
  const [allowUpload, setAllowUpload] = useState(false);
  const [allowContributions, setAllowContributions] = useState(false);
  const [expiresDays, setExpiresDays] = useState<number>(90);
  const [issueError, setIssueError] = useState<string | null>(null);
  const [issuing, setIssuing] = useState(false);
  const issuance = useRef(new RequestGenerationGuard());
  const [submitting, setSubmitting] = useState(false);

  // One-time plaintext secret modal state — cleared IMMEDIATELY upon close
  const [issuedData, setOneTimeSecretData] = useState<CreateServiceAccountData | null>(null);

  // Revoke confirmation modal state
  const [revokeTarget, setRevokeTarget] = useState<ServiceAccountItem | null>(null);

  const [verifyTarget, setVerifyTarget] = useState<ServiceAccountItem | null>(null);
  const [checks, setChecks] = useState<Checks | null>(null);
  const [token, setToken] = useState('');
  const [copyMessage, setCopyMessage] = useState('');
  const guardRef = useRef(new RequestGenerationGuard());
  const verification = useRef(new RequestGenerationGuard());
  useUnsavedChanges(issueOpen || !!token || !!issuedData);

  const closeVerify = useCallback(() => {
    verification.current.abort();
    setVerifyTarget(null);
    setToken('');
    setSubmitting(false);
  }, []);

  async function verify(account: ServiceAccountItem, secret: string) {
    if (!supportedOrigin || !active(account) || !secret.trim() || submitting || !canUse(account)) return;
    const {signal} = verification.current.next();
    setSubmitting(true);
    const result = await verifyPersonalServiceAccount(account, secret.trim(), signal);
    if (signal.aborted) return;
    closeVerify();
    if (result.aborted) return;
    const receipt = result.data;
    const identity = result.ok && !!receipt && receipt.sa_id === account.sa_id && receipt.owner_user_id === session?.user.user_id &&
      receipt.client_id === account.client_id && Date.parse(receipt.expires_at_utc) > Date.now() && active(account);
    const project = identity && receipt.project_id === account.project_id;
    const scope = project && receipt.scope === account.scope;
    const expiresAt = Math.min(Date.parse(account.expires_at_utc), Date.parse(receipt?.expires_at_utc ?? ''));
    if (scope) {
      setSelectedTemplateProjectId(account.project_id);
      setChecks({account, identity, project, scope, expiresAt});
      setBanner({kind:'ok', text:`${account.client_id} 已通过项目权限验证。请在客户端连接并调用 tools/list。`});
      return;
    }
    if (account.project_id === activeTemplateProject?.project_id) {
      setChecks({account, identity, project, scope, expiresAt});
    }
    const reason = verificationErrors.get(result.code) ?? '请核对项目、密钥、权限和有效期。';
    const safeCode = result.code && /^[A-Z0-9_]{2,64}$/.test(result.code) ? `（${result.code}）` : '';
    setBanner({kind:'error', text:`${account.client_id} 验证失败${safeCode}，${reason} 请求号 ${result.requestId ?? '未知'}`});
    void loadServiceAccounts();
  }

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
      setData(null);
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data && Array.isArray(res.data.issuable_projects)) {
      const nextTotalPages = Math.max(1, Math.ceil(res.data.total / pageSize));
      if (page > nextTotalPages) {
        setPage(nextTotalPages);
        return;
      }
      if (page > 1 && (res.data.items?.length ?? 0) === 0) {
        setPage((p) => Math.max(1, p - 1));
        return;
      }
      setData(res.data);
      return;
    }
    if (res.kind === 'forbidden' || res.ok) setData(null);
    setLoadError({ ...toErrorState(res), message: '无法加载服务账号，请重试。' });
  }, [onUnauthorized, page, searchInput, statusFilter]);

  useEffect(() => {
    const guard = guardRef.current;
    void loadServiceAccounts();
    return () => guard.abort();
  }, [loadServiceAccounts]);

  useLayoutEffect(() => {
    const check = verification.current;
    return () => check.abort();
  }, []);

  const items = useMemo(() => data?.items?.filter(item => item.owner_user_id === session?.user.user_id) ?? [], [data, session]);
  const issuableProjects = useMemo(() => {
    if (session?.user.status !== 'active' || !session.user.permissions.includes('personal:workspace')) return [];
    const projects = data?.issuable_projects ?? [];
    const grants = projects.length > 32 ? firstProjectValues(session.authorized_projects, row => row) : null;
    return projects.flatMap(project => {
      const grant = grants ? grants.get(project.project_id)
        : session.authorized_projects?.find(p => p.project_id === project.project_id);
      const permissions = grant?.effective_permissions;
      if (!isValidProjectId(project.project_id) || grant?.status !== 'active' || grant.type !== project.project_type ||
          !['warehouse', 'knowledge_only'].includes(project.project_type) ||
          !Array.isArray(permissions) || !permissions.includes('ask:chat')) return [];
      const scopes = project.scopes?.filter(scope => Array.isArray(scope.required_permissions) &&
        scope.required_permissions.every(p => permissions.includes(p)) &&
        (scope.code !== 'knowledge_and_query' || (grant.type === 'warehouse' && project.project_type === 'warehouse')))
        .map(scope => scope.code === 'knowledge_and_query' && !session.credential_status?.dtb_dev_key_bound
          ? { ...scope, disabled_reason: '请先绑定个人 DTB Dev Key' } : scope);
      const dialect = grant.default_dialect;
      const defaultDialect: SqlDialect | undefined = project.project_type === 'warehouse' &&
        (dialect === 'Doris' || dialect === 'Presto') ? dialect : undefined;
      return scopes?.length ? [{ ...project, name:safeProjectName(project.name ?? '',project.project_id), scopes, defaultDialect }] : [];
    });
  }, [data, session]);
  const canUse = useCallback((account: ServiceAccountItem) => {
    const grant = session?.authorized_projects?.find(p => p.project_id === account.project_id);
    const permissions = grant?.effective_permissions;
    return account.owner_user_id === session?.user.user_id && Array.isArray(permissions) &&
      (account.required_permissions ?? []).every(p => permissions.includes(p)) &&
      issuableProjects.some(project => project.project_id === account.project_id &&
        project.scopes.some(scope => scope.code === account.scope && !scope.disabled_reason));
  }, [issuableProjects, session]);
  const liveAccess = useRef(canUse);
  const oneTimeSecretData = issuedData && canUse(issuedData.service_account) ? issuedData : null;
  useLayoutEffect(() => {
    liveAccess.current = canUse;
    if (issuedData && !canUse(issuedData.service_account)) {
      setOneTimeSecretData(null);
      setCopyMessage('');
      setBanner(null);
    }
    if (verifyTarget && !canUse(verifyTarget)) closeVerify();
  }, [canUse, issuedData, verifyTarget, closeVerify]);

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

  useLayoutEffect(() => {
    if (!checks) return;
    const {account, scope, expiresAt} = checks;
    if (account.project_id !== activeTemplateProject?.project_id || !canUse(account)) {
      setChecks(null);
      setBanner(current => current?.kind === 'ok' ? null : current);
      return;
    }
    // A failed verification remains diagnostic even when the refresh confirms revocation.
    if (!scope) return;
    const row = items.find(item => item.sa_id === account.sa_id && item.project_id === account.project_id);
    if (!row || row.status === 'revoked' || row.revoked_at_utc || row.scope !== account.scope) {
      setChecks(null);
      setBanner(current => current?.kind === 'ok' ? null : current);
      return;
    }
    const deadline = Math.min(expiresAt, Date.parse(row.expires_at_utc));
    let timer: number | undefined;
    function recheck() {
      window.clearTimeout(timer);
      const remaining = deadline - Date.now();
      if (row?.status !== 'active' || !(remaining > 0)) {
        setChecks(null);
        setBanner(current => current?.kind === 'error' ? current : {kind:'error', text:`${account.client_id} 验证已过期，请核对有效期并重新验证。`});
        return;
      }
      timer = window.setTimeout(recheck, Math.min(remaining, 2_147_483_647));
    }
    recheck();
    window.addEventListener('focus',recheck);
    document.addEventListener('visibilitychange',recheck);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener('focus',recheck);
      document.removeEventListener('visibilitychange',recheck);
    };
  }, [checks, activeTemplateProject, canUse, items, setBanner]);

  const selectedIssueProject = useMemo(
    () =>
      issuableProjects.find((proj) => proj.project_id === issueProjectId) ?? null,
    [issueProjectId, issuableProjects],
  );

  const selectedIssueScopes = selectedIssueProject?.scopes ?? [];
  const selectedScopeMeta = selectedIssueScopes.find(scope => scope.code === selectedScope) ?? null;

  const issueContext = JSON.stringify([issueProjectId, selectedScope,
    selectedIssueScopes.filter(scope => !scope.disabled_reason).map(scope => scope.code).sort()]);
  useLayoutEffect(() => {
    const guard = issuance.current;
    setIssuing(false);
    return () => guard.abort();
  }, [issueContext]);
  useLayoutEffect(() => {
    if (issueOpen && (!selectedScopeMeta || selectedScopeMeta.disabled_reason)) {
      setIssueOpen(false);
      setNameSuffix('');
      setBanner({kind:'error', text:'项目或权限范围已变化，请重新核对可签发范围。'});
    }
  }, [issueOpen, selectedScopeMeta]);

  function cancelIssue() {
    if (!issuing && (!nameSuffix || window.confirm('放弃未签发的账号设置？'))) setIssueOpen(false);
  }

  const openIssueModal = () => {
    const initialProj = activeTemplateProject;
    setIssueProjectId(initialProj?.project_id ?? '');
    const initialScopes = initialProj?.scopes ?? [];
    const firstEnabled = initialScopes.find((s) => !s.disabled_reason) ?? initialScopes[0];
    setSelectedScope(firstEnabled?.code ?? 'knowledge_read');
    setNameSuffix('');
    setExpiresDays(90);
    setAllowContributions(false);
    setAllowUpload(false);
    setIssueError(null);
    setIssueOpen(true);
  };

  const handleChangeIssueProject = (nextProjId: string) => {
    setIssueProjectId(nextProjId);
    setAllowContributions(false);
    setAllowUpload(false);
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
    if (!supportedOrigin || issuing || !EXPIRY_DAY_OPTIONS.some(days => days === expiresDays)) return;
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
    const {generation, signal} = issuance.current.next();
    setIssuing(true);
    setIssueError(null);
    const payload: components['schemas']['CreateServiceAccountInput'] = {
      project_id: selectedIssueProject.project_id,
      name_suffix: trimmedSuffix,
      scope: selectedScopeMeta.code,
      expires_days: expiresDays,
      allow_knowledge_contributions: allowContributions,
      allow_interaction_upload: allowUpload,
    };
    const res = await createPersonalServiceAccount(payload, signal);
    if (!issuance.current.isCurrent(generation)) return;
    setIssuing(false);
    if (res.aborted) return;

    if (res.kind === 'unauthorized') {
      setIssueOpen(false);
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    const issued = res.data?.service_account;
    if (!res.ok || !res.data?.client_secret || !issued || !active(issued) || !liveAccess.current(issued) ||
        issued.project_id !== selectedIssueProject.project_id || issued.scope !== selectedScopeMeta.code ||
        (issued.allow_interaction_upload ?? false) !== allowUpload ||
        (issued.allow_knowledge_contributions ?? false) !== allowContributions) {
      setIssueError(`${res.code === 'SA_NAME_CONFLICT' ? 'SA_NAME_CONFLICT · 账号已存在，请更换后缀。' : '无法确认签发结果，请检查账号列表。'} 请求号 ${res.requestId ?? '未知'}`);
      return;
    }

    setChecks(null);
    setSelectedTemplateProjectId(issued.project_id);
    setCopyMessage('');
    setIssueOpen(false);
    setOneTimeSecretData(res.data);
    setPage(1);
    setBanner({
      kind: 'ok',
      text: `已签发服务账号 ${res.data.service_account.client_id}。弹窗关闭后无法再次查看密钥。`,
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
    if (!res.ok || res.data?.sa_id !== revokeTarget.sa_id || res.data.project_id !== revokeTarget.project_id || res.data.status !== 'revoked') {
      setBanner({
        kind: 'error',
        text: `吊销结果未确认，请刷新。请求号 ${res.requestId ?? '未知'}`,
      });
      setRevokeTarget(null);
      return;
    }

    setChecks(null);
    setData(prev => prev && ({ ...prev, items: prev.items?.map(row =>
      row.sa_id === revokeTarget.sa_id ? {...row, status:'revoked' as const} : row) }));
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
  const cliEndpointPath = supportedOrigin && activeTemplateProject ? mcpEndpoint(activeTemplateProject.project_id,location.origin) : '地址不可用';

  const accounts = <Panel title="本人服务账号 · 全部项目" className="space-y-4"
      description="服务账号仅使用本人在目标项目的有效权限。新密钥只在签发时显示一次。"
      actions={<Button variant="primary" leadingIcon={<Plus size={16} />}
          data-testid="btn-open-issue-sa"
          disabled={!supportedOrigin || loading || !!loadError || issuableProjects.length === 0}
          onClick={openIssueModal}
        >新建服务账号</Button>}>
      <ActionBanner banner={banner} testId="mcp-sa-action-banner" />

      {/* Search & Status Filter */}
      <div className="grid gap-3 sm:grid-cols-[1fr_12rem]">
        <TextField id="sa-search" size="medium" type="search" label="搜索服务账号"
          data-testid="input-sa-search"
          value={searchInput}
          onValue={value => { setSearchInput(value); setPage(1); }}
          placeholder="搜索 client_id、项目或范围…"
        />
        <SelectField id="sa-status" size="medium" label="状态筛选"
          data-testid="select-sa-status"
          value={statusFilter}
          onChange={(e) => {
            setStatusFilter(e.target.value as StatusFilter);
            setPage(1);
          }}
        >
          <option value="all">全部状态</option>
          <option value="active">仅有效</option>
          <option value="revoked">已吊销</option>
          <option value="expired">已过期</option>
        </SelectField>
      </div>

      {/* Service Accounts List */}
      {loading && !data ? (
        <RequestStateView state={{ kind: 'loading', label: '正在加载本人服务账号…' }} />
      ) : loadError ? (
        <RequestStateView state={{ ...loadError, onRetry: () => void loadServiceAccounts() }} />
      ) : items.length === 0 ? (
        <div data-testid="sa-empty-state">
          <EmptyState title="暂无匹配的项目 MCP 服务账号。" description={searchInput || statusFilter !== 'all'
            ? '请调整搜索词或状态筛选。' : '选择项目后，可通过「新建服务账号」签发密钥。'} />
        </div>
      ) : (
        <div className="space-y-3">
          <div className="divide-y divide-[var(--line)] rounded-2xl border border-[var(--line)] bg-[var(--sheet)]">
            {items.map((item) => {
              const reqPerms = item.required_permissions ?? [];
              const usable = active(item);
              const badgeLabel =
                usable
                  ? '有效'
                  : item.status === 'revoked'
                    ? '已吊销'
                    : '已过期';
              const tone = usable ? 'green' : item.status === 'revoked' ? 'danger' : 'neutral';
              return (
                <div
                  key={item.sa_id}
                  data-testid={`sa-row-${item.sa_id}`}
                  className="flex flex-wrap items-center justify-between gap-3 px-4 py-3.5 sm:px-5"
                >
                  <div className="min-w-0 flex-auto basis-72 space-y-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <Terminal className="h-4 w-4 shrink-0 text-[var(--accent)]" />
                      <span
                        data-testid={`sa-client-id-${item.sa_id}`}
                        className="break-all font-mono text-[13px] font-semibold text-[var(--ink)]"
                      >
                        {item.client_id}
                      </span>
                      <StatusBadge dot tone={tone} data-testid={`sa-status-${item.sa_id}`}>{badgeLabel}</StatusBadge>
                    </div>

                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-[var(--muted)]">
                      <span>
                        项目：{accountProjectName(item)}（<span className="font-mono">{item.project_id}</span>）
                      </span>
                      <span>范围：{item.scope_label}</span>
                      {item.allow_interaction_upload && <StatusBadge tone="amber">允许回传完整交互</StatusBadge>}
                      <StatusBadge tone={item.allow_knowledge_contributions === true ? 'info' : 'neutral'}>
                        {item.allow_knowledge_contributions === true ? '允许知识贡献' : '未授权知识贡献'}
                      </StatusBadge>
                    </div>

                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-[var(--muted)]">
                      <span>到期：{item.expires_at_utc}</span>
                      <span>
                        权限：{reqPerms.length > 0 ? reqPerms.join(', ') : '-'}
                      </span>
                      {item.revoked_at_utc && (
                        <span className="text-[var(--danger)]">
                          吊销时间：{item.revoked_at_utc}
                        </span>
                      )}
                    </div>
                  </div>

                  <div className="flex shrink-0 items-center gap-2">
                    {usable && canUse(item) && <Button size="sm" data-testid={`btn-verify-sa-${item.sa_id}`}
                      disabled={!supportedOrigin} onClick={() => setVerifyTarget(item)}>验证账号</Button>}
                    {usable && <Button size="sm" variant="ghost" className="text-[var(--danger)]" leadingIcon={<ShieldOff size={15} />}
                      data-testid={`btn-revoke-sa-${item.sa_id}`} onClick={() => setRevokeTarget(item)}>吊销</Button>}
                  </div>
                </div>
              );
            })}
          </div>

          <PageControls prefix="sa" page={page} totalPages={totalPages} setPage={setPage} total={total} />
        </div>
      )}

  </Panel>;

  return (
    <div data-testid="personal-mcp-sa-panel" className="flex min-w-0 flex-col gap-5">
      {!loading && data && !activeTemplateProject && <p role="status">暂无可接入的授权项目，请核对项目状态和问数权限。</p>}
      {activeTemplateProject && <Panel data-testid="mcp-cli-template-card" className="space-y-4"
        title="步骤 1 · 选择项目" badge={<StatusBadge tone="info">MCP · Streamable HTTP</StatusBadge>}>
          {issuableProjects.length > 0 && (
            <SelectField id="template-project" label="选择命令模板项目" size="medium"
              data-testid="select-cli-template-project"
              value={activeTemplateProject?.project_id ?? ''}
              onChange={(e) => { setSelectedTemplateProjectId(e.target.value); setBanner(null); }}
            >
              {issuableProjects.map((proj) => (
                <option key={proj.project_id} value={proj.project_id}>
                  {proj.name} ({proj.project_id})
                </option>
              ))}
            </SelectField>
          )}
          <p className="rounded-lg bg-[var(--tint2)] p-3 text-[13px] text-[var(--sub)]">
            项目地址 · <code className="select-all text-[var(--accent)] [overflow-wrap:anywhere]">{cliEndpointPath}</code>
          </p>

        {supportedOrigin ? <Onboarding key={JSON.stringify([activeTemplateProject.project_id, activeTemplateProject.project_type, activeTemplateProject.name, activeTemplateProject.defaultDialect])}
          project={activeTemplateProject} checks={checks} /> : <>
          <p role="alert">当前地址不安全。请使用 HTTPS 打开工作台。HTTP 仅支持 127.0.0.1 或 [::1]，不支持 localhost。签发、验证和导出已停用。</p>
          <div className="flex flex-wrap gap-2 opacity-60">
            <Button disabled data-testid="btn-copy-cli-template">复制模板</Button>
            <Button disabled>复制 AGENTS.md</Button>
            <Button disabled>下载 AGENTS.md</Button>
            <Button disabled>复制本机自检脚本</Button>
          </div>
        </>}
      </Panel>}

      {accounts}
      {session?.user.status==='active' && (session.user.permissions.includes('personal:workspace') || session.user.permissions.includes('admin:platform')) &&
        <CliContributionsPanel session={session} projectId={projectId} onUnauthorized={onUnauthorized}/>}
      <AccessibleModal open={!!verifyTarget} title="验证服务账号" onClose={closeVerify}>
        {verifyTarget && <form className="space-y-3 text-sm" onSubmit={e => { e.preventDefault(); void verify(verifyTarget, token); }}>
          <p>{verifyTarget.client_id} · {accountProjectName(verifyTarget)} · {verifyTarget.scope_label}</p>
          <TextField id="sa-verify-token" label="服务账号密钥" type="password" data-initial-focus size="medium"
            autoComplete="off" disabled={submitting} value={token} onValue={value => {
              verification.current.abort();
              setSubmitting(false);
              setToken(value);
            }} />
          <Button type="submit" variant="primary" loading={submitting} disabled={!token.trim() || !active(verifyTarget)}>确认验证</Button>
        </form>}
      </AccessibleModal>

      {/* Issue SA Modal with Pre-Issue Review */}
      <AccessibleModal
        open={issueOpen}
        title="签发项目 MCP 服务账号"
        description="签发前请核对绑定项目、权限范围与有效期；密钥不可跨项目、不可超出本人有效权限。"
        testId="issue-sa-modal"
        onClose={cancelIssue}
      >
        <form onSubmit={(e) => void handleSubmitIssue(e)} className="space-y-3.5">
          <fieldset disabled={issuing} className="min-w-0 space-y-3.5">
          <SelectField
            id="sa-issue-project" data-testid="select-sa-project" label="绑定项目" size="large"
            value={selectedIssueProject?.project_id ?? ''}
            onChange={(e) => handleChangeIssueProject(e.target.value)}
          >
            {issuableProjects.map((proj) => (
              <option key={proj.project_id} value={proj.project_id}>
                {proj.name} ({proj.project_id} · {proj.project_type})
              </option>
            ))}
          </SelectField>

          <TextField
            id="sa-issue-suffix" data-testid="input-sa-name-suffix" label="账号标识后缀" size="large" mono
            autoComplete="off" value={nameSuffix} onValue={setNameSuffix}
            placeholder="例如 local_cli 或 cursor_dev"
          />

          <SelectField id="sa-issue-scope" size="large" label="权限范围（自动受本人项目有效权限约束）" hint={selectedScopeMeta?.description}
              data-testid="select-sa-scope"
              value={selectedScopeMeta?.code ?? ''}
              onChange={(e) => setSelectedScope(e.target.value)}
            >
              {selectedIssueScopes.map((scope) => (
                <option
                  key={scope.code}
                  value={scope.code}
                  disabled={Boolean(scope.disabled_reason)}
                >
                  {scope.label}
                  {scope.disabled_reason ? `（不可选：${scope.disabled_reason.replace('账号与凭据', '个人凭据')}）` : ''}
                </option>
              ))}
          </SelectField>

          <SelectField
            id="sa-issue-ttl" data-testid="select-sa-expires-days" label="有效期" size="large"
            value={String(expiresDays)}
            onChange={(e) => setExpiresDays(Number(e.target.value))}
          >
            {EXPIRY_DAY_OPTIONS.map((days) => (
              <option key={days} value={String(days)}>
                {days} 天
              </option>
            ))}
          </SelectField>

          <label className="flex cursor-pointer items-start gap-3 rounded-xl border border-[var(--line)] p-3 text-[13px]">
            <input type="checkbox" className="mt-1 size-4 shrink-0 accent-[var(--primary)]" checked={allowContributions}
              onChange={e => setAllowContributions(e.target.checked)} />
            允许通过外部 MCP 提交知识纠错与补充（会使用项目每日调查额度，所有提交仍须维护者人工审校）
          </label>
          <label className="flex min-h-11 cursor-pointer items-start gap-3 rounded-xl border border-[var(--line)] p-3 text-sm">
            <input type="checkbox" className="mt-1 size-4 shrink-0 accent-[var(--primary)]" checked={allowUpload}
              onChange={event => setAllowUpload(event.target.checked)} />
            <span>允许本地 Agent 回传完整交互
              <span className="mt-1 block text-xs leading-5 text-[var(--muted)]">项目同时开启时，可上传提问、最终回答与每次 SQL 正文，供项目维护者查阅和演化提炼。仅提交建议无需开启。</span>
            </span>
          </label>
          </fieldset>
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
              知识贡献委托：{allowContributions ? '允许通过外部 MCP 提交纠错与补充（强制人工审校）' : '未授权（仅按上述范围使用）'}
            </div>
            <div>
              交互正文回传{allowUpload ? '已授权' : '未授权'}
            </div>
            <div>
              有效期：{expiresDays} 天 · 接入端点：
              <span className="font-mono">{supportedOrigin && selectedIssueProject ? mcpEndpoint(selectedIssueProject.project_id,location.origin) : '-'}</span>
            </div>
          </div>

          <FormError message={issueError} testId="issue-sa-error" />

          <div className="flex justify-end gap-2 pt-1">
            <Button data-testid="btn-cancel-issue-sa" disabled={issuing} onClick={cancelIssue}>取消</Button>
            <Button type="submit" variant="primary" loading={issuing} data-testid="btn-submit-issue-sa"
              disabled={!selectedScopeMeta || Boolean(selectedScopeMeta.disabled_reason)}>
              {issuing ? '签发中…' : '确认签发'}
            </Button>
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
            <Notice tone="warning">关闭或刷新后无法再次查看密钥。请先保存到安全位置。</Notice>

            <div className="space-y-1 text-[12px] text-[var(--muted)]">
              <div>
                账号：<span className="font-mono text-[var(--ink)]">{oneTimeSecretData.service_account.client_id}</span>
              </div>
              <div>
                项目：{accountProjectName(oneTimeSecretData.service_account)}（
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
                <Button size="sm" leadingIcon={<Copy size={15} />}
                  data-testid="btn-copy-one-time-secret"
                  onClick={() => void copyToClipboard(oneTimeSecretData.client_secret).then(ok => setCopyMessage(ok ? '已复制密钥' : '复制失败，请手动复制'))}
                >复制密钥</Button>
              </div>
              <pre className="overflow-x-auto font-mono text-[12px] text-[var(--ink)]">
                <code data-testid="sa-one-time-plaintext-secret" className="break-all whitespace-pre-wrap">
                  {oneTimeSecretData.client_secret}
                </code>
              </pre>
            </div>

            <div className="space-y-1 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3">
              {copyMessage && <p role="status">{copyMessage}</p>}
              <div className="text-[12px] font-medium">Streamable HTTP 配置（仅含占位符）</div>
              <pre className="overflow-x-auto font-mono text-[13px] text-[var(--sub)]">
                <code data-testid="sa-one-time-cli-template" className="break-all whitespace-pre-wrap">
                  {supportedOrigin && selectedIssueProject && buildMcpTemplates(selectedIssueProject.project_id, location.origin, selectedIssueProject.project_type)[0].config}
                </code>
              </pre>
            </div>

            <div className="flex justify-end">
              <Button variant="primary" leadingIcon={<CheckCircle2 size={16} />} data-testid="btn-close-one-time-secret"
                onClick={handleCloseOneTimeModal}>我已保存，关闭并清除明文</Button>
            </div>
          </div>
        )}
      </AccessibleModal>

      {/* Dedicated Revoke Confirmation Modal */}
      <AccessibleModal
        tone="danger" open={revokeTarget !== null}
        title="确认吊销 MCP 服务账号？"
        description="吊销后立即拒绝一切新调用，历史记录仍保留在列表中标明「已吊销」。"
        testId="sa-revoke-confirm-modal"
        onClose={() => !submitting && setRevokeTarget(null)}
      >
        {revokeTarget && (
          <div className="space-y-4">
            <div className="space-y-1 rounded-xl bg-[var(--rose)] p-3.5 text-[13px] text-[var(--ink)]">
              <div className="font-semibold">即将吊销的账号明细</div>
              <div className="break-all font-mono text-[12px]">{revokeTarget.client_id}</div>
              <div className="text-[12px]">
                项目：{accountProjectName(revokeTarget)}（{revokeTarget.project_id}） · 范围：
                {revokeTarget.scope_label}
              </div>
              <div className="text-[12px]">原到期时间：{revokeTarget.expires_at_utc}</div>
              <p className="pt-1 text-[12px] text-[var(--muted)]">
                影响说明：使用此密钥的所有本地 CLI 与 MCP 客户端将在下次调用时立即收到 401 MCP_SA_REVOKED 并失败，此操作不可撤销。
              </p>
            </div>

            <div className="flex justify-end gap-2">
              <Button data-initial-focus data-testid="btn-cancel-revoke-sa" disabled={submitting} onClick={() => setRevokeTarget(null)}>取消</Button>
              <Button variant="danger" data-testid="btn-confirm-revoke-sa" loading={submitting} onClick={() => void handleConfirmRevoke()}>
                {submitting ? '吊销中…' : '确认吊销'}
              </Button>
            </div>
          </div>
        )}
      </AccessibleModal>
    </div>
  );
}
