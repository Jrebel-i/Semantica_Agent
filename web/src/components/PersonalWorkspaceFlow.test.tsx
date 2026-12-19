import { cleanup, render, screen, waitFor } from '@testing-library/react';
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
      session_id: 'sess_1',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_alice',
        username: 'alice',
        display_name: 'Alice',
        auth_method: 'password',
        status: 'active',
        role_id: 'user',
        role_name: '问数用户',
        permissions: ['ask:chat', 'knowledge:assets', 'personal:workspace'],
      },
      authorized_projects: [
        {
          project_id: 'proj_dw',
          name: '数仓甲',
          effective_permissions: ['ask:chat', 'knowledge:assets', 'personal:workspace'],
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

describe('PersonalWorkspaceFlow integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  function setup(options: {overwrite?: 'lost' | 'offline' | 'invalid' | 'unresolved' | 'timeout' | 'success'; ask?: boolean} = {}) {
    const uploads: FormData[] = [];
    let readFailed = false;
    window.history.pushState({}, '', options.ask ? '/p/proj_dw' : '/p/proj_dw/settings');

    const skills: Array<Record<string, unknown>> = [
      {
        skill_id: 'skl_1',
        name: 'refund-helper',
        description: '退票规则辅助',
        skill_md_content: '# Refund Helper\nv1\n',
        files: [
          {
            path: 'SKILL.md',
            size_bytes: 20,
            sha256: 'sha1',
            is_text: true,
            preview_text: '# Refund Helper\nv1\n',
          },
          {
            path: 'references/guide.md',
            size_bytes: 16,
            sha256: 'sha2',
            is_text: true,
            preview_text: 'Guide detail text',
          },
        ],
        file_count: 2,
        total_size_bytes: 36,
        source_type: 'zip',
        enabled: true,
        version: 1,
        content_sha256: 'rootsha',
        created_at_utc: '2026-12-14T00:00:00Z',
        updated_at_utc: '2026-12-14T00:00:00Z',
      },
    ];

    let envVars: Array<Record<string, unknown>> = [
      { env_var_id:'env_2', key:'REPORT_TAG', secret:false, value:'private-tag-value', has_value:true },
      {
        env_var_id: 'env_1',
        key: 'PARTNER_TOKEN',
        secret: true,
        value: null,
        masked_value: 'sec••••8899',
        has_value: true,
        updated_at_utc: '2026-12-14T00:00:00Z',
      },
    ];

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();

        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(sessionOk());
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_projs',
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
                    last_error: null,
                    git_head: null,
                    b_table_count: 0,
                    members_version: 1,
                    created_at_utc: '2026-12-14T00:00:00Z',
                    updated_at_utc: '2026-12-14T00:00:00Z',
                    archived_at_utc: null,
                  },
                ],
                total: 1,
              },
            }),
          );
        }
        if (url.includes('/api/v1/me/credentials')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_creds',
              data: {
                litellm_sk_bound: true,
                litellm_sk_masked: 'sk-••••1234',
                litellm_base_url: 'https://gateway.example.org/v1',
                approved_litellm_base_urls: ['https://gateway.example.org/v1'],
                dtb_dev_key_bound: false,
                dtb_dev_key_masked: null,
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/me/skills') && method === 'POST') {
          const request = JSON.parse(String(init?.body));
          const item = {...skills[0], skill_id:'created', name:request.name, skill_md_content:request.content,
            description:request.description, enabled:request.enabled, source_type:'inline', version:1};
          skills.push(item);
          return jsonResponse({code:'OK',message:'created',data:item},201);
        }
        if (url.endsWith('/api/v1/me/skills/created') && method === 'DELETE') {
          skills.splice(skills.findIndex(skill => skill.skill_id === 'created'),1);
          return jsonResponse({code:'OK',message:'deleted',data:{skill_id:'created'}});
        }
        if (url.endsWith('/me/agent-model-bindings')) return jsonResponse({code:'OK', data:{bound:true,runners:[{
          agent_id:'pi',display_name:'Pi',mode:'inherit',model_ids:null, selected_model_ids:['qwen-plus'],
          models:[{model_id:'qwen-plus',vision_supported:false,thinking_levels:[]}],
        }]}});
        if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
          if (options.overwrite === 'offline' && uploads.length === 2 && !readFailed) {
            readFailed = true;
            return jsonResponse({code:'UNAVAILABLE'},503);
          }
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_skl_list',
              data: { items: skills, total: skills.length },
            }),
          );
        }
        if (url.includes('/api/v1/me/skills/skl_1') && method === 'PATCH') {
          const body = JSON.parse(String(init?.body ?? '{}'));
          skills[0] = { ...skills[0], enabled: body.enabled ?? skills[0].enabled,
            ...(body.content && { skill_md_content: body.content, version: Number(skills[0].version) + 1 }) };
          return Promise.resolve(
            jsonResponse({ code: 'OK', message: 'updated', request_id: 'req_skl_p', data: skills[0] }),
          );
        }
        if (url.includes('/api/v1/me/skills/upload') && method === 'POST') {
          const form = init?.body as FormData;
          uploads.push(form);
          const previewOnly = form.get('preview_only') === 'true';
          const strategy = form.get('conflict_strategy');
          if (previewOnly) {
            return Promise.resolve(
              jsonResponse({
                code: 'OK',
                message: 'preview',
                request_id: 'req_prev',
                data: {
                  mode: 'preview',
                  preview: {
                    name: 'refund-helper',
                    description: 'Zip v2',
                    skill_md_content: '# Zip v2',
                    files: [
                      { path: 'SKILL.md', size_bytes: 8, sha256: 's', is_text: true, preview_text: '# Zip v2' },
                    ],
                    total_size_bytes: 8,
                    source_type: 'zip',
                    content_sha256: 'shazip',
                    conflict: true,
                    existing_skill_id: 'skl_1',
                    existing_version: 1,
                    suggested_rename: 'refund-helper-v2',
                  },
                  skill: null,
                },
              }),
            );
          }
          if (strategy === 'overwrite') {
            if (!options.overwrite) return jsonResponse({code:'SKILL_INVALID', message:'invalid', data:null}, 422);
            skills[0] = {...skills[0],version:2,content_sha256:options.overwrite === 'unresolved' ? 'other' : 'shazip',skill_md_content:'# Zip v2'};
            if (options.overwrite === 'success') return jsonResponse({code:'OK',data:{mode:'saved', skill:skills[0]}});
            if (options.overwrite === 'offline') return Promise.reject(new Error('offline'));
            if (options.overwrite === 'invalid') return jsonResponse({code:'OK', data:{mode:'saved',skill:{}}});
            return jsonResponse({code:'TIMEOUT'}, options.overwrite === 'timeout' ? 408 : 504);
          }
          if (strategy === 'rename') {
            const newSkl = {
              ...skills[0],
              skill_id: 'skl_2', content_sha256:'shazip',
              name: String(form.get('custom_name') || 'refund-helper-v2'),
              version: 1,
            };
            skills.push(newSkl);
            return Promise.resolve(
              jsonResponse({
                code: 'OK',
                message: 'uploaded',
                request_id: 'req_ren',
                data: {
                  mode: 'saved',
                  preview: {
                    name: 'refund-helper',
                    description: 'Zip v2',
                    skill_md_content: '# Zip v2',
                    files: [],
                    total_size_bytes: 8,
                    source_type: 'zip',
                    content_sha256: 'shazip',
                    conflict: false,
                    suggested_rename: 'refund-helper-v2',
                  },
                  skill: newSkl,
                },
              }),
            );
          }
        }
        if (url.endsWith('/api/v1/me/env-vars') && method === 'GET') {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_env',
              data: {
                items: envVars,
                total: envVars.length,
                reserved_names: ['PATH', 'AUTH_SECRET_KEY'],
                reserved_prefixes: ['SEMANTICA_', 'AUTH_'],
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/me/env-vars') && method === 'PUT') {
          const body = JSON.parse(String(init?.body ?? '{}')) as {
            env_vars: Array<{ key: string; value?: string | null; secret: boolean }>;
          };
          const badReserved = body.env_vars.find((v) => v.key.toUpperCase().startsWith('SEMANTICA_'));
          if (badReserved) {
            return Promise.resolve(
              jsonResponse(
                {
                  code: 'ENV_VAR_RESERVED_NAME',
                  message: `Environment variable '${badReserved.key}' is reserved`,
                  request_id: 'req_res',
                  data: null,
                },
                422,
              ),
            );
          }
          envVars = body.env_vars.map((v, i) => ({
            env_var_id: `env_${i + 1}`,
            key: v.key,
            secret: v.secret,
            value: v.secret ? null : (v.value ?? ''),
            masked_value: v.secret ? 'new••••9999' : null,
            has_value: true,
            updated_at_utc: '2026-12-14T00:05:00Z',
          }));
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'updated',
              request_id: 'req_env_put',
              data: {
                items: envVars,
                total: envVars.length,
                reserved_names: ['PATH', 'AUTH_SECRET_KEY'],
                reserved_prefixes: ['SEMANTICA_', 'AUTH_'],
              },
            }),
          );
        }
        return Promise.resolve(
          jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_other',
            data: { items: [], total: 0, status: 'ready', app_version: '0.1.0', git_sha: 'abc', build_id: '0.1.0+abc', migration_head: '0011_personal_skills_and_env_vars' },
          }),
        );
      }),
    );

    render(<App />);
    return uploads;
  }

  async function overwrite(user: ReturnType<typeof userEvent.setup>) {
    await user.click(await screen.findByTestId('btn-open-upload-skill'));
    await user.upload(screen.getByLabelText('单个 SKILL.md'), new File(['# Zip v2'], 'SKILL.md'));
    await user.click(await screen.findByTestId('btn-conflict-overwrite'));
    await user.click(screen.getByRole('button',{name:'确认覆盖'}));
  }

  it.each(['lost','invalid','offline','unresolved','timeout'] as const)('reconciles an uncertain overwrite without resubmitting (%s)', async outcome => {
    const uploads = setup({overwrite:outcome});
    const user = userEvent.setup();
    await user.click(await screen.findByTestId('settings-tab-skills'));
    await overwrite(user);
    expect(screen.queryByText(/旧版未变/)).toBeNull();
    if (outcome === 'offline' || outcome === 'unresolved') {
      const retry = await screen.findByRole('button',{name:'重新核对技能列表'});
      expect(screen.getByTestId('skill-upload-modal')).toHaveTextContent('未确认');
      expect(screen.getByTestId('btn-conflict-overwrite')).toBeDisabled();
      await user.click(retry);
    }
    if (outcome === 'unresolved') {
      expect(screen.getByTestId('skill-upload-preview')).toBeVisible();
      expect(screen.queryByTestId('skills-action-banner')).toBeNull();
    } else {
      expect(await screen.findByTestId('skills-action-banner')).toHaveTextContent('v2');
      expect(screen.getByTestId('skill-card-refund-helper')).toHaveTextContent('v2');
      expect(screen.queryByTestId('skill-upload-modal')).toBeNull();
    }
    expect(uploads).toHaveLength(2);
  });

  it('returns to the open turn selector after import without replacing the draft pin', async () => {
    setup({ask:true,overwrite:'success'});
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText('问数草稿'),'待发的问题');
    await user.click(screen.getByRole('button', { name: '问数设置' }));
    await user.click(screen.getByText(/本轮个人技能/));
    await user.click(await screen.findByLabelText('refund-helper v1'));
    await user.click(screen.getByText('导入个人技能'));
    await overwrite(user);
    const skill = await screen.findByRole('checkbox',{name:/refund-helper v2/});
    expect(location.pathname).toBe('/p/proj_dw');
    expect(screen.getByLabelText('问数草稿')).toHaveValue('待发的问题');
    expect(skill.closest('details')).toHaveAttribute('open');
    expect(skill).toHaveFocus();
    expect(skill).not.toBeChecked();
    expect(screen.getByText(/当前固定 v1/)).toBeVisible();
    expect(screen.getByText('发送问题')).toBeDisabled();
    await user.click(skill);
    expect(skill).toBeChecked();
    expect(screen.getByText('发送问题')).toBeEnabled();
  });

  it('previews SKILL.md, offers ZIP without directory support and preserves v1 after a confirmed overwrite fails', async () => {
    const user = userEvent.setup();
    const uploads = setup();
    await user.click(await screen.findByTestId('settings-tab-skills'));
    await user.click(await screen.findByTestId('btn-open-upload-skill'));
    expect(screen.getByText(/不支持目录.*ZIP/)).toBeVisible();
    await user.upload(screen.getByLabelText('单个 SKILL.md'), new File(['# skill'], 'SKILL.md'));
    expect(await screen.findByTestId('skill-upload-preview')).toHaveTextContent('# Zip v2');
    expect(uploads[0].getAll('relative_paths')).toEqual(['SKILL.md']);
    await user.click(screen.getByTestId('btn-conflict-overwrite'));
    expect(uploads).toHaveLength(1);
    await user.click(screen.getByRole('button', {name:'确认覆盖'}));
    expect(await screen.findByTestId('skill-upload-error')).toHaveTextContent('导入失败，旧版未变。');
    expect(uploads[1].get('conflict_strategy')).toBe('overwrite');
    vi.stubGlobal('confirm', vi.fn().mockReturnValueOnce(false).mockReturnValue(true));
    await user.click(screen.getByTestId('btn-cancel-upload-skill'));
    expect(screen.getByTestId('skill-upload-preview')).toHaveTextContent('# Zip v2');
    await user.click(screen.getByTestId('btn-cancel-upload-skill'));
    expect(screen.getByTestId('skill-card-refund-helper')).toHaveTextContent('v1');
    await user.click(screen.getByTestId('btn-preview-skill-refund-helper'));
    expect(screen.getByTestId('skill-preview-content')).toHaveTextContent('Refund Helper');
  });

  it('submits the directory hierarchy for both preview and renamed import', async () => {
    const user = userEvent.setup();
    const uploads = setup();
    const prototype = HTMLInputElement.prototype;
    const previous = Object.getOwnPropertyDescriptor(prototype, 'webkitdirectory');
    Object.defineProperty(prototype, 'webkitdirectory', { configurable:true, writable:true, value:false });
    try {
      await user.click(await screen.findByTestId('settings-tab-skills'));
      await user.click(await screen.findByTestId('btn-open-upload-skill'));
      const paths = ['refund/SKILL.md', 'refund/references/guide.md'];
      const files = paths.map(path => Object.defineProperty(new File(['text'], path.split('/').pop()!), 'webkitRelativePath', {value:path}));
      const directory = screen.getByLabelText('技能目录');
      expect(directory).toHaveAttribute('webkitdirectory');
      await user.upload(directory, files);
      await user.click(await screen.findByTestId('btn-conflict-rename'));
      await screen.findByTestId('skill-card-refund-helper-v2');
      expect(uploads.map(form => form.getAll('relative_paths'))).toEqual([paths, paths]);
      expect(uploads[1].get('custom_name')).toBe('refund-helper-v2');
    } finally {
      if (previous) Object.defineProperty(prototype, 'webkitdirectory', previous);
      else Reflect.deleteProperty(prototype, 'webkitdirectory');
    }
  });

  it('creates online and deletes only after confirmation', async () => {
    setup();
    const user = userEvent.setup();
    await user.click(await screen.findByTestId('settings-tab-skills'));
    await user.click(screen.getByTestId('btn-open-create-skill'));
    await user.type(screen.getByLabelText('技能名称'), 'sales-format');
    await user.clear(screen.getByLabelText('SKILL.md 正文'));
    await user.type(screen.getByLabelText('SKILL.md 正文'), '# 周报格式');
    vi.stubGlobal('confirm', vi.fn(() => false));
    await user.click(screen.getByRole('button',{name:'取消'}));
    expect(screen.getByLabelText('SKILL.md 正文')).toHaveValue('# 周报格式');
    await user.click(screen.getByTestId('btn-submit-create-skill'));
    expect(await screen.findByTestId('skill-card-sales-format')).toHaveTextContent('v1');
    await user.click(screen.getByTestId('btn-delete-skill-sales-format'));
    expect(screen.getByTestId('skill-card-sales-format')).toBeInTheDocument();
    await user.click(screen.getByTestId('btn-confirm-delete-skill'));
    await screen.findByTestId('skill-card-refund-helper');
    expect(screen.queryByTestId('skill-card-sales-format')).toBeNull();
  });

  it('switches the draft to the edited version only after explicit selection', async () => {
    setup();
    const user = userEvent.setup();
    await user.click(await screen.findByTestId('settings-tab-skills'));
    await user.click(await screen.findByRole('button', {name:'本轮选用 v1'}));
    await user.click(screen.getByTestId('btn-edit-skill-refund-helper'));
    await user.type(screen.getByTestId('textarea-skill-edit-content'), '修订');
    vi.stubGlobal('confirm', vi.fn(() => false));
    await user.click(screen.getByRole('button',{name:'取消'}));
    expect(screen.getByTestId('textarea-skill-edit-content')).toHaveValue('# Refund Helper\nv1\n修订');
    await user.click(screen.getByTestId('btn-submit-edit-skill'));
    await user.click(await screen.findByRole('button', {name:'从 v1 切换至 v2'}));
    expect(screen.getByRole('button', {name:'本轮已选 v2'})).toHaveAttribute('aria-pressed','true');
  });

  it('separates skills and env_vars, previews ZIP, renames conflicts, toggles and cancels deletion', async () => {
    const user = userEvent.setup();
    const uploads = setup();
    // Page 1: Personal Skills (`个人技能`)
    await waitFor(() => {
      expect(screen.getByTestId('settings-tab-skills')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('settings-tab-skills'));
    await waitFor(() => {
      expect(screen.getByTestId('skill-card-refund-helper')).toBeInTheDocument();
    });

    // Inline toggle
    await user.click(screen.getByTestId('toggle-skill-refund-helper'));
    await waitFor(() => {
      expect(screen.getByTestId('skills-action-banner')).toHaveTextContent('已停用');
    });

    // Preview existing multi-file tree
    await user.click(screen.getByTestId('btn-preview-skill-refund-helper'));
    await waitFor(() => {
      expect(screen.getByTestId('preview-file-references/guide.md')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('preview-file-references/guide.md'));
    expect(screen.getByTestId('skill-preview-content')).toHaveTextContent('Guide detail text');
    await user.click(screen.getByRole('button', { name: '关闭' }));

    // Upload ZIP triggers conflict preview -> rename preserves original
    await user.click(screen.getByTestId('btn-open-upload-skill'));
    const zipFile = new File([new Uint8Array([80, 75, 5, 6])], 'refund-helper.zip', {
      type: 'application/zip',
    });
    await user.upload(screen.getByTestId('input-skill-upload-files'), zipFile);
    await waitFor(() => {
      expect(screen.getByTestId('skill-conflict-box')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('btn-conflict-rename'));
    await waitFor(() => {
      expect(screen.getByTestId('skill-card-refund-helper-v2')).toBeInTheDocument();
    });

    expect(uploads[1].getAll('relative_paths')).toEqual(['refund-helper.zip']);
    expect(uploads[1].get('conflict_strategy')).toBe('rename');
    // Delete confirmation modal cancel preserves skill
    await user.click(screen.getByTestId('btn-delete-skill-refund-helper'));
    expect(screen.getByTestId('skill-delete-confirm-modal')).toBeInTheDocument();
    await user.click(screen.getByTestId('btn-cancel-delete-skill'));
    expect(screen.getByTestId('skill-card-refund-helper')).toBeInTheDocument();

    // Page 2: Personal Env Vars (`环境变量`)
    await user.click(screen.getByTestId('settings-tab-env_vars'));
    await waitFor(() => {
      expect(screen.getByTestId('env-row-PARTNER_TOKEN')).toBeInTheDocument();
    });

    expect(document.body.innerHTML).not.toMatch(/private-tag-value|8899/);
    await user.click(screen.getByTestId('btn-edit-env-REPORT_TAG'));
    expect(screen.getByTestId('input-env-value')).toHaveValue('');
    await user.click(screen.getByRole('button', {name:'取消'}));
    // Editing secret env var ALWAYS opens blank value box & prompts replace-only
    await user.click(screen.getByTestId('btn-edit-env-PARTNER_TOKEN'));
    expect((screen.getByTestId('input-env-value') as HTMLInputElement).value).toBe('');
    await user.click(screen.getByRole('button', { name: '取消' }));

    // Duplicate & reserved key show inline errors at key field
    await user.click(screen.getByTestId('btn-open-add-env'));
    await user.type(screen.getByTestId('input-env-key'), 'PARTNER_TOKEN');
    await user.type(screen.getByTestId('input-env-value'), 'val');
    await user.click(screen.getByTestId('btn-submit-env-var'));
    expect(screen.getByTestId('env-key-error')).toHaveTextContent('ENV_VAR_DUPLICATE_KEY');

    await user.clear(screen.getByTestId('input-env-key'));
    await user.type(screen.getByTestId('input-env-key'), 'SEMANTICA_BAD');
    await user.click(screen.getByTestId('btn-submit-env-var'));
    await waitFor(() => {
      expect(screen.getByTestId('env-key-error')).toHaveTextContent('ENV_VAR_RESERVED_NAME');
    });
    vi.stubGlobal('confirm', vi.fn().mockReturnValueOnce(false).mockReturnValue(true));
    await user.click(screen.getByRole('button', { name: '取消' }));
    expect(screen.getByTestId('input-env-value')).toHaveValue('val');
    await user.click(screen.getByRole('button', { name: '取消' }));

    // Delete cancel keeps PARTNER_TOKEN intact
    await user.click(screen.getByTestId('btn-delete-env-PARTNER_TOKEN'));
    expect(screen.getByTestId('env-delete-confirm-modal')).toBeInTheDocument();
    await user.click(screen.getByTestId('btn-cancel-delete-env'));
    expect(screen.getByTestId('env-row-PARTNER_TOKEN')).toBeInTheDocument();
  }, 15000);
});
