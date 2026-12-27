import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import type { PublishedCatalog } from '../lib/semanticsApi';
import type { DistillationProposalDetail } from '../lib/distillationApi';
import { PublishedModels } from './NativeModels';
import { EvidenceChanges, PublishedRevision } from './EvidenceRelease';
import { JointRevision, ScenarioDelivery } from './ScenarioReview';
import { jsonResponse, okResponse } from '../test/httpFixtures';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const initial = 'a'.repeat(64);
const refreshed = 'b'.repeat(64);
const proposal: DistillationProposalDetail = {
  project_id: 'proj_dw', proposal_id: 'replacement', current_revision: 1, source: 'manual', status: 'pending_review',
  title: '换证', summary: '', decision_rationale: '', manifest_sha256: initial, evidence_sha256: refreshed, manifest_version: 'v1',
  base_commits: {}, linked_draft_id: null, ambiguous_candidates: [], affected_metrics: [], evidence_refs: [], field_pairs: [],
  clarifications: {}, revisions: [], decisions: [], files: [], file_count: 0, file_paths: [], approved_revision: null,
  approved_at: null, approved_by_username: null, rejected_at: null, rejected_by_username: null, rejected_reason: null,
  rejected_revision: null, created_by_user_id: 'editor', created_by_username: 'editor', created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z', synthesis_blocked: false, alignment_generated: false, semantic_diff_status: 'empty', blocking_count: 0,
  unresolved_pending_count: 0, unresolved_ambiguities_count: 0, open_conflicts_count: 0,
};

it('切换修订后旧的发布核对 403 不会清除新修订', async () => {
  let resolve!: (response: Response) => void;
  const pending = new Promise<Response>(done => { resolve = done; });
  const onDenied = vi.fn();
  vi.stubGlobal('fetch', vi.fn(() => pending));
  const view = (revision: number) => <PublishedRevision projectId="proj_dw" proposal="replacement" revision={revision} onDenied={onDenied} />;
  const app = render(view(1));
  fireEvent.click(screen.getByText('核对当前发布与获批修订'));
  app.rerender(view(2));
  await act(async () => resolve(jsonResponse({code:'DENIED', message:'无权读取', request_id:'old'}, 403)));
  expect(onDenied).not.toHaveBeenCalled();
  expect(screen.queryByRole('status')).toBeNull();
});

it('独立使用联合修订时由组件保留路径和文件编辑', async () => {
  const path = 'ontology/extra.yaml';
  vi.stubGlobal('fetch', vi.fn(async () => okResponse('extra', {selected_file: {project_id:proposal.project_id, file_path:path, yaml_content:'原文'}})));
  render(<JointRevision detail={proposal} edits={{}} busy={false} onDenied={vi.fn()} submit={vi.fn()} />);
  fireEvent.change(screen.getByLabelText('关联文件路径'), {target:{value:path}});
  fireEvent.click(screen.getByText('加入现有文件'));
  const editor = await screen.findByLabelText(path);
  expect(screen.getByLabelText('关联文件路径')).toHaveValue('');
  fireEvent.change(editor, {target:{value:'修订'}});
  expect(editor).toHaveValue('修订');
  fireEvent.click(screen.getByText('移出修订'));
  expect(screen.queryByLabelText(path)).toBeNull();
});

function catalog(release_id: string, evidence_base_sha256: string | null, entity_ref: string, section_anchor: string | null): PublishedCatalog {
  return { release_id, commit_sha: '1'.repeat(40), build_contract_version: 's17.5', evidence_base_sha256, evidence_sha256: initial,
    items: [{ entity_ref, file_path: section_anchor ? 'knowledge/air/flow.md' : 'semantic_models/air.semantic_model.yaml', definition: {}, display_name: '结算' }],
    evidence_manifest: [{ entity_ref, section_anchor, definition_sha256: initial, proposal_id: `approval-${release_id}`, revision: 2, source_evidence_sha256: refreshed, evidence_sha256: initial }] };
}

it.each([false, true])('preserves section order and never mixes evidence between assets, reversed=%s', async reversed => {
  const first = catalog('current', initial, 'knowledge:air__one', 'p1');
  const second = catalog('current', initial, 'knowledge:air__two', 'p2');
  const evidence = [...first.evidence_manifest, ...second.evidence_manifest,
    { ...first.evidence_manifest[0], section_anchor: 'p3' }];
  const data = { ...first, items: [...first.items, ...second.items],
    evidence_manifest: reversed ? evidence.reverse() : evidence };
  vi.stubGlobal('fetch', async () => Response.json({ code: 'OK', data }));
  const user = userEvent.setup();
  render(<PublishedModels projectId="proj_dw" />);
  await user.click(screen.getByText('读取发布'));
  for (const asset of data.items) {
    const summary = await screen.findByText('结算 · ' + asset.entity_ref);
    await user.click(summary);
    const labels = summary.closest('details')!.querySelectorAll(':scope > details > summary');
    expect(Array.from(labels, label => label.textContent)).toEqual(
      evidence.filter(row => row.entity_ref === asset.entity_ref).map(row => '更换依据 ' + row.section_anchor),
    );
  }
});

it.each([['metric:air__gmv', null], ['knowledge:air__flow', 'p1']] as const)('compares approvals and submits only sources for %s', async (entity_ref, section_anchor) => {
  const user = userEvent.setup();
  const requests: unknown[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const release_id = url.includes('release_id=old') ? 'old' : 'new';
    const response = catalog(release_id, release_id === 'old' ? null : requests.length ? refreshed : initial, entity_ref, section_anchor);
    if (url.endsWith('/proposals')) requests.push(JSON.parse(String(init.body)));
    const conflict = url.endsWith('/proposals') && requests.length === 1;
    return new Response(JSON.stringify({code: conflict ? 'EVIDENCE_BASE_CHANGED' : 'OK', request_id: 'id', message: conflict ? '请重新核对' : 'success',
      data: conflict ? null : url.endsWith('/proposals') ? proposal : response}), {status:conflict ? 409 : 200});
  });
  render(<PublishedModels projectId="proj_dw" />);
  await user.type(screen.getByLabelText('对比发布号'), 'old{Enter}');
  expect(await screen.findByText(/approval-old rev 2/)).toBeVisible();
  expect(screen.getByText(/approval-new rev 2/)).toBeVisible();
  await user.click(screen.getByText(/结算 ·/));
  await user.click(screen.getByText(/更换依据/));
  await user.type(screen.getByLabelText('来源文档 ID'), 'doc_a');
  await user.type(screen.getByLabelText('来源版本'), 'ver_a');
  await user.click(screen.getByText('仅送审证据'));
  expect(await screen.findByText('请重新核对')).toBeVisible();
  expect(screen.getByText('仅送审证据')).toBeDisabled();
  expect(requests[0]).toMatchObject({evidence_base_sha256:initial});
  await user.click(screen.getByText('刷新审批基准'));
  expect(await screen.findByText(/基准已刷新/)).toBeVisible();
  expect(screen.getByLabelText('来源文档 ID')).toHaveValue('doc_a');
  expect(screen.getByLabelText('来源版本')).toHaveValue('ver_a');
  await user.click(screen.getByText('仅送审证据'));
  expect(await screen.findByText('已单独送审 replacement')).toBeVisible();
  const span = {doc_id:'doc_a',version_id:'ver_a',start_line:1,end_line:1};
  expect(requests[1]).not.toHaveProperty('files');
  expect(requests[1]).toMatchObject({evidence_release_id:'new', evidence_base_sha256: refreshed, ...(section_anchor ? {
    topic_bindings:[{knowledge_ref:entity_ref,section_anchor,content_sha256:initial,source_evidence_refs:[span]}],
  } : {evidence_items:[{target_ref:entity_ref,...span}]})});
});

it.each(['old', 'readonly'])('hides replacement when the catalog has no writable base (%s)', async id => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', async () => Response.json({code:'OK',message:'success',request_id:'read',data:catalog(id,null,'metric:air__gmv',null)}));
  render(<PublishedModels projectId="proj_dw" />);
  if (id === 'old') await user.type(screen.getByLabelText('发布号'), id);
  await user.click(screen.getByText('读取发布'));
  await user.click(await screen.findByText(/结算 ·/));
  expect(screen.queryByText(/更换依据/)).toBeNull();
});

it('shows removed and added sources separately from approval and publication', () => {
  const impact_summary = {evidence_only:true,evidence_changes:[{entity_ref:'metric:air__gmv', previous_proposal_id:'first',previous_revision:1,added:['new'],removed:['old']}]};
  render(<><EvidenceChanges impact={impact_summary}/><ScenarioDelivery refresh={()=>{}} detail={{status:'approved',approved_by_username:'审校人',commit_status:'evidence_only',impact_summary,
    delivery:{effective:true,eligibility:'unknown',evidence_only:true,current_release:'published',state:'succeeded'}}}/></>);
  expect(screen.getByText('移除依据 · old')).toBeVisible();
  expect(screen.getByText('新增依据 · new')).toBeVisible();
  expect(screen.getByText('交付进度 · 已生效')).toBeVisible();
  expect(screen.getByText(/已批准 审校人/)).toBeVisible();
});
