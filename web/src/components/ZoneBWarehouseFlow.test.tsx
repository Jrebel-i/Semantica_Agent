import { cleanup, render, screen, waitFor } from '@testing-library/react';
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
  storage_backend: 'legacy',
  project_id: 'proj_dw',
  name: '数仓甲',
  description: '',
  type: 'warehouse',
  status: 'active',
  b_table_count: 3,
  default_dialect: 'Doris',
  dtb_pull_configured: true,
  git_repo_url: '',
  members_version: 1,
  neo4j_db: 'neo4j_proj_dw',
  milvus_collection: 'col_proj_dw',
  provision_state: { graph_db: 'done', vector_collection: 'done' },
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

describe('ZoneBWarehouseFlow', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it(
    'browses multi-catalog tables, copies FQN, inspects unknown partitions/diffs/policy, and resets on knowledge_only switch',
    async () => {
      const user = userEvent.setup();
      const writeText = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined);

      const treePayload = {
        project_id: 'proj_dw',
        batch_id: 'dtb_batch_2',
        snapshot_at_utc: '2026-12-14T10:15:00Z',
        total_tables: 2,
        queryable_count: 1,
        lineage_only_count: 1,
        personal_key_required: false,
        catalogs: [
          {
            catalog_name: 'hive',
            database_count: 1,
            table_count: 1,
            databases: [
              {
                database_name: 'air_dw',
                table_count: 1,
                tables: [
                  {
                    table_fqn: 'hive.air_dw.orders',
                    catalog_name: 'hive',
                    database_name: 'air_dw',
                    table_name: 'orders',
                    table_layer: 'DWD',
                    table_comment: 'Hive 订单表',
                    query_policy: 'queryable',
                    column_count: 2,
                    partition_count: 1,
                    unknown_seq_count: 1,
                    diff_count: 1,
                    diagnostic_count: 1,
                    b1_sha256: 'abc123',
                  },
                ],
              },
            ],
          },
          {
            catalog_name: 'doris',
            database_count: 1,
            table_count: 1,
            databases: [
              {
                database_name: 'air_dw',
                table_count: 1,
                tables: [
                  {
                    table_fqn: 'doris.air_dw.orders',
                    catalog_name: 'doris',
                    database_name: 'air_dw',
                    table_name: 'orders',
                    table_layer: 'ADS',
                    table_comment: 'Doris 仅血缘订单表',
                    query_policy: 'lineage_only',
                    column_count: 1,
                    partition_count: 0,
                    unknown_seq_count: 0,
                    diff_count: 0,
                    diagnostic_count: 1,
                    b1_sha256: 'def456',
                  },
                ],
              },
            ],
          },
        ],
      };

      const detailsByFqn: Record<string, Record<string, unknown>> = {
        'hive.air_dw.orders': {
          project_id: 'proj_dw',
          batch_id: 'dtb_batch_2',
          previous_batch_id: 'dtb_batch_1',
          catalog_name: 'hive',
          database_name: 'air_dw',
          table_name: 'orders',
          table_fqn: 'hive.air_dw.orders',
          table_layer: 'DWD',
          table_comment: 'Hive 订单表',
          output_task_id: '7001',
          query_policy: 'queryable',
          policy_reason: 'Authorized within project whitelist',
          policy_evidence: ['scope:authorized_whitelist', 'layer:DWD'],
          columns: [
            {
              column_name: 'dt',
              data_type: 'STRING',
              seq_no: 10001,
              is_nullable: false,
              is_partition: true,
              partition_status: 'partition',
              comment: '分区日期',
              comment_source: 'column_comment',
              column_comment: '分区日期',
              column_business_comment: '',
            },
            {
              column_name: 'unmapped_col',
              data_type: 'STRING',
              seq_no: null,
              is_nullable: true,
              is_partition: false,
              partition_status: 'unknown',
              comment: '业务注释回退',
              comment_source: 'column_business_comment',
              column_comment: '',
              column_business_comment: '业务注释回退',
            },
          ],
          partition_columns: ['dt'],
          unknown_seq_columns: ['unmapped_col'],
          grain_candidates: ['order_id'],
          field_diffs: [
            {
              column_name: 'amount',
              diff_kind: 'type_changed',
              before: { data_type: 'INT' },
              after: { data_type: 'BIGINT' },
            },
          ],
          diagnostics: [
            {
              code: 'PARTITION_UNKNOWN_FROM_SEQ',
              severity: 'warning',
              message: "Column 'unmapped_col' has missing seq_no; marked 'unknown'",
            },
          ],
          cross_table_candidates: [],
          b1_file_path: 'b_zone/hive/air_dw/orders.ossie.yaml',
          b1_ossie_yaml: 'layer: zone_b_b1\ntable_fqn: hive.air_dw.orders\n',
          b1_sha256: 'abc1234567890000',
          schema_core_hash: 'core12345678',
          schema_meta_hash: 'meta12345678',
          personal_key_required: false,
          sampling_requires_personal_key: true,
          created_at_utc: '2026-12-14T10:15:00Z',
        },
        'doris.air_dw.orders': {
          project_id: 'proj_dw',
          batch_id: 'dtb_batch_2',
          previous_batch_id: null,
          catalog_name: 'doris',
          database_name: 'air_dw',
          table_name: 'orders',
          table_fqn: 'doris.air_dw.orders',
          table_layer: 'ADS',
          table_comment: 'Doris 仅血缘订单表',
          output_task_id: null,
          query_policy: 'lineage_only',
          policy_reason: 'Explicit policy restricts table to lineage_only',
          policy_evidence: ['policy:explicit_lineage_only'],
          columns: [
            {
              column_name: 'order_cnt',
              data_type: 'BIGINT',
              seq_no: 1,
              is_nullable: true,
              is_partition: false,
              partition_status: 'non_partition',
              comment: '订单量',
              comment_source: 'column_comment',
              column_comment: '订单量',
              column_business_comment: '',
            },
          ],
          partition_columns: [],
          unknown_seq_columns: [],
          grain_candidates: [],
          field_diffs: [],
          diagnostics: [],
          cross_table_candidates: [],
          b1_file_path: 'b_zone/doris/air_dw/orders.ossie.yaml',
          b1_ossie_yaml: 'layer: zone_b_b1\ntable_fqn: doris.air_dw.orders\n',
          b1_sha256: 'def4567890000',
          schema_core_hash: 'core87654321',
          schema_meta_hash: 'meta87654321',
          personal_key_required: false,
          sampling_requires_personal_key: true,
          created_at_utc: '2026-12-14T10:15:00Z',
        },
      };

      const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input.toString();
        if (url.includes('/zone-b/catalog-tree')) {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'r1',
            data: treePayload,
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

      const { rerender } = render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} />);

      await waitFor(() => {
        expect(screen.getByTestId('zone-b-detail-fqn')).toHaveTextContent('hive.air_dw.orders');
      });
      expect(screen.getByTestId('zone-b-field-diffs')).toHaveTextContent('type_changed');
      expect(screen.getByTestId('zone-b-diagnostics')).toHaveTextContent('PARTITION_UNKNOWN_FROM_SEQ');
      expect(screen.getByTestId('zone-b-b1-yaml')).toHaveTextContent('layer: zone_b_b1');

      await user.click(screen.getByTestId('btn-copy-table-fqn'));
      expect(writeText).toHaveBeenCalledWith('hive.air_dw.orders');
      expect(screen.getByTestId('btn-copy-table-fqn')).toHaveTextContent('已复制三段表名');

      // Switch to cross-catalog same-name table `doris.air_dw.orders`
      await user.click(screen.getByTestId('zone-b-table-doris.air_dw.orders'));
      await waitFor(() => {
        expect(screen.getByTestId('zone-b-detail-fqn')).toHaveTextContent('doris.air_dw.orders');
      });
      expect(screen.getByTestId('zone-b-detail-policy')).toHaveTextContent('lineage_only');

      await user.click(screen.getByTestId('tab-zone-b-sample'));
      expect(screen.getByTestId('zone-b-sample-tab')).toHaveTextContent('lineage_only');

      // Switching to knowledge_only clears Zone B table detail immediately
      rerender(<ZoneBWarehousePanel project={KNOWLEDGE_PROJECT} />);
      expect(screen.getByTestId('knowledge-only-restricted')).toBeInTheDocument();
      expect(screen.queryByTestId('zone-b-detail-fqn')).not.toBeInTheDocument();
    },
    15000,
  );
});
