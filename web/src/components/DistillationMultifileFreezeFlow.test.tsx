import { previewResponse, decisionResponse, openSource } from '../test/reviewFixtures';
import { projectFixture } from '../test/projectFixtures';
import preview from '../test/adp-preview.json';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type {
  DistillationProposalDetail,
  DistillationRevisionDetail,
} from '../lib/distillationApi';
import { DistillationReviewPanel } from './DistillationReviewPanel';

const WAREHOUSE_PROJECT = projectFixture({
  project_id: 'proj_air', name: '航旅数仓', type: 'warehouse',
  description: 'Air semantic', b_table_count: 2, default_dialect: 'Doris',
}, '2026-12-14T10:00:00Z');

const KNOWLEDGE_PROJECT = projectFixture({
  project_id: 'proj_kb', name: '纯知识工程', type: 'knowledge_only',
  description: 'KB only', default_dialect: null,
}, '2026-12-14T10:00:00Z');

function makeJsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function makeMultifileDetail(opts: {
  revision: number;
  conflictStatus: 'open' | 'resolved';
  conflictRationale: string;
  pendingStatus: 'UNRESOLVED' | 'RESOLVED';
  rationale: string;
  title?: string;
}): DistillationProposalDetail {
  const blockingCount =
    (opts.conflictStatus === 'open' || !opts.conflictRationale ? 1 : 0) +
    (opts.pendingStatus === 'RESOLVED' ? 0 : 1);

  return {
    synthesis_blocked: false,
    alignment_generated: false,
    semantic_diff_status: 'empty',
    proposal_id: 'prop_air_multi',
    project_id: 'proj_air',
    source: 'conversation',
    status: 'pending_review',
    current_revision: opts.revision,
    title: opts.title ?? '跨层净售票额多文件修订',
    summary: '同步概念、映射与语义指标口径',
    linked_draft_id: null,
    manifest_sha256: `manifest_${'a'.repeat(55)}`,
    manifest_version: 'v1',
    base_c_commit: 'c_head_001',
    base_commits: {
      'ontology/air.ontology.yaml': 'c_head_001',
      'mappings/air_order.mapping.yaml': 'c_head_001',
      'semantic_models/air_order.semantic_model.yaml': 'c_head_001',
    },
    a_snapshot_ref: 'doc_air@v2',
    b_snapshot_ref: 'conn_1@snap_1',
    config_version: 1,
    evidence_sha256: `ev_${opts.revision}_${'b'.repeat(58)}`,
    file_count: 3,
    file_paths: ['ontology/air.ontology.yaml', 'mappings/air_order.mapping.yaml', 'semantic_models/air_order.semantic_model.yaml'],
    affected_metrics: ['metric:air__net_sales_amt', 'metric:air__refund_ticket_ratio'],
    unresolved_ambiguities_count: 0,
    open_conflicts_count: opts.conflictStatus === 'open' || !opts.conflictRationale ? 1 : 0,
    unresolved_pending_count: opts.pendingStatus === 'RESOLVED' ? 0 : 1,
    blocking_count: blockingCount,
    created_by_user_id: 'usr_admin',
    created_by_username: 'ops-admin',
    approved_revision: null,
    approved_by_username: null,
    approved_at: null,
    rejected_revision: null,
    rejected_by_username: null,
    rejected_reason: null,
    rejected_at: null,
    created_at: '2026-12-14T10:00:00Z',
    updated_at: '2026-12-14T10:00:00Z',
    evidence_refs: ['doc_air@v2#L10-L24'],
    evidence_items: [
      {
        doc_id: 'doc_air',
        version_id: 'v2',
        start_line: 10,
        end_line: 24,
        scope: '财务月报',
        effective_from: '2026-01-01',
        excerpt: '净售票额剔除退票与机场建设费',
        source_type: 'manual_doc',
      },
    ],
    conflicts: [
      {
        conflict_id: 'cnf_refund',
        target_ref: 'metric:air__net_sales_amt',
        scope: '财务月报',
        effective_window: '2026-Q4',
        side_a: {
          source_ref: 'doc_finance',
          version_id: 'v3',
          lines: 'L12-L18',
          claim: '剔除退票费与机场税',
          scope: '财务月报',
          effective_window: '2026-Q4',
        },
        side_b: {
          source_ref: 'doc_ops',
          version_id: 'v1',
          lines: 'L4-L8',
          claim: '仅剔除退票本金',
          scope: '运营日报',
          effective_window: '2026-Q4',
        },
        status: opts.conflictStatus,
        resolution_rationale: opts.conflictRationale,
      },
    ],
    pending_items: [
      {
        item_id: 'pnd_sql_check',
        target_ref: 'metric:air__net_sales_amt',
        description: '核对 sales.net_ticket_amt 字段是否已含改签差价',
        status: opts.pendingStatus,
        resolution_note: opts.pendingStatus === 'RESOLVED' ? '已查数仓血缘确认包含' : '',
      },
    ],
    impact_summary: {
      affected_metrics: ['metric:air__net_sales_amt', 'metric:air__refund_ticket_ratio'],
      affected_entities: ['concept:air__net_sales_amt'],
      unedited_checked_files: ['semantic_models/refund.semantic_model.yaml'],
      reverse_dependencies: [
        {
          file_path: 'semantic_models/refund.semantic_model.yaml',
          ref: 'metric:air__refund_ticket_ratio',
          relation: 'derived_metric_depends_on',
        },
      ],
    },
    decision_rationale: opts.rationale,
    field_pairs: [],
    ambiguous_candidates: [],
    clarifications: {},
    files: [
      {
        file_path: 'ontology/air.ontology.yaml',
        operation: 'update',
        layer: 'ontology',
        template_version: 1,
        base_commit: 'c_head_001',
        yaml_content: preview.files_summary[1].normalized_yaml,
        structured_doc: preview.files_summary[1].structured_doc,
        content_sha256: 'sha_ont_1',
        diff_text: '- display_name: 旧净售票额\n+ display_name: 净售票额',
      },
      {
        file_path: 'mappings/air_order.mapping.yaml',
        operation: 'update',
        layer: 'mapping',
        template_version: 1,
        base_commit: 'c_head_001',
        yaml_content: preview.files_summary[0].normalized_yaml,
        structured_doc: preview.files_summary[0].structured_doc,
        content_sha256: 'sha_map_1',
        diff_text: '+ binding: sales.net_ticket_amt',
      },
      {
        file_path: 'semantic_models/air_order.semantic_model.yaml',
        operation: 'update',
        layer: 'semantic',
        template_version: 1,
        base_commit: 'c_head_001',
        yaml_content: preview.files_summary[2].normalized_yaml,
        structured_doc: preview.files_summary[2].structured_doc,
        content_sha256: 'sha_sem_1',
        diff_text: '+ metric: air__net_sales_amt',
      },
    ],
    revisions: [
      {
        revision_id: 'drev_1',
        revision: 1,
        manifest_sha256: `manifest_${'a'.repeat(55)}`,
        manifest_version: 'v1',
        base_c_commit: 'c_head_001',
        base_commits: { 'ontology/air.ontology.yaml': 'c_head_001' },
        evidence_sha256: `ev_1_${'b'.repeat(58)}`,
        summary_note: 'initial',
        edited_by_user_id: 'usr_admin',
        edited_by_username: 'ops-admin',
        created_at: '2026-12-14T10:00:00Z',
      },
      ...(opts.revision >= 2
        ? [
            {
              revision_id: 'drev_2',
              revision: 2,
              manifest_sha256: `manifest_${'a'.repeat(55)}`,
              manifest_version: 'v1',
              base_c_commit: 'c_head_001',
              base_commits: { 'ontology/air.ontology.yaml': 'c_head_001' },
              evidence_sha256: `ev_2_${'b'.repeat(58)}`,
              summary_note: 'resolved conflict and pending item',
              edited_by_user_id: 'usr_admin',
              edited_by_username: 'ops-admin',
              created_at: '2026-12-14T10:02:00Z',
            },
          ]
        : []),
    ],
    decisions: [],
  };
}

describe('DistillationMultifileFreezeFlow (#77)', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  async function openReview(initialRevision: 1 | 2) {
    let revision: number = initialRevision;
    let conflictStatus: 'open' | 'resolved' = initialRevision === 1 ? 'open' : 'resolved';
    let conflictRationale = initialRevision === 1 ? '' : '采纳财务月报全税费扣减口径';
    let pendingStatus: 'UNRESOLVED' | 'RESOLVED' = initialRevision === 1 ? 'UNRESOLVED' : 'RESOLVED';
    let rationale = initialRevision === 1 ? '' : '已与财务与数仓负责人双签确认';
    let simulateStaleConflict = initialRevision === 1;

    let approved=false;
    const currentDetail = () =>
      makeMultifileDetail({
        revision,
        conflictStatus,
        conflictRationale,
        pendingStatus,
        rationale,
      });

    const baseRev1 = makeMultifileDetail({
      revision: 1,
      conflictStatus: 'open',
      conflictRationale: '',
      pendingStatus: 'UNRESOLVED',
      rationale: '',
    });
    const rev1Frozen: DistillationRevisionDetail = {
      revision_id: 'drev_1',
      proposal_id: baseRev1.proposal_id,
      project_id: baseRev1.project_id,
      source: baseRev1.source,
      semantic_diff_status: 'empty',
      revision: 1,
      manifest_sha256: baseRev1.manifest_sha256,
      manifest_version: 'v1',
      base_c_commit: baseRev1.base_c_commit ?? null,
      base_commits: baseRev1.base_commits,
      a_snapshot_ref: baseRev1.a_snapshot_ref ?? null,
      b_snapshot_ref: baseRev1.b_snapshot_ref ?? null,
      config_version: baseRev1.config_version ?? null,
      evidence_sha256: baseRev1.evidence_sha256 ?? '',
      evidence_refs: baseRev1.evidence_refs ?? [],
      evidence_items: baseRev1.evidence_items ?? [],
      pending_items: baseRev1.pending_items ?? [],
      conflicts: baseRev1.conflicts ?? [],
      impact_summary: baseRev1.impact_summary ?? {},
      field_pairs: baseRev1.field_pairs ?? [],
      ambiguous_candidates: baseRev1.ambiguous_candidates ?? [],
      clarifications: baseRev1.clarifications ?? {},
      decision_rationale: '',
      files: baseRev1.files,
      summary_note: 'initial',
      edited_by_user_id: 'usr_admin',
      edited_by_username: 'ops-admin',
      created_at: '2026-12-14T10:00:00Z',
    };

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = init?.method ?? 'GET';

      if (url.includes('/inbox')) {
        const d = currentDetail();
        const stage = d.blocking_count ? 'conflict' : 'approval';
        const items = approved || url.includes('/proj_kb/') ? [] : [{
          work_key: `proposal:${d.proposal_id}`, proposal_id: d.proposal_id, case_id: null,
          source_channels: [d.source], title: d.title, status: d.status, priority: 'P2', stage,
          next_action: d.blocking_count ? 'resolve_conflict' : 'review_proposal', requires_action: true,
        }];
        const counts = { actionable_total: items.length, by_stage: { [stage]: items.length }, by_source: {} };
        return makeJsonResponse({ code: 'OK', request_id: 'req_inbox', data: url.endsWith('/summary') ? counts : {
          ...counts, items, total: items.length, matched_total: items.length, snapshot_total: items.length,
          page: 1, page_size: 20, total_pages: 1, snapshot_id: 'frozen',
        } });
      }
      if (url.includes('/api/v1/distillation/proj_air/items?') || url.endsWith('/items')) {
        const d = currentDetail();
        return makeJsonResponse({
          ok: true,
          code: 'OK',
          data: {
            items: [
              {
                proposal_id: d.proposal_id,
                project_id: d.project_id,
                source: d.source,
                status: d.status,
                current_revision: d.current_revision,
                title: d.title,
                summary: d.summary,
                manifest_sha256: d.manifest_sha256,
                file_count: d.file_count,
                file_paths: d.file_paths,
                affected_metrics: d.affected_metrics,
                unresolved_ambiguities_count: 0,
                blocking_count: d.blocking_count,
                created_by_username: d.created_by_username,
                approved_revision: null,
                created_at: d.created_at,
                updated_at: d.updated_at,
              },
            ],
          },
          request_id: 'req_list',
        });
      }

      if (url.endsWith('/revisions/1') && method === 'GET') {
        return makeJsonResponse({ ok: true, code: 'OK', data: rev1Frozen, request_id: 'req_rev1' });
      }

      if (url.endsWith('/items/prop_air_multi') && method === 'GET') {
        return makeJsonResponse({ok:true,code:'OK',data:approved?{...currentDetail(),status:'approved',approved_revision:revision,approved_by_username:'ops-admin',approved_at:'2026-12-14T10:05:00Z'}:currentDetail(),request_id:'req_det'});
      }

      if (url.endsWith('/draft') && method === 'PATCH') {
        if (simulateStaleConflict) {
          simulateStaleConflict = false;
          return makeJsonResponse(
            { ok: false, code: 'REVISION_CONFLICT', message: 'rev mismatch', request_id: 'req_409' },
            409,
          );
        }
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        revision = 2;
        if (Array.isArray(body.conflicts) && body.conflicts.length > 0) {
          const c = body.conflicts[0] as Record<string, unknown>;
          conflictStatus = (c.status as 'open' | 'resolved') ?? 'open';
          conflictRationale = String(c.resolution_rationale ?? '');
        }
        if (Array.isArray(body.pending_items) && body.pending_items.length > 0) {
          const p = body.pending_items[0] as Record<string, unknown>;
          pendingStatus = (p.status as 'UNRESOLVED' | 'RESOLVED') ?? 'UNRESOLVED';
        }
        if (typeof body.decision_rationale === 'string') {
          rationale = body.decision_rationale;
        }
        return makeJsonResponse({ ok: true, code: 'OK', data: currentDetail(), request_id: 'req_patch' });
      }

      if(url.endsWith('/preview')) return previewResponse(init);
      if(url.endsWith('/batch-decision') && method==='POST'){approved=true;return decisionResponse('prop_air_multi');}

      return makeJsonResponse({ ok: false, code: 'NOT_FOUND', message: url, request_id: 'req_404' }, 404);
    });

    vi.stubGlobal('fetch', fetchMock);
    const user = userEvent.setup();

    const { rerender } = render(
      <DistillationReviewPanel project={WAREHOUSE_PROJECT} subView="all" />,
    );

    await user.click(await screen.findByTestId('distill-item-prop_air_multi'));
    const overview = await screen.findByRole('region', { name: '提案概览' });
    return { user, overview, rerender, fetchMock };
  }

  it('多文件切换和 409 重载保留草稿，裁决冲突及核验项后可审阅新修订', async () => {
    const { user, overview } = await openReview(1);
    expect(screen.getAllByLabelText('文件视图')).toHaveLength(3);
    expect(screen.getByTestId('distill-item-prop_air_multi')).toHaveTextContent('待裁决');
    expect(screen.getByTestId('select-conflict-status-cnf_refund')).toHaveValue('open');
    expect(screen.getByTestId('select-pending-status-pnd_sql_check')).toHaveValue('UNRESOLVED');

    // Client-side blocker prevents approve with open conflict & unresolved pending item
    expect(screen.getByTestId('btn-distill-approve')).toBeDisabled();
    expect(overview).toHaveTextContent('证据冲突');

    const yamlEditor=openSource('mappings/air_order.mapping.yaml');
    fireEvent.change(yamlEditor,{target:{value:(yamlEditor as HTMLTextAreaElement).value+'\n# local unsaved map edit'}});
    fireEvent.click(screen.getAllByText('完整正文')[0]);
    fireEvent.click(screen.getAllByText('源码差异')[0]);
    expect((screen.getByTestId('textarea-distill-yaml') as HTMLTextAreaElement).value).toContain(
      '# local unsaved map edit',
    );

    // 409 REVISION_CONFLICT preserves draft buffer & shows reload button
    await user.click(screen.getByTestId('btn-distill-save-draft'));
    await waitFor(() => {
      expect(screen.getByTestId('btn-reload-latest-revision')).toBeInTheDocument();
    });
    expect((screen.getByTestId('textarea-distill-yaml') as HTMLTextAreaElement).value).toContain(
      '# local unsaved map edit',
    );

    // Reload the current revision before saving the inline conflict and pending item decisions.
    fireEvent.click(screen.getByTestId('btn-reload-latest-revision'));
    await screen.findByTestId('input-conflict-rationale-cnf_refund');
    expect((openSource('mappings/air_order.mapping.yaml') as HTMLTextAreaElement).value).toContain('# local unsaved map edit');
    fireEvent.change(screen.getByTestId('input-conflict-rationale-cnf_refund'),{target:{value:'采纳财务月报全税费扣减口径'}});
    await user.selectOptions(screen.getByTestId('select-conflict-status-cnf_refund'), 'resolved');
    await user.selectOptions(screen.getByTestId('select-pending-status-pnd_sql_check'), 'RESOLVED');
    fireEvent.change(screen.getByTestId('input-pending-note-pnd_sql_check'),{target:{value:'SQL 已核验'}});
    fireEvent.click(screen.getByText('更多依据'));
    fireEvent.change(screen.getByTestId('input-evidence-rationale'),{target:{value:'已与财务与数仓负责人双签确认'}});
    await user.click(screen.getByText('保存裁决草稿'));

    await waitFor(() => {
      expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 2');
    });

    fireEvent.click(screen.getByText('影响范围与下游依赖'));
    expect(screen.getByTestId('review-tab-panel-impact')).toHaveTextContent('semantic_models/refund.semantic_model.yaml');
    expect(screen.getByTestId('btn-distill-approve')).toBeEnabled();
  });

  it('历史修订只读，返回当前版逐文件核对后批准，返回队列恢复焦点和筛选', async () => {
    const { user } = await openReview(2);
    fireEvent.click(screen.getByText('修订与审批记录'));
    fireEvent.click(screen.getByTestId('btn-inspect-rev-1'));
    await waitFor(() => {
      expect(screen.getByTestId('historical-revision-banner')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('btn-distill-approve')).not.toBeInTheDocument();

    // Return to rev 2 and approve cleanly
    fireEvent.click(screen.getByText('修订与审批记录'));
    fireEvent.click(screen.getByTestId('btn-inspect-rev-2'));
    await waitFor(() => {
      expect(screen.getByTestId('btn-distill-approve')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('btn-distill-approve'));
    const checks=screen.getAllByLabelText(/^已核对 /);
    expect(checks).toHaveLength(3);
    const confirm = screen.getByTestId('btn-inline-confirm-approve');
    for (const check of checks) {
      expect(confirm).toBeDisabled();
      expect(check).toBeEnabled();
      fireEvent.click(check);
      expect(check).toBeChecked();
    }
    await waitFor(() => expect(confirm).toBeEnabled());
    await user.click(confirm);
    await waitFor(() => {
      expect(screen.getByTestId('detail-status')).toHaveTextContent('approved');
    });

    // Returning to the queue clears selection and preserves the queue filter.
    const back = screen.getByRole('button', { name: '返回审校列表' });
    expect(back).toHaveAccessibleName('返回审校列表');
    await user.click(back);
    await user.click(screen.getByRole('button', { name: '历史提案查询' }));
    fireEvent.click(screen.getByText('筛选'));
    await user.selectOptions(screen.getByLabelText('提案状态'), 'pending_review');
    await user.click(await screen.findByTestId('distill-item-prop_air_multi'));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: '返回审校列表' })).toBeInTheDocument();
    });
    await user.click(screen.getByRole('button', { name: '返回审校列表' }));
    expect(screen.getByTestId('distill-item-prop_air_multi')).toHaveFocus();
    expect(screen.queryByRole('region',{name:'提案概览'})).toBeNull();
    expect(screen.getByTestId('distill-detail-panel')).toHaveTextContent('知识来源');
    expect(
      (screen.getByLabelText('提案状态') as HTMLSelectElement).value,
    ).toBe('pending_review');
  });

  it('在提案详情打开时切项目，清空旧详情且不向新项目请求旧提案', async () => {
    const { overview, rerender, fetchMock } = await openReview(1);
    expect(overview).toBeVisible();
    expect(overview).toHaveTextContent('跨层净售票额多文件修订');
    expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 1');
    rerender(<DistillationReviewPanel project={KNOWLEDGE_PROJECT} subView="all" />);
    await screen.findByText('暂无匹配事项');
    expect(screen.queryByRole('region', { name: '提案概览' })).toBeNull();
    expect(screen.queryByTestId('detail-current-revision')).toBeNull();
    expect(screen.queryByText('跨层净售票额多文件修订')).toBeNull();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes('/api/v1/distillation/proj_kb/inbox?'))).toBe(true);
    const calledCrossProjectDetail = fetchMock.mock.calls.some(([input]) =>
      String(input).includes('/api/v1/distillation/proj_kb/items/prop_air_multi'),
    );
    expect(calledCrossProjectDetail).toBe(false);
  });
});

describe('JOIN review permissions', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each([401, 403])('removes inaccessible proof after HTTP %s', async status => {
    const detail = makeMultifileDetail({
      revision: 1, conflictStatus: 'resolved', conflictRationale: '已确认',
      pendingStatus: 'RESOLVED', rationale: '已确认',
    });
    detail.status = 'approved';
    detail.join_reports = { 'join:air__demo': {
      report_sha256: 'a'.repeat(64), scope: {}, verified_by: 'quality-team',
    } };
    const onUnauthorized = vi.fn();
    let denied = false;
    const reload = vi.fn();
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if(url.includes('/inbox')) return makeJsonResponse({},404);
      if (url.endsWith('/revoke-join')) denied = true;
      else if (denied) reload();
      if (denied) return makeJsonResponse({
        code: 'DENIED', message: '访问已失效', request_id: 'req_denied',
      }, status);
      const data = url.endsWith(detail.proposal_id) ? detail : { items: [detail] };
      return makeJsonResponse({ code: 'OK', data, request_id: 'req_detail' });
    }));
    const user = userEvent.setup();
    render(<DistillationReviewPanel project={WAREHOUSE_PROJECT} subView="all" onUnauthorized={onUnauthorized} />);
    await user.click(await screen.findByTestId('distill-item-prop_air_multi'));
    await user.click(await screen.findByText('撤销关联证明'));
    await user.type(screen.getByLabelText('撤销原因'), '重复键');
    await user.click(screen.getByText('确认撤销此证明'));
    if (status === 401) {
      await waitFor(() => expect(onUnauthorized).toHaveBeenCalledWith({
        code: 'DENIED', message: '访问已失效', requestId: 'req_denied',
      }));
    } else {
      await waitFor(() => expect(reload).toHaveBeenCalled());
      expect(onUnauthorized).not.toHaveBeenCalled();
    }
    expect(screen.queryByText(/quality-team/)).not.toBeInTheDocument();
    expect(screen.queryByText('确认撤销此证明')).not.toBeInTheDocument();
  });
});
