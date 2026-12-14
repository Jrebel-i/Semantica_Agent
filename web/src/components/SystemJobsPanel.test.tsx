import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SystemJobsPanel } from './SystemJobsPanel';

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

describe('SystemJobsPanel', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('looks up job by id, keeps modal input on 409 conflict, and triggers recovery scan', async () => {
    const user = userEvent.setup();
    let recovered = false;

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? 'GET';

        if (method === 'POST' && url.endsWith('/api/v1/system/jobs/recover')) {
          recovered = true;
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'recovered',
              request_id: 'req_recover_1',
              data: {
                dispatched_pending: 1,
                requeued_expired: 0,
                marked_needs_reconcile: 0,
                marked_failed: 0,
                executed_inline: 1,
                recovered_job_ids: ['job_abc123'],
                reconcile_job_ids: [],
              },
            }),
          );
        }

        if (method === 'POST' && url.endsWith('/api/v1/system/jobs')) {
          return Promise.resolve(
            jsonResponse(
              {
                code: 'JOB_ALREADY_ACTIVE',
                message: "Active job already exists for dedupe_key 'dup-key'",
                request_id: 'req_job_409',
                data: { existing_job_id: 'job_abc123' },
              },
              409,
            ),
          );
        }

        if (url.includes('/api/v1/system/jobs/job_reconcile_1')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_job_detail',
              data: {
                job_id: 'job_reconcile_1',
                project_id: 'air-dw',
                kind: 'external.submit',
                dedupe_key: 'ext-1',
                state: 'needs_reconcile',
                attempt: 1,
                max_attempts: 3,
                idempotent: false,
                user_id: 'system',
                input_version: 'v1',
                lease_until_utc: null,
                error_code: 'EXTERNAL_SUBMIT_UNKNOWN',
                error_message: 'Unknown gateway response',
                business_effect_count: 0,
                dispatched_at_utc: '2026-12-14T00:00:00Z',
                created_at_utc: '2026-12-14T00:00:00Z',
                updated_at_utc: '2026-12-14T00:00:00Z',
                payload: {},
                result: null,
              },
            }),
          );
        }

        return Promise.resolve(
          jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_jobs_list',
            data: {
              items: [
                {
                  job_id: 'job_abc123',
                  project_id: 'air-dw',
                  kind: 'system.noop',
                  dedupe_key: 'dup-key',
                  state: recovered ? 'succeeded' : 'pending_dispatch',
                  attempt: recovered ? 1 : 0,
                  max_attempts: 3,
                  idempotent: true,
                  user_id: 'system',
                  input_version: 'v1',
                  lease_until_utc: null,
                  error_code: null,
                  error_message: null,
                  business_effect_count: recovered ? 1 : 0,
                  dispatched_at_utc: null,
                  created_at_utc: '2026-12-14T00:00:00Z',
                  updated_at_utc: '2026-12-14T00:00:00Z',
                },
              ],
              page: 1,
              page_size: 5,
              total: 1,
              total_pages: 1,
            },
          }),
        );
      }),
    );

    render(<SystemJobsPanel projectId="air-dw" />);

    await waitFor(() => {
      expect(screen.getByTestId('jobs-total-count')).toHaveTextContent('共 1 个任务');
    });

    // Lookup specific job_id directly.
    await user.type(screen.getByLabelText('按任务编号查询'), 'job_reconcile_1');
    await user.click(screen.getByRole('button', { name: '查编号' }));
    await waitFor(() => {
      expect(screen.getByTestId('job-detail-card')).toHaveTextContent('待核对（不自动重发）');
    });

    // Submit duplicate job -> 409 retains input.
    await user.click(screen.getByTestId('btn-open-submit-job'));
    const dedupeInput = screen.getByLabelText('业务幂等键 (dedupe_key)');
    await user.type(dedupeInput, 'dup-key');
    await user.click(screen.getByRole('button', { name: '创建任务' }));

    await waitFor(() => {
      expect(screen.getByTestId('submit-job-error')).toHaveTextContent('JOB_ALREADY_ACTIVE');
      expect(screen.getByTestId('submit-job-error')).toHaveTextContent('req_job_409');
    });
    expect(dedupeInput).toHaveValue('dup-key');
    await user.keyboard('{Escape}');

    // Recover interrupted jobs.
    await user.click(screen.getByTestId('btn-recover-jobs'));
    await waitFor(() => {
      expect(screen.getByTestId('recovery-summary-banner')).toHaveTextContent('补投待发送 1 项');
    });
  });

  it('drops late project response when switching projects', async () => {
    const reqA = deferred<Response>();
    const reqB = deferred<Response>();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        if (String(input).includes('project_id=proj-a')) {
          return reqA.promise;
        }
        return reqB.promise;
      }),
    );

    const { rerender } = render(<SystemJobsPanel projectId="proj-a" />);
    rerender(<SystemJobsPanel projectId="proj-b" />);

    reqB.resolve(
      jsonResponse({
        code: 'OK',
        message: 'success',
        request_id: 'req_b',
        data: {
          items: [
            {
              job_id: 'job_b_only',
              project_id: 'proj-b',
              kind: 'system.noop',
              dedupe_key: 'b-key',
              state: 'succeeded',
              attempt: 1,
              max_attempts: 3,
              idempotent: true,
              user_id: 'system',
              input_version: 'v1',
              lease_until_utc: null,
              error_code: null,
              error_message: null,
              business_effect_count: 1,
              dispatched_at_utc: null,
              created_at_utc: '2026-12-14T00:00:00Z',
              updated_at_utc: '2026-12-14T00:00:00Z',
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
      expect(screen.getByText('job_b_only')).toBeInTheDocument();
    });

    reqA.resolve(
      jsonResponse({
        code: 'OK',
        message: 'success',
        request_id: 'req_a',
        data: {
          items: [
            {
              job_id: 'job_stale_a',
              project_id: 'proj-a',
              kind: 'system.noop',
              dedupe_key: 'a-key',
              state: 'succeeded',
              attempt: 1,
              max_attempts: 3,
              idempotent: true,
              user_id: 'system',
              input_version: 'v1',
              lease_until_utc: null,
              error_code: null,
              error_message: null,
              business_effect_count: 1,
              dispatched_at_utc: null,
              created_at_utc: '2026-12-14T00:00:00Z',
              updated_at_utc: '2026-12-14T00:00:00Z',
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
      expect(screen.getByText('job_b_only')).toBeInTheDocument();
      expect(screen.queryByText('job_stale_a')).not.toBeInTheDocument();
    });
  });
});
