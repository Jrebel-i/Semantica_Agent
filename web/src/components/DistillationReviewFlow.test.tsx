import { previewResponse, decisionResponse, openSource } from '../test/reviewFixtures';
import { projectFixture } from '../test/projectFixtures';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { jsonResponse, okResponse } from '../test/httpFixtures';
import type { DistillationProposalDetail } from '../lib/distillationApi';
import { DistillationReviewPanel } from './DistillationReviewPanel';
import { EvidenceConflictsTab, getStructuredPrimaryFields } from './DistillationReviewTabs';

const WAREHOUSE_PROJECT = projectFixture({
  project_id: 'proj_dw', name: '数仓项目甲', type: 'warehouse',
  default_dialect: 'Doris',
}, '2026-12-14T10:00:00Z');

describe('DistillationReviewFlow', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each([false,true])('仅审校权限可键盘检查手工文件，不能写入受限修订，纯证据=%s', async evidenceOnly=>{
    const user=userEvent.setup();
    const detail={proposal_id:'manual',project_id:'proj_dw',source:'manual',status:'pending_review',current_revision:1,
      title:'定义',manifest_sha256:'abc',evidence_sha256:'def',base_commits:{},file_count:1,file_paths:['ontology/a.ontology.yaml'],
      affected_metrics:[],evidence_refs:[],field_pairs:[],ambiguous_candidates:[],revisions:[],decisions:[],
      impact_summary:{evidence_only:evidenceOnly},files:[{file_path:'ontology/a.ontology.yaml',operation:'update',layer:'ontology',
        yaml_content:'name: original',content_sha256:'abc',structured_doc:{},diff_text:'定义'}]};
    const writes:string[]=[];
    vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
      if(url.includes('/inbox')) return jsonResponse({},404);
      if(init.method!=='GET') writes.push(url);
      return okResponse('r', url.includes('items?')?{items:[detail],total:1}:detail, 'ok');
    });
    render(<DistillationReviewPanel project={WAREHOUSE_PROJECT} subView="all" canAlign={false}/>);
    const row = await screen.findByTestId('distill-item-manual');
    expect(screen.getByTestId('distill-detail-panel')).toHaveTextContent('请从左侧队列');
    expect(screen.queryByRole('button', {name:'下一页'})).toBeNull();
    await user.click(row);
    await screen.findByRole('region',{name:'提案概览'});
    const approve=screen.getByTestId('btn-distill-approve');
    if(evidenceOnly){
      expect(approve).toBeDisabled();
      expect(screen.getByText(/批准仅证据修订需要知识资产权限/)).toBeVisible();
      await user.click(approve);
    }else expect(approve).toBeEnabled();
    if(!evidenceOnly){
      screen.getByText('完整正文').focus();
      await user.keyboard('{Enter}');
    }
    expect(screen.getByText('name: original')).toBeVisible();
    expect(screen.queryByText('直接编辑源码')).toBeNull();
    expect(screen.queryByTestId('textarea-distill-yaml')).toBeNull();
    expect(screen.queryByTestId('btn-distill-save-draft')).toBeNull();
    expect(screen.queryByLabelText('关联文件路径')).toBeNull();
    await user.click(screen.getByText('更多依据'));
    if(evidenceOnly) expect(screen.getByTestId('input-evidence-rationale')).toBeDisabled();
    expect(writes).toEqual([]);
  });

  it('syncs status tabs and select in both directions and resets page to 1', async () => {
    const user = userEvent.setup();
    const queries: Array<[string | null, string | null]> = [];
    vi.stubGlobal('fetch', async (url: string) => {
      if(url.includes('/inbox')) return jsonResponse({},404);
      const sp = new URL(url, location.origin).searchParams;
      if(url.includes('/items?')) queries.push([sp.get('status'), sp.get('page')]);
      return okResponse('r', {items:[],total:40}, 'ok');
    });
    render(<DistillationReviewPanel project={WAREHOUSE_PROJECT} subView="all" />);
    expect(screen.queryByLabelText('提案状态')).toBeNull();
    await user.click(screen.getByRole('tab',{name:/全部提案/}));
    await user.click(screen.getByRole('button', {name:'筛选'}));
    const select=screen.getByLabelText('提案状态');
    await waitFor(() => expect(screen.getByRole('button', { name: '下一页' })).toBeEnabled());
    await user.click(screen.getByRole('button', { name: '下一页' }));
    await waitFor(() => expect(queries.at(-1)).toEqual([null, '2']));
    await user.selectOptions(select,'approved');
    expect(select).toHaveValue('approved');
    const tabs=within(screen.getByRole('tablist',{name:'审校范围'}));
    tabs.getByRole('tab',{name:/全部提案/}).focus();
    for(const [key,label] of [['ArrowLeft','待审批'],['ArrowRight','全部提案'],['End','线索'],['Home','待审批']]){
      await user.keyboard(`{${key}}`);
      const tab=tabs.getByRole('tab',{name:new RegExp(label)});
      expect(tab).toHaveFocus();
      expect(tab).toHaveAttribute('aria-selected','true');
      const panel=screen.getByRole('tabpanel');
      expect(tab).toHaveAttribute('aria-controls',panel.id);
      expect(panel).toHaveAttribute('aria-labelledby',tab.id);
      expect(tabs.getAllByRole('tab').filter(t=>t.tabIndex===0)).toEqual([tab]);
    }
    expect(queries).toEqual([['pending_review','1'],[null,'1'],[null,'2'],['approved','1'],['pending_review','1'],['approved','1'],['pending_review','1']]);
  });

  it('compares original lines only on demand and requires project disclosure before approving a topic', async () => {
    const user = userEvent.setup();
    const path = 'knowledge/air/adp_flow.md';
    const ref = 'knowledge:air__adp_flow';
    const row = {knowledge_ref:ref,heading_path:['结算'],section_anchor:'p1',start_line:3,end_line:3,source_evidence_refs:[{doc_id:'doc_1'}]};
    const detail = {proposal_id:'flow',project_id:'proj_dw',source:'manual',status:'pending_review',current_revision:1,title:'结算专题',summary:'核对流程',
      manifest_sha256:'abc',evidence_sha256:'def',base_commits:{[path]:null},file_count:1,file_paths:[path],affected_metrics:[],unresolved_ambiguities_count:0,
      evidence_refs:[],field_pairs:[],ambiguous_candidates:[],clarifications:{},revisions:[],decisions:[],impact_summary:{topic_evidence:[row]},
      files:[{file_path:path,content_sha256:'topic-sha',operation:'create',layer:'knowledge',yaml_content:'# 结算\n\n核对付款。',structured_doc:{ref},diff_text:'+核对付款。'}]};
    let approval: unknown;
    vi.stubGlobal('fetch', async (url:string,init:RequestInit) => {
      if(url.includes('/inbox')) return jsonResponse({},404);
      const ok = (data:unknown)=>okResponse('topic', data);
      if (url.endsWith('/revisions/1/topic-sources')) return ok([{...row,source_evidence_refs:[{excerpt:'原文仅审校可见'}]}]);
      if(url.endsWith('/preview')) return previewResponse(init);
      if(url.endsWith('/batch-decision')) {approval=JSON.parse(String(init.body)).items[0];return decisionResponse('flow');}
      return ok(url.includes('/items/flow')?detail:{items:[detail]});
    });
    render(<DistillationReviewPanel project={WAREHOUSE_PROJECT} subView={null} />);
    await user.click(await screen.findByTestId('distill-item-flow'));
    expect(await screen.findByTestId('btn-distill-approve')).toBeDisabled();
    expect(screen.queryByText('替换本段依据')).toBeNull();
    expect(screen.queryByText('原文仅审校可见')).toBeNull();
    await user.click(screen.getByText('按当前权限对照原文'));
    expect(await screen.findByText('原文仅审校可见')).toBeVisible();
    const disclose=screen.getByLabelText(/确认可向项目知识读者披露/);
    await user.click(disclose);
    await user.click(screen.getByTestId('btn-distill-approve'));
    await user.click(screen.getByLabelText('已核对 '+path));
    await user.click(screen.getByText('加入批量审校'));
    expect(screen.getByText('批量批准')).toBeEnabled();
    await user.click(disclose);
    expect(screen.queryByText('批量批准')).toBeNull();
    expect(approval).toBeUndefined();
    await user.click(disclose);
    await user.click(screen.getByTestId('btn-distill-approve'));
    await user.click(screen.getByLabelText('已核对 '+path));
    await user.click(screen.getByTestId('btn-inline-confirm-approve'));
    expect(approval).toMatchObject({action:'approve',disclosure:'confirmed',expected_revision:1});
  });

  it(
    'supports inline source editing, ambiguity gating, clarification save, approve, reject, and reopen',
    async () => {
      let currentStatus = 'pending_review';
      let currentRevision = 1;
      let clarifiedCandidate: string | null = null;
      let currentDisplayName = '销售净额指标';
      let decisions: Array<Record<string, unknown>> = [];

      const makeDetail = () => ({
        proposal_id: 'prop_align_1',
        project_id: 'proj_dw',
        source: 'b_zone_alignment',
        status: currentStatus,
        current_revision: currentRevision,
        title: 'B区字段对齐审查',
        summary: 'orders.amt 变更对齐',
        linked_draft_id: null,
        evidence_sha256: 'evidence',
        manifest_sha256: `manifest_rev_${currentRevision}_${'a'.repeat(48)}`,
        base_commits: { 'ontology/align.ontology.yaml': 'commit_1' },
        file_count: 1,
        file_paths: ['ontology/align.ontology.yaml'],
        affected_metrics: ['metric:shop__net_gmv'],
        unresolved_ambiguities_count: clarifiedCandidate ? 0 : 1,
        created_by_user_id: 'usr_admin',
        created_by_username: 'ops-admin',
        approved_revision: currentStatus === 'approved' ? currentRevision : null,
        approved_by_username: currentStatus === 'approved' ? 'ops-admin' : null,
        approved_at: currentStatus === 'approved' ? '2026-12-14T10:05:00Z' : null,
        rejected_revision: currentStatus === 'rejected' ? currentRevision : null,
        rejected_by_username: currentStatus === 'rejected' ? 'ops-admin' : null,
        rejected_reason: currentStatus === 'rejected' ? '需要补充注释' : null,
        rejected_at: currentStatus === 'rejected' ? '2026-12-14T10:06:00Z' : null,
        created_at_utc: '2026-12-14T10:00:00Z',
        updated_at_utc: '2026-12-14T10:00:00Z',
        created_at: '2026-12-14T10:00:00Z',
        updated_at: '2026-12-14T10:00:00Z',
        evidence_refs: ['b_zone:snapshot#1'],
        field_pairs: [
          {
            old_field: 'orders.amt',
            new_field: clarifiedCandidate ?? 'orders.net_amt',
            target_asset: 'mappings/shop.mapping.yaml',
            status: clarifiedCandidate ? 'matched' : 'ambiguous',
          },
        ],
        ambiguous_candidates: [
          {
            item_id: 'amb_amt',
            old_field: 'orders.amt',
            candidates: ['orders.net_amt', 'orders.gross_amt'],
            selected_candidate: clarifiedCandidate,
          },
        ],
        clarifications: clarifiedCandidate ? { amb_amt: clarifiedCandidate } : {},
        files: [
          {
            file_path: 'ontology/align.ontology.yaml',
            operation: 'update',
            layer: 'ontology',
            template_version: 1,
            base_commit: 'commit_1',
            yaml_content: JSON.stringify(ontology(currentDisplayName)),
            structured_doc: ontology(currentDisplayName),
            content_sha256: `sha_rev_${currentRevision}`,
            diff_text: `- old\n+ display_name: ${currentDisplayName}`,
          },
        ],
        revisions: [
          {
            revision_id: `drev_${currentRevision}`,
            revision: currentRevision,
            manifest_sha256: `manifest_rev_${currentRevision}`,
            base_commits: { 'ontology/align.ontology.yaml': 'commit_1' },
            summary_note: 'rev update',
            edited_by_user_id: 'usr_admin',
            edited_by_username: 'ops-admin',
            created_at: '2026-12-14T10:00:00Z',
          },
        ],
        decisions,
      });

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString();
        const method = init?.method ?? 'GET';

        if (url.includes('/api/v1/distillation/proj_dw/items?') || url.endsWith('/items')) {
          const detail = makeDetail();
          return okResponse('r1', { items: [detail] });
        }
        if (url.endsWith('/items/prop_align_1') && method === 'GET') {
          return okResponse('r2', makeDetail());
        }
        if (url.endsWith('/items/prop_align_1/draft') && method === 'PATCH') {
          const body = JSON.parse(String(init?.body ?? '{}'));
          currentRevision += 1;
          currentStatus = 'pending_review';
          if (body.clarifications?.amb_amt) {
            clarifiedCandidate = body.clarifications.amb_amt;
          }
          const formDoc = body.files?.[0]?.structured_doc ?? JSON.parse(body.files[0].yaml_content);
          if (formDoc?.ontology?.[0]?.annotations?.semantica?.display_name) {
            currentDisplayName = formDoc.ontology[0].annotations.semantica.display_name;
          }
          return okResponse('r3', makeDetail(), 'draft_updated');
        }
        if(url.endsWith('/preview')) return previewResponse(init);
        if ((url.endsWith('/items/prop_align_1/decide') || url.endsWith('/batch-decision')) && method === 'POST') {
          const request=JSON.parse(String(init?.body));
          const body=request.items?.[0] ?? request;
          if (body.action === 'approve' && !clarifiedCandidate) {
            return jsonResponse(
              {
                code: 'CLARIFICATION_REQUIRED',
                message: 'Ambiguous alignment candidates must be clarified before approving',
                request_id: 'r_err',
              },
              409,
            );
          }
          currentStatus = body.action === 'approve' ? 'approved' : 'rejected';
          decisions = [
            ...decisions,
            {
              decision_id: `ddec_${decisions.length + 1}`,
              revision: currentRevision,
              action: body.action,
              reviewer_user_id: 'usr_admin',
              reviewer_username: 'ops-admin',
              comment: body.comment ?? '',
              manifest_sha256: `manifest_rev_${currentRevision}`,
              base_commits: { 'ontology/align.ontology.yaml': 'commit_1' },
              created_at: '2026-12-14T10:05:00Z',
            },
          ];
          return request.items?decisionResponse('prop_align_1'):okResponse('r4', makeDetail(), 'decision_recorded');
        }
        if (url.endsWith('/items/prop_align_1/reopen') && method === 'POST') {
          currentRevision += 1;
          currentStatus = 'pending_review';
          decisions = [
            ...decisions,
            {
              decision_id: `ddec_${decisions.length + 1}`,
              revision: currentRevision - 1,
              action: 'reopen',
              reviewer_user_id: 'usr_admin',
              reviewer_username: 'ops-admin',
              comment: '重新开放审校',
              manifest_sha256: `manifest_rev_${currentRevision - 1}`,
              base_commits: { 'ontology/align.ontology.yaml': 'commit_1' },
              created_at: '2026-12-14T10:07:00Z',
            },
          ];
          return okResponse('r5', makeDetail(), 'proposal_reopened');
        }
        return jsonResponse({ code: 'NOT_FOUND', message: url }, 404);
      });
      vi.stubGlobal('fetch', fetchMock);

      const user = userEvent.setup();
      render(<DistillationReviewPanel project={WAREHOUSE_PROJECT} subView="alignment" />);
      await user.click(await screen.findByTestId('distill-item-prop_align_1'));

      await waitFor(() => {
        expect(screen.getByText('影响范围与下游依赖')).toBeInTheDocument();
      });

      await user.click(screen.getByText('影响范围与下游依赖'));
      await waitFor(() => {
        expect(screen.getByTestId('distill-field-pairs')).toBeInTheDocument();
      });

      expect(screen.getByTestId('btn-distill-approve')).toBeDisabled();

      // Switch to Evidence tab to clarify ambiguous field, then Files tab Form mode -> save rev 2

      await user.selectOptions(screen.getByTestId('clarify-select-amb_amt'), 'orders.net_amt');

      const displayInput=openSource('ontology/align.ontology.yaml');
      fireEvent.change(displayInput,{target:{value:JSON.stringify(ontology('净额对齐指标'))}});
      await user.click(screen.getByTestId('btn-distill-save-draft'));

      await waitFor(() => {
        expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 2');
      });

      // Approve now succeeds without Git writes
      await user.click(screen.getByTestId('btn-distill-approve'));
      await user.click(screen.getByLabelText(/^已核对 ontology/));
      await user.click(screen.getByTestId('btn-inline-confirm-approve'));
      await waitFor(() => {
        expect(screen.getByTestId('detail-status')).toHaveTextContent('approved');
      });

      // Reopen to rev 3, then reject
      await user.click(screen.getByTestId('btn-distill-reopen'));
      await waitFor(() => {
        expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 3');
        expect(screen.getByTestId('detail-status')).toHaveTextContent('pending_review');
      });

      await user.click(screen.getByText('驳回'));
      await user.type(screen.getByTestId('distill-review-comment'), '需要补充注释');
      await user.click(screen.getByTestId('btn-distill-reject'));
      await waitFor(() => {
        expect(screen.getByTestId('detail-status')).toHaveTextContent('rejected');
      });
      await user.click(screen.getByTestId('btn-distill-reopen'));
      await waitFor(()=>expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 4'));
      expect(screen.getByTestId('detail-status')).toHaveTextContent('pending_review');
    },
    15000,
  );

  it('保留隔离来源并禁用状态编辑', () => {
    render(<EvidenceConflictsTab evidenceRefs={[]} evidenceItems={[]} conflicts={[]} ambiguities={[]}
      pendingItems={[{item_id:'qrn_1',status:'QUARANTINED',description:'一条来源',required:false}]}
      clarificationDraft={{}} rationaleDraft="" nextRevision={2} submitting={false} readOnly={false}
      onChangeClarification={vi.fn()} onChangeConflict={vi.fn()} onChangePendingItem={vi.fn()}
      onChangeRationale={vi.fn()} onSaveEvidenceRevision={vi.fn()} />);
    expect(screen.getByText('已隔离')).toBeVisible();
    expect(screen.queryByTestId('select-pending-status-qrn_1')).toBeNull();
  });

  it('disables returning to the list while a review submission is in flight', async () => {
    const user = userEvent.setup();
    let resolveApprove!: (res: Response) => void;
    const pendingApprove = new Promise<Response>((resolve) => { resolveApprove = resolve; });
    const baseDetail = {
      proposal_id: 'prop_delay',
      project_id: WAREHOUSE_PROJECT.project_id,
      source: 'manual',
      status: 'pending_review',
      title: '延迟审批提案',
      summary: '验证提交期间禁止返回列表',
      current_revision: 1,
      evidence_sha256: 'evidence',
      manifest_sha256: 'a'.repeat(64),
      base_commits: { 'ontology/align.ontology.yaml': 'commit_1' },
      file_count: 1,
      file_paths: ['ontology/align.ontology.yaml'],
      affected_metrics: [],
      unresolved_ambiguities_count: 0,
      created_by_user_id: 'usr_admin',
      created_by_username: 'ops-admin',
      created_at_utc: '2026-12-18T00:00:00Z',
      updated_at_utc: '2026-12-18T00:00:00Z',
      files: [{
        file_path: 'ontology/align.ontology.yaml',
        layer: 'ontology',
        operation: 'update',
        content_sha256: 'file-sha',
        diff_text: '+name: original',
        yaml_content: 'name: original',
        structured_doc: ontology('订单金额'),
      }],
      decisions: [],
      revisions: [{
        revision_id: 'drev_delay_1', revision: 1, summary_note: '',
        manifest_sha256: 'a'.repeat(64), manifest_version: 'v1', evidence_sha256: '',
        base_commits: { 'ontology/align.ontology.yaml': 'commit_1' },
        edited_by_user_id: 'usr_admin', edited_by_username: 'ops-admin', created_at: '2026-12-18T00:00:00Z',
      }] satisfies DistillationProposalDetail['revisions'],
      evidence_refs: [],
      field_pairs: [],
      conflicts: [],
      pending_items: [],
      ambiguities: [],
      clarifications: {},
      impact_summary: { evidence_only: false, direct_entities: [], impacted_metrics: [], impacted_mappings: [], impacted_scenarios: [] },
    };
    let status = 'pending_review';
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if(url.includes('/inbox')) return jsonResponse({},404);
      if(url.endsWith('/preview')) return previewResponse(init);
      if(url.endsWith('/batch-decision') && init?.method==='POST') return pendingApprove;
      if (url.includes('/items/prop_delay')) {
        return okResponse('r', { ...baseDetail, status }, 'ok');
      }
      return okResponse('r', { items: [{ proposal_id: 'prop_delay', project_id: WAREHOUSE_PROJECT.project_id, title: '延迟审批提案', source: 'manual', status, files_count: 1, blocking_count: 0 }], total: 1 }, 'ok');
    }));

    render(<DistillationReviewPanel project={WAREHOUSE_PROJECT} subView="all" canAlign />);
    await user.click(await screen.findByTestId('distill-item-prop_delay'));
    const backBtn = await screen.findByTestId('btn-mobile-back-to-list');
    expect(backBtn).toBeEnabled();
    await user.click(await screen.findByTestId('btn-distill-approve'));
    await user.click(screen.getByLabelText(/^已核对 ontology/));
    await user.click(screen.getByTestId('btn-inline-confirm-approve'));
    expect(backBtn).toBeDisabled();
    await user.click(backBtn);
    expect(screen.getByTestId('distill-detail-panel')).toBeVisible();
    status = 'approved';
    resolveApprove(decisionResponse('prop_delay'));
    await waitFor(() => expect(screen.getByTestId('detail-status')).toHaveTextContent('approved'));
    expect(backBtn).toBeEnabled();
  });

  it.each([
    ['empty datasets', { datasets: [] }, '', '', false],
    [
      'second dataset metric',
      {
        datasets: [
          { name: 'dims', metrics: [] },
          { name: 'orders', metrics: [{ display_name: '成交额', description: '按实付汇总' }] },
        ],
      },
      '成交额',
      '按实付汇总',
      true,
    ],
    [
      'ontology concept',
      ontology('订单金额'),
      '订单金额',
      '对齐字段',
      true,
    ],
    [
      'root metric',
      { datasets: [{ name: 'dims' }], metrics: [{ display_name: '利润率', description: '派生指标' }] },
      '利润率',
      '派生指标',
      true,
    ],
  ])('getStructuredPrimaryFields handles %s', (_label, doc, displayName, description, editable) => {
    const fields = getStructuredPrimaryFields(doc as Record<string, unknown>);
    expect(fields.displayName).toBe(displayName);
    expect(fields.description).toBe(description);
    expect(Boolean(fields.labels)).toBe(editable);
  });
});

function ontology(display_name: string) {
  return {version:'0.3.0.dev0',name:'align',ontology:[{concept:'Amount',type:'ValueType',
    description:'对齐字段',extends:['String'],annotations:{semantica:{schema_version:1,ref:'concept:shop__amt',display_name}}}]};
}
