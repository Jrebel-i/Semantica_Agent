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
        litellm_base_url: 'https://litellm-gateway.internal.corp/v1',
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

  it('separates skills and env_vars into two pages, supports preview/conflict/toggle, blank secret edit, and cancel delete', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/proj_dw/settings');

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
                litellm_base_url: 'https://litellm-gateway.internal.corp/v1',
                approved_litellm_base_urls: ['https://litellm-gateway.internal.corp/v1'],
                dtb_dev_key_bound: false,
                dtb_dev_key_masked: null,
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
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
          const body = JSON.parse(String(init?.body ?? '{}')) as { enabled?: boolean };
          skills[0] = { ...skills[0], enabled: body.enabled ?? skills[0].enabled };
          return Promise.resolve(
            jsonResponse({ code: 'OK', message: 'updated', request_id: 'req_skl_p', data: skills[0] }),
          );
        }
        if (url.includes('/api/v1/me/skills/upload') && method === 'POST') {
          const form = init?.body as FormData;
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
          if (strategy === 'rename') {
            const newSkl = {
              ...skills[0],
              skill_id: 'skl_2',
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
    await user.click(screen.getByRole('button', { name: '取消' }));

    // Delete cancel keeps PARTNER_TOKEN intact
    await user.click(screen.getByTestId('btn-delete-env-PARTNER_TOKEN'));
    expect(screen.getByTestId('env-delete-confirm-modal')).toBeInTheDocument();
    await user.click(screen.getByTestId('btn-cancel-delete-env'));
    expect(screen.getByTestId('env-row-PARTNER_TOKEN')).toBeInTheDocument();
  }, 15000);
});
