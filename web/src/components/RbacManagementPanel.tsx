import {
  CheckCircle2,
  Clock,
  Lock,
  Plus,
  RefreshCw,
  Save,
  Shield,
  Trash2,
  UserPlus,
  UserX,
  Users,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { SessionData } from '../lib/authApi';
import {
  createRole,
  grantUserAccess,
  listProjectMembers,
  listRoles,
  listUsers,
  updateProjectMembers,
  updateRole,
  type IamUserItem,
  type PermissionCatalogItem,
  type ProjectMemberItem,
  type RoleItem,
} from '../lib/iamApi';
import {
  bindPlatformCredential,
  fetchPlatformCredential,
  rotateCredentialsKek,
  unbindPlatformCredential,
  type CredentialBindResult,
  type CredentialRotationRunData,
} from '../lib/credentialsApi';
import type { ProjectItem } from '../lib/projectsApi';
import { getEffectivePermissions, isPlatformAdmin } from '../lib/rbac';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView } from './RequestStateView';

interface RbacManagementPanelProps {
  session: SessionData | null;
  projects: ProjectItem[];
  initialProjectId: string | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

interface MemberDraftRow {
  user_id: string;
  username: string;
  display_name: string;
  role_id: string;
}

async function listAllUsers(signal: AbortSignal) {
  const first = await listUsers({}, signal);
  if (!first.ok || !first.data || first.data.total_pages <= 1) return first;
  const items = [...first.data.items];
  for (let page = 2; page <= first.data.total_pages; page++) {
    const next = await listUsers({ page }, signal);
    if (!next.ok || !next.data) return next;
    items.push(...next.data.items);
  }
  return { ...first, data: { ...first.data, items } };
}

export function RbacManagementPanel({
  session,
  projects,
  initialProjectId,
  onUnauthorized,
}: RbacManagementPanelProps) {
  const adminFlag = isPlatformAdmin(session);

  const manageableProjects = useMemo(() => {
    if (adminFlag) {
      return projects.filter((p) => p.status === 'active');
    }
    return projects.filter((p) => {
      if (p.status !== 'active') {
        return false;
      }
      return getEffectivePermissions(session, p.project_id).includes('iam:grant_users');
    });
  }, [adminFlag, projects, session]);

  const [selectedProjectId, setSelectedProjectId] = useState<string>(() => {
    if (initialProjectId && manageableProjects.some((p) => p.project_id === initialProjectId)) {
      return initialProjectId;
    }
    return manageableProjects[0]?.project_id ?? '';
  });

  useEffect(() => {
    if (!selectedProjectId || !manageableProjects.some((p) => p.project_id === selectedProjectId)) {
      const next =
        initialProjectId && manageableProjects.some((p) => p.project_id === initialProjectId)
          ? initialProjectId
          : (manageableProjects[0]?.project_id ?? '');
      setSelectedProjectId(next);
    }
  }, [initialProjectId, manageableProjects, selectedProjectId]);

  const [roles, setRoles] = useState<RoleItem[]>([]);
  const [catalog, setCatalog] = useState<PermissionCatalogItem[]>([]);
  const [rolesLoading, setRolesLoading] = useState(true);
  const [rolesError, setRolesError] = useState<string | null>(null);

  const [users, setUsers] = useState<IamUserItem[]>([]);
  const [membersVersion, setMembersVersion] = useState<number>(1);
  const [draftMembers, setDraftMembers] = useState<MemberDraftRow[]>([]);
  const [membersLoading, setMembersLoading] = useState(false);
  const [membersError, setMembersError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);
  const [savingMembers, setSavingMembers] = useState(false);
  const [conflictBanner, setConflictBanner] = useState<{
    message: string;
    requestId: string | null;
    currentVersion: number | null;
  } | null>(null);
  const [saveBanner, setSaveBanner] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);

  const [addUserId, setAddUserId] = useState('');
  const [addRoleId, setAddRoleId] = useState('user');
  const [approvalDrafts, setApprovalDrafts] = useState<
    Record<string, { roleId: string; projectIds: string[]; status: string; updatedAt: string }>
  >({});
  const [grantBusyUserId, setGrantBusyUserId] = useState<string | null>(null);

  const [platformCred, setPlatformCred] = useState<CredentialBindResult | null>(null);
  const [platformSkInput, setPlatformSkInput] = useState('');
  const [rotationResult, setRotationResult] = useState<CredentialRotationRunData | null>(null);
  const [credAdminBusy, setCredAdminBusy] = useState(false);

  // Role modal state (admin:platform only)
  const [roleModalOpen, setRoleModalOpen] = useState(false);
  const [roleIdInput, setRoleIdInput] = useState('');
  const [roleNameInput, setRoleNameInput] = useState('');
  const [roleDescInput, setRoleDescInput] = useState('');
  const [rolePermsInput, setRolePermsInput] = useState<string[]>(['ask:chat', 'personal:workspace']);
  const [roleModalError, setRoleModalError] = useState<string | null>(null);

  const rolesGuardRef = useRef(new RequestGenerationGuard());
  const membersGuardRef = useRef(new RequestGenerationGuard());

  const loadRolesAndUsers = useCallback(async () => {
    const { generation, signal } = rolesGuardRef.current.next();
    setRolesLoading(true);
    setRolesError(null);
    const [rolesRes, usersRes] = await Promise.all([listRoles(signal), listAllUsers(signal)]);
    if (!rolesGuardRef.current.isCurrent(generation) || rolesRes.aborted || usersRes.aborted) {
      return;
    }
    setRolesLoading(false);
    if (rolesRes.kind === 'unauthorized' || usersRes.kind === 'unauthorized') {
      const src = rolesRes.kind === 'unauthorized' ? rolesRes : usersRes;
      onUnauthorized?.({ code: src.code, message: src.message, requestId: src.requestId });
      return;
    }
    if (rolesRes.ok && rolesRes.data) {
      setRoles(rolesRes.data.items);
      setCatalog(rolesRes.data.permission_catalog);
    } else {
      setRolesError(`${rolesRes.code}: ${rolesRes.message}`);
    }
    if (usersRes.ok && usersRes.data) {
      setUsers(usersRes.data.items);
    } else {
      setRolesError(`${usersRes.code}: ${usersRes.message}`);
    }
  }, [onUnauthorized]);

  const loadProjectMembers = useCallback(
    async (projectId: string) => {
      if (!projectId) {
        setDraftMembers([]);
        setMembersError(null);
        setConflictBanner(null);
        return;
      }
      const { generation, signal } = membersGuardRef.current.next();
      setMembersLoading(true);
      setMembersError(null);
      setConflictBanner(null);
      setSaveBanner(null);
      const res = await listProjectMembers(projectId, signal);
      if (!membersGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      setMembersLoading(false);
      if (res.kind === 'unauthorized') {
        onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
        return;
      }
      if (res.ok && res.data) {
        setMembersVersion(res.data.members_version);
        setDraftMembers(
          res.data.items.map((item: ProjectMemberItem) => ({
            user_id: item.user_id,
            username: item.username,
            display_name: item.display_name,
            role_id: item.role_id,
          })),
        );
      } else {
        setMembersError({
          code: res.code,
          message: res.message,
          requestId: res.requestId,
          isForbidden: res.kind === 'forbidden',
        });
      }
    },
    [onUnauthorized],
  );

  useEffect(() => {
    void loadRolesAndUsers();
  }, [loadRolesAndUsers]);

  useEffect(() => {
    if (!adminFlag) {
      return;
    }
    const controller = new AbortController();
    void fetchPlatformCredential(controller.signal).then((res) => {
      if (
        !controller.signal.aborted &&
        res.ok &&
        res.data &&
        typeof res.data.bound === 'boolean'
      ) {
        setPlatformCred(res.data);
      }
    });
    return () => controller.abort();
  }, [adminFlag]);

  useEffect(() => {
    void loadProjectMembers(selectedProjectId);
  }, [loadProjectMembers, selectedProjectId]);

  const assignableRoles = useMemo(() => {
    const actorPerms = new Set(session?.user?.permissions ?? []);
    return roles.filter((role) => {
      if (!role.enabled) {
        return false;
      }
      if (adminFlag) {
        return true;
      }
      return (
        !role.permissions.includes('admin:platform') &&
        role.permissions.every((p) => actorPerms.has(p))
      );
    });
  }, [adminFlag, roles, session]);

  const handleToggleRoleEnabled = async (role: RoleItem) => {
    const res = await updateRole(role.role_id, {
      enabled: !role.enabled,
      expected_version: role.version,
    });
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok) {
      await loadRolesAndUsers();
      setSaveBanner({
        kind: 'ok',
        text: `角色 ${role.name} 状态已更新`,
      });
    } else {
      setSaveBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
    }
  };

  const handleCreateRole = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setRoleModalError(null);
    const res = await createRole({
      id: roleIdInput,
      name: roleNameInput,
      description: roleDescInput,
      permissions: rolePermsInput,
    });
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok) {
      setRoleModalOpen(false);
      setRoleIdInput('');
      setRoleNameInput('');
      setRoleDescInput('');
      setRolePermsInput(['ask:chat', 'personal:workspace']);
      await loadRolesAndUsers();
      return;
    }
    setRoleModalError(
      `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
    );
  };

  const handleAddDraftMember = () => {
    if (!addUserId) {
      return;
    }
    const targetUser = users.find((u) => u.user_id === addUserId);
    if (!targetUser) {
      return;
    }
    if (draftMembers.some((m) => m.user_id === addUserId)) {
      return;
    }
    setDraftMembers((prev) => [
      ...prev,
      {
        user_id: targetUser.user_id,
        username: targetUser.username,
        display_name: targetUser.display_name,
        role_id: addRoleId,
      },
    ]);
    setAddUserId('');
  };

  const approvalUsers = useMemo(
    () => users.filter((u) =>
      u.status === 'pending' || (adminFlag && u.auth_method === 'dingtalk' && u.status === 'disabled'),
    ),
    [adminFlag, users],
  );

  const manageableActiveUsers = useMemo(
    () =>
      users.filter(
        (u) =>
          u.status === 'active' &&
          u.user_id !== session?.user?.user_id &&
          (adminFlag || u.role_id !== 'admin'),
      ),
    [adminFlag, session?.user?.user_id, users],
  );

  const getApprovalDraft = (u: IamUserItem) => {
    const existing = approvalDrafts[u.user_id];
    if (existing && existing.status === u.status && existing.updatedAt === u.updated_at_utc) {
      return existing;
    }
    const defaultRole = assignableRoles.some((r) => r.role_id === 'user')
      ? 'user'
      : u.status === 'disabled' ? '' : (assignableRoles[0]?.role_id ?? 'user');
    return {
      status: u.status,
      updatedAt: u.updated_at_utc,
      roleId: defaultRole,
      projectIds: u.status === 'pending' && selectedProjectId ? [selectedProjectId] : [],
    };
  };

  const handleApprovePendingUser = async (u: IamUserItem) => {
    const draft = getApprovalDraft(u);
    setGrantBusyUserId(u.user_id);
    setSaveBanner(null);
    const res = await grantUserAccess({
      user_id: u.user_id,
      role_id: draft.roleId,
      authorized_projects: draft.projectIds,
      status: 'active',
    });
    setGrantBusyUserId(null);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data) {
      setApprovalDrafts((prev) => {
        const next = { ...prev };
        delete next[u.user_id];
        return next;
      });
      setSaveBanner({
        kind: 'ok',
        text: `已批准 ${u.display_name} 准入（角色：${res.data.role_name}，项目数：${res.data.authorized_projects.length}）。`,
      });
      await Promise.all([
        loadRolesAndUsers(),
        selectedProjectId ? loadProjectMembers(selectedProjectId) : Promise.resolve(),
      ]);
      return;
    }
    setSaveBanner({
      kind: 'error',
      text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
    });
  };

  const handleRevokeUserAccess = async (u: IamUserItem) => {
    setGrantBusyUserId(u.user_id);
    setSaveBanner(null);
    const res = await grantUserAccess({
      user_id: u.user_id,
      role_id: u.role_id,
      authorized_projects: [],
      status: 'disabled',
    });
    setGrantBusyUserId(null);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok) {
      setSaveBanner({
        kind: 'ok',
        text: `已撤销 ${u.display_name} 的平台准入并注销其历史会话。`,
      });
      await Promise.all([
        loadRolesAndUsers(),
        selectedProjectId ? loadProjectMembers(selectedProjectId) : Promise.resolve(),
      ]);
      return;
    }
    setSaveBanner({
      kind: 'error',
      text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
    });
  };

  const handleSavePlatformSk = async (e: FormEvent) => {
    e.preventDefault();
    if (!platformSkInput.trim()) {
      return;
    }
    setCredAdminBusy(true);
    const res = await bindPlatformCredential({ api_key: platformSkInput });
    setCredAdminBusy(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data) {
      setPlatformSkInput('');
      setPlatformCred(res.data);
      setSaveBanner({
        kind: 'ok',
        text: `平台级 LLM SK 已更新（${res.data.masked_key ?? '••••'}）。`,
      });
      return;
    }
    setSaveBanner({
      kind: 'error',
      text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
    });
  };

  const handleUnbindPlatformSk = async () => {
    setCredAdminBusy(true);
    const res = await unbindPlatformCredential();
    setCredAdminBusy(false);
    if (res.ok && res.data) {
      setPlatformCred(res.data);
      setSaveBanner({ kind: 'ok', text: '平台级 LLM SK 已解绑。' });
    }
  };

  const handleRotateKeks = async () => {
    setCredAdminBusy(true);
    const res = await rotateCredentialsKek({});
    setCredAdminBusy(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data) {
      setRotationResult(res.data);
      setSaveBanner({
        kind: 'ok',
        text: `密钥轮换执行完成：状态 ${res.data.status}，已校验 ${res.data.verified_count}/${res.data.total_count}。`,
      });
      return;
    }
    setSaveBanner({
      kind: 'error',
      text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
    });
  };

  const handleSaveMembers = async () => {
    if (!selectedProjectId) {
      return;
    }
    setSavingMembers(true);
    setConflictBanner(null);
    setSaveBanner(null);
    const res = await updateProjectMembers(selectedProjectId, {
      expected_version: membersVersion,
      members: draftMembers.map((m) => ({ user_id: m.user_id, role_id: m.role_id })),
    });
    setSavingMembers(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data) {
      setMembersVersion(res.data.members_version);
      setDraftMembers(
        res.data.items.map((item) => ({
          user_id: item.user_id,
          username: item.username,
          display_name: item.display_name,
          role_id: item.role_id,
        })),
      );
      setSaveBanner({
        kind: 'ok',
        text: `项目 ${selectedProjectId} 成员已保存（版本 v${res.data.members_version}）`,
      });
      return;
    }
    if (res.httpStatus === 409 && res.code === 'CONFLICT') {
      const serverData = res.data as { current_version?: number } | null;
      setConflictBanner({
        message: res.message,
        requestId: res.requestId,
        currentVersion:
          typeof serverData?.current_version === 'number' ? serverData.current_version : null,
      });
      return;
    }
    setSaveBanner({
      kind: 'error',
      text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
    });
  };

  return (
    <div data-testid="rbac-management-panel" className="space-y-5">
      {saveBanner && (
        <div
          data-testid="rbac-action-banner"
          role={saveBanner.kind === 'error' ? 'alert' : 'status'}
          className={`rounded-xl border px-3.5 py-2.5 text-[13px] ${
            saveBanner.kind === 'error'
              ? 'border-red-500/30 bg-red-500/10 text-red-900 dark:text-red-200'
              : 'border-[var(--accent)]/40 bg-[var(--tint)] text-[var(--ink)]'
          }`}
        >
          {saveBanner.text}
        </div>
      )}

      {/* Section 1: Project Members with Optimistic Concurrency */}
      <section
        data-testid="project-members-section"
        className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Users className="h-4 w-4 text-[var(--accent)]" />
            <div>
              <h2 className="text-[16px] font-semibold">项目成员与准入授权</h2>
              <p className="text-[12px] text-[var(--muted)]">
                仅展示您有权管理的项目；保存时携带乐观锁版本以防止并发覆盖。
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <label htmlFor="rbac-project-select" className="text-[12px] text-[var(--muted)]">
              目标项目
            </label>
            <select
              id="rbac-project-select"
              data-testid="rbac-project-select"
              value={selectedProjectId}
              onChange={(e) => setSelectedProjectId(e.target.value)}
              className="rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[13px]"
            >
              {manageableProjects.length === 0 ? (
                <option value="">无获授权管理项目</option>
              ) : (
                manageableProjects.map((p) => (
                  <option key={p.project_id} value={p.project_id}>
                    {p.project_id} · {p.name}
                  </option>
                ))
              )}
            </select>
            {selectedProjectId && (
              <span
                data-testid="members-version-badge"
                className="rounded-full bg-[var(--tint2)] px-2.5 py-1 font-mono text-[11px]"
              >
                v{membersVersion}
              </span>
            )}
          </div>
        </div>

        {conflictBanner && (
          <div
            data-testid="members-conflict-banner"
            role="alert"
            className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-[13px] text-amber-900 dark:text-amber-200"
          >
            <div>
              <div className="font-semibold">
                并发编辑冲突：服务端成员版本已更新
                {conflictBanner.currentVersion ? `至 v${conflictBanner.currentVersion}` : ''}
                ，已保留您当前的未保存草稿。
              </div>
              {conflictBanner.requestId && (
                <div className="mt-0.5 font-mono text-[11px]">
                  request_id: {conflictBanner.requestId}
                </div>
              )}
            </div>
            <button
              type="button"
              data-testid="btn-reload-latest-members"
              onClick={() => void loadProjectMembers(selectedProjectId)}
              className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px] font-medium text-[var(--ink)] hover:bg-[var(--hover)]"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              <span>重新加载最新成员名单</span>
            </button>
          </div>
        )}

        {!selectedProjectId ? (
          <RequestStateView
            state={{
              kind: 'empty',
              title: '暂无可管理的就绪项目',
              description: '当前账号在任何活跃项目下都没有成员管理权限，或尚未创建活跃项目。',
            }}
          />
        ) : membersLoading ? (
          <RequestStateView state={{ kind: 'loading', label: '正在加载项目成员…' }} />
        ) : membersError ? (
          <RequestStateView
            state={
              membersError.isForbidden
                ? {
                    kind: 'forbidden',
                    code: membersError.code,
                    message: membersError.message,
                    requestId: membersError.requestId,
                  }
                : {
                    kind: 'error',
                    code: membersError.code,
                    message: membersError.message,
                    requestId: membersError.requestId,
                    onRetry: () => void loadProjectMembers(selectedProjectId),
                  }
            }
          />
        ) : (
          <div className="space-y-3">
            <div className="flex flex-wrap items-end gap-2 rounded-xl border border-[var(--line)] bg-[var(--rail)] p-3">
              <div className="min-w-[180px] flex-1">
                <label htmlFor="add-member-user" className="block text-[12px] text-[var(--muted)]">
                  添加成员
                </label>
                <select
                  id="add-member-user"
                  data-testid="select-add-member-user"
                  value={addUserId}
                  onChange={(e) => setAddUserId(e.target.value)}
                  className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[13px]"
                >
                  <option value="">选择用户…</option>
                  {users
                    .filter(
                      (u) =>
                        u.status !== 'disabled' && !draftMembers.some((d) => d.user_id === u.user_id),
                    )
                    .map((u) => (
                      <option key={u.user_id} value={u.user_id}>
                        {u.display_name} (@{u.username})
                      </option>
                    ))}
                </select>
              </div>
              <div className="min-w-[150px]">
                <label htmlFor="add-member-role" className="block text-[12px] text-[var(--muted)]">
                  项目内角色
                </label>
                <select
                  id="add-member-role"
                  data-testid="select-add-member-role"
                  value={addRoleId}
                  onChange={(e) => setAddRoleId(e.target.value)}
                  className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[13px]"
                >
                  {assignableRoles.map((r) => (
                    <option key={r.role_id} value={r.role_id}>
                      {r.name} ({r.role_id})
                    </option>
                  ))}
                </select>
              </div>
              <button
                type="button"
                data-testid="btn-add-member-draft"
                onClick={handleAddDraftMember}
                disabled={!addUserId}
                className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)] disabled:opacity-50"
              >
                <UserPlus className="h-3.5 w-3.5" />
                <span>加入草稿</span>
              </button>
            </div>

            <div className="space-y-2" data-testid="members-draft-list">
              {draftMembers.length === 0 ? (
                <p className="text-[13px] text-[var(--muted)]">当前项目暂无成员记录。</p>
              ) : (
                draftMembers.map((member) => {
                  const isProtectedHigherRole =
                    !adminFlag && !assignableRoles.some((r) => r.role_id === member.role_id);
                  return (
                    <div
                      key={member.user_id}
                      data-testid={`member-row-${member.user_id}`}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2"
                    >
                      <div className="min-w-0">
                        <span className="font-medium text-[13px]">{member.display_name}</span>
                        <span className="ml-2 font-mono text-[12px] text-[var(--muted)]">
                          @{member.username}
                        </span>
                      </div>
                      <div className="flex items-center gap-2">
                        {isProtectedHigherRole ? (
                          <span
                            data-testid={`member-protected-${member.user_id}`}
                            className="inline-flex items-center gap-1 rounded-lg border border-[var(--line)] bg-[var(--rail)] px-2.5 py-1 text-[12px] text-[var(--muted)]"
                          >
                            <Lock className="h-3 w-3" />
                            <span>{member.role_id}（不可降权/移除）</span>
                          </span>
                        ) : (
                          <>
                            <select
                              aria-label={`${member.display_name} 角色`}
                              data-testid={`member-role-select-${member.user_id}`}
                              value={member.role_id}
                              onChange={(e) => {
                                const nextRole = e.target.value;
                                setDraftMembers((prev) =>
                                  prev.map((row) =>
                                    row.user_id === member.user_id
                                      ? { ...row, role_id: nextRole }
                                      : row,
                                  ),
                                );
                              }}
                              className="rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2 py-1 text-[12px]"
                            >
                              {assignableRoles.map((r) => (
                                <option key={r.role_id} value={r.role_id}>
                                  {r.name}
                                </option>
                              ))}
                            </select>
                            <button
                              type="button"
                              data-testid={`btn-remove-member-${member.user_id}`}
                              onClick={() =>
                                setDraftMembers((prev) =>
                                  prev.filter((row) => row.user_id !== member.user_id),
                                )
                              }
                              aria-label={`移除 ${member.display_name}`}
                              className="rounded-lg p-1.5 text-[var(--muted)] hover:bg-red-500/10 hover:text-red-700"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </>
                        )}
                      </div>
                    </div>
                  );
                })
              )}
            </div>

            <div className="flex justify-end">
              <button
                type="button"
                data-testid="btn-save-project-members"
                disabled={savingMembers}
                onClick={() => void handleSaveMembers()}
                className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-4 py-2 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
              >
                <Save className="h-3.5 w-3.5" />
                <span>{savingMembers ? '保存中…' : '保存成员变更'}</span>
              </button>
            </div>
          </div>
        )}
      </section>

      {/* Section 2: DingTalk Pending Admissions & Revocation */}
      <section
        data-testid="pending-admissions-section"
        className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
      >
        <div className="flex items-center gap-2">
          <Clock className="h-4 w-4 text-[var(--accent)]" />
          <div>
            <h2 className="text-[16px] font-semibold">钉钉准入审批与账号撤权</h2>
            <p className="text-[12px] text-[var(--muted)]">
              首次钉钉登录成员默认处于待准入状态；批准时指定平台角色与授权项目，撤销准入将即时注销其历史会话。
              {adminFlag && '重新批准时请重新选择角色和项目，成员须重新登录。'}
            </p>
          </div>
        </div>

        {approvalUsers.length === 0 ? (
          <div
            data-testid="pending-admissions-empty"
            className="rounded-xl border border-dashed border-[var(--line)] px-4 py-4 text-[13px] text-[var(--muted)]"
          >
            当前没有需要审批的钉钉成员。
          </div>
        ) : (
          <div className="space-y-3">
            {approvalUsers.map((u) => {
              const revoked = u.status === 'disabled';
              const draft = getApprovalDraft(u);
              const busy = grantBusyUserId === u.user_id;
              return (
                <div
                  key={u.user_id}
                  data-testid={`pending-user-row-${u.user_id}`}
                  className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <span className="font-medium text-[14px]">{u.display_name}</span>
                      <span className="ml-2 font-mono text-[12px] text-[var(--muted)]">
                        @{u.username}
                      </span>
                      {u.dingtalk_corp_id && (
                        <span className="ml-2 rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--muted)]">
                          corp: {u.dingtalk_corp_id}
                        </span>
                      )}
                    </div>
                    <span className="rounded-full bg-amber-500/15 px-2.5 py-0.5 text-[11px] font-medium text-amber-800 dark:text-amber-200">
                      {revoked ? '已撤销' : '待准入'}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-3">
                    <label className="text-[12px]">
                      <span className="text-[var(--muted)]">授予角色：</span>
                      <select
                        data-testid={`select-approve-role-${u.user_id}`}
                        value={draft.roleId}
                        onChange={(e) => {
                          const nextRoleId = e.target.value;
                          setApprovalDrafts((prev) => ({
                            ...prev,
                            [u.user_id]: { ...draft, roleId: nextRoleId },
                          }));
                        }}
                        className="ml-1 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 text-[12px]"
                      >
                        {!draft.roleId && <option value="" disabled>请选择角色</option>}
                        {assignableRoles.map((r) => (
                          <option key={r.role_id} value={r.role_id}>
                            {r.name} ({r.role_id})
                          </option>
                        ))}
                      </select>
                    </label>

                    <div className="flex flex-wrap items-center gap-2 text-[12px]">
                      <span className="text-[var(--muted)]">授权项目：</span>
                      {manageableProjects.map((proj) => {
                        const checked = draft.projectIds.includes(proj.project_id);
                        return (
                          <label
                            key={proj.project_id}
                            className="inline-flex items-center gap-1 rounded-md border border-[var(--line)] bg-[var(--sheet)] px-2 py-1"
                          >
                            <input
                              type="checkbox"
                              data-testid={`checkbox-approve-project-${u.user_id}-${proj.project_id}`}
                              checked={checked}
                              onChange={() => {
                                const nextIds = checked
                                  ? draft.projectIds.filter((id) => id !== proj.project_id)
                                  : [...draft.projectIds, proj.project_id];
                                setApprovalDrafts((prev) => ({
                                  ...prev,
                                  [u.user_id]: { ...draft, projectIds: nextIds },
                                }));
                              }}
                            />
                            <span className="font-mono text-[11px]">{proj.project_id}</span>
                          </label>
                        );
                      })}
                    </div>

                    <button
                      type="button"
                      disabled={busy || !draft.roleId}
                      data-testid={`btn-approve-user-${u.user_id}`}
                      onClick={() => void handleApprovePendingUser(u)}
                      className="ml-auto inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
                    >
                      <CheckCircle2 className="h-3.5 w-3.5" />
                      <span>{busy ? '处理中…' : revoked ? '重新批准准入' : '批准准入'}</span>
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}

        {manageableActiveUsers.length > 0 && (
          <div className="space-y-2 border-t border-[var(--line)] pt-3">
            <div className="text-[12px] font-medium text-[var(--muted)]">已准入活跃账号</div>
            <div className="divide-y divide-[var(--line)] rounded-xl border border-[var(--line)] bg-[var(--paper)]">
              {manageableActiveUsers.map((u) => (
                <div
                  key={u.user_id}
                  data-testid={`active-user-row-${u.user_id}`}
                  className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-[13px]"
                >
                  <div>
                    <span className="font-medium">{u.display_name}</span>
                    <span className="ml-2 font-mono text-[12px] text-[var(--muted)]">
                      @{u.username} · {u.role_name} · 项目：{u.authorized_projects.join(', ') || '无'}
                    </span>
                  </div>
                  <button
                    type="button"
                    disabled={grantBusyUserId === u.user_id}
                    data-testid={`btn-revoke-user-${u.user_id}`}
                    onClick={() => void handleRevokeUserAccess(u)}
                    className="inline-flex items-center gap-1 rounded-[9px] border border-red-500/35 px-2.5 py-1 text-[12px] text-red-700 hover:bg-red-500/10 dark:text-red-300"
                  >
                    <UserX className="h-3.5 w-3.5" />
                    <span>撤销准入</span>
                  </button>
                </div>
              ))}
            </div>
          </div>
        )}
      </section>

      {/* Section 3: Platform Role & 9-Permission Catalog */}
      <section
        data-testid="roles-catalog-section"
        className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Shield className="h-4 w-4 text-[var(--accent)]" />
            <div>
              <h2 className="text-[16px] font-semibold">角色与九项标准权限矩阵</h2>
              <p className="text-[12px] text-[var(--muted)]">
                {adminFlag
                  ? '平台管理员可创建自定义角色与调整权限，内置 admin 角色受最后管理员保护。'
                  : '当前为项目级授权只读视图；平台角色编辑仅对平台管理员开放。'}
              </p>
            </div>
          </div>

          {adminFlag && (
            <button
              type="button"
              data-testid="btn-open-create-role"
              onClick={() => {
                setRoleModalError(null);
                setRoleModalOpen(true);
              }}
              className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新建自定义角色</span>
            </button>
          )}
        </div>

        {rolesLoading ? (
          <RequestStateView state={{ kind: 'loading', label: '正在加载角色矩阵…' }} />
        ) : rolesError ? (
          <p className="text-[13px] text-red-700 dark:text-red-300">{rolesError}</p>
        ) : (
          <div className="grid gap-3 md:grid-cols-2">
            {roles.map((role) => (
              <div
                key={role.role_id}
                data-testid={`role-card-${role.role_id}`}
                className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3.5"
              >
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-semibold text-[14px]">{role.name}</span>
                      <span className="rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono text-[11px]">
                        {role.role_id}
                      </span>
                      {role.role_id === 'admin' && (
                        <span className="inline-flex items-center gap-1 rounded bg-[var(--tint)] px-1.5 py-0.5 text-[11px] text-[var(--accent)]">
                          <Lock className="h-3 w-3" />
                          受保护
                        </span>
                      )}
                    </div>
                    <p className="mt-1 text-[12px] text-[var(--muted)]">{role.description}</p>
                  </div>
                  {adminFlag && !role.is_builtin && (
                    <button
                      type="button"
                      onClick={() => void handleToggleRoleEnabled(role)}
                      className="rounded-lg border border-[var(--line)] px-2 py-1 text-[11px] hover:bg-[var(--hover)]"
                    >
                      {role.enabled ? '停用' : '启用'}
                    </button>
                  )}
                </div>

                <div className="mt-2.5 flex flex-wrap gap-1.5">
                  {role.permissions.map((perm) => (
                    <span
                      key={perm}
                      className="rounded-md border border-[var(--line)] bg-[var(--sheet)] px-2 py-0.5 font-mono text-[11px]"
                    >
                      {perm}
                    </span>
                  ))}
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      {adminFlag && (
        <section
          data-testid="platform-credentials-section"
          className="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-[16px] font-semibold">平台级模型凭据与主密钥轮换</h2>
              <p className="text-[12px] text-[var(--muted)]">
                Platform LLM SK 仅供 A 区后台任务与蒸馏使用，不向个人问数回退；轮换时按主键顺序重加密并逐条回读验真。
              </p>
            </div>
            <button
              type="button"
              data-testid="btn-rotate-keks"
              disabled={credAdminBusy}
              onClick={() => void handleRotateKeks()}
              className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)]"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              <span>执行主密钥轮换</span>
            </button>
          </div>

          <form
            onSubmit={(e) => void handleSavePlatformSk(e)}
            className="flex flex-wrap items-center gap-2"
          >
            <input
              type="password"
              autoComplete="off"
              data-testid="input-platform-sk"
              value={platformSkInput}
              onChange={(e) => setPlatformSkInput(e.target.value)}
              placeholder={
                platformCred?.bound
                  ? `已绑定 (${platformCred.masked_key ?? '••••'}) · 输入新密钥替换`
                  : '输入平台后台 LLM SK'
              }
              className="min-w-[240px] flex-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
            />
            <button
              type="submit"
              disabled={credAdminBusy || !platformSkInput.trim()}
              data-testid="btn-save-platform-sk"
              className="rounded-[9px] bg-[var(--primary)] px-3.5 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-50"
            >
              {platformCred?.bound ? '替换平台 SK' : '绑定平台 SK'}
            </button>
            {platformCred?.bound && (
              <button
                type="button"
                disabled={credAdminBusy}
                data-testid="btn-unbind-platform-sk"
                onClick={() => void handleUnbindPlatformSk()}
                className="rounded-[9px] border border-red-500/35 px-3 py-1.5 text-[12px] text-red-700 hover:bg-red-500/10 dark:text-red-300"
              >
                解绑
              </button>
            )}
          </form>

          {rotationResult && (
            <div
              data-testid="rotation-run-summary"
              className="rounded-xl bg-[var(--rail)] px-3 py-2 font-mono text-[12px] text-[var(--muted)]"
            >
              run_id={rotationResult.run_id} · status={rotationResult.status} · verified=
              {rotationResult.verified_count}/{rotationResult.total_count}
            </div>
          )}
        </section>
      )}

      <AccessibleModal
        open={roleModalOpen}
        title="新建自定义角色"
        description="从九项标准权限码中选择该角色可持有的权限范围。"
        onClose={() => setRoleModalOpen(false)}
      >
        <form onSubmit={(e) => void handleCreateRole(e)} className="space-y-3">
          {roleModalError && (
            <div
              role="alert"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {roleModalError}
            </div>
          )}
          <div>
            <label htmlFor="create-role-id" className="block text-[13px] font-medium">
              角色标识
            </label>
            <input
              id="create-role-id"
              type="text"
              required
              value={roleIdInput}
              onChange={(e) => setRoleIdInput(e.target.value)}
              placeholder="例如 domain_reviewer"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[13px]"
            />
          </div>
          <div>
            <label htmlFor="create-role-name" className="block text-[13px] font-medium">
              角色名称
            </label>
            <input
              id="create-role-name"
              type="text"
              required
              value={roleNameInput}
              onChange={(e) => setRoleNameInput(e.target.value)}
              placeholder="例如 领域语义审校员"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px]"
            />
          </div>
          <div>
            <span className="block text-[13px] font-medium">权限码集合（九项标准全集）</span>
            <div className="mt-1.5 grid max-h-52 gap-1.5 overflow-y-auto rounded-xl border border-[var(--line)] bg-[var(--rail)] p-2.5">
              {catalog.map((item) => {
                const checked = rolePermsInput.includes(item.code);
                return (
                  <label key={item.code} className="flex items-start gap-2 text-[12px]">
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => {
                        setRolePermsInput((prev) =>
                          prev.includes(item.code)
                            ? prev.filter((p) => p !== item.code)
                            : [...prev, item.code],
                        );
                      }}
                      className="mt-0.5"
                    />
                    <span>
                      <span className="font-mono font-semibold">{item.code}</span> · {item.label}
                    </span>
                  </label>
                );
              })}
            </div>
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={() => setRoleModalOpen(false)}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
            >
              取消
            </button>
            <button
              type="submit"
              data-testid="btn-submit-create-role"
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white"
            >
              创建角色
            </button>
          </div>
        </form>
      </AccessibleModal>
    </div>
  );
}
