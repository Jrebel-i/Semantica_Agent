import {draftPng, pngItem} from './chatFixtures';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
import type { components } from '../api/schema.generated';
import type { ProjectItem } from '../lib/projectsApi';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function versionAndReady(url: string) {
  if (url.includes('/api/v1/system/version')) {
    return jsonResponse({
      code: 'OK',
      message: 'success',
      request_id: 'req_ver',
      data: {
        app_version: '0.1.0',
        git_sha: 'abc1234',
        build_id: '0.1.0+abc1234',
        migration_head: '0008_credential_vault',
        web_build: null,
        build_aligned: true,
        alignment_status: 'aligned',
        alignment_reason: 'ok',
        server_time_utc: '2026-12-14T00:00:00Z',
      },
    });
  }
  return jsonResponse({
    code: 'OK',
    message: 'ready',
    request_id: 'req_ready',
    data: {
      status: 'ready',
      ready: true,
      checks: { database: 'ok', migrations: 'ok' },
      migration_head: '0008_credential_vault',
      expected_migration_head: '0008_credential_vault',
      detail: 'ready',
      checked_at_utc: '2026-12-14T00:00:00Z',
    },
  });
}

describe('Personal Settings account, masked credentials, and Ask readiness', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'jwt_user_1');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function setup() {
    const vision = { model_id: 'vision', vision_supported: true, thinking_levels: ['low', 'high'] };
    const plain = { model_id: 'plain', vision_supported: false, thinking_levels: [] };
    const pool: components['schemas']['PersonalModelPool'] = {
      bound: true, synced_at_utc: '2026-12-14T00:00:00Z', sync_error: null,
      runners: [
        { agent_id: 'pi', display_name: 'Pi', protocol_family: 'pi_rpc',
          mode: 'inherit', model_ids: null, selected_model_ids: ['vision', 'plain'], models: [vision, plain] },
        { agent_id: 'codex', display_name: 'Codex', protocol_family: 'openai_codex',
          mode: 'custom', model_ids: ['plain'], selected_model_ids: ['plain'], models: [plain] },
      ],
    };
    const writes: unknown[] = [];
    const failures = { stale: false, read: false, save: false, sync: false };
    const warehouseProj: ProjectItem = {
      storage_backend: 'legacy',
      project_id: 'proj_dw',
      name: '数仓甲',
      description: '',
      type: 'warehouse',
      default_dialect: 'Doris',
      git_repo_url: '',
      dtb_pull_configured: false,
      neo4j_db: 'sda_proj_dw',
      milvus_collection: 'sda_proj_dw_chunks',
      status: 'active',
      provision_state: { graph_db: 'done', vector_collection: 'done' },
      last_error: null,
      git_head: null,
      b_table_count: 0,
      members_version: 1,
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
      archived_at_utc: null,
    };

    let llmBound = true;
    let llmMasked: string | null = 'sk-••••9999';
    let dtbBound = true;
    let dtbMasked: string | null = 'dtb••••8888';

    window.history.pushState({}, '', '/p/proj_dw');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || 'GET').toUpperCase();

        if (url.includes('/api/v1/chat/sessions')) {
          const data = url.includes('/attachments') ? method==='GET'?{items:[]}:pngItem :
            method==='POST' ? {...JSON.parse(String(init?.body)),session_id:'s1',lifecycle:'active'} : {items:[],total:0};
          return jsonResponse({code:'OK',request_id:'req_chat',message:'ok',data});
        }
        const ok = () => jsonResponse({ code: 'OK', request_id: 'req_pool', message: 'ok', data: pool });
        const fail = () => jsonResponse({ code: 'FAILED', request_id: 'req_fail', message: 'failed' }, 502);
        if (url.endsWith('/api/v1/me/agent-model-bindings')) {
          if (method === 'GET') {
            pool.bound = llmBound;
            return failures.read ? Promise.reject(new Error('offline')) : ok();
          }
          if (method === 'PUT') {
            if (failures.stale) {
              pool.runners = [];
              return jsonResponse({ code: 'RUNNER_NOT_READY', request_id: 'req_fail', message: 'stale' }, 422);
            }
            if (failures.save) return fail();
            const body = JSON.parse(String(init?.body));
            const runner = pool.runners.find((item) => item.agent_id === body.agent_id);
            if (!runner) return fail();
            writes.push(body);
            runner.model_ids = body.model_ids;
            runner.mode = body.model_ids === null ? 'inherit' : body.model_ids.length ? 'custom' : 'empty';
            runner.selected_model_ids = body.model_ids ?? runner.models.map((item) => item.model_id);
            return ok();
          }
        }
        if (url.endsWith('/api/v1/me/litellm/sync-models') && method === 'POST') {
          pool.sync_error = failures.sync ? 'SYNC_FAILED' : null;
          return failures.sync ? fail() : ok();
        }

        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_sess',
              data: {
                session_id: 'sess_u1',
                expires_at_utc: '2026-12-14T20:00:00Z',
                user: {
                  user_id: 'usr_1',
                  username: 'dt_alice',
                  display_name: '艾丽斯',
                  auth_method: 'dingtalk',
                  status: 'active',
                  role_id: 'user',
                  role_name: '业务问数成员',
                  permissions: ['ask:chat', 'personal:workspace'],
                },
                authorized_projects: [
                  {
                    project_id: 'proj_dw',
                    name: '数仓甲',
                    effective_permissions: ['ask:chat', 'personal:workspace'],
                  },
                ],
                credential_status: {
                  litellm_sk_bound: llmBound,
                  litellm_sk_masked: llmMasked,
                  litellm_base_url: llmBound ? 'https://litellm-gateway.internal.corp/v1' : null,
                  dtb_dev_key_bound: dtbBound,
                  dtb_dev_key_masked: dtbMasked,
                },
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_projs',
              data: { items: [warehouseProj], total: 1 },
            }),
          );
        }
        if (url.includes('/api/v1/projects/proj_dw/warehouse-overview')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_wo',
              data: {
                project_id: 'proj_dw',
                default_dialect: 'Doris',
                neo4j_db: 'sda_proj_dw',
                milvus_collection: 'sda_proj_dw_chunks',
                dtb_pull_configured: false,
                b_table_count: 0,
                git_head: null,
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/me/credentials') && method === 'GET') {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_me_creds',
              data: {
                litellm_sk_bound: llmBound,
                litellm_sk_masked: llmMasked,
                litellm_base_url: llmBound ? 'https://litellm-gateway.internal.corp/v1' : null,
                litellm_key_version: llmBound ? 'v1' : null,
                litellm_updated_at_utc: '2026-12-14T00:00:00Z',
                dtb_dev_key_bound: dtbBound,
                dtb_dev_key_masked: dtbMasked,
                dtb_key_version: dtbBound ? 'v1' : null,
                dtb_updated_at_utc: '2026-12-14T00:00:00Z',
                approved_litellm_base_urls: ['https://litellm-gateway.internal.corp/v1'],
                online_chat_available: llmBound,
                sql_generation_available: true,
                sql_execution_available: dtbBound,
              },
            }),
          );
        }
        if (url.includes('/api/v1/me/credentials/litellm-sk') && method === 'PUT') {
          llmBound = true;
          llmMasked = 'sk-••••7777';
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'bound',
              request_id: 'req_put_llm',
              data: {
                purpose: 'user_litellm_sk',
                owner_type: 'user',
                owner_id: 'usr_1',
                bound: true,
                masked_key: llmMasked,
                base_url: 'https://litellm-gateway.internal.corp/v1',
                key_version: 'v1',
                updated_at_utc: '2026-12-14T00:01:00Z',
              },
            }),
          );
        }
        if (url.includes('/api/v1/me/credentials/litellm-sk') && method === 'DELETE') {
          llmBound = false;
          llmMasked = null;
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'unbound',
              request_id: 'req_del_llm',
              data: {
                purpose: 'user_litellm_sk',
                owner_type: 'user',
                owner_id: 'usr_1',
                bound: false,
              },
            }),
          );
        }
        if (url.includes('/api/v1/me/credentials/dtb-dev-key') && method === 'DELETE') {
          dtbBound = false;
          dtbMasked = null;
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'unbound',
              request_id: 'req_del_dtb',
              data: {
                purpose: 'user_dtb_dev_key',
                owner_type: 'user',
                owner_id: 'usr_1',
                bound: false,
              },
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    return { failures, writes, pool };
  }

  it('opens settings from avatar, binds/replaces without echoing secret, cancels unbind safely, and updates Ask box on unbind', async () => {
    const user = userEvent.setup();
    setup();
    render(<App />);

    // 1. Both credentials bound -> Ask readiness enables both chat and read-only SQL execution.
    await waitFor(() => {
      expect(screen.getByTestId('btn-ask-sql-execute')).toBeEnabled();
    });
    await waitFor(() => expect(screen.getByTestId('btn-ask-send')).toBeEnabled());

    // 2. Click bottom-left avatar to open /settings.
    await user.click(screen.getByTitle('打开个人设置'));
    await waitFor(() => {
      expect(screen.getByTestId('settings-identity-card')).toHaveTextContent('钉钉登录');
    });
    expect(screen.getByTestId('masked-litellm-sk')).toHaveTextContent('sk-••••9999');
    expect(screen.getByTestId('masked-dtb-key')).toHaveTextContent('dtb••••8888');

    // Toggle appearance live preview.
    await user.click(screen.getByTestId('settings-theme-dark'));
    expect(document.documentElement.classList.contains('dark')).toBe(true);

    // Switch settings page selector (mobile bar) and return to account.
    await user.selectOptions(screen.getByTestId('settings-mobile-select'), 'models');
    expect(await screen.findByText('跟随平台默认')).toBeVisible();
    await user.selectOptions(screen.getByTestId('settings-mobile-select'), 'account');

    // 3. Manage LiteLLM SK -> password input starts empty (NEVER echoes old secret) -> replace!
    await user.click(screen.getByTestId('btn-manage-litellm-sk'));
    expect(screen.getByTestId('input-credential-secret')).toHaveValue('');
    expect(screen.getByTestId('modal-bound-masked-state')).toHaveTextContent('sk-••••9999');
    await user.type(screen.getByTestId('input-credential-secret'), 'sk-new-secret-7777');
    await user.click(screen.getByTestId('btn-submit-credential-secret'));
    await waitFor(() => {
      expect(screen.getByTestId('masked-litellm-sk')).toHaveTextContent('sk-••••7777');
    });

    // 4. Manage DTB Dev Key -> open unbind confirm -> explain SQL generation impact -> CANCEL keeps bound!
    await user.click(screen.getByTestId('btn-manage-dtb-dev-key'));
    await user.click(screen.getByTestId('btn-open-unbind-confirm'));
    expect(screen.getByTestId('unbind-confirm-modal')).toHaveTextContent('生成');
    await user.click(screen.getByTestId('btn-cancel-unbind'));
    expect(screen.queryByTestId('unbind-confirm-modal')).not.toBeInTheDocument();
    expect(screen.getByTestId('status-dtb-dev-key')).toHaveTextContent('已绑定');

    // 5. Confirm unbind DTB Dev Key -> return to workbench -> SQL validate still enabled, execute disabled!
    await user.click(screen.getByTestId('btn-open-unbind-confirm'));
    await user.click(screen.getByTestId('btn-confirm-unbind'));
    await waitFor(() => {
      expect(screen.getByTestId('status-dtb-dev-key')).toHaveTextContent('未绑定');
    });

    await user.click(screen.getByTestId('btn-settings-return-workbench'));
    await waitFor(() => {
      expect(screen.getByTestId('ask-credential-readiness')).toBeInTheDocument();
    });
    await waitFor(() => expect(screen.getByTestId('btn-ask-send')).toBeEnabled());
    expect(screen.getByTestId('btn-ask-sql-validate')).toBeEnabled();
    expect(screen.getByTestId('btn-ask-sql-execute')).toBeDisabled();

    // 6. Unbind LiteLLM SK -> Ask send becomes disabled with 412 prompt.
    await user.click(screen.getByTitle('打开个人设置'));
    await waitFor(() => {
      expect(screen.getByTestId('btn-manage-litellm-sk')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('btn-manage-litellm-sk'));
    await user.click(screen.getByTestId('btn-open-unbind-confirm'));
    expect(
      screen.getByRole('dialog', { name: '确认解绑对话模型凭据？' }),
    ).toHaveTextContent('412');
    await user.click(screen.getByTestId('btn-confirm-unbind'));
    await waitFor(() => {
      expect(screen.getByTestId('status-litellm-sk')).toHaveTextContent('未绑定');
    });

    await user.click(screen.getByTestId('btn-settings-return-workbench'));
    await waitFor(() => {
      expect(screen.getByTestId('btn-ask-send')).toBeDisabled();
    });
    expect(screen.getByTestId('btn-ask-send')).toHaveTextContent('412');
  });

  it('persists per-runner selections and returns to the empty runner without losing the draft', async () => {
    const { writes } = setup();
    const user = userEvent.setup();
    const app = render(<App />);
    await user.type(await screen.findByLabelText('问数草稿'), '我的问题');
    await user.selectOptions(await screen.findByLabelText('问数运行器'), 'codex');
    await user.click(screen.getByRole('link', { name: '模型偏好' }));
    expect(await screen.findByText('自定义模型')).toBeVisible();
    await user.click(screen.getByRole('button', { name: '清空选择' }));
    expect(await screen.findByText('已清空选择')).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Pi' }));
    expect(screen.getByText('跟随平台默认')).toBeVisible();
    await user.type(screen.getByLabelText('搜索模型'), 'PLAI');
    expect(screen.queryByLabelText('vision')).toBeNull();
    await user.click(screen.getByLabelText('plain'));
    await user.clear(screen.getByLabelText('搜索模型'));
    await user.selectOptions(screen.getByLabelText('筛选模型'), 'selected');
    expect(screen.queryByLabelText('plain')).toBeNull();
    expect(screen.getByLabelText('vision')).toBeChecked();
    await user.click(screen.getByTestId('btn-settings-return-desktop'));
    expect(await screen.findByText(/Codex.*无法发送/)).toBeVisible();
    expect(screen.getByTestId('btn-ask-send')).toBeDisabled();
    expect(screen.getByLabelText('问数草稿')).toHaveValue('我的问题');
    expect(window.location.pathname).toContain('/p/proj_dw');
    await user.click(screen.getByRole('link', { name: '模型偏好' }));
    expect(await screen.findByRole('button', { name: 'Codex', pressed: true })).toBeVisible();
    app.unmount();
    render(<App />);
    expect(await screen.findByText('已清空选择')).toBeVisible();
    await user.click(screen.getByRole('button', { name: '恢复默认' }));
    expect(await screen.findByText('跟随平台默认')).toBeVisible();
    expect(writes).toEqual([
      { agent_id: 'codex', model_ids: [] },
      { agent_id: 'pi', model_ids: ['vision'] },
      { agent_id: 'codex', model_ids: null },
    ]);
    await user.click(screen.getByTestId('btn-settings-return-workbench'));
    await user.selectOptions(await screen.findByLabelText('问数运行器'), 'codex');
    expect(screen.getByLabelText('问数模型')).toHaveValue('plain');
    expect(screen.getByTestId('btn-ask-send')).toBeEnabled();
  });

  it('blocks incompatible drafts and limits thinking levels after a model change', async () => {
    setup();
    const user = userEvent.setup();
    render(<App />);
    await user.selectOptions(await screen.findByLabelText('思考档位'), 'high');
    await user.upload(screen.getByLabelText('添加图片'), draftPng());
    await user.selectOptions(screen.getByLabelText('问数模型'), 'plain');
    expect(screen.getByLabelText('思考档位')).toBeDisabled();
    expect(screen.queryByRole('option', { name: 'high' })).toBeNull();
    expect(screen.getByLabelText('添加图片')).toBeDisabled();
    expect(screen.getByTestId('btn-ask-send')).toBeDisabled();
    expect(screen.getByText(/不支持图片/)).toBeVisible();
    await user.click(screen.getByRole('button', { name: '移除图片' }));
    expect(screen.getByTestId('btn-ask-send')).toBeEnabled();
  });

  it('rechecks a rejected runner before enabling any model action', async () => {
    const { failures } = setup();
    const user = userEvent.setup();
    render(<App />);
    await user.click(await screen.findByRole('link', { name: '模型偏好' }));
    failures.stale = true;
    await user.click(await screen.findByLabelText('vision'));
    expect(await screen.findByText(/暂无可用运行器/)).toBeVisible();
    await user.click(screen.getByTestId('btn-settings-return-desktop'));
    expect(screen.getByTestId('btn-ask-send')).toBeDisabled();
    expect(screen.getByTestId('btn-ask-sql-validate')).toBeDisabled();
  });

  it('retains unavailable custom choices while editing available ones', async () => {
    const { pool, writes } = setup();
    Object.assign(pool.runners[0], { mode: 'custom', model_ids: ['hidden', 'plain'], selected_model_ids: ['plain'] });
    const user = userEvent.setup();
    render(<App />);
    await user.click(await screen.findByRole('link', { name: '模型偏好' }));
    await user.click(await screen.findByLabelText('plain'));
    expect(writes).toEqual([{ agent_id: 'pi', model_ids: ['hidden'] }]);
  });

  it('fails closed on read error and preserves selections on save and sync errors', async () => {
    const { failures, writes } = setup();
    failures.read = true;
    const user = userEvent.setup();
    const app = render(<App />);
    expect(await screen.findByText(/模型偏好读取失败/)).toBeVisible();
    expect(screen.getByTestId('btn-ask-send')).toBeDisabled();
    failures.read = false;
    await user.click(screen.getByRole('button', { name: '重试' }));
    await user.click(await screen.findByRole('link', { name: '模型偏好' }));
    failures.save = true;
    await user.click(await screen.findByLabelText('vision'));
    expect(await screen.findByText(/保存失败/)).toBeVisible();
    expect(screen.getByLabelText('vision')).toBeChecked();
    expect(writes).toEqual([]);
    failures.sync = true;
    await user.click(screen.getByRole('button', { name: '同步模型' }));
    expect(await screen.findByText(/同步失败/)).toBeVisible();
    expect(screen.getByLabelText('vision')).toBeChecked();
    await user.click(screen.getByTestId('btn-settings-return-desktop'));
    app.unmount();
    render(<App />);
    expect(await screen.findByText(/同步失败/)).toBeVisible();
    expect(screen.getByLabelText('问数模型')).toHaveValue('vision');
    expect(screen.getByTestId('btn-ask-send')).toBeEnabled();
    await user.click(screen.getByRole('link', { name: '模型偏好' }));
    await screen.findByLabelText('vision');
    failures.sync = false;
    await user.click(screen.getByRole('button', { name: '同步模型' }));
    await waitFor(() => expect(screen.queryByText(/同步失败/)).toBeNull());
  });
});
