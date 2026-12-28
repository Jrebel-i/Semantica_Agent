import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { deferredResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { SystemJobsPanel } from './SystemJobsPanel';

describe('SystemJobsPanel', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('does not reopen a task dismissed during a platform recovery scan', async () => {
    const user = userEvent.setup();
    const recovery = deferredResponse();
    const job = { project_id: 'air', job_id: 'job-1', state: 'pending_dispatch', kind: 'system.noop', dedupe_key: 'one' };
    const page = () => okResponse('list', { items: [job], total: 1, page: 1, total_pages: 1 });
    const fetch = vi.fn().mockResolvedValueOnce(page()).mockResolvedValueOnce(okResponse('detail', job))
      .mockResolvedValueOnce(page()).mockReturnValueOnce(recovery.promise).mockResolvedValueOnce(page());
    vi.stubGlobal('fetch', fetch);
    render(<SystemJobsPanel projectId="air" />);
    await user.click(await screen.findByText('job-1'));
    await screen.findByTestId('job-detail-card');
    await user.click(screen.getByTestId('btn-recover-jobs'));
    await user.click(screen.getByTestId('btn-confirm-recover-jobs'));
    await user.click(screen.getByText('返回任务列表'));
    recovery.resolve(okResponse('recover', { dispatched_pending: 1, requeued_expired: 0, marked_needs_reconcile: 0,
      marked_failed: 0, executed_inline: 1, recovered_job_ids: ['job-1'], reconcile_job_ids: [] }));
    await screen.findByTestId('recovery-summary-banner');
    await screen.findByText('job-1');
    expect(screen.queryByText('返回任务列表')).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(5);
  });

  it('refreshes the newly selected job detail when switching jobs during recovery scan', async () => {
    const user = userEvent.setup();
    const recovery = deferredResponse();
    let recovered = false;
    const jobA = () => ({ project_id: 'air', job_id: 'job-a', state: recovered ? 'succeeded' : 'pending_dispatch', kind: 'system.noop', dedupe_key: 'a' });
    const jobB = () => ({ project_id: 'air', job_id: 'job-b', state: recovered ? 'succeeded' : 'pending_dispatch', kind: 'system.noop', dedupe_key: 'b' });
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === 'POST' && url.endsWith('/api/v1/system/jobs/recover')) return recovery.promise;
      if (url.includes('/api/v1/system/jobs/job-a')) return okResponse('detail-a', jobA());
      if (url.includes('/api/v1/system/jobs/job-b')) return okResponse('detail-b', jobB());
      return okResponse('list', { items: [jobA(), jobB()], total: 2, page: 1, total_pages: 1 });
    });
    vi.stubGlobal('fetch', fetch);
    render(<SystemJobsPanel projectId="air" />);
    await user.click(await screen.findByText('job-a'));
    await screen.findByTestId('job-detail-card');
    await user.click(screen.getByTestId('btn-recover-jobs'));
    await user.click(screen.getByTestId('btn-confirm-recover-jobs'));
    await user.click(screen.getByText('job-b'));
    await waitFor(() => expect(screen.getByTestId('job-detail-card')).toHaveTextContent('待投递'));
    recovered = true;
    recovery.resolve(okResponse('recover', { dispatched_pending: 2, requeued_expired: 0, marked_needs_reconcile: 0,
      marked_failed: 0, executed_inline: 2, recovered_job_ids: ['job-a', 'job-b'], reconcile_job_ids: [] }));
    await screen.findByTestId('recovery-summary-banner');
    await waitFor(() => {
      const card = screen.getByTestId('job-detail-card');
      expect(card).toHaveTextContent('job-b');
      expect(card).toHaveTextContent('已完成');
    });
  });

  it('refreshes a job opened for the first time during recovery scan', async () => {
    const user = userEvent.setup();
    const recovery = deferredResponse();
    let recovered = false;
    const jobB = () => ({ project_id: 'air', job_id: 'job-b', state: recovered ? 'succeeded' : 'pending_dispatch', kind: 'system.noop', dedupe_key: 'b' });
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === 'POST' && url.endsWith('/api/v1/system/jobs/recover')) return recovery.promise;
      if (url.includes('/api/v1/system/jobs/job-b')) return okResponse('detail-b', jobB());
      return okResponse('list', { items: [jobB()], total: 1, page: 1, total_pages: 1 });
    });
    vi.stubGlobal('fetch', fetch);
    render(<SystemJobsPanel projectId="air" />);
    await screen.findByText('job-b');
    await user.click(screen.getByTestId('btn-recover-jobs'));
    await user.click(screen.getByTestId('btn-confirm-recover-jobs'));
    await user.click(screen.getByText('job-b'));
    await waitFor(() => expect(screen.getByTestId('job-detail-card')).toHaveTextContent('待投递'));
    recovered = true;
    recovery.resolve(okResponse('recover', { dispatched_pending: 1, requeued_expired: 0, marked_needs_reconcile: 0,
      marked_failed: 0, executed_inline: 1, recovered_job_ids: ['job-b'], reconcile_job_ids: [] }));
    await screen.findByTestId('recovery-summary-banner');
    await waitFor(() => {
      const card = screen.getByTestId('job-detail-card');
      expect(card).toHaveTextContent('job-b');
      expect(card).toHaveTextContent('已完成');
    });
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
          return Promise.resolve(okResponse('req_recover_1', {
            dispatched_pending: 1,
            requeued_expired: 0,
            marked_needs_reconcile: 0,
            marked_failed: 0,
            executed_inline: 1,
            recovered_job_ids: ['job_abc123'],
            reconcile_job_ids: [],
          }, 'recovered'));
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
          return Promise.resolve(okResponse('req_job_detail', {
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
          }));
        }

        return Promise.resolve(okResponse('req_jobs_list', {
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
        }));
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
    await user.click(screen.getByRole('button', {name:'创建任务'}));
    expect(await screen.findByTestId('submit-job-error')).toHaveTextContent('job_abc123');
    expect(vi.mocked(fetch).mock.calls.filter(([,init])=>init?.method==='POST')).toHaveLength(1);
    await user.keyboard('{Escape}');

    // Recover interrupted jobs.
    await user.click(screen.getByTestId('btn-recover-jobs'));
    await user.click(screen.getByTestId('btn-confirm-recover-jobs'));
    await waitFor(() => {
      expect(screen.getByTestId('recovery-summary-banner')).toHaveTextContent('补投待发送 1 项');
    });
  });

  it('retains A after B succeeds and checks the completed A before retrying',async()=>{
    vi.stubGlobal('innerWidth',390);
    const user=userEvent.setup();
    const writes:string[]=[];
    const reads:string[]=[];
    const job=(key:string)=>({project_id:'alpha',job_id:'job-'+key,kind:'system.noop',dedupe_key:key,input_version:'v1',state:'succeeded',idempotent:true,business_effect_count:1});
    const ok=(data:unknown)=>jsonResponse({code:'OK',data});
    vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
      if(init.method==='POST'){
        const key=JSON.parse(String(init.body)).dedupe_key;
        writes.push(key);
        if(key==='A')return jsonResponse({code:'JOB_ALREADY_ACTIVE',data:{existing_job_id:'job-A'}},409);
        return ok(job(key));
      }
      if(path.includes('/jobs/job-')){
        const key=path.split('job-')[1][0];reads.push(key);return ok(job(key));
      }
      return ok({items:[job('B')],total:1,page:1,total_pages:1});
    }));
    render(<SystemJobsPanel projectId="alpha"/>);
    const row=await screen.findByRole('button',{name:/job-B/});
    await user.click(row);
    expect(screen.getByText('返回任务列表').closest('button')).toHaveFocus();
    await user.click(screen.getByText('返回任务列表'));
    expect(row).toHaveFocus();
    async function submit(key:string){
      const input=screen.getByLabelText('业务幂等键 (dedupe_key)');
      await user.clear(input);await user.type(input,key);
      await user.click(screen.getByRole('button',{name:'创建任务'}));
    }
    await user.click(screen.getByTestId('btn-open-submit-job'));
    await submit('A');await screen.findByTestId('submit-job-error');
    await submit('B');await screen.findByTestId('job-detail-card');
    await user.click(screen.getByTestId('btn-open-submit-job'));
    await submit('A');
    expect(await screen.findByTestId('submit-job-error')).toHaveTextContent('job-A');
    expect(reads.at(-1)).toBe('A');
    expect(writes).toEqual(['A','B']);
  });

  it('records reconciliation on malformed 200 JSON so retry checks existing job before re-posting', async () => {
    const user = userEvent.setup();
    const writes: string[] = [];
    const committed = {
      project_id: 'alpha',
      job_id: 'job-trunc',
      kind: 'system.noop',
      dedupe_key: 'trunc-key',
      input_version: 'v1',
      state: 'succeeded',
      idempotent: true,
      business_effect_count: 1,
    };
    let created = false;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (path: string, init?: RequestInit) => {
        if (init?.method === 'POST') {
          writes.push('POST');
          created = true;
          return new Response('{"code":"OK","data":', {
            status: 200,
            headers: { 'Content-Type': 'application/json', 'X-Request-Id': 'req-trunc' },
          });
        }
        if (String(path).includes('/jobs/job-trunc')) {
          return jsonResponse({ code: 'OK', data: committed });
        }
        return jsonResponse({
          code: 'OK',
          data: { items: created ? [committed] : [], total: created ? 1 : 0, page: 1, total_pages: 1 },
        });
      }),
    );
    render(<SystemJobsPanel projectId="alpha" />);
    await user.click(await screen.findByTestId('btn-open-submit-job'));
    const input = screen.getByLabelText('业务幂等键 (dedupe_key)');
    await user.type(input, 'trunc-key');
    await user.click(screen.getByRole('button', { name: '创建任务' }));
    expect(await screen.findByTestId('submit-job-error')).toHaveTextContent('创建未确认');
    await user.click(screen.getByRole('button', { name: '创建任务' }));
    expect(await screen.findByTestId('submit-job-error')).toHaveTextContent('job-trunc');
    expect(writes).toHaveLength(1);
  });

  it('drops late project response when switching projects', async () => {
    const reqA = deferredResponse();
    const reqB = deferredResponse();
    function projectJobs(project: 'a' | 'b', job_id: string) {
      return okResponse('req_' + project, {
        items: [{
          job_id, project_id: 'proj-' + project, kind: 'system.noop', dedupe_key: project + '-key',
          state: 'succeeded', attempt: 1, max_attempts: 3, idempotent: true,
          user_id: 'system', input_version: 'v1', lease_until_utc: null,
          error_code: null, error_message: null, business_effect_count: 1, dispatched_at_utc: null,
          created_at_utc: '2026-12-14T00:00:00Z', updated_at_utc: '2026-12-14T00:00:00Z',
        }],
        page: 1, page_size: 5, total: 1, total_pages: 1,
      });
    }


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

    reqB.resolve(projectJobs('b', 'job_b_only'));

    await waitFor(() => {
      expect(screen.getByText('job_b_only')).toBeInTheDocument();
    });

    reqA.resolve(projectJobs('a', 'job_stale_a'));

    await waitFor(() => {
      expect(screen.getByText('job_b_only')).toBeInTheDocument();
      expect(screen.queryByText('job_stale_a')).not.toBeInTheDocument();
    });
  });
});
