import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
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

function adminSessionResponse() {
  return jsonResponse({
    code: 'OK',
    message: 'success',
    request_id: 'req_sess',
    data: {
      session_id: 'sess_ops',
      expires_at_utc: '2026-12-14T23:59:00Z',
      user: {
        user_id: 'usr_admin',
        username: 'ops-admin',
        display_name: 'Ops Admin',
        auth_method: 'password',
        status: 'active',
        role_id: 'admin',
        role_name: '平台管理员',
        permissions: ['ask:chat', 'personal:workspace', 'iam:grant_users', 'admin:platform'],
      },
      authorized_projects: [],
      credential_status: {
        litellm_sk_bound: true,
        litellm_sk_masked: 'sk-••••1111',
        litellm_base_url: 'https://litellm-gateway.internal.corp/v1',
        dtb_dev_key_bound: false,
        dtb_dev_key_masked: null,
      },
    },
  });
}

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

describe('AgentRunnersModelsFlow integration (S13.2 & S13-A2)', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
    window.history.pushState({}, '', '/governance');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each(['probe-last','refresh-last','ignored','wrong-gateway'])('keeps capability results on the saved configuration (%s)',async mode=>{
    const user=userEvent.setup();
    const delayed=createDeferred<Response>();
    let version=1;
    const gateway='https://gateway.internal';
    const ok=(data:unknown)=>jsonResponse({code:'OK',data,request_id:'trace'});
    const cap=(v:number)=>({snapshot_id:'cap-'+v,model_id:'qa',gateway_config_version:v,gateway_base_url:gateway,
      probe_status:'ok',vision_status:'unknown',thinking_status:'unknown',probed_at_utc:'version-'+v});
    const list=(v:number)=>ok({platform_config_version:v,platform_gateway_base_url:gateway,items:[cap(v)]});
    const saved:unknown[]=[];
    vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
      if(path.endsWith('/auth/session'))return adminSessionResponse();
      if(path.endsWith('/platform-sk')){
        if(init.method==='PUT'){version++;saved.push(JSON.parse(String(init.body)));}
        return ok({version,base_url:gateway,approved_base_urls:[gateway],default_distill_model:'',default_verify_model:'qa#private'});
      }
      if(path.endsWith('/capabilities'))return version===2 && mode==='refresh-last'?delayed.promise:list(version);
      if(path.endsWith('/probe'))return delayed.promise;
      return ok({items:[],total:0});
    }));
    render(<App/>);
    await user.click(await screen.findByTestId('tab-gov-platform'));
    const input=await screen.findByTestId('input-probe-model-id');
    await user.type(input,'qa#custom');
    expect(input).toHaveValue('qa#custom');
    await user.clear(input);await user.type(input,'qa');
    await user.click(screen.getByTestId('checkbox-probe-authorized'));
    if(mode!=='refresh-last')await user.click(screen.getByTestId('btn-probe-model'));
    const generation=screen.getByTestId('input-platform-distill-model');
    await user.type(generation,'generation#custom');
    expect(generation).toHaveValue('generation#custom');
    expect(screen.getByTestId('platform-admin-panel').innerHTML).not.toContain('qa#private');
    if(mode==='probe-last' || mode==='refresh-last'){
      await user.click(screen.getByTestId('btn-save-platform-sk'));
      expect(saved[0]).toMatchObject({default_distill_model:'generation#custom',default_verify_model:'qa#private'});
      if(mode==='refresh-last')await user.click(screen.getByTestId('btn-save-platform-sk'));
      await screen.findByText('version-'+version,{exact:false});
    }
    const snapshot={...cap(1),probed_at_utc:'discard-me',gateway_base_url:mode==='wrong-gateway'?'other':gateway};
    await act(async()=>delayed.resolve(mode==='refresh-last'?list(2):ok({snapshot,stale_ignored:mode==='ignored',probe_status:'ok'})));
    expect(screen.getByTestId('cap-probed-at-qa')).toHaveTextContent('version-'+version);
    expect(screen.queryByText(/discard-me/)).toBeNull();
  });

  it('registers only package metadata and distinguishes enabled, verified, and disabled runners',async()=>{
    const user=userEvent.setup();
    const calls:unknown[]=[];
    const row={agent_id:'claude',display_name:'Claude Code',npm_package:'@anthropic-ai/claude-code',
      protocol_family:'anthropic_claude',enabled:false,builtin:true,version:1,
      pinned_version:'1.0.0',default_models:['sonnet#claude'],candidate_status:'unverified',
      readiness_status:'unverified',selectable:false,handshake_verified:false};
    vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
      const ok=(data:unknown)=>jsonResponse({code:'OK',message:'ok',request_id:'r',data});
      if(path.endsWith('/auth/session')) return adminSessionResponse();
      if(path.endsWith('/platform-sk')) return ok({bound:false,version:1,approved_base_urls:[],base_url:''});
      if(path.endsWith('/agent-runners') && init.method==='GET') return ok({items:[
        row,{...row,agent_id:'codex',display_name:'Codex',npm_package:'@openai/codex',protocol_family:'openai_codex'},
      ],selectable_count:0,platform_config_version:1});
      if(path.endsWith('/agent-runners/claude/verify')){
        return ok({runner:{...row,version:2,candidate_status:'ready',readiness_status:'ready',
          active_version:'1.0.0',handshake_verified:true},verification_status:'ready',startup_ok:true,handshake_ok:true});
      }
      if(path.endsWith('/agent-runners') && init.method==='POST'){
        const data=JSON.parse(String(init.body));
        calls.push(data);
        return ok({...row,...data,builtin:false});
      }
      return ok({items:[],total:0});
    }));
    render(<App/>);
    await user.click(await screen.findByTestId('tab-gov-platform'));
    expect(await screen.findByTestId('runner-card-claude')).toHaveTextContent('Claude Code 协议');
    expect(screen.getByTestId('runner-card-codex')).toHaveTextContent('Codex 协议');
    expect(screen.getByTestId('platform-admin-panel').innerHTML).not.toMatch(/#claude|internal\.corp/);
    await user.click(screen.getByTestId('btn-open-verify-claude'));
    await user.click(screen.getByTestId('btn-submit-verify-runner'));
    expect(await screen.findByText(/已通过启动与协议握手，仍处于禁用状态/)).toBeVisible();
    expect(screen.getByTestId('runner-selectable-claude')).toHaveTextContent('已禁用');
    await user.click(screen.getByTestId('btn-open-register-runner'));
    await user.type(screen.getByTestId('input-reg-runner-id'),'team');
    await user.type(screen.getByTestId('input-reg-runner-name'),'Team');
    await user.selectOptions(screen.getByTestId('select-reg-runner-proto'),'openai_codex');
    const pkg=screen.getByTestId('input-reg-runner-pkg');
    await user.type(pkg,'npm run team');
    await user.click(screen.getByTestId('btn-submit-register-runner'));
    expect(screen.getByTestId('reg-runner-error')).toHaveTextContent('NPM 包名');
    expect(calls).toEqual([]);
    await user.clear(pkg);
    await user.type(pkg,'@acme/team');
    await user.type(screen.getByTestId('input-reg-runner-models'),'team#codex');
    await user.click(screen.getByTestId('btn-submit-register-runner'));
    expect(await screen.findByTestId('runner-card-team')).toHaveTextContent('未就绪不可选');
    expect(calls).toEqual([{agent_id:'team',display_name:'Team',npm_package:'@acme/team',
      protocol_family:'openai_codex',default_models:['team#codex'],pinned_version:'0.1.0',candidate_image_digest:null,enabled:true}]);
  });

  it('verifies pi runner readiness, shows unknown on probe timeout, and keeps user model selection isolated from late probe responses', async () => {
    const user = userEvent.setup();
    const validDigest = 'sha256:' + 'a'.repeat(64);
    const badUpgradeDigest = 'sha256:' + 'b'.repeat(64);

    const piRunner = {
      agent_id: 'pi',
      display_name: 'pi Coding Agent (RPC)',
      npm_package: '@mariozechner/pi-coding-agent',
      protocol_family: 'pi_rpc',
      builtin: true,
      enabled: true,
      default_models: ['model-slow', 'model-fast'],
      pinned_version: '0.52.3',
      active_version: null as string | null,
      active_image_digest: null as string | null,
      handshake_verified: false,
      protocol_capabilities: {} as Record<string, unknown>,
      candidate_version: '0.52.3',
      candidate_image_digest: null as string | null,
      candidate_status: 'unverified',
      rollback_version: null as string | null,
      rollback_image_digest: null as string | null,
      readiness_status: 'unverified',
      selectable: false,
      last_verified_at_utc: null as string | null,
      last_latency_ms: null as number | null,
      last_diagnostic: null as string | null,
      version: 1,
      updated_at_utc: '2026-12-14T22:00:00Z',
    };

    const slowDeferred = createDeferred<Response>();

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost');
      const path = url.pathname;
      const method = (init?.method || 'GET').toUpperCase();

      if (path === '/api/v1/auth/session') return adminSessionResponse();
      if (path === '/api/v1/projects') {
        return jsonResponse({ code: 'OK', message: 'success', request_id: 'r', data: { items: [], total: 0 } });
      }
      if (path === '/api/v1/admin/platform-sk') {
        return jsonResponse({
          code: 'OK',
          message: 'success',
          request_id: 'r',
          data: {
            bound: false,
            masked_key: null,
            key_version: null,
            base_url: 'https://litellm-gateway.internal.corp/v1',
            approved_base_urls: ['https://litellm-gateway.internal.corp/v1'],
            default_distill_model: '',
            default_verify_model: '',
            version: 1,
            updated_at_utc: '2026-12-14T22:00:00Z',
          },
        });
      }
      if (path === '/api/v1/admin/infra/services') {
        return jsonResponse({
          code: 'OK',
          message: 'success',
          request_id: 'r',
          data: { items: [], stale_threshold_seconds: 600 },
        });
      }
      if (path === '/api/v1/admin/agent-runners' && method === 'GET') {
        return jsonResponse({
          code: 'OK',
          message: 'success',
          request_id: 'r',
          data: { items: [piRunner], selectable_count: piRunner.selectable ? 1 : 0, platform_config_version: 1 },
        });
      }
      if (path === '/api/v1/admin/litellm/models/capabilities' && method === 'GET') {
        return jsonResponse({
          code: 'OK',
          message: 'success',
          request_id: 'r',
          data: {
            items: [
              {
                snapshot_id: 'mcap_stale',
                model_id: 'legacy-model',
                gateway_base_url: 'https://litellm-gateway.internal.corp/v1',
                gateway_config_version: 1,
                vision_status: 'supported',
                vision_supported: true,
                thinking_status: 'unsupported',
                thinking_levels: ['off'],
                probe_status: 'ok',
                snapshot_stale: true,
                stale_reason: 'ttl_expired',
                latency_ms: 21,
                probed_at_utc: '2026-12-14T20:00:00Z',
                diagnostic: null,
              },
            ],
            platform_config_version: 1,
            platform_gateway_base_url: 'https://litellm-gateway.internal.corp/v1',
            stale_threshold_seconds: 3600,
          },
        });
      }
      if (path === '/api/v1/admin/agent-runners/pi/verify' && method === 'POST') {
        const body = JSON.parse(String(init?.body || '{}')) as {
          candidate_version?: string | null;
          candidate_image_digest?: string | null;
        };
        if (body.candidate_image_digest === validDigest) {
          piRunner.active_version = '0.52.3';
          piRunner.active_image_digest = validDigest;
          piRunner.handshake_verified = true;
          piRunner.readiness_status = 'ready';
          piRunner.candidate_status = 'ready';
          piRunner.selectable = true;
          piRunner.protocol_capabilities = { streaming: true, mcp_http: true };
          piRunner.last_verified_at_utc = '2026-12-14T22:05:00Z';
          piRunner.last_latency_ms = 38;
          piRunner.version += 1;
          return jsonResponse({
            code: 'OK',
            message: 'verified',
            request_id: 'r_v1',
            data: {
              runner: { ...piRunner },
              verification_status: 'ready',
              startup_ok: true,
              handshake_ok: true,
              stale_ignored: false,
              diagnostic: 'Handshake verified',
            },
          });
        }
        // Failed upgrade keeps active_version=0.52.3 and selectable=true
        piRunner.candidate_version = body.candidate_version ?? '0.53.0';
        piRunner.candidate_image_digest = badUpgradeDigest;
        piRunner.candidate_status = 'failed';
        piRunner.last_diagnostic = 'Candidate handshake failed ([REDACTED])';
        piRunner.version += 1;
        return jsonResponse({
          code: 'OK',
          message: 'failed',
          request_id: 'r_v2',
          data: {
            runner: { ...piRunner },
            verification_status: 'failed',
            startup_ok: true,
            handshake_ok: false,
            stale_ignored: false,
            diagnostic: piRunner.last_diagnostic,
          },
        });
      }
      if (path === '/api/v1/admin/litellm/models/model-slow/probe' && method === 'POST') {
        return slowDeferred.promise;
      }
      if (path === '/api/v1/admin/litellm/models/model-fast/probe' && method === 'POST') {
        return jsonResponse({
          code: 'OK',
          message: 'timeout',
          request_id: 'r_fast',
          data: {
            snapshot: {
              snapshot_id: 'mcap_fast',
              model_id: 'model-fast',
              gateway_base_url: 'https://litellm-gateway.internal.corp/v1',
              gateway_config_version: 1,
              vision_status: 'unknown',
              vision_supported: null,
              thinking_status: 'unknown',
              thinking_levels: [],
              probe_status: 'timeout',
              snapshot_stale: false,
              stale_reason: null,
              latency_ms: 8001,
              probed_at_utc: '2026-12-14T22:06:00Z',
              diagnostic: 'Probe request timed out ([REDACTED])',
            },
            measured_at_utc: '2026-12-14T22:06:00Z',
            probe_status: 'timeout',
            vision_status: 'unknown',
            thinking_status: 'unknown',
            thinking_levels: [],
            stale_ignored: false,
            persisted: true,
            diagnostic: 'Probe request timed out ([REDACTED])',
          },
        });
      }
      throw new Error(`Unexpected fetch: ${method} ${path}`);
    });

    vi.stubGlobal('fetch', fetchMock);
    render(<App />);

    await user.click(await screen.findByTestId('tab-gov-platform'));
    expect(await screen.findByTestId('agent-runners-section')).toBeInTheDocument();

    // Seeded pi starts unverified & unselectable; stale snapshot shows 过期快照
    expect(screen.getByTestId('agent-runners-section').innerHTML).not.toMatch(/internal\.corp|#claude/);
    expect(screen.getByTestId('input-probe-model-id')).toHaveValue('');
    expect(screen.getByTestId('runner-selectable-pi')).toHaveTextContent('未就绪不可选');
    expect(screen.getByTestId('cap-stale-legacy-model')).toHaveTextContent('过期快照');

    // Verify pi startup & handshake -> transitions to 可选
    await user.click(screen.getByTestId('btn-open-verify-pi'));
    await user.type(screen.getByTestId('input-verify-runner-digest'), validDigest);
    await user.click(screen.getByTestId('btn-submit-verify-runner'));
    await waitFor(() => {
      expect(screen.getByTestId('runner-selectable-pi')).toHaveTextContent('可选');
    });
    expect(screen.getByTestId('runner-active-version-pi')).toHaveTextContent('0.52.3');

    // Bad candidate upgrade keeps active version 0.52.3 intact
    await user.click(screen.getByTestId('btn-open-verify-pi'));
    await user.clear(screen.getByTestId('input-verify-runner-ver'));
    await user.type(screen.getByTestId('input-verify-runner-ver'), '0.53.0');
    await user.clear(screen.getByTestId('input-verify-runner-digest'));
    await user.type(screen.getByTestId('input-verify-runner-digest'), badUpgradeDigest);
    await user.click(screen.getByTestId('btn-submit-verify-runner'));
    await waitFor(() => {
      expect(screen.getByTestId('runner-diagnostic-pi')).toHaveTextContent('核对版本与握手协议');
    });
    expect(screen.getByTestId('runner-active-version-pi')).toHaveTextContent('0.52.3');

    expect(screen.getByTestId('runner-card-pi')).toHaveTextContent('候选版本 0.53.0 · 验证失败');
    expect(screen.getByTestId('runner-card-pi')).toHaveTextContent('仍使用 0.52.3');

    // S13-A2: Start probing model-slow, immediately switch input to model-fast, probe timeout model-fast,
    // then resolve model-slow late -> selection MUST remain model-fast while both measurements are recorded accurately!
    const modelInput = screen.getByTestId('input-probe-model-id') as HTMLInputElement;
    await user.clear(modelInput);
    await user.type(modelInput, 'model-slow');
    expect(screen.getByTestId('btn-probe-model')).toBeDisabled();
    await user.click(screen.getByTestId('checkbox-probe-authorized'));
    await user.click(screen.getByTestId('btn-probe-model'));

    // Switch user selection while model-slow probe is in flight
    await user.click(screen.getByTestId('chip-probe-model-model-fast'));
    expect(modelInput.value).toBe('model-fast');

    // Probe timeout on model-fast -> shows 未知 badges
    await user.click(screen.getByTestId('btn-probe-model'));
    expect(await screen.findByTestId('cap-vision-model-fast')).toHaveTextContent('视觉：未知');
    expect(screen.getByTestId('cap-thinking-model-fast')).toHaveTextContent('思考：未知');

    // Now resolve late probe response for model-slow
    slowDeferred.resolve(
      jsonResponse({
        code: 'OK',
        message: 'ok',
        request_id: 'r_slow',
        data: {
          snapshot: {
            snapshot_id: 'mcap_slow',
            model_id: 'model-slow',
            gateway_base_url: 'https://litellm-gateway.internal.corp/v1',
            gateway_config_version: 1,
            vision_status: 'supported',
            vision_supported: true,
            thinking_status: 'supported',
            thinking_levels: ['off', 'low', 'medium', 'high'],
            probe_status: 'ok',
            snapshot_stale: false,
            stale_reason: null,
            latency_ms: 410,
            probed_at_utc: '2026-12-14T22:05:50Z',
            diagnostic: null,
          },
          measured_at_utc: '2026-12-14T22:05:50Z',
          probe_status: 'ok',
          vision_status: 'supported',
          thinking_status: 'supported',
          thinking_levels: ['off', 'low', 'medium', 'high'],
          stale_ignored: false,
          persisted: true,
          diagnostic: null,
        },
      }),
    );

    expect(await screen.findByTestId('cap-probed-at-model-slow')).toHaveTextContent(
      '2026-12-14T22:05:50Z',
    );
    // Late response NEVER overwrote current model selection!
    expect((screen.getByTestId('input-probe-model-id') as HTMLInputElement).value).toBe('model-fast');
  });
});
