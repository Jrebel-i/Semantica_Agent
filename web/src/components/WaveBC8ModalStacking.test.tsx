import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
import type { SessionData } from '../lib/authApi';
import type { AgentRunnerItem } from '../lib/operationsApi';
import { deferredResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { AccessibleModal } from './AccessibleModal';
import { AgentRunnersModelsSection } from './AgentRunnersModelsSection';
import { PlatformAdminPanel } from './PlatformAdminPanel';

function overlayOf(dialog: HTMLElement): HTMLElement {
  const parent = dialog.parentElement;
  if (!parent) throw new Error('Expected dialog to have overlay parent');
  return parent;
}

function adminSession(): SessionData {
  return {
    session_id: 'sess_bc8',
    expires_at_utc: '2026-12-29T00:00:00Z',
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
      litellm_sk_bound: false,
      litellm_sk_masked: null,
      litellm_base_url: null,
      dtb_dev_key_bound: false,
      dtb_dev_key_masked: null,
    },
  };
}

function makeRunner(): AgentRunnerItem {
  return {
    agent_id: 'pi',
    display_name: 'pi Coding Agent',
    npm_package: '@mariozechner/pi-coding-agent',
    protocol_family: 'pi_rpc',
    builtin: true,
    enabled: true,
    default_models: ['qwen-plus'],
    pinned_version: '0.52.3',
    active_version: '0.52.3',
    active_image_digest: null,
    handshake_verified: true,
    protocol_capabilities: { streaming: true },
    candidate_version: '0.52.3',
    candidate_image_digest: null,
    candidate_status: 'ready',
    rollback_version: null,
    rollback_image_digest: null,
    readiness_status: 'ready',
    selectable: true,
    last_verified_at_utc: '2026-12-28T00:00:00Z',
    last_latency_ms: 20,
    last_diagnostic: null,
    version: 1,
    updated_at_utc: '2026-12-28T00:00:00Z',
  };
}

describe('Wave BC8 Modal Stacking & Platform Confirmations', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('dynamically computes z-index layers across default 3-level stack, elevated stack, and non-top unmount', async () => {
    function DynamicStackHarness() {
      const [openA, setOpenA] = useState(true);
      const [openB, setOpenB] = useState(false);
      const [openC, setOpenC] = useState(false);
      const [openCustom, setOpenCustom] = useState(false);
      const [elevateA, setElevateA] = useState(false);
      return (
        <div>
          <AccessibleModal
            open={openA}
            elevated={elevateA}
            title="弹窗 A"
            testId="modal-a"
            onClose={() => setOpenA(false)}
          >
            <button type="button" onClick={() => setOpenB(true)}>打开 B</button>
            <button type="button" onClick={() => setElevateA(true)}>提升 A</button>
          </AccessibleModal>
          <AccessibleModal open={openB} title="弹窗 B" testId="modal-b" onClose={() => setOpenB(false)}>
            <button type="button" onClick={() => setOpenC(true)}>打开 C</button>
            <button type="button" onClick={() => setOpenA(false)}>关闭 A</button>
            <button type="button" onClick={() => setOpenCustom(true)}>打开自定义</button>
          </AccessibleModal>
          <AccessibleModal open={openC} title="弹窗 C" testId="modal-c" onClose={() => setOpenC(false)}>
            <span>C 内容</span>
          </AccessibleModal>
          <AccessibleModal
            open={openCustom}
            title="自定义层级"
            testId="modal-custom"
            zIndexClass="z-[95]"
            onClose={() => setOpenCustom(false)}
          >
            <span>自定义内容</span>
          </AccessibleModal>
        </div>
      );
    }

    const user = userEvent.setup();
    render(<DynamicStackHarness />);

    const modalA = screen.getByTestId('modal-a');
    expect(overlayOf(modalA)).toHaveClass('z-50');

    // 1. Default 3-level stacking without zIndexClass => z-50 / z-[60] / z-[70]
    await user.click(screen.getByRole('button', { name: '打开 B' }));
    const modalB = screen.getByTestId('modal-b');
    expect(overlayOf(modalB)).toHaveClass('z-[60]');
    expect(overlayOf(modalA).compareDocumentPosition(overlayOf(modalB))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );

    await user.click(screen.getByRole('button', { name: '打开 C' }));
    const modalC = screen.getByTestId('modal-c');
    expect(overlayOf(modalC)).toHaveClass('z-[70]');

    // Close C via Escape (only top modal closes), then close B
    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('modal-c')).not.toBeInTheDocument();
    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('modal-b')).not.toBeInTheDocument();

    // 2. Standalone elevated A => z-[60], ordinary B stacked on top => z-[70]
    await user.click(screen.getByRole('button', { name: '提升 A' }));
    expect(overlayOf(screen.getByTestId('modal-a'))).toHaveClass('z-[60]');
    await user.click(screen.getByRole('button', { name: '打开 B' }));
    expect(overlayOf(screen.getByTestId('modal-b'))).toHaveClass('z-[70]');

    // Explicit zIndexClass overrides auto stack layer
    await user.click(screen.getByRole('button', { name: '打开自定义' }));
    expect(overlayOf(screen.getByTestId('modal-custom'))).toHaveClass('z-[95]');
    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('modal-custom')).not.toBeInTheDocument();

    // 3. Unmount non-top modal A while B is open => B recalculates to z-50, then opening C => z-[60]
    await user.click(screen.getByRole('button', { name: '关闭 A' }));
    expect(screen.queryByTestId('modal-a')).not.toBeInTheDocument();
    expect(overlayOf(screen.getByTestId('modal-b'))).toHaveClass('z-50');
    await user.click(screen.getByRole('button', { name: '打开 C' }));
    expect(overlayOf(screen.getByTestId('modal-b'))).toHaveClass('z-50');
    expect(overlayOf(screen.getByTestId('modal-c'))).toHaveClass('z-[60]');
  });

  it('renders AgentRunnersModelsSection discard confirmation after edit modal with elevated z-index and Escape isolation (FE-P2-19)', async () => {
    const user = userEvent.setup();
    render(
      <AgentRunnersModelsSection
        runners={[makeRunner()]}
        capabilities={[]}
        platformConfigVersion={1}
        gateway="https://gateway.internal"
        configGeneration={{ current: 1 }}
        savingConfig={false}
        onRunnerSaved={() => {}}
        onCapabilityUpdated={() => {}}
        deny={() => false}
      />,
    );

    await user.click(screen.getByTestId('btn-edit-runner-pi'));
    const editDialog = screen.getByTestId('edit-runner-modal');
    expect(overlayOf(editDialog)).toHaveClass('z-50');

    const nameInput = screen.getByTestId('input-edit-runner-name');
    await user.type(nameInput, ' Modified');

    // Escape triggers discard confirmation while keeping edit modal open
    await user.keyboard('{Escape}');
    const confirmDialog = screen.getByRole('dialog', { name: '放弃未保存的更改？' });
    expect(editDialog).toBeInTheDocument();
    expect(overlayOf(confirmDialog)).toHaveClass('z-[60]');
    expect(overlayOf(editDialog).compareDocumentPosition(overlayOf(confirmDialog))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    expect(screen.getByRole('button', { name: '继续编辑' })).toHaveFocus();

    // Pressing Escape dismisses ONLY the confirmation modal, leaving edit modal and draft intact
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog', { name: '放弃未保存的更改？' })).not.toBeInTheDocument();
    expect(screen.getByTestId('edit-runner-modal')).toBeInTheDocument();
    expect(screen.getByTestId('input-edit-runner-name')).toHaveValue('pi Coding Agent Modified');

    // Opening confirmation again and choosing discard closes both
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: '放弃更改' }));
    expect(screen.queryByTestId('edit-runner-modal')).not.toBeInTheDocument();
  });

  it('renders PlatformAdminPanel discard confirmation after infra-edit-modal with elevated z-index and Escape isolation (FE-P2-19)', async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost');
        if (url.pathname === '/api/v1/admin/platform-sk') {
          return okResponse('r', {
            bound: false,
            masked_key: null,
            key_version: null,
            base_url: 'https://litellm-gateway.internal.corp/v1',
            approved_base_urls: ['https://litellm-gateway.internal.corp/v1'],
            default_distill_model: '',
            default_verify_model: '',
            version: 1,
            updated_at_utc: '2026-12-28T00:00:00Z',
          });
        }
        if (url.pathname === '/api/v1/admin/infra/services') {
          return okResponse('r', {
            items: [
              {
                service_id: 'embedding',
                display_name: 'Embedding 向量化服务',
                component: 'TEI',
                endpoint: 'http://tei.internal:8080/embed',
                params: { model: 'BAAI/bge-m3', model_version: 'v1', dim: 1024 },
                secret_bound: true,
                secret_masked: 'tei••••1234',
                key_version: 'v1',
                version: 1,
                requires_rebuild: false,
                health_status: 'healthy',
                snapshot_stale: false,
                last_latency_ms: 12,
                last_checked_at_utc: '2026-12-28T00:00:00Z',
                last_error: null,
                last_probe_resource: null,
                last_probe_cleaned: true,
                updated_at_utc: '2026-12-28T00:00:00Z',
              },
            ],
            stale_threshold_seconds: 600,
            search_backends: [],
          });
        }
        if (url.pathname === '/api/v1/admin/agent-runners') {
          return okResponse('r', { items: [], selectable_count: 0, platform_config_version: 1 });
        }
        if (url.pathname === '/api/v1/admin/litellm/models/capabilities') {
          return okResponse('r', {
            items: [],
            platform_config_version: 1,
            platform_gateway_base_url: 'https://litellm-gateway.internal.corp/v1',
            stale_threshold_seconds: 3600,
          });
        }
        throw new Error(`Unexpected fetch: ${url.pathname}`);
      }),
    );

    render(<PlatformAdminPanel session={adminSession()} />);

    await user.click(await screen.findByTestId('btn-edit-infra-embedding'));
    const editDialog = screen.getByTestId('infra-edit-modal');
    expect(overlayOf(editDialog)).toHaveClass('z-50');

    await user.type(screen.getByTestId('input-infra-endpoint'), 'http://new-tei.internal:8080/embed');
    await user.keyboard('{Escape}');

    const confirmDialog = screen.getByRole('dialog', { name: '放弃未保存的更改？' });
    expect(editDialog).toBeInTheDocument();
    expect(overlayOf(confirmDialog)).toHaveClass('z-[60]');
    expect(overlayOf(editDialog).compareDocumentPosition(overlayOf(confirmDialog))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );

    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog', { name: '放弃未保存的更改？' })).not.toBeInTheDocument();
    expect(screen.getByTestId('infra-edit-modal')).toBeInTheDocument();
    expect(screen.getByTestId('input-infra-endpoint')).toHaveValue('http://new-tei.internal:8080/embed');
  });

  it('requires explicit confirmation before clearing/rotating Platform SK or infra service secret (FE-P2-20)', async () => {
    const user = userEvent.setup();
    const putCalls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const platformState = {
      bound: true,
      masked_key: 'sk-••••8888',
      key_version: 'v1',
      base_url: 'https://litellm-gateway.internal.corp/v1',
      approved_base_urls: ['https://litellm-gateway.internal.corp/v1'],
      default_distill_model: 'qwen-plus',
      default_verify_model: 'deepseek-chat',
      version: 2,
      updated_at_utc: '2026-12-28T00:00:00Z',
    };
    const embeddingState = {
      service_id: 'embedding',
      display_name: 'Embedding 向量化服务',
      component: 'TEI',
      endpoint: 'http://tei.internal:8080/embed',
      params: { model: 'BAAI/bge-m3', model_version: 'v1', dim: 1024 },
      secret_bound: true,
      secret_masked: 'tei••••1234',
      key_version: 'v1',
      version: 2,
      requires_rebuild: false,
      health_status: 'healthy',
      snapshot_stale: false,
      last_latency_ms: 12,
      last_checked_at_utc: '2026-12-28T00:00:00Z',
      last_error: null,
      last_probe_resource: null,
      last_probe_cleaned: true,
      updated_at_utc: '2026-12-28T00:00:00Z',
    };

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost');
        const method = (init?.method || 'GET').toUpperCase();
        if (url.pathname === '/api/v1/admin/platform-sk' && method === 'GET') {
          return okResponse('r', platformState);
        }
        if (url.pathname === '/api/v1/admin/platform-sk' && method === 'PUT') {
          const body = JSON.parse(String(init?.body || '{}')) as Record<string, unknown>;
          putCalls.push({ path: url.pathname, body });
          platformState.bound = body.secret_action === 'replace';
          platformState.version += 1;
          return okResponse('r', platformState, 'updated');
        }
        if (url.pathname === '/api/v1/admin/infra/services' && method === 'GET') {
          return okResponse('r', {
            items: [embeddingState],
            stale_threshold_seconds: 600,
            search_backends: [],
          });
        }
        if (url.pathname === '/api/v1/admin/infra/services/embedding' && method === 'PUT') {
          const body = JSON.parse(String(init?.body || '{}')) as Record<string, unknown>;
          putCalls.push({ path: url.pathname, body });
          embeddingState.secret_bound = body.secret_action === 'replace';
          embeddingState.version += 1;
          return okResponse('r', embeddingState, 'updated');
        }
        if (url.pathname === '/api/v1/admin/agent-runners') {
          return okResponse('r', { items: [], selectable_count: 0, platform_config_version: platformState.version });
        }
        if (url.pathname === '/api/v1/admin/litellm/models/capabilities') {
          return okResponse('r', {
            items: [],
            platform_config_version: platformState.version,
            platform_gateway_base_url: platformState.base_url,
            stale_threshold_seconds: 3600,
          });
        }
        throw new Error(`Unexpected fetch: ${method} ${url.pathname}`);
      }),
    );

    render(<PlatformAdminPanel session={adminSession()} />);

    // 1. Rotating an already-bound Platform SK requires confirmation and commits on confirm
    await user.selectOptions(await screen.findByTestId('select-platform-secret-action'), 'replace');
    await user.click(screen.getByTestId('input-platform-sk'));
    await user.paste('sk-rotated-key-9999');
    await user.click(screen.getByTestId('btn-save-platform-sk'));
    expect(screen.getByTestId('confirm-platform-sk-modal')).toBeInTheDocument();
    expect(putCalls).toHaveLength(0);

    // Cancel aborts rotation
    await user.click(screen.getByTestId('btn-cancel-confirm-platform-sk'));
    expect(screen.queryByTestId('confirm-platform-sk-modal')).not.toBeInTheDocument();
    expect(putCalls).toHaveLength(0);

    // Confirming rotation sends exact PUT payload
    await user.click(screen.getByTestId('btn-save-platform-sk'));
    expect(putCalls).toHaveLength(0);
    await user.click(screen.getByTestId('btn-confirm-platform-sk'));
    await waitFor(() => {
      expect(putCalls).toHaveLength(1);
    });
    expect(putCalls[0]).toMatchObject({
      path: '/api/v1/admin/platform-sk',
      body: {
        secret_action: 'replace',
        api_key: 'sk-rotated-key-9999',
        expected_version: 2,
      },
    });

    // 2. Clearing Platform SK requires confirmation and commits on confirm
    await user.selectOptions(screen.getByTestId('select-platform-secret-action'), 'clear');
    await user.click(screen.getByTestId('btn-save-platform-sk'));
    expect(screen.getByTestId('confirm-platform-sk-modal')).toHaveTextContent('确认清除 Platform SK');
    expect(putCalls).toHaveLength(1);
    await user.click(screen.getByTestId('btn-confirm-platform-sk'));
    await waitFor(() => {
      expect(putCalls).toHaveLength(2);
    });
    expect(putCalls[1]).toMatchObject({
      path: '/api/v1/admin/platform-sk',
      body: { secret_action: 'clear', api_key: null, expected_version: 3 },
    });

    // 3. Rotating an infra service secret shows endpoint-aware confirmation copy & submits PUT
    await user.click(screen.getByTestId('btn-edit-infra-embedding'));
    const infraEditDialog = screen.getByTestId('infra-edit-modal');
    await user.selectOptions(screen.getByTestId('select-infra-secret-action'), 'replace');
    await user.click(screen.getByTestId('input-infra-secret'));
    await user.paste('tei-rotated-secret-5678');
    await user.click(screen.getByTestId('btn-submit-infra-save'));

    const confirmInfraRotateDialog = screen.getByTestId('confirm-infra-secret-modal');
    expect(confirmInfraRotateDialog).toHaveTextContent('隔离候选连通性验证');
    expect(overlayOf(confirmInfraRotateDialog)).toHaveClass('z-[60]');
    expect(overlayOf(infraEditDialog).compareDocumentPosition(overlayOf(confirmInfraRotateDialog))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    expect(putCalls).toHaveLength(2);

    // Escape closes only the nested confirmation modal, keeping infra-edit-modal open
    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('confirm-infra-secret-modal')).not.toBeInTheDocument();
    expect(screen.getByTestId('infra-edit-modal')).toBeInTheDocument();
    expect(putCalls).toHaveLength(2);

    // Confirming rotation sends exact PUT payload
    await user.click(screen.getByTestId('btn-submit-infra-save'));
    await user.click(screen.getByTestId('btn-confirm-infra-secret'));
    await waitFor(() => {
      expect(putCalls).toHaveLength(3);
    });
    expect(putCalls[2]).toMatchObject({
      path: '/api/v1/admin/infra/services/embedding',
      body: {
        secret_action: 'replace',
        access_secret: 'tei-rotated-secret-5678',
        expected_version: 2,
      },
    });
    await waitFor(() => {
      expect(screen.queryByTestId('infra-edit-modal')).not.toBeInTheDocument();
    });

    // 4. Clearing an infra service secret requires nested confirmation
    await user.click(screen.getByTestId('btn-edit-infra-embedding'));
    await user.selectOptions(screen.getByTestId('select-infra-secret-action'), 'clear');
    await user.click(screen.getByTestId('btn-submit-infra-save'));
    expect(screen.getByTestId('confirm-infra-secret-modal')).toHaveTextContent('确认清除服务密钥');
    expect(putCalls).toHaveLength(3);
    await user.click(screen.getByTestId('btn-confirm-infra-secret'));
    await waitFor(() => {
      expect(putCalls).toHaveLength(4);
    });
    expect(putCalls[3]).toMatchObject({
      path: '/api/v1/admin/infra/services/embedding',
      body: { secret_action: 'clear', access_secret: null, expected_version: 3 },
    });
  });

  it('shows non-probing copy when infra endpoint is empty and preserves focus on delayed 409 failures (B1 & N2)', async () => {
    const user = userEvent.setup();
    const platformPutDeferred = deferredResponse();
    const infraPutDeferred = deferredResponse();
    const putCalls: Array<{ path: string; body: Record<string, unknown> }> = [];

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost');
        const method = (init?.method || 'GET').toUpperCase();
        if (url.pathname === '/api/v1/admin/platform-sk' && method === 'GET') {
          return okResponse('r', {
            bound: true,
            masked_key: 'sk-••••8888',
            key_version: 'v1',
            base_url: 'https://litellm-gateway.internal.corp/v1',
            approved_base_urls: ['https://litellm-gateway.internal.corp/v1'],
            default_distill_model: 'qwen-plus',
            default_verify_model: 'deepseek-chat',
            version: 5,
            updated_at_utc: '2026-12-28T00:00:00Z',
          });
        }
        if (url.pathname === '/api/v1/admin/platform-sk' && method === 'PUT') {
          putCalls.push({
            path: url.pathname,
            body: JSON.parse(String(init?.body || '{}')) as Record<string, unknown>,
          });
          return platformPutDeferred.promise;
        }
        if (url.pathname === '/api/v1/admin/infra/services' && method === 'GET') {
          return okResponse('r', {
            items: [
              {
                service_id: 'embedding',
                display_name: 'Embedding 向量化服务',
                component: 'TEI',
                endpoint: '',
                params: { model: 'BAAI/bge-m3', model_version: 'v1', dim: 1024 },
                secret_bound: true,
                secret_masked: 'tei••••1234',
                key_version: 'v1',
                version: 7,
                requires_rebuild: false,
                health_status: 'unconfigured',
                snapshot_stale: false,
                last_latency_ms: null,
                last_checked_at_utc: null,
                last_error: null,
                last_probe_resource: null,
                last_probe_cleaned: true,
                updated_at_utc: '2026-12-28T00:00:00Z',
              },
            ],
            stale_threshold_seconds: 600,
            search_backends: [],
          });
        }
        if (url.pathname === '/api/v1/admin/infra/services/embedding' && method === 'PUT') {
          putCalls.push({
            path: url.pathname,
            body: JSON.parse(String(init?.body || '{}')) as Record<string, unknown>,
          });
          return infraPutDeferred.promise;
        }
        if (url.pathname === '/api/v1/admin/agent-runners') {
          return okResponse('r', { items: [], selectable_count: 0, platform_config_version: 5 });
        }
        if (url.pathname === '/api/v1/admin/litellm/models/capabilities') {
          return okResponse('r', {
            items: [],
            platform_config_version: 5,
            platform_gateway_base_url: 'https://litellm-gateway.internal.corp/v1',
            stale_threshold_seconds: 3600,
          });
        }
        throw new Error(`Unexpected fetch: ${method} ${url.pathname}`);
      }),
    );

    render(<PlatformAdminPanel session={adminSession()} />);

    // 1. Platform SK delayed 409 restores focus to a valid control (not document.body)
    await user.selectOptions(await screen.findByTestId('select-platform-secret-action'), 'replace');
    await user.click(screen.getByTestId('input-platform-sk'));
    await user.paste('sk-conflict-key-1111');
    await user.click(screen.getByTestId('btn-save-platform-sk'));
    await user.click(screen.getByTestId('btn-confirm-platform-sk'));

    await waitFor(() => {
      expect(putCalls).toHaveLength(1);
    });
    expect(putCalls[0]).toMatchObject({
      path: '/api/v1/admin/platform-sk',
      body: { secret_action: 'replace', api_key: 'sk-conflict-key-1111', expected_version: 5 },
    });

    await act(async () => {
      platformPutDeferred.resolve(
        jsonResponse({ code: 'CONFLICT', message: 'version mismatch', request_id: 'req_409_plat' }, 409),
      );
    });
    expect(await screen.findByTestId('platform-admin-banner')).toHaveTextContent('配置版本已变化');
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement).toBe(screen.getByTestId('btn-save-platform-sk'));

    // 2. Infra secret rotation with empty endpoint shows non-probing copy & keeps focus inside infra-edit-modal across delayed 409
    await user.click(screen.getByTestId('btn-edit-infra-embedding'));
    const infraDialog = screen.getByTestId('infra-edit-modal');
    await user.selectOptions(screen.getByTestId('select-infra-secret-action'), 'replace');
    await user.click(screen.getByTestId('input-infra-secret'));
    await user.paste('tei-empty-endpoint-secret');
    await user.click(screen.getByTestId('btn-submit-infra-save'));

    const confirmInfraDialog = screen.getByTestId('confirm-infra-secret-modal');
    expect(confirmInfraDialog).toHaveTextContent('不会执行连通性探测');
    expect(confirmInfraDialog).not.toHaveTextContent('隔离候选连通性验证');
    expect(putCalls).toHaveLength(1);

    await user.click(screen.getByTestId('btn-confirm-infra-secret'));
    await waitFor(() => {
      expect(putCalls).toHaveLength(2);
    });
    expect(putCalls[1]).toMatchObject({
      path: '/api/v1/admin/infra/services/embedding',
      body: {
        secret_action: 'replace',
        access_secret: 'tei-empty-endpoint-secret',
        expected_version: 7,
      },
    });

    // While saving is in flight, focus must stay inside infra-edit-modal (not document.body)
    expect(document.activeElement).not.toBe(document.body);
    expect(infraDialog.contains(document.activeElement)).toBe(true);

    // After HTTP 409 resolves, focus returns to a valid enabled control inside infra-edit-modal
    await act(async () => {
      infraPutDeferred.resolve(
        jsonResponse({ code: 'CONFLICT', message: 'version mismatch', request_id: 'req_409_infra' }, 409),
      );
    });
    expect(await screen.findByTestId('infra-edit-error')).toHaveTextContent('配置版本已变化');
    expect(document.activeElement).not.toBe(document.body);
    expect(infraDialog.contains(document.activeElement)).toBe(true);
    expect(document.activeElement).toBe(screen.getByTestId('btn-submit-infra-save'));
  });

  it('does not steal focus from a newly opened modal when a late Platform SK response settles, and uses accurate non-probing success copy (B1-R2 & N2)', async () => {
    const user = userEvent.setup();
    const platformPutDeferred = deferredResponse();

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost');
        const method = (init?.method || 'GET').toUpperCase();
        if (url.pathname === '/api/v1/admin/platform-sk' && method === 'GET') {
          return okResponse('r', {
            bound: true,
            masked_key: 'sk-••••8888',
            key_version: 'v1',
            base_url: 'https://litellm-gateway.internal.corp/v1',
            approved_base_urls: ['https://litellm-gateway.internal.corp/v1'],
            default_distill_model: 'qwen-plus',
            default_verify_model: 'deepseek-chat',
            version: 5,
            updated_at_utc: '2026-12-28T00:00:00Z',
          });
        }
        if (url.pathname === '/api/v1/admin/platform-sk' && method === 'PUT') {
          return platformPutDeferred.promise;
        }
        if (url.pathname === '/api/v1/admin/infra/services' && method === 'GET') {
          return okResponse('r', {
            items: [
              {
                service_id: 'embedding',
                display_name: 'Embedding 向量化服务',
                component: 'TEI',
                endpoint: '',
                params: { model: 'BAAI/bge-m3', model_version: 'v1', dim: 1024 },
                secret_bound: true,
                secret_masked: 'tei••••1234',
                key_version: 'v1',
                version: 7,
                requires_rebuild: false,
                health_status: 'unconfigured',
                snapshot_stale: false,
                last_latency_ms: null,
                last_checked_at_utc: null,
                last_error: null,
                last_probe_resource: null,
                last_probe_cleaned: true,
                updated_at_utc: '2026-12-28T00:00:00Z',
              },
            ],
            stale_threshold_seconds: 600,
            search_backends: [],
          });
        }
        if (url.pathname === '/api/v1/admin/infra/services/embedding' && method === 'PUT') {
          return okResponse('r', {
            service_id: 'embedding',
            display_name: 'Embedding 向量化服务',
            component: 'TEI',
            endpoint: '',
            params: { model: 'BAAI/bge-m3', model_version: 'v1', dim: 1024 },
            secret_bound: true,
            secret_masked: 'tei••••5678',
            key_version: 'v2',
            version: 8,
            requires_rebuild: false,
            health_status: 'unconfigured',
            snapshot_stale: false,
            last_latency_ms: null,
            last_checked_at_utc: null,
            last_error: null,
            last_probe_resource: null,
            last_probe_cleaned: true,
            updated_at_utc: '2026-12-28T00:00:00Z',
          });
        }
        if (url.pathname === '/api/v1/admin/agent-runners') {
          return okResponse('r', { items: [], selectable_count: 0, platform_config_version: 5 });
        }
        if (url.pathname === '/api/v1/admin/litellm/models/capabilities') {
          return okResponse('r', {
            items: [],
            platform_config_version: 5,
            platform_gateway_base_url: 'https://litellm-gateway.internal.corp/v1',
            stale_threshold_seconds: 3600,
          });
        }
        throw new Error(`Unexpected fetch: ${method} ${url.pathname}`);
      }),
    );

    render(<PlatformAdminPanel session={adminSession()} />);

    // Start Platform SK replace PUT and keep it in-flight
    await user.selectOptions(await screen.findByTestId('select-platform-secret-action'), 'replace');
    await user.click(screen.getByTestId('input-platform-sk'));
    await user.paste('sk-late-409-key');
    await user.click(screen.getByTestId('btn-save-platform-sk'));
    await user.click(screen.getByTestId('btn-confirm-platform-sk'));

    // Open Infra edit modal + nested secret confirm modal while Platform SK PUT is still pending
    await user.click(screen.getByTestId('btn-edit-infra-embedding'));
    expect(screen.getByTestId('infra-edit-modal')).toHaveTextContent('不会执行连通性探测');
    await user.selectOptions(screen.getByTestId('select-infra-secret-action'), 'replace');
    await user.click(screen.getByTestId('input-infra-secret'));
    await user.paste('tei-new-no-endpoint');
    await user.click(screen.getByTestId('btn-submit-infra-save'));

    const cancelConfirmBtn = screen.getByTestId('btn-cancel-confirm-infra-secret');
    expect(document.activeElement).toBe(cancelConfirmBtn);

    // Late Platform SK 409 resolves — must NOT steal focus away from the active confirmation modal
    await act(async () => {
      platformPutDeferred.resolve(
        jsonResponse({ code: 'CONFLICT', message: 'version mismatch', request_id: 'req_late_409' }, 409),
      );
    });
    expect(await screen.findByTestId('platform-admin-banner')).toHaveTextContent('配置版本已变化');
    expect(document.activeElement).toBe(cancelConfirmBtn);
    expect(screen.getByTestId('confirm-infra-secret-modal').contains(document.activeElement)).toBe(true);

    // Confirm empty-endpoint infra secret rotation -> success banner must not claim connectivity probe passed
    await user.click(screen.getByTestId('btn-confirm-infra-secret'));
    const infraBanner = await screen.findByTestId('infra-config-banner');
    expect(infraBanner).toHaveTextContent('未执行连通探测');
    expect(infraBanner).not.toHaveTextContent('已通过候选连通验证');
  });
});
