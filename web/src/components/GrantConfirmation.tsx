import { useEffect, useState } from 'react';
import { listProjectMembers, listUsers, type IamUserItem } from '../lib/iamApi';
import { AccessibleModal } from './AccessibleModal';

export type GrantReview = { user: IamUserItem; roleId: string; projectIds: string[]; revoke: boolean };

// Directory entries carry the platform role only. Read each affected membership before replacing it.
export function GrantConfirmation({ review, busy, close, confirm, deny }: {
  review: GrantReview;
  busy: boolean;
  close: () => void;
  confirm: (expected:Record<string,string>) => void;
  deny: (response: { httpStatus: number; requestId: string | null }) => boolean;
}) {
  const { user, roleId, projectIds, revoke } = review;
  const selected = new Set(projectIds);
  const [previous, setPrevious] = useState<Map<string, string> | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    async function check() {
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
      const roles = new Map<string, string>();
      for (const id of current.authorized_projects) {
        const result = await listProjectMembers(id, controller.signal);
        if (controller.signal.aborted || deny(result)) return;
        const member = result.data?.items?.find(row => row.user_id === user.user_id);
        if (!result.ok || result.data?.project_id !== id || !member?.role_id) {
          setError(`无法核对 ${id} 的成员角色，请关闭后刷新目录。${result.requestId ? ' request_id: ' + result.requestId : ''}`);
          return;
        }
        roles.set(id, member.role_id);
      }
      setPrevious(roles);
    }
    void check();
    return () => controller.abort();
  }, [user, deny]);
  return <AccessibleModal open title={revoke ? '撤销平台准入' : '确认替换授权范围'} onClose={() => !busy && close()}>
    <div className="space-y-3 text-sm [overflow-wrap:anywhere]">
      <p>{user.display_name} (@{user.username}) · 平台角色 {user.role_id} → {revoke ? '已撤销' : roleId}</p>
      <p>{revoke ? '撤销后旧会话立即失效。重授须重新选择项目和角色，成员需重新登录。' :
        '以下项目角色将统一替换，未勾选的原项目将移除。只调整一个项目请返回「项目成员」。批准后请成员重新登录。'}</p>
      {error ? <p role="alert">{error}</p> : !previous ? <p role="status">正在核对项目角色…</p> :
        <ul className="divide-y divide-[var(--line)]">{Array.from(new Set([...previous.keys(), ...selected]), id =>
          <li key={id} className="py-2">{id} · {previous.get(id) ?? '未加入'} → {selected.has(id) ? roleId : '移除'}</li>)}</ul>}
      <div className="flex flex-wrap justify-end gap-3">
        <button data-initial-focus disabled={busy} onClick={close}>取消</button>
        {previous && <button disabled={busy} className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white" onClick={()=>confirm(Object.fromEntries(previous))}>
          {revoke ? '确认撤销' : user.status === 'disabled' ? '确认重新授权' : user.status === 'active' ? '确认替换' : '确认批准'}
        </button>}
      </div>
    </div>
  </AccessibleModal>;
}
