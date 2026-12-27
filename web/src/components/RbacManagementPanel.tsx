import {
  CheckCircle2,
  Plus,
  RefreshCw,
  Save,
  UserPlus,
  UserX,
} from 'lucide-react';
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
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
import { isPlatformAdmin, sameGrantProjects, visibleProjects } from '../lib/rbac';
import { FormError, SelectField, TextField } from './ui/FormControls';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { TableContainer } from './ui/TableContainer';
import { Toolbar } from './ui/Toolbar';
import { AccountName, MembersTable, RoleMatrix } from './RbacTables';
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

const initialPermissions = ['ask:chat', 'personal:workspace'];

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
  const scope = visibleProjects(session, projects, 'iam:grant_users').filter(p => p.status === 'active');
  if (!admin && (!scope.length || !session?.user.permissions.includes('iam:grant_users'))) return <EmptyState title="暂无可管理的项目。" />;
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

  const manageableIds = useMemo(
    () => new Set(manageableProjects.map(project => project.project_id)),
    [manageableProjects],
  );
  const [selectedProjectId, setSelectedProjectId] = useState(() =>
    initialProjectId && manageableIds.has(initialProjectId) ? initialProjectId : manageableProjects[0]?.project_id ?? '',
  );

  const [roles, setRoles] = useState<RoleItem[]>([]);
  const [catalog, setCatalog] = useState<PermissionCatalogItem[]>([]);
  const [rolesLoading, setRolesLoading] = useState(true);
  const [rolesError, setRolesError] = useState<string | null>(null);

  const [users, setUsers] = useState<IamUserItem[]>([]);
  const [membersVersion, setMembersVersion] = useState<number>(1);
  const [draftMembers, setDraftMembers] = useState<MemberDraftRow[]>([]);
  const draftMemberIds = useMemo(() => new Set(draftMembers.map(member => member.user_id)), [draftMembers]);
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
  const [rolePermsInput, setRolePermsInput] = useState(initialPermissions);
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
  function resetRole() {
    setRoleModalOpen(false);
    setRoleIdInput('');
    setRoleNameInput('');
    setRoleDescInput('');
    setRolePermsInput(initialPermissions);
  }
  const roleDirty = roleIdInput || roleNameInput || roleDescInput || rolePermsInput.join() !== initialPermissions.join();
  const roleExit = useDraftDismissal(!denied && roleModalOpen && !!roleDirty, false, resetRole);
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

  const hasMembers = draftMembers.length > 0;
  const { roleIds, roleOptions, memberOptions } = useMemo(() => {
    const actorPerms = new Set(session?.user?.permissions ?? []);
    const assignable = roles.filter(role => role.enabled && (adminFlag ||
      (!role.permissions.includes('admin:platform') && role.permissions.every(p => actorPerms.has(p)))));
    return {
      roleIds: new Set(assignable.map(r => r.role_id)),
      roleOptions: assignable.map(r => <option key={r.role_id} value={r.role_id}>{r.name} ({r.role_id})</option>),
      memberOptions: hasMembers && assignable.map(r => <option key={r.role_id} value={r.role_id}>{r.name}</option>),
    };
  }, [adminFlag, hasMembers, roles, session]);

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
      resetRole();
      await loadRolesAndUsers();
      return;
    }
    setRoleModalError(operationFailure(res));
  };

  const handleAddDraftMember = () => {
    if (!addUserId || draftMemberIds.has(addUserId) || !roleIds.has(addRoleId)) return;
    const targetUser = users.find(u => u.user_id === addUserId);
    if (targetUser?.status !== 'active') return;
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
      projectIds: u.status === 'active' ? u.authorized_projects.filter(id => manageableIds.has(id)) :
        u.status === 'pending' && selectedProjectId ? [selectedProjectId] : [],
    };
  };

  function clearApprovalDraft(userId: string) {
    setApprovalDrafts(prev => {
      const next = { ...prev };
      delete next[userId];
      return next;
    });
  }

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
        sameGrantProjects(projectIds, result.authorized_projects)) {
      setEditingUser('');
      clearApprovalDraft(u.user_id);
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
  if (denied) return <Notice tone="danger">{denied}</Notice>;
  const showAdmissions = adminFlag || approvalUsers.length > 0;
  const pending = approvalUsers.filter(user => user.status !== 'active');
  const memberBusy = savingMembers || !!grantBusyUserId;
  const sections = [
    ['members', '项目成员'],
    ...(showAdmissions ? [['admissions', '平台准入']] : []),
    ['roles', '角色权限'],
    ...(adminFlag ? [['credentials', '平台凭据']] : []),
  ];

  function grantEditor(user: IamUserItem) {
    const id = user.user_id;
    const draft = getApprovalDraft(user);
    const selected = new Set(draft.projectIds);
    const change = (patch: Partial<Pick<GrantReview, 'projectIds' | 'roleId'>>) =>
      setApprovalDrafts(prev => ({ ...prev, [id]: { ...draft, ...patch } }));
    const blocked = dirty || memberBusy || (!adminFlag && user.authorized_projects.some(pid => !manageableIds.has(pid))) ||
      (user.status !== 'active' && !draft.projectIds.length) || !roleIds.has(draft.roleId);
    const label = user.status === 'disabled' ? '重新批准准入' : user.status === 'active' ? '核对授权' : '批准准入';
    return <div className="grid gap-4 lg:grid-cols-[minmax(12rem,1fr)_2fr_auto] lg:items-end">
      <SelectField id={`grant-role-${id}`} label="授予角色" size="medium" data-testid={`select-approve-role-${id}`}
        value={draft.roleId} onChange={e => change({ roleId: e.target.value })}>
        {!roleIds.has(draft.roleId) && <option value={draft.roleId} disabled>请选择角色</option>}
        {roleOptions}
      </SelectField>
      <fieldset className="min-w-0">
        <legend className="mb-1 font-medium">授权项目 · 已选 {selected.size} 个</legend>
        <div className="flex max-h-40 flex-wrap gap-2 overflow-auto p-1">
          {!manageableProjects.length && <span className="text-[var(--muted)]">暂无可授权项目</span>}
          {manageableProjects.map(project => {
            const pid = project.project_id;
            const checked = selected.has(pid);
            return <label key={pid} className={`inline-flex min-h-[32px] cursor-pointer items-center gap-2 rounded-lg border px-2.5 ${checked
              ? 'border-[var(--accent)] bg-[var(--tint)] text-[var(--accent)]' : 'border-[var(--control-border)] bg-[var(--sheet)]'}`}>
              <input type="checkbox" data-testid={`checkbox-approve-project-${id}-${pid}`} checked={checked}
                onChange={() => change({ projectIds: checked ? draft.projectIds.filter(item => item !== pid) : [...draft.projectIds, pid] })} />
              <span>{project.name} · <code>{pid}</code></span>
            </label>;
          })}
        </div>
      </fieldset>
      <div className="flex flex-wrap justify-end gap-2">
        {approvalDrafts[id] && <Button variant="ghost" onClick={() => clearApprovalDraft(id)}>重置授权草稿</Button>}
        <Button variant="primary" disabled={blocked} loading={grantBusyUserId === id} leadingIcon={<CheckCircle2 size={16} />}
          data-testid={`btn-approve-user-${id}`} onClick={() => setReview({ user, ...draft, revoke: false })}>{label}</Button>
      </div>
    </div>;
  }

  return (
    <div data-testid="rbac-management-panel" className="min-w-0 space-y-5 text-[13px] [overflow-wrap:anywhere] [&_select]:max-w-full">
      {memberExit.confirmation}
      {review && <GrantConfirmation review={review} roles={roles} busy={!!grantBusyUserId} close={() => setReview(null)} confirm={saveGrant} deny={deny} />}
      <Toolbar actions={<StatusBadge tone="info">{adminFlag ? '平台管理员' : '项目授权管理者'}</StatusBadge>}>
        <nav aria-label="授权管理分区" className="flex flex-wrap gap-2">
          {sections.map(([id, label]) => <Button key={id} size="sm" onClick={() => {
            const section = document.getElementById(`rbac-${id}`);
            section?.focus({ preventScroll: true });
            section?.scrollIntoView?.({ block: 'start' });
          }}>{label}</Button>)}
        </nav>
      </Toolbar>
      {saveBanner && <Notice data-testid="rbac-action-banner" tone={saveBanner.kind === 'error' ? 'danger' : 'success'}>
        {saveBanner.text}
      </Notice>}
      <Panel id="rbac-members" tabIndex={-1} data-testid="project-members-section" className="space-y-4"
        title="项目成员" badge={<StatusBadge tone="green">单项目授权</StatusBadge>}
        description="保存或移出成员仅影响所选项目，其他项目角色与平台准入保持不变。"
        actions={<div className="flex max-w-full flex-wrap items-end gap-2 [&>div]:min-w-0">
          <SelectField label="目标项目" id="rbac-project-select" data-testid="rbac-project-select" size="medium"
            value={selectedProjectId} disabled={memberBusy} onChange={e => { target.current = e.target.value; memberExit.dismiss(); }}>
            {!manageableProjects.length && <option value="">无获授权管理项目</option>}
            {manageableProjects.map(p => <option key={p.project_id} value={p.project_id}>{p.project_id} · {p.name}</option>)}
          </SelectField>
          {selectedProjectId && !membersLoading && !membersError && <StatusBadge tone="neutral" className="mb-2 font-mono"
            data-testid="members-version-badge">v{membersVersion}</StatusBadge>}
        </div>}>
        {conflictBanner && <Notice tone="warning" role="alert" data-testid="members-conflict-banner"
          title={`并发编辑冲突：服务端成员版本已更新${conflictBanner.currentVersion ? `至 v${conflictBanner.currentVersion}` : ''}，已保留您当前的未保存草稿。`}
          action={<Button data-testid="btn-reload-latest-members" leadingIcon={<RefreshCw size={16} />}
            onClick={() => { target.current = selectedProjectId; memberExit.dismiss(); }}>重新加载最新成员名单</Button>}>
          {conflictBanner.requestId && <code>request_id: {conflictBanner.requestId}</code>}
        </Notice>}
        {!selectedProjectId ? (
          <EmptyState title="暂无可管理的就绪项目" description="当前账号没有活跃项目的成员管理权限，或尚未创建活跃项目。" />
        ) : membersLoading ? (
          <RequestStateView state={{ kind: 'loading', label: '正在加载项目成员…' }} />
        ) : membersError ? (
          <RequestStateView state={membersError.isForbidden ? { ...membersError, kind: 'forbidden' }
            : { ...membersError, kind: 'error', onRetry: () => void loadProjectMembers(selectedProjectId) }} />
        ) : (
          <fieldset disabled={memberBusy} className="min-w-0 space-y-4">
            <div className="grid gap-3 rounded-xl bg-[var(--rail)] p-4 md:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_auto] md:items-end">
              <SelectField id="add-member-user" label="添加成员" size="medium" data-testid="select-add-member-user"
                value={addUserId} onChange={e => setAddUserId(e.target.value)}>
                <option value="">选择用户…</option>
                {users.filter(u => u.status === 'active' && !draftMemberIds.has(u.user_id)).map(u => (
                  <option key={u.user_id} value={u.user_id}>{u.display_name} (@{u.username})</option>
                ))}
              </SelectField>
              <SelectField id="add-member-role" label="项目内角色" size="medium" data-testid="select-add-member-role"
                value={addRoleId} onChange={e => setAddRoleId(e.target.value)}>
                {!roleIds.has(addRoleId) && <option value={addRoleId} disabled>请选择角色</option>}
                {roleOptions}
              </SelectField>
              <Button data-testid="btn-add-member-draft" disabled={!addUserId || !roleIds.has(addRoleId)}
                onClick={handleAddDraftMember} leadingIcon={<UserPlus size={16} />}>加入草稿</Button>
            </div>
            <div data-testid="members-draft-list">
              <MembersTable members={draftMembers} admin={adminFlag} actorId={session?.user.user_id} roleIds={roleIds} options={memberOptions}
                change={(id, role) => setDraftMembers(prev => prev.map(m => m.user_id === id ? { ...m, role_id: role } : m))}
                remove={id => setDraftMembers(prev => prev.filter(m => m.user_id !== id))} />
            </div>
            <Toolbar actions={<Button variant="primary" data-testid="btn-save-project-members" loading={savingMembers}
              disabled={!!conflictBanner || rolesLoading || !!rolesError} onClick={() => void handleSaveMembers()} leadingIcon={<Save size={16} />}>
              {savingMembers ? '保存中…' : '保存成员变更'}
            </Button>}>
              <span className="text-[var(--sub)]">{selectedProjectId} · {draftMembers.length} 名成员</span>
              {dirty && <StatusBadge tone="amber">未保存</StatusBadge>}
            </Toolbar>
          </fieldset>
        )}
      </Panel>

      {rolesError && <Notice tone="danger" action={<Button onClick={() => void loadRolesAndUsers()}>刷新目录</Button>}>{rolesError}</Notice>}
      {showAdmissions && <Panel id="rbac-admissions" tabIndex={-1} data-testid="pending-admissions-section" className="space-y-4"
        title="钉钉准入审批与账号撤权" badge={<StatusBadge tone="info">{adminFlag ? '全局授权' : '仅限可管理项目的待准入用户'}</StatusBadge>}
        description="首次登记的普通成员（user）没有项目访问权。批准后须重新登录。全局授权会替换项目范围和所选项目的角色。"
        actions={<Button loading={rolesLoading} disabled={!!grantBusyUserId} leadingIcon={<RefreshCw size={16} />}
          onClick={() => void loadRolesAndUsers()}>{adminFlag ? '刷新全局目录' : '刷新目录'}</Button>}>
        {dirty && <Notice tone="warning">请先保存项目成员草稿，再调整平台准入。</Notice>}
        {rolesLoading ? <RequestStateView state={{ kind: 'loading', label: '正在读取准入目录…' }} /> : rolesError ? null : <>
          <h3 className="text-[14px] font-semibold">{adminFlag ? '待准入与已撤销账号' : '待准入账号'} · {pending.length}</h3>
          {!pending.length ? <div data-testid="pending-admissions-empty"><EmptyState title="当前没有需要审批的钉钉成员。" /></div> :
            <div className="divide-y divide-[var(--line)] rounded-xl border border-[var(--line)]">
              {pending.map(user => <div key={user.user_id} data-testid={`pending-user-row-${user.user_id}`} className="space-y-3 p-4">
                <Toolbar>
                  <AccountName account={user} />
                  <StatusBadge tone={user.status === 'disabled' ? 'danger' : 'amber'}>{user.status === 'disabled' ? '已撤销' : '待准入'}</StatusBadge>
                  {user.dingtalk_corp_id && <code className="text-[var(--muted)]">corp: {user.dingtalk_corp_id}</code>}
                  {user.status === 'disabled' && <span className="text-[var(--sub)]">重新授权须重选角色和项目，成员需重新登录。</span>}
                </Toolbar>
                {grantEditor(user)}
              </div>)}
            </div>}
          {adminFlag && manageableActiveUsers.length > 0 && <>
            <h3 className="text-[14px] font-semibold">已准入活跃账号 · {manageableActiveUsers.length}</h3>
            <TableContainer aria-label="已准入账号目录" stickyHeader className="max-h-[62dvh]">
              <table aria-label="已准入活跃账号" className="min-w-[680px]">
                <thead><tr><th scope="col">账号</th><th scope="col">平台角色</th><th scope="col">已授权项目</th>
                  <th scope="col">全局授权</th><th scope="col" className="border-l border-[var(--line)]">撤权</th></tr></thead>
                <tbody>{manageableActiveUsers.map(user => {
                  const editing = user.user_id === editingUser;
                  return <Fragment key={user.user_id}>
                    <tr data-testid={`active-user-row-${user.user_id}`}>
                      <th scope="row"><AccountName account={user} /></th>
                      <td>{user.role_name}</td><td className="font-mono">{user.authorized_projects.join(', ') || '无'}</td>
                      <td className="w-px"><Button size="sm" aria-expanded={editing} disabled={!!editingUser && !editing}
                        onClick={() => { setEditingUser(editing ? '' : user.user_id); clearApprovalDraft(user.user_id); }}>
                        {editing ? '取消修改' : '修改授权'}
                      </Button></td>
                      <td className="w-px border-l border-[var(--line)]"><Button size="sm" variant="danger" disabled={dirty || memberBusy}
                        data-testid={`btn-revoke-user-${user.user_id}`} leadingIcon={<UserX size={16} />}
                        onClick={() => setReview({ user, roleId: user.role_id, projectIds: [], revoke: true })}>撤销准入</Button></td>
                    </tr>
                    {editing && <tr data-testid={`pending-user-row-${user.user_id}`}><td colSpan={5} className="bg-[var(--tint2)]">
                      {grantEditor(user)}
                    </td></tr>}
                  </Fragment>;
                })}</tbody>
              </table>
            </TableContainer>
          </>}
        </>}
      </Panel>}

      <Panel id="rbac-roles" tabIndex={-1} data-testid="roles-catalog-section" title="角色与九项标准权限矩阵"
        description={adminFlag ? '可创建自定义角色并调整启用状态。内置 admin 角色受最后管理员保护。' : '当前为项目级授权只读视图，平台角色编辑仅对平台管理员开放。'}
        actions={adminFlag && <Button data-testid="btn-open-create-role" leadingIcon={<Plus size={16} />}
          onClick={() => { setRoleModalError(null); setRoleModalOpen(true); }}>新建自定义角色</Button>}>
        {rolesLoading ? <RequestStateView state={{ kind: 'loading', label: '正在加载角色矩阵…' }} /> : !rolesError &&
          <RoleMatrix admin={adminFlag} roles={roles} catalog={catalog} toggle={handleToggleRoleEnabled} />}
      </Panel>

      {adminFlag && <Panel id="rbac-credentials" tabIndex={-1} data-testid="platform-credentials-section" className="space-y-4"
        title="平台级模型凭据与主密钥轮换" badge={<StatusBadge tone={platformCred?.bound ? 'green' : 'neutral'}>
          {platformCred ? platformCred.bound ? '已绑定' : '未绑定' : '绑定状态未知'}
        </StatusBadge>} description="Platform LLM SK 仅供 A 区后台任务与蒸馏使用，个人问数使用个人凭据。">
        <form onSubmit={handleSavePlatformSk} className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-end">
          <TextField id="platform-sk" label="平台后台 LLM SK" size="medium" type="password" autoComplete="off" mono
            data-testid="input-platform-sk" value={platformSkInput} onValue={setPlatformSkInput}
            placeholder={platformCred?.bound ? '已绑定 · 输入新密钥替换' : '输入平台后台 LLM SK'} />
          <Button type="submit" variant="primary" disabled={credAdminBusy || !platformSkInput.trim()} data-testid="btn-save-platform-sk">
            {platformCred?.bound ? '替换平台 SK' : '绑定平台 SK'}
          </Button>
        </form>
        <Toolbar className="border-t border-[var(--line)] pt-4" actions={<>
          <Button data-testid="btn-rotate-keks" disabled={credAdminBusy} onClick={() => void handleRotateKeks()}
            leadingIcon={<RefreshCw size={16} />}>执行主密钥轮换</Button>
          {platformCred?.bound && <Button variant="danger" disabled={credAdminBusy} data-testid="btn-unbind-platform-sk"
            onClick={() => void handleUnbindPlatformSk()}>解绑</Button>}
        </>}>
          <span className="text-[var(--sub)]">主密钥轮换按主键顺序重加密并逐条回读验真。</span>
        </Toolbar>
        {rotationResult && <Notice data-testid="rotation-run-summary">
          <code>run_id={rotationResult.run_id} · status={rotationResult.status} · verified={rotationResult.verified_count}/{rotationResult.total_count}</code>
        </Notice>}
      </Panel>}

      <AccessibleModal open={roleModalOpen} title="新建自定义角色" maxWidthClass="max-w-2xl"
        description="从九项标准权限码中选择该角色可持有的权限范围。" onClose={roleExit.dismiss}
        footer={<>
          <Button onClick={roleExit.dismiss}>取消</Button>
          <Button type="submit" form="create-role" variant="primary" data-testid="btn-submit-create-role">创建角色</Button>
        </>}>
        <form id="create-role" onSubmit={handleCreateRole} className="space-y-4">
          <FormError message={roleModalError} />
          <div className="grid gap-3 sm:grid-cols-2">
            <TextField id="create-role-id" label="角色标识" size="large" mono required value={roleIdInput} onValue={setRoleIdInput} placeholder="例如 domain_reviewer" />
            <TextField id="create-role-name" label="角色名称" size="large" required value={roleNameInput} onValue={setRoleNameInput} placeholder="例如 领域语义审校员" />
          </div>
          <fieldset>
            <legend className="mb-2 font-medium">权限码集合（九项标准全集）</legend>
            <div className="grid gap-2 sm:grid-cols-2">
              {catalog.map(item => <label key={item.code} className="flex cursor-pointer items-center gap-3 rounded-lg border border-[var(--line)] p-3 has-[:checked]:bg-[var(--tint)]">
                <input type="checkbox" checked={rolePermsInput.includes(item.code)} onChange={() => setRolePermsInput(prev =>
                  prev.includes(item.code) ? prev.filter(code => code !== item.code) : [...prev, item.code])} />
                <span>{item.label}<code className="block text-[12px] text-[var(--sub)]">{item.code}</code></span>
              </label>)}
            </div>
          </fieldset>
        </form>
      </AccessibleModal>
      {roleExit.confirmation}
    </div>
  );
}
