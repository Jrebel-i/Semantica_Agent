import type { PermissionCatalogItem } from '../lib/iamApi';
import { managedWarehouse } from '../test/projectFixtures';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { activeSessionResponse, jsonResponse, okResponse, systemResponses } from '../test/httpFixtures';
import { App } from '../App';
import { apiRequest, AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

const versionAndReady = systemResponses('0006_rbac_and_member_versions');

const permissionCatalog: PermissionCatalogItem[] = [
  ['ask:chat', '问数对话与取数', '/ask · /api/v1/chat/*', '发起和恢复问数对话、澄清口径及触发本人授权的只读取数'],
  ['personal:workspace', '个人工作空间与凭据', '/settings · /api/v1/me/*', '维护个人模型凭据、DTB Dev Key、个人 Skill 与项目 SA'],
  ['knowledge:assets', '知识资产工程', '/knowledge · /api/v1/knowledge/*', '导入 A 区文档、查看 B 区数仓血缘、编辑 C 区语义与物理映射'],
  ['builds:manage', '构建与同步调度', '/builds · /api/v1/builds/*', '触发双轨知识构建、DTB 元数据定时拉取与发布快照回滚'],
  ['retrieval:debug', '四路检索调试', '/retrieval · /api/v1/retrieval/*', '使用混合检索调试台核查召回分数、版本与证据引用'],
  ['distill:manage', '知识蒸馏与审校', '/distillation · /api/v1/distillation/*', '审核纠错、知识缺口与演化草案并推进至人工批核'],
  ['eval:manage', '工单与效果评测', '/tickets · /evaluation · /api/v1/eval/*', '管理点赞工单、审定金标题库及运行版本对比评测'],
  ['iam:grant_users', '准入与项目成员授权', '/governance · /api/v1/iam/* · /projects/*/members', '在获授权的项目范围内审批成员准入及维护项目成员列表'],
  ['admin:platform', '平台全局管理', '/governance · /api/v1/admin/* · /projects · /iam/roles', '创建或归档项目、编辑平台角色权限、管理运行器与平台密钥'],
].map(([code, label, module, description]) => ({ code, label, module, description }));

describe('RBAC navigation, deep-link enforcement, and concurrent member editing', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'jwt_token');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each(['focus', '403', 'visibilitychange'])('rechecks access on %s and forgets the old user on cross-tab logout', async trigger => {
    window.history.pushState({}, '', '/p/dw_alpha/knowledge/semantics');
    let allowed = true;
    let sessionReads = 0;
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/restricted')) return jsonResponse({code: 'IAM_PERMISSION_DENIED'}, 403);
      if (url.includes('/auth/session')) {
        sessionReads++;
        return jsonResponse({ code: 'OK', data: {
          session_id: 'active-session',
          user: { user_id: 'alice', display_name: '合成成员', status: 'active',
            permissions: ['knowledge:assets'] },
          authorized_projects: allowed ? [{project_id: 'dw_alpha', name: '仅甲项目',
            effective_permissions: ['knowledge:assets']}] : [],
        }});
      }
      if (url.endsWith('/projects')) return jsonResponse({code: 'OK', data: {items: allowed ? [
        {project_id:'dw_alpha',name:'仅甲项目',status:'active',type:'warehouse'}] : []}});
      return versionAndReady(url);
    });
    render(<App />);
    expect(await screen.findByRole('link', {name: '语义资产'})).toBeVisible();
    allowed = false;
    if (trigger === 'focus') {
      fireEvent(window, new Event('focus'));
    } else if (trigger === 'visibilitychange') {
      const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
      try {
        const before = sessionReads;
        fireEvent(document, new Event(trigger));
        expect(sessionReads).toBe(before);
        hidden.mockReturnValue(false);
        fireEvent(document, new Event(trigger));
        await waitFor(() => expect(sessionReads).toBe(before + 1));
      } finally {
        hidden.mockRestore();
      }
    } else {
      await apiRequest('/api/v1/restricted');
    }
    await waitFor(()=>expect(screen.getByTestId('state-forbidden')).toBeVisible());
    expect(screen.queryByRole('link', {name: '语义资产'})).toBeNull();
    window.localStorage.removeItem(AUTH_TOKEN_STORAGE_KEY);
    fireEvent(window, new StorageEvent('storage', { key: AUTH_TOKEN_STORAGE_KEY }));
    expect(await screen.findByTestId('btn-login-submit')).toBeVisible();
    expect(screen.queryByTestId('state-forbidden')).toBeNull();
  });

  it('hides platform & engineering menus for ordinary user and blocks unauthorized deep links', async () => {
    window.history.pushState({}, '', '/governance');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(activeSessionResponse('req_sess_user', {
            session_id: 'sess_u1',
            user: {
              user_id: 'usr_1', username: 'biz-user', display_name: '普通问数成员',
              role_id: 'user', role_name: '业务问数成员',
              permissions: ['ask:chat', 'personal:workspace'],
            },
            authorized_projects: [
              { project_id: 'dw_alpha', name: '数仓甲', effective_permissions: ['ask:chat', 'personal:workspace'] },
            ],
          }));
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(okResponse('req_p_u1', { items: [], total: 0 }));
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('state-forbidden')).toHaveTextContent('IAM_PERMISSION_DENIED');
    });
    expect(screen.queryByRole('link', { name: '权限与运维' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: '知识资产' })).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: '返回问数' })).toBeInTheDocument();
    expect(screen.getByTitle('打开个人设置')).toBeInTheDocument();
  });

  it.each([
    { from: 'user', to: 'ops_global', change: '升权为全局', before: '按项目授权', after: '全部项目（平台管理员全局访问）', count: '1 → 1' },
    { from: 'ops_global', to: 'user', change: '降权为按项目', before: '全部项目（平台管理员全局访问）', after: '按项目授权', count: '1 → 1' },
    { from: 'ops_global', to: null, change: '撤销全局管理员', before: '全部项目（平台管理员全局访问）', after: '无访问权限', count: '0 → 0' },
  ])('previews custom platform scope independently of memberships: $change', async ({ from, to, change, before, after, count }) => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const account = { user_id: 'dt', username: 'dt', display_name: '授权对象', auth_method: 'dingtalk', status: 'active',
      role_id: from, role_name: from, authorized_projects: to ? [project.project_id] : [] };
    const roles = ['user', 'ops_global'].map(role_id => ({ role_id, name: role_id, enabled: true, is_builtin: false,
      permissions: role_id === 'ops_global' ? ['ask:chat', 'admin:platform'] : ['ask:chat'] }));
    window.history.pushState({}, '', '/governance?tab=rbac');
    vi.stubGlobal('fetch', async (path: string) => {
      if (path.endsWith('/auth/session')) return activeSessionResponse('session', {
        session_id: 's1', user: { user_id: 'operator', username: 'operator', display_name: '管理员',
          role_id: 'admin', role_name: '平台管理员', permissions: ['admin:platform'] },
      });
      if (path.endsWith('/projects')) return okResponse('projects', { items: [project] });
      if (path.endsWith('/iam/roles')) return okResponse('roles', { items: roles, permission_catalog: [] });
      if (path.includes('/iam/users')) return okResponse('users', { items: [account], total_pages: 1 });
      if (path.endsWith('/members')) return okResponse('members', {
        project_id: project.project_id, members_version: 1, items: to ? [account] : [],
      });
      return versionAndReady(path);
    });
    render(<App />);
    if (to) {
      await user.click(await screen.findByText('修改授权'));
      await user.selectOptions(screen.getByTestId('select-approve-role-dt'), to);
      await user.click(screen.getByText('核对授权'));
    } else {
      await user.click(await screen.findByTestId('btn-revoke-user-dt'));
    }
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText(to ? '确认替换' : '确认撤销');
    expect(dialog).toHaveTextContent(change);
    expect(dialog).toHaveTextContent(`${before} → ${after}`);
    expect(dialog).toHaveTextContent(`显式项目成员数：${count}`);
    expect(dialog).not.toHaveTextContent(/涉及 \d+ 个项目/);
  });

  it('blocks confirmation when target role permissions escalate to admin:platform under the same role_id', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const account = { user_id: 'dt', username: 'dt', display_name: '授权对象', auth_method: 'dingtalk', status: 'active',
      role_id: 'user', role_name: 'user', authorized_projects: [project.project_id] };
    let escalated = false;
    window.history.pushState({}, '', '/governance?tab=rbac');
    vi.stubGlobal('fetch', async (path: string) => {
      if (path.endsWith('/auth/session')) return activeSessionResponse('session', {
        session_id: 's1', user: { user_id: 'operator', username: 'operator', display_name: '管理员',
          role_id: 'admin', role_name: '平台管理员', permissions: ['admin:platform'] },
      });
      if (path.endsWith('/projects')) return okResponse('projects', { items: [project] });
      if (path.endsWith('/iam/roles')) {
        const customPerms = escalated ? ['ask:chat', 'admin:platform'] : ['ask:chat'];
        return okResponse('roles', {
          items: [
            { role_id: 'user', name: 'user', enabled: true, is_builtin: true, permissions: ['ask:chat'] },
            { role_id: 'custom_ops', name: 'custom_ops', enabled: true, is_builtin: false, permissions: customPerms },
          ],
          permission_catalog: [],
        });
      }
      if (path.includes('/iam/users')) return okResponse('users', { items: [account], total_pages: 1 });
      if (path.endsWith('/members')) return okResponse('members', {
        project_id: project.project_id, members_version: 1, items: [account],
      });
      return versionAndReady(path);
    });
    render(<App />);
    await user.click(await screen.findByText('修改授权'));
    await user.selectOptions(screen.getByTestId('select-approve-role-dt'), 'custom_ops');
    escalated = true;
    await user.click(screen.getByText('核对授权'));
    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByText(/平台角色权限已变化/)).toBeVisible();
    expect(within(dialog).queryByText('有效访问范围')).toBeNull();
    expect(within(dialog).queryByText('升权为全局')).toBeNull();
    expect(within(dialog).queryByRole('button', { name: '确认替换' })).toBeNull();
  });

  it('keeps single-project role changes local, previews all replaced memberships and withdraws on denial',async()=>{
    const user=userEvent.setup();
    const projects=['proj_alpha','proj_beta'].map(project_id=>({project_id,name:project_id,type:'warehouse',status:'active'}));
    const account={user_id:'dt',username:'dt',display_name:'跨项目成员',auth_method:'dingtalk',status:'active',
      role_id:'user',role_name:'普通成员',authorized_projects:projects.map(p=>p.project_id)};
    const writes:string[]=[];
    const submitted:Record<string,unknown>[]=[];
    let added=false;
    let alphaRole='user';
    window.history.pushState({},'','/governance?tab=rbac');
    vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
      const ok=(data:unknown)=>jsonResponse({code:'OK',data});
      if(path.endsWith('/auth/session'))return ok({session_id:'s1',user:{user_id:'admin',status:'active',permissions:['admin:platform']},authorized_projects:[]});
      if(path.endsWith('/projects'))return ok({items:projects});
      if(path.endsWith('/iam/roles'))return ok({items:['user','reviewer'].map(role_id=>({role_id,name:role_id,enabled:true,permissions:[]})),permission_catalog:[]});
      if(path.includes('/iam/users'))return ok({items:[{...account,authorized_projects:added ? [...account.authorized_projects,'proj_y'] : path.includes('search=') ? account.authorized_projects : ['proj_alpha']}],total_pages:1});
      if(init.method!=='GET') writes.push(path);
      if(path.endsWith('/members')){
        const project_id=path.split('/').at(-2);
        if(init.method==='PUT')alphaRole=JSON.parse(String(init.body)).members[0].role_id;
        return ok({project_id,members_version:1,items:[{...account,role_id:project_id==='proj_alpha'?alphaRole:'user'}]});
      }
      if(path.endsWith('/dingtalk-grants')){
        submitted.push(JSON.parse(String(init.body)));
        if(!added){
          added=true;
          return jsonResponse({code:'GRANT_CONFLICT',request_id:'grant-race'},409);
        }
        return jsonResponse({code:'FORBIDDEN',message:'hidden-marker',request_id:'denied-grant'},403);
      }
      return versionAndReady(path);
    }));
    render(<App/>);
    await user.selectOptions(await screen.findByTestId('member-role-select-dt'),'reviewer');
    await user.click(screen.getByText('保存成员变更'));
    await screen.findByText(/成员已保存/);
    expect(writes).toEqual(['/api/v1/projects/proj_alpha/members']);
    expect(screen.getByTestId('platform-credentials-section')).toBeVisible();
    expect(screen.getByTestId('btn-rotate-keks')).toBeVisible();
    await user.click(screen.getByTestId('btn-open-create-role'));
    await user.type(screen.getByLabelText('角色名称'), '草稿');
    await user.keyboard('{Escape}');
    expect(screen.getAllByRole('dialog').at(-1)).toHaveAccessibleName('放弃未保存的更改？');
    await user.click(screen.getByText('放弃更改'));
    await user.click(screen.getByText('修改授权'));
    expect(screen.getByTestId('checkbox-approve-project-dt-proj_beta')).not.toBeChecked();
    const trigger=screen.getByText('核对授权').closest('button')!;
    await user.click(trigger);
    await screen.findByText('proj_alpha · reviewer → user');
    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveTextContent('proj_beta · user → 移除');
    expect(dialog).toHaveTextContent('涉及 2 个项目');
    expect(dialog).toHaveTextContent('移除 1 个');
    expect(screen.getByRole('button', { name: '取消' })).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(trigger).toHaveFocus();
    expect(writes).toHaveLength(1);
    await user.click(trigger);
    await user.click(await screen.findByText('确认替换'));
    expect(await screen.findByRole('alert')).toHaveTextContent('grant-race');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(submitted).toHaveLength(1);
    expect(submitted[0]).toMatchObject({expected_memberships:{proj_alpha:'reviewer',proj_beta:'user'}});
    await user.click(screen.getByText('核对授权'));
    expect(await screen.findByText('proj_y · user → 移除')).toBeVisible();
    await user.click(await screen.findByText('确认替换'));
    expect(submitted[1]).toMatchObject({expected_memberships:{proj_alpha:'reviewer',proj_beta:'user',proj_y:'user'}});
    await waitFor(()=>expect(screen.getByRole('alert')).toHaveTextContent('denied-grant'));
    expect(screen.queryAllByText('跨项目成员')).toHaveLength(0);
    expect(screen.queryByText('hidden-marker')).toBeNull();
    expect(writes).toEqual(['/api/v1/projects/proj_alpha/members','/api/v1/iam/dingtalk-grants','/api/v1/iam/dingtalk-grants']);
  });

  it('scopes project manager governance view and preserves draft on 409 member conflict', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/governance');

    const managedProj = managedWarehouse('dw_alpha');

    let putAttempt = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || 'GET').toUpperCase();

        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(activeSessionResponse('req_sess_maint', {
            session_id: 'sess_m1',
            user: {
              user_id: 'usr_maint', username: 'maint-a', display_name: '项目管理员甲',
              role_id: 'maintainer', role_name: '知识与项目维护者',
              permissions: [
                'ask:chat',
                'personal:workspace',
                'knowledge:assets',
                'builds:manage',
                'retrieval:debug',
                'distill:manage',
                'eval:manage',
                'iam:grant_users',
              ],
            },
            authorized_projects: [
              {
                project_id: 'dw_alpha', name: '数仓甲',
                effective_permissions: [
                  'ask:chat',
                  'personal:workspace',
                  'knowledge:assets',
                  'iam:grant_users',
                ],
              },
            ],
          }));
        }
        if (url.endsWith('/api/v1/projects') && method === 'GET') {
          return Promise.resolve(okResponse('req_proj_list', { items: [managedProj], total: 1 }));
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', {
            items: [
              {
                role_id: 'admin',
                name: '平台管理员',
                description: 'full',
                permissions: ['admin:platform', 'ask:chat'],
                is_builtin: true,
                enabled: true,
                version: 1,
                updated_at_utc: '2026-12-14T00:00:00Z',
              },
              {
                role_id: 'maintainer',
                name: '知识与项目维护者',
                description: 'project manager',
                permissions: [
                  'ask:chat',
                  'personal:workspace',
                  'knowledge:assets',
                  'iam:grant_users',
                ],
                is_builtin: true,
                enabled: true,
                version: 1,
                updated_at_utc: '2026-12-14T00:00:00Z',
              },
              {
                role_id: 'user',
                name: '业务问数成员',
                description: 'chat',
                permissions: ['ask:chat', 'personal:workspace'],
                is_builtin: true,
                enabled: true,
                version: 1,
                updated_at_utc: '2026-12-14T00:00:00Z',
              },
            ],
            permission_catalog: permissionCatalog,
          }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', {
            items: [
              {
                user_id: 'usr_biz_2',
                username: 'biz-two',
                display_name: '待加入业务员',
                auth_method: 'password',
                status: 'active',
                role_id: 'user',
                role_name: '业务问数成员',
                authorized_projects: [],
                created_at_utc: '2026-12-14T00:00:00Z',
                updated_at_utc: '2026-12-14T00:00:00Z',
              },
            ],
            page: 1,
            page_size: 50,
            total: 1,
            total_pages: 1,
          }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members') && method === 'GET') {
          return Promise.resolve(okResponse('req_m_get', {
            project_id: 'dw_alpha',
            members_version: putAttempt === 0 ? 1 : 2,
            items: [
              {
                user_id: 'usr_maint',
                username: 'maint-a',
                display_name: '项目管理员甲',
                role_id: 'maintainer',
                role_name: '知识与项目维护者',
                user_status: 'active',
                updated_at_utc: '2026-12-14T00:00:00Z',
              },
            ],
          }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members') && method === 'PUT') {
          putAttempt += 1;
          return Promise.resolve(
            jsonResponse(
              {
                code: 'CONFLICT',
                message: 'Project members version conflict: expected 1, current is 2',
                request_id: 'req_conflict_409',
                data: { current_version: 2, current_members: [] },
              },
              409,
            ),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    // Non-admin project manager goes directly to `rbac` tab and does NOT see platform-only tabs or role creation button.
    await waitFor(() => {
      expect(screen.getByTestId('rbac-management-panel')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('tab-gov-projects')).not.toBeInTheDocument();
    expect(screen.queryByTestId('btn-open-create-role')).not.toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByTestId('member-row-usr_maint')).toBeInTheDocument();
    });

    expect(screen.queryByTestId('pending-admissions-section')).toBeNull();
    expect(screen.queryByTestId('platform-credentials-section')).toBeNull();
    expect(screen.getByTestId('member-protected-usr_maint')).toBeVisible();
    const matrix = await screen.findByRole('table', { name: '角色与九项标准权限矩阵' });
    expect(within(matrix).getAllByRole('columnheader', { name: /:/ })).toHaveLength(9);
    expect(matrix).toHaveTextContent('展示显式权限码；含 admin:platform 的角色具备全平台与所有项目有效权限');
    const headers = within(matrix).getAllByRole('columnheader');
    for (const [role, code, expected] of [
      ['user', 'ask:chat', '已授予'], ['user', 'iam:grant_users', '未授予'],
      ['maintainer', 'iam:grant_users', '已授予'], ['maintainer', 'admin:platform', '未授予'],
      ['admin', 'admin:platform', '已授予'], ['admin', 'eval:manage', '未授予'],
    ]) {
      const column = headers.findIndex(header => header.textContent?.includes(code));
      expect(column).toBeGreaterThan(0);
      const row = screen.getByTestId(`role-card-${role}`);
      expect(row.children[column]).toHaveTextContent(expected);
    }
    expect(vi.mocked(fetch).mock.calls.map(([url])=>String(url)).join(' ')).not.toMatch(/\/admin\/|\/credentials\/platform|\/system\/(jobs|events)/);
    // Add usr_biz_2 to draft, submit stale expected_version=1 -> 409 CONFLICT preserves draft!
    await user.selectOptions(screen.getByTestId('select-add-member-user'), 'usr_biz_2');
    await user.click(screen.getByTestId('btn-add-member-draft'));
    expect(screen.getByTestId('member-row-usr_biz_2')).toBeInTheDocument();

    await user.click(screen.getByTestId('btn-save-project-members'));
    await waitFor(() => {
      expect(screen.getByTestId('members-conflict-banner')).toHaveTextContent('req_conflict_409');
    });
    expect(screen.getByTestId('member-row-usr_biz_2')).toBeInTheDocument();

    // Reloading replaces draft with latest server v2 state.
    await user.click(screen.getByTestId('btn-reload-latest-members'));
    expect(await screen.findByRole('dialog')).toHaveTextContent('放弃未保存');
    await user.keyboard('{Escape}');
    expect(screen.getByTestId('member-row-usr_biz_2')).toBeVisible();
    await user.click(screen.getByTestId('btn-reload-latest-members'));
    await user.click(screen.getByText('放弃更改'));
    await waitFor(() => {
      expect(screen.getByTestId('members-version-badge')).toHaveTextContent('v2');
    });
    expect(screen.queryByTestId('member-row-usr_biz_2')).not.toBeInTheDocument();
  });

  it('keeps global ask and settings nav accessible when an ordinary user visits an unauthorized project deep link', async () => {
    window.history.pushState({}, '', '/p/unauth_proj/knowledge/semantics');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(activeSessionResponse('req_sess_unauth_proj', {
            session_id: 'sess_u2',
            user: {
              user_id: 'usr_1', username: 'biz-user', display_name: '普通问数成员',
              role_id: 'user', role_name: '业务问数成员',
              permissions: ['ask:chat', 'personal:workspace'],
            },
          }));
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(okResponse('req_p_u2', { items: [], total: 0 }));
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('state-forbidden')).toHaveTextContent('IAM_PERMISSION_DENIED');
    });
    expect(screen.queryByRole('link', { name: '知识资产' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: '权限与运维' })).not.toBeInTheDocument();
    const askLink = screen.getByRole('link', { name: '返回问数' });
    expect(askLink).toHaveAttribute('href', '/');
    expect(screen.getByTitle('打开个人设置')).toBeInTheDocument();
  });
});
