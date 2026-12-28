import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { SessionData } from '../lib/authApi';
import { PersonalEnvVarsPanel } from './PersonalEnvVarsPanel';
import { PersonalMcpSaPanel } from './PersonalMcpSaPanel';
import { PersonalSkillsPanel } from './PersonalSkillsPanel';

vi.mock('./ChatSessions', () => ({
  useChatSessions: () => ({ draft: {}, setDraft: vi.fn(), current: null, writable: false }),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function reply(data: unknown, status = 200, code = 'OK') {
  return Response.json({ code, message: code, request_id: 'req_bc6', data }, { status });
}

const session: SessionData = {
  session_id: 'sess_bc6',
  expires_at_utc: '2026-12-31T00:00:00Z',
  user: {
    user_id: 'usr_alice',
    username: 'alice',
    display_name: 'Alice',
    role_id: 'user',
    role_name: '问数用户',
    auth_method: 'password',
    status: 'active',
    permissions: ['ask:chat', 'personal:workspace'],
  },
  authorized_projects: [
    {
      project_id: 'proj_dw',
      name: '数仓甲',
      type: 'warehouse',
      status: 'active',
      default_dialect: 'Doris',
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
};

function makeSa(index: number) {
  return {
    sa_id: `sa_${index}`,
    owner_user_id: 'usr_alice',
    owner_username: 'alice',
    project_id: 'proj_dw',
    project_name: '数仓甲',
    project_type: 'warehouse',
    client_id: `sa_proj_dw_alice_cli_${index}`,
    name_suffix: `cli_${index}`,
    scope: 'knowledge_read',
    scope_label: '仅知识检索',
    allow_knowledge_contributions: false,
    required_permissions: ['ask:chat'],
    secret_prefix: 'sda_sa_••••1234',
    status: 'active' as const,
    expires_at_utc: '2099-12-31T00:00:00Z',
    revoked_at_utc: null,
    last_used_at_utc: null,
    created_at_utc: '2026-12-14T00:00:00Z',
    mcp_endpoint_path: '/mcp/proj_dw',
  };
}

const issuableProjects = [
  {
    project_id: 'proj_dw',
    name: '数仓甲',
    project_type: 'warehouse',
    mcp_endpoint_path: '/mcp/proj_dw',
    cli_command_template: 'claude mcp add ...',
    scopes: [
      {
        code: 'knowledge_read',
        label: '仅知识检索',
        description: '仅限检索',
        required_permissions: ['ask:chat'],
        disabled_reason: null,
      },
    ],
  },
];

describe('Wave BC6 workspace polish', () => {
  it('FE-P2-14: steps back to previous page when revoking the only item on the last page', async () => {
    const user = userEvent.setup();
    let activeAccounts = [1, 2, 3, 4, 5, 6].map(makeSa);

    const request = vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.startsWith('/api/v1/me/service-accounts') && method === 'GET') {
        const parsed = new URL(url, 'http://localhost');
        const page = Number(parsed.searchParams.get('page') ?? '1');
        const pageSize = Number(parsed.searchParams.get('page_size') ?? '5');
        const status = parsed.searchParams.get('status') ?? 'all';
        const filtered = status === 'active' ? activeAccounts.filter((a) => a.status === 'active') : activeAccounts;
        const start = (page - 1) * pageSize;
        return Promise.resolve(
          reply({
            items: filtered.slice(start, start + pageSize),
            total: filtered.length,
            page,
            page_size: pageSize,
            total_pages: Math.ceil(filtered.length / pageSize),
            issuable_projects: issuableProjects,
          }),
        );
      }
      if (url.startsWith('/api/v1/me/service-accounts/sa_6') && method === 'DELETE') {
        activeAccounts = activeAccounts.filter((a) => a.sa_id !== 'sa_6');
        return Promise.resolve(
          reply({
            sa_id: 'sa_6',
            client_id: 'sa_proj_dw_alice_cli_6',
            project_id: 'proj_dw',
            status: 'revoked',
            revoked_at_utc: '2026-12-28T00:00:00Z',
            already_revoked: false,
          }),
        );
      }
      if (url.includes('/api/v1/projects')) {
        return Promise.resolve(
          reply({
            items: [
              {
                project_id: 'proj_dw',
                name: '数仓甲',
                type: 'warehouse',
                status: 'active',
                default_dialect: 'Doris',
              },
            ],
            total: 1,
          }),
        );
      }
      if (url.includes('/api/v1/me/mcp-contributions')) {
        return Promise.resolve(reply({ items: [], total: 0, page: 1, page_size: 10, total_pages: 0 }));
      }
      return Promise.resolve(reply({}));
    });
    vi.stubGlobal('fetch', request);

    render(<PersonalMcpSaPanel session={session} projectId="proj_dw" />);
    await screen.findByTestId('sa-row-sa_1');

    await user.selectOptions(screen.getByTestId('select-sa-status'), 'active');
    await screen.findByTestId('btn-sa-next-page');
    await user.click(screen.getByTestId('btn-sa-next-page'));
    await screen.findByTestId('sa-row-sa_6');
    expect(screen.queryByTestId('sa-row-sa_1')).toBeNull();

    // Revoke the ONLY item on page 2 -> total drops from 6 to 5 -> should step back to page 1.
    await user.click(screen.getByTestId('btn-revoke-sa-sa_6'));
    await user.click(await screen.findByTestId('btn-confirm-revoke-sa'));

    await waitFor(() => expect(screen.getByTestId('sa-row-sa_1')).toBeInTheDocument());
    expect(screen.queryByTestId('sa-empty-state')).toBeNull();
    expect(screen.getByTestId('sa-row-sa_5')).toBeInTheDocument();
  });

  it('FE-P2-09: locks PersonalEnvVarsPanel form inputs while save is in flight', async () => {
    const user = userEvent.setup();
    let resolveSave!: (res: Response) => void;
    const savePending = new Promise<Response>((resolve) => {
      resolveSave = resolve;
    });
    const request = vi.fn<typeof fetch>((input, init) => {
      const method = (init?.method ?? 'GET').toUpperCase();
      if (String(input).endsWith('/api/v1/me/env-vars') && method === 'GET') {
        return Promise.resolve(
          reply({
            version: 'v1',
            items: [],
            total: 0,
            reserved_names: ['PATH'],
            reserved_prefixes: ['SEMANTICA_'],
          }),
        );
      }
      if (String(input).endsWith('/api/v1/me/env-vars') && method === 'PUT') {
        return savePending;
      }
      return Promise.resolve(reply({}));
    });
    vi.stubGlobal('fetch', request);

    render(<PersonalEnvVarsPanel />);
    const addBtn = screen.getByTestId('btn-open-add-env');
    await waitFor(() => expect(addBtn).toBeEnabled());
    await user.click(addBtn);

    await user.type(screen.getByTestId('input-env-key'), 'MY_TAG');
    await user.type(screen.getByTestId('input-env-value'), 'secret-val');
    await user.click(screen.getByTestId('btn-submit-env-var'));

    expect(screen.getByTestId('input-env-key')).toBeDisabled();
    expect(screen.getByTestId('checkbox-env-secret')).toBeDisabled();
    expect(screen.getByTestId('input-env-value')).toBeDisabled();
    expect(screen.getByTestId('btn-submit-env-var')).toBeDisabled();
    expect(screen.getByRole('button', { name: '取消' })).toBeDisabled();

    resolveSave(
      reply({
        version: 'v2',
        items: [
          {
            env_var_id: 'env_1',
            key: 'MY_TAG',
            secret: true,
            value: null,
            masked_value: 'sec••••val',
            has_value: true,
            updated_at_utc: '2026-12-28T00:00:00Z',
          },
        ],
        total: 1,
        reserved_names: ['PATH'],
        reserved_prefixes: ['SEMANTICA_'],
      }),
    );

    await waitFor(() => expect(screen.queryByTestId('env-var-form-modal')).toBeNull());
    expect(screen.getByTestId('env-row-MY_TAG')).toBeInTheDocument();
  });

  it('FE-P2-09: locks PersonalSkillsPanel create and edit modal inputs while submitting', async () => {
    const user = userEvent.setup();
    const skill = {
      skill_id: 'skl_1',
      name: 'helper',
      description: 'desc',
      skill_md_content: '# helper',
      files: [{ path: 'SKILL.md', size_bytes: 8, is_text: true, preview_text: '# helper' }],
      file_count: 1,
      total_size_bytes: 8,
      source_type: 'inline',
      enabled: true,
      version: 1,
      content_sha256: 'sha1',
      created_at_utc: '2026-12-28T00:00:00Z',
      updated_at_utc: '2026-12-28T00:00:00Z',
    };

    let resolveCreate!: (res: Response) => void;
    let resolveEdit!: (res: Response) => void;
    const createPending = new Promise<Response>((resolve) => {
      resolveCreate = resolve;
    });
    const editPending = new Promise<Response>((resolve) => {
      resolveEdit = resolve;
    });

    const skillsList = [skill];
    const request = vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/v1/me/skills') && method === 'GET') {
        return Promise.resolve(reply({ items: skillsList, total: skillsList.length }));
      }
      if (url.endsWith('/api/v1/me/skills') && method === 'POST') {
        return createPending;
      }
      if (url.endsWith('/api/v1/me/skills/skl_1') && method === 'PATCH') {
        return editPending;
      }
      return Promise.resolve(reply({}));
    });
    vi.stubGlobal('fetch', request);

    render(<PersonalSkillsPanel />);
    await screen.findByTestId('skill-card-helper');

    // Create modal
    await user.click(screen.getByTestId('btn-open-create-skill'));
    await user.type(screen.getByTestId('input-skill-create-name'), 'new-skill');
    await user.click(screen.getByTestId('btn-submit-create-skill'));

    expect(screen.getByTestId('input-skill-create-name')).toBeDisabled();
    expect(screen.getByTestId('input-skill-create-desc')).toBeDisabled();
    expect(screen.getByTestId('textarea-skill-create-content')).toBeDisabled();
    expect(screen.getByTestId('btn-submit-create-skill')).toBeDisabled();
    expect(screen.getByRole('button', { name: '取消' })).toBeDisabled();

    const created = { ...skill, skill_id: 'skl_2', name: 'new-skill' };
    skillsList.push(created);
    resolveCreate(reply(created, 201));
    await waitFor(() => expect(screen.queryByTestId('skill-create-modal')).toBeNull());

    // Edit modal
    await user.click(screen.getByTestId('btn-edit-skill-helper'));
    await user.type(screen.getByTestId('input-skill-edit-desc'), ' updated');
    await user.click(screen.getByTestId('btn-submit-edit-skill'));

    expect(screen.getByTestId('input-skill-edit-desc')).toBeDisabled();
    expect(screen.getByTestId('textarea-skill-edit-content')).toBeDisabled();
    expect(screen.getByTestId('btn-submit-edit-skill')).toBeDisabled();
    expect(screen.getByRole('button', { name: '取消' })).toBeDisabled();

    const edited = { ...skill, description: 'desc updated', version: 2 };
    skillsList[0] = edited;
    resolveEdit(reply(edited));
    await waitFor(() => expect(screen.queryByTestId('skill-edit-modal')).toBeNull());
    expect(screen.getByTestId('skill-card-helper')).toHaveTextContent('v2');
  });
});
