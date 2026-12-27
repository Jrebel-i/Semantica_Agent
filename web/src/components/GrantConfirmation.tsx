import { useEffect, useState } from 'react';
import { listProjectMembers, listRoles, listUsers, type IamUserItem, type RoleItem } from '../lib/iamApi';
import { AccessibleModal } from './AccessibleModal';
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';

export type GrantReview = { user: IamUserItem; roleId: string; projectIds: string[]; revoke: boolean };

function sameRoleAccess(a?: RoleItem, b?: RoleItem): boolean {
  if (!a || !b || a.role_id !== b.role_id || a.enabled !== b.enabled) return false;
  if (a.permissions.length !== b.permissions.length) return false;
  const left = [...a.permissions].sort();
  const right = [...b.permissions].sort();
  return left.every((code, idx) => code === right[idx]);
}

// Directory entries carry the platform role only. Read each affected membership before replacing it.
export function GrantConfirmation({ review, roles, busy, close, confirm, deny }: {
  review: GrantReview;
  roles: RoleItem[];
  busy: boolean;
  close: () => void;
  confirm: (expected:Record<string,string>) => void;
  deny: (response: { httpStatus: number; requestId: string | null }) => boolean;
}) {
  const { user, roleId, projectIds, revoke } = review;
  const selected = new Set(projectIds);
  const [previous, setPrevious] = useState<Map<string, string> | null>(null);
  const [error, setError] = useState('');
  const currentRole = roles.find(role => role.role_id === user.role_id);
  const nextRole = roles.find(role => role.role_id === roleId);
  useEffect(() => {
    const controller = new AbortController();
    async function check() {
      const rolesResult = await listRoles(controller.signal);
      if (controller.signal.aborted || deny(rolesResult)) return;
      if (!rolesResult.ok || !Array.isArray(rolesResult.data?.items)) {
        setError('无法核对平台角色最新权限，请关闭并刷新目录。' + (rolesResult.requestId ? ' request_id: ' + rolesResult.requestId : ''));
        return;
      }
      const freshCurrent = rolesResult.data.items.find(role => role.role_id === user.role_id);
      const freshNext = rolesResult.data.items.find(role => role.role_id === roleId);
      if ((user.status === 'active' && !sameRoleAccess(currentRole, freshCurrent)) ||
        (!revoke && (!freshNext?.enabled || !sameRoleAccess(nextRole, freshNext)))) {
        setError('平台角色权限已变化，请关闭并刷新目录后重新确认。' + (rolesResult.requestId ? ' request_id: ' + rolesResult.requestId : ''));
        return;
      }
      let current:IamUserItem|undefined;
      for(let page=1; ;page++) {
        const result=await listUsers({search:user.username,page},controller.signal);
        if(controller.signal.aborted || deny(result)) return;
        const directory=result.data;
        if(result.ok && Array.isArray(directory?.items)) {
          current=directory.items.find(row=>row.user_id===user.user_id);
          if(!current && page<directory.total_pages) continue;
        }
        if(!current || current.status!==user.status || current.role_id!==user.role_id || !Array.isArray(current.authorized_projects)) {
          setError('无法核对成员当前准入状态，请关闭并刷新目录。'+(result.requestId?' request_id: '+result.requestId:''));
          return;
        }
        break;
      }
      const memberRoles = new Map<string, string>();
      for (const id of current.authorized_projects) {
        const result = await listProjectMembers(id, controller.signal);
        if (controller.signal.aborted || deny(result)) return;
        const member = result.data?.items?.find(row => row.user_id === user.user_id);
        if (!result.ok || result.data?.project_id !== id || !member?.role_id) {
          setError(`无法核对 ${id} 的成员角色，请关闭后刷新目录。${result.requestId ? ' request_id: ' + result.requestId : ''}`);
          return;
        }
        memberRoles.set(id, member.role_id);
      }
      setPrevious(memberRoles);
    }
    void check();
    return () => controller.abort();
  }, [user, roleId, revoke, currentRole, nextRole, deny]);
  const affected = Array.from(new Set([...(previous?.keys() ?? []), ...selected]));
  const wasGlobal = user.status === 'active' && currentRole?.enabled && currentRole.permissions.includes('admin:platform');
  const willBeGlobal = !revoke && nextRole?.enabled && nextRole.permissions.includes('admin:platform');
  const scopeUnknown = (user.status === 'active' && !currentRole) || (!revoke && !nextRole?.enabled);
  const allProjects = '全部项目（平台管理员全局访问）';
  const before = wasGlobal ? allProjects : user.status === 'active' ? (currentRole?.enabled ? '按项目授权' : '角色已停用（无全局访问）') : '无访问权限';
  const after = willBeGlobal ? allProjects : revoke ? '无访问权限' : '按项目授权';
  const scopeChange = wasGlobal
    ? revoke ? '撤销全局管理员' : willBeGlobal ? '保留全局访问' : '降权为按项目'
    : willBeGlobal ? '升权为全局' : null;
  const removed = affected.filter(id => !selected.has(id)).length;
  const confirmLabel = revoke ? '确认撤销' : user.status === 'disabled' ? '确认重新授权'
    : user.status === 'active' ? '确认替换' : '确认批准';
  return (
    <AccessibleModal open maxWidthClass="max-w-xl" tone={revoke ? 'danger' : 'default'}
      title={revoke ? '撤销平台准入' : '确认替换授权范围'} onClose={() => !busy && close()}
      description={revoke ? '撤销后旧会话立即失效。重授须重新选择项目和角色，成员需重新登录。' :
        '全局授权将统一替换所选项目的角色，未勾选的原项目将移除。只调整一个项目请返回「项目成员」。批准后请成员重新登录。'}
      footer={<>
        <Button data-initial-focus disabled={busy} onClick={close}>取消</Button>
        {previous && !scopeUnknown && <Button variant={revoke ? 'danger' : 'primary'} loading={busy}
          onClick={() => confirm(Object.fromEntries(previous))}>{confirmLabel}</Button>}
      </>}>
      <div className="space-y-4 text-[14px] [overflow-wrap:anywhere]">
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 rounded-xl bg-[var(--rail)] p-4">
          <dt className="text-[var(--sub)]">受影响用户</dt>
          <dd className="font-semibold">{user.display_name} (@{user.username}) · {user.user_id}</dd>
          <dt className="text-[var(--sub)]">平台角色</dt>
          <dd>{user.role_id} → {revoke ? '已撤销' : roleId}</dd>
          {!scopeUnknown && !error && <>
            <dt className="text-[var(--sub)]">有效访问范围</dt>
            <dd>{before} → {after}</dd>
          </>}
        </dl>
        {scopeUnknown ? <Notice tone="danger">无法核对平台角色权限，请关闭并刷新目录。</Notice>
          : !error && scopeChange && <Notice tone={wasGlobal && willBeGlobal ? 'info' : 'warning'} title={scopeChange}>
            {willBeGlobal ? '全局访问不受下方显式项目成员列表限制。' : '将失去平台管理与所有项目的全局访问权限。'}
          </Notice>}
        {error ? <Notice tone="danger">{error}</Notice> : !previous ? <Notice>正在核对项目角色…</Notice> : <>
          <div role="status" className="flex flex-wrap items-center gap-2 font-medium">
            {!scopeUnknown && !scopeChange && <span>涉及 {affected.length} 个项目</span>}
            <span>显式项目成员数：{previous.size} → {selected.size}</span>
            <StatusBadge tone={removed ? 'danger' : 'neutral'}>移除 {removed} 个</StatusBadge>
          </div>
          {affected.length > 0 && <ul className="divide-y divide-[var(--line)]">
            {affected.map(id => <li key={id} className="flex items-center justify-between gap-3 py-2">
              <span className="font-mono text-[13px]">{id} · {previous.get(id) ?? '未加入'} → {selected.has(id) ? roleId : '移除'}</span>
              <StatusBadge tone={!selected.has(id) ? 'danger' : previous.has(id) ? 'neutral' : 'green'}>
                {!selected.has(id) ? '移出项目' : !previous.has(id) ? '新增' : previous.get(id) === roleId ? '不变' : '变更'}
              </StatusBadge>
            </li>)}
          </ul>}
        </>}
      </div>
    </AccessibleModal>
  );
}
