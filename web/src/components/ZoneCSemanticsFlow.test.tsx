import { cleanup, render, screen, waitFor } from '@testing-library/react';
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

function sessionOk() {
  return jsonResponse({
    code: 'OK',
    message: 'success',
    request_id: 'req_sess',
    data: {
      session_id: 'sess_1',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_admin',
        username: 'ops-admin',
        display_name: '运维管理员',
        auth_method: 'password',
        status: 'active',
        role_id: 'admin',
        role_name: '平台管理员',
        permissions: [
          'ask:chat',
          'knowledge:assets',
          'builds:manage',
          'retrieval:debug',
          'distill:manage',
          'eval:manage',
          'governance:users',
          'admin:platform',
          'settings:personal',
        ],
      },
      personal_llm_bound: false,
      personal_dtb_bound: false,
    },
  });
}

describe('ZoneCSemanticsFlow integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('supports empty tree, deep-link atomic jump, Android bindings, Form<->YAML round-trip with error retention, and L03 hiding', async () => {
    const user = userEvent.setup();
    window.history.pushState(
      {},
      '',
      '/p/proj_dw/knowledge/semantics?tab=metrics&entity_ref=metric:air__refund_ticket_ratio',
    );

    const projects = [
      {
        project_id: 'proj_dw',
        name: '航线数仓',
        description: '',
        type: 'warehouse',
        default_dialect: 'Doris',
        git_repo_url: '',
        dtb_pull_configured: true,
        neo4j_db: 'sda_proj_dw',
        milvus_collection: 'sda_proj_dw_chunks',
        status: 'active',
        provision_state: { graph_db: 'done', vector_collection: 'done' },
        last_error: null,
        git_head: 'abc1234',
        b_table_count: 5,
        members_version: 1,
        created_at_utc: '2026-12-14T00:00:00Z',
        updated_at_utc: '2026-12-14T00:00:00Z',
        archived_at_utc: null,
      },
      {
        project_id: 'proj_kb',
        name: '纯知识空间',
        description: '',
        type: 'knowledge_only',
        default_dialect: null,
        git_repo_url: '',
        dtb_pull_configured: false,
        neo4j_db: 'sda_proj_kb',
        milvus_collection: 'sda_proj_kb_chunks',
        status: 'active',
        provision_state: { graph_db: 'done', vector_collection: 'done' },
        last_error: null,
        git_head: null,
        b_table_count: 0,
        members_version: 1,
        created_at_utc: '2026-12-14T00:00:00Z',
        updated_at_utc: '2026-12-14T00:00:00Z',
        archived_at_utc: null,
      },
    ];

    const entityDetails: Record<string, Record<string, unknown>> = {
      'metric:air__refund_ticket_ratio': {
        entity_ref: 'metric:air__refund_ticket_ratio',
        entity_kind: 'metric',
        sub_type: 'derived',
        display_name: '当期退票张数率',
        description: '当期退票张数除以出票张数。',
        file_path: 'semantic/air.yaml',
        layer: 'semantic',
        origin: 'manual',
        binding_status: 'bound',
        structured_payload: {
          ref: 'metric:air__refund_ticket_ratio',
          scope: 'derived',
          depends_on_metrics: ['metric:air__refund_ticket_cnt', 'metric:air__raw_issue_ticket_cnt'],
          expression: {
            sql: 'ROUND(100.0 * AGG(sales.refund_ticket_cnt) / NULLIF(AGG(sales.raw_issue_ticket_cnt), 0), 2)',
          },
          evidence_refs: ['example:air/refund#s2'],
        },
        yaml_content: 'ref: metric:air__refund_ticket_ratio\n',
        source_file_yaml:
          'layer: semantic\ntemplate_version: 2\nmetrics:\n  - ref: metric:air__refund_ticket_ratio\n',
        bindings: [],
        dependency_links: [
          {
            entity_ref: 'metric:air__refund_ticket_cnt',
            entity_kind: 'metric',
            display_name: '当期退票张数',
            scope: 'dataset',
            dataset: 'sales',
            file_path: 'semantic/air.yaml',
            binding_status: 'bound',
          },
          {
            entity_ref: 'metric:air__raw_issue_ticket_cnt',
            entity_kind: 'metric',
            display_name: '原始出票张数',
            scope: 'dataset',
            dataset: 'sales',
            file_path: 'semantic/air.yaml',
            binding_status: 'bound',
          },
        ],
        reverse_references: [],
        commit_sha: 'abc1234',
      },
      'metric:air__refund_ticket_cnt': {
        entity_ref: 'metric:air__refund_ticket_cnt',
        entity_kind: 'metric',
        sub_type: 'dataset',
        display_name: '当期退票张数',
        description: '按退票日汇总退票张数。',
        file_path: 'semantic/air.yaml',
        layer: 'semantic',
        origin: 'manual',
        binding_status: 'bound',
        structured_payload: {
          ref: 'metric:air__refund_ticket_cnt',
          scope: 'dataset',
          dataset: 'sales',
          expression: { sql: 'SUM(refunded)' },
          required_filters: ['day_num BETWEEN :start_day AND :end_day'],
          metric_variants: [{ name: '常规退票', sql: 'SUM(refunded)' }],
        },
        yaml_content: 'ref: metric:air__refund_ticket_cnt\n',
        source_file_yaml: 'layer: semantic\ntemplate_version: 2\nmetrics: []\n',
        bindings: [],
        dependency_links: [],
        reverse_references: [],
        commit_sha: 'abc1234',
      },
      'concept:channel__android_native_client': {
        entity_ref: 'concept:channel__android_native_client',
        entity_kind: 'concept',
        sub_type: 'ValueType',
        display_name: '安卓原生客户端',
        description: '仅统计安卓原生客户端交易。',
        file_path: 'ontology/air.yaml',
        layer: 'ontology',
        origin: 'manual',
        binding_status: 'bound',
        structured_payload: {
          ref: 'concept:channel__android_native_client',
          concept_type: 'ValueType',
          extends: 'String',
          boundary_notes: ['不包含小程序与 H5'],
        },
        yaml_content: 'ref: concept:channel__android_native_client\n',
        source_file_yaml: 'layer: ontology\ntemplate_version: 3\nconcepts: []\n',
        bindings: [
          {
            binding_ref: 'binding:air__sales_android',
            concept_ref: 'concept:channel__android_native_client',
            dataset: 'sales',
            table_ref: 'hive.air_dw.dws_air_ticket_sales_1d',
            field: 'os_type',
            column: 'os_type',
            filter_predicate: "os_type = 'android'",
            composite_keys: [],
            file_path: 'mappings/air.mapping.yaml',
          },
          {
            binding_ref: 'binding:air__terminal_android',
            concept_ref: 'concept:channel__android_native_client',
            dataset: 'terminals',
            table_ref: 'hive.air_dw.dim_client_terminal',
            field: 'os',
            column: 'os_platform_code',
            filter_predicate: "os = 'android'",
            composite_keys: [],
            file_path: 'mappings/air.mapping.yaml',
          },
        ],
        dependency_links: [],
        reverse_references: [],
        commit_sha: 'abc1234',
      },
    };

    const drafts: unknown[] = [];

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();

        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(sessionOk());
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_p',
              data: { items: projects, total: 2 },
            }),
          );
        }
        if (url.includes('/warehouse-overview')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_w',
              data: {
                project_id: 'proj_dw',
                project_type: 'warehouse',
                default_dialect: 'Doris',
                neo4j_db: 'sda_proj_dw',
                milvus_collection: 'sda_proj_dw_chunks',
                dtb_pull_configured: true,
                b_table_count: 5,
                git_head: 'abc1234',
              },
            }),
          );
        }
        if (url.includes('/zone-c/files')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_files',
              data: {
                project_id: url.includes('/proj_kb/') ? 'proj_kb' : 'proj_dw',
                project_type: url.includes('/proj_kb/') ? 'knowledge_only' : 'warehouse',
                current_head: null,
                folders: [],
                items: { items: [], total: 0, page: 1, page_size: 8, total_pages: 1 },
                selected_file: null,
                drafts,
              },
            }),
          );
        }
        if (url.includes('/zone-c/entities')) {
          const parsed = new URL(url, 'http://localhost');
          const ref = parsed.searchParams.get('entity_ref');
          const kind = parsed.searchParams.get('entity_kind');
          const isKb = url.includes('/proj_kb/');
          const listItems = isKb
            ? []
            : kind === 'metric'
              ? [
                  {
                    entity_id: 'e1',
                    project_id: 'proj_dw',
                    entity_ref: 'metric:air__refund_ticket_ratio',
                    entity_kind: 'metric',
                    sub_type: 'derived',
                    display_name: '当期退票张数率',
                    description: '退票率',
                    file_path: 'semantic/air.yaml',
                    layer: 'semantic',
                    origin: 'manual',
                    binding_status: 'bound',
                    commit_sha: 'abc1234',
                    updated_at_utc: '2026-12-14T00:00:00Z',
                  },
                ]
              : [
                  {
                    entity_id: 'e2',
                    project_id: 'proj_dw',
                    entity_ref: 'concept:channel__android_native_client',
                    entity_kind: 'concept',
                    sub_type: 'ValueType',
                    display_name: '安卓原生客户端',
                    description: '安卓端',
                    file_path: 'ontology/air.yaml',
                    layer: 'ontology',
                    origin: 'manual',
                    binding_status: 'bound',
                    commit_sha: 'abc1234',
                    updated_at_utc: '2026-12-14T00:00:00Z',
                  },
                ];

          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_ent',
              data: {
                project_id: isKb ? 'proj_kb' : 'proj_dw',
                project_type: isKb ? 'knowledge_only' : 'warehouse',
                items: { items: listItems, total: listItems.length, page: 1, page_size: 6, total_pages: 1 },
                selected_entity: ref && !isKb ? (entityDetails[ref] ?? null) : null,
                mapping_summary: isKb ? null : { datasets: [], bindings: [], joins: [] },
              },
            }),
          );
        }
        if (url.includes('/zone-c/validate') && method === 'POST') {
          const body = JSON.parse(String(init?.body ?? '{}')) as {
            yaml_content?: string | null;
            structured_doc?: Record<string, unknown> | null;
          };
          if (body.yaml_content?.includes('bad_unknown_key')) {
            return Promise.resolve(
              jsonResponse({
                code: 'OK',
                message: 'success',
                request_id: 'req_val_bad',
                data: {
                  valid: false,
                  layer: 'ontology',
                  template_version: 3,
                  issues: [
                    {
                      path: 'bad_unknown_key',
                      code: 'SEMANTIC_UNKNOWN_FIELD',
                      message: 'Additional properties are not allowed',
                    },
                  ],
                  normalized_yaml: body.yaml_content,
                  structured_doc: null,
                },
              }),
            );
          }
          if (body.structured_doc) {
            return Promise.resolve(
              jsonResponse({
                code: 'OK',
                message: 'success',
                request_id: 'req_val_form',
                data: {
                  valid: true,
                  layer: 'semantic',
                  template_version: 2,
                  issues: [],
                  normalized_yaml: 'layer: semantic\ntemplate_version: 2\nmetrics: []\n',
                  structured_doc: body.structured_doc,
                },
              }),
            );
          }
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_val_ok',
              data: {
                valid: true,
                layer: 'semantic',
                template_version: 2,
                issues: [],
                normalized_yaml: body.yaml_content ?? '',
                structured_doc: {
                  layer: 'semantic',
                  template_version: 2,
                  metrics: [
                    {
                      ref: 'metric:air__refund_ticket_ratio',
                      display_name: '当期退票张数率',
                      description: '退票率',
                      origin: 'manual',
                      approval_policy: 'manual_required',
                      scope: 'derived',
                      depends_on_metrics: ['metric:air__refund_ticket_cnt'],
                      expression: { sql: 'ROUND(\n  AGG(sales.refund_ticket_cnt),\n  2\n)' },
                    },
                  ],
                },
              },
            }),
          );
        }
        if (url.includes('/zone-c/drafts') && method === 'POST') {
          const d = {
            draft_id: 'drf_1',
            proposal_id: 'prop_ui_1',
            revision: 1,
            project_id: 'proj_dw',
            file_path: 'semantic/air.yaml',
            operation: 'update',
            layer: 'semantic',
            template_version: 2,
            base_commit: 'abc1234',
            yaml_content: 'layer: semantic',
            content_sha256: 'sha1',
            diff_text: '+ edited',
            status: 'pending_review',
            source: 'manual',
            batch_manifest_sha256: null,
            review_items: [],
            stripped_legacy_states: [],
            commit_message: null,
            created_at_utc: '2026-12-14T00:00:00Z',
            updated_at_utc: '2026-12-14T00:00:00Z',
          };
          drafts.push(d);
          return Promise.resolve(jsonResponse({ code: 'OK', message: 'success', request_id: 'req_d', data: d }, 201));
        }
        if (url.includes('/zone-c/import-legacy') && method === 'POST') {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_leg',
              data: {
                project_id: 'proj_dw',
                project_type: 'warehouse',
                created_drafts: [],
                skipped_unchanged_paths: [],
                skipped_duplicate_paths: [],
                review_items: [
                  {
                    target_ref: 'concept:air__legacy_ticket',
                    category: 'missing_identify_by',
                    reason: 'Missing identify_by',
                  },
                ],
                stripped_legacy_states: ['concept:air__legacy_ticket.approved=True'],
                batch_manifest_sha256: 'man1',
              },
            }),
          );
        }
        return Promise.resolve(
          jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_other',
            data: { status: 'ready', app_version: '0.1.0', git_sha: 'abc', build_id: '0.1.0+abc', migration_head: '0010_zone_c_semantics' },
          }),
        );
      }),
    );

    render(<App />);

    // Deep-link rendered derived metric & clickable dependency links
    await waitFor(() => {
      expect(screen.getByTestId('detail-dependency-links')).toBeInTheDocument();
    });
    expect(screen.getByTestId('dep-link-metric:air__refund_ticket_cnt')).toBeInTheDocument();
    expect(screen.getByTestId('dep-link-metric:air__raw_issue_ticket_cnt')).toBeInTheDocument();

    // Jump to atomic metric
    await user.click(screen.getByTestId('dep-link-metric:air__refund_ticket_cnt'));
    await waitFor(() => {
      expect(screen.getByTestId('detail-metric-sql')).toHaveTextContent('SUM(refunded)');
    });

    // Switch to Concepts tab and inspect Android concept's 2 bindings
    await user.click(screen.getByTestId('tab-zone-c-concepts'));
    await waitFor(() => {
      expect(screen.getByTestId('entity-row-concept:channel__android_native_client')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('entity-row-concept:channel__android_native_client'));
    await waitFor(() => {
      expect(screen.getByTestId('concept-binding-sales')).toBeInTheDocument();
    });
    expect(screen.getByTestId('concept-binding-terminals')).toBeInTheDocument();

    // Open Form <-> YAML editor, enter invalid YAML, assert draft NOT cleared and error shown
    await user.click(screen.getByTestId('btn-open-zone-c-editor'));
    await waitFor(() => {
      expect(screen.getByTestId('zone-c-editor-modal')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('btn-mode-yaml'));
    const yamlArea = screen.getByTestId('textarea-draft-yaml') as HTMLTextAreaElement;
    await user.clear(yamlArea);
    await user.type(yamlArea, 'bad_unknown_key: 1');
    await user.click(screen.getByTestId('btn-mode-form'));
    await waitFor(() => {
      expect(screen.getByTestId('zone-c-validation-result')).toHaveTextContent('SEMANTIC_UNKNOWN_FIELD');
    });
    expect((screen.getByTestId('textarea-draft-yaml') as HTMLTextAreaElement).value).toContain(
      'bad_unknown_key',
    );

    // Fix YAML with multiline formula, convert to Form & save pending_review draft
    await user.clear(yamlArea);
    await user.click(yamlArea);
    await user.paste('layer: semantic\ntemplate_version: 2\nmetrics: []');
    await user.click(screen.getByTestId('btn-mode-form'));
    await waitFor(() => {
      expect((screen.getByTestId('input-form-sql') as HTMLTextAreaElement).value).toContain('\n');
    });
    await user.click(screen.getByTestId('btn-save-draft'));
    await waitFor(() => {
      expect(screen.getByTestId('zone-c-saved-draft-banner')).toHaveTextContent('未审稿无 Git 提交');
    });
    await user.click(screen.getByRole('button', { name: '关闭' }));

    // Contracts & empty tree tab
    await user.click(screen.getByTestId('tab-zone-c-contracts'));
    await waitFor(() => {
      expect(screen.getByTestId('zone-c-empty-tree')).toBeInTheDocument();
    });

    // Legacy dual-template import modal
    await user.click(screen.getByTestId('btn-open-legacy-import'));
    await user.click(screen.getByTestId('btn-fill-legacy-sample'));
    await user.click(screen.getByTestId('btn-submit-legacy-import'));
    await waitFor(() => {
      expect(screen.getByTestId('legacy-review-items')).toHaveTextContent('missing_identify_by');
    });
    await user.click(screen.getByRole('button', { name: '关闭' }));

    // Switch to pure-knowledge project -> mapping tab hidden (L03)
    await user.click(screen.getByTestId('header-project-context'));
    await user.click(screen.getByTestId('project-option-proj_kb'));
    await waitFor(() => {
      expect(screen.queryByTestId('tab-zone-c-mapping')).not.toBeInTheDocument();
    });
  }, 15000);
});
