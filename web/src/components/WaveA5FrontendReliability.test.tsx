import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { proposalReceiptPending, type DistillationProposalDetail } from '../lib/distillationApi';
import type { ApiResult } from '../lib/apiClient';
import { deferredResponse, okResponse } from '../test/httpFixtures';
import { catalogWarehouse } from '../test/projectFixtures';
import { DistillationReviewPanel } from './DistillationReviewPanel';
import { NativeEditor } from './NativeModels';
import { withEntries } from './ScenarioForm';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project = catalogWarehouse();
const ok = (data: unknown) => okResponse('wave-a5', data, 'OK');
const keyOf = (init: RequestInit) => new Headers(init.headers).get('Idempotency-Key');

function fullReceipt(proposal_id: string, project_id = project.project_id) {
  return {
    proposal_id,
    project_id,
    source: 'manual',
    status: 'pending_review',
    current_revision: 1,
    title: '核实送审',
    summary: '',
    decision_rationale: '',
    linked_draft_id: null,
    manifest_version: 'v1',
    manifest_sha256: 'a'.repeat(64),
    base_commits: {},
    file_count: 1,
    file_paths: ['ontology/air.ontology.yaml'],
    affected_metrics: [],
    unresolved_ambiguities_count: 0,
    created_by_user_id: 'u1',
    created_by_username: 'alice',
    approved_revision: null,
    approved_by_username: null,
    approved_at: null,
    rejected_revision: null,
    rejected_by_username: null,
    rejected_reason: null,
    rejected_at: null,
    created_at: '2026-12-28T00:00:00Z',
    updated_at: '2026-12-28T00:00:00Z',
    evidence_refs: [],
    evidence_items: [],
    field_pairs: [],
    ambiguous_candidates: [],
    conflicts: [],
    pending_items: [],
    revision_sources: [],
    related_cases: [],
    join_reports: {},
    impact_summary: {},
    clarifications: {},
    files: [
      {
        file_path: 'ontology/air.ontology.yaml',
        operation: 'update',
        layer: 'ontology',
        yaml_content: 'name: air\n',
        diff_text: '@@ -1 +1 @@\n+name: air',
      },
    ],
    revisions: [{ revision: 1, summary_note: '初始提交' }],
    decisions: [],
  } as unknown as DistillationProposalDetail;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('proposalReceiptPending table-driven verification', () => {
  const baseResult = (
    overrides: Partial<ApiResult<DistillationProposalDetail>>,
  ): ApiResult<DistillationProposalDetail> => ({
    ok: true,
    kind: 'ok',
    httpStatus: 200,
    code: 'OK',
    message: 'OK',
    requestId: 'req_1',
    fieldErrors: [],
    data: fullReceipt('p1'),
    ...overrides,
  });

  it.each([
    ['complete receipt', baseResult({}), false],
    ['aborted request', baseResult({ ok: false, aborted: true, httpStatus: 0, data: null }), false],
    ['definite 422 rejection', baseResult({ ok: false, httpStatus: 422, data: null }), false],
    ['definite 409 conflict', baseResult({ ok: false, httpStatus: 409, code: 'SEMANTIC_BASE_COMMIT_CONFLICT', data: null }), false],
    ['retryable 409 FEEDBACK_CHANGED', baseResult({ ok: false, httpStatus: 409, code: 'FEEDBACK_CHANGED', data: null }), true],
    ['malformed empty 409 INVALID_RESPONSE', baseResult({ ok: false, httpStatus: 409, code: 'INVALID_RESPONSE', data: null }), true],
    ['network failure (status 0)', baseResult({ ok: false, httpStatus: 0, data: null }), true],
    ['timeout (408)', baseResult({ ok: false, httpStatus: 408, data: null }), true],
    ['rate-limited (429)', baseResult({ ok: false, httpStatus: 429, data: null }), true],
    ['server 503', baseResult({ ok: false, httpStatus: 503, data: null }), true],
    ['missing project_id', baseResult({ data: { proposal_id: 'p1' } as unknown as DistillationProposalDetail }), true],
    ['wrong project_id', baseResult({ data: fullReceipt('p1', 'other_proj') }), true],
    ['blank proposal_id', baseResult({ data: fullReceipt('   ') }), true],
    ['missing current_revision', baseResult({ data: { ...fullReceipt('p1'), current_revision: 0 } }), true],
    ['file_count mismatch with files', baseResult({ data: { ...fullReceipt('p1'), file_count: 1, files: [] } }), true],
    ['missing files array', baseResult({ data: { ...fullReceipt('p1'), files: undefined as never } }), true],
    ['null element in files', baseResult({ data: { ...fullReceipt('p1'), files: [null as never] } }), true],
    ['file missing diff_text', baseResult({ data: { ...fullReceipt('p1'), files: [{ file_path: 'a.yaml', operation: 'update', yaml_content: 'a: 1' } as never] } }), true],
    ['null element in revisions', baseResult({ data: { ...fullReceipt('p1'), revisions: [null as never] } }), true],
    ['revision missing summary_note', baseResult({ data: { ...fullReceipt('p1'), revisions: [{ revision: 1 } as never] } }), true],
    ['non-string revision summary_note', baseResult({ data: { ...fullReceipt('p1'), revisions: [{ revision: 1, summary_note: {} } as never] } }), true],
    ['null element in decisions', baseResult({ data: { ...fullReceipt('p1'), decisions: [null as never] } }), true],
    ['decision non-int revision', baseResult({ data: { ...fullReceipt('p1'), decisions: [{ decision_id: 'd1', action: 'reject', revision: {}, comment: '', reviewer_username: 'a', created_at: '2026-12-28T00:00:00Z' } as never] } }), true],
    ['non-string decision comment', baseResult({ data: { ...fullReceipt('p1'), decisions: [{ decision_id: 'd1', action: 'reject', revision: 1, comment: {}, reviewer_username: 'a', created_at: '2026-12-28T00:00:00Z' } as never] } }), true],
    ['null element in revision_sources', baseResult({ data: { ...fullReceipt('p1'), revision_sources: [null as never] } }), true],
    ['null element in pending_items', baseResult({ data: { ...fullReceipt('p1'), pending_items: [null as never] } }), true],
    ['pending_item non-string resolution_note', baseResult({ data: { ...fullReceipt('p1'), pending_items: [{ description: 'x', status: 'RESOLVED', resolution_note: {} } as never] } }), true],
    ['conflict non-string resolution_rationale', baseResult({ data: { ...fullReceipt('p1'), conflicts: [{ status: 'resolved', resolution_rationale: {} } as never] } }), true],
    ['conflict non-string side_a.claim', baseResult({ data: { ...fullReceipt('p1'), conflicts: [{ side_a: { claim: {} } } as never] } }), true],
    ['impact_summary null reverse_dependencies', baseResult({ data: { ...fullReceipt('p1'), impact_summary: { reverse_dependencies: [null] } as never } }), true],
    ['impact_summary malformed topic_evidence', baseResult({ data: { ...fullReceipt('p1'), impact_summary: { topic_evidence: [{}] } as never } }), true],
    ['null element in related_cases', baseResult({ data: { ...fullReceipt('p1'), related_cases: [null as never] } }), true],
    ['null element in ambiguous_candidates', baseResult({ data: { ...fullReceipt('p1'), ambiguous_candidates: [null as never] } }), true],
    ['ambiguous_candidates non-string old_field', baseResult({ data: { ...fullReceipt('p1'), ambiguous_candidates: [{ old_field: {} } as never] } }), true],
    ['null entry in join_reports', baseResult({ data: { ...fullReceipt('p1'), join_reports: { x: null } as never } }), true],
    ['empty entry in join_reports without scope', baseResult({ data: { ...fullReceipt('p1'), join_reports: { x: {} } as never } }), true],
    ['null element in semantic_diffs', baseResult({ data: { ...fullReceipt('p1'), semantic_diff_status: 'ready', semantic_diffs: [null as never] } }), true],
    ['empty revisions array', baseResult({ data: { ...fullReceipt('p1'), revisions: [] } }), true],
    ['mismatched revision history', baseResult({ data: { ...fullReceipt('p1'), revisions: [{ revision: 2, summary_note: '' } as never] } }), true],
  ])('classifies %s as pending=%s', (_label, res, expected) => {
    expect(proposalReceiptPending(res, project.project_id)).toBe(expected);
  });
});

async function openProposal(succeedOnAttempt?: number) {
  const posts: RequestInit[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.endsWith('/proposals')) {
      posts.push(init);
      if (succeedOnAttempt && posts.length >= succeedOnAttempt) {
        return ok(fullReceipt(`p-${posts.length}`));
      }
      if (posts.length === 1) throw new TypeError('lost response');
      if (posts.length === 2) return Response.json({ code: 'RATE_LIMITED' }, { status: 429 });
      if (posts.length === 3) return ok({ ...fullReceipt('p1'), impact_summary: { reverse_dependencies: [null] } });
      return ok({ proposal_id: 'partial-only' });
    }
    return ok({ items: [], total: 0 });
  });
  render(<DistillationReviewPanel project={project} subView="all" canAlign onUnauthorized={vi.fn()} />);
  fireEvent.click(await screen.findByTestId('btn-open-new-proposal'));
  return posts;
}

const change = (field: string, value: string) =>
  fireEvent.change(screen.getByTestId('create-proposal-' + field), { target: { value } });
const submit = () => fireEvent.click(screen.getByTestId('btn-submit-create-proposal'));

it('retries lost, 429, nested-malformed, and incomplete review receipts under one key until edited', async () => {
  const posts = await openProposal();
  change('title', '核实送审');
  for (let i = 1; i <= 4; i++) {
    submit();
    await waitFor(() => expect(screen.getByTestId('btn-submit-create-proposal')).toBeEnabled());
    expect(posts).toHaveLength(i);
    expect(screen.getAllByText(/待核实/).length).toBeGreaterThan(0);
    expect(screen.getByTestId('create-proposal-title')).toHaveValue('核实送审');
  }
  expect(keyOf(posts[0])).toBeTruthy();
  expect(new Set(posts.map(keyOf)).size).toBe(1);
  change('title', '另一份提案');
  submit();
  await waitFor(() => expect(posts).toHaveLength(5));
  expect(keyOf(posts[4])).not.toBe(keyOf(posts[0]));
});

it('discards alignment fields on channel switch and clears fields + rotates key directly after alignment success', async () => {
  const posts = await openProposal(1);
  // First verify switching away from b_zone_alignment strips field_pairs from the actual manual POST.
  change('source', 'b_zone_alignment');
  change('old-field', 'old');
  change('new-field', 'new');
  change('source', 'manual');
  expect(screen.queryByTestId('create-proposal-old-field')).toBeNull();
  submit();
  await waitFor(() => expect(posts).toHaveLength(1));
  expect(JSON.parse(String(posts[0].body)).field_pairs).toBeUndefined();

  // Reopen, switch to b_zone_alignment, and submit with field pairs.
  fireEvent.click(await screen.findByTestId('btn-open-new-proposal'));
  change('source', 'b_zone_alignment');
  expect(screen.getByTestId('create-proposal-old-field')).toHaveValue('');
  change('old-field', 'legacy_col');
  change('new-field', 'current_col');
  submit();
  await waitFor(() => expect(posts).toHaveLength(2));
  expect(JSON.parse(String(posts[1].body)).field_pairs).toHaveLength(1);

  // Reopen immediately without switching channel or editing: fields must already be cleared
  // and submitting immediately must rotate to a fresh idempotency key.
  fireEvent.click(await screen.findByTestId('btn-open-new-proposal'));
  expect(screen.getByTestId('create-proposal-source')).toHaveValue('b_zone_alignment');
  expect(screen.getByTestId('create-proposal-old-field')).toHaveValue('');
  expect(screen.getByTestId('create-proposal-new-field')).toHaveValue('');
  submit();
  await waitFor(() => expect(posts).toHaveLength(3));
  expect(keyOf(posts[2])).toBeTruthy();
  expect(keyOf(posts[2])).not.toBe(keyOf(posts[1]));
  expect(JSON.parse(String(posts[2].body)).field_pairs).toEqual([]);
});

it('keeps the native preview, frozen payload, and request key across 429, 409 FEEDBACK_CHANGED, incomplete receipt, mode toggle, and identical YAML re-import', async () => {
  const posts: { key: string | null; body: string }[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.endsWith('/proposals')) {
      posts.push({ key: keyOf(init), body: String(init.body) });
      if (posts.length === 1) throw new TypeError('offline');
      // 429 rate-limit must keep frozen payload and idempotency key intact.
      if (posts.length === 2) return Response.json({ code: 'RATE_LIMITED', message: 'busy' }, { status: 429 });
      // Retryable 409 FEEDBACK_CHANGED must keep frozen payload and idempotency key intact.
      if (posts.length === 3) return Response.json({ code: 'FEEDBACK_CHANGED', message: 'feedback synced' }, { status: 409 });
      // Empty/malformed 409 (INVALID_RESPONSE) must ALSO keep frozen payload and idempotency key intact!
      if (posts.length === 4) return new Response('', { status: 409 });
      // Incomplete receipt (join_reports without scope) must stay pending and never crash.
      if (posts.length === 5) return ok({ ...fullReceipt('p1'), join_reports: { x: {} } });
      return ok(fullReceipt('p1'));
    }
    const req = JSON.parse(String(init.body));
    return ok({
      valid: true,
      manifest_sha256: 'a'.repeat(64),
      files_summary: req.files.map((f: { file_path: string; yaml_content?: string }) => ({
        file_path: f.file_path,
        structured_doc: { name: 'air', converted: true },
        normalized_yaml: f.yaml_content ?? 'name: air\n',
      })),
    });
  });
  const { container } = render(
    <NativeEditor detail={null} projectId={project.project_id} knowledgeOnly={false} close={vi.fn()} />,
  );
  fireEvent.click(screen.getByText('预览校验'));
  const send = screen.getByText('保存草稿并送审');
  await waitFor(() => expect(send).toBeEnabled());
  // Attempt 1: network drop -> pending
  fireEvent.click(send);
  await screen.findByText(/待核实/);
  // Re-import the exact identical YAML content -> must NOT reset preview or idempotency key!
  const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
  const originalYaml = JSON.parse(posts[0].body).files[0].yaml_content as string;
  fireEvent.change(fileInput, { target: { files: [new File([originalYaml], 'air.ontology.yaml')] } });
  await waitFor(() => expect(send).toBeEnabled());
  // Attempt 2: HTTP 429 -> STILL pending (same key & payload, preview preserved!)
  fireEvent.click(send);
  await waitFor(() => expect(posts).toHaveLength(2));
  expect(send).toBeEnabled();
  // Attempt 3: HTTP 409 FEEDBACK_CHANGED -> STILL pending (same key & payload, preview preserved!)
  fireEvent.click(send);
  await waitFor(() => expect(posts).toHaveLength(3));
  expect(send).toBeEnabled();
  // Attempt 4: empty-body 409 (INVALID_RESPONSE) -> STILL pending (same key & payload!)
  fireEvent.click(send);
  await waitFor(() => expect(posts).toHaveLength(4));
  expect(send).toBeEnabled();
  // Attempt 5: malformed join_reports:{x:{}} -> STILL pending (same key & payload)
  fireEvent.click(send);
  await waitFor(() => expect(posts).toHaveLength(5));
  expect(screen.queryByText(/草稿已送审/)).toBeNull();
  expect(send).toBeEnabled();
  // Switch YAML -> Form without editing content, then retry -> MUST reuse frozen payload and key!
  fireEvent.click(screen.getByRole('button', { name: '表单' }));
  await waitFor(() => expect(screen.getByRole('button', { name: '表单' })).toHaveAttribute('aria-pressed', 'true'));
  await waitFor(() => expect(send).toBeEnabled());
  fireEvent.click(send);
  await screen.findByText(/草稿已送审 · p1/);
  expect(posts).toHaveLength(6);
  expect(posts[0].key).toBeTruthy();
  expect(posts.map((p) => p.key)).toEqual(Array(6).fill(posts[0].key));
  for (let i = 1; i < posts.length; i++) expect(posts[i].body).toBe(posts[0].body);
});

it('keeps the ontology editor mounted during refresh and reloads the saved proposal on conflict', async () => {
  const path = 'ontology/air.ontology.yaml';
  const scenario = { ref: 'scenario:air__adp', display_name: '机票 ADP', description: '交易分析' };
  const doc = (display_name: string) => withEntries({ name: 'air' }, [{ ...scenario, display_name }]);
  const file = { file_path: path, commit_sha: 'c1', validation: { valid: true }, structured_doc: doc(scenario.display_name), yaml_content: 'source' };
  const catalog = () => ok({ items: { items: [file] }, current_head: 'c1', selected_file: file });
  const refresh = deferredResponse();
  const reads: URLSearchParams[] = [];
  const saves: RequestInit[] = [];
  let refreshing = false;
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const query = new URL(url, location.origin).searchParams;
    if (url.includes('/scenario-editor')) {
      reads.push(query);
      const id = query.get('proposal_id');
      return ok({ project_id: project.project_id, file_path: path, scenario_ref: scenario.ref,
        base_commit: 'c1', operation: 'update', proposal_id: id, revision: id ? 2 : 0, choices: [],
        structured_doc: doc(id ? '最新修订' : scenario.display_name), yaml_content: '' });
    }
    if (url.includes('/entities?')) {
      const item = { ...file, entity_ref: scenario.ref, entity_kind: 'scenario', display_name: scenario.display_name, tree_commit_sha: 'c1', structured_payload: scenario };
      return ok({ items: { items: [item] }, selected_entity: item });
    }
    if (url.endsWith('/validate-batch')) return ok({ valid: true, base_c_commit: 'c1', files_summary: [] });
    if (url.endsWith('/drafts')) {
      saves.push(init);
      return saves.length === 1 ? ok({ proposal_id: 'p1', revision: 1 }) :
        Response.json({ code: 'REVISION_CONFLICT', message: '修订冲突' }, { status: 409 });
    }
    if (saves.length) {
      refreshing = true;
      return refresh.promise;
    }
    return catalog();
  });
  render(<MemoryRouter><ZoneCSemanticsPanel project={project} /></MemoryRouter>);
  fireEvent.click(await screen.findByTestId('zone-c-file-' + path));
  fireEvent.click(await screen.findByRole('button', { name: /机票 ADP/ }));
  fireEvent.click(await screen.findByText('编辑场景'));
  const input = await screen.findByLabelText('场景名称');
  async function save(name: string) {
    fireEvent.change(input, { target: { value: name } });
    fireEvent.click(screen.getByText('保存场景草稿'));
    fireEvent.click(await screen.findByText('确认送审'));
  }
  await save('草稿名称');
  await waitFor(() => expect(refreshing).toBe(true));
  expect(input).toBeInTheDocument();
  await act(async () => refresh.resolve(catalog()));
  expect(screen.getByLabelText('场景名称')).toHaveValue('草稿名称');
  await save('再次修改');
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  fireEvent.click(await screen.findByText('重载最新修订'));
  expect(JSON.parse(String(saves[1].body))).toMatchObject({ proposal_id: 'p1', expected_revision: 1 });
  await screen.findByDisplayValue('最新修订');
  expect(reads.slice(1).map(query => query.get('proposal_id'))).toEqual(['p1']);
});
