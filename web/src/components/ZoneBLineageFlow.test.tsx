import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { components } from '../api/schema.generated';
import { ZoneBWarehousePanel } from './ZoneBWarehousePanel';

type ProjectItem = components['schemas']['ProjectItem'];

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const WAREHOUSE_PROJECT: ProjectItem = {
  storage_backend: 'postgresql',
  project_id: 'proj_dw',
  name: '数仓甲',
  description: '',
  type: 'warehouse',
  status: 'active',
  b_table_count: 2,
  default_dialect: 'Doris',
  dtb_pull_configured: true,
  git_repo_url: '',
  members_version: 1,
  provision_state: { postgresql: 'done' },
  created_at_utc: '2026-12-14T10:00:00Z',
  updated_at_utc: '2026-12-14T10:00:00Z',
};

const KNOWLEDGE_PROJECT: ProjectItem = {
  ...WAREHOUSE_PROJECT,
  project_id: 'proj_kb',
  name: '纯知识乙',
  type: 'knowledge_only',
  b_table_count: 0,
  dtb_pull_configured: false,
};

describe('ZoneBLineageFlow', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  function setup() {
    const user = userEvent.setup();

    const treePayload = {
      project_id: 'proj_dw',
      batch_id: 'dtb_b37',
      snapshot_at_utc: '2026-12-15T00:10:00Z',
      total_tables: 2,
      queryable_count: 2,
      lineage_only_count: 0,
      personal_key_required: false,
      catalogs: [
        {
          catalog_name: 'hive',
          database_count: 1,
          table_count: 2,
          databases: [
            {
              database_name: 'air_dws',
              table_count: 2,
              tables: [
                {
                  table_fqn: 'hive.air_dws.sales_summary',
                  catalog_name: 'hive',
                  database_name: 'air_dws',
                  table_name: 'sales_summary',
                  table_layer: 'DWS',
                  table_comment: '汇总表',
                  query_policy: 'queryable',
                  column_count: 1,
                  partition_count: 0,
                  unknown_seq_count: 0,
                  diff_count: 0,
                  diagnostic_count: 0,
                  b1_sha256: 'hash_sales',
                },
                {
                  table_fqn: 'hive.air_dws.raw_orders',
                  catalog_name: 'hive',
                  database_name: 'air_dws',
                  table_name: 'raw_orders',
                  table_layer: 'ODS',
                  table_comment: '上游表',
                  query_policy: 'queryable',
                  column_count: 1,
                  partition_count: 0,
                  unknown_seq_count: 0,
                  diff_count: 0,
                  diagnostic_count: 0,
                  b1_sha256: 'hash_raw',
                },
              ],
            },
          ],
        },
      ],
    };

    const detailsByFqn: Record<string, Record<string, unknown>> = {
      'hive.air_dws.sales_summary': {
        project_id: 'proj_dw',
        batch_id: 'dtb_b37',
        previous_batch_id: null,
        catalog_name: 'hive',
        database_name: 'air_dws',
        table_name: 'sales_summary',
        table_fqn: 'hive.air_dws.sales_summary',
        table_layer: 'DWS',
        table_comment: '汇总表',
        output_task_id: 't_101',
        query_policy: 'queryable',
        policy_reason: 'Authorized',
        policy_evidence: ['scope:authorized_whitelist'],
        columns: [
          {
            column_name: 'total_amt',
            data_type: 'DOUBLE',
            seq_no: 1,
            is_nullable: false,
            is_partition: false,
            partition_status: 'non_partition',
            comment: '汇总金额',
            comment_source: 'column_comment',
            column_comment: '汇总金额',
            column_business_comment: '',
          },
        ],
        partition_columns: [],
        unknown_seq_columns: [],
        grain_candidates: [],
        field_diffs: [],
        diagnostics: [],
        cross_table_candidates: [],
        b1_file_path: 'b_zone/hive/air_dws/sales_summary.ossie.yaml',
        b1_ossie_yaml: 'layer: zone_b_b1\n',
        b1_sha256: 'hash_sales',
        schema_core_hash: 'core_sales',
        schema_meta_hash: 'meta_sales',
        lineage_collected: true,
        personal_key_required: false,
        sampling_requires_personal_key: true,
        created_at_utc: '2026-12-15T00:10:00Z',
      },
      'hive.air_dws.raw_orders': {
        project_id: 'proj_dw',
        batch_id: 'dtb_b37',
        previous_batch_id: null,
        catalog_name: 'hive',
        database_name: 'air_dws',
        table_name: 'raw_orders',
        table_fqn: 'hive.air_dws.raw_orders',
        table_layer: 'ODS',
        table_comment: '上游表',
        output_task_id: null,
        query_policy: 'queryable',
        policy_reason: 'Authorized',
        policy_evidence: ['scope:authorized_whitelist'],
        columns: [
          {
            column_name: 'raw_amt',
            data_type: 'DOUBLE',
            seq_no: 1,
            is_nullable: false,
            is_partition: false,
            partition_status: 'non_partition',
            comment: '原始金额',
            comment_source: 'column_comment',
            column_comment: '原始金额',
            column_business_comment: '',
          },
        ],
        partition_columns: [],
        unknown_seq_columns: [],
        grain_candidates: [],
        field_diffs: [],
        diagnostics: [],
        cross_table_candidates: [],
        b1_file_path: 'b_zone/hive/air_dws/raw_orders.ossie.yaml',
        b1_ossie_yaml: 'layer: zone_b_b1\n',
        b1_sha256: 'hash_raw',
        schema_core_hash: 'core_raw',
        schema_meta_hash: 'meta_raw',
        lineage_collected: true,
        personal_key_required: false,
        sampling_requires_personal_key: true,
        created_at_utc: '2026-12-15T00:10:00Z',
      },
    };

    const lineageRequests: string[] = [];

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/zone-b/catalog-tree')) {
        return jsonResponse({ code: 'OK', message: 'success', request_id: 'r1', data: treePayload });
      }
      if (url.includes('/lineage-graph')) {
        lineageRequests.push(url);
        return jsonResponse({
          code: 'OK',
          message: 'success',
          request_id: 'r_lin',
          data: {
            project_id: 'proj_dw',
            batch_id: 'dtb_b37',
            root_table_fqn: url.includes('.raw_orders/') ? 'hive.air_dws.raw_orders' : 'hive.air_dws.sales_summary',
            root_column: new URL(url, location.origin).searchParams.get('column_name'),
            direction: new URL(url, location.origin).searchParams.get('direction'),
            hops: Number(new URL(url, location.origin).searchParams.get('hops')),
            lineage_collected: true,
            has_cycle: true,
            cycles: [['hive.air_dws.sales_summary', 'hive.air_dws.sales_summary']],
            lineage_hash: 'linhash1234567890',
            etl_ast_hash: 'asthash1234567890',
            raw_static_hash: 'rawhash1234567890',
            nodes: [
              {
                node_id: 'hive.air_dws.sales_summary::total_amt',
                display_name: 'hive.air_dws.sales_summary.total_amt',
                table_fqn: 'hive.air_dws.sales_summary',
                raw_ref: 'hive.air_dws.sales_summary',
                column_name: 'total_amt',
                table_layer: 'DWS',
                query_policy: 'queryable',
                hop_distance: 0,
                jump_status: 'resolved',
                jump_allowed: true,
                jump_warning: null,
              },
              {
                node_id: 'hive.air_dws.raw_orders::raw_amt',
                display_name: 'hive.air_dws.raw_orders.raw_amt',
                table_fqn: 'hive.air_dws.raw_orders',
                raw_ref: 'hive.air_dws.raw_orders',
                column_name: 'raw_amt',
                table_layer: 'ODS',
                query_policy: 'queryable',
                hop_distance: 1,
                jump_status: 'resolved',
                jump_allowed: true,
                jump_warning: null,
              },
              {
                node_id: 'raw::air_dw.orders',
                display_name: 'air_dw.orders',
                table_fqn: null,
                raw_ref: 'air_dw.orders',
                column_name: null,
                table_layer: '',
                query_policy: 'unknown',
                hop_distance: 1,
                jump_status: 'ambiguous',
                jump_allowed: false,
                jump_warning: 'Reference air_dw.orders is ambiguous across hive and doris catalogs',
              },
            ],
            edges: [
              {
                edge_id: 'ed_1',
                source_node_id: 'hive.air_dws.raw_orders::raw_amt',
                target_node_id: 'hive.air_dws.sales_summary::total_amt',
                edge_level: 'column',
                evidence_source: 'sql_column_inferred',
                source_raw_ref: 'hive.air_dws.raw_orders',
                source_table_fqn: 'hive.air_dws.raw_orders',
                source_column: 'raw_amt',
                target_raw_ref: 'hive.air_dws.sales_summary',
                target_table_fqn: 'hive.air_dws.sales_summary',
                target_column: 'total_amt',
                expression_redacted: 'SUM(r.raw_amt)',
                parse_status: 'parsed',
                resolution_warning: null,
                task_identity_key: 'dtb::proj_dw::air_dws::t_101::v1',
                statement_index: 1,
                is_cycle_edge: false,
                proves_join_key_uniqueness: false,
                proves_synonym_field: false,
                proves_online_join: false,
              },
            ],
            tasks: [
              {
                task_identity_key: 'dtb::proj_dw::air_dws::t_101::v1',
                source_system: 'dtb',
                source_project_name: 'air_dws',
                task_id: 't_101',
                version_id: '1',
                task_name: 'build_sales_summary',
                task_type: 'shell',
                dialect: 'spark',
                parse_status: 'partial',
                output_table_raw: 'hive.air_dws.sales_summary',
                output_table_fqn: 'hive.air_dws.sales_summary',
                upstream_task_ids: [],
                resolved_variables: {},
                unresolved_variables: ['${RUNTIME_ENV}'],
                temp_views: {},
                raw_static_hash: 'rawhash123',
                etl_ast_hash: 'asthash123',
                modified_time_raw: '2026-12-15T00:00:00Z',
                schedule_cron: null,
                b3_redacted_sql: "SELECT r.raw_amt FROM hive.air_dws.raw_orders r WHERE pwd='<REDACTED:abcd1234>'",
                diagnostics: [],
              },
            ],
            b3_statements: [
              {
                task_identity_key: 'dtb::proj_dw::air_dws::t_101::v1',
                task_id: 't_101',
                version_id: '1',
                task_name: 'build_sales_summary',
                source_system: 'dtb',
                source_project_name: 'air_dws',
                statement_index: 1,
                start_line: 3,
                end_line: 6,
                dialect: 'spark',
                extractor: 'shell_livy',
                parse_status: 'parsed',
                target_raw_ref: 'hive.air_dws.sales_summary',
                source_raw_refs: ['hive.air_dws.raw_orders'],
                macros: ['${RUNTIME_ENV}'],
                filter_predicates: ["pwd='<REDACTED:abcd1234>'"],
                join_conditions: [],
                ast_hash: 'asthash123',
                can_prove_synonym: false,
                can_prove_online_join: false,
                redacted_sql: "INSERT OVERWRITE TABLE hive.air_dws.sales_summary SELECT SUM(r.raw_amt) AS total_amt FROM hive.air_dws.raw_orders r WHERE pwd='<REDACTED:abcd1234>'",
              },
            ],
            diagnostics: [
              {
                code: 'UNRESOLVED_VARIABLE',
                severity: 'warning',
                message: 'Variable ${RUNTIME_ENV} kept unresolved without execution',
              },
            ],
            b2_lineage_json: '{}',
            b3_etl_sql: '',
            join_proof_disclaimer: 'B2/B3 血缘不能证明在线 JOIN 键唯一或同义字段。',
            personal_key_required: false,
          },
        });
      }
      if (url.includes('/zone-b/tables/')) {
        const rawFqn = decodeURIComponent(url.split('/zone-b/tables/')[1].split('?')[0]);
        const detail = detailsByFqn[rawFqn];
        return detail
          ? jsonResponse({ code: 'OK', message: 'success', request_id: 'r2', data: detail })
          : jsonResponse({ code: 'ZONE_B_TABLE_NOT_FOUND', message: 'missing', request_id: 'r3' }, 404);
      }
      return jsonResponse({ code: 'NOT_FOUND', message: url }, 404);
    });
    vi.stubGlobal('fetch', fetchMock);

    const mounted = render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} />);
    return { ...mounted, user, fetchMock, detailsByFqn, lineageRequests, treePayload };
  }

  const jump = 'btn-lineage-jump-hive.air_dws.raw_orders';
  async function pendingJump() {
    const { user, fetchMock, detailsByFqn } = setup();
    await user.click(await screen.findByTestId('btn-trace-col-total_amt'));
    const button = await screen.findByTestId(jump);
    let finish!: (r: Response) => void;
    fetchMock.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    await user.click(button);
    return { user, fetchMock, finish: () => act(async () => finish(jsonResponse({ code: 'OK', data: detailsByFqn['hive.air_dws.raw_orders'] }))) };
  }

  it('wipes the warehouse on a lineage 403 even while a target detail is in flight', async () => {
    const { user, fetchMock, finish } = await pendingJump();
    fetchMock.mockResolvedValueOnce(jsonResponse({ code: 'IAM_PERMISSION_DENIED', message: '已撤权' }, 403));
    await user.click(screen.getByTestId('btn-refresh-lineage'));
    expect(await screen.findByRole('alert')).toHaveTextContent('IAM_PERMISSION_DENIED');
    await finish();
    expect(screen.queryByTestId('zone-b-catalog-tree')).toBeNull();
    expect(screen.queryByTestId('zone-b-detail-fqn')).toBeNull();
    expect(screen.queryByText(/dtb_b37|sales_summary|raw_orders/)).toBeNull();
  });

  it.each(['direction', 'hops', 'column', 'refresh'])('drops the pending jump after changing %s', async control => {
    const { user, finish } = await pendingJump();
    if (control === 'refresh') await user.click(screen.getByTestId('btn-refresh-lineage'));
    else await user.selectOptions(screen.getByTestId('select-lineage-' + control),
      control === 'direction' ? 'downstream' : control === 'hops' ? '4' : '');
    await finish();
    expect(screen.getByTestId('zone-b-detail-fqn')).toHaveTextContent('sales_summary');
    expect(screen.queryByText('返回上一步血缘')).toBeNull();
  });

  it('clears previous lineage hops and selected columns on a new batch', async () => {
    const { user, treePayload, detailsByFqn } = setup();
    await user.click(await screen.findByTestId('btn-trace-col-total_amt'));
    await user.click(await screen.findByTestId(jump));
    expect(await screen.findByText('返回上一步血缘')).toBeVisible();
    treePayload.batch_id = 'dtb_b38';
    detailsByFqn['hive.air_dws.raw_orders'].batch_id = 'dtb_b38';
    await user.click(screen.getByTestId('btn-refresh-zone-b'));
    expect(await screen.findByText(/目录批次.*dtb_b38/)).toBeVisible();
    expect(screen.queryByText('返回上一步血缘')).toBeNull();
    expect(await screen.findByTestId('btn-trace-col-raw_amt')).not.toHaveFocus();
  });

  it('returns one hop at a time with the original controls, column and jump focus', async () => {
    const { user } = setup();
    await user.click(await screen.findByTestId('btn-trace-col-total_amt'));
    await user.selectOptions(screen.getByTestId('select-lineage-hops'), '4');
    await user.selectOptions(screen.getByTestId('select-lineage-direction'), 'both');
    await user.click(await screen.findByTestId(jump));
    expect(await screen.findByTestId('btn-trace-col-raw_amt')).toHaveFocus();
    await user.click(screen.getByTestId('tab-zone-b-lineage'));
    expect(screen.getByTestId('select-lineage-column')).toHaveValue('raw_amt');
    const reverse = 'btn-lineage-jump-hive.air_dws.sales_summary';
    await user.click(await screen.findByTestId(reverse));
    expect(await screen.findByTestId('btn-trace-col-total_amt')).toHaveFocus();
    await user.click(screen.getByText('返回上一步血缘'));
    expect(await screen.findByTestId(reverse)).toHaveFocus();
    await user.click(screen.getByText('返回上一步血缘'));
    expect(await screen.findByTestId(jump)).toHaveFocus();
    expect(screen.getByTestId('select-lineage-direction')).toHaveValue('both');
    expect(screen.getByTestId('select-lineage-hops')).toHaveValue('4');
    expect(screen.getByTestId('select-lineage-column')).toHaveValue('total_amt');
    expect(screen.queryByText('返回上一步血缘')).toBeNull();
  });

  it('traces column upstream to redacted B3 SQL, shows cycle & ambiguity warnings, jumps safely, and clears on knowledge_only switch', async () => {
    const { user, rerender, detailsByFqn, lineageRequests } = setup();
    await waitFor(() => {
      expect(screen.getByTestId('zone-b-detail-fqn')).toHaveTextContent('hive.air_dws.sales_summary');
    });

    // Click column trace button in B1 table -> switches to lineage tab & queries column_name=total_amt
    await user.click(screen.getByTestId('btn-trace-col-total_amt'));

    await waitFor(() => {
      expect(screen.getByTestId('zone-b-b3-sql')).toHaveTextContent('<REDACTED:abcd1234>');
    });
    expect(lineageRequests.some((u) => u.includes('column_name=total_amt'))).toBe(true);
    expect(screen.getByTestId('zone-b-lineage-cycle-banner')).toHaveTextContent('检测到循环依赖');
    expect(screen.getByTestId('zone-b-lineage-diagnostics')).toHaveTextContent('UNRESOLVED_VARIABLE');

    // Ambiguous reference keeps raw ref + warning without jump button
    expect(screen.getByTestId('zone-b-lineage-nodes')).toHaveTextContent('air_dw.orders');
    expect(screen.getByTestId('zone-b-lineage-nodes')).toHaveTextContent('保留原引用 · 禁止跳转');
    expect(screen.queryByTestId('btn-lineage-jump-air_dw.orders')).not.toBeInTheDocument();

    expect(screen.getByTestId('zone-b-lineage-disclaimer')).toHaveTextContent(/加工血缘.*表关联证明/);
    const target = detailsByFqn['hive.air_dws.raw_orders'];
    const columns = target.columns;
    target.columns = [];
    await user.click(screen.getByTestId('btn-lineage-jump-hive.air_dws.raw_orders'));
    expect(await screen.findByRole('alert')).toHaveTextContent(/字段/);
    expect(screen.getByTestId('zone-b-detail-fqn')).toHaveTextContent('hive.air_dws.sales_summary');
    target.columns = columns;
    // Safe resolved upstream FQN jump switches table detail cleanly
    await user.click(screen.getByTestId('btn-lineage-jump-hive.air_dws.raw_orders'));
    await waitFor(() => {
      expect(screen.getByTestId('zone-b-detail-fqn')).toHaveTextContent('hive.air_dws.raw_orders');
    });

    // Switching to knowledge_only project clears Zone B UI immediately
    rerender(<ZoneBWarehousePanel project={KNOWLEDGE_PROJECT} />);
    expect(screen.getByTestId('knowledge-only-restricted')).toBeInTheDocument();
    expect(screen.queryByTestId('zone-b-lineage-tab')).not.toBeInTheDocument();
  }, 15000);
});
