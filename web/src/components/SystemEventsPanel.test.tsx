import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { SystemEventsPanel } from './SystemEventsPanel';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

describe('SystemEventsPanel', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('hides private endpoints in event notes and rejects a mismatched detail',async()=>{
    const user=userEvent.setup();
    const row={id:'event-1',project_id:'alpha',category:'note',severity:'info',title:'服务巡检',detail:'https://gateway.internal/v1'};
    const ok=(data:unknown)=>jsonResponse({code:'OK',data,request_id:'req-event'});
    vi.stubGlobal('fetch',vi.fn().mockResolvedValueOnce(ok({items:[row],total:1,total_pages:1,page:1,page_size:5}))
      .mockResolvedValueOnce(ok({...row,project_id:'beta',detail:'其他项目内容'}))
      .mockResolvedValueOnce(ok(row)));
    render(<SystemEventsPanel projectId="alpha"/>);
    await user.click(await screen.findByText('服务巡检'));
    expect(await screen.findByRole('alert')).toHaveTextContent('req-event');
    expect(screen.queryByText('其他项目内容')).toBeNull();
    await user.click(screen.getByText('重试'));
    expect(await screen.findByTestId('event-detail-card')).toHaveTextContent('已隐藏');
    expect(screen.queryByText(/gateway\.internal/)).toBeNull();
  });

  it('distinguishes loading, empty, 403 forbidden, 401 unauthorized, and error retry with request_id', async () => {
    const user = userEvent.setup();
    const onUnauthorized = vi.fn();

    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        // 1. Initial error with request_id
        .mockResolvedValueOnce(
          jsonResponse(
            {
              code: 'SERVICE_NOT_READY',
              message: 'Database offline',
              request_id: 'req_fail_503',
              data: null,
            },
            503,
          ),
        )
        // 2. Retry returns empty list
        .mockResolvedValueOnce(
          jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_empty_200',
            data: { items: [], page: 1, page_size: 5, total: 0, total_pages: 0 },
          }),
        )
        // 3. Project switch to restricted-proj returns 403
        .mockResolvedValueOnce(
          jsonResponse(
            {
              code: 'IAM_PERMISSION_DENIED',
              message: 'No access to project',
              request_id: 'req_403_gov',
              data: null,
            },
            403,
          ),
        )
        // 4. Project switch to expired-proj returns 401
        .mockResolvedValueOnce(
          jsonResponse(
            {
              code: 'AUTH_TOKEN_EXPIRED',
              message: 'Session expired',
              request_id: 'req_401_gov',
              data: null,
            },
            401,
          ),
        ),
    );

    const { rerender } = render(
      <MemoryRouter>
        <SystemEventsPanel projectId="air-dw" onUnauthorized={onUnauthorized} />
      </MemoryRouter>,
    );

    expect(screen.getByTestId('state-loading')).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByTestId('state-error')).toHaveTextContent('req_fail_503');
    });

    await user.click(screen.getByRole('button', { name: '重试' }));
    await waitFor(() => {
      expect(screen.getByTestId('state-empty')).toBeInTheDocument();
    });

    rerender(
      <MemoryRouter>
        <SystemEventsPanel projectId="restricted-proj" onUnauthorized={onUnauthorized} />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByTestId('state-forbidden')).toHaveTextContent('req_403_gov');
    });

    rerender(
      <MemoryRouter>
        <SystemEventsPanel projectId="expired-proj" onUnauthorized={onUnauthorized} />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByTestId('state-unauthorized')).toHaveTextContent('req_401_gov');
    });
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it('discards stale responses when switching projects out of order (A -> B, B returns before A)', async () => {
    const reqA = deferred<Response>();
    const reqB = deferred<Response>();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('project_id=proj-a')) {
          return reqA.promise;
        }
        return reqB.promise;
      }),
    );

    const { rerender } = render(
      <MemoryRouter>
        <SystemEventsPanel projectId="proj-a" />
      </MemoryRouter>,
    );

    rerender(
      <MemoryRouter>
        <SystemEventsPanel projectId="proj-b" />
      </MemoryRouter>,
    );

    // B resolves first.
    reqB.resolve(
      jsonResponse({
        code: 'OK',
        message: 'success',
        request_id: 'req_b',
        data: {
          items: [
            {
              id: 'evt_b_1',
              project_id: 'proj-b',
              category: 'note',
              severity: 'info',
              title: '项目 B 专属事件',
              detail: 'B detail',
              request_id: 'req_b',
              created_at_utc: '2026-12-14T00:00:00Z',
            },
          ],
          page: 1,
          page_size: 5,
          total: 1,
          total_pages: 1,
        },
      }),
    );

    await waitFor(() => {
      expect(screen.getByText('项目 B 专属事件')).toBeInTheDocument();
    });

    // Stale A resolves AFTER B; must NOT overwrite B!
    reqA.resolve(
      jsonResponse({
        code: 'OK',
        message: 'success',
        request_id: 'req_a',
        data: {
          items: [
            {
              id: 'evt_a_1',
              project_id: 'proj-a',
              category: 'note',
              severity: 'info',
              title: '过期项目 A 事件',
              detail: 'A detail',
              request_id: 'req_a',
              created_at_utc: '2026-12-14T00:00:00Z',
            },
          ],
          page: 1,
          page_size: 5,
          total: 1,
          total_pages: 1,
        },
      }),
    );

    await waitFor(() => {
      expect(screen.getByText('项目 B 专属事件')).toBeInTheDocument();
      expect(screen.queryByText('过期项目 A 事件')).not.toBeInTheDocument();
    });
  });

  it('preserves filter, page, and scrollTop across list -> detail -> back, and keeps modal input on 422', async () => {
    const user = userEvent.setup();
    let createAttempt = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? 'GET';

        if (method === 'POST' && url.includes('/api/v1/system/events')) {
          createAttempt += 1;
          if (createAttempt === 1) {
            return Promise.resolve(
              jsonResponse(
                {
                  code: 'VALIDATION_ERROR',
                  message: 'Request validation failed',
                  request_id: 'req_post_422',
                  data: {
                    errors: [{ loc: ['body', 'title'], msg: 'at least 3 chars', type: 'too_short' }],
                  },
                },
                422,
              ),
            );
          }
          return Promise.resolve(
            jsonResponse(
              {
                code: 'OK',
                message: 'created',
                request_id: 'req_post_201',
                data: {
                  id: 'evt_new_1',
                  project_id: 'air-dw',
                  category: 'note',
                  severity: 'info',
                  title: '完整校验通过的新事件',
                  detail: '保留的详细说明',
                  request_id: 'req_post_201',
                  created_at_utc: '2026-12-14T01:00:00Z',
                },
              },
              201,
            ),
          );
        }

        if (url.includes('/api/v1/system/events/evt_p2_1')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_detail_1',
              data: {
                id: 'evt_p2_1',
                project_id: 'air-dw',
                category: 'note',
                severity: 'info',
                title: '第二页事件',
                detail: '详细正文',
                request_id: 'req_detail_1',
                created_at_utc: '2026-12-14T00:10:00Z',
              },
            }),
          );
        }

        if (url.includes('page=2')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_list_p2',
              data: {
                items: [
                  {
                    id: 'evt_p2_1',
                    project_id: 'air-dw',
                    category: 'note',
                    severity: 'info',
                    title: '第二页事件',
                    detail: '详细正文',
                    request_id: 'req_list_p2',
                    created_at_utc: '2026-12-14T00:10:00Z',
                  },
                ],
                page: 2,
                page_size: 5,
                total: 6,
                total_pages: 2,
              },
            }),
          );
        }

        return Promise.resolve(
          jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_list_p1',
            data: {
              items: [
                {
                  id: 'evt_p1_1',
                  project_id: 'air-dw',
                  category: 'note',
                  severity: 'info',
                  title: '第一页事件',
                  detail: '详细正文',
                  request_id: 'req_list_p1',
                  created_at_utc: '2026-12-14T00:05:00Z',
                },
              ],
              page: 1,
              page_size: 5,
              total: 6,
              total_pages: 2,
            },
          }),
        );
      }),
    );

    render(
      <MemoryRouter>
        <SystemEventsPanel projectId="air-dw" />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId('events-total-count')).toHaveTextContent('共 6 条');
    });

    await user.type(screen.getByLabelText('检索系统事件'), '事件');
    await user.click(screen.getByRole('button', { name: '筛选' }));
    await waitFor(() => {
      expect(screen.getByText('第一页事件')).toBeInTheDocument();
    });

    await user.click(screen.getByRole('button', { name: '下一页' }));
    await waitFor(() => {
      expect(screen.getByText('第二页事件')).toBeInTheDocument();
    });

    const scrollContainer = screen.getByTestId('events-list-scroll');
    scrollContainer.scrollTop = 120;

    vi.stubGlobal('innerWidth',390);
    const origin=screen.getByRole('button', { name: /第二页事件/ });
    await user.click(origin);
    expect(screen.getByRole('button',{name:'返回列表'})).toHaveFocus();
    await waitFor(() => {
      expect(screen.getByTestId('event-detail-card')).toHaveTextContent('详细正文');
    });

    await user.click(screen.getByRole('button', { name: '返回列表' }));
    expect(origin).toHaveFocus();
    expect(screen.getByLabelText('检索系统事件')).toHaveValue('事件');
    expect(screen.getByText('第 2 / 2 页')).toBeInTheDocument();
    expect(screen.getByTestId('events-list-scroll').scrollTop).toBe(120);

    // Open modal, trigger 422 validation error, verify inputs retained.
    await user.click(screen.getByTestId('btn-open-create-event'));
    const titleInput = screen.getByLabelText(/事件标题/);
    const detailInput = screen.getByLabelText('详细说明');
    await user.type(titleInput, 'ab');
    await user.type(detailInput, '保留的详细说明');
    await user.click(screen.getByRole('button', { name: '提交保存' }));

    await waitFor(() => {
      expect(screen.getByTestId('create-event-error')).toHaveTextContent('req_post_422');
    });
    expect(titleInput).toHaveValue('ab');
    expect(detailInput).toHaveValue('保留的详细说明');

    await user.clear(titleInput);
    await user.type(titleInput, '完整校验通过的新事件');
    await user.click(screen.getByRole('button', { name: '提交保存' }));

    await waitFor(() => {
      expect(screen.queryByTestId('create-event-modal')).not.toBeInTheDocument();
    });
  });
});
