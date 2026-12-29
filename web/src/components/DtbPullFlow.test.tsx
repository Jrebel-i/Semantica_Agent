import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { activeSessionResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { App } from '../App';
import { dropSummary } from './DtbPullPanel';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

function sessionOk() {
  return activeSessionResponse('req_sess', {
    session_id: 'sess_dtb',
    user: {
      user_id: 'usr_maint', username: 'maint', display_name: 'Maintainer',
      role_id: 'maintainer', role_name: '知识与项目维护者',
      permissions: ['ask:chat', 'builds:manage', 'knowledge:assets', 'personal:workspace'],
    },
    authorized_projects: [
      {
        project_id: 'proj_dw', name: '数仓甲', type: 'warehouse', status: 'active',
        effective_permissions: ['ask:chat', 'builds:manage', 'knowledge:assets'],
      },
      {
        project_id: 'proj_kb', name: '纯知识丙', type: 'knowledge_only', status: 'active',
        effective_permissions: ['ask:chat', 'builds:manage', 'knowledge:assets'],
      },
    ],
    credential_status: {
      litellm_sk_bound: true,
      litellm_sk_masked: 'sk-••••1234',
      litellm_base_url: 'https://litellm-gateway.internal.corp/v1',
    },
  });
}

it.each([
  ['tables=0', '快照未包含任何表'],
  ['baseline=dtb_abc columns=200->120 max_drop=0.15', '基准批次 dtb_abc · 总列数 200 → 120 · 跌落上限 15%'],
  ['baseline=dtb_a hive.dw.t=10->2 max_drop=0.5', '基准批次 dtb_a · hive.dw.t 列数 10 → 2 · 跌落上限 50%'],
  ['baseline=dtb_abc tables=12->9 max_drop=0.1 private-value', null],
  ['credentials=private-value', null], [null, null],
])('only displays structured drop comparisons for %s', (reason, expected) => {
  expect(dropSummary(reason)).toBe(expected);
});

describe('DtbPullFlow integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  function openPullPanel() {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/proj_dw/builds/dtb-pull');

    const config: Record<string, unknown> & {
      project_id: string;
      enabled: boolean;
      max_deletions: number;
      max_table_drop_ratio?: number;
      max_column_drop_ratio?: number;
      max_single_table_column_drop_ratio?: number;
      auto_deliver_and_publish?: boolean;
      scope_approval_required: boolean;
      cron_expr: string;
      timezone: string;
      next_trigger_at_utc: string;
      catalog_whitelist: string[];
      include_lineage: boolean;
      sync_dim_index: boolean;
      dim_index_source: string | null;
      approved_dim_index_sources: string[];
      scope_hash: string;
      pull_key_bound: boolean;
      pull_key_masked: string;
      gateway_base_url: string;
      updated_at_utc: string;
    } = {
      project_id: 'proj_dw',
      enabled: true,
      max_deletions: 2,
      max_table_drop_ratio: 0.1,
      max_column_drop_ratio: 0.15,
      max_single_table_column_drop_ratio: 0.5,
      auto_deliver_and_publish: true,
      scope_approval_required: false,
      cron_expr: '0 2 * * *',
      timezone: 'UTC',
      next_trigger_at_utc: '2026-12-15T02:00:00Z',
      catalog_whitelist: ['hive.air_dw'],
      include_lineage: true,
      sync_dim_index: false,
      dim_index_source: null as string | null,
      approved_dim_index_sources: [] as string[],
      scope_hash: 'hash_initial_1234',
      pull_key_bound: true,
      pull_key_masked: 'dtb••••2026',
      gateway_base_url: 'https://ai-gov-dtb.internal.invalid/api/v1/gateway/call/ai-dtb',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };

    function integrityChecks(passed: boolean) {
      return {
        business_status_ok: passed, attachment_complete: passed, pagination_contiguous: passed,
        total_count_matched: passed, scope_authorized: passed, snapshot_immutable_staged: passed,
      };
    }

    function emptyArtifacts() {
      return {
        task_query_key: null,
        table_row_count: 0, table_expected_total: null, table_pages_received: 0, table_pages_expected: null,
        task_row_count: 0, task_expected_total: null, task_pages_received: 0, task_pages_expected: null,
        table_artifact_sha256: null, table_artifact_bytes: 0, task_artifact_sha256: null, task_artifact_bytes: 0,
        changed_table_count: 0, table_fqns: [], integrity_checks: integrityChecks(false),
      };
    }

    const batches: Array<Record<string, unknown>> = [
      {
        batch_id: 'dtb_fail_old',
        project_id: 'proj_dw',
        trigger_mode: 'manual',
        triggered_by_user_id: 'usr_maint',
        status: 'failed',
        current_stage: 'poll',
        failure_stage: 'poll',
        failure_category: 'auth_error',
        error_code: 'DTB_GATEWAY_AUTH_FAILED',
        error_message: 'HTTP 200 wrapped 403',
        catalog_whitelist: ['hive.air_dw'],
        include_lineage: true,
        scope_hash: 'hash_initial_1234',
        scope_changed: false,
        deletion_inference_allowed: false,
        table_query_key: 'qk_old',
        ...emptyArtifacts(),
        snapshot_status: 'rejected',
        build_status: 'not_triggered',
        deadline_at_utc: '2026-12-14T01:05:00Z',
        started_at_utc: '2026-12-14T01:00:00Z',
        finished_at_utc: '2026-12-14T01:01:00Z',
      },
    ];

    let delivered = false;
    let failNextOverview = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const rawUrl = typeof input === 'string' ? input : input.toString();
      const url = new URL(rawUrl, 'http://localhost');
      const path = url.pathname;
      const method = (init?.method || 'GET').toUpperCase();

      if (path === '/api/v1/auth/session') return sessionOk();
      if (path === '/api/v1/projects') {
        return okResponse('req_p', {
          items: [
            {
              project_id: 'proj_dw',
              name: '数仓甲',
              description: '',
              type: 'warehouse',
              default_dialect: 'Doris',
              git_repo_url: '',
              dtb_pull_configured: true,
              storage_backend: 'postgresql',
              status: 'active',
              provision_state: { postgresql: 'done' },
              b_table_count: 0,
              members_version: 1,
              created_at_utc: '2026-12-14T00:00:00Z',
              updated_at_utc: '2026-12-14T00:00:00Z',
            },
            {
              project_id: 'proj_kb',
              name: '纯知识丙',
              description: '',
              type: 'knowledge_only',
              default_dialect: null,
              git_repo_url: '',
              dtb_pull_configured: false,
              storage_backend: 'postgresql',
              status: 'active',
              provision_state: { postgresql: 'done' },
              b_table_count: 0,
              members_version: 1,
              created_at_utc: '2026-12-14T00:00:00Z',
              updated_at_utc: '2026-12-14T00:00:00Z',
            },
          ],
          total: 2,
        });
      }
      if (path === '/api/v1/projects/proj_dw/warehouse-overview') {
        return okResponse('req_wo', {
          project_id: 'proj_dw',
          project_name: '数仓甲',
          project_type: 'warehouse',
          default_dialect: 'Doris',
          status: 'active',
          dtb_pull_configured: true,
          b_table_count: 2,
        });
      }
      if (path === '/api/v1/builds/proj_dw/dtb-pull' && method === 'GET') {
        if (failNextOverview) {
          failNextOverview = false;
          return jsonResponse({
            code: 'SERVICE_NOT_READY', message: '批次暂不可用', request_id: 'req_unavailable',
          }, 503);
        }
        const page = Number(url.searchParams.get('page') ?? 1);
        const allowed = batches.filter((batch) => batch.scope_hash === config.scope_hash);
        return okResponse('req_ov', {
          project_id: 'proj_dw',
          project_name: '数仓甲',
          project_type: 'warehouse',
          config,
          items: allowed.slice((page - 1) * 5, page * 5),
          total: allowed.length,
          page,
          page_size: 5,
          active_batch_id:
            allowed.find((b) => b.status === 'polling')?.batch_id ?? null,
          latest_succeeded_batch_id:
            allowed.find((b) => b.status === 'succeeded')?.batch_id ?? null,
        });
      }
      if (path === '/api/v1/builds/proj_dw/dtb-pull/config' && method === 'PUT') {
        const body = JSON.parse(String(init?.body || '{}')) as {
          sync_dim_index: boolean;
          max_deletions: number;
          max_table_drop_ratio: number;
          max_column_drop_ratio: number;
          max_single_table_column_drop_ratio: number;
          auto_deliver_and_publish: boolean;
          confirm_scope_change?: boolean;
          catalog_whitelist: string[];
        };
        if (body.sync_dim_index) {
          return jsonResponse(
            {
              code: 'DIM_INDEX_SOURCE_NOT_APPROVED',
              message: 'Dimension source not approved',
              request_id: 'req_dim_err',
            },
            422,
          );
        }
        if (batches.some((batch) => batch.status === 'succeeded') && !body.confirm_scope_change) {
          return jsonResponse({
            code: 'SCOPE_CONFIRMATION_REQUIRED', message: '范围变更需要核准', request_id: 'req_scope',
          }, 409);
        }
        Object.assign(config, {
          max_table_drop_ratio: body.max_table_drop_ratio,
          max_column_drop_ratio: body.max_column_drop_ratio,
          max_single_table_column_drop_ratio: body.max_single_table_column_drop_ratio,
          auto_deliver_and_publish: body.auto_deliver_and_publish,
        });
        config.max_deletions = body.max_deletions;
        config.catalog_whitelist = body.catalog_whitelist;
        config.scope_hash = 'hash_updated_9999';
        return okResponse('req_cfg', config, 'updated');
      }
      if (path === '/api/v1/builds/proj_dw/dtb-pull/trigger' && method === 'POST') {
        const created = {
          batch_id: 'dtb_poll_01',
          project_id: 'proj_dw',
          trigger_mode: 'manual',
          triggered_by_user_id: 'usr_maint',
          status: 'polling',
          current_stage: 'poll_tables',
          failure_stage: null,
          failure_category: null,
          error_code: null,
          error_message: null,
          catalog_whitelist: config.catalog_whitelist,
          include_lineage: true,
          scope_hash: config.scope_hash,
          scope_changed: true,
          deletion_inference_allowed: false,
          table_query_key: 'qk_tbl_resumable',
          ...emptyArtifacts(),
          snapshot_status: 'not_staged',
          build_status: 'not_triggered',
          deadline_at_utc: '2026-12-14T02:05:00Z',
          started_at_utc: '2026-12-14T02:00:00Z',
          finished_at_utc: null,
        };
        batches.unshift(created);
        return jsonResponse(
          { code: 'OK', message: 'triggered', request_id: 'req_trig', data: created },
          201,
        );
      }
      if (
        path === '/api/v1/builds/proj_dw/dtb-pull/batches/dtb_poll_01/resume' &&
        method === 'POST'
      ) {
        const target = batches.find((b) => b.batch_id === 'dtb_poll_01')!;
        target.status = 'succeeded';
        target.current_stage = 'completed';
        target.table_row_count = 16;
        target.table_expected_total = 16;
        target.table_pages_received = 1;
        target.table_pages_expected = 1;
        target.task_row_count = 10;
        target.changed_table_count = 1;
        target.changed_tables = ['hive.air_dw.routes'];
        target.manifest_sha256 = 'f'.repeat(64);
        target.table_artifact_sha256 = 'abc123def456';
        target.snapshot_status = 'staged_readonly';
        target.integrity_checks = integrityChecks(true);
        return okResponse('req_res', target, 'resumed');
      }
      if (path === '/api/v1/builds/proj_dw/dtb-pull/batches/dtb_poll_01/confirm-import' &&
          method === 'POST') {
        if (!delivered) {
          return jsonResponse({
            code: 'SNAPSHOT_NOT_DELIVERED', message: '尚未交付', request_id: 'req_import',
          }, 409);
        }
        const batch = batches[0];
        batch.snapshot_status = 'imported';
        Object.assign(config, { current_batch_id: batch.batch_id });
        batch.build_status = 'queued';
        batch.build_job_id = 'job_candidate';
        return okResponse('req_ok', batch, 'imported');
      }
      throw new Error(`Unexpected fetch: ${method} ${path}`);
    });

    vi.stubGlobal('fetch', fetchMock);
    render(<App />);
    return {
      user, config, batches, fetchMock,
      deliver: () => { delivered = true; },
      failReload: () => { failNextOverview = true; },
    };
  }

  it('shows only the delivered B_latest and its scope epoch', async () => {
    const { config, batches } = openPullPanel();
    Object.assign(config, { current_batch_id: 'dtb_live', scope_epoch: 7, auto_deliver_and_publish: true });
    batches.push({ ...batches[0], batch_id: 'dtb_live', status: 'succeeded', snapshot_status: 'imported' });
    expect(await screen.findByLabelText('当前在线 B_latest')).toHaveTextContent('dtb_live');
    expect(screen.getByLabelText('授权代次')).toHaveTextContent('7');
    expect(screen.getByText('已交付（B_latest）')).toBeVisible();
    expect(screen.queryByRole('button', { name: '人工核对并放行导入' })).toBeNull();
  });

  it('hides manual import during normal auto-delivery waiting and for circuit-breaker batches', async () => {
    const { config, batches } = openPullPanel();
    Object.assign(batches[0], {
      status: 'succeeded',
      snapshot_status: 'staged_readonly',
      manifest_sha256: 'e'.repeat(64),
      failure_stage: null,
      failure_category: null,
      error_code: null,
      error_message: null,
    });
    expect(await screen.findByText('只读暂存，等待自动交付')).toBeVisible();
    expect(screen.queryByRole('button', { name: '人工核对并放行导入' })).toBeNull();

    cleanup();
    const second = openPullPanel();
    second.config.auto_deliver_and_publish = false;
    Object.assign(second.batches[0], {
      status: 'succeeded',
      snapshot_status: 'staged_readonly',
      manifest_sha256: 'e'.repeat(64),
      failure_stage: 'verify_integrity',
      failure_category: 'circuit_breaker',
      error_code: 'CIRCUIT_BREAKER_TRIGGERED',
      error_message: 'tables=10->1',
    });
    expect(await screen.findByText('已触发熔断，暂停交付')).toBeVisible();
    expect(screen.getByText(/触发跌落比例熔断.*禁止手动放行/)).toBeVisible();
    expect(screen.queryByRole('button', { name: '人工核对并放行导入' })).toBeNull();
    void config;
  });

  it.each(['trigger', 'resume'])('distinguishes successful collection from a blocked delivery on %s', async action => {
    const { user, config, batches, fetchMock } = openPullPanel();
    Object.assign(config, { current_batch_id: 'dtb_live', timezone: 'Asia/Shanghai' });
    const trigger = await screen.findByTestId('btn-trigger-dtb-pull');
    if (action === 'resume') await user.click(trigger);
    const button = action === 'resume' ? await screen.findByTestId('btn-resume-dtb-batch-dtb_poll_01') : trigger;
    Object.assign(batches[0], {
      status: 'succeeded', snapshot_status: 'staged_readonly', failure_stage: 'verify_integrity',
      failure_category: 'circuit_breaker', error_code: 'CIRCUIT_BREAKER_TRIGGERED', error_message: 'private-value',
      table_fqns: ['hive.air_dw.routes'], table_row_count: 14,
      integrity_checks: { business_status_ok: true, attachment_complete: true, pagination_contiguous: true,
        total_count_matched: true, scope_authorized: true, snapshot_immutable_staged: true, total_columns: 12,
        circuit_breaker_reason: 'baseline=dtb_live tables=10->1 max_drop=0.1' },
    });
    fetchMock.mockResolvedValueOnce(okResponse('req_blocked', batches[0]));
    await user.click(button);
    expect(await screen.findByTestId('dtb-pull-banner')).toHaveTextContent(/熔断.*暂停交付/);
    expect(screen.getByText('拉取完整性').parentElement).toHaveTextContent('熔断');
    expect(screen.getByText('最近批次').parentElement).toHaveTextContent('采集完成，交付暂停');
    expect(screen.queryByText('拉取完成')).toBeNull();
    expect(screen.getByLabelText('当前在线 B_latest')).toHaveTextContent('dtb_live');
    expect(screen.getByText(/基准批次 dtb_live/)).toHaveTextContent('表数 10 → 1');
    expect(screen.getByText('快照规模').parentElement).toHaveTextContent('1 张表 · 12 列');
    expect(screen.getByText(/2026.*12.*15.*10:00.*Asia\/Shanghai/)).toBeVisible();
    expect(screen.queryByText(/private-value/)).toBeNull();
  });

  it('honors explicit denial of manual recovery in manual delivery mode', async () => {
    const { config, batches } = openPullPanel();
    config.auto_deliver_and_publish = false;
    Object.assign(batches[0], { status: 'succeeded', snapshot_status: 'staged_readonly',
      error_code: null, failure_category: null, manifest_sha256: 'f'.repeat(64), manual_recovery_allowed: false });
    expect(await screen.findByText('只读暂存，当前不可交付')).toBeVisible();
    expect(screen.queryByRole('button', { name: '人工核对并放行导入' })).toBeNull();
  });

  it('requires confirmation before terminating the selected batch', async () => {
    const { user, batches, fetchMock } = openPullPanel();
    Object.assign(batches[0], { status: 'needs_reconcile' });
    const start = await screen.findByTestId('btn-reconcile-dtb-batch-dtb_fail_old');
    await user.click(start);
    expect(screen.getByRole('dialog')).toHaveTextContent('dtb_fail_old');
    await user.keyboard('{Escape}');
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(false);
    await user.click(start);
    fetchMock.mockResolvedValueOnce(okResponse('req_end', { ...batches[0], status: 'failed' }));
    await user.click(screen.getByRole('button', { name: '确认终止' }));
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST');
    expect(writes).toHaveLength(1);
    expect(writes[0][0]).toMatch(/dtb_fail_old\/resume$/);
    expect(JSON.parse(String(writes[0][1]?.body))).toEqual({ reconcile_action: 'mark_failed_to_retry' });
  });

  it.each([
    ['pending_dispatch', false, '等待调度'], ['running', false, '正在构建'], ['failed', false, '构建失败'],
    ['published', false, '历史发布'], ['published', true, '当前生效发布'], ['superseded', false, '已被替代'],
    ['unchanged', true, '快照内容未变，复用发布'], ['paused', false, '构建已暂停'], ['queued', false, '构建已排队'],
  ] as const)('reports actual build %s, effective=%s independently of B_latest', async (status, current, label) => {
    const { config, batches } = openPullPanel();
    config.current_batch_id = 'dtb_fail_old';
    Object.assign(batches[0], {
      status: 'succeeded', snapshot_status: 'imported', build_job_id: 'job_event',
      build_task_id: ['superseded', 'pending_dispatch'].includes(status) ? null : 'job_actual',
      error_code: null, failure_stage: null, failure_category: null, error_message: null,
      build_status: status, build_is_current: current, build_release_id: status === 'published' || status === 'unchanged' ? 'a'.repeat(32) : null,
      build_error_code: status === 'failed' ? 'INDEX_FAILED' : null,
    });
    const card = await screen.findByTestId('dtb-batch-card-dtb_fail_old');
    expect(card).toHaveTextContent(label);
    expect(card).toHaveTextContent('构建事件 · job_event');
    if (batches[0].build_task_id) expect(card).toHaveTextContent('执行任务 · job_actual');
    else expect(card).not.toHaveTextContent('执行任务');
    if (current) expect(card).toHaveTextContent('当前生效发布');
    if (!current) expect(card).not.toHaveTextContent('当前生效发布');
    if (status === 'published' || status === 'unchanged') expect(card).toHaveTextContent('a'.repeat(32));
    if (status === 'failed') expect(card).toHaveTextContent('INDEX_FAILED');
  });

  it('treats omitted policy fields from legacy backends as unknown and refuses false save confirmation', async () => {
    const { user, config, fetchMock } = openPullPanel();
    delete config.max_table_drop_ratio;
    delete config.max_column_drop_ratio;
    delete config.max_single_table_column_drop_ratio;
    delete config.auto_deliver_and_publish;
    expect(await screen.findByText('自动交付并发布')).toBeVisible();
    expect(screen.getByText('自动交付并发布').parentElement).toHaveTextContent('未知');
    await user.click(screen.getByTestId('btn-edit-dtb-config'));
    fetchMock.mockResolvedValueOnce(okResponse('req_legacy', { ...config }, 'updated'));
    await user.click(screen.getByTestId('btn-save-dtb-config'));
    expect(await screen.findByTestId('dtb-pull-banner')).toHaveTextContent(/与草稿不一致/);
  });

  it.each(['ratio', 'delivery'])('protects unsaved %s changes on dismissal', async field => {
    const { user } = openPullPanel();
    await user.click(await screen.findByTestId('btn-edit-dtb-config'));
    if (field === 'ratio') await user.clear(screen.getByLabelText('表数跌落比例'));
    else await user.click(screen.getByRole('checkbox', { name: '自动交付并发布' }));
    await user.keyboard('{Escape}');
    expect(screen.getByRole('dialog', { name: '放弃未保存的更改？' })).toBeVisible();
  });

  it('validates all three ratios and saves manual delivery without writing online state', async () => {
    const { user, fetchMock } = openPullPanel();
    await user.click(await screen.findByTestId('btn-edit-dtb-config'));
    const ratios = screen.getAllByRole('spinbutton', { name: /跌落比例/ });
    expect(ratios).toHaveLength(3);
    expect(screen.getByText(/熔断后无法手动放行.*重新拉取/)).toBeVisible();
    for (const [i, field] of ratios.entries()) {
      expect(field).toHaveValue([0.1, 0.15, 0.5][i]);
      await user.clear(field);
      await user.type(field, '1.1');
      expect(field).toBeInvalid();
      await user.clear(field);
      await user.type(field, ['0', '0.23', '1'][i]);
      expect(field).toBeValid();
    }
    const auto = screen.getByRole('checkbox', { name: '自动交付并发布' });
    expect(auto).toBeChecked();
    await user.click(auto);
    await user.click(screen.getByTestId('btn-save-dtb-config'));
    expect(await screen.findByText('手动模式')).toBeVisible();
    const request = fetchMock.mock.calls.find(([, init]) => init?.method === 'PUT');
    const body = JSON.parse(String(request?.[1]?.body));
    expect(body).toMatchObject({ max_table_drop_ratio: 0, max_column_drop_ratio: 0.23,
      max_single_table_column_drop_ratio: 1, auto_deliver_and_publish: false });
    expect(body).not.toHaveProperty('current_batch_id');
    expect(body).not.toHaveProperty('scope_epoch');
    await user.click(screen.getByTestId('btn-edit-dtb-config'));
    expect(screen.getAllByRole('spinbutton', { name: /跌落比例/ })[0]).toHaveValue(0);
    expect(screen.getByRole('checkbox', { name: '自动交付并发布' })).not.toBeChecked();
  });

  it('refuses an overview from a different project before exposing any batches', async () => {
    const { config } = openPullPanel();
    config.project_id = 'proj_kb';
    expect(await screen.findByRole('alert')).toHaveTextContent(/所属项目/);
    expect(screen.queryByTestId('btn-trigger-dtb-pull')).toBeNull();
    expect(screen.queryByText('dtb_fail_old')).toBeNull();
  });

  it('blocks truncated snapshots and keeps private connection details out of the page', async () => {
    const { batches, config } = openPullPanel();
    config.pull_key_bound = false;
    Object.assign(batches[0], { failure_category: 'truncated_or_count_mismatch', error_message: config.gateway_base_url });
    const panel = await screen.findByTestId('dtb-pull-panel');
    expect(panel).not.toHaveTextContent(/internal.invalid|metadata_tables_v1/);
    expect(screen.getByText('拉取完整性').parentElement).toHaveTextContent('截断或总数不一致');
    expect(panel).toHaveTextContent(/截断.*禁止推断删表/);
    expect(screen.getByTestId('btn-trigger-dtb-pull')).toBeDisabled();
  });

  it('keeps the plan visible and discards edits on cancel, close and Escape', async () => {
    const { user } = openPullPanel();
    expect(await screen.findByText(/下次计划：2026-12-15T02:00:00Z/)).toBeVisible();
    expect(screen.queryByTestId('dtb-pull-config-form')).toBeNull();
    const edit = screen.getByTestId('btn-edit-dtb-config');
    for (const action of ['取消', '关闭弹窗', 'Escape']) {
      await user.click(edit);
      expect(screen.getByRole('dialog', { name: '定时拉取设置' })).toBeVisible();
      const cron = screen.getByTestId('input-dtb-cron');
      expect(cron).toHaveValue('0 2 * * *');
      await user.clear(cron);
      expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(false);
      if (action === 'Escape') await user.keyboard('{Escape}');
      else await user.click(screen.getByRole('button', { name: action }));
      expect(screen.getByRole('dialog', { name: '放弃未保存的更改？' })).toBeVisible();
      await user.click(screen.getByRole('button', { name: '继续编辑' }));
      expect(cron).toHaveValue('');
      await user.keyboard('{Escape}');
      await user.click(screen.getByRole('button', { name: '放弃更改' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(edit).toHaveFocus();
      expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true);
    }
  });

  it('clears prior scope batches on save and retries from page one after a failed reload', async () => {
    const { user, batches, failReload } = openPullPanel();
    for (let i = 1; i <= 5; i++) batches.push({ ...batches[0], batch_id: 'old_' + i });
    batches.push({ ...batches[0], batch_id: 'new_scope', scope_hash: 'hash_updated_9999' });
    await user.click(await screen.findByTestId('btn-dtb-next-page'));
    expect(await screen.findByTestId('dtb-batch-card-old_5')).toBeVisible();
    await user.click(screen.getByTestId('btn-edit-dtb-config'));
    await user.type(screen.getByTestId('input-dtb-whitelist'), ', hive.hotel_dw');
    failReload();
    await user.click(screen.getByTestId('btn-save-dtb-config'));
    expect(screen.queryByTestId('dtb-batch-card-old_5')).toBeNull();
    expect(await screen.findByText(/批次暂不可用/)).toBeVisible();
    expect(screen.getByText(/授权范围：hive.air_dw、hive.hotel_dw/)).toBeVisible();
    await user.click(screen.getByTestId('btn-refresh-dtb-overview'));
    expect(await screen.findByTestId('dtb-batch-card-new_scope')).toBeVisible();
    expect(screen.queryByTestId('btn-dtb-prev-page')).toBeNull();
  });

  it('requires explicit approval for a new baseline and preserves the deletion limit', async () => {
    const { user, batches, config } = openPullPanel();
    batches[0].status = 'succeeded';
    await user.click(await screen.findByTestId('btn-edit-dtb-config'));
    const whitelist = screen.getByTestId('input-dtb-whitelist');
    await user.type(whitelist, ', hive.hotel_dw');
    const save = screen.getByTestId('btn-save-dtb-config');
    await user.click(save);
    expect(await screen.findByRole('alert')).toHaveTextContent('SCOPE_CONFIRMATION_REQUIRED');
    expect(config.catalog_whitelist).toEqual(['hive.air_dw']);
    const approve = screen.getByRole('checkbox', { name: /重新建立全量基线/ });
    await user.click(approve);
    await user.type(whitelist, ', hive.rail_dw');
    expect(approve).not.toBeChecked();
    await user.click(approve);
    await user.click(save);
    await waitFor(() => expect(config.catalog_whitelist).toHaveLength(3));
    expect(config.max_deletions).toBe(2);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByRole('checkbox', { name: /重新建立全量基线/ })).toBeNull();
  });

  it('retires a stale snapshot after a conflict and reloads scope before allowing another import', async () => {
    const { user, batches, fetchMock, config } = openPullPanel();
    config.auto_deliver_and_publish = false;
    Object.assign(batches[0], { status: 'succeeded', snapshot_status: 'staged_readonly', manifest_sha256: 'f'.repeat(64),
      error_code: null, failure_category: null, failure_stage: null, error_message: null, manual_recovery_allowed: true });
    const confirm = await screen.findByRole('button', { name: '人工核对并放行导入' });
    config.scope_hash = 'new_scope';
    config.catalog_whitelist = ['hive.hotel_dw'];
    fetchMock.mockResolvedValueOnce(jsonResponse({ code: 'SNAPSHOT_STALE' }, 409));
    await user.click(confirm);
    expect(await screen.findByText(/授权范围：hive.hotel_dw/)).toBeVisible();
    expect(screen.getByTestId('dtb-pull-banner')).toHaveTextContent(/已过期/);
    expect(screen.queryByText('dtb_fail_old')).toBeNull();
    expect(confirm).not.toBeInTheDocument();
  });

  it.each([408, 503, 200])('rechecks uncertain PUT status %i without repeating the write', async status => {
    const { user, fetchMock, config } = openPullPanel();
    await user.click(await screen.findByTestId('btn-edit-dtb-config'));
    await user.type(screen.getByTestId('input-dtb-whitelist'), ', hive.hotel_dw');
    fetchMock.mockResolvedValueOnce(jsonResponse({ code: status === 200 ? 'OK' : 'TIMEOUT', data: config }, status));
    await user.click(screen.getByTestId('btn-save-dtb-config'));
    expect(await screen.findByTestId('dtb-pull-banner')).toHaveTextContent(/与草稿不一致.*hash_initial/);
    expect(screen.getByTestId('input-dtb-whitelist')).toHaveValue('hive.air_dw, hive.hotel_dw');
    expect(fetchMock.mock.calls.at(-1)?.[1]?.method).toBe('GET');
  });

  it.each(['all', 'except cron', 'except catalog', 'except lineage', 'except threshold', 'except delivery'])('reconciles a lost configuration response against persisted scope, match=%s', async match => {
    const matches = match === 'all';
    const { user, config, fetchMock, failReload } = openPullPanel();
    await user.click(await screen.findByTestId('btn-edit-dtb-config'));
    const cron = screen.getByTestId('input-dtb-cron');
    await user.clear(cron);
    await user.type(cron, '0 4 * * *');
    if (match !== 'except cron') config.cron_expr = '0 4 * * *';
    if (match === 'except catalog') config.catalog_whitelist = ['hive.hotel_dw'];
    if (match === 'except lineage') config.include_lineage = false;
    if (match === 'except threshold') Object.assign(config, { max_column_drop_ratio: 0.3 });
    if (match === 'except delivery') Object.assign(config, { auto_deliver_and_publish: false });
    fetchMock.mockRejectedValueOnce(new TypeError('network'));
    failReload();
    await user.click(screen.getByTestId('btn-save-dtb-config'));
    expect(await screen.findByTestId('dtb-pull-banner')).toHaveTextContent(/未能确认/);
    expect(screen.getByTestId('btn-save-dtb-config')).toBeDisabled();
    expect(cron).toHaveValue('0 4 * * *');
    await user.click(screen.getByRole('button', { name: '重新核对保存结果' }));
    expect(screen.getByTestId('dtb-pull-banner')).toHaveTextContent(matches ? /回读确认/ : /与草稿不一致/);
    if (!matches) {
      expect(cron).toHaveValue('0 4 * * *');
      expect(screen.getByTestId('input-dtb-whitelist')).toHaveValue('hive.air_dw');
      expect(screen.getByTestId('btn-save-dtb-config')).toBeEnabled();
    }
    expect(fetchMock.mock.calls.filter(([,init]) => init?.method === 'PUT')).toHaveLength(1);
  });

  it('keeps a staged snapshot retryable until delivery and distinguishes queued builds from activation', async () => {
    const { user, config, batches, deliver } = openPullPanel();
    config.auto_deliver_and_publish = false;
    Object.assign(batches[0], {
      status: 'succeeded',
      snapshot_status: 'staged_readonly',
      manifest_sha256: 'a'.repeat(64),
      failure_stage: null,
      failure_category: null,
      error_code: null,
      error_message: null,
    });
    await user.click(await screen.findByTestId('btn-trigger-dtb-pull'));
    await user.click(await screen.findByTestId('btn-resume-dtb-batch-dtb_poll_01'));
    const confirm = await screen.findByRole('button', { name: '人工核对并放行导入' });
    expect(screen.getByText('hive.air_dw.routes')).toBeInTheDocument();
    expect(screen.getByText(/清单 SHA-256 .*fff/)).toHaveTextContent('f'.repeat(64));
    await user.click(confirm);
    expect(await screen.findByRole('alert')).toHaveTextContent('SNAPSHOT_NOT_DELIVERED');
    expect(screen.queryByText(/候选构建已排队/)).toBeNull();
    deliver();
    await user.click(await screen.findByRole('button', { name: '人工核对并放行导入' }));
    await waitFor(() => expect(screen.getByLabelText('当前在线 B_latest')).toHaveTextContent('dtb_poll_01'));
    expect(screen.queryByText('已自动交付（B_latest）')).toBeNull();
    expect(await screen.findByText(/构建事件 · job_candidate/)).toBeVisible();
    expect(screen.queryByText(/构建已排队/)).toBeNull();
    expect(screen.getByText(/生效版本请查看/)).toBeInTheDocument();
    expect(confirm).not.toBeInTheDocument();
  });

  it('blocks unapproved sources, pending scopes and rejected deletion batches', async () => {
    const { config, batches, user } = openPullPanel();
    config.scope_approval_required = true;
    Object.assign(batches[0], {
      failure_category: 'deletion_limit_exceeded',
      deletion_candidates: ['hive.air_dw.old_a', 'hive.air_dw.old_b', 'hive.air_dw.old_c'],
    });
    expect(await screen.findByTestId('btn-trigger-dtb-pull')).toBeDisabled();
    expect(screen.getByText(/已暂停交付/)).toBeInTheDocument();
    await user.click(screen.getByText('删除候选（3）'));
    expect(screen.getByText('hive.air_dw.old_c')).toBeVisible();
    expect(screen.queryByRole('button', { name: '人工核对并放行导入' })).toBeNull();
    await user.click(screen.getByTestId('btn-edit-dtb-config'));
    expect(screen.getByTestId('checkbox-dtb-dim-index')).toBeDisabled();
    expect(screen.getByTestId('btn-save-dtb-config')).toBeDisabled();
  });

  it(
    'saves authorized scope config, triggers manual pull, resumes mid-poll batch, and restricts knowledge_only project',
    async () => {
      const { user, config } = openPullPanel();
      config.approved_dim_index_sources = ['approved_source'];
      expect(await screen.findByTestId('dtb-pull-panel')).toBeInTheDocument();
      expect(screen.getByTestId('dtb-pull-key-status')).toHaveTextContent('Service Pull Key 已绑定');
      expect(screen.getByTestId('dtb-batch-error-dtb_fail_old')).toHaveTextContent('auth_error');

      await user.click(screen.getByTestId('btn-edit-dtb-config'));
      // The approved source can be revoked between loading and saving.
      await user.click(screen.getByTestId('checkbox-dtb-dim-index'));
      await user.selectOptions(screen.getByTestId('input-dtb-dim-source'), 'approved_source');
      await user.click(screen.getByTestId('btn-save-dtb-config'));
      expect(await screen.findByTestId('dtb-pull-banner')).toHaveTextContent(
        'DIM_INDEX_SOURCE_NOT_APPROVED',
      );

      // Save valid whitelist
      await user.click(screen.getByTestId('checkbox-dtb-dim-index'));
      await user.clear(screen.getByTestId('input-dtb-whitelist'));
      await user.type(screen.getByTestId('input-dtb-whitelist'), 'hive.air_dw, hive.hotel_dw');
      await user.click(screen.getByTestId('btn-save-dtb-config'));
      expect(await screen.findByTestId('dtb-pull-banner')).toHaveTextContent('hash_updated');

      // Trigger pull -> stops in polling -> resume completes
      await user.click(screen.getByTestId('btn-trigger-dtb-pull'));
      expect(await screen.findByTestId('dtb-batch-status-dtb_poll_01')).toHaveTextContent('轮询中');
      expect(screen.getByText('最近批次').parentElement).toHaveTextContent('dtb_poll_01');
      expect(screen.getByText('拉取完整性').parentElement).toHaveTextContent('未知');
      await user.click(screen.getByTestId('btn-resume-dtb-batch-dtb_poll_01'));
      await waitFor(() => {
        expect(screen.getByTestId('dtb-batch-status-dtb_poll_01')).toHaveTextContent('拉取完成');
        expect(screen.getByText('完整')).toBeVisible();
      });

      // Switch to knowledge_only project -> redirects off warehouse-only subview & disables dtb-pull
      await user.click(screen.getByTestId('header-project-context'));
      await user.click(await screen.findByTestId('project-option-proj_kb'));
      await waitFor(() => {
        expect(screen.queryByTestId('dtb-pull-panel')).not.toBeInTheDocument();
      });
      expect(screen.queryByTestId('subview-disabled-dtb-pull')).toBeNull();
      expect(screen.queryByText(/DTB 定时拉取|快照差异|B-C 语义对齐|数仓与血缘/)).toBeNull();
    },
    15000,
  );
});
