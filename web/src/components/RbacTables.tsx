import { Lock, Trash2 } from 'lucide-react';
import type { ReactNode } from 'react';
import type { PermissionCatalogItem, ProjectMemberItem, RoleItem } from '../lib/iamApi';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { IconButton } from './ui/IconButton';
import { StatusBadge } from './ui/StatusBadge';
import { TableContainer } from './ui/TableContainer';

type Member = Pick<ProjectMemberItem, 'user_id' | 'display_name' | 'username' | 'role_id'>;

export function AccountName({ account }: { account: Pick<Member, 'display_name' | 'username'> }) {
  return <div className="flex items-center gap-3 text-left">
    <span aria-hidden className="grid size-8 shrink-0 place-items-center rounded-full bg-[var(--tint)] font-semibold text-[var(--accent)]">
      {(account.display_name || account.username)?.[0]}
    </span>
    <div>
      <div className="font-medium">{account.display_name}</div>
      <div className="font-mono text-[12px] font-normal text-[var(--muted)]">@{account.username}</div>
    </div>
  </div>;
}

export function MembersTable({ members, admin, actorId, roleIds, options, change, remove }: {
  members: Member[];
  admin: boolean;
  actorId?: string;
  roleIds: Set<string>;
  options: ReactNode;
  change: (id: string, role: string) => void;
  remove: (id: string) => void;
}) {
  if (!members.length) return <EmptyState title="当前项目暂无成员记录。" description="选择已准入用户和项目内角色，加入草稿后保存。" />;
  return <TableContainer aria-label="项目成员名单" stickyHeader className="max-h-[52dvh]">
    <table aria-label="项目成员" className="min-w-[480px]">
      <thead><tr><th scope="col">成员</th><th scope="col">项目内角色</th><th scope="col" className="text-right">移出项目</th></tr></thead>
      <tbody>{members.map(member => {
        const { user_id: id, role_id: role } = member;
        const protectedRole = !admin && (id === actorId || !roleIds.has(role));
        return <tr key={id} data-testid={`member-row-${id}`}>
          <th scope="row"><AccountName account={member} /></th>
          <td>{protectedRole ? (
            <StatusBadge tone="neutral" icon={<Lock size={14} />} data-testid={`member-protected-${id}`}>
              {role}（不可降权/移除）
            </StatusBadge>
          ) : (
            <select aria-label={`${member.display_name} 角色`} className="wb-field min-h-[32px] max-w-xs"
              data-testid={`member-role-select-${id}`} value={role} onChange={e => change(id, e.target.value)}>
              {!roleIds.has(role) && <option disabled value={role}>{role}</option>}
              {options}
            </select>
          )}</td>
          <td className="text-right">{!protectedRole && <IconButton label={`移除 ${member.display_name}`} variant="danger"
            data-testid={`btn-remove-member-${id}`} onClick={() => remove(id)}><Trash2 size={16} /></IconButton>}</td>
        </tr>;
      })}</tbody>
    </table>
  </TableContainer>;
}

export function RoleMatrix({ roles, catalog, admin, toggle }: {
  roles: RoleItem[];
  catalog: PermissionCatalogItem[];
  admin: boolean;
  toggle: (role: RoleItem) => void;
}) {
  if (!roles.length) return <EmptyState title="暂无角色记录" />;
  const columns = new Map(catalog.map(item => [item.code, item.label]));
  for (const role of roles) {
    for (const code of role.permissions) if (!columns.has(code)) columns.set(code, '');
  }
  return <TableContainer aria-label="角色权限对照" stickyHeader className="max-h-[60dvh]">
    <table aria-label="角色与九项标准权限矩阵">
      <caption className="sticky left-0 bg-[var(--sheet)] px-4 py-3 text-left text-[var(--sub)]">
        展示显式权限码；含 <code>admin:platform</code> 的角色具备全平台与所有项目有效权限。
      </caption>
      <thead><tr>
        <th scope="col" className="sticky left-0 min-w-44 bg-[var(--rail)]">角色 / ID</th>
        <th scope="col" className="min-w-24">状态</th>
        {Array.from(columns, ([code, label]) => <th scope="col" className="min-w-32 text-center" key={code}>
          {label}<code className="block text-[12px] font-normal text-[var(--sub)]">{code}</code>
        </th>)}
        {admin && <th scope="col" className="whitespace-nowrap">操作</th>}
      </tr></thead>
      <tbody>{roles.map(role => <tr key={role.role_id} data-testid={`role-card-${role.role_id}`}>
        <th scope="row" className="sticky left-0 max-w-64 bg-[var(--sheet)] text-left font-medium">
          {role.name}<code className="block text-[12px] text-[var(--sub)]">{role.role_id}</code>
          {role.description && <p className="text-[12px] font-normal text-[var(--muted)]">{role.description}</p>}
        </th>
        <td><StatusBadge tone={role.enabled ? 'green' : 'neutral'}>{role.enabled ? '已启用' : '已停用'}</StatusBadge></td>
        {Array.from(columns.keys(), code => <td key={code} className="text-center">
          {role.permissions.includes(code) ? <StatusBadge tone="green">已授予</StatusBadge> : <span className="text-[var(--muted)]">未授予</span>}
        </td>)}
        {admin && <td>{role.is_builtin ? <StatusBadge tone="neutral" icon={<Lock size={14} />}>
          {role.role_id === 'admin' ? '受保护' : '内置'}
        </StatusBadge> : <Button size="sm" variant={role.enabled ? 'danger' : 'secondary'} onClick={() => toggle(role)}>
          {role.enabled ? '停用' : '启用'}
        </Button>}</td>}
      </tr>)}</tbody>
    </table>
  </TableContainer>;
}
