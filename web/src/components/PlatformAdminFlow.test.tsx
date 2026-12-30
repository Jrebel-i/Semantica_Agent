import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { activeSessionResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
import { SearchBackendStatus, type SearchBackends } from './SearchBackendStatus';

function sessionForRole(roleId: 'admin' | 'maintainer') {
  const isAdmin = roleId === 'admin';
  return activeSessionResponse('req_sess', {
    session_id: 'sess_ops',
    user: {
      user_id: isAdmin ? 'usr_admin' : 'usr_maint',
      username: isAdmin ? 'ops-admin' : 'maint',
      display_name: isAdmin ? 'Ops Admin' : 'Maintainer',
      role_id: roleId, role_name: isAdmin ? '平台管理员' : '知识与项目维护者',
      permissions: isAdmin
        ? ['ask:chat', 'personal:workspace', 'iam:grant_users', 'admin:platform']
        : ['ask:chat', 'personal:workspace', 'iam:grant_users'],
    },
    credential_status: {
      litellm_base_url: null,
    },
  });
}

describe('PlatformAdminFlow integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('labels each project independently and shows a model only for an inspected release', () => {
    const projects: SearchBackends = Array.from({ length: 16 }, (_, i) => ({
      project_id: `project-${i}`,
      backend: i & 1 ? 'postgresql' : 'unknown',
      release_id: i & 2 ? `release-${i}` : null,
      error: i & 4 ? 'unavailable' : null,
      requires_rebuild: Boolean(i & 8),
      model: `model-${i}`,
      required_services: ['postgresql', 'embedding'],
    }));
    render(<SearchBackendStatus projects={projects} />);
    for (const project of projects) {
      const row = screen.getByTestId(`search-backend-${project.project_id}`);
      const active = Boolean(project.release_id && !project.error);
      expect(row).toHaveTextContent(project.release_id ?? '尚未发布');
      expect(row).toHaveTextContent(project.backend === 'postgresql' ? '存储后端 · PostgreSQL' : '存储后端 · 未核验');
      expect(row).toHaveTextContent(project.error ? '无法核验检索依赖' : '必需服务 PostgreSQL · Embedding');
      expect(row.textContent?.includes('生效版本')).toBe(active);
      expect(row.textContent?.includes('采用新配置需重建候选')).toBe(active && project.requires_rebuild);
      if (active) expect(row).toHaveTextContent(project.model!);
    }
  });

  it(
    'hides platform tab for non-admin, preserves Platform SK on field edits, rejects failing infra candidate, probes live health, and logs out on password change',
    async () => {
      const user = userEvent.setup();

      // 1. Non-admin maintainer visiting /governance cannot see tab-gov-platform
      window.history.pushState({}, '', '/governance');
      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
          const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost');
          if (url.pathname === '/api/v1/auth/session') return sessionForRole('maintainer');
          if (url.pathname === '/api/v1/projects') {
            return okResponse('r', { items: [], total: 0 });
          }
          if (url.pathname === '/api/v1/iam/users') {
            return okResponse('r', { items: [], total: 0, page: 1, page_size: 20 });
          }
          if (url.pathname === '/api/v1/iam/roles') {
            return okResponse('r', { items: [], permission_catalog: [] });
          }
          throw new Error(`Unexpected maintainer fetch: ${url.pathname}`);
        }),
      );

      render(<App />);
      expect(await screen.findByTestId('tab-gov-rbac')).toBeInTheDocument();
      expect(screen.queryByTestId('tab-gov-platform')).not.toBeInTheDocument();
      expect(vi.mocked(fetch).mock.calls.map(([url])=>String(url)).join(' ')).not.toMatch(/\/admin\/|\/system\/(jobs|events)|\/audit/);
      cleanup();

      // 2. Platform admin flow
      window.history.pushState({}, '', '/governance');
      const platformState = {
        bound: false,
        masked_key: null as string | null,
        key_version: null as string | null,
        base_url: 'https://litellm-gateway.internal.corp/v1',
        approved_base_urls: ['https://litellm-gateway.internal.corp/v1'],
        default_distill_model: '',
        default_verify_model: '',
        version: 1,
        updated_at_utc: '2026-12-14T00:00:00Z',
      };

      const embeddingState = {
        service_id: 'embedding',
        display_name: 'Embedding 向量化服务',
        component: 'TEI',
        endpoint: '',
        params: { model: 'BAAI/bge-m3', model_version: 'v7', dim: 1024 },
        secret_bound: false,
        secret_masked: null as string | null,
        key_version: null as string | null,
        version: 1,
        requires_rebuild: false,
        health_status: 'unconfigured',
        snapshot_stale: false,
        last_latency_ms: null as number | null,
        last_checked_at_utc: null as string | null,
        last_error: null as string | null,
        last_probe_resource: null as string | null,
        last_probe_cleaned: true,
        updated_at_utc: '2026-12-14T00:00:00Z',
      };

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost');
        const path = url.pathname;
        const method = (init?.method || 'GET').toUpperCase();

        if (path === '/api/v1/auth/session') return sessionForRole('admin');
        if (path === '/api/v1/projects') {
          return okResponse('r', { items: [], total: 0 });
        }
        if (path === '/api/v1/admin/platform-sk' && method === 'GET') {
          return okResponse('r', platformState);
        }
        if (path === '/api/v1/admin/platform-sk' && method === 'PUT') {
          const body = JSON.parse(String(init?.body || '{}')) as {
            secret_action: string;
            default_distill_model: string;
          };
          if (body.secret_action === 'replace') {
            platformState.bound = true;
            platformState.masked_key = 'sk-••••8888';
            platformState.key_version = 'v1';
          }
          platformState.default_distill_model = body.default_distill_model;
          platformState.version += 1;
          return okResponse('r', platformState, 'updated');
        }
        if (path === '/api/v1/admin/infra/services' && method === 'GET') {
          return okResponse('r', {
            items: [embeddingState, {
              ...embeddingState, service_id: 'postgresql', display_name: 'PostgreSQL 检索',
              health_status: 'unhealthy', last_error: '请由数据库管理员在 public 安装 pg_trgm 扩展',
            }],
            stale_threshold_seconds: 600,
            search_backends: [
              { project_id: 'north', release_id: 'north-3', backend: 'postgresql',
                required_services: ['embedding', 'postgresql'], model_version: 'v7', dim: 768,
                requires_rebuild: true },
              { project_id: 'south', release_id: 'south-1', backend: 'postgresql',
                required_services: ['embedding', 'postgresql'], model: 'bge', model_version: 'v1', dim: 384 },
            ],
          });
        }
        if (path === '/api/v1/admin/agent-runners' && method === 'GET') {
          return okResponse('r', { items: [], selectable_count: 0, platform_config_version: platformState.version });
        }
        if (path === '/api/v1/admin/litellm/models/capabilities' && method === 'GET') {
          return okResponse('r', {
            items: [],
            platform_config_version: platformState.version,
            platform_gateway_base_url: platformState.base_url,
            stale_threshold_seconds: 3600,
          });
        }
        if (path === '/api/v1/admin/infra/services/embedding' && method === 'PUT') {
          const body = JSON.parse(String(init?.body || '{}')) as { endpoint: string };
          if (body.endpoint.includes('bad-tei')) {
            return jsonResponse(
              {
                code: 'INFRA_CANDIDATE_VALIDATION_FAILED',
                message: 'Candidate endpoint HTTP 503',
                request_id: 'req_bad_infra',
              },
              422,
            );
          }
          embeddingState.endpoint = body.endpoint;
          embeddingState.secret_bound = true;
          embeddingState.secret_masked = 'tei••••9999';
          embeddingState.health_status = 'healthy';
          embeddingState.last_latency_ms = 14;
          embeddingState.last_checked_at_utc = '2026-12-14T01:00:00Z';
          embeddingState.last_probe_resource = 'test_hc_embedding_1';
          embeddingState.version += 1;
          return okResponse('r', embeddingState, 'updated');
        }
        if (path === '/api/v1/admin/infra/services/embedding/healthcheck' && method === 'POST') {
          embeddingState.health_status = 'healthy';
          embeddingState.last_latency_ms = 9;
          embeddingState.last_checked_at_utc = '2026-12-14T01:05:00Z';
          return okResponse('r', embeddingState, 'checked');
        }
        if (path === '/api/v1/admin/password' && method === 'PUT') {
          return okResponse('r_pw', {
            changed: true,
            user_id: 'usr_admin',
            username: 'ops-admin',
            revoked_sessions_count: 1,
            requires_relogin: true,
            updated_at_utc: '2026-12-14T01:10:00Z',
          }, 'password_changed');
        }
        if (path === '/api/v1/auth/logout' && method === 'POST') {
          return okResponse('r_out', { revoked: true, session_id: 'sess_ops' }, 'logged_out');
        }
        throw new Error(`Unexpected admin fetch: ${method} ${path}`);
      });

      vi.stubGlobal('fetch', fetchMock);
      render(<App />);

      await user.click(await screen.findByTestId('tab-gov-platform'));
      expect(await screen.findByTestId('platform-admin-panel')).toBeInTheDocument();

      // Bind Platform SK -> edit distill model with keep -> masked_key remains bound
      await user.selectOptions(screen.getByTestId('select-platform-secret-action'), 'replace');
      expect(screen.getByTestId('platform-admin-panel').innerHTML).not.toContain('internal.corp');
      expect(screen.getByTestId('tab-gov-platform')).toHaveAttribute('aria-selected','true');
      expect(screen.getByRole('tabpanel')).toHaveAccessibleName('平台与基础设施');
      const directory = screen.getByRole('navigation', { name: '平台配置快速目录' });
      for (const link of directory.querySelectorAll('a')) {
        expect(document.getElementById(link.hash.slice(1))).toBeVisible();
      }
      expect(directory).toHaveTextContent('管理员密码');
      await user.click(screen.getByTestId('input-platform-sk'));
      await user.paste('sk-platform-secret-8888');
      await user.type(screen.getByTestId('input-platform-distill-model'), 'claude-sonnet-4');
      await user.click(screen.getByTestId('btn-refresh-infra-services'));
      await waitFor(()=>expect(screen.getByTestId('btn-refresh-infra-services')).toBeEnabled());
      expect(screen.getByTestId('input-platform-distill-model')).toHaveValue('claude-sonnet-4');
      await user.click(screen.getByTestId('btn-save-platform-sk'));
      await waitFor(()=>expect(screen.getByTestId('platform-sk-bound-badge')).toHaveTextContent('已绑定'));
      expect(screen.queryByTestId('input-platform-sk')).toBeNull();

      await user.clear(screen.getByTestId('input-platform-distill-model'));
      await user.type(screen.getByTestId('input-platform-distill-model'), 'claude-sonnet-4-5');
      await user.click(screen.getByTestId('btn-save-platform-sk'));
      await waitFor(() => {
        expect(screen.getByTestId('platform-admin-banner')).toHaveTextContent('v3');
      });
      expect(screen.getByTestId('platform-sk-bound-badge')).toHaveTextContent('已绑定');
      expect(screen.getByTestId('platform-admin-panel').innerHTML).not.toContain('8888');

      const north = screen.getByTestId('search-backend-north');
      expect(north).toHaveTextContent('north-3');
      expect(north).toHaveTextContent('v7');
      expect(north).toHaveTextContent('768');
      expect(north).toHaveTextContent('需重建');
      expect(north).toHaveTextContent('Embedding · PostgreSQL');
      const south = screen.getByTestId('search-backend-south');
      expect(south).toHaveTextContent('Embedding · PostgreSQL');
      expect(south).toHaveTextContent('生效版本 bge v1 · 384 维');
      expect(south).not.toHaveTextContent('需重建');
      expect(screen.queryByTestId('btn-edit-infra-postgresql')).not.toBeInTheDocument();
      expect(screen.getByTestId('infra-error-postgresql')).toHaveTextContent('pg_trgm');

      // Candidate failure keeps modal open & does not change unconfigured endpoint
      await user.click(screen.getByTestId('btn-edit-infra-embedding'));
      await user.click(screen.getByTestId('input-infra-endpoint'));
      await user.paste('http://bad-tei.internal.corp:8080/embed');
      await user.click(screen.getByTestId('btn-submit-infra-save'));
      expect(await screen.findByTestId('infra-edit-error')).toHaveTextContent(
        'INFRA_CANDIDATE_VALIDATION_FAILED',
      );

      // Update with valid endpoint + live probe
      await user.clear(screen.getByTestId('input-infra-endpoint'));
      await user.paste('http://good-tei.internal.corp:8080/embed');
      await user.click(screen.getByTestId('btn-submit-infra-save'));
      await waitFor(() => {
        expect(screen.queryByTestId('infra-edit-modal')).not.toBeInTheDocument();
      });
      expect(screen.getByTestId('infra-status-embedding')).toHaveTextContent('可用');

      await user.click(screen.getByTestId('btn-healthcheck-embedding'));
      expect(await screen.findByTestId('infra-latency-embedding')).toHaveTextContent('9 ms');
      expect(await screen.findByTestId('infra-probe-banner')).toHaveTextContent('探测完成');
      expect(screen.getByTestId('infra-config-banner')).toHaveTextContent('验证并保存');

      // Password change logs out & redirects to login
      await user.type(screen.getByTestId('input-admin-old-password'), 'ValidAdminPass!2026');
      await user.type(screen.getByTestId('input-admin-new-password'), 'RotatedAdminPass!2026');
      await user.type(screen.getByTestId('input-admin-confirm-password'), 'RotatedAdminPass!2026');
      await user.click(screen.getByTestId('btn-submit-admin-password'));
      expect(await screen.findByTestId('btn-login-submit')).toBeInTheDocument();
    },
    15000,
  );
});

const auditPath='/api/v1/admin/audit-logs';
const auditRow={audit_id:'audit-17',category:'query',request_id:'req-51',created_at:'2026-04-01T00:30:00+08:00',
  actor_user_id:'usr-1',project_id:'proj-a',target_id:'exec-23',release_id:'rel-4',action:'download',outcome:'authorized'};
const auditList={total_pages:1,cutoff:'snap+1',items:[auditRow],total:1,page:1,page_size:20,traces_dropped:7};
const reply=(data:unknown)=>okResponse('req-2', data);

describe('audit ledger',()=>{
  afterEach(()=>{
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    localStorage.clear();
  });
  async function visit(audit:(url:URL,options:RequestInit)=>Response|Promise<Response>,role:'admin'|'maintainer'='admin'){
    const user=userEvent.setup();
    window.history.pushState({},'','/governance');
    localStorage.setItem(AUTH_TOKEN_STORAGE_KEY,'valid.jwt');
    vi.stubGlobal('fetch',vi.fn(async(path:string,options:RequestInit)=>{
      const url=new URL(path,location.origin);
      if(url.pathname.endsWith('/auth/session')) return sessionForRole(role);
      if(url.pathname.startsWith(auditPath)) return audit(url,options);
      return reply({items:[],total:0,permission_catalog:[],page:1,page_size:20});
    }));
    render(<App/>);
    await screen.findByTestId('tab-gov-rbac');
    if(role==='admin') await user.click(screen.getByRole('tab',{name:'审计台账'}));
    return user;
  }
  it('checks platform recovery status before retry and keeps the request id on failure',async()=>{
    const calls:string[]=[];
    const user=userEvent.setup();
    localStorage.setItem(AUTH_TOKEN_STORAGE_KEY,'valid.jwt');
    window.history.pushState({},'','/governance?tab=jobs');
    vi.stubGlobal('fetch',vi.fn(async(path:string,options:RequestInit)=>{
      if(path.endsWith('/auth/session')) return sessionForRole('admin');
      if(path.includes('/system/jobs')){
        calls.push(options.method ?? 'GET');
        if(path.endsWith('/recover')) return jsonResponse({code:'UNAVAILABLE',message:'hidden-marker',request_id:'req-recovery'},503);
        return reply({items:[{job_id:'job-1',project_id:'p1',state:calls.includes('POST')?'succeeded':'pending_dispatch'}],page:1,total_pages:1,total:1});
      }
      return reply({items:[],total:0});
    }));
    render(<App/>);
    const tab=await screen.findByRole('tab',{name:'后台任务与恢复'});
    expect(tab.tabIndex).toBe(0);
    expect(screen.getByRole('tab',{name:'运行事件'}).tabIndex).toBe(-1);
    await screen.findByText('job-1');
    expect(screen.getByRole('tabpanel')).toHaveTextContent('全平台');
    await user.click(screen.getByTestId('btn-recover-jobs'));
    await user.click(screen.getByTestId('btn-confirm-recover-jobs'));
    expect(await screen.findByRole('alert')).toHaveTextContent('req-recovery');
    expect(screen.queryByText(/hidden-marker/)).toBeNull();
    await user.click(screen.getByTestId('btn-recover-jobs'));
    await user.click(screen.getByTestId('btn-confirm-recover-jobs'));
    await screen.findByText(/没有待恢复/);
    expect(calls).toEqual(['GET','GET','POST','GET']);
    tab.focus();
    await user.keyboard('{End}');
    expect(screen.getByRole('tab',{name:'审计台账'})).toHaveFocus();
    expect(screen.getByRole('tabpanel')).toHaveAccessibleName('审计台账');
  });
  it('lets a platform administrator inspect UTC metadata without exposing raw event payloads',async()=>{
    const calls:string[]=[];
    const user = await visit((url,options)=>{
      calls.push([options.method,url.pathname,url.searchParams.get('page'),url.searchParams.get('page_size'),options.cache].join(' '));
      return reply({...auditList,items:[{...auditRow,sql:'hidden-marker'}]});
    });
    expect(await screen.findByText('audit-17')).toBeVisible();
    expect(screen.getByText('2026-03-31 16:30:00 UTC')).toBeVisible();
    expect(screen.queryByText('rel-4')).toBeNull();
    await user.click(screen.getByRole('button', { name: '查看审计详情 audit-17' }));
    expect(screen.getByText('rel-4')).toBeVisible();
    expect(screen.getByRole('button', { name: '复制请求号' })).toBeEnabled();
    expect(screen.getByText(/丢弃.*7/)).toBeVisible();
    expect(screen.queryByText(/hidden-marker/)).toBeNull();
    expect(calls).toEqual(['GET '+auditPath+' 1 20 no-store']);
  });
  it('keeps audit data out of project governance',async()=>{
    const audit=vi.fn(()=>reply(auditList));
    await visit(audit,'maintainer');
    expect(screen.queryByRole('tab',{name:'审计台账'})).toBeNull();
    expect(audit).not.toHaveBeenCalled();
  });

  it('uses the exact same applied audit filters for all pages and the full CSV export',async()=>{
    const parameters={keyword:'down',request_id:'req-51',actor_user_id:'usr-1',project_id:'proj-a',category:'query',
      action:'download',outcome:'authorized',target_id:'exec-23'};
    const calls:unknown[]=[];
    const links:string[]=[];
    const csvHeader='audit_id,category,action,outcome,request_id,created_at,actor_user_id,project_id,target_id,release_id';
    const csvRows=Array.from({length:21},(_,idx)=>`audit-${idx+1},query,download,authorized,req-51,2026-12-10T10:00:00Z,usr-1,proj-a,exec-23,rel-1`);
    const csv='\uFEFF'+[csvHeader,...csvRows].join('\r\n')+'\r\n';
    const create=vi.fn((_file:Blob)=> 'blob:audit');
    vi.stubGlobal('URL',class extends URL{static createObjectURL=create;static revokeObjectURL=vi.fn();});
    vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(function(this:HTMLAnchorElement){links.push(this.download);});
    const user=await visit((url,options)=>{
      calls.push([url.pathname,Object.fromEntries(url.searchParams),new Headers(options.headers).get('Authorization')]);
      if(url.pathname.endsWith('/export')) return new Response(csv,{headers:{'Content-Type':'text/csv; charset=utf-8'}});
      const page=Number(url.searchParams.get('page'));
      return reply({...auditList,total:21,total_pages:2,page,items:[{...auditRow,audit_id:page===1?'audit-17':'audit-21'}]});
    });
    await screen.findByText('audit-17');
    for(const [label,value] of Object.entries({'关键词':'down','请求号':'req-51','操作者编号':'usr-1','项目编号':'proj-a','动作':'download','结果':'authorized','目标编号':'exec-23'})){
      await user.type(screen.getByLabelText(label),value);
    }
    await user.selectOptions(screen.getByLabelText('事件类别'),'query');
    expect(screen.getByText('导出 CSV')).toBeDisabled();
    await user.click(screen.getByText('应用筛选'));
    await user.click(screen.getByText('下一页'));
    await screen.findByText('audit-21');
    expect(screen.getByText('共 21 条 · 第 2 页')).toHaveFocus();
    await user.click(screen.getByText('导出 CSV'));
    await waitFor(()=>expect(links).toEqual(['audit-logs.csv']));
    const reader=new FileReader();
    reader.readAsText(create.mock.calls[0][0]);
    await waitFor(()=>expect(reader.result).toBe(csv.slice(1)));
    expect(calls.slice(1)).toEqual([
      [auditPath,{...parameters,page:'1',page_size:'20'},'Bearer valid.jwt'],
      [auditPath,{...parameters,cutoff:'snap+1',page:'2',page_size:'20'},'Bearer valid.jwt'],
      [auditPath+'/export',{...parameters,cutoff:'snap+1'},'Bearer valid.jwt'],
    ]);
    await user.click(screen.getByText('清空筛选'));
    expect(await screen.findByText('audit-17')).toBeVisible();
    expect(calls.at(-1)).toEqual([auditPath,{page:'1',page_size:'20'},'Bearer valid.jwt']);
  });

  it.each([
    [422,'AUDIT_EXPORT_LIMIT','缩小筛选范围'],
    [403,'DENIED','无权查看审计台账'],
    [503,'UNAVAILABLE','导出失败'],
    [200,'OK','导出失败'],
  ] as const)('does not save an invalid audit export or echo server errors (%i)',async(status,code,hint)=>{
    const save=vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(()=>{});
    const user=await visit(url=>url.pathname.endsWith('/export')?
      jsonResponse({code,message:'hidden-marker',request_id:'req',data:null},status):reply(auditList));
    await screen.findByText('audit-17');
    await user.click(screen.getByText('导出 CSV'));
    expect(await screen.findByText(new RegExp(hint))).toBeVisible();
    expect(screen.queryByText(/hidden-marker/)).toBeNull();
    expect(save).not.toHaveBeenCalled();
    if(status===403) expect(screen.queryByText('audit-17')).toBeNull();
  });

  it.each([
    ['html error page disguised as csv','<html><body>502 Bad Gateway</body></html>'],
    ['empty csv body','   \r\n'],
    ['header only without rows','audit_id,category,action,outcome,request_id,created_at,actor_user_id,project_id,target_id,release_id\r\n'],
    ['wrong header columns','id,category,action,outcome,request_id,created_at,actor_user_id,project_id,target_id,release_id\r\naudit-17,query,download,authorized,req-51,2026-12-10T10:00:00Z,usr-1,proj-a,exec-23,rel-1'],
    ['row count mismatch','audit_id,category,action,outcome,request_id,created_at,actor_user_id,project_id,target_id,release_id\r\naudit-17,query,download,authorized,req-51,2026-12-10T10:00:00Z,usr-1,proj-a,exec-23,rel-1\r\naudit-18,query,download,authorized,req-52,2026-12-10T10:00:00Z,usr-1,proj-a,exec-24,rel-1'],
    ['missing required category action outcome timestamp','audit_id,category,action,outcome,request_id,created_at,actor_user_id,project_id,target_id,release_id\r\naudit-17,,,,req-51,,,,,'],
    ['invalid trailing chars after closing quote','audit_id,category,action,outcome,request_id,created_at,actor_user_id,project_id,target_id,release_id\r\naudit-17,query,"down"load,authorized,req-51,2026-12-10T10:00:00Z,usr-1,proj-a,exec-23,rel-1'],
    ['stray empty quoted row before data','audit_id,category,action,outcome,request_id,created_at,actor_user_id,project_id,target_id,release_id\r\n""\r\naudit-17,query,download,authorized,req-51,2026-12-10T10:00:00Z,usr-1,proj-a,exec-23,rel-1'],
    ['truncated row with missing columns','audit_id,category,action,outcome,request_id,created_at,actor_user_id,project_id,target_id,release_id\r\naudit-17,query,download'],
    ['unclosed quote truncated csv','audit_id,category,action,outcome,request_id,created_at,actor_user_id,project_id,target_id,release_id\r\naudit-17,query,"download,authorized,req-51,2026-12-10T10:00:00Z,usr-1,proj-a,exec-23,rel-1'],
  ] as const)('rejects malformed audit CSV download (%s) without triggering file save',async(_,body)=>{
    const save=vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(()=>{});
    const user=await visit(url=>url.pathname.endsWith('/export')
      ? new Response(body,{headers:{'Content-Type':'text/csv; charset=utf-8'}})
      : reply(auditList));
    await screen.findByText('audit-17');
    await user.click(screen.getByText('导出 CSV'));
    expect(await screen.findByText(/导出失败/)).toBeVisible();
    expect(save).not.toHaveBeenCalled();
  });

  it('offers a retry after an unknown count and distinguishes zero events',async()=>{
    let n=0;
    const user=await visit(()=>reply(n++?{...auditList,total_pages:0,total:0,items:[],traces_dropped:0}:{...auditList,traces_dropped:null}));
    await user.click(await screen.findByText('重新加载'));
    expect(await screen.findByText('暂无符合条件的审计事件。')).toBeVisible();
    expect(screen.getByText('导出 CSV')).toBeDisabled();
  });

  it('follows an opaque request id across categories, ignoring an earlier delayed list',async()=>{
    const queries:unknown[]=[];
    let finish!:(value:Response)=>void;
    const pending=new Promise<Response>(resolve=>{finish=resolve;});
    const user=await visit(url=>{
      queries.push(Object.fromEntries(url.searchParams));
      if(queries.length===2) return pending;
      const item={...auditRow,request_id:'r+7&二',audit_id:queries.length===1?'audit-17':'audit-22'};
      return reply({...auditList,items:[item]});
    });
    await screen.findByText('audit-17');
    await user.selectOptions(screen.getByLabelText('事件类别'),'iam');
    await user.click(screen.getByText('应用筛选'));
    await user.click(screen.getByText('清空筛选'));
    await screen.findByText('audit-22');
    await act(async()=>finish(reply(auditList)));
    expect(screen.queryByText(/无法核对审计记录/)).toBeNull();
    expect(screen.queryByText('audit-17')).toBeNull();
    await user.click(screen.getByRole('button',{name:'追溯请求 r+7&二'}));
    expect(screen.getByLabelText('请求号')).toHaveValue('r+7&二');
    expect(queries.at(-1)).toEqual({request_id:'r+7&二',page:'1',page_size:'20'});
  });

  it('cancels a pending CSV when the administrator leaves the ledger',async()=>{
    let finish!:(value:Response)=>void;
    let signal:AbortSignal|null|undefined;
    const pending=new Promise<Response>(resolve=>{finish=resolve;});
    const user=await visit((url,options)=>{
      if(!url.pathname.endsWith('/export')) return reply(auditList);
      signal=options.signal;
      return pending;
    });
    await screen.findByText('audit-17');
    await user.click(screen.getByText('导出 CSV'));
    expect(screen.getByText('导出 CSV')).toBeDisabled();
    await user.click(screen.getByTestId('tab-gov-projects'));
    expect(signal?.aborted).toBe(true);
    await act(async()=>finish(new Response('audit_id',{headers:{'Content-Type':'text/csv'}})));
    expect(screen.queryByText('audit-17')).toBeNull();
  });

  it.each(['page','export','changed cutoff'])('requires a fresh query if the audit snapshot changes on %s',async mode=>{
    const calls:Record<string,string>[]=[];
    const user=await visit(url=>{
      calls.push(Object.fromEntries(url.searchParams));
      if(calls.length===2){
        if(mode==='changed cutoff') return reply({...auditList,page:2,total:21,total_pages:2,cutoff:'replacement'});
        return jsonResponse({code:'AUDIT_SNAPSHOT_CHANGED',message:'internal',data:null},409);
      }
      return reply({...auditList,total:21,total_pages:2,cutoff:calls.length===1?'snap+1':'snap+2'});
    });
    await screen.findByText('audit-17');
    await user.click(screen.getByText(mode==='export'?'导出 CSV':'下一页'));
    expect(await screen.findByRole('alert')).toHaveTextContent('重新查询');
    expect(screen.queryByText('audit-17')).toBeNull();
    expect(screen.getByText('导出 CSV')).toBeDisabled();
    await user.click(screen.getByText('重新加载'));
    await screen.findByText('audit-17');
    expect(calls[1].cutoff).toBe('snap+1');
    expect(calls[2]).toEqual({page:'1',page_size:'20'});
  });
});

describe('deployed background model limits', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  const generation = {
    model: 'generator', source: 'deployment', count_method: 'utf8_bytes', version: 'a'.repeat(64),
    window: 32000, output: 4096, output_reserve: 4096, margin: 1024, target_input: 40000, input_limit: 26880,
  };
  async function visit(model_budgets: unknown, extra={}, writes?:unknown[]) {
    window.history.pushState({}, '', '/governance');
    localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
    vi.stubGlobal('fetch', vi.fn(async (path: string, init?:RequestInit) => {
      if (path.endsWith('/auth/session')) return sessionForRole('admin');
      if (path.endsWith('/admin/platform-sk') && init?.method==='PUT') {
        writes?.push(JSON.parse(String(init.body)));
        return jsonResponse({code:'CONFIG_VERSION_CONFLICT',message:'conflict',data:null},409);
      }
      if (path.endsWith('/admin/platform-sk')) return reply({
        base_url: '', default_distill_model: 'generator', default_verify_model: 'verifier', version: 2, model_budgets, ...extra,
      });
      return reply({items: [], total: 0, permission_catalog: [], page: 1, page_size: 20});
    }));
    render(<App />);
    const user = userEvent.setup();
    await user.click(await screen.findByTestId('tab-gov-platform'));
    return screen.findByRole('region', {name: '后台模型预算'});
  }

  it('validates three slots and retains edits when clearing conflicts', async () => {
    const user=userEvent.setup();
    const writes:unknown[]=[];
    const pane=await visit([generation,{...generation,model:'second',audit_input_limit:12000,audit_output_reserve:800}],{
      secondary_verify_model:'second',verification_policy:{independent_verifier_count:2,quorum_required:2},
    },writes);
    expect(pane).toHaveTextContent('校验 1 · verifier');
    expect(screen.getByText('三模型互不相同')).toBeVisible();
    expect(screen.getByText('预算未齐备')).toBeVisible();
    expect(screen.getByText('semantic_v2 未就绪')).toBeVisible();
    expect(pane).toHaveTextContent('校验 2 · second');
    expect(pane).toHaveTextContent('审计输入 12000 字节 · 输出预留 800');
    expect(screen.getByText(/独立核验模型 2 · 需通过 2 票/)).toBeVisible();
    const save=screen.getByTestId('btn-save-platform-sk');
    const second=screen.getByLabelText('默认核验模型 2');
    await user.type(second,'generator');
    expect(screen.getByText('模型重复')).toBeVisible();
    expect(screen.getByText('semantic_v2 保存后核对')).toBeVisible();
    await user.click(save);
    expect(screen.getByText(/不能重复/)).toBeVisible();
    await user.click(screen.getByText('清除校验模型'));
    await user.click(save);
    expect(screen.getByText(/请先配置第一个核验模型/)).toBeVisible();
    expect(writes).toHaveLength(0);
    await user.click(screen.getByText('清除核验模型 2'));
    await user.click(save);
    expect(writes).toEqual([expect.objectContaining({expected_version:2,secondary_verify_model:'',default_verify_model:''})]);
    await user.type(second,'replacement');
    await user.type(screen.getByTestId('input-platform-verify-model'),'first');
    await user.click(save);
    expect(writes[1]).toMatchObject({secondary_verify_model:'replacement',default_verify_model:'first'});
    expect(second).toHaveValue('replacement');
  });

  it('reports absent model fields as incomplete platform configuration', async () => {
    await visit([], {default_distill_model:undefined,default_verify_model:undefined});
    expect(screen.getByText('模型槽位 0/3')).toBeVisible();
    expect(screen.getByText(/未配置推理模型.*未配置核对模型/)).toBeVisible();
    expect(screen.getByText('semantic_v2 未就绪')).toBeVisible();
  });

  it('keeps missing migration slots explicit and hides sensitive policy details', async () => {
    const pane = await visit([], {default_distill_model:'',default_verify_model:'first#hidden',secondary_verify_model:'',
      verification_policy:{independent_verifier_count:1,quorum_required:1,blockers:['first#hidden']}});
    expect(screen.getByText(/未配置核对模型 2/)).toBeVisible();
    expect(pane).not.toHaveTextContent('qwen-plus');
    expect(document.body).not.toHaveTextContent('first#hidden');
    expect(screen.getByTestId('btn-save-platform-sk')).toBeEnabled();
  });

  it('shows deployed model limits and blocks a verifier with no trusted window', async () => {
    const pane = await visit([generation]);
    expect(pane).toHaveTextContent('生成 · generator');
    expect(pane).toHaveTextContent('部署配置');
    expect(pane).toHaveTextContent('utf8_bytes');
    expect(pane).toHaveTextContent('窗口 32000');
    expect(pane).toHaveTextContent('输出上限 4096');
    expect(pane).toHaveTextContent('安全余量 1024');
    expect(pane).toHaveTextContent('目标输入 40000');
    expect(pane).toHaveTextContent('有效输入 26880');
    expect(pane).toHaveTextContent(generation.version);
    expect(pane).toHaveTextContent('校验 1 · verifier');
    expect(pane).toHaveTextContent('缺少可信预算，已阻止调用');
    expect(pane.querySelector('input,button,select')).toBeNull();
  });

  it.each([
    [{...generation, source: 'probe'}, '缺少可信预算'],
    [{...generation, count_method: 'guess'}, '缺少可信预算'],
    [{...generation, version: ''}, '缺少可信预算'],
    [{...generation, input_limit: 0, window: 1024}, '窗口不足，已阻止调用'],
  ] as const)('does not claim a usable input allowance for invalid limits %#', async (bad, problem) => {
    const pane = await visit([bad, {...generation, model: 'verifier', input_limit: 15600}]);
    expect(pane).toHaveTextContent(problem);
    expect(pane).not.toHaveTextContent('有效输入 26880');
    expect(pane).toHaveTextContent('有效输入 15600');
  });
});
