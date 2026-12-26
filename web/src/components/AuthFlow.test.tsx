import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { jsonResponse, okResponse, systemResponses } from '../test/httpFixtures';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

const versionAndReadyResponse = systemResponses('0004_identity_and_sessions');

describe('AuthFlow integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('redirects unauthenticated deep link to /login, handles 401 failure, logs in, and logs out', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/air-dw/knowledge/semantics');
    let loginAttempt = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/admin/login')) {
          loginAttempt += 1;
          if (loginAttempt === 1) {
            return Promise.resolve(
              jsonResponse(
                {
                  code: 'AUTH_INVALID_CREDENTIALS',
                  message: 'Invalid username or password',
                  request_id: 'req_bad_login_1',
                  data: null,
                },
                401,
              ),
            );
          }
          return Promise.resolve(okResponse('req_login_ok', {
            access_token: 'jwt_valid_123',
            token_type: 'Bearer',
            expires_in: 28800,
            expires_at_utc: '2026-12-14T20:00:00Z',
            session_id: 'sess_123',
            user: {
              user_id: 'usr_admin_1',
              username: 'ops-admin',
              display_name: '运维管理员',
              auth_method: 'password',
              status: 'active',
              role_id: 'admin',
              role_name: '平台管理员',
              permissions: ['ask:chat', 'admin:platform'],
            },
          }, 'authenticated'));
        }
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(okResponse('req_sess_1', {
            session_id: 'sess_123',
            expires_at_utc: '2026-12-14T20:00:00Z',
            user: {
              user_id: 'usr_admin_1',
              username: 'ops-admin',
              display_name: '运维管理员',
              auth_method: 'password',
              status: 'active',
              role_id: 'admin',
              role_name: '平台管理员',
              permissions: ['ask:chat', 'admin:platform'],
            },
          }, 'authenticated'));
        }
        if (url.includes('/api/v1/projects')) {
          return Promise.resolve(okResponse('req_proj_auth_1', { items: [], total: 0 }));
        }
        if (url.includes('/api/v1/auth/logout')) {
          return Promise.resolve(okResponse('req_logout_1', { revoked: true, session_id: 'sess_123' }, 'logged out'));
        }
        return Promise.resolve(versionAndReadyResponse(url));
      }),
    );

    render(<App />);

    expect(await screen.findByRole('heading', { name: '登录 Semantica 工作台' })).toBeInTheDocument();
    expect(window.location.pathname).toBe('/login');

    const userInput = screen.getByLabelText('管理员账号');
    const passInput = screen.getByLabelText('登录密码');
    await user.type(userInput, 'ops-admin');
    await user.type(passInput, 'WrongPass!1234');
    await user.click(screen.getByTestId('btn-login-submit'));

    await waitFor(() => {
      expect(screen.getByTestId('login-error-box')).toHaveTextContent('req_bad_login_1');
    });
    expect(userInput).toHaveValue('ops-admin');

    await user.clear(passInput);
    await user.type(passInput, 'ValidPass!12345');
    await user.click(screen.getByTestId('btn-login-submit'));

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: '知识资产' })).toBeInTheDocument();
    });
    expect(window.location.pathname).toBe('/p/air-dw/knowledge/semantics');
    expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBe('jwt_valid_123');
    expect(screen.getByText('运维管理员')).toBeInTheDocument();

    // Logout clears stored token and returns to /login.
    await user.click(screen.getByTestId('btn-logout'));
    await waitFor(() => {
      expect(screen.getByRole('heading', { name: '登录 Semantica 工作台' })).toBeInTheDocument();
    });
    expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBeNull();
  });

  it('redirects back to /login with expired notice when stored token is revoked (401)', async () => {
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'revoked_jwt_token');
    window.history.pushState({}, '', '/p/air-dw/governance');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(
            jsonResponse(
              {
                code: 'AUTH_TOKEN_EXPIRED',
                message: 'Session has expired or been revoked',
                request_id: 'req_sess_revoked_1',
                data: null,
              },
              401,
            ),
          );
        }
        return Promise.resolve(versionAndReadyResponse(url));
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('login-expired-notice')).toHaveTextContent('req_sess_revoked_1');
    });
    expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBeNull();
    expect(window.location.pathname).toBe('/login');
  });
});
