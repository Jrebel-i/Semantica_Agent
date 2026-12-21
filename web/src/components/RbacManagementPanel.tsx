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
import { operationFailure } from './operationLabels';
import { GrantConfirmation, type GrantReview } from './GrantConfirmation';
import { useDraftDismissal } from './useDraftDismissal';
import { useUnsavedChanges } from './UnsavedChanges';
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

export function RbacManagementPanel(props: RbacManagementPanelProps) {
  const {session, projects} = props;
  const admin = isPlatformAdmin(session);
  const scope = projects.filter(p => p.status === 'active' && (admin || getEffectivePermissions(session, p.project_id).includes('iam:grant_users')));
  if (!admin && (!scope.length || !session?.user.permissions.includes('iam:grant_users'))) return <p>暂无可管理的项目。</p>;
  return <Directory key={JSON.stringify([session?.user.user_id,session?.session_id,admin,scope.map(p=>p.project_id).sort()])}
    {...props} projects={scope}/>;
}

function Directory({
  session,
  projects: manageableProjects,
  initialProjectId,
  onUnauthorized,
}: RbacManagementPanelProps) {
  const adminFlag = isPlatformAdmin(session);

  const [selectedProjectId, setSelectedProjectId] = useState<string>(() => {
    if (initialProjectId && manageableProjects.some((p) => p.project_id === initialProjectId)) {
      return initialProjectId;
    }
    return manageableProjects[0]?.project_id ?? '';
  });

  const [roles, setRoles] = useState<RoleItem[]>([]);
  const [catalog, setCatalog] = useState<PermissionCatalogItem[]>([]);
  const [rolesLoading, setRolesLoading] = useState(true);
  const [rolesError, setRolesError] = useState<string | null>(null);

  const [users, setUsers] = useState<IamUserItem[]>([]);
  const [membersVersion, setMembersVersion] = useState<number>(1);
  const [draftMembers, setDraftMembers] = useState<MemberDraftRow[]>([]);
  const [membersLoading, setMembersLoading] = useState(!!selectedProjectId);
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

  const [review, setReview] = useState<GrantReview | null>(null);
  const [editingUser, setEditingUser] = useState('');
  const [savedMembers, setSavedMembers] = useState<MemberDraftRow[]>([]);
  const [denied, setDenied] = useState('');
  const alive = useRef(true);
  const deny = useCallback((res: {httpStatus: number; requestId: string | null}) => {
    if (!alive.current) return true;
    if (![401,403].includes(res.httpStatus)) return false;
    alive.current = false;
    rolesGuardRef.current.abort();
    membersGuardRef.current.abort();
    setDenied(`成员管理权限已失效。${res.requestId ? ' request_id: ' + res.requestId : ''}`);
    if (res.httpStatus === 401) onUnauthorized?.({code:'AUTH_TOKEN_EXPIRED', message:'请重新登录',requestId:res.requestId});
    return true;
  }, [onUnauthorized]);
  useEffect(() => {
    alive.current = true;
    const roles = rolesGuardRef.current, members = membersGuardRef.current;
    return () => { alive.current = false; roles.abort(); members.abort(); };
  }, []);
  const dirty = !denied && (!!addUserId || draftMembers.length !== savedMembers.length || draftMembers.some((row,i) =>
    row.user_id !== savedMembers[i]?.user_id || row.role_id !== savedMembers[i]?.role_id));
  const target = useRef('');
  const memberExit = useDraftDismissal(dirty, savingMembers, () => {
    setDraftMembers([]);
    setSavedMembers([]);
    setMembersLoading(true);
    if (target.current === selectedProjectId) void loadProjectMembers(selectedProjectId);
    else setSelectedProjectId(target.current);
    setAddUserId('');
  });
  const roleExit = useDraftDismissal(!denied && roleModalOpen && !!(roleIdInput || roleNameInput || roleDescInput || rolePermsInput.join() !== 'ask:chat,personal:workspace'), false, () => {
    setRoleModalOpen(false); setRoleIdInput(''); setRoleNameInput(''); setRoleDescInput('');
    setRolePermsInput(['ask:chat','personal:workspace']);
  });
  useUnsavedChanges(!denied && (!!platformSkInput || !!Object.keys(approvalDrafts).length));

  const loadRolesAndUsers = useCallback(async () => {
    if (!alive.current) return;
    const { generation, signal } = rolesGuardRef.current.next();
    setRolesLoading(true);
    setRolesError(null);
    const checked = async <T extends {httpStatus:number;requestId:string|null}>(request:Promise<T>) => {
      const res = await request;
      if (!signal.aborted) deny(res);
      return res;
    };
    const [rolesRes, usersRes] = await Promise.all([checked(listRoles(signal)), checked(listAllUsers(signal))]);
    if (!rolesGuardRef.current.isCurrent(generation) || rolesRes.aborted || usersRes.aborted) {
      return;
    }
    setRolesLoading(false);
    if (rolesRes.ok && rolesRes.data) {
      setRoles(rolesRes.data.items);
      setCatalog(rolesRes.data.permission_catalog);
    } else {
      setRolesError(operationFailure(rolesRes));
    }
    if (usersRes.ok && usersRes.data) {
      setUsers(usersRes.data.items);
    } else {
      setRolesError(operationFailure(usersRes));
    }
  }, [deny]);

  const loadProjectMembers = useCallback(
    async (projectId: string) => {
      if (!projectId) {
        setDraftMembers([]);
        setMembersError(null);
        setConflictBanner(null);
        return;
      }
      if (!alive.current) return;
      const { generation, signal } = membersGuardRef.current.next();
      setMembersLoading(true);
      setMembersError(null);
      setConflictBanner(null);
      setSaveBanner(null);
      const res = await listProjectMembers(projectId, signal);
      if (!membersGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      if (deny(res)) return;
      setMembersLoading(false);
      if (res.ok && res.data?.project_id === projectId && Array.isArray(res.data.items)) {
        setMembersVersion(res.data.members_version);
        const rows = res.data.items.map((item: ProjectMemberItem) => ({
            user_id: item.user_id,
            username: item.username,
            display_name: item.display_name,
            role_id: item.role_id,
          }));
        setDraftMembers(rows);
        setSavedMembers(rows);
      } else {
        setMembersError({
          code: res.code,
          message: '无法核对当前项目成员，请重新加载。',
          requestId: res.requestId,
          isForbidden: res.kind === 'forbidden',
        });
      }
    },
    [deny],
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
        !controller.signal.aborted && !deny(res) &&
        res.ok &&
        res.data &&
        typeof res.data.bound === 'boolean'
      ) {
        setPlatformCred(res.data);
      }
    });
    return () => controller.abort();
  }, [adminFlag,deny]);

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
    if (deny(res)) return;
    if (res.ok) {
      await loadRolesAndUsers();
      setSaveBanner({
        kind: 'ok',
        text: `角色 ${role.name} 状态已更新`,
      });
    } else {
      setSaveBanner({
        kind: 'error',
        text: operationFailure(res),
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
    if (deny(res)) return;
    if (res.ok) {
      setRoleModalOpen(false);
      setRoleIdInput('');
      setRoleNameInput('');
      setRoleDescInput('');
      setRolePermsInput(['ask:chat', 'personal:workspace']);
      await loadRolesAndUsers();
      return;
    }
    setRoleModalError(operationFailure(res));
  };

  const handleAddDraftMember = () => {
    if (!addUserId) {
      return;
    }
    const targetUser = users.find((u) => u.user_id === addUserId);
    if (targetUser?.status !== 'active' || !assignableRoles.some(role=>role.role_id===addRoleId)) {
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
    () => users.filter(u => u.auth_method === 'dingtalk' &&
      (u.status === 'pending' || (adminFlag && (u.status === 'disabled' || u.user_id === editingUser)))),
    [adminFlag, editingUser, users],
  );

  const manageableActiveUsers = useMemo(
    () =>
      users.filter(
        (u) =>
          u.status === 'active' && u.auth_method === 'dingtalk' &&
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
    const defaultRole = u.status === 'disabled' ? '' : u.status === 'active' ? u.role_id : 'user';
    return {
      status: u.status,
      updatedAt: u.updated_at_utc,
      roleId: defaultRole,
      projectIds: u.status === 'active' ? u.authorized_projects.filter(id => manageableProjects.some(p => p.project_id === id)) :
        u.status === 'pending' && selectedProjectId ? [selectedProjectId] : [],
    };
  };

  const saveGrant = async (expected:Record<string,string>) => {
    if (!review || (!adminFlag && review.user.status !== 'pending') || dirty || grantBusyUserId) return;
    const {user:u, roleId, projectIds, revoke} = review;
    setGrantBusyUserId(u.user_id);
    setSaveBanner(null);
    const res = await grantUserAccess({
      user_id: u.user_id,
      role_id: roleId,
      authorized_projects: projectIds,
      expected_memberships: expected,
      expected_status: u.status==='pending' ? 'pending' : u.status==='disabled' ? 'disabled' : 'active',
      expected_role_id: u.role_id,
      status: revoke ? 'disabled' : 'active',
    });
    if (deny(res)) return;
    setReview(null);
    if(res.httpStatus===409 && res.code==='GRANT_CONFLICT') {
      await Promise.all([loadRolesAndUsers(),loadProjectMembers(selectedProjectId)]);
      setGrantBusyUserId(null);
      setSaveBanner({kind:'error',text:'成员当前授权范围已变化，请刷新后重新确认。'+(res.requestId?' request_id: '+res.requestId:'')});
      return;
    }
    const result = res.data;
    if (res.ok && result?.user_id === u.user_id && result.role_id === roleId && result.status === (revoke ? 'disabled' : 'active') &&
        result.authorized_projects.length === projectIds.length && projectIds.every(id=>result.authorized_projects.includes(id))) {
      setEditingUser('');
      setApprovalDrafts((prev) => {
        const next = { ...prev };
        delete next[u.user_id];
        return next;
      });
      setUsers(prev => prev.map(row => row.user_id === u.user_id ? result : row));
      await Promise.all([loadRolesAndUsers(), loadProjectMembers(selectedProjectId)]);
      setGrantBusyUserId(null);
      setSaveBanner({kind:'ok', text:revoke ? `已撤销 ${u.display_name} 的准入，旧会话已失效。` :
        `${u.display_name} 的授权已更新（${result.role_name}），请重新登录。`});
      return;
    }
    setGrantBusyUserId(null);
    setSaveBanner({kind:'error', text:`授权结果暂不可用，请刷新核对。${res.requestId ? ' request_id: '+res.requestId : ''}`});
  };

  const handleSavePlatformSk = async (e: FormEvent) => {
    e.preventDefault();
    if (!platformSkInput.trim()) {
      return;
    }
    setCredAdminBusy(true);
    const res = await bindPlatformCredential({ api_key: platformSkInput });
    setCredAdminBusy(false);
    if (deny(res)) return;
    if (res.ok && res.data) {
      setPlatformSkInput('');
      setPlatformCred(res.data);
      setSaveBanner({
        kind: 'ok',
        text: '平台后台模型密钥已更新。',
      });
      return;
    }
    setSaveBanner({
      kind: 'error',
      text: `密钥未能保存，请核对输入。request_id: ${res.requestId ?? '未知'}`,
    });
  };

  const handleUnbindPlatformSk = async () => {
    setCredAdminBusy(true);
    const res = await unbindPlatformCredential();
    if (deny(res)) return;
    if (!res.ok) setSaveBanner({kind:'error',text:`解绑失败。request_id: ${res.requestId ?? '未知'}`});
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
    if (deny(res)) return;
    if (res.ok && res.data) {
      setRotationResult(res.data);
      setSaveBanner({
        kind: 'ok',
        text: `密钥轮换执行完成：状态 ${res.data.status}，已校验 ${res.data.verified_count}/${res.data.total_count}。`,
      });
      return;
    }
    setSaveBanner({kind:'error',text:operationFailure(res)});
  };

  const handleSaveMembers = async () => {
    if (!selectedProjectId) {
      return;
    }
    setSavingMembers(true);
    setConflictBanner(null);
    setSaveBanner(null);
    const {signal} = membersGuardRef.current.next();
    const res = await updateProjectMembers(selectedProjectId, {
      expected_version: membersVersion,
      members: draftMembers.map((m) => ({ user_id: m.user_id, role_id: m.role_id })),
    });
    if (signal.aborted || deny(res)) return;
    setSavingMembers(false);
    if (res.ok && res.data?.project_id === selectedProjectId) {
      setMembersVersion(res.data.members_version);
      setDraftMembers(res.data.items);
      setSavedMembers(res.data.items);
      void loadRolesAndUsers();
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
    setSaveBanner({kind:'error',text:operationFailure(res)});
  };

  if (denied) return <p role="alert">{denied}</p>;
  return (
    <div data-testid="rbac-management-panel" className="space-y-5 [overflow-wrap:anywhere] [&_select]:max-w-full [&_div]:min-w-0">
      {memberExit.confirmation}
      {roleExit.confirmation}
      {review && <GrantConfirmation review={review} busy={!!grantBusyUserId} close={() => setReview(null)} confirm={saveGrant} deny={deny} />}
      {saveBanner && (
        <div
          data-testid="rbac-action-banner"
          role={saveBanner.kind === 'error' ? 'alert' : 'status'}
          className={`rounded-xl border px-3.5 py-2.5 text-[13px] ${
            saveBanner.kind === 'error'
              ? 'border-red-500/30 bg-red-500/10 text-red-900 dark:text-red-200'
              : 'border-[var(--accent)] bg-[var(--tint)] text-[var(--ink)]'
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
              <h2 className="text-[16px] font-semibold">项目成员</h2>
              <p className="text-[12px] text-[var(--muted)]">
                保存或移出成员仅影响所选项目，其他项目角色与平台准入保持不变。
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
              disabled={savingMembers || !!grantBusyUserId}
              onChange={e => { target.current = e.target.value; memberExit.dismiss(); }}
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
              onClick={() => { target.current = selectedProjectId; memberExit.dismiss(); }}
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
          <fieldset disabled={savingMembers || !!grantBusyUserId} className="min-w-0 space-y-3.5">
            <div className="grid grid-cols-1 gap-2.5 rounded-xl bg-[var(--rail)]/80 p-3.5 sm:grid-cols-[minmax(0,1fr)_minmax(180px,auto)_auto] sm:items-end">
              <div>
                <label htmlFor="add-member-user" className="block text-[12px] font-medium text-[var(--sub)]">
                  添加成员
                </label>
                <select
                  id="add-member-user"
                  data-testid="select-add-member-user"
                  value={addUserId}
                  onChange={(e) => setAddUserId(e.target.value)}
                  className="mt-1 h-[36px] w-full rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 text-[13px] focus:border-[var(--accent)] focus:outline-none"
                >
                  <option value="">选择用户…</option>
                  {users
                    .filter(
                      (u) =>
                        u.status === 'active' && !draftMembers.some((d) => d.user_id === u.user_id),
                    )
                    .map((u) => (
                      <option key={u.user_id} value={u.user_id}>
                        {u.display_name} (@{u.username})
                      </option>
                    ))}
                </select>
              </div>
              <div>
                <label htmlFor="add-member-role" className="block text-[12px] font-medium text-[var(--sub)]">
                  项目内角色
                </label>
                <select
                  id="add-member-role"
                  data-testid="select-add-member-role"
                  value={addRoleId}
                  onChange={(e) => setAddRoleId(e.target.value)}
                  className="mt-1 h-[36px] w-full rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 text-[13px] focus:border-[var(--accent)] focus:outline-none"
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
                className="inline-flex h-[36px] shrink-0 items-center justify-center gap-1.5 rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-3.5 text-[13px] font-medium text-[var(--ink)] transition-colors hover:bg-[var(--hover)] disabled:opacity-50"
              >
                <UserPlus className="h-3.5 w-3.5" aria-hidden="true" />
                <span>加入草稿</span>
              </button>
            </div>

            <div data-testid="members-draft-list">
              {draftMembers.length === 0 ? (
                <p className="rounded-xl border border-dashed border-[var(--line)] py-6 text-center text-[13px] text-[var(--muted)]">当前项目暂无成员记录。</p>
              ) : (
                <div className="divide-y divide-[var(--line)] overflow-hidden rounded-xl border border-[var(--line)] bg-[var(--sheet)]">
                {draftMembers.map((member) => {
                  const isProtectedHigherRole =
                    !adminFlag && (member.user_id===session?.user.user_id || !assignableRoles.some((r) => r.role_id === member.role_id));
                  return (
                    <div
                      key={member.user_id}
                      data-testid={`member-row-${member.user_id}`}
                      className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 transition-colors hover:bg-[var(--tint2)]/50"
                    >
                      <div className="flex min-w-0 items-center gap-3">
                        <span className="grid size-8 shrink-0 place-items-center rounded-full bg-[var(--tint)] text-xs font-semibold text-[var(--accent)]" aria-hidden="true">
                          {(member.display_name || member.username)?.[0]}
                        </span>
                        <div className="min-w-0">
                          <div className="truncate text-[13.5px] font-medium text-[var(--ink)]">{member.display_name}</div>
                          <div className="truncate font-mono text-[11.5px] text-[var(--muted)]">
                            @{member.username}
                          </div>
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-2">
                        {isProtectedHigherRole ? (
                          <span
                            data-testid={`member-protected-${member.user_id}`}
                            className="inline-flex items-center gap-1 rounded-lg bg-[var(--rail)] px-2.5 py-1 text-[12px] text-[var(--muted)]"
                          >
                            <Lock className="h-3 w-3" aria-hidden="true" />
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
                              className="h-[32px] rounded-[8px] border border-[var(--line)] bg-[var(--paper)] px-2.5 text-[12.5px] focus:border-[var(--accent)] focus:outline-none"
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
                              className="rounded-lg p-1.5 text-[var(--muted)] transition-colors hover:bg-[var(--rose)] hover:text-[var(--danger)]"
                            >
                              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                            </button>
                          </>
                        )}
                      </div>
                    </div>
                  );
                })}
                </div>
              )}
            </div>

            <div className="flex justify-end">
              <button
                type="button"
                data-testid="btn-save-project-members"
                disabled={savingMembers || !!conflictBanner || rolesLoading || !!rolesError}
                onClick={() => void handleSaveMembers()}
                className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-4 py-2 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
              >
                <Save className="h-3.5 w-3.5" />
                <span>{savingMembers ? '保存中…' : '保存成员变更'}</span>
              </button>
            </div>
          </fieldset>
        )}
      </section>

      {(adminFlag || approvalUsers.length>0) && <section
        data-testid="pending-admissions-section"
        className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
      >
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="flex min-w-0 flex-1 items-start gap-2.5">
            <Clock className="mt-1 h-4 w-4 shrink-0 text-[var(--accent)]" aria-hidden="true" />
            <div>
              <h2 className="text-[16px] font-semibold">钉钉准入审批与账号撤权</h2>
              <p className="mt-0.5 text-[12px] leading-5 text-[var(--muted)]">
                {adminFlag ? '全局目录' : '可管理项目的待准入用户'} · 钉钉首次登记为普通成员（user），待准入时没有项目访问权。批准后须重新登录。撤销会使旧会话立即失效，重新授权须重选角色和项目并重新登录。
                {dirty && '请先保存项目成员草稿，再调整平台准入。'}
              </p>
            </div>
          </div>
          <button
            type="button"
            disabled={rolesLoading || !!grantBusyUserId}
            onClick={() => void loadRolesAndUsers()}
            className="wb-btn wb-btn-border shrink-0"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            <span>刷新全局目录</span>
          </button>
        </div>

        {rolesError && (
          <div role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-[var(--rose)] px-3.5 py-2.5 text-[13px] text-[var(--danger)]">
            <span>{rolesError}</span>
            <button type="button" className="font-medium underline" onClick={() => void loadRolesAndUsers()}>刷新目录</button>
          </div>
        )}
        {rolesLoading ? <p role="status" className="text-[13px] text-[var(--muted)]">正在读取全局目录…</p> : rolesError ? null : approvalUsers.length === 0 ? (
          <div
            data-testid="pending-admissions-empty"
            className="rounded-xl border border-dashed border-[var(--line)] px-4 py-5 text-center text-[13px] text-[var(--muted)]"
          >
            当前没有需要审批的钉钉成员。
          </div>
        ) : (
          <div className="divide-y divide-[var(--line)] overflow-hidden rounded-xl border border-[var(--line)] bg-[var(--sheet)]">
            {approvalUsers.map((u) => {
              const revoked = u.status === 'disabled';
              const draft = getApprovalDraft(u);
              const busy = grantBusyUserId === u.user_id;
              return (
                <div
                  key={u.user_id}
                  data-testid={`pending-user-row-${u.user_id}`}
                  className="space-y-3 p-4"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex min-w-0 items-center gap-2.5">
                      <span className="grid size-8 shrink-0 place-items-center rounded-full bg-[var(--tint)] text-xs font-semibold text-[var(--accent)]" aria-hidden="true">
                        {(u.display_name || u.username)?.[0]}
                      </span>
                      <div className="min-w-0">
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
                    </div>
                    <span className={revoked ? 'wb-chip wb-chip-bad' : u.status === 'active' ? 'wb-chip' : 'wb-chip wb-chip-amber'}>
                      {revoked ? '已撤销' : u.status === 'active' ? '在用' : '待准入'}
                    </span>
                  </div>

                  {approvalDrafts[u.user_id] && <button type="button" className="text-xs font-medium text-[var(--accent)] hover:underline" onClick={()=>setApprovalDrafts(prev=>{
                    const next={...prev};delete next[u.user_id];return next;
                  })}>重置授权草稿</button>}
                  <div className="flex flex-wrap items-center gap-3">
                    <label className="inline-flex items-center gap-1.5 text-[12px]">
                      <span className="text-[var(--muted)]">授予角色</span>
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
                        className="h-[32px] rounded-[8px] border border-[var(--line)] bg-[var(--paper)] px-2.5 text-[12px]"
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
                      <span className="text-[var(--muted)]">授权项目</span>
                      {manageableProjects.map((proj) => {
                        const checked = draft.projectIds.includes(proj.project_id);
                        return (
                          <label
                            key={proj.project_id}
                            className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1 hover:border-[var(--accent)]"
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
                            <span className="font-mono text-[11.5px]">{proj.project_id}</span>
                          </label>
                        );
                      })}
                    </div>

                    <button
                      type="button"
                      disabled={dirty || !!grantBusyUserId || savingMembers || (!adminFlag && u.authorized_projects.some(id=>!manageableProjects.some(p=>p.project_id===id))) || (u.status !== 'active' && !draft.projectIds.length) || !assignableRoles.some(r => r.role_id === draft.roleId)}
                      data-testid={`btn-approve-user-${u.user_id}`}
                      onClick={() => setReview({user:u,...draft,revoke:false})}
                      className="ml-auto inline-flex h-[32px] items-center gap-1.5 rounded-[8px] bg-[var(--primary)] px-3 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-60"
                    >
                      <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{busy ? '处理中…' : revoked ? '重新批准准入' : u.status === 'active' ? '核对授权' : '批准准入'}</span>
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}

        {adminFlag && !rolesError && !rolesLoading && manageableActiveUsers.length > 0 && (
          <div className="space-y-2 border-t border-[var(--line)] pt-4">
            <div className="text-[12px] font-medium text-[var(--muted)]">已准入活跃账号</div>
            <div className="divide-y divide-[var(--line)] overflow-hidden rounded-xl border border-[var(--line)] bg-[var(--sheet)]">
              {manageableActiveUsers.map((u) => (
                <div
                  key={u.user_id}
                  data-testid={`active-user-row-${u.user_id}`}
                  className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-[13px] transition-colors hover:bg-[var(--tint2)]/50"
                >
                  <div className="flex min-w-0 items-center gap-3">
                    <span className="grid size-8 shrink-0 place-items-center rounded-full bg-[var(--tint)] text-xs font-semibold text-[var(--accent)]" aria-hidden="true">
                      {(u.display_name || u.username)?.[0]}
                    </span>
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium text-[var(--ink)]">{u.display_name}</span>
                        <span className="font-mono text-[11.5px] text-[var(--muted)]">@{u.username}</span>
                      </div>
                      <div className="text-[12px] text-[var(--muted)]">
                        {u.role_name} · 项目：{u.authorized_projects.join(', ') || '无'}
                      </div>
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <button
                      type="button"
                      disabled={!!editingUser && editingUser!==u.user_id}
                      onClick={() => {
                        setEditingUser(editingUser === u.user_id ? '' : u.user_id);
                        setApprovalDrafts(prev => { const next = {...prev}; delete next[u.user_id]; return next; });
                      }}
                      className="rounded-lg px-2.5 py-1 text-[12px] font-medium text-[var(--accent)] transition-colors hover:bg-[var(--tint)] disabled:opacity-50"
                    >
                      {editingUser === u.user_id ? '取消修改' : '修改授权'}
                    </button>
                    <button
                      type="button"
                      disabled={dirty || !!grantBusyUserId || savingMembers}
                      data-testid={`btn-revoke-user-${u.user_id}`}
                      onClick={() => setReview({user:u,roleId:u.role_id,projectIds:[],revoke:true})}
                      className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-[12px] font-medium text-[var(--danger)] transition-colors hover:bg-[var(--rose)] disabled:opacity-50"
                    >
                      <UserX className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>撤销准入</span>
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}
      </section>}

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
                  ? '已绑定 · 输入新密钥替换'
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
        onClose={roleExit.dismiss}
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
              onClick={roleExit.dismiss}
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
