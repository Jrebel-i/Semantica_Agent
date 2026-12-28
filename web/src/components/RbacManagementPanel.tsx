import {
  CheckCircle2,
  Plus,
  RefreshCw,
  Save,
  Search,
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
import { PageControls } from './ui/PageControls';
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

interface MembersSnapshot {
  projectId: string;
  version: number;
  draft: MemberDraftRow[];
  saved: MemberDraftRow[];
}

const EMPTY_MEMBERS_SNAPSHOT: MembersSnapshot = {
  projectId: '',
  version: 1,
  draft: [],
  saved: [],
};

type SessionCredentialEvent =
  | { type: 'sync'; cred: CredentialBindResult | null; pendingWrites: number; reverifyPending: boolean }
  | { type: 'reverify' }
  | { type: 'invalidate'; res: { httpStatus: number; requestId: string | null } };

interface SessionCredentialEntry {
  key: string;
  writeGen: number;
  pendingWrites: number;
  reverifyPending: boolean;
  invalidated: boolean;
  cred: CredentialBindResult | null;
  subscribers: Set<(event: SessionCredentialEvent) => void>;
}

interface CredentialWriteToken {
  entry: SessionCredentialEntry;
  writeGen: number;
}

const sessionCredentialStore = new Map<string, SessionCredentialEntry>();

function getSessionCredentialKey(session: SessionData | null): string | null {
  if (!session?.user?.user_id) return null;
  return `${session.user.user_id}:${session.session_id || 'default'}`;
}

function getOrCreateCredentialEntry(key: string): SessionCredentialEntry {
  let entry = sessionCredentialStore.get(key);
  if (!entry) {
    entry = {
      key,
      writeGen: 0,
      pendingWrites: 0,
      reverifyPending: false,
      invalidated: false,
      cred: null,
      subscribers: new Set(),
    };
    sessionCredentialStore.set(key, entry);
  }
  return entry;
}

function broadcastCredentialEvent(entry: SessionCredentialEntry, event: SessionCredentialEvent): void {
  for (const notify of Array.from(entry.subscribers)) {
    notify(event);
  }
}

function beginCredentialWrite(key: string | null): CredentialWriteToken | null {
  if (!key) return null;
  const entry = getOrCreateCredentialEntry(key);
  if (entry.invalidated) return null;
  entry.writeGen += 1;
  entry.pendingWrites += 1;
  const writeGen = entry.writeGen;
  broadcastCredentialEvent(entry, {
    type: 'sync',
    cred: entry.cred,
    pendingWrites: entry.pendingWrites,
    reverifyPending: entry.reverifyPending,
  });
  return { entry, writeGen };
}

function invalidateCredentialEntry(
  entry: SessionCredentialEntry | null | undefined,
  res: { httpStatus: number; requestId: string | null },
): void {
  if (!entry || entry.invalidated) return;
  entry.invalidated = true;
  entry.cred = null;
  entry.pendingWrites = 0;
  entry.reverifyPending = false;
  if (sessionCredentialStore.get(entry.key) === entry) {
    sessionCredentialStore.delete(entry.key);
  }
  broadcastCredentialEvent(entry, { type: 'invalidate', res });
  entry.subscribers.clear();
}

function finishCredentialWrite(
  token: CredentialWriteToken | null,
  outcome: { ok: boolean; aborted?: boolean; data: CredentialBindResult | null; httpStatus: number; requestId: string | null },
): void {
  if (!token) return;
  const { entry, writeGen } = token;
  if (entry.invalidated) return;
  entry.pendingWrites = Math.max(0, entry.pendingWrites - 1);
  if ([401, 403].includes(outcome.httpStatus)) {
    invalidateCredentialEntry(entry, outcome);
    return;
  }
  if (outcome.aborted) {
    entry.writeGen += 1;
    entry.cred = null;
    entry.reverifyPending = true;
    broadcastCredentialEvent(entry, {
      type: 'sync',
      cred: null,
      pendingWrites: entry.pendingWrites,
      reverifyPending: true,
    });
    broadcastCredentialEvent(entry, { type: 'reverify' });
    return;
  }
  if (outcome.ok && outcome.data && entry.writeGen === writeGen) {
    entry.writeGen += 1;
    entry.cred = outcome.data;
    entry.reverifyPending = false;
  }
  broadcastCredentialEvent(entry, {
    type: 'sync',
    cred: entry.cred,
    pendingWrites: entry.pendingWrites,
    reverifyPending: entry.reverifyPending,
  });
}

type RbacConfirmAction =
  | { kind: 'unbind-sk' }
  | { kind: 'rotate-keks' }
  | { kind: 'disable-role'; role: RoleItem };

export function RbacManagementPanel(props: RbacManagementPanelProps) {
  const {session, projects} = props;
  const admin = isPlatformAdmin(session);
  const scope = visibleProjects(session, projects, 'iam:grant_users').filter(p => p.status === 'active');
  if (!admin && (!scope.length || !session?.user.permissions.includes('iam:grant_users'))) return <EmptyState title="暂无可管理的项目。" />;
  const permsKey = [...(session?.user.permissions ?? [])].sort().join(',');
  return <Directory key={JSON.stringify([session?.user.user_id,session?.session_id,admin,permsKey])}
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
  const [usersPage, setUsersPage] = useState(1);
  const [usersTotalPages, setUsersTotalPages] = useState(1);
  const [usersTotal, setUsersTotal] = useState<number | undefined>(undefined);
  const [userSearchInput, setUserSearchInput] = useState('');
  const [appliedUserSearch, setAppliedUserSearch] = useState('');
  const [usersLoading, setUsersLoading] = useState(true);
  const [usersError, setUsersError] = useState<string | null>(null);
  const [membersSnapshot, setMembersSnapshot] = useState<MembersSnapshot>(EMPTY_MEMBERS_SNAPSHOT);
  const draftMemberIds = useMemo(
    () => new Set(membersSnapshot.draft.map((member) => member.user_id)),
    [membersSnapshot.draft],
  );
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

  const sessionCredKey = getSessionCredentialKey(session);
  const [platformCred, setPlatformCred] = useState<CredentialBindResult | null>(() => {
    const entry = sessionCredKey ? sessionCredentialStore.get(sessionCredKey) : undefined;
    return entry && !entry.invalidated && (entry.writeGen > 0 || entry.pendingWrites > 0) ? entry.cred : null;
  });
  const [credPendingShared, setCredPendingShared] = useState(() => {
    const entry = sessionCredKey ? sessionCredentialStore.get(sessionCredKey) : undefined;
    return !!entry && !entry.invalidated && (entry.pendingWrites > 0 || entry.reverifyPending);
  });
  const [platformSkInput, setPlatformSkInput] = useState('');
  const [rotationResult, setRotationResult] = useState<CredentialRotationRunData | null>(null);
  const [credAdminBusy, setCredAdminBusy] = useState(false);
  const [roleToggleBusy, setRoleToggleBusy] = useState(false);
  const [confirmAction, setConfirmAction] = useState<RbacConfirmAction | null>(null);

  // Role modal state (admin:platform only)
  const [roleModalOpen, setRoleModalOpen] = useState(false);
  const [roleIdInput, setRoleIdInput] = useState('');
  const [roleNameInput, setRoleNameInput] = useState('');
  const [roleDescInput, setRoleDescInput] = useState('');
  const [rolePermsInput, setRolePermsInput] = useState(initialPermissions);
  const [roleSubmitting, setRoleSubmitting] = useState(false);
  const [roleModalError, setRoleModalError] = useState<string | null>(null);

  const rolesGuardRef = useRef(new RequestGenerationGuard());
  const usersGuardRef = useRef(new RequestGenerationGuard());
  const membersGuardRef = useRef(new RequestGenerationGuard());
  const membersSaveGenRef = useRef(0);
  const credGuardRef = useRef(new RequestGenerationGuard());
  const roleCreateGuardRef = useRef(new RequestGenerationGuard());
  const roleToggleBusyRef = useRef(false);
  const roleModalGenRef = useRef(0);
  const usersPageRef = useRef(1);
  const appliedUserSearchRef = useRef('');
  const selectedProjectIdRef = useRef(selectedProjectId);
  const manageableIdsRef = useRef(manageableIds);
  const prevManageableIdsRef = useRef<Set<string>>(new Set(manageableIds));
  const draftMemberIdsRef = useRef(draftMemberIds);
  const activeCredEntryRef = useRef<SessionCredentialEntry | null>(null);
  usersPageRef.current = usersPage;
  appliedUserSearchRef.current = appliedUserSearch;
  selectedProjectIdRef.current = selectedProjectId;
  manageableIdsRef.current = manageableIds;
  draftMemberIdsRef.current = draftMemberIds;

  const [review, setReview] = useState<GrantReview | null>(null);
  const [editingUser, setEditingUser] = useState('');
  const [denied, setDenied] = useState('');
  const alive = useRef(true);
  const deny = useCallback((res: {httpStatus: number; requestId: string | null}) => {
    if (!alive.current) return true;
    if (![401,403].includes(res.httpStatus)) return false;
    alive.current = false;
    rolesGuardRef.current.abort();
    usersGuardRef.current.abort();
    membersGuardRef.current.abort();
    credGuardRef.current.abort();
    roleCreateGuardRef.current.abort();
    const currentEntry = activeCredEntryRef.current ?? (sessionCredKey ? sessionCredentialStore.get(sessionCredKey) : null);
    invalidateCredentialEntry(currentEntry, res);
    setPlatformCred(null);
    setCredPendingShared(false);
    setDenied(`成员管理权限已失效。${res.requestId ? ' request_id: ' + res.requestId : ''}`);
    if (res.httpStatus === 401) onUnauthorized?.({code:'AUTH_TOKEN_EXPIRED', message:'请重新登录',requestId:res.requestId});
    return true;
  }, [onUnauthorized, sessionCredKey]);
  useEffect(() => {
    alive.current = true;
    const roles = rolesGuardRef.current;
    const usersGuard = usersGuardRef.current;
    const members = membersGuardRef.current;
    const creds = credGuardRef.current;
    const roleCreate = roleCreateGuardRef.current;
    return () => {
      alive.current = false;
      roles.abort();
      usersGuard.abort();
      members.abort();
      creds.abort();
      roleCreate.abort();
    };
  }, []);
  const dirty = !denied && (!!addUserId || membersSnapshot.draft.length !== membersSnapshot.saved.length ||
    membersSnapshot.draft.some((row, i) =>
      row.user_id !== membersSnapshot.saved[i]?.user_id || row.role_id !== membersSnapshot.saved[i]?.role_id));
  const target = useRef('');
  const memberExit = useDraftDismissal(dirty, savingMembers, () => {
    setMembersSnapshot(EMPTY_MEMBERS_SNAPSHOT);
    setMembersLoading(true);
    if (target.current === selectedProjectId) void loadProjectMembers(selectedProjectId);
    else {
      selectedProjectIdRef.current = target.current;
      setSelectedProjectId(target.current);
    }
    setAddUserId('');
  });
  function resetRole() {
    roleModalGenRef.current += 1;
    roleCreateGuardRef.current.abort();
    setRoleSubmitting(false);
    setRoleModalOpen(false);
    setRoleIdInput('');
    setRoleNameInput('');
    setRoleDescInput('');
    setRolePermsInput(initialPermissions);
    setRoleModalError(null);
  }
  const roleDirty = roleIdInput || roleNameInput || roleDescInput || rolePermsInput.join() !== initialPermissions.join();
  const roleExit = useDraftDismissal(!denied && roleModalOpen && !!roleDirty, roleSubmitting, resetRole);
  useUnsavedChanges(!denied && (!!platformSkInput || !!Object.keys(approvalDrafts).length));

  const loadUsers = useCallback(async (page = usersPageRef.current, search = appliedUserSearchRef.current) => {
    if (!alive.current) return false;
    const { generation, signal } = usersGuardRef.current.next();
    setUsersLoading(true);
    setUsersError(null);
    const trimmed = search.trim();
    const res = await listUsers({ page, ...(trimmed ? { search: trimmed } : {}) }, signal);
    if (!signal.aborted) deny(res);
    if (!alive.current || !usersGuardRef.current.isCurrent(generation) || res.aborted) {
      return false;
    }
    if (res.ok && res.data) {
      const totalPages = Math.max(1, typeof res.data.total_pages === 'number' ? res.data.total_pages : 1);
      if (res.data.items.length === 0 && page > totalPages) {
        setUsersPage(totalPages);
        usersPageRef.current = totalPages;
        return await loadUsers(totalPages, trimmed);
      }
      const nextItems = res.data.items;
      const actorId = session?.user?.user_id;
      const canEditUser = (u: IamUserItem) =>
        u.status === 'active' &&
        u.auth_method === 'dingtalk' &&
        u.user_id !== actorId &&
        (adminFlag || u.role_id !== 'admin');
      const canAddUser = (u: IamUserItem) =>
        u.status === 'active' && !draftMemberIdsRef.current.has(u.user_id);
      setUsersLoading(false);
      setUsers(nextItems);
      setUsersPage(typeof res.data.page === 'number' ? res.data.page : page);
      setUsersTotalPages(totalPages);
      setUsersTotal(typeof res.data.total === 'number' ? res.data.total : undefined);
      setEditingUser((prev) => {
        if (!prev) return prev;
        const matched = nextItems.find((item) => item.user_id === prev);
        return matched && canEditUser(matched) ? prev : '';
      });
      setAddUserId((prev) => {
        if (!prev) return prev;
        const matched = nextItems.find((item) => item.user_id === prev);
        return matched && canAddUser(matched) ? prev : '';
      });
      return true;
    }
    setUsersLoading(false);
    setUsers([]);
    setEditingUser('');
    setAddUserId('');
    setUsersError(operationFailure(res));
    return false;
  }, [adminFlag, deny, session?.user?.user_id]);

  const loadRolesAndUsers = useCallback(async (page = usersPageRef.current, search = appliedUserSearchRef.current) => {
    if (!alive.current) return;
    const { generation, signal } = rolesGuardRef.current.next();
    setRolesLoading(true);
    setRolesError(null);
    const checked = async <T extends {httpStatus:number;requestId:string|null}>(request:Promise<T>) => {
      const res = await request;
      if (!signal.aborted) deny(res);
      return res;
    };
    const [rolesRes] = await Promise.all([checked(listRoles(signal)), loadUsers(page, search)]);
    if (!alive.current || !rolesGuardRef.current.isCurrent(generation) || rolesRes.aborted) {
      return;
    }
    setRolesLoading(false);
    if (rolesRes.ok && rolesRes.data) {
      setRoles(rolesRes.data.items);
      setCatalog(rolesRes.data.permission_catalog);
    } else {
      setRolesError(operationFailure(rolesRes));
    }
  }, [deny, loadUsers]);

  const loadProjectMembers = useCallback(
    async (projectId: string) => {
      if (!projectId || !manageableIdsRef.current.has(projectId)) {
        membersGuardRef.current.abort();
        setMembersSnapshot(EMPTY_MEMBERS_SNAPSHOT);
        setMembersLoading(false);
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
      if (!alive.current || !membersGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      if (deny(res)) return;
      if (selectedProjectIdRef.current !== projectId || !manageableIdsRef.current.has(projectId)) {
        return;
      }
      setMembersLoading(false);
      if (res.ok && res.data?.project_id === projectId && Array.isArray(res.data.items)) {
        const rows = res.data.items.map((item: ProjectMemberItem) => ({
          user_id: item.user_id,
          username: item.username,
          display_name: item.display_name,
          role_id: item.role_id,
        }));
        setMembersSnapshot({
          projectId,
          version: res.data.members_version,
          draft: rows,
          saved: rows,
        });
      } else {
        setMembersSnapshot(EMPTY_MEMBERS_SNAPSHOT);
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
    const entry = sessionCredKey ? getOrCreateCredentialEntry(sessionCredKey) : null;
    activeCredEntryRef.current = entry;

    const readCredential = () => {
      if (!alive.current || entry?.invalidated) return;
      const credGuard = credGuardRef.current;
      const startWriteGen = entry?.writeGen ?? 0;
      const { generation, signal } = credGuard.next();
      void fetchPlatformCredential(signal).then((res) => {
        if (!alive.current || !credGuard.isCurrent(generation) || signal.aborted || res.aborted) {
          return;
        }
        if (entry?.invalidated) return;
        if ([401, 403].includes(res.httpStatus)) {
          invalidateCredentialEntry(entry, res);
          deny(res);
          return;
        }
        if (deny(res)) return;
        if (entry && (entry.writeGen !== startWriteGen || entry.pendingWrites > 0)) {
          return;
        }
        if (res.ok && res.data && typeof res.data.bound === 'boolean') {
          if (entry && !entry.invalidated) {
            entry.cred = res.data;
            entry.reverifyPending = false;
            broadcastCredentialEvent(entry, {
              type: 'sync',
              cred: entry.cred,
              pendingWrites: entry.pendingWrites,
              reverifyPending: false,
            });
          } else {
            setPlatformCred(res.data);
          }
        }
      });
    };

    const onCredEvent = (event: SessionCredentialEvent) => {
      if (!alive.current) return;
      if (event.type === 'sync') {
        setPlatformCred(event.cred);
        setCredPendingShared(event.pendingWrites > 0 || event.reverifyPending);
      } else if (event.type === 'reverify') {
        readCredential();
      } else if (event.type === 'invalidate') {
        setPlatformCred(null);
        setCredPendingShared(false);
        deny(event.res);
      }
    };

    if (entry) {
      entry.subscribers.add(onCredEvent);
      setCredPendingShared(!entry.invalidated && (entry.pendingWrites > 0 || entry.reverifyPending));
      if (!entry.invalidated && (entry.writeGen > 0 || entry.pendingWrites > 0 || entry.reverifyPending)) {
        setPlatformCred(entry.cred);
      }
    }
    readCredential();
    const credGuard = credGuardRef.current;
    return () => {
      credGuard.abort();
      entry?.subscribers.delete(onCredEvent);
      if (activeCredEntryRef.current === entry) {
        activeCredEntryRef.current = null;
      }
    };
  }, [adminFlag, deny, sessionCredKey]);

  useEffect(() => {
    const prevIds = prevManageableIdsRef.current;
    const removedIds = Array.from(prevIds).filter((id) => !manageableIds.has(id));
    prevManageableIdsRef.current = new Set(manageableIds);

    const current = selectedProjectIdRef.current;
    const currentStillValid = !!current && manageableIds.has(current);

    if (removedIds.length > 0) {
      const removedSet = new Set(removedIds);
      setApprovalDrafts((prev) => {
        let changed = false;
        const next: typeof prev = {};
        for (const [uid, draft] of Object.entries(prev)) {
          const filtered = draft.projectIds.filter((pid) => !removedSet.has(pid));
          if (filtered.length !== draft.projectIds.length) changed = true;
          if (filtered.length > 0 || draft.status === 'active') {
            next[uid] = filtered.length === draft.projectIds.length ? draft : { ...draft, projectIds: filtered };
          } else {
            changed = true;
          }
        }
        return changed ? next : prev;
      });
      setReview((prev) => {
        if (!prev) return null;
        if (
          prev.projectIds.some((pid) => removedSet.has(pid)) ||
          (!adminFlag && prev.user.authorized_projects.some((pid) => removedSet.has(pid)))
        ) {
          return null;
        }
        return prev;
      });

      if (!currentStillValid) {
        membersGuardRef.current.abort();
        membersSaveGenRef.current += 1;
        setSavingMembers(false);
        setAddUserId('');
        setMembersSnapshot(EMPTY_MEMBERS_SNAPSHOT);
        setConflictBanner(null);
      }
    }

    const nextProjectId = currentStillValid
      ? current
      : initialProjectId && manageableIds.has(initialProjectId)
        ? initialProjectId
        : manageableProjects[0]?.project_id ?? '';

    if (nextProjectId !== current) {
      selectedProjectIdRef.current = nextProjectId;
      setSelectedProjectId(nextProjectId);
    }
  }, [adminFlag, initialProjectId, manageableIds, manageableProjects]);

  useEffect(() => {
    void loadProjectMembers(selectedProjectId);
  }, [loadProjectMembers, selectedProjectId]);

  const hasMembers = membersSnapshot.draft.length > 0;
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

  const executeToggleRoleEnabled = async (role: RoleItem) => {
    if (roleToggleBusyRef.current) return;
    roleToggleBusyRef.current = true;
    setRoleToggleBusy(true);
    try {
      const res = await updateRole(role.role_id, {
        enabled: !role.enabled,
        expected_version: role.version,
      });
      if (!alive.current || deny(res)) return;
      if (res.ok) {
        await loadRolesAndUsers();
        if (!alive.current) return;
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
    } finally {
      roleToggleBusyRef.current = false;
      if (alive.current) setRoleToggleBusy(false);
    }
  };

  const handleToggleRoleEnabled = (role: RoleItem) => {
    if (roleToggleBusyRef.current) return;
    if (role.enabled) {
      setConfirmAction({ kind: 'disable-role', role });
      return;
    }
    void executeToggleRoleEnabled(role);
  };

  const handleCreateRole = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (roleSubmitting) return;
    const modalGen = roleModalGenRef.current;
    const { generation } = roleCreateGuardRef.current.next();
    setRoleSubmitting(true);
    setRoleModalError(null);
    const res = await createRole({
      id: roleIdInput,
      name: roleNameInput,
      description: roleDescInput,
      permissions: rolePermsInput,
    });
    if (!alive.current || deny(res)) {
      if (alive.current) setRoleSubmitting(false);
      return;
    }
    if (roleModalGenRef.current !== modalGen || !roleCreateGuardRef.current.isCurrent(generation)) {
      return;
    }
    setRoleSubmitting(false);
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
    setMembersSnapshot((prev) => {
      if (prev.projectId !== selectedProjectId) return prev;
      return {
        ...prev,
        draft: [
          ...prev.draft,
          {
            user_id: targetUser.user_id,
            username: targetUser.username,
            display_name: targetUser.display_name,
            role_id: addRoleId,
          },
        ],
      };
    });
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
    if (!alive.current || deny(res)) {
      if (alive.current) setGrantBusyUserId(null);
      return;
    }
    setReview(null);
    const reloadCurrentMembers = () => {
      const activeProjectId = selectedProjectIdRef.current;
      return activeProjectId && manageableIdsRef.current.has(activeProjectId)
        ? loadProjectMembers(activeProjectId)
        : Promise.resolve();
    };
    if(res.httpStatus===409 && res.code==='GRANT_CONFLICT') {
      await Promise.all([loadRolesAndUsers(), reloadCurrentMembers()]);
      if (!alive.current) return;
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
      await Promise.all([loadRolesAndUsers(), reloadCurrentMembers()]);
      if (!alive.current) return;
      setGrantBusyUserId(null);
      setSaveBanner({kind:'ok', text:revoke ? `已撤销 ${u.display_name} 的准入，旧会话已失效。` :
        `${u.display_name} 的授权已更新（${result.role_name}），请重新登录。`});
      return;
    }
    setGrantBusyUserId(null);
    setSaveBanner({kind:'error', text:`授权结果暂不可用，请刷新核对。${res.requestId ? ' request_id: '+res.requestId : ''}`});
  };

  const credBusy = credAdminBusy || credPendingShared;

  const handleSavePlatformSk = async (e: FormEvent) => {
    e.preventDefault();
    if (credBusy || !platformSkInput.trim()) {
      return;
    }
    const targetKey = sessionCredKey;
    const existingEntry = targetKey ? sessionCredentialStore.get(targetKey) : undefined;
    if (existingEntry?.invalidated || (existingEntry?.pendingWrites ?? 0) > 0) {
      return;
    }
    const writeToken = beginCredentialWrite(targetKey);
    const { generation } = credGuardRef.current.next();
    setCredAdminBusy(true);
    try {
      const res = await bindPlatformCredential({ api_key: platformSkInput });
      finishCredentialWrite(writeToken, res);
      if (!alive.current || !credGuardRef.current.isCurrent(generation) || deny(res)) {
        return;
      }
      if (res.ok && res.data && !writeToken?.entry.invalidated) {
        setPlatformSkInput('');
        setPlatformCred(writeToken?.entry.cred ?? res.data);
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
    } finally {
      if (alive.current) setCredAdminBusy(false);
    }
  };

  const handleUnbindPlatformSk = async () => {
    if (credBusy) return;
    const targetKey = sessionCredKey;
    const existingEntry = targetKey ? sessionCredentialStore.get(targetKey) : undefined;
    if (existingEntry?.invalidated || (existingEntry?.pendingWrites ?? 0) > 0) {
      return;
    }
    const writeToken = beginCredentialWrite(targetKey);
    const { generation } = credGuardRef.current.next();
    setCredAdminBusy(true);
    try {
      const res = await unbindPlatformCredential();
      finishCredentialWrite(writeToken, res);
      if (!alive.current || !credGuardRef.current.isCurrent(generation) || deny(res)) {
        return;
      }
      if (!res.ok) {
        setSaveBanner({ kind: 'error', text: `解绑失败。request_id: ${res.requestId ?? '未知'}` });
        return;
      }
      if (res.data && !writeToken?.entry.invalidated) {
        setPlatformCred(writeToken?.entry.cred ?? res.data);
        setSaveBanner({ kind: 'ok', text: '平台级 LLM SK 已解绑。' });
      }
    } finally {
      if (alive.current) setCredAdminBusy(false);
    }
  };

  const handleRotateKeks = async () => {
    if (credBusy) return;
    setCredAdminBusy(true);
    const { generation } = credGuardRef.current.next();
    const writeToken = beginCredentialWrite(sessionCredKey);
    try {
      const res = await rotateCredentialsKek({});
      finishCredentialWrite(writeToken, {
        ok: res.ok,
        aborted: res.aborted,
        data: null,
        httpStatus: res.httpStatus,
        requestId: res.requestId,
      });
      if (!alive.current || !credGuardRef.current.isCurrent(generation) || deny(res)) {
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
      setSaveBanner({kind:'error',text:operationFailure(res)});
    } finally {
      if (alive.current) setCredAdminBusy(false);
    }
  };

  const handleSaveMembers = async () => {
    const pid = selectedProjectId;
    if (!pid || membersSnapshot.projectId !== pid || !manageableIdsRef.current.has(pid)) {
      return;
    }
    const saveGen = ++membersSaveGenRef.current;
    setSavingMembers(true);
    setConflictBanner(null);
    setSaveBanner(null);
    const { generation, signal } = membersGuardRef.current.next();
    try {
      const res = await updateProjectMembers(pid, {
        expected_version: membersSnapshot.version,
        members: membersSnapshot.draft.map((m) => ({ user_id: m.user_id, role_id: m.role_id })),
      });
      if (!alive.current || !membersGuardRef.current.isCurrent(generation) || signal.aborted) {
        return;
      }
      if (deny(res)) return;
      if (selectedProjectIdRef.current !== pid || !manageableIdsRef.current.has(pid)) {
        return;
      }
      if (res.ok && res.data?.project_id === pid) {
        setMembersSnapshot({
          projectId: pid,
          version: res.data.members_version,
          draft: res.data.items,
          saved: res.data.items,
        });
        void loadRolesAndUsers();
        setSaveBanner({
          kind: 'ok',
          text: `项目 ${pid} 成员已保存（版本 v${res.data.members_version}）`,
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
    } finally {
      if (alive.current && membersSaveGenRef.current === saveGen) {
        setSavingMembers(false);
      }
    }
  };
  const prepareDirectoryNavigation = () => {
    if ((dirty || !!editingUser) && !window.confirm('当前有未保存的成员或授权编辑，切换用户目录页将清空选中的待添加成员与授权编辑态，继续吗？')) {
      return false;
    }
    if (editingUser) {
      clearApprovalDraft(editingUser);
      setEditingUser('');
    }
    if (addUserId) setAddUserId('');
    return true;
  };

  const handleUserSearchSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!prepareDirectoryNavigation()) return;
    const nextSearch = userSearchInput.trim();
    setAppliedUserSearch(nextSearch);
    setUsersPage(1);
    usersPageRef.current = 1;
    appliedUserSearchRef.current = nextSearch;
    void loadUsers(1, nextSearch);
  };

  const handleUserSearchClear = () => {
    if (!prepareDirectoryNavigation()) return;
    setUserSearchInput('');
    setAppliedUserSearch('');
    setUsersPage(1);
    usersPageRef.current = 1;
    appliedUserSearchRef.current = '';
    void loadUsers(1, '');
  };

  const renderUserDirectoryControls = () => (
    <div data-testid="iam-users-directory-bar" className="space-y-2 rounded-xl border border-[var(--line-soft)] bg-[var(--sheet)] p-3">
      <form onSubmit={handleUserSearchSubmit} className="flex flex-wrap items-end gap-2">
        <TextField id="iam-user-search" label="检索用户目录（按页加载）" type="search" maxLength={100}
          data-testid="input-iam-user-search" value={userSearchInput} onValue={setUserSearchInput}
          placeholder="输入用户名或显示名称…" />
        <Button size="sm" type="submit" disabled={usersLoading} data-testid="btn-search-iam-users"
          leadingIcon={<Search size={15} />}>检索</Button>
        {appliedUserSearch && <Button size="sm" variant="ghost" disabled={usersLoading}
          data-testid="btn-clear-iam-user-search" onClick={handleUserSearchClear}>清空筛选</Button>}
        <span className="ml-auto text-[12px] text-[var(--sub)]">
          当前页 {users.length} 名{usersTotal !== undefined ? ` / 共 ${usersTotal} 名` : ''}
        </span>
      </form>
      {usersError && <Notice tone="danger" data-testid="iam-users-error">{usersError}</Notice>}
      <PageControls prefix="iam-users" page={usersPage} totalPages={usersTotalPages} total={usersTotal}
        busy={usersLoading} setPage={update => {
          if (!prepareDirectoryNavigation()) return;
          const next = update(usersPage);
          setUsersPage(next);
          usersPageRef.current = next;
          void loadUsers(next, appliedUserSearch);
        }} />
    </div>
  );

  const confirmBusy = confirmAction?.kind === 'disable-role'
    ? roleToggleBusy
    : confirmAction
      ? credBusy
      : false;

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
    const blocked = usersLoading || dirty || memberBusy || (!adminFlag && user.authorized_projects.some(pid => !manageableIds.has(pid))) ||
      (user.status !== 'active' && !draft.projectIds.length) || !roleIds.has(draft.roleId);
    const label = user.status === 'disabled' ? '重新批准准入' : user.status === 'active' ? '核对授权' : '批准准入';
    return <div className="grid gap-4 lg:grid-cols-[minmax(12rem,1fr)_2fr_auto] lg:items-end">
      <SelectField id={`grant-role-${id}`} label="授予角色" size="medium" data-testid={`select-approve-role-${id}`}
        disabled={usersLoading} value={draft.roleId} onChange={e => change({ roleId: e.target.value })}>
        {!roleIds.has(draft.roleId) && <option value={draft.roleId} disabled>请选择角色</option>}
        {roleOptions}
      </SelectField>
      <fieldset disabled={usersLoading} className="min-w-0">
        <legend className="mb-1 font-medium">授权项目 · 已选 {selected.size} 个</legend>
        <div className="flex max-h-40 flex-wrap gap-2 overflow-auto p-1">
          {!manageableProjects.length && <span className="text-[var(--muted)]">暂无可授权项目</span>}
          {manageableProjects.map(project => {
            const pid = project.project_id;
            const checked = selected.has(pid);
            return <label key={pid} className={`inline-flex min-h-[32px] cursor-pointer items-center gap-2 rounded-lg border px-2.5 ${checked
              ? 'border-[var(--accent)] bg-[var(--tint)] text-[var(--accent)]' : 'border-[var(--control-border)] bg-[var(--sheet)]'}`}>
              <input type="checkbox" disabled={usersLoading} data-testid={`checkbox-approve-project-${id}-${pid}`} checked={checked}
                onChange={() => change({ projectIds: checked ? draft.projectIds.filter(item => item !== pid) : [...draft.projectIds, pid] })} />
              <span>{project.name} · <code>{pid}</code></span>
            </label>;
          })}
        </div>
      </fieldset>
      <div className="flex flex-wrap justify-end gap-2">
        {approvalDrafts[id] && <Button variant="ghost" disabled={usersLoading} onClick={() => clearApprovalDraft(id)}>重置授权草稿</Button>}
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
            data-testid="members-version-badge">v{membersSnapshot.version}</StatusBadge>}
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
          <div className="space-y-4">
            {renderUserDirectoryControls()}
            <fieldset disabled={memberBusy} className="min-w-0 space-y-4">
              <div className="grid gap-3 rounded-xl bg-[var(--rail)] p-4 md:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_auto] md:items-end">
                <SelectField id="add-member-user" label="添加成员" size="medium" data-testid="select-add-member-user"
                  disabled={memberBusy || usersLoading} value={addUserId} onChange={e => setAddUserId(e.target.value)}>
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
                <Button data-testid="btn-add-member-draft" disabled={!addUserId || !roleIds.has(addRoleId) || usersLoading}
                  onClick={handleAddDraftMember} leadingIcon={<UserPlus size={16} />}>加入草稿</Button>
              </div>
              <div data-testid="members-draft-list">
                <MembersTable members={membersSnapshot.draft} admin={adminFlag} actorId={session?.user.user_id} roleIds={roleIds} options={memberOptions}
                  change={(id, role) => setMembersSnapshot(prev => prev.projectId !== selectedProjectId ? prev : {
                    ...prev,
                    draft: prev.draft.map(m => m.user_id === id ? { ...m, role_id: role } : m),
                  })}
                  remove={id => setMembersSnapshot(prev => prev.projectId !== selectedProjectId ? prev : {
                    ...prev,
                    draft: prev.draft.filter(m => m.user_id !== id),
                  })} />
              </div>
              <Toolbar actions={<Button variant="primary" data-testid="btn-save-project-members" loading={savingMembers}
                disabled={!!conflictBanner || rolesLoading || !!rolesError || membersSnapshot.projectId !== selectedProjectId}
                onClick={() => void handleSaveMembers()} leadingIcon={<Save size={16} />}>
                {savingMembers ? '保存中…' : '保存成员变更'}
              </Button>}>
                <span className="text-[var(--sub)]">{selectedProjectId} · {membersSnapshot.draft.length} 名成员</span>
                {dirty && <StatusBadge tone="amber">未保存</StatusBadge>}
              </Toolbar>
            </fieldset>
          </div>
        )}
      </Panel>

      {rolesError && <Notice tone="danger" action={<Button onClick={() => void loadRolesAndUsers()}>刷新目录</Button>}>{rolesError}</Notice>}
      {showAdmissions && <Panel id="rbac-admissions" tabIndex={-1} data-testid="pending-admissions-section" className="space-y-4"
        title="钉钉准入审批与账号撤权" badge={<StatusBadge tone="info">{adminFlag ? '全局授权' : '仅限可管理项目的待准入用户'}</StatusBadge>}
        description="首次登记的普通成员（user）没有项目访问权。批准后须重新登录。全局授权会替换项目范围和所选项目的角色。"
        actions={<Button loading={rolesLoading} disabled={!!grantBusyUserId} leadingIcon={<RefreshCw size={16} />}
          onClick={() => void loadRolesAndUsers()}>{adminFlag ? '刷新全局目录' : '刷新目录'}</Button>}>
        {dirty && <Notice tone="warning">请先保存项目成员草稿，再调整平台准入。</Notice>}
        {(!selectedProjectId || membersLoading || !!membersError) && renderUserDirectoryControls()}
        {rolesLoading ? <RequestStateView state={{ kind: 'loading', label: '正在读取准入目录…' }} /> : rolesError ? null : usersError ? (
          <Notice tone="danger" action={<Button onClick={() => void loadUsers()}>重试加载用户</Button>}>{usersError}</Notice>
        ) : <>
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
                      <td className="w-px"><Button size="sm" aria-expanded={editing} disabled={usersLoading || (!!editingUser && !editing)}
                        onClick={() => { setEditingUser(editing ? '' : user.user_id); clearApprovalDraft(user.user_id); }}>
                        {editing ? '取消修改' : '修改授权'}
                      </Button></td>
                      <td className="w-px border-l border-[var(--line)]"><Button size="sm" variant="danger" disabled={usersLoading || dirty || memberBusy}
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
          onClick={() => {
            roleModalGenRef.current += 1;
            roleCreateGuardRef.current.abort();
            setRoleSubmitting(false);
            setRoleModalError(null);
            setRoleModalOpen(true);
          }}>新建自定义角色</Button>}>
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
          <Button type="submit" variant="primary" disabled={credBusy || !platformSkInput.trim()} data-testid="btn-save-platform-sk">
            {platformCred?.bound ? '替换平台 SK' : '绑定平台 SK'}
          </Button>
        </form>
        <Toolbar className="border-t border-[var(--line)] pt-4" actions={<>
          <Button data-testid="btn-rotate-keks" disabled={credBusy} onClick={() => setConfirmAction({ kind: 'rotate-keks' })}
            leadingIcon={<RefreshCw size={16} />}>执行主密钥轮换</Button>
          {platformCred?.bound && <Button variant="danger" disabled={credBusy} data-testid="btn-unbind-platform-sk"
            onClick={() => setConfirmAction({ kind: 'unbind-sk' })}>解绑</Button>}
        </>}>
          <span className="text-[var(--sub)]">主密钥轮换按主键顺序重加密并逐条回读验真。</span>
        </Toolbar>
        {rotationResult && <Notice data-testid="rotation-run-summary">
          <code>run_id={rotationResult.run_id} · status={rotationResult.status} · verified={rotationResult.verified_count}/{rotationResult.total_count}</code>
        </Notice>}
      </Panel>}

      <AccessibleModal
        open={!!confirmAction}
        tone={confirmAction?.kind === 'rotate-keks' ? 'default' : 'danger'}
        testId={confirmAction?.kind === 'unbind-sk'
          ? 'unbind-platform-sk-confirm-modal'
          : confirmAction?.kind === 'rotate-keks'
            ? 'rotate-keks-confirm-modal'
            : confirmAction?.kind === 'disable-role'
              ? 'disable-role-confirm-modal'
              : undefined}
        title={confirmAction?.kind === 'unbind-sk'
          ? '确认解绑平台级 LLM SK'
          : confirmAction?.kind === 'rotate-keks'
            ? '确认执行主密钥轮换'
            : confirmAction?.kind === 'disable-role'
              ? '确认停用角色'
              : ''}
        description={confirmAction?.kind === 'unbind-sk'
          ? '解绑后后台构建、蒸馏与平台级模型调用将立即失去默认密钥，确认继续？'
          : confirmAction?.kind === 'rotate-keks'
            ? '将按主键顺序重加密平台及个人凭据并逐条回读验真，建议在低峰期执行。'
            : confirmAction?.kind === 'disable-role'
              ? `停用角色 ${confirmAction.role.name} (${confirmAction.role.role_id}) 后，不仅无法新分配该角色，已绑定该角色的项目成员或平台账号权限也将同步失效或受限。`
              : undefined}
        onClose={() => { if (!confirmBusy) setConfirmAction(null); }}
        footer={<>
          <Button data-initial-focus data-testid="btn-cancel-rbac-confirm" disabled={confirmBusy}
            onClick={() => setConfirmAction(null)}>取消</Button>
          {confirmAction && <Button
            variant={confirmAction.kind === 'rotate-keks' ? 'primary' : 'danger'}
            disabled={confirmBusy}
            data-testid={confirmAction.kind === 'unbind-sk'
              ? 'btn-confirm-unbind-platform-sk'
              : confirmAction.kind === 'rotate-keks'
                ? 'btn-confirm-rotate-keks'
                : 'btn-confirm-disable-role'}
            onClick={() => {
              const action = confirmAction;
              setConfirmAction(null);
              if (action.kind === 'unbind-sk') void handleUnbindPlatformSk();
              else if (action.kind === 'rotate-keks') void handleRotateKeks();
              else void executeToggleRoleEnabled(action.role);
            }}
          >
            {confirmAction.kind === 'unbind-sk'
              ? '确认解绑'
              : confirmAction.kind === 'rotate-keks'
                ? '确认轮换'
                : '确认停用'}
          </Button>}
        </>}
      >
        <Notice tone="warning">
          {confirmAction?.kind === 'unbind-sk'
            ? '解绑操作不可撤销，如需恢复请重新绑定新密钥。'
            : confirmAction?.kind === 'rotate-keks'
              ? '轮换过程中请勿重复触发，系统将输出验真统计结果。'
              : confirmAction?.kind === 'disable-role'
                ? '已持有该角色的账号权限将立即受限；如需恢复，可在角色矩阵中随时重新启用该自定义角色。'
                : null}
        </Notice>
      </AccessibleModal>

      <AccessibleModal open={roleModalOpen} title="新建自定义角色" maxWidthClass="max-w-2xl"
        description="从九项标准权限码中选择该角色可持有的权限范围。" onClose={() => { if (!roleSubmitting) roleExit.dismiss(); }}
        footer={<>
          <Button disabled={roleSubmitting} onClick={roleExit.dismiss}>取消</Button>
          <Button type="submit" form="create-role" variant="primary" loading={roleSubmitting} disabled={roleSubmitting}
            data-testid="btn-submit-create-role">{roleSubmitting ? '创建中…' : '创建角色'}</Button>
        </>}>
        <form id="create-role" onSubmit={handleCreateRole}>
          <fieldset disabled={roleSubmitting} className="space-y-4">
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
          </fieldset>
        </form>
      </AccessibleModal>
      {roleExit.confirmation}
    </div>
  );
}
