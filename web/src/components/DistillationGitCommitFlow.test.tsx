import { projectFixture } from '../test/projectFixtures';
import preview from '../test/adp-preview.json';
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { setStoredAccessToken, getStoredAccessToken, clearStoredAccessToken } from '../lib/apiClient';
import type { DistillationProposalDetail } from '../lib/distillationApi';
import { DistillationReviewPanel } from './DistillationReviewPanel';

const WAREHOUSE_PROJECT = projectFixture({
  project_id: 'proj_air', name: '航旅数仓', type: 'warehouse',
  description: 'Air semantic', b_table_count: 2, default_dialect: 'Doris',
}, '2026-12-14T10:00:00Z');

function makeJsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function makeProposalDetail(opts: {
  status: string;
  commitStatus: string | null;
  committedSha?: string | null;
  buildJobId?: string | null;
  commitErrorCode?: string | null;
  commitErrorMessage?: string | null;
}): DistillationProposalDetail {
  return {
    synthesis_blocked: false,
    alignment_generated: false,
    semantic_diff_status: 'empty',
    proposal_id: 'prop_git_1',
    project_id: 'proj_air',
    source: 'manual',
    status: opts.status,
    current_revision: 1,
    title: '多文件提交验证提案',
    summary: '同步概念与映射',
    linked_draft_id: null,
    manifest_version: 'v1',
    manifest_sha256: `man_${'a'.repeat(60)}`,
    base_c_commit: 'base_sha_1234',
    base_commits: { 'ontology/air.ontology.yaml': 'base_sha_1234' },
    a_snapshot_ref: 'a_snap_empty',
    b_snapshot_ref: 'b_snap_empty',
    config_version: 1,
    evidence_sha256: `ev_${'b'.repeat(61)}`,
    file_count: 1,
    file_paths: ['ontology/air.ontology.yaml'],
    affected_metrics: [],
    unresolved_ambiguities_count: 0,
    blocking_count: 0,
    open_conflicts_count: 0,
    unresolved_pending_count: 0,
    created_by_user_id: 'usr_admin',
    created_by_username: 'ops-admin',
    approved_revision: opts.status === 'approved' ? 1 : null,
    approved_by_username: opts.status === 'approved' ? 'ops-admin' : null,
    approved_at: opts.status === 'approved' ? '2026-12-15T00:10:00Z' : null,
    rejected_revision: null,
    rejected_by_username: null,
    rejected_reason: null,
    rejected_at: null,
    commit_status: opts.commitStatus,
    committed_sha: opts.committedSha ?? null,
    committed_revision: opts.committedSha ? 1 : null,
    committed_at: opts.committedSha ? '2026-12-15T00:11:00Z' : null,
    commit_job_id: 'job_commit_1',
    build_job_id: opts.buildJobId ?? null,
    commit_error_code: opts.commitErrorCode ?? null,
    commit_error_message: opts.commitErrorMessage ?? null,
    commit_conflict_details:
      opts.commitStatus === 'conflict'
        ? { reason: 'stale base commit', preserved_revision: 1 }
        : null,
    created_at: '2026-12-15T00:00:00Z',
    updated_at: '2026-12-15T00:10:00Z',
    evidence_refs: ['doc_air#1'],
    evidence_items: [],
    pending_items: [],
    conflicts: [],
    impact_summary: {},
    decision_rationale: '',
    field_pairs: [],
    ambiguous_candidates: [],
    clarifications: {},
    files: [
      {
        file_path: 'ontology/air.ontology.yaml',
        operation: 'update',
        layer: 'ontology',
        template_version: 1,
        base_commit: 'base_sha_1234',
        yaml_content: preview.files_summary[1].normalized_yaml,
        structured_doc: preview.files_summary[1].structured_doc,
        content_sha256: 'sha_file_1',
        diff_text: '+ 航司二字码',
      },
    ],
    revisions: [
      {
        revision_id: 'drev_1',
        revision: 1,
        manifest_sha256: `man_${'a'.repeat(60)}`,
        manifest_version: 'v1',
        base_c_commit: 'base_sha_1234',
        base_commits: { 'ontology/air.ontology.yaml': 'base_sha_1234' },
        evidence_sha256: `ev_${'b'.repeat(61)}`,
        summary_note: 'initial',
        edited_by_user_id: 'usr_admin',
        edited_by_username: 'ops-admin',
        created_at: '2026-12-15T00:00:00Z',
      },
    ],
    decisions: [],
  };
}

describe('DistillationGitCommitFlow (#36)', () => {
  afterEach(() => {
    cleanup();
    clearStoredAccessToken();
    vi.unstubAllGlobals();
  });

  it('以变更背景开篇，跨页签保留折叠审计信息并排版差异和证据', async () => {
    const user = userEvent.setup();
    const detail = makeProposalDetail({ status: 'pending_review', commitStatus: null });
    detail.summary = '同步**航司**与 `code` 的映射';
    detail.evidence_items = [{ evidence_id: 'air', source_type: 'zone_c', excerpt: '{"display_name":"航司代码","expression":"air.code"}' }];
    detail.pending_items = [{ item_id: 'scope', description: '核对范围', status: 'UNRESOLVED' }];
    detail.impact_summary = {
      reverse_dependencies: [
        { ref: 'metric:air', file_path: 'air.yaml', relation: '引用' },
        { source_ref: 'concept:air__code', dependent_ref: 'metric:air__rate', dependent_file_path: 'rate.yaml', relationship: 'depends_on' },
      ],
    };
    detail.blocking_count = 1;
    vi.stubGlobal('fetch', async (url: string) => url.includes('/inbox') ? makeJsonResponse({}, 404)
      : makeJsonResponse({ code: 'OK', data: url.endsWith(detail.proposal_id) ? detail : { items: [detail] } }));
    render(<DistillationReviewPanel canAlign project={WAREHOUSE_PROJECT} subView="all" />);
    await user.click(await screen.findByTestId('distill-item-prop_git_1'));
    const overview = await screen.findByTestId('review-tab-panel-overview');
    expect(within(overview).getByRole('heading', { name: '变更背景' })).toBeVisible();
    expect(within(overview).getByText('航司', { selector: 'strong' })).toBeVisible();
    expect(within(overview).getByText('code', { selector: 'code' })).toBeVisible();
    const header = screen.getByRole('heading', { name: detail.title }).closest('header');
    expect(header).toHaveTextContent('待审校');
    expect(header).not.toHaveTextContent(/prop_git_1|pending_review|manifest:|man_aaaa/);
    for (const id of ['frozen-base-c-commit', 'frozen-a-snapshot', 'frozen-b-snapshot', 'frozen-evidence-sha']) {
      expect(screen.getByTestId(id).closest('details')).toHaveProperty('open', false);
    }
    expect(screen.getByTestId('frozen-evidence-sha')).toHaveTextContent(detail.evidence_sha256!);
    const audit = screen.getByTestId('detail-manifest-sha').closest('details');
    expect(audit).toHaveProperty('open', false);
    expect(audit).toHaveTextContent(detail.proposal_id);
    expect(audit).toHaveTextContent(detail.manifest_sha256);
    for (const tab of ['files', 'impact', 'evidence']) {
      await user.click(screen.getByTestId(`tab-review-${tab}`));
      expect(screen.getByTestId('detail-status').closest('details')).toBe(audit);
      expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 1');
      expect(screen.queryByRole('heading', { name: '变更背景' })).toBeNull();
      if (tab === 'files') expect(screen.getByTestId('distill-file-diff').querySelector('code')).toHaveTextContent('航司二字码');
      if (tab === 'impact') {
        expect(screen.getByTestId('distill-reverse-deps')).toHaveTextContent(/metric:air.*air\.yaml.*引用/);
        expect(screen.getByTestId('distill-reverse-deps')).toHaveTextContent(/concept:air__code.*metric:air__rate.*rate\.yaml.*depends_on/);
      }
    }
    const anchor = within(screen.getByTestId('evidence-anchor-air'));
    expect(anchor.getByText('计算公式')).toBeVisible();
    expect(anchor.getByText('air.code', { selector: 'code' })).toBeVisible();
    expect(screen.getByTestId('pending-item-scope')).not.toHaveTextContent(/UNRESOLVED|CONFLICTED/);
    expect(screen.getByRole('option', { name: '待补充' })).toHaveValue('UNRESOLVED');
    expect(screen.getByTestId('btn-distill-approve')).toBeDisabled();
  });

  it('B1 & B2: 历史回溯跨页签保留横幅且不混用当前摘要与指标，归属本体选择在切页期间不丢失', async () => {
    const user = userEvent.setup();
    const detail = makeProposalDetail({ status: 'pending_review', commitStatus: null });
    detail.current_revision = 2;
    detail.summary = '当前第2版最新摘要';
    detail.affected_metrics = ['metric:current_only'];
    detail.impact_summary = {
      unassigned_metric: {
        ref: 'metric:pending__rate',
        display_name: '待绑定转化率',
        business_formula: 'a / b',
        pending_reason: '待绑定本体',
      },
    };
    detail.revisions = [
      { ...detail.revisions[0], revision_id: 'drev_1', revision: 1, summary_note: '初版冻结说明', manifest_sha256: 'rev1_manifest_' + '1'.repeat(50) },
      { ...detail.revisions[0], revision_id: 'drev_2', revision: 2, summary_note: '第2版修订', manifest_sha256: detail.manifest_sha256 },
    ];
    const rev1 = {
      revision_id: 'drev_1', proposal_id: detail.proposal_id, project_id: detail.project_id,
      source: detail.source, revision: 1, manifest_sha256: 'rev1_manifest_' + '1'.repeat(50),
      manifest_version: 'v1', base_c_commit: 'base_1', base_commits: {}, a_snapshot_ref: 'a1', b_snapshot_ref: 'b1',
      evidence_sha256: 'ev1', evidence_refs: [], evidence_items: [], pending_items: [], conflicts: [],
      impact_summary: { affected_metrics: ['metric:rev1_only'] }, field_pairs: [], ambiguous_candidates: [],
      clarifications: {}, decision_rationale: '', files: detail.files, summary_note: '初版冻结说明',
      edited_by_user_id: 'usr_admin', edited_by_username: 'ops-admin', created_at: '2026-12-15T00:00:00Z',
    };
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.includes('/inbox')) return makeJsonResponse({}, 404);
      if (url.includes('/zone-c/scenario-editor')) return makeJsonResponse({ code: 'OK', data: { project_id: 'proj_air', ontologies: { 'ontology/air.ontology.yaml': {} } } });
      if (url.endsWith('/revisions/1')) return makeJsonResponse({ code: 'OK', data: rev1 });
      return makeJsonResponse({ code: 'OK', data: url.endsWith(detail.proposal_id) ? detail : { items: [detail] } });
    });
    render(<DistillationReviewPanel canAlign project={WAREHOUSE_PROJECT} subView="all" />);
    await user.click(await screen.findByTestId('distill-item-prop_git_1'));

    // B2: select ontology in AssignOntology, switch to Files tab and back -> selection preserved!
    await user.click(await screen.findByRole('button', { name: '选择归属本体' }));
    const ontoSelect = await screen.findByLabelText('归属本体');
    await user.selectOptions(ontoSelect, 'ontology/air.ontology.yaml');
    await user.click(screen.getByTestId('tab-review-files'));
    await user.click(screen.getByTestId('tab-review-overview'));
    expect(screen.getByLabelText('归属本体')).toHaveValue('ontology/air.ontology.yaml');

    // B1: inspect rev 1 -> historical banner stays across tabs, does not leak rev 2 summary/metrics.
    await user.click(screen.getByTestId('btn-inspect-rev-1'));
    expect(await screen.findByTestId('historical-revision-banner')).toBeVisible();
    const header = screen.getByRole('heading', { name: detail.title }).closest('header');
    expect(header).toHaveTextContent('历史回溯第 1 次修订（当前第 2 次）');
    expect(screen.queryByText('当前第2版最新摘要')).toBeNull();
    expect(screen.getByText('初版冻结说明')).toBeVisible();
    expect(screen.getByText('metric:rev1_only')).toBeVisible();
    expect(screen.queryByText('metric:current_only')).toBeNull();

    // Banner persists on Files and Impact tabs.
    await user.click(screen.getByTestId('tab-review-files'));
    expect(screen.getByTestId('historical-revision-banner')).toBeVisible();
    await user.click(screen.getByTestId('tab-review-impact'));
    expect(screen.getByTestId('historical-revision-banner')).toBeVisible();
    await user.click(screen.getByTestId('btn-return-current-revision'));
    expect(screen.queryByTestId('historical-revision-banner')).toBeNull();
  });

  it('shows failed scenario delivery independently of the previous active release', async () => {
    const detail = makeProposalDetail({status:'approved',commitStatus:'committed',committedSha:'new_sha'});
    const item={...detail,impact_summary:{changed_keys:[{kind:'scenario',ref:'scenario:air__adp'}]},files:[{...detail.files[0],file_path:'ontology/air.ontology.yaml',layer:'ontology'}],
      delivery:{job_id:'retry_2',state:'failed',failure:'INDEX_FAILED',current_commit:'prior',current_release:'active_1'}};
    vi.stubGlobal('fetch', async (url:string)=>url.includes('/inbox')?makeJsonResponse({},404):makeJsonResponse({code:'OK',data:url.endsWith('/items')||url.includes('/items?')?{items:[item]}:item}));
    render(<DistillationReviewPanel project={WAREHOUSE_PROJECT} subView="all" />);
    await userEvent.click(await screen.findByTestId('distill-item-prop_git_1'));
    expect(await screen.findByText(/INDEX_FAILED/)).toBeVisible();
    expect(screen.getByText(/active_1/)).toBeVisible();
    expect(screen.getByText(/场景随所属本体发布/)).toBeVisible();
  });

  it('blocks a broken joint proposal then submits the exact previewed file set', async () => {
    const user = userEvent.setup();
    const detail = makeProposalDetail({status:'pending_review',commitStatus:null});
    const path = 'ontology/adp.ontology.yaml';
    let submitted:Record<string,unknown>|undefined;
    vi.stubGlobal('fetch',async (url:string,init:RequestInit)=>{
      if(url.includes('/inbox')) return makeJsonResponse({},404);
      const body=init.body ? JSON.parse(String(init.body)) : null;
      if (url.includes('/zone-c/files?')) return makeJsonResponse({code:'OK',data:{
        selected_file:{project_id:detail.project_id,file_path:path,yaml_content:'原稿'},
      }});
      if (url.endsWith('/validate-batch')) {
        const valid=body.files[1].yaml_content==='已解除';
        return makeJsonResponse({code:'OK',data:{valid,base_c_commit:detail.base_c_commit,
          issues:valid?[]:[{file_path:path,path:'concept_refs',message:'悬空引用'}],
          files_summary:body.files.map((f:{file_path:string})=>({...f,diff_text:'+ '+f.file_path})),
          manifest_sha256:'previewed',impact_summary:{affected_entities:['scenario:air__adp']}}});
      }
      if (url.endsWith('/draft')) submitted=body;
      return makeJsonResponse({code:'OK',data:url.endsWith('/items')||url.includes('/items?')?{items:[detail]}:detail});
    });
    render(<DistillationReviewPanel canAlign project={WAREHOUSE_PROJECT} subView="all" />);
    await user.click(await screen.findByTestId('distill-item-prop_git_1'));
    await user.click(await screen.findByTestId('tab-review-files'));
    await user.type(screen.getByLabelText('关联文件路径'),path);
    await user.click(screen.getByText('加入现有文件'));
    await user.click(screen.getByText('预览整份修订'));
    expect(await screen.findByText(/悬空引用/)).toBeVisible();
    expect(screen.queryByText('联合送审')).not.toBeInTheDocument();
    const editor=screen.getByLabelText(path);
    await user.clear(editor);
    await user.type(editor,'已解除');
    await user.click(screen.getByText('预览整份修订'));
    expect(await screen.findByText('+ '+path)).toBeVisible();
    await user.click(screen.getByText('联合送审'));
    expect(submitted).toMatchObject({expected_revision:1,preview_manifest_sha256:'previewed',
      files:[{file_path:detail.files[0].file_path},{file_path:path,yaml_content:'已解除'}]});
  });

  async function openJointDraft() {
    const user = userEvent.setup();
    const detail = makeProposalDetail({ status: 'pending_review', commitStatus: null });
    const onUnauthorized = vi.fn();
    const path = 'ontology/adp.ontology.yaml';
    const preview = () => makeJsonResponse({ code: 'OK', data: {
      valid: true, base_c_commit: detail.base_c_commit, manifest_sha256: 'previewed',
      files_summary: [{ file_path: path, diff_text: '审校差异' }],
    } });
    const fetchMock = vi.fn(async (url: string) => {
      if(url.includes('/inbox')) return makeJsonResponse({},404);
      if (url.endsWith('/validate-batch')) return preview();
      if (url.includes('/zone-c/files?')) return makeJsonResponse({ code: 'OK', data: {
        selected_file: { project_id: detail.project_id, file_path: path, yaml_content: '关联原文' },
      } });
      const data = url.endsWith(detail.proposal_id) ? detail : { items: [detail] };
      return makeJsonResponse({ code: 'OK', data });
    });
    vi.stubGlobal('fetch', fetchMock);
    const view = render(<DistillationReviewPanel canAlign project={WAREHOUSE_PROJECT} subView="all" onUnauthorized={onUnauthorized} />);
    await user.click(await screen.findByTestId('distill-item-prop_git_1'));
    await user.click(await screen.findByTestId('tab-review-files'));
    await user.type(screen.getByLabelText('关联文件路径'), path);
    await user.click(screen.getByText('加入现有文件'));
    await user.click(screen.getByText('预览整份修订'));
    expect(await screen.findByText('审校差异')).toBeVisible();
    return { user, fetchMock, onUnauthorized, view, preview };
  }

  it('invalidates the preview before rechecking and preserves edits after a transient failure', async () => {
    const { user, fetchMock } = await openJointDraft();
    let resolve!: (res: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise(done => { resolve = done; }));
    await user.click(screen.getByText('预览整份修订'));
    expect(screen.queryByText('联合送审')).not.toBeInTheDocument();
    expect(screen.queryByText('审校差异')).not.toBeInTheDocument();
    resolve(makeJsonResponse({ code: 'OFFLINE', message: '无法复验' }, 503));
    expect(await screen.findByText('无法复验')).toBeVisible();
    expect(screen.getByDisplayValue('关联原文')).toBeVisible();
    expect(screen.queryByText('联合送审')).not.toBeInTheDocument();
  });

  it.each(['预览整份修订', '加入现有文件', '联合送审'].flatMap(action =>
    [401, 403].map(status => ({ action, status })),
  ))(
    'clears inaccessible revision and edits after $action returns $status', async ({ action, status }) => {
      const { user, fetchMock, onUnauthorized } = await openJointDraft();
      if (action === '加入现有文件') await user.type(screen.getByLabelText('关联文件路径'), 'ontology/test.ontology.yaml');
      fetchMock.mockResolvedValueOnce(makeJsonResponse({
        code: 'DENIED', message: '访问已失效', request_id: 'denied',
      }, status));
      await user.click(screen.getByText(action));
      await waitFor(() => expect(screen.queryByText('联合送审')).not.toBeInTheDocument());
      expect(screen.queryByText('审校差异')).not.toBeInTheDocument();
      expect(screen.queryByDisplayValue('关联原文')).not.toBeInTheDocument();
      expect(screen.queryByTestId('textarea-distill-yaml')).not.toBeInTheDocument();
      expect(screen.queryByTestId('distill-item-prop_git_1')).not.toBeInTheDocument();
      expect(onUnauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
    },
  );

  it('ignores a late joint submission after switching projects', async () => {
    const { user, fetchMock, view, onUnauthorized } = await openJointDraft();
    let resolve!: (res: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise(done => { resolve = done; }));
    await user.click(screen.getByText('联合送审'));
    fetchMock.mockImplementation(async url => url.includes('/inbox') ? makeJsonResponse({},404) : makeJsonResponse({ code: 'OK', data: { items: [] } }));
    view.rerender(<DistillationReviewPanel canAlign project={{ ...WAREHOUSE_PROJECT, project_id: 'other' }} subView="all" onUnauthorized={onUnauthorized} />);
    await screen.findByTestId('distill-queue-empty');
    setStoredAccessToken('later-session');
    await act(async () => { resolve(makeJsonResponse({ code: 'DENIED', message: '已失效' }, 401)); });
    expect(onUnauthorized).not.toHaveBeenCalled();
    expect(getStoredAccessToken()).toBe('later-session');
    expect(screen.getByTestId('distill-queue-empty')).toBeVisible();
  });

  it('commits approved revision atomically, displays build job, and preserves local edits on 409 BASE_COMMIT_STALE', async () => {
    let state: {
      status: string;
      commitStatus: string | null;
      committedSha: string | null;
      buildJobId: string | null;
      commitErrorCode: string | null;
      commitErrorMessage: string | null;
    } = {
      status: 'approved',
      commitStatus: 'queued',
      committedSha: null,
      buildJobId: null,
      commitErrorCode: null,
      commitErrorMessage: null,
    };
    let nextCommitShouldConflict = true;

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = init?.method ?? 'GET';

      if (url.includes('/api/v1/distillation/proj_air/items?') || url.endsWith('/items')) {
        const d = makeProposalDetail(state);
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
                manifest_version: d.manifest_version,
                manifest_sha256: d.manifest_sha256,
                file_count: d.file_count,
                file_paths: d.file_paths,
                affected_metrics: d.affected_metrics,
                unresolved_ambiguities_count: 0,
                blocking_count: 0,
                commit_status: d.commit_status,
                committed_sha: d.committed_sha,
                build_job_id: d.build_job_id,
                created_by_username: d.created_by_username,
                approved_revision: d.approved_revision,
                created_at: d.created_at,
                updated_at: d.updated_at,
              },
            ],
          },
          request_id: 'req_list',
        });
      }

      if (url.endsWith('/items/prop_git_1') && method === 'GET') {
        return makeJsonResponse({
          ok: true,
          code: 'OK',
          data: makeProposalDetail(state),
          request_id: 'req_detail',
        });
      }

      if (url.endsWith('/zone-c/commits') && method === 'POST') {
        if (nextCommitShouldConflict) {
          nextCommitShouldConflict = false;
          state = {
            status: 'pending_review',
            commitStatus: 'conflict',
            committedSha: null,
            buildJobId: null,
            commitErrorCode: 'BASE_COMMIT_STALE',
            commitErrorMessage: 'Base commit drifted; human edits preserved',
          };
          return makeJsonResponse(
            {
              ok: false,
              code: 'BASE_COMMIT_STALE',
              message: 'Base commit drifted; human edits preserved',
              request_id: 'req_409',
            },
            409,
          );
        }
        state = {
          status: 'approved',
          commitStatus: 'committed',
          committedSha: 'a'.repeat(40),
          buildJobId: 'job_s07_build_1',
          commitErrorCode: null,
          commitErrorMessage: null,
        };
        return makeJsonResponse({
          ok: true,
          code: 'OK',
          data: {
            commit_run_id: 'zcr_1',
            project_id: 'proj_air',
            proposal_id: 'prop_git_1',
            revision: 1,
            status: 'committed',
            commit_sha: 'a'.repeat(40),
            parent_commit_sha: 'base_sha_1234',
            base_c_commit: 'base_sha_1234',
            manifest_version: 'v1',
            manifest_sha256: `man_${'a'.repeat(60)}`,
            evidence_sha256: `ev_${'b'.repeat(61)}`,
            file_paths: ['ontology/air.ontology.yaml'],
            commit_message: 'commit msg',
            commit_job_id: 'job_commit_1',
            build_job_id: 'job_s07_build_1',
            recovered_from_git: false,
            idempotent_replay: false,
            created_at_utc: '2026-12-15T00:10:00Z',
            updated_at_utc: '2026-12-15T00:11:00Z',
            committed_at_utc: '2026-12-15T00:11:00Z',
          },
          request_id: 'req_commit_ok',
        });
      }

      if (url.endsWith('/decide') && method === 'POST') {
        state = {
          status: 'approved',
          commitStatus: 'queued',
          committedSha: null,
          buildJobId: null,
          commitErrorCode: null,
          commitErrorMessage: null,
        };
        return makeJsonResponse({
          ok: true,
          code: 'OK',
          data: makeProposalDetail(state),
          request_id: 'req_decide_ok',
        });
      }

      return makeJsonResponse({ ok: false, code: 'NOT_FOUND', message: url, request_id: 'req_404' }, 404);
    });

    vi.stubGlobal('fetch', fetchMock);
    const user = userEvent.setup();
    render(<DistillationReviewPanel canAlign project={WAREHOUSE_PROJECT} subView="all" />);
    expect(await screen.findByTestId('distill-commit-badge-prop_git_1')).toHaveTextContent('提交已排队');
    expect(screen.getByTestId('distill-blocking-badge-prop_git_1')).toHaveClass('sr-only');
    await user.click(screen.getByTestId('distill-item-prop_git_1'));

    await waitFor(() => {
      expect(screen.getByTestId('commit-status-card')).toBeInTheDocument();
      expect(screen.getByTestId('commit-status-value')).toHaveTextContent('提交已排队');
    });


    // Type local unsaved edit in Files tab before triggering a conflicting commit
    await user.click(screen.getByTestId('tab-review-files'));
    const yamlArea = screen.getByTestId('textarea-distill-yaml') as HTMLTextAreaElement;
    await user.type(yamlArea, '\n# manual note preserved');

    // Commit on Overview hits 409 BASE_COMMIT_STALE -> displays conflict banner & preserves draft
    await user.click(screen.getByTestId('tab-review-overview'));
    await user.click(screen.getByTestId('btn-commit-approved-revision'));
    await waitFor(() => {
      expect(screen.getByTestId('commit-conflict-banner')).toBeInTheDocument();
    });
    expect(screen.getByTestId('commit-conflict-banner')).toHaveTextContent('BASE_COMMIT_STALE');

    // Jump via conflict CTA to Files tab and verify manual YAML edit was preserved
    await user.click(screen.getByTestId('btn-rebase-preserve-draft'));
    expect((screen.getByTestId('textarea-distill-yaml') as HTMLTextAreaElement).value).toContain(
      '# manual note preserved',
    );

    // The saved revision may only be approved after explicitly dropping local changes.
    expect(screen.getByTestId('btn-distill-approve')).toBeDisabled();
    await user.click(screen.getByText('撤销未保存修改'));
    expect((screen.getByTestId('textarea-distill-yaml') as HTMLTextAreaElement).value).not.toContain('# manual note preserved');
    await user.click(screen.getByTestId('tab-review-overview'));
    await waitFor(() => {
      expect(screen.getByTestId('btn-distill-approve')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('btn-distill-approve'));
    await user.click(screen.getByLabelText('已核对 ontology/air.ontology.yaml'));
    await user.click(screen.getByRole('button',{name:'仅批准，等待提交'}));
    await waitFor(() => {
      expect(screen.getByTestId('btn-commit-approved-revision')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('btn-commit-approved-revision'));
    await waitFor(() => {
      expect(screen.getByTestId('committed-git-sha')).toHaveTextContent('a'.repeat(40));
    });
    expect(screen.getByTestId('commit-build-job-id')).toHaveTextContent('job_s07_build_1');
    expect(screen.getByTestId('committed-git-sha').closest('details')).toHaveProperty('open', false);
    expect(screen.getByTestId('commit-build-job-id').closest('details')).toHaveProperty('open', false);
  });
});
