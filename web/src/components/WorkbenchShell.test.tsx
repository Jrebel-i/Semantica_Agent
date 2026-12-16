import { render, screen, waitFor, within } from '@testing-library/react';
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

function defaultSessionResponse() {
  return jsonResponse({
    code: 'OK',
    message: 'success',
    request_id: 'req_sess_test',
    data: {
      session_id: 'sess_test_1',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_test_1',
        username: 'ops-admin',
        display_name: '平台管理员',
        auth_method: 'password',
        status: 'active',
        role_id: 'admin',
        role_name: '平台管理员',
        permissions: ['ask:chat', 'admin:platform'],
      },
      authorized_projects: [],
      credential_status: {
        litellm_sk_bound: false,
        litellm_sk_masked: null,
        dtb_dev_key_bound: false,
        dtb_dev_key_masked: null,
      },
    },
  });
}

describe('WorkbenchShell & App integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'test.jwt.token');
    document.documentElement.classList.remove('dark');
    window.__SEMANTICA_BUILD__ = {
      app_version: '0.1.0',
      git_sha: 'abc1234',
      build_id: '0.1.0+abc1234',
      bundle_hash: 'hash12345678',
      built_at: '2026-12-14T00:00:00Z',
      entry_files: [],
    };
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    delete window.__SEMANTICA_BUILD__;
  });

  it('renders deep link with project/session context, verifies aligned version, and toggles dark theme', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/air-dw/knowledge/semantics');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(defaultSessionResponse());
        }
        if (url.includes('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_proj_list',
              data: { items: [], total: 0 },
            }),
          );
        }
        if (url.includes('/api/v1/system/version')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_ver_1',
              data: {
                app_version: '0.1.0',
                git_sha: 'abc1234',
                build_id: '0.1.0+abc1234',
                migration_head: '0004_identity_and_sessions',
                web_build: {
                  app_version: '0.1.0',
                  git_sha: 'abc1234',
                  build_id: '0.1.0+abc1234',
                  bundle_hash: 'hash12345678',
                  built_at: '2026-12-14T00:00:00Z',
                  entry_files: [],
                },
                build_aligned: true,
                alignment_status: 'aligned',
                alignment_reason: 'ok',
                server_time_utc: '2026-12-14T00:00:00Z',
              },
            }),
          );
        }
        return Promise.resolve(
          jsonResponse({
            code: 'OK',
            message: 'ready',
            request_id: 'req_ready_1',
            data: {
              status: 'ready',
              ready: true,
              checks: { database: 'ok', migrations: 'ok' },
              migration_head: '0004_identity_and_sessions',
              expected_migration_head: '0004_identity_and_sessions',
              detail: 'All required dependencies are ready',
              checked_at_utc: '2026-12-14T00:00:00Z',
            },
          }),
        );
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('header-project-context')).toHaveTextContent('air-dw');
    });
    expect(screen.getByTestId('sidebar-session-context')).toHaveTextContent('当前会话');
    expect(screen.getByRole('heading', { name: '知识资产' })).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByTestId('environment-verification-card')).toHaveTextContent('前后端版本一致');
    });

    await user.click(screen.getByRole('button', { name: '深色' }));
    expect(document.documentElement.classList.contains('dark')).toBe(true);

    await user.click(screen.getByRole('button', { name: '浅色' }));
    expect(document.documentElement.classList.contains('dark')).toBe(false);
  });

  it('opens mobile drawer, closes on Escape, and restores focus to trigger button', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(defaultSessionResponse());
        }
        if (url.includes('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_proj_list',
              data: { items: [], total: 0 },
            }),
          );
        }
        return Promise.resolve(
          jsonResponse({
            code: 'OK',
            message: 'ok',
            request_id: 'req_ok',
            data: {
              app_version: '0.1.0',
              git_sha: 'abc1234',
              build_id: '0.1.0+abc1234',
              migration_head: '0004_identity_and_sessions',
              web_build: {
                app_version: '0.1.0',
                git_sha: 'abc1234',
                build_id: '0.1.0+abc1234',
                bundle_hash: 'hash12345678',
                built_at: '2026-12-14T00:00:00Z',
                entry_files: [],
              },
              build_aligned: true,
              alignment_status: 'aligned',
              alignment_reason: 'ok',
              server_time_utc: '2026-12-14T00:00:00Z',
              status: 'ready',
              ready: true,
              checks: { database: 'ok', migrations: 'ok' },
              expected_migration_head: '0004_identity_and_sessions',
              detail: 'ready',
              checked_at_utc: '2026-12-14T00:00:00Z',
            },
          }),
        );
      }),
    );

    render(<App />);

    const trigger = await screen.findByRole('button', { name: '打开导航抽屉' });
    await user.click(trigger);

    const drawer = screen.getByTestId('mobile-nav-drawer');
    expect(drawer).toHaveAttribute('aria-modal', 'true');
    const nav = within(drawer);
    const first = nav.getByRole('link', { name: 'Semantica' });
    const last = nav.getByTitle('打开个人设置');
    expect(nav.getByRole('button', { name: '关闭导航抽屉' })).toHaveFocus();
    await user.tab({ shift: true });
    expect(first).toHaveFocus();
    await user.tab({ shift: true });
    expect(last).toHaveFocus();
    await user.tab();
    expect(first).toHaveFocus();

    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('mobile-nav-drawer')).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it('shows readiness outage banner with request_id and recovers when retried', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/');

    let readyAttempt = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(defaultSessionResponse());
        }
        if (url.includes('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_proj_list',
              data: { items: [], total: 0 },
            }),
          );
        }
        if (url.includes('/api/v1/system/version')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_ver_2',
              data: {
                app_version: '0.1.0',
                git_sha: 'abc1234',
                build_id: '0.1.0+abc1234',
                migration_head: '0004_identity_and_sessions',
                web_build: {
                  app_version: '0.1.0',
                  git_sha: 'abc1234',
                  build_id: '0.1.0+abc1234',
                  bundle_hash: 'hash12345678',
                  built_at: '2026-12-14T00:00:00Z',
                  entry_files: [],
                },
                build_aligned: true,
                alignment_status: 'aligned',
                alignment_reason: 'ok',
                server_time_utc: '2026-12-14T00:00:00Z',
              },
            }),
          );
        }
        readyAttempt += 1;
        if (readyAttempt === 1) {
          return Promise.resolve(
            jsonResponse(
              {
                code: 'SERVICE_NOT_READY',
                message: 'Database dependency check failed',
                request_id: 'req_ready_fail_1',
                data: {
                  status: 'not_ready',
                  ready: false,
                  checks: { database: 'unreachable', migrations: 'unknown' },
                  migration_head: null,
                  expected_migration_head: '0004_identity_and_sessions',
                  detail: 'Database dependency check failed',
                  checked_at_utc: '2026-12-14T00:00:00Z',
                },
              },
              503,
            ),
          );
        }
        return Promise.resolve(
          jsonResponse({
            code: 'OK',
            message: 'ready',
            request_id: 'req_ready_ok_2',
            data: {
              status: 'ready',
              ready: true,
              checks: { database: 'ok', migrations: 'ok' },
              migration_head: '0004_identity_and_sessions',
              expected_migration_head: '0004_identity_and_sessions',
              detail: 'All required dependencies are ready',
              checked_at_utc: '2026-12-14T00:00:00Z',
            },
          }),
        );
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('system-alert-banner')).toHaveTextContent('req_ready_fail_1');
    });

    await user.click(screen.getByRole('button', { name: '重试检查' }));

    await waitFor(() => {
      expect(screen.queryByTestId('system-alert-banner')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('environment-verification-card')).toHaveTextContent('依赖就绪');
  });
});
