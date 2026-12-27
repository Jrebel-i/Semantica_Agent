/** @vitest-environment-options {"url":"https://workbench.example.org/"} */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { PersonalMcpSaPanel } from './PersonalMcpSaPanel';
import type { SessionData } from '../lib/authApi';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { activeSessionResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

function sessionOk() {
  return activeSessionResponse('req_sess', {
    session_id: 'sess_sa',
    user: {
      user_id: 'usr_alice', username: 'alice', display_name: 'Alice',
      role_id: 'user', role_name: '业务问数成员',
      permissions: ['ask:chat', 'personal:workspace'],
    },
    authorized_projects: [
      {
        project_id: 'proj_dw', name: '数仓甲', type: 'warehouse', status: 'active',
        effective_permissions: ['ask:chat', 'personal:workspace'],
      },
    ],
    credential_status: {
      litellm_sk_bound: true,
      litellm_sk_masked: 'sk-••••1234',
      litellm_base_url: 'https://gateway.example.org/v1',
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
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function openCli(mode: 'warehouse' | 'knowledge_only' = 'warehouse', invalid?: 'expired' | 'other plan' | 'other request') {
    window.history.pushState({}, '', '/p/proj_dw');
    const writes: Array<[string, unknown]> = [];
    const project = {project_id:'proj_dw', name:'数仓甲', type:mode, status:'active', default_dialect:'Presto'};
    const expires = invalid === 'expired' ? 1 : Math.floor(Date.now()/1000) + 300;
    const card = {
      project_id: 'proj_dw', request_id:'e'.repeat(64), sa_id:'sa_a', sa_name:'分析助手',
      dialect:'Presto', release_id:'rel1', expires_at:expires, sql_sha256:'40db5947dbb1a8751954d3bb56f92cc3fa077ff961caa9fab6c22c25e289f8ef',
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
      [`/api/v1/chat/physical-requests/${'e'.repeat(64)}/declare?project_id=proj_dw`,{sha256:'40db5947dbb1a8751954d3bb56f92cc3fa077ff961caa9fab6c22c25e289f8ef'}],
      ['/api/v1/chat/plans/v1/confirm?project_id=proj_dw',{version:'v1',sha256:'40db5947dbb1a8751954d3bb56f92cc3fa077ff961caa9fab6c22c25e289f8ef'}],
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

  it('copies client settings and downloads the preview for the selected authorized project', async () => {
    const user = userEvent.setup();
    const session: SessionData = (await sessionOk().json()).data;
    const projects = [
      {...session.authorized_projects![0], type:'warehouse', default_dialect:'Presto'},
      {...session.authorized_projects![0], project_id:'kb', name:'知识库', type:'knowledge_only', default_dialect:null},
    ];
    const fetchMock = vi.fn(async (path:string) => okResponse('req', path.endsWith('/projects')
      ? {items:projects, total:2}
      : {items:[],total:0,issuable_projects:projects.map(p => ({...p, project_type:p.type,
        scopes:[{code:'knowledge_read',required_permissions:['ask:chat']}]}))}));
    vi.stubGlobal('fetch',fetchMock);
    const panel = (actor:SessionData) => <PersonalMcpSaPanel session={actor} projectId="proj_dw" />;
    const app = render(panel({...session, authorized_projects:projects}));
    await screen.findByTestId('mcp-cli-command-template');
    for (const [name, expected] of [['Codex','bearer_token_env_var'],['Cursor','${env:SEMANTICA_MCP_TOKEN}'],
      ['pi','Streamable HTTP'],['通用 HTTP','notifications/initialized'],['Claude Code','mcpServers']]) {
      await user.click(screen.getByRole('tab',{name}));
      await user.click(screen.getByTestId('btn-copy-cli-template'));
      expect(await navigator.clipboard.readText()).toContain(expected);
    }
    expect(fetchMock.mock.calls.some(([path]) => path.endsWith('/projects'))).toBe(false);
    await user.click(screen.getByRole('tab',{name:'Claude Code'}));
    await user.keyboard('{ArrowRight}');
    expect(screen.getByRole('tab',{name:'Codex'})).toHaveFocus();
    await user.keyboard('{End}');
    expect(screen.getByRole('tab',{name:'通用 HTTP',selected:true})).toHaveFocus();
    await user.keyboard('{Home}');
    expect(screen.getByRole('tab',{name:'Claude Code',selected:true})).toHaveFocus();
    await user.click(screen.getByText('预览'));
    const preview = screen.getByTestId('agents-preview').textContent!;
    expect(preview).toContain('Presto');
    expect(preview).toContain('数仓甲');
    await user.click(screen.getByText('复制 AGENTS.md'));
    expect(await navigator.clipboard.readText()).toBe(preview);
    const create = vi.fn((_blob: Blob) => 'blob:rules');
    const revoke = vi.fn();
    vi.stubGlobal('URL',class extends URL { static createObjectURL = create; static revokeObjectURL = revoke; });
    const click = vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(() => {});
    await user.click(screen.getByText('下载 AGENTS.md'));
    expect(click.mock.contexts[0]).toMatchObject({download:'AGENTS.md',href:'blob:rules'});
    const reader = new FileReader();
    reader.readAsText(create.mock.calls[0][0]);
    await waitFor(() => expect(reader.result).toBe(preview));
    await waitFor(() => expect(revoke).toHaveBeenCalledWith('blob:rules'));
    await user.selectOptions(screen.getByTestId('select-cli-template-project'),'kb');
    expect(screen.queryByTestId('agents-preview')).toBeNull();
    await user.click(screen.getByText('预览'));
    expect(screen.getByTestId('agents-preview')).toHaveTextContent('knowledge_only');
    expect(screen.getByTestId('agents-preview')).not.toHaveTextContent('Presto');
    await user.click(screen.getByText('复制本机自检脚本'));
    expect(await navigator.clipboard.readText()).toContain('/mcp/kb');
    expect(fetchMock.mock.calls.some(([path]) => path.includes('/mcp/'))).toBe(false);
    app.rerender(panel(session));
    expect(screen.queryByTestId('agents-preview')).toBeNull();
    expect(document.body.textContent).not.toContain('/mcp/kb');
  });

  async function verificationPanel(options: {failure?:string; missingDialect?:boolean; accountFirst?:boolean} = {}) {
    const session: SessionData = (await sessionOk().json()).data;
    const marker = `sda_sa_${crypto.randomUUID()}.${crypto.randomUUID().replaceAll('-','')}`;
    const grants = ['proj_dw','other'].map(project_id => ({...session.authorized_projects![0],project_id,
      name:`订单 ${marker}`,type:'warehouse',default_dialect:options.missingDialect ? undefined : 'Doris'}));
    const accounts = grants.map(p => ({sa_id:p.project_id, project_id:p.project_id, project_name:p.name,
      client_id:`cli_${p.project_id}`,owner_user_id:session.user.user_id,status:'active',scope:'knowledge_read',
      required_permissions:['ask:chat'],scope_label:'知识',expires_at_utc:new Date(Date.now()+(options.accountFirst ? 30000 : 120000)).toISOString()}));
    const issuable_projects = grants.map(p => ({...p,project_type:p.type,scopes:[{code:'knowledge_read',required_permissions:['ask:chat']}]}));
    let revoked = false;
    let attempts = 0;
    let finish!: (value:Response) => void;
    const late = new Promise<Response>(resolve => { finish = resolve; });
    let signal: AbortSignal | null | undefined;
    const response = (i:number) => okResponse('verified',{...accounts[i],expires_at_utc:new Date(Date.now()+60000).toISOString()});
    vi.stubGlobal('fetch',vi.fn(async (path:string,init?:RequestInit) => {
      if (path.endsWith('/projects')) {
        attempts++;
        if (attempts === 1) return jsonResponse({code:'UNAVAILABLE'},503);
        if (attempts === 2) return late;
        return okResponse('retry',{items:[{...grants[1],default_dialect:'Presto'}]});
      }
      if (path.endsWith('/verify')) {
        if (options.failure) {
          revoked = true;
          return jsonResponse({code:options.failure,request_id:'req_verify',message:marker},401);
        }
        if (JSON.parse(String(init?.body)).project_id === 'other') {
          if (signal) return response(1);
          signal = init?.signal;
          return late;
        }
        return response(0);
      }
      return okResponse('list',{items:revoked ? [{...accounts[0],status:'revoked'}] : accounts,total:2,issuable_projects});
    }));
    render(<PersonalMcpSaPanel session={{...session,authorized_projects:grants}} projectId="proj_dw" />);
    const selector = await screen.findByTestId('select-cli-template-project');
    function verify(id = 'proj_dw') {
      fireEvent.click(screen.getByTestId(`btn-verify-sa-${id}`));
      fireEvent.change(screen.getByLabelText('服务账号密钥'),{target:{value:crypto.randomUUID()}});
      fireEvent.click(screen.getByText('确认验证'));
    }
    return {marker,selector,verify,signal:() => signal,finish:() => act(async () => {
      finish(options.missingDialect ? okResponse('late',{items:[{...grants[0],default_dialect:'Doris'}]}) : response(1));
      await late;
    })};
  }

  it('protects embedded credentials throughout the panel and preserves the verified project on cancellation', async () => {
    const user = userEvent.setup();
    const test = await verificationPanel();
    await user.click(screen.getByText('预览'));
    await user.click(screen.getByText('复制 AGENTS.md'));
    expect(await navigator.clipboard.readText()).not.toContain(test.marker);
    expect(document.body.innerHTML).not.toContain(test.marker);
    test.verify();
    await screen.findByText('范围通过');
    const other = screen.getByTestId('btn-verify-sa-other');
    await user.click(other);
    expect(document.body.innerHTML).not.toContain(test.marker);
    await user.keyboard('{Escape}');
    await waitFor(() => expect(other).toHaveFocus());
    test.verify('other');
    await user.keyboard('{Escape}');
    expect(test.signal()?.aborted).toBe(true);
    await test.finish();
    expect(test.selector).toHaveValue('proj_dw');
    expect(screen.getByTestId('agents-preview')).toHaveTextContent('/mcp/proj_dw');
    expect(screen.getByText('范围通过')).toBeVisible();
    test.verify('other');
    await waitFor(() => expect(test.selector).toHaveValue('other'));
    expect(screen.getByTestId('sa-checks')).toHaveTextContent('cli_other');
  });

  it.each(['timer','focus','account'])('expires verification at the earlier deadline via %s',async trigger => {
    const test = await verificationPanel({accountFirst:trigger === 'account'});
    vi.useFakeTimers({toFake:['Date','setTimeout','clearTimeout']});
    test.verify();
    await act(async () => {});
    expect(screen.getByText('账号通过')).toBeVisible();
    if (trigger !== 'focus') act(() => vi.advanceTimersByTime(trigger === 'account' ? 30001 : 60001));
    else { vi.setSystemTime(Date.now()+60001); fireEvent.focus(window); }
    expect(screen.getByTestId('sa-checks')).not.toHaveTextContent('通过');
    expect(screen.getByTestId('mcp-sa-action-banner')).toHaveTextContent('已过期');
  });

  it.each([['MCP_SA_REVOKED','已吊销'],['MCP_SA_EXPIRED','已过期'],['MCP_SA_PROJECT_MISMATCH','项目不匹配'],
    ['MCP_SA_SCOPE_INSUFFICIENT','范围不足']])('retains safe diagnostics after a revoked readback for %s',async (failure,reason) => {
    const test = await verificationPanel({failure});
    test.verify();
    await waitFor(() => expect(screen.getByTestId('sa-status-proj_dw')).toHaveTextContent('已吊销'));
    expect(screen.getByTestId('sa-checks')).toHaveTextContent('账号未确认');
    const banner = screen.getByTestId('mcp-sa-action-banner');
    expect(banner).toHaveTextContent(failure);
    expect(banner).toHaveTextContent(reason);
    expect(banner).toHaveTextContent('req_verify');
    expect(document.body.innerHTML).not.toContain(test.marker);
  });

  it('retries missing dialects and ignores a late previous-project response',async () => {
    const test = await verificationPanel({missingDialect:true});
    fireEvent.click(await screen.findByText('重试'));
    fireEvent.change(test.selector,{target:{value:'other'}});
    fireEvent.click(await screen.findByText('预览'));
    await test.finish();
    expect(screen.getByTestId('agents-preview')).toHaveTextContent('Presto');
    expect(screen.getByTestId('agents-preview')).toHaveTextContent('/mcp/other');
  });

  it('blocks copying and downloads on unsupported HTTP without throwing during render', async () => {
    const dom = (globalThis as typeof globalThis & {jsdom:{reconfigure(options:{url:string}):void}}).jsdom;
    const url = location.href;
    try {
      dom.reconfigure({url:'http://localhost:5173/'});
      await verificationPanel();
      expect(screen.getByRole('alert')).toHaveTextContent(/HTTPS.*127.0.0.1.*\[::1\]/);
      expect(screen.getByTestId('btn-copy-cli-template')).toBeDisabled();
      expect(screen.getByText('下载 AGENTS.md')).toBeDisabled();
      expect(screen.getByText('复制本机自检脚本')).toBeDisabled();
      expect(screen.queryByTestId('mcp-cli-command-template')).toBeNull();
      expect(screen.getByTestId('btn-open-issue-sa')).toBeDisabled();
    } finally { dom.reconfigure({url}); }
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
          return okResponse('req_proj', {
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
          });
        }
        if (path === '/api/v1/me/credentials') {
          return okResponse('req_creds', {
            litellm_sk_bound: true,
            litellm_sk_masked: 'sk-••••1234',
            litellm_base_url: 'https://gateway.example.org/v1',
            dtb_dev_key_bound: false,
            dtb_dev_key_masked: null,
            approved_litellm_base_urls: ['https://gateway.example.org/v1'],
          });
        }
        if (path === '/api/v1/me/service-accounts' && method === 'GET') {
          return okResponse('req_sa_list', {
            items: accounts,
            total: accounts.length,
            page: 1,
            page_size: 5,
            issuable_projects: [...issuableProjects, {...issuableProjects[0], project_id:'unauthorized'}],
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
            allow_knowledge_contributions: boolean;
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
            allow_knowledge_contributions: body.allow_knowledge_contributions,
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
          return okResponse('req_sa_revoke', {
            sa_id: saId,
            client_id: String(target?.client_id ?? saId),
            project_id: 'proj_dw',
            status: 'revoked',
            revoked_at_utc: '2026-12-14T01:00:00Z',
            already_revoked: false,
          }, 'revoked');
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

      const contribution = screen.getByLabelText(/允许通过外部 MCP 提交知识纠错与补充/);
      expect(contribution).not.toBeChecked();
      expect(screen.getByTestId('sa-row-sa_existing01')).toHaveTextContent('未授权知识贡献');
      const issuedFlags = () => fetchMock.mock.calls
        .filter(([path, init]) => path === '/api/v1/me/service-accounts' && init?.method === 'POST')
        .map(([, init]) => JSON.parse(String(init?.body)).allow_knowledge_contributions);
      // Conflict feedback keeps issue modal open
      await user.type(screen.getByTestId('input-sa-name-suffix'), 'dup');
      await user.click(screen.getByTestId('btn-submit-issue-sa'));
      expect(await screen.findByTestId('issue-sa-error')).toHaveTextContent('SA_NAME_CONFLICT');

      expect(issuedFlags()).toEqual([false]);
      await user.click(contribution);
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
      expect(issuedFlags()).toEqual([false, true]);
      expect(await screen.findByTestId('sa-row-sa_new123456')).toHaveTextContent('允许知识贡献');
      await user.click(await screen.findByText('预览'));
      expect(screen.getByTestId('agents-preview')).toHaveTextContent('Doris');
      await user.click(screen.getByText('复制 AGENTS.md'));
      expect(await navigator.clipboard.readText()).not.toContain(issuedToken);
      for (const token of ['invalid', issuedToken]) {
        await user.click(await screen.findByTestId('btn-verify-sa-sa_new123456'));
        const field = screen.getByLabelText('服务账号密钥');
        expect(field).toHaveValue('');
        await user.type(field, token);
        await user.click(screen.getByText('确认验证'));
        expect(await screen.findByTestId('mcp-sa-action-banner')).toHaveTextContent(token === issuedToken ? '已通过项目权限验证' : '验证失败');
        expect(screen.getByTestId('sa-checks')).toHaveTextContent(token === issuedToken
          ? /账号通过.*项目通过.*范围通过/ : /账号未确认.*项目未确认.*范围未确认/);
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
      expect(screen.getByTestId('sa-checks')).toHaveTextContent('账号待验证');
      await user.click(screen.getByTestId('settings-tab-account'));
      await user.click(screen.getByTestId('settings-tab-mcp_sa'));
      expect(await screen.findByTestId('sa-status-sa_new123456')).toHaveTextContent('已吊销');
      expect(document.body.innerHTML).not.toContain(issuedToken);
    },
    15000,
  );
});
