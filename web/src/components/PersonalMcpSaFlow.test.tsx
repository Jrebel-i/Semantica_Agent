import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { PersonalMcpSaPanel } from './PersonalMcpSaPanel';
import type { SessionData } from '../lib/authApi';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function sessionOk() {
  return jsonResponse({
    code: 'OK',
    message: 'success',
    request_id: 'req_sess',
    data: {
      session_id: 'sess_sa',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_alice',
        username: 'alice',
        display_name: 'Alice',
        auth_method: 'password',
        status: 'active',
        role_id: 'user',
        role_name: '业务问数成员',
        permissions: ['ask:chat', 'personal:workspace'],
      },
      authorized_projects: [
        {
          project_id: 'proj_dw',
          name: '数仓甲',
          type: 'warehouse',
          status: 'active',
          effective_permissions: ['ask:chat', 'personal:workspace'],
        },
      ],
      credential_status: {
        litellm_sk_bound: true,
        litellm_sk_masked: 'sk-••••1234',
        litellm_base_url: 'https://gateway.example.org/v1',
        dtb_dev_key_bound: false,
        dtb_dev_key_masked: null,
      },
    },
  });
}

describe('PersonalMcpSaFlow integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  function openCli(mode: 'warehouse' | 'knowledge_only' = 'warehouse', invalid?: 'expired' | 'other plan' | 'other request') {
    window.history.pushState({}, '', '/p/proj_dw');
    const writes: Array<[string, unknown]> = [];
    const project = {project_id:'proj_dw', name:'数仓甲', type:mode, status:'active', default_dialect:'Presto'};
    const expires = invalid === 'expired' ? 1 : Math.floor(Date.now()/1000) + 300;
    const card = {
      project_id: 'proj_dw', request_id:'e'.repeat(64), sa_id:'sa_a', sa_name:'分析助手',
      dialect:'Presto', release_id:'rel1', expires_at:expires, sql_sha256:'a'.repeat(64),
      sql:'SELECT id FROM dw.sales.orders', scope:[{table:'dw.sales.orders',columns:['id']}],
    };
    const plan = {plan_id:'v1', sa_id:card.sa_id, sa_name:card.sa_name, project_id:card.project_id,
      created_at:'2026-01-01T12:00:00Z', sql:card.sql, confirmed:false, physical_request_id:card.request_id,
      plan_summary:{version:'v1', sha256:card.sql_sha256, release_id:'rel1', dialect:'Presto', mapping_commit:'c123', batch:'b456',
        expires_at:expires, request_type:'physical_check', target_names:[], target_refs:[], dependency_digest:'b'.repeat(64),
        selected_refs:[], refs:['dataset:订单'], preview_limit:20, row_limit:null, filters:[], time_filters:[],
        physical_scope:card.scope, tables:['dw.sales.orders'], partitions:[], result_target:'个人结果文件'}};
    const question = {clarification_id:'c1', question:'按哪种时间？', revision:1, selected_option_key:null,
      options:['出票','支付'].map(key => ({key,title:key,description:`按${key}时间`,evidence_ref:`metric:${key}`}))};
    const ok = (data:unknown) => jsonResponse({code:'OK', data, message:'ok', request_id:'req'});
    vi.stubGlobal('fetch', vi.fn(async (path:string, init?:RequestInit) => {
      if (init?.method === 'POST') writes.push([path,JSON.parse(String(init.body))]);
      if (path.endsWith('/auth/session')) {
        const {data} = await sessionOk().json();
        return ok({...data, credential_status:{litellm_sk_bound:true,dtb_dev_key_bound:true},
          authorized_projects:[{...project, effective_permissions:data.user.permissions}]});
      }
      if (path.endsWith('/projects')) return ok({items:[project],total:1});
      if (path.endsWith('/agent-model-bindings')) return ok({bound:true,runners:[]});
      if (path.includes('/clarifications')) return ok(init?.body ? {...question,revision:2,selected_option_key:'出票'} : [question]);
      if (path.includes('/physical-requests')) return ok(init?.body ? plan : {items:[invalid === 'other request' ? {...card,project_id:'other'} : card]});
      if (path.includes('/chat/plans')) return ok(init?.body ? {...plan,confirmed:true} : {items:invalid ? [invalid === 'other plan' ? {...plan,project_id:'other'} : plan] : []});
      return ok({ready:true, items:[], total:0});
    }));
    render(<App />);
    return writes;
  }

  async function openAskSettings(user: ReturnType<typeof userEvent.setup>) {
    if (!screen.queryByRole('dialog', { name: '问数设置' })) {
      await user.click(await screen.findByRole('button', { name: '问数设置' }));
    }
  }

  it('separates business choice, declaration and single-plan authorization without executing from Web', async () => {
    const user = userEvent.setup();
    const writes = openCli();
    await openAskSettings(user);
    await user.click(await screen.findByText('处理 CLI 澄清'));
    expect(await screen.findByRole('dialog', {name:'CLI 业务澄清'})).toHaveTextContent('不授权执行');
    await user.click(await screen.findByText('出票'));
    expect(await screen.findByText('已确认 · 出票')).toBeVisible();
    await user.keyboard('{Escape}');
    await openAskSettings(user);
    await user.click(screen.getByText('确认 CLI 取数'));
    expect(await screen.findByText(/第一步 · 独立物理核查目的声明/)).toBeVisible();
    expect(screen.queryByText('确认执行此计划一次')).toBeNull();
    await user.click(screen.getByText('独立物理核查（未核验业务口径）'));
    expect(await screen.findByText(/第二步 · 执行计划确认/)).toBeVisible();
    expect(writes).toHaveLength(2);
    await user.click(screen.getByText('确认执行此计划一次'));
    expect(await screen.findByText(/已授权.*原 MCP 会话/)).toBeVisible();
    expect(writes).toEqual([
      ['/api/v1/chat/clarifications/c1/resolve?project_id=proj_dw',{selected_option_key:'出票',expected_revision:1}],
      [`/api/v1/chat/physical-requests/${'e'.repeat(64)}/declare?project_id=proj_dw`,{sha256:'a'.repeat(64)}],
      ['/api/v1/chat/plans/v1/confirm?project_id=proj_dw',{version:'v1',sha256:'a'.repeat(64)}],
    ]);
  });

  it('offers only business clarification in a knowledge-only project', async () => {
    const user = userEvent.setup();
    openCli('knowledge_only');
    await openAskSettings(user);
    await screen.findByText('处理 CLI 澄清');
    expect(screen.queryByText(/物理核查|确认 CLI 取数|执行计划确认/)).toBeNull();
  });

  it.each(['other plan','other request','expired'] as const)('blocks CLI authorization for %s', async invalid => {
    const user = userEvent.setup();
    const writes = openCli('warehouse', invalid);
    await openAskSettings(user);
    await user.click(await screen.findByText('确认 CLI 取数'));
    if (invalid === 'expired') {
      await screen.findByText(/请求已过期/);
      await user.click(screen.getByText('分析助手 · sa_a'));
      expect(screen.getByText(/计划已过期/)).toBeVisible();
    } else {
      expect(await screen.findByText(/不属于当前项目/)).toBeVisible();
      expect(screen.queryByText(/SELECT id/)).toBeNull();
    }
    expect(screen.queryByText('独立物理核查（未核验业务口径）')).toBeNull();
    expect(screen.queryByText('确认执行此计划一次')).toBeNull();
    expect(writes).toEqual([]);
  });

  async function delayedAccount() {
    const user = userEvent.setup();
    const session: SessionData = (await sessionOk().json()).data;
    const grant = {project_id:'target', name:'目标项目', type:'warehouse', status:'active',
      effective_permissions:['ask:chat','retrieval:debug']};
    const updated = {...session, authorized_projects:[...session.authorized_projects!, grant]};
    const account = {sa_id:'sa_target', client_id:'target_cli', owner_user_id:session.user.user_id,
      project_id:'target', project_name:grant.name, scope:'retrieval_debug', scope_label:'检索调试', status:'active',
      required_permissions:grant.effective_permissions, expires_at_utc:new Date(Date.now()+60000).toISOString()};
    const project = {project_id:'target', name:grant.name, project_type:grant.type, scopes:[
      {code:'knowledge_read',label:'知识',required_permissions:['ask:chat']},
      {code:account.scope,label:account.scope_label,required_permissions:account.required_permissions},
    ]};
    let resolve!: (response:Response) => void;
    const delayed = new Promise<Response>(finish => {resolve = finish;});
    const secret = crypto.randomUUID();
    let signal: AbortSignal | null | undefined;
    vi.stubGlobal('fetch',vi.fn(async (_path:string, init?:RequestInit) => {
      if (init?.method === 'POST') {
        signal = init.signal;
        return delayed;
      }
      return jsonResponse({code:'OK',data:{items:[account],total:1,issuable_projects:[project]}});
    }));
    const panel = (actor:SessionData) => <PersonalMcpSaPanel projectId="proj_dw" session={actor} />;
    const app = render(panel(updated));
    await screen.findByTestId('sa-row-sa_target');
    return {
      user, secret, signal:() => signal,
      async issue() {
        await user.click(screen.getByTestId('btn-open-issue-sa'));
        await user.selectOptions(screen.getByTestId('select-sa-scope'), account.scope);
        await user.type(screen.getByTestId('input-sa-name-suffix'), 'cli');
        await user.click(screen.getByTestId('btn-submit-issue-sa'));
      },
      revoke: () => app.rerender(panel(session)),
      downgrade: () => app.rerender(panel({...session,authorized_projects:[{...grant,effective_permissions:['ask:chat']}]})),
      restore: () => app.rerender(panel(updated)),
      finish: () => act(async () => {resolve(jsonResponse({code:'OK',data:{service_account:account,client_secret:secret}},201)); await delayed;}),
    };
  }

  it.each(['downgrade','revoke'] as const)('discards a late issuance after target access changes (%s)',async change => {
    const test = await delayedAccount();
    await test.issue();
    for (const id of ['select-sa-project','select-sa-scope','select-sa-expires-days','input-sa-name-suffix']) {
      expect(screen.getByTestId(id)).toBeDisabled();
    }
    test[change]();
    expect(test.signal()?.aborted).toBe(true);
    test.restore();
    await test.finish();
    expect(screen.queryByTestId('sa-one-time-secret-modal')).toBeNull();
    expect(document.body.innerHTML).not.toContain(test.secret);
  });

  it('removes the open secret on revocation and never restores it on regrant',async () => {
    const test = await delayedAccount();
    await test.issue();
    await test.finish();
    expect(await screen.findByTestId('sa-one-time-plaintext-secret')).toHaveTextContent(test.secret);
    test.revoke();
    expect(screen.queryByTestId('sa-one-time-secret-modal')).toBeNull();
    test.restore();
    expect(document.body.innerHTML).not.toContain(test.secret);
  });

  it('locks a pending verification and clears its token when the effective scope disappears',async () => {
    const test = await delayedAccount();
    await test.user.click(screen.getByTestId('btn-verify-sa-sa_target'));
    const field = screen.getByLabelText('服务账号密钥');
    await test.user.type(field,test.secret);
    await test.user.click(screen.getByText('确认验证'));
    expect(field).toBeDisabled();
    test.downgrade();
    expect(test.signal()?.aborted).toBe(true);
    expect(screen.queryByLabelText('服务账号密钥')).toBeNull();
    test.restore();
    await test.finish();
    await test.user.click(screen.getByTestId('btn-verify-sa-sa_target'));
    expect(screen.getByLabelText('服务账号密钥')).toHaveValue('');
  });

  it(
    'lists caller SAs only, validates pre-issue scope bounds, clears one-time secret on close, cancels or confirms revoke',
    async () => {
      const user = userEvent.setup();
      window.history.pushState({}, '', '/p/proj_dw/settings');

      const expiry = new Date(Date.now() + 86400000).toISOString();
      const accounts: Array<Record<string, unknown>> = [
        {
          sa_id: 'sa_existing01',
          owner_user_id: 'usr_alice',
          owner_username: 'alice',
          project_id: 'proj_dw',
          project_name: '数仓甲',
          project_type: 'warehouse',
          client_id: 'sa_proj_dw_alice_legacy_cli',
          name_suffix: 'legacy_cli',
          scope: 'knowledge_read',
          scope_label: '仅知识检索',
          required_permissions: ['ask:chat'],
          secret_prefix: 'sda_sa_••••9z8y',
          status: 'active',
          expires_at_utc: expiry,
          revoked_at_utc: null,
          last_used_at_utc: null,
          created_at_utc: '2026-12-10T00:00:00Z',
          mcp_endpoint_path: '/mcp/proj_dw',
        },
      ];

      const issuableProjects = [
        {
          project_id: 'proj_dw',
          name: '数仓甲',
          project_type: 'warehouse',
          mcp_endpoint_path: '/mcp/proj_dw',
          cli_command_template:
            'claude mcp add --transport http semantica-proj_dw <YOUR_SEMANTICA_ORIGIN>/mcp/proj_dw --header "Authorization: Bearer <YOUR_MCP_SA_SECRET>"',
          scopes: [
            {
              code: 'knowledge_read',
              label: '仅知识检索',
              description: '仅限知识检索',
              required_permissions: ['ask:chat'],
              disabled_reason: null,
            },
            {
              code: 'knowledge_and_query',
              label: '知识检索与只读取数',
              description: '含只读取数',
              required_permissions: ['ask:chat'],
              disabled_reason: '请先在「账号与凭据」绑定个人 DTB Dev Key 后再签发取数范围',
            },
          ],
        },
      ];

      const issuedToken = crypto.randomUUID();
      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const rawUrl = typeof input === 'string' ? input : input.toString();
        const url = new URL(rawUrl, 'http://localhost');
        const path = url.pathname;
        const method = (init?.method || 'GET').toUpperCase();

        if (path === '/api/v1/auth/session') return sessionOk();
        if (path === '/api/v1/projects') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_proj',
            data: {
              items: [
                {
                  project_id: 'proj_dw',
                  name: '数仓甲',
                  description: '',
                  type: 'warehouse',
                  default_dialect: 'Doris',
                  git_repo_url: '',
                  dtb_pull_configured: false,
                  storage_backend: 'postgresql',
                  status: 'active',
                  provision_state: { postgresql: 'done' },
                  b_table_count: 0,
                  members_version: 1,
                  created_at_utc: '2026-12-14T00:00:00Z',
                  updated_at_utc: '2026-12-14T00:00:00Z',
                },
              ],
              total: 1,
            },
          });
        }
        if (path === '/api/v1/me/credentials') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_creds',
            data: {
              litellm_sk_bound: true,
              litellm_sk_masked: 'sk-••••1234',
              litellm_base_url: 'https://gateway.example.org/v1',
              dtb_dev_key_bound: false,
              dtb_dev_key_masked: null,
              approved_litellm_base_urls: ['https://gateway.example.org/v1'],
            },
          });
        }
        if (path === '/api/v1/me/service-accounts' && method === 'GET') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_sa_list',
            data: {
              items: accounts,
              total: accounts.length,
              page: 1,
              page_size: 5,
              issuable_projects: [...issuableProjects, {...issuableProjects[0], project_id:'unauthorized'}],
            },
          });
        }
        if (path === '/api/v1/me/service-accounts/verify' && method === 'POST') {
          if (new Headers(init?.headers).get('Authorization') !== 'Bearer ' + issuedToken) {
            return jsonResponse({code:'MCP_SA_INVALID',data:null},401);
          }
          return jsonResponse({code:'OK',message:'verified',data:accounts[0]});
        }
        if (path === '/api/v1/me/service-accounts' && method === 'POST') {
          const body = JSON.parse(String(init?.body || '{}')) as {
            project_id: string;
            name_suffix: string;
            scope: string;
            expires_days: number;
          };
          if (body.name_suffix === 'dup') {
            return jsonResponse(
              {
                code: 'SA_NAME_CONFLICT',
                message: 'Service account already exists',
                request_id: 'req_sa_dup',
              },
              409,
            );
          }
          const created = {
            sa_id: 'sa_new123456',
            owner_user_id: 'usr_alice',
            owner_username: 'alice',
            project_id: body.project_id,
            project_name: '数仓甲',
            project_type: 'warehouse',
            client_id: `sa_${body.project_id}_alice_${body.name_suffix}`,
            name_suffix: body.name_suffix,
            scope: body.scope,
            scope_label: '仅知识检索',
            required_permissions: ['ask:chat'],
            secret_prefix: 'sda_sa_••••7788',
            status: 'active',
            expires_at_utc: expiry,
            revoked_at_utc: null,
            last_used_at_utc: null,
            created_at_utc: '2026-12-14T00:00:00Z',
            mcp_endpoint_path: `/mcp/${body.project_id}`,
          };
          accounts.unshift(created);
          return jsonResponse(
            {
              code: 'OK',
              message: 'created',
              request_id: 'req_sa_create',
              data: {
                service_account: created,
                client_secret: issuedToken,
                mcp_endpoint_path: `/mcp/${body.project_id}`,
                cli_command_template: issuableProjects[0].cli_command_template,
                one_time_notice: '仅展示一次，关闭后清除。',
              },
            },
            201,
          );
        }
        if (path.startsWith('/api/v1/me/service-accounts/') && method === 'DELETE') {
          const saId = path.split('/').pop()!;
          const target = accounts.find((item) => item.sa_id === saId);
          if (target) {
            target.status = 'revoked';
            target.revoked_at_utc = '2026-12-14T01:00:00Z';
          }
          return jsonResponse({
            code: 'OK',
            message: 'revoked',
            request_id: 'req_sa_revoke',
            data: {
              sa_id: saId,
              client_id: String(target?.client_id ?? saId),
              project_id: 'proj_dw',
              status: 'revoked',
              revoked_at_utc: '2026-12-14T01:00:00Z',
              already_revoked: false,
            },
          });
        }
        throw new Error(`Unexpected fetch: ${method} ${path}`);
      });

      vi.stubGlobal('fetch', fetchMock);
      render(<App />);

      await user.click(await screen.findByTestId('settings-tab-mcp_sa'));
      expect(await screen.findByTestId('sa-row-sa_existing01')).toBeInTheDocument();
      const config = screen.getByTestId('mcp-cli-command-template').textContent!;
      expect(JSON.parse(config).mcpServers.semantica).toEqual({type:'http',url:`${location.origin}/mcp/proj_dw`,headers:{Authorization:'Bearer ${SEMANTICA_MCP_TOKEN}'}});
      expect(screen.getByTestId('mcp-cli-template-card')).toHaveTextContent('Streamable HTTP');
      expect(screen.getByTestId('mcp-cli-template-card')).not.toHaveTextContent('unauthorized');
      await user.click(screen.getByTestId('btn-copy-cli-template'));
      expect(await navigator.clipboard.readText()).toBe(config);

      // Open issue modal, verify DTB-gated scope is disabled and pre-issue summary updates live
      await user.click(screen.getByTestId('btn-open-issue-sa'));
      expect(await screen.findByTestId('issue-sa-modal')).toBeInTheDocument();
      const scopeSelect = screen.getByTestId('select-sa-scope') as HTMLSelectElement;
      const dtbOption = Array.from(scopeSelect.options).find(
        (opt) => opt.value === 'knowledge_and_query',
      );
      expect(dtbOption?.disabled).toBe(true);

      // Conflict feedback keeps issue modal open
      await user.type(screen.getByTestId('input-sa-name-suffix'), 'dup');
      await user.click(screen.getByTestId('btn-submit-issue-sa'));
      expect(await screen.findByTestId('issue-sa-error')).toHaveTextContent('SA_NAME_CONFLICT');

      // Issue valid SA -> one-time secret modal appears
      await user.clear(screen.getByTestId('input-sa-name-suffix'));
      await user.type(screen.getByTestId('input-sa-name-suffix'), 'cursor_cli');
      expect(screen.getByTestId('sa-issue-review-summary')).toHaveTextContent(
        'sa_proj_dw_alice_cursor_cli',
      );
      await user.click(screen.getByTestId('btn-submit-issue-sa'));

      const secretEl = await screen.findByTestId('sa-one-time-plaintext-secret');
      expect(secretEl.textContent).toBe(issuedToken);
      expect(screen.getByTestId('sa-one-time-cli-template').textContent).toBe(config);
      expect(config).not.toContain(issuedToken);
      await user.click(screen.getByTestId('btn-copy-one-time-secret'));
      expect(await navigator.clipboard.readText()).toBe(issuedToken);

      // Close one-time modal -> plaintext immediately disappears from DOM
      await user.click(screen.getByTestId('btn-close-one-time-secret'));
      await waitFor(() => {
        expect(screen.queryByTestId('sa-one-time-secret-modal')).not.toBeInTheDocument();
      });
      expect(document.body.innerHTML).not.toContain(issuedToken);
      for (const token of ['invalid', issuedToken]) {
        await user.click(await screen.findByTestId('btn-verify-sa-sa_new123456'));
        const field = screen.getByLabelText('服务账号密钥');
        expect(field).toHaveValue('');
        await user.type(field, token);
        await user.click(screen.getByText('确认验证'));
        expect(await screen.findByTestId('mcp-sa-action-banner')).toHaveTextContent(token === issuedToken ? '已通过项目权限验证' : '验证失败');
        expect(localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBe('valid.jwt');
        expect(document.body.innerHTML).not.toContain(issuedToken);
      }
      const check = fetchMock.mock.calls.find(([path]) => String(path).endsWith('/service-accounts/verify'));
      expect(JSON.parse(String(check?.[1]?.body))).toEqual({project_id:'proj_dw', required_scope:'knowledge_read'});
      expect(screen.getByTestId('sa-row-sa_new123456')).toBeInTheDocument();

      // Open revoke confirmation modal -> cancel keeps SA active
      await user.click(screen.getByTestId('btn-revoke-sa-sa_new123456'));
      expect(await screen.findByTestId('sa-revoke-confirm-modal')).toHaveTextContent(
        'sa_proj_dw_alice_cursor_cli',
      );
      await user.click(screen.getByTestId('btn-cancel-revoke-sa'));
      await waitFor(() => {
        expect(screen.queryByTestId('sa-revoke-confirm-modal')).not.toBeInTheDocument();
      });
      expect(screen.getByTestId('sa-status-sa_new123456')).toHaveTextContent('有效');

      // Confirm revoke -> list displays 已吊销 and removes revoke button
      await user.click(screen.getByTestId('btn-revoke-sa-sa_new123456'));
      await user.click(await screen.findByTestId('btn-confirm-revoke-sa'));
      await waitFor(() => {
        expect(screen.getByTestId('sa-status-sa_new123456')).toHaveTextContent('已吊销');
      });
      expect(screen.queryByTestId('btn-revoke-sa-sa_new123456')).not.toBeInTheDocument();
      expect(screen.queryByTestId('btn-verify-sa-sa_new123456')).toBeNull();
      await user.click(screen.getByTestId('settings-tab-account'));
      await user.click(screen.getByTestId('settings-tab-mcp_sa'));
      expect(await screen.findByTestId('sa-status-sa_new123456')).toHaveTextContent('已吊销');
      expect(document.body.innerHTML).not.toContain(issuedToken);
    },
    15000,
  );
});
