import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { projectFixture } from '../test/projectFixtures';
import { jsonResponse, okResponse } from '../test/httpFixtures';
import { previewResponse, decisionResponse, openSource } from '../test/reviewFixtures';
import { SIGNED_PREVIEW_TTL_MS } from '../lib/reviewPreview';
import { DistillationReviewPanel } from './DistillationReviewPanel';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { UnsavedChanges } from './UnsavedChanges';

const project = projectFixture({ project_id: 'dw', type: 'warehouse', name: '订单' });
const file = (layer: string) => ({
  file_path: `${layer}/orders.yaml`,
  layer,
  operation: 'update',
  content_sha256: `sha-${layer}`,
  yaml_content: `name: ${layer}`,
  structured_doc: { name: layer },
  diff_text: `+name: ${layer}`,
});
const proposal = {
  project_id: 'dw',
  proposal_id: 'a',
  title: '订单口径',
  source: 'manual',
  status: 'pending_review',
  current_revision: 1,
  manifest_sha256: 'manifest',
  evidence_sha256: 'evidence',
  files: [file('ontology')],
  revisions: [],
  decisions: [],
  evidence_refs: ['doc:1'],
  affected_metrics: [],
  file_paths: ['ontology/orders.yaml'],
  file_count: 1,
  base_commits: {},
  semantic_diff_status: 'empty',
  conflicts: [],
  pending_items: [],
  ambiguous_candidates: [],
  field_pairs: [],
  clarifications: {},
  blocking_count: 0,
};
const next = { ...proposal, proposal_id: 'b', title: '下一份口径' };
const ok = (value: unknown) => okResponse('review', value, 'OK');
const denied = (status: number) => jsonResponse({ code: 'REVIEW_CHANGED', message: '需要重新核对', request_id: 'r' }, status);
const approve = () => screen.getByTestId('btn-distill-approve');
const confirm = () => screen.getByTestId('btn-inline-confirm-approve');
const canvas = () => within(screen.getByTestId('distill-detail-panel'));
const check = () => within(screen.getByTestId('inline-final-check'));
const click = (element: HTMLElement) => fireEvent.click(element);
function start(
  extra: Record<string, unknown> = {},
  respond?: (path: string, init: RequestInit) => Response | Promise<Response> | undefined,
  protect = false
) {
  let current = { ...proposal, ...extra };
  const calls = vi.fn(async (url: string, init: RequestInit) => {
    const path = url.replace('/api/v1/distillation/dw/', '');
    if (path === 'inbox/summary') return ok({ actionable_total: 2, by_stage: {approval: 2}, by_source: {manual: 2} });
    const response = respond?.(path, init);
    if (response) return response;
    if (path.startsWith('inbox?')) return ok({
      items: [current, next].filter(item => item.status === 'pending_review').map(item => ({
        ...item, work_key: `proposal:${item.proposal_id}`, priority: 'P2', stage: 'approval',
        source_channels: [item.source], next_action: 'review_proposal', requires_action: true,
      })), page: 1, total_pages: 1, snapshot_id: 'inbox', by_source: {},
    });
    if (path.startsWith('items?'))
      return ok({
        items: [current, next].filter((row) => !path.includes('status=pending_review') || row.status === 'pending_review'),
        total: 2,
      });
    if (path === 'items/a') return ok(current);
    if (path === 'items/b') return ok(next);
    if (path === 'batch-decision/preview') return previewResponse(init);
    if (path === 'batch-decision') {
      current = { ...current, status: 'approved' };
      return decisionResponse('a');
    }
    return jsonResponse({}, 404);
  });
  vi.stubGlobal('fetch', calls);
  const onUnauthorized = vi.fn();
  const ui = (id = 'dw') => (
    <DistillationReviewPanel project={{ ...project, project_id: id }} subView="all" canAlign canReadBuilds onUnauthorized={onUnauthorized} />
  );
  const app = render(
    protect ? <RouterProvider router={createMemoryRouter([{ path: '/', element: <UnsavedChanges>{ui()}</UnsavedChanges> }])} /> : ui()
  );
  const requests = (suffix: string) => calls.mock.calls.filter(([url]) => url.endsWith(suffix)).map(([, init]) => JSON.parse(String(init.body)));
  return { requests, calls, onUnauthorized, switchProject: () => app.rerender(ui('another')) };
}
async function open() {
  click(await screen.findByTestId('distill-item-a'));
  await screen.findByRole('region', { name: '提案概览' });
}
async function ready() {
  click(approve());
  for (const input of check().queryAllByRole('checkbox')) click(input);
  await waitFor(() => expect(confirm()).toBeEnabled());
}
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it.each([false, true])('刷新按稳定事项定位新提案，清除旧核对操作，合并=%s', async merged => {
  let relink = false;
  start({}, path => {
    if (path.startsWith('inbox?')) {
      const item = relink ? next : proposal;
      return ok({snapshot_id:'new', page:1, total_pages:1, items:[{ ...item, work_key:`proposal:${item.proposal_id}`,
        case_id:relink && merged ? 'other' : 'stable', case_ids:['stable'], priority:'P1', stage:'approval',
        source_channels:['manual'], next_action:'review_proposal' }]});
    }
  });
  await open();
  await ready();
  relink = true;
  click(screen.getByTestId('btn-refresh-distill-queue'));
  expect(await screen.findByRole('heading',{name:next.title})).toBeVisible();
  expect(screen.getByTestId('distill-item-b')).toHaveAttribute('aria-pressed','true');
  expect(screen.queryByTestId('inline-final-check')).toBeNull();
});

it.each([{revision_sources:[{source_channel:'manual'}]}, {impact_summary:{merged_sources:['manual']}}])(
  '手工提交合并至迁移提案后打开对应修订 %j', async source => {
    const merged = {...proposal, ...source, source:'migration', proposal_id:'merged', current_revision:4, title:'合并后的口径',
      summary:'合并手工提交', revisions:[{revision:4,summary_note:'合并手工提交'}]};
    start({}, path => path === 'proposals' || path === 'items/merged' ? ok(merged) : undefined);
    click(screen.getByTestId('btn-open-new-proposal'));
    click(screen.getByTestId('btn-submit-create-proposal'));
    expect(await screen.findByRole('heading',{name:merged.title})).toBeVisible();
    expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 4');
  }
);

it('新建提案未保存时保护页面离开、Escape、遮罩及取消', async () => {
  const discard = vi.fn(() => false);
  vi.stubGlobal('confirm', discard);
  start({}, undefined, true);
  click(await screen.findByTestId('btn-open-new-proposal'));
  const title = screen.getByTestId('create-proposal-title');
  fireEvent.change(title, {target:{value:'草稿'}});
  const leave = new Event('beforeunload', {cancelable:true});
  window.dispatchEvent(leave);
  expect(leave.defaultPrevented).toBe(true);
  fireEvent.keyDown(title, {key:'Escape'});
  click(screen.getByRole('dialog').previousElementSibling as HTMLElement);
  click(screen.getByText('取消'));
  expect(discard).toHaveBeenCalledTimes(3);
  expect(title).toHaveValue('草稿');
  discard.mockReturnValue(true);
  click(screen.getByText('取消'));
  expect(screen.queryByRole('dialog')).toBeNull();
});

it('驳回失败保留原输入，再次提交前去除首尾空白', async () => {
  const { requests } = start({}, path => path.endsWith('/decide') ? denied(500) : undefined);
  await open();
  click(screen.getByText('驳回'));
  const input = screen.getByLabelText('驳回理由');
  fireEvent.change(input, {target:{value:'   '}});
  click(screen.getByText('确认驳回'));
  expect(requests('/decide')).toHaveLength(0);
  expect(input).toHaveAccessibleDescription('请填写驳回理由');
  fireEvent.change(input, {target:{value:'  缺凭证  '}});
  click(screen.getByText('确认驳回'));
  await screen.findByTestId('distill-action-error');
  expect(input).toHaveValue('  缺凭证  ');
  expect(requests('/decide')[0]).toMatchObject({comment:'缺凭证'});
});

it('重试构建仅沿用该提案失败任务的模式，确认后刷新待办', async () => {
  vi.stubGlobal('confirm', vi.fn(() => true));
  const { requests, calls } = start({status:'approved', commit_status:'committed', build_job_id:'job',
    delivery:{state:'failed', waiting_reason:'build_failed'}}, path => {
    if (path.includes('/jobs?page=1&')) return ok({items:[{job_id:'other'}],total_pages:2});
    if (path.includes('/jobs?page=2&')) return ok({items:[{job_id:'job', status:'failed', mode:'full'}], total_pages:2});
    if (path.endsWith('/jobs')) return ok({job_id:'new-job'});
  });
  click(screen.getByRole('button', {name:'历史提案查询'}));
  await open();
  click(screen.getByRole('button',{name:'重试发布构建'}));
  await waitFor(() => expect(requests('/jobs')).toEqual([{mode:'full',trigger_reason:'重试发布构建 job'}]));
  await waitFor(() => expect(calls.mock.calls.filter(([url]) => url.endsWith('inbox/summary'))).toHaveLength(2));
  expect(await screen.findByText(/已受理构建 new-job/)).toBeVisible();
});

it.each([
  ['failed','重新提交审批版本','/api/v1/knowledge/dw/zone-c/commits'],
  ['conflict','重开并重新审校','/api/v1/distillation/dw/items/a/reopen'],
  ['needs_reconcile','对账恢复提交','/api/v1/knowledge/dw/zone-c/commits/reconcile'],
])('已批准提案的 %s 只调用对应恢复接口', async (commit_status, label, endpoint) => {
  const discard = vi.fn(() => false);
  vi.stubGlobal('confirm', discard);
  const { calls } = start({status:'approved', commit_status});
  const posts = () => calls.mock.calls.filter(([,init]) => init.method === 'POST').map(([url]) => url);
  click(screen.getByRole('button', {name:'历史提案查询'}));
  await open();
  const action = screen.getByRole('button',{name:label});
  if (commit_status === 'failed') {
    click(action);
    expect(posts()).toEqual([]);
    discard.mockReturnValue(true);
  }
  click(action);
  await waitFor(() => expect(posts()).toEqual([endpoint]));
});

it('默认查统一待办，单文件没有空核验卡、详情页签、article 或审批弹窗', async () => {
  const { calls, requests } = start();
  await screen.findByTestId('distill-item-a');
  expect(calls.mock.calls[0][0]).toContain('view=actionable');
  await open();
  expect(canvas().queryByRole('group', { name: '核验与裁决' })).toBeNull();
  expect(canvas().queryByRole('tablist')).toBeNull();
  expect(screen.queryByRole('article')).toBeNull();
  await ready();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(requests('/batch-decision')).toHaveLength(0);
  click(confirm());
  await screen.findByText('下一条待审批');
  expect(requests('/batch-decision')).toEqual([
    {
      ...requests('/preview')[0],
      protocol_version: 2,
      delivery_mode: 'approve_publish',
      preview_digest: 'server',
      idempotency_key: expect.any(String),
    },
  ]);
  expect(requests('/preview')[0].items).toEqual([
    {
      proposal_id: 'a',
      action: 'approve',
      expected_revision: 1,
      expected_evidence_sha256: 'evidence',
      expected_manifest_sha256: 'manifest',
      comment: '',
    },
  ]);
  expect(screen.getByTestId('detail-status')).toHaveTextContent('approved');
  click(screen.getByText('下一条待审批'));
  await screen.findByRole('heading', { name: next.title });
});

it('按本体、语义模型、映射分组，多文件实时差异保存后只允许重新核对新修订', async () => {
  const files = ['mapping', 'ontology', 'semantic'].map(file);
  const { requests } = start({ files }, (path, init) => {
    if (path !== 'items/a/draft') return;
    const body = JSON.parse(String(init.body));
    return ok({
      ...proposal,
      current_revision: 2,
      manifest_sha256: 'new',
      files: files.map((value, i) => ({ ...value, ...body.files[i], content_sha256: `new-${i}` })),
    });
  });
  await open();
  expect(
    within(screen.getByRole('navigation', { name: '本次变更文件' }))
      .getAllByRole('button')
      .map((button) => button.title)
  ).toEqual(['ontology/orders.yaml', 'semantic/orders.yaml', 'mapping/orders.yaml']);
  await ready();
  for (const layer of ['ontology', 'mapping'])
    fireEvent.change(openSource(`${layer}/orders.yaml`), { target: { value: `name: edited-${layer}` } });
  expect(screen.getAllByText('含未保存修改实时差异')).toHaveLength(2);
  expect(screen.queryByTestId('inline-final-check')).toBeNull();
  click(screen.getByText('保存并进入核对'));
  await screen.findByTestId('inline-final-check');
  expect(requests('/draft')).toEqual([
    {
      expected_revision: 1,
      summary_note: expect.any(String),
      conflicts: [],
      pending_items: [],
      decision_rationale: '',
      clarifications: {},
      files: files.map((value) => ({
        file_path: value.file_path,
        operation: 'update',
        yaml_content: value.layer === 'semantic' ? value.yaml_content : `name: edited-${value.layer}`,
      })),
    },
  ]);
  expect(requests('/preview').map((body) => body.items[0].expected_revision)).toEqual([1, 2]);
  expect(confirm()).toBeDisabled();
  check()
    .getAllByRole('checkbox')
    .forEach((box) => expect(box).not.toBeChecked());
});

it('MCP 补充展示提议人，过期的个人结论不能放行，新结论刷新后仍在', async () => {
  const source = {
    source_kind: 'mcp_supplement',
    source_channel: 'gaps',
    source_id: 's',
    requires_personal_verification: true,
    verification_conclusion: 'accepted',
  };
  const detail = {
    ...proposal,
    source: 'gaps',
    source_kinds: ['mcp_supplement'],
    proposer_summary: { origin: 'feedback', display_name: '林岚', draft_origin: 'ai_generated' },
    decision_rationale: '  已核对原始口径  ',
    revision_sources: [{ ...source, verification_revision: 0 }],
    personal_verification: { remaining_count: 0 },
  };
  let saved = false;
  const { requests } = start(detail, (path) => {
    if (path === 'items/a/draft') saved = true;
    if (saved && path.startsWith('items/a'))
      return ok({ ...detail, current_revision: 2, revision_sources: [{ ...source, verification_revision: 2 }] });
  });
  await open();
  const header = screen.getByRole('region', { name: '提案概览' });
  expect(header).toHaveTextContent('林岚通过 MCP 提出（AI 生成初稿）');
  expect(header).toHaveTextContent('待核验');
  expect(approve()).toBeDisabled();
  click(screen.getByRole('radio', { name: '采纳' }));
  fireEvent.change(screen.getByLabelText('核验说明'), { target: { value: '核对制度' } });
  click(screen.getByText('保存核验结果'));
  await screen.findByText('已保存 · 采纳');
  expect(requests('/draft')).toEqual([
    {
      expected_revision: 1,
      summary_note: '逐项裁决',
      resolution_ops: [
        { op: 'verify_correction', conclusion: 'accepted', source_refs: ['s'] },
        { op: 'record_rationale', rationale: '已核对原始口径\n核对制度' },
      ],
    },
  ]);
  click(screen.getByTestId('btn-refresh-distill-queue'));
  await screen.findByText('已保存 · 采纳');
  expect(screen.getByRole('radio', { name: '采纳' })).toBeChecked();
  expect(approve()).toBeEnabled();
});

it('有阻塞仍可填理由驳回，再重开至下一修订并聚焦变更', async () => {
  const { requests } = start({ blocking_count: 1 }, (path) => {
    if (path.endsWith('/decide')) return ok({ ...proposal, status: 'rejected', rejected_by_username: '林岚', rejected_reason: '缺凭证' });
    if (path.endsWith('/reopen')) return ok({ ...proposal, current_revision: 2 });
  });
  await open();
  expect(approve()).toBeDisabled();
  click(screen.getByText('驳回'));
  click(screen.getByText('确认驳回'));
  expect(screen.getByLabelText('驳回理由')).toHaveAccessibleDescription('请填写驳回理由');
  fireEvent.change(screen.getByLabelText('驳回理由'), { target: { value: '缺凭证' } });
  click(screen.getByText('确认驳回'));
  click(await screen.findByText('重开并直接修改'));
  await waitFor(() => expect(screen.getByLabelText('提案变更')).toHaveFocus());
  expect(screen.getByTestId('detail-current-revision')).toHaveTextContent('rev 2');
  expect(requests('/decide')[0]).toMatchObject({ action: 'reject', comment: '缺凭证', expected_revision: 1 });
  expect(requests('/reopen')[0].expected_revision).toBe(1);
});

it('仅证据修订不能修改文件，只可批准并发布', async () => {
  const { requests } = start({ evidence_only: true });
  await open();
  expect(screen.queryByText('直接编辑源码')).toBeNull();
  await ready();
  expect(check().queryByRole('checkbox')).toBeNull();
  expect(check().queryByRole('combobox')).toBeNull();
  expect(requests('/preview')[0].delivery_mode).toBe('approve_publish');
});

it('已生效仍展示四步进度、当前发布与取数资格限制', async () => {
  start({
    status: 'approved',
    commit_status: 'committed',
    delivery: { effective: true, eligibility: 'blocked', current_release: 'rel9', waiting_reason: 'join_report_invalid' },
  });
  click(screen.getByRole('button', { name: '历史提案查询' }));
  await open();
  const steps = screen.getByLabelText('发布进度');
  expect(within(steps).getAllByRole('listitem')).toHaveLength(4);
  expect(steps.querySelector('[aria-current=step]')).toHaveTextContent('已生效');
  expect(screen.getByRole('region', { name: '提案概览' })).toHaveTextContent(/rel9.*暂不可取数/);
});

function leavingIsBlocked() {
  const event = new Event('beforeunload', { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

it('联合修改立即退出核对和批量，跨提案恢复，撤销及联合送审清空草稿', async () => {
  const path = 'ontology/related.yaml';
  const { requests } = start(
    {},
    (url, init) => {
      if (url.includes('/zone-c/files?')) return ok({ selected_file: { project_id: 'dw', file_path: path, yaml_content: '关联原稿' } });
      if (url.endsWith('/validate-batch')) return ok({ valid: true, manifest_sha256: 'joint', files_summary: [] });
      if (url.endsWith('/draft')) {
        const changes: { file_path: string; yaml_content: string }[] = JSON.parse(String(init.body)).files;
        const files = changes.map((change, index) => ({
          ...file('ontology'), ...change, content_sha256: `saved-${index}`, diff_text: `+${change.yaml_content}`,
        }));
        return ok({ ...proposal, current_revision: 2, manifest_sha256: 'joint', files, file_count: files.length, file_paths: files.map(f => f.file_path) });
      }
    },
    true
  );
  await open();
  await ready();
  click(check().getByText('加入批量审校'));
  expect(screen.getByText('批量批准')).toBeEnabled();
  await ready();
  click(screen.getByText('联合修改其他关联文件'));
  const changePath = (value: string) => fireEvent.change(screen.getByLabelText('关联文件路径'), { target: { value } });
  changePath(path);
  expect(screen.queryByTestId('inline-final-check')).toBeNull();
  expect(screen.queryByText('批量批准')).toBeNull();
  expect(screen.queryByTestId('btn-distill-approve')).toBeNull();
  expect(leavingIsBlocked()).toBe(true);
  click(screen.getByText('加入现有文件'));
  fireEvent.change(await screen.findByLabelText(path), { target: { value: '关联人工稿' } });
  changePath('ontology/another.yaml');
  expect(screen.getByTestId('btn-distill-save-draft')).toBeDisabled();
  fireEvent.keyDown(document, { key: 's', ctrlKey: true });
  expect(requests('/draft')).toEqual([]);
  click(screen.getByTestId('distill-item-b'));
  await screen.findByRole('heading', { name: next.title });
  expect(screen.getByLabelText('关联文件路径')).toHaveValue('');
  expect(screen.queryByLabelText(path)).toBeNull();
  expect(leavingIsBlocked()).toBe(true);
  await open();
  click(screen.getByText('联合修改其他关联文件'));
  expect(screen.getByLabelText(path)).toHaveValue('关联人工稿');
  expect(screen.getByLabelText('关联文件路径')).toHaveValue('ontology/another.yaml');
  click(screen.getByText('撤销全部修改'));
  expect(screen.queryByLabelText(path)).toBeNull();
  expect(screen.getByLabelText('关联文件路径')).toHaveValue('');
  expect(leavingIsBlocked()).toBe(false);
  expect(approve()).toBeEnabled();
  changePath(path);
  click(screen.getByText('加入现有文件'));
  await screen.findByLabelText(path);
  click(screen.getByText('预览整份修订'));
  click(await screen.findByText('联合送审'));
  await screen.findByText(/已保存 rev 2/);
  expect(requests('/draft')[0]).toMatchObject({
    preview_manifest_sha256: 'joint',
    files: [{ file_path: 'ontology/orders.yaml' }, { file_path: path, yaml_content: '关联原稿' }],
  });
  expect(screen.getByRole('region', { name: path })).toHaveTextContent('关联原稿');
  expect(screen.queryByLabelText(path, { selector: 'textarea' })).toBeNull();
  expect(screen.getByLabelText('关联文件路径')).toHaveValue('');
  expect(leavingIsBlocked()).toBe(false);
  expect(approve()).toBeEnabled();
});

it.each(['专题对照', '发布核对'])('%s 返回 403 清空工作区、队列、跨提案草稿和离开保护', async (kind) => {
  const topic = kind === '专题对照';
  const extra = topic
    ? {
        files: [{ ...file('knowledge'), structured_doc: { ref: 'knowledge:orders' } }],
        impact_summary: {
          topic_evidence: [
            {
              knowledge_ref: 'knowledge:orders',
              heading_path: ['说明'],
              section_anchor: 'a',
              start_line: 1,
              end_line: 1,
              source_evidence_refs: [],
            },
          ],
        },
      }
    : { status: 'approved', source: 'correction' };
  const { onUnauthorized } = start(
    extra,
    (path) => {
      if (path.endsWith('/topic-sources') || path.includes('/zone-c/published')) return denied(403);
    },
    true
  );
  click(screen.getByRole('button', { name: '历史提案查询' }));
  click(await screen.findByTestId('distill-item-b'));
  await screen.findByRole('heading', { name: next.title });
  fireEvent.change(openSource('ontology/orders.yaml'), { target: { value: '不应留存' } });
  expect(leavingIsBlocked()).toBe(true);
  await open();
  click(screen.getByText(topic ? '按当前权限对照原文' : '核对当前发布与获批修订'));
  await screen.findByText(/当前无权访问/);
  expect(screen.queryByTestId('distill-detail-panel')).toBeNull();
  expect(screen.queryByTestId('distill-item-b')).toBeNull();
  expect(leavingIsBlocked()).toBe(false);
  expect(onUnauthorized).not.toHaveBeenCalled();
});

it.each([401, 403])('复验历史返回 %s 清空受限提案并按状态通知登录失效', async (status) => {
  const { onUnauthorized } = start({ related_cases: [{ case_id: 'c', generation: 1, status: 'COMMITTED' }] }, (path) =>
    path === 'cases/c/verifications' ? denied(status) : undefined
  );
  click(await screen.findByTestId('distill-item-a'));
  await screen.findByText(/当前无权访问/);
  expect(screen.queryByText(proposal.title)).toBeNull();
  expect(onUnauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
});

it('复验写入返回 403 清除已读历史及本地输入', async () => {
  start(
    { related_cases: [{ case_id: 'c', generation: 1, status: 'COMMITTED' }] },
    (path) => {
      if (path === 'cases/c/verifications') return ok({ items: [] });
      if (path === 'cases/c/verify') return denied(403);
    },
    true
  );
  await open();
  await screen.findByText('暂无复验记录');
  fireEvent.change(screen.getByLabelText('发布版本 ID'), { target: { value: 'rel1' } });
  fireEvent.change(screen.getByLabelText('复验依据'), { target: { value: '复验草稿' } });
  expect(leavingIsBlocked()).toBe(true);
  click(screen.getByText('提交复验'));
  await screen.findByText(/当前无权访问/);
  expect(screen.queryByLabelText('复验依据')).toBeNull();
  expect(leavingIsBlocked()).toBe(false);
});

it.each(['返回当前修订', '选择当前版本'])('%s 会中止迟到的历史请求', async (action) => {
  let resolve!: (response: Response) => void;
  const delayed = new Promise<Response>((done) => {
    resolve = done;
  });
  const { calls } = start(
    { current_revision: 3, revisions: [1, 2, 3].map((revision) => ({ revision, summary_note: `修订 ${revision}` })) },
    (path) => {
      if (path.endsWith('/revisions/1')) return ok({ ...proposal, revision: 1 });
      if (path.endsWith('/revisions/2')) return delayed;
    }
  );
  await open();
  click(screen.getByText('修订与审批记录'));
  if (action === '返回当前修订') {
    click(screen.getByTestId('btn-inspect-rev-1'));
    await screen.findByTestId('historical-revision-banner');
    click(screen.getByText('修订与审批记录'));
  }
  click(screen.getByTestId('btn-inspect-rev-2'));
  click(screen.getByTestId(action === '返回当前修订' ? 'btn-return-current-revision' : 'btn-inspect-rev-3'));
  expect(calls.mock.calls.find(([url]) => url.endsWith('/revisions/2'))![1].signal?.aborted).toBe(true);
  await act(async () => resolve(ok({ ...proposal, revision: 2 })));
  expect(screen.queryByTestId('historical-revision-banner')).toBeNull();
  expect(approve()).toBeEnabled();
});

it('取消驳回丢弃理由，不写入批准预览或提交', async () => {
  const { requests } = start({}, undefined, true);
  await open();
  click(screen.getByText('驳回'));
  fireEvent.change(screen.getByLabelText('驳回理由'), { target: { value: '取消的理由' } });
  expect(leavingIsBlocked()).toBe(true);
  click(screen.getByText('取消驳回'));
  expect(leavingIsBlocked()).toBe(false);
  await ready();
  click(confirm());
  await screen.findByText('下一条待审批');
  for (const suffix of ['/preview', '/batch-decision']) expect(requests(suffix)[0].items[0].comment).toBe('');
});

it('过期后即使没有等到下一次时钟检查也不提交', async () => {
  const { requests } = start();
  await open();
  await ready();
  vi.useFakeTimers();
  vi.setSystemTime(Date.now() + SIGNED_PREVIEW_TTL_MS + 1);
  click(confirm());
  expect(confirm()).toBeDisabled();
  expect(requests('/batch-decision')).toHaveLength(0);
});

it.each([401, 403, 409])('签名提交失败 %s 后清除确认并按权限处理', async (status) => {
  const { onUnauthorized } = start({}, (path) => (path === 'batch-decision' ? denied(status) : undefined));
  await open();
  await ready();
  click(confirm());
  await waitFor(() => expect(screen.queryByTestId('inline-final-check')).toBeNull());
  if (status === 409) {
    expect(approve()).toBeDisabled();
    click(screen.getByTestId('btn-reload-latest-revision'));
    click(await screen.findByTestId('btn-distill-approve'));
    await screen.findByText(/基准与摘要校验通过/);
    expect(check().getByRole('checkbox')).not.toBeChecked();
  } else {
    expect(screen.queryByText(proposal.title)).toBeNull();
    expect(screen.getByRole('alert')).toHaveTextContent('无权访问');
    expect(onUnauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
  }
});

it.each([401, 403, 409])('预览返回 %s 时不能提交或继续沿用核对结果', async (status) => {
  const { requests, onUnauthorized } = start({}, (path) => (path.endsWith('/preview') ? denied(status) : undefined));
  await open();
  click(approve());
  await screen.findByRole('alert');
  expect(screen.queryByTestId('inline-final-check')).toBeNull();
  expect(requests('/batch-decision')).toHaveLength(0);
  if (status === 409) expect(screen.getByTestId('btn-reload-latest-revision')).toBeEnabled();
  else expect(screen.queryByText(proposal.title)).toBeNull();
  expect(onUnauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
});

it('切换交付方式时取消旧预览，提交只使用新方式的签名', async () => {
  let resolve!: (value: Response) => void;
  const delayed = new Promise<Response>((done) => {
    resolve = done;
  });
  const { calls, requests } = start({}, (path, init) => {
    if (path.endsWith('/preview') && JSON.parse(String(init.body)).delivery_mode === 'approve_publish') return delayed;
  });
  await open();
  click(approve());
  const old = calls.mock.calls.find(([url]) => url.endsWith('/preview'))![1];
  fireEvent.change(check().getByRole('combobox'), { target: { value: 'approve_handoff' } });
  await screen.findByText(/基准与摘要校验通过/);
  expect(old.signal?.aborted).toBe(true);
  await act(async () => resolve(denied(403)));
  click(check().getByRole('checkbox'));
  click(confirm());
  await screen.findByText('下一条待审批');
  expect(requests('/batch-decision')[0].delivery_mode).toBe('approve_handoff');
});

it('切换项目中止预览，迟到的旧签名不能写入新项目', async () => {
  let resolve!: (value: Response) => void;
  const delayed = new Promise<Response>((done) => {
    resolve = done;
  });
  const app = start({}, (path) => (path.endsWith('/preview') ? delayed : undefined));
  await open();
  click(approve());
  const init = app.calls.mock.calls.find(([url]) => url.endsWith('/preview'))![1];
  app.switchProject();
  expect(init.signal?.aborted).toBe(true);
  await act(async () => resolve(previewResponse(init)));
  expect(screen.queryByText(proposal.title)).toBeNull();
  expect(screen.queryByTestId('inline-final-check')).toBeNull();
  expect(app.requests('/batch-decision')).toEqual([]);
});

it.each([
  ['治理策略', 'governance/policy'],
  ['治理策略', 'governance/domains'],
  ['演进漏斗', 'governance/funnel'],
] as const)('打开 %s 时 %s 返回 403 立即清空队列、草稿与离开保护', async (toolName, deniedPath) => {
  const policyData = {
    approval_mode: 'manual_all',
    allow_mcp_knowledge_contributions: false,
    daily_llm_call_budget: 80,
    auto_alignment_enabled: false,
    auto_alignment_actor_user_id: null,
    auto_alignment_daily_cap: 5,
    policy_version: 1,
  };
  start(
    {},
    (path) => {
      if (path.startsWith(deniedPath)) return denied(403);
      if (path === 'governance/policy') return ok(policyData);
      if (path === 'governance/domains') return ok({ items: [] });
      if (path === 'governance/auto-alignment') return ok(null);
    },
    true
  );
  await open();
  const editor = openSource('ontology/orders.yaml');
  fireEvent.change(editor, { target: { value: 'name: unsaved' } });
  const before = new Event('beforeunload', { cancelable: true });
  window.dispatchEvent(before);
  expect(before.defaultPrevented).toBe(true);

  click(screen.getByRole('button', { name: '更多工具' }));
  click(screen.getByRole('button', { name: toolName }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('无权访问'));
  expect(screen.queryByTestId('distill-item-a')).toBeNull();
  expect(screen.queryByTestId('distill-detail-panel')).toBeNull();
  expect(screen.queryByDisplayValue('name: unsaved')).toBeNull();
  const after = new Event('beforeunload', { cancelable: true });
  window.dispatchEvent(after);
  expect(after.defaultPrevented).toBe(false);
});

it('治理策略目标用户 403（AUTO_ALIGNMENT_ACTOR_REVOKED / DOMAIN_OWNER_INVALID）保留工作区与审校草稿', async () => {
  const policyData = {
    approval_mode: 'manual_all',
    allow_mcp_knowledge_contributions: false,
    daily_llm_call_budget: 80,
    auto_alignment_enabled: true,
    auto_alignment_actor_user_id: 'old_actor',
    auto_alignment_daily_cap: 5,
    policy_version: 1,
  };
  start(
    {},
    (path, init) => {
      if (path === 'governance/policy' && init.method === 'PUT') {
        return jsonResponse({ code: 'AUTO_ALIGNMENT_ACTOR_REVOKED', message: '指定执行人无权', request_id: 'r_actor' }, 403);
      }
      if (path === 'governance/policy') return ok(policyData);
      if (path === 'governance/domains' && (!init.method || init.method === 'GET')) {
        return ok({
          items: [
            {
              domain_key: '机票',
              owner_user_id: null,
              ontology_file_path: 'ontology/air.ontology.yaml',
              description: null,
              updated_by_user_id: null,
              updated_at: '2026-12-27T00:00:00Z',
            },
          ],
        });
      }
      if (path.startsWith('governance/domains/') && init.method === 'PUT') {
        return jsonResponse({ code: 'DOMAIN_OWNER_INVALID', message: '指定负责人无权', request_id: 'r_owner' }, 403);
      }
      if (path === 'governance/auto-alignment') return ok(null);
    },
    true
  );
  await open();
  const editor = openSource('ontology/orders.yaml');
  fireEvent.change(editor, { target: { value: 'name: keep-my-draft' } });

  click(screen.getByRole('button', { name: '更多工具' }));
  click(screen.getByRole('button', { name: '治理策略' }));
  const actorInput = await screen.findByLabelText('执行人用户 ID');
  fireEvent.change(actorInput, { target: { value: 'bad_actor' } });
  click(screen.getByRole('button', { name: '保存治理策略' }));
  await screen.findByText(/AUTO_ALIGNMENT_ACTOR_REVOKED/);
  expect(screen.getByDisplayValue('name: keep-my-draft')).toBeVisible();

  const ownerInput = screen.getByLabelText('机票负责人 ID');
  fireEvent.change(ownerInput, { target: { value: 'bad_owner' } });
  click(screen.getByRole('button', { name: '指定负责人' }));
  await screen.findByText(/DOMAIN_OWNER_INVALID/);
  expect(screen.getByDisplayValue('name: keep-my-draft')).toBeVisible();
});

it('验证事项 A 后切到事项 B 再刷新不会回读已切换走的事项 A', async () => {
  const caseA = {
    case_id: 'c_verified',
    proposal_id: null,
    generation: 1,
    priority: 'P1',
    next_action: 'verify_resolution',
    requires_action: true,
    signal_count: 1,
    title: '待复验事项',
    target_ref: 'metric:v',
    source_channels: ['gaps'],
    status: 'PUBLISHED_UNVERIFIED',
    has_conflict: false,
    updated_at: '2026-12-27T10:00:00Z',
    unique_reporters: 1,
  };
  const caseB = { ...caseA, case_id: 'c_other', title: '另一线索', status: 'OPEN', next_action: 'triage' };
  let inboxCalls = 0;
  let caseARefetches = 0;
  let verifyCalls = 0;
  start({}, (path, init) => {
    if (path.startsWith('inbox')) {
      inboxCalls++;
      if (inboxCalls === 2) {
        return jsonResponse({ code: 'SNAPSHOT_EXPIRED', message: '快照已过期', request_id: 'r_snap' }, 409);
      }
      const items =
        inboxCalls === 1 ? [caseA, caseB] : [{ ...caseB, title: '另一线索（已刷新）' }];
      return ok({
        items,
        total: items.length,
        page: 1,
        page_size: 20,
        total_pages: 1,
        snapshot_id: `snap_v_${inboxCalls}`,
        outstanding_total: items.length,
        by_source: { gaps: items.length },
        non_additive: true,
        truncated: false,
      });
    }
    if (path === 'cases/c_verified/verifications') return ok({ items: [] });
    if (path === 'cases/c_verified/verify' && init.method === 'POST') {
      verifyCalls++;
      return ok({
        verification_id: 'ver_1',
        case_id: 'c_verified',
        proposal_id: null,
        release_id: 'rel_1',
        status: 'VERIFIED_RESOLVED',
        basis: '已核对',
        recurrence_count: 0,
        verified_by_user_id: 'u1',
        verified_at: '2026-12-27T10:01:00Z',
        created_at: '2026-12-27T10:01:00Z',
      });
    }
    if (path === 'cases/c_verified') {
      caseARefetches++;
      return caseARefetches === 1 ? ok({ ...caseA, claim_groups: [], signals: [] }) : denied(403);
    }
    if (path === 'cases/c_other') return ok({ ...caseB, claim_groups: [], signals: [] });
  });
  click(await screen.findByTestId('distill-item-c_verified'));
  await screen.findByRole('heading', { name: '待复验事项' });
  fireEvent.change(await screen.findByLabelText('发布版本 ID'), { target: { value: 'rel_1' } });
  fireEvent.change(screen.getByLabelText('复验依据'), { target: { value: '已核对' } });
  click(screen.getByRole('button', { name: '提交复验' }));
  await waitFor(() => expect(verifyCalls).toBe(1));
  await screen.findAllByText(/快照已过期/);
  expect(caseARefetches).toBe(1);
  // Switch to caseB while verifiedCase.current still holds c_verified (because inbox #2 returned 409)
  click(screen.getByTestId('distill-item-c_other'));
  const reason = await screen.findByLabelText('处置理由');
  fireEvent.change(reason, { target: { value: '事项B草稿' } });
  click(screen.getByTestId('btn-refresh-distill-queue'));
  await screen.findByRole('heading', { name: '另一线索（已刷新）' });
  expect(caseARefetches).toBe(1);
  expect(screen.getByLabelText('处置理由')).toHaveValue('事项B草稿');
});

it('旧事项的迟到 403 回读不会清空新切换事项的草稿', async () => {
  let resolveOldCase!: (value: Response) => void;
  const oldCasePending = new Promise<Response>((done) => {
    resolveOldCase = done;
  });
  let inboxCalls = 0;
  const caseA = {
    case_id: 'c_old',
    proposal_id: null,
    generation: 1,
    priority: 'P1',
    next_action: 'triage',
    requires_action: true,
    signal_count: 1,
    title: '旧线索',
    target_ref: 'metric:old',
    source_channels: ['gaps'],
    status: 'OPEN',
    has_conflict: false,
    updated_at: '2026-12-27T10:00:00Z',
    unique_reporters: 1,
  };
  const caseB = { ...caseA, case_id: 'c_new', title: '新线索', target_ref: 'metric:new' };
  let caseAReads = 0;
  start({}, (path) => {
    if (path.startsWith('inbox')) {
      inboxCalls++;
      return ok({
        items: inboxCalls === 1 ? [caseA, caseB] : [caseB],
        total: inboxCalls === 1 ? 2 : 1,
        page: 1,
        page_size: 20,
        total_pages: 1,
        snapshot_id: `snap_${inboxCalls}`,
        outstanding_total: 2,
        by_source: { gaps: 2 },
        non_additive: true,
        truncated: false,
      });
    }
    if (path === 'cases/c_old') {
      caseAReads++;
      return caseAReads === 1 ? ok({ ...caseA, claim_groups: [], signals: [] }) : oldCasePending;
    }
    if (path === 'cases/c_new') return ok({ ...caseB, claim_groups: [], signals: [] });
  });
  click(await screen.findByTestId('distill-item-c_old'));
  await screen.findByRole('heading', { name: '旧线索' });
  // Trigger refresh so c_old leaves the returned inbox page and starts getEvolutionCase('c_old')
  click(screen.getByTestId('btn-refresh-distill-queue'));
  await waitFor(() => expect(caseAReads).toBe(2));
  // Switch to c_new and enter a draft before c_old's stale 403 arrives
  click(screen.getByTestId('distill-item-c_new'));
  const reason = await screen.findByLabelText('处置理由');
  fireEvent.change(reason, { target: { value: '保留新事项草稿' } });
  await act(async () => resolveOldCase(denied(403)));
  expect(screen.getByLabelText('处置理由')).toHaveValue('保留新事项草稿');
});

it('恢复初稿或新建提案后清除旧驳回理由，不会带入后续审批预览', async () => {
  let rev = 1;
  const created = {
    ...proposal,
    proposal_id: 'created_1',
    title: '新建提案甲',
    summary: '手工录入',
    revisions: [{revision: 1, summary_note:'手工录入'}],
    current_revision: 1,
    manifest_sha256: 'man_created',
    evidence_sha256: 'ev_created',
  };
  const { requests } = start({}, (path, init) => {
    if (path === 'items/a/reset-draft' && init.method === 'POST') {
      rev = 2;
      return ok({ ...proposal, current_revision: rev, manifest_sha256: 'man_rev2', evidence_sha256: 'ev_rev2' });
    }
    if (path === 'items/a') {
      return ok({ ...proposal, current_revision: rev, manifest_sha256: rev === 2 ? 'man_rev2' : 'manifest', evidence_sha256: rev === 2 ? 'ev_rev2' : 'evidence' });
    }
    if (path === 'proposals' && init.method === 'POST') return ok(created);
    if (path === 'items/created_1') return ok(created);
  });
  await open();
  // Enter rejection comment without submitting
  click(screen.getByRole('button', { name: '驳回' }));
  fireEvent.change(screen.getByTestId('distill-review-comment'), { target: { value: '旧驳回理由' } });
  // Restore initial draft -> rev 2 must clear reviewComment
  click(screen.getByRole('button', { name: '恢复初稿' }));
  click(await screen.findByRole('button', { name: '确认恢复为新修订' }));
  await screen.findByText(/已保存待审修订 rev 2/);
  click(approve());
  await screen.findByText(/基准与摘要校验通过/);
  expect(requests('/preview').at(-1).items[0].comment).toBe('');
  click(screen.getByRole('button', { name: '返回继续修改' }));

  // Enter rejection comment again, then create a brand new proposal -> new proposal must clear reviewComment
  click(screen.getByRole('button', { name: '驳回' }));
  fireEvent.change(screen.getByTestId('distill-review-comment'), { target: { value: '不应泄漏到新提案' } });
  click(screen.getByTestId('btn-open-new-proposal'));
  fireEvent.change(screen.getByTestId('create-proposal-title'), { target: { value: '新建提案甲' } });
  click(screen.getByTestId('btn-submit-create-proposal'));
  await screen.findByRole('heading', { name: '新建提案甲' });
  click(approve());
  await screen.findByText(/基准与摘要校验通过/);
  expect(requests('/preview').at(-1).items[0].comment).toBe('');
});
