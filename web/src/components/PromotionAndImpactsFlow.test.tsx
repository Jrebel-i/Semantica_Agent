import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { catalogWarehouse } from '../test/projectFixtures';
import { BuildDiffPanel } from './BuildDiffPanel';
import { BuildPanel } from './BuildPanel';
import { PromotionPlannerPanel } from './PromotionPlannerPanel';

const project = catalogWarehouse();
function response(data: unknown, status = 200, code = 'OK') {
  return Response.json({ code, request_id: 'req-trace-1', message: code, data }, { status });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const ref = 'metric:air__rate';
const ontologyPath = 'ontology/air.ontology.yaml';
const modelPath = 'semantic_models/air_order.semantic_model.yaml';
const endpoint = '/api/v1/distillation/proj_dw/promotions';
const verified = { status: 'verified', passed: true, detail: '已按发布核验' };
const checks = {
  formula_equivalence: verified, unit_equivalence: verified, scope_equivalence: verified,
  time_window_and_validity: verified, required_filters_equivalence: verified, exceptions_equivalence: verified,
  dependencies_equivalence: verified, null_and_rounding_semantics: verified,
};
const preview = {
  ref,
  original: { ref, file_path: ontologyPath, name: 'rate', scope: '订单' },
  ready: true,
  blockers: [],
  equivalence_checks: checks,
  semantic_diffs: [{ ref, file_path: modelPath, change: 'promoted', kind: 'metric', summary: '转正 rate' }],
};
const planButton = () => screen.getByRole('button', { name: '生成转正规划' });
const registerButton = () => screen.getByRole('button', { name: '登记转正提案' });
function fill() {
  for (const [label, value] of [
    ['待转正指标 ref', ref], ['本体文件路径', ontologyPath],
    ['目标语义模型文件路径', modelPath],
    ['指标名称', 'rate'], ['数据集名称', 'orders'], ['指标表达式 SQL', 'SUM(pay_amount)'],
    ['补充逻辑字段（可选）', 'pay_amount'], ['绑定物理列（与逻辑字段成对填写）', 'paid_cny'],
    ['业务口径 JSON', '{"entity":"orders","scope":"订单"}'],
  ]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

it('registers the exact previewed operation once and links to S11', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response(preview))
    .mockResolvedValueOnce(response({ project_id: project.project_id, proposal_id: 'proposal-8' }));
  vi.stubGlobal('fetch', fetch);
  render(<MemoryRouter><PromotionPlannerPanel project={project} /></MemoryRouter>);
  fill();
  await userEvent.click(planButton());
  expect(await screen.findByText(`原地保留 ref · ${ref}`)).toBeVisible();
  expect(screen.getByText(`已核验目标文件 · ${ontologyPath} → ${modelPath}`)).toBeVisible();
  expect(screen.getAllByText('通过')).toHaveLength(8);
  await userEvent.click(screen.getByText('原定义与语义变更预览'));
  expect(screen.getByText(/"promoted"/)).toBeVisible();
  const body = fetch.mock.calls[0][1].body;
  expect(fetch).toHaveBeenCalledWith(`${endpoint}/plan`, expect.objectContaining({ method: 'POST' }));
  expect(JSON.parse(body)).toMatchObject({
    operation: { op: 'promote_pending_metric', ref, target_scope: 'dataset', dataset_name: 'orders', expression: { sql: 'SUM(pay_amount)' } },
    meaning: { entity: 'orders', scope: '订单' },
    setup: [{ op: 'ensure_logical_field', field_name: 'pay_amount', column: 'paid_cny' }],
  });
  await userEvent.dblClick(registerButton());
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenCalledWith(endpoint, expect.objectContaining({ method: 'POST', body }));
  expect(await screen.findByRole('status')).toHaveTextContent('proposal-8');
  expect(screen.getByRole('link')).toHaveAttribute('href', '/p/proj_dw/distillation/all');
  expect(registerButton()).toBeDisabled();
});

it.each([
  [{ status: 'unverified', passed: false, detail: '单位不一致' }, '未通过'],
  [{ status: 'verified', passed: false, detail: '显式失败' }, '未通过'],
  [{ status: 'unverified' }, '未知'],
  [{ status: 'fail', passed: 'true' }, '未知'],
  [{ status: 'pass' }, '未知'],
  [{ status: 'pass', passed: 'true' }, '未知'],
  [{ status: 'unknown', reason: '缺少依据' }, '未知'],
  [undefined, '未知'],
] as const)('blocks registration for a non-passing or missing check %o (B1)', async (unit, badge) => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response({ ...preview, equivalence_checks: { ...checks, unit_equivalence: unit } })));
  render(<PromotionPlannerPanel project={project} />);
  fill();
  await userEvent.click(planButton());
  expect(await screen.findByText(badge)).toBeVisible();
  expect(screen.getAllByText('通过')).toHaveLength(7);
  expect(registerButton()).toBeDisabled();
});

it.each([
  [{ blockers: ['B1_BINDING_UNVERIFIED', 'SQL_GRAIN_UNVERIFIED'] }, 'SQL_GRAIN_UNVERIFIED'],
  [{ ready: false }, '尚未就绪'],
  [{ ref: 'metric:other' }, '未保留'],
  [{ original: { ref, file_path: 'ontology/other.ontology.yaml' } }, '原本体来源与当前输入不一致'],
  [{ semantic_diffs: [{ ref, file_path: 'semantic_models/other.semantic_model.yaml', change: 'promoted' }] }, '未返回唯一且匹配目标模型的转正语义变更'],
  [{ semantic_diffs: [
    { ref, file_path: modelPath, change: 'promoted' },
    { ref, file_path: 'semantic_models/other.semantic_model.yaml', change: 'promoted' },
  ] }, '未返回唯一且匹配目标模型的转正语义变更'],
  [{ semantic_diffs: [
    { ref, file_path: 'semantic_models/other.semantic_model.yaml', change: 'promoted' },
    { ref, file_path: modelPath, change: 'promoted' },
  ] }, '未返回唯一且匹配目标模型的转正语义变更'],
  [{ semantic_diffs: [] }, '未返回唯一且匹配目标模型的转正语义变更'],
] as const)('keeps the gate closed despite eight passes for %o (B2)', async (change, text) => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response({ ...preview, ...change })));
  render(<PromotionPlannerPanel project={project} />);
  fill();
  await userEvent.click(planButton());
  expect(await screen.findByText(/8 \/ 8 通过/)).toBeVisible();
  expect(screen.getByText(new RegExp(text))).toBeVisible();
  expect(registerButton()).toBeDisabled();
});

it('disables form and sends zero requests for archived projects (B3)', () => {
  const fetch = vi.fn();
  vi.stubGlobal('fetch', fetch);
  render(<PromotionPlannerPanel project={{ ...project, status: 'archived' }} initialRef={ref} />);
  expect(screen.getByLabelText('待转正指标 ref')).toBeDisabled();
  expect(planButton()).toBeDisabled();
  expect(registerButton()).toBeDisabled();
  expect(screen.getByText(/项目已归档，只读状态下无法规划或登记/)).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
});

it('surfaces 403 permission error with request_id on plan (N2)', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response(null, 403, 'IAM_PERMISSION_DENIED')));
  render(<PromotionPlannerPanel project={project} />);
  fill();
  await userEvent.click(planButton());
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent('权限不足');
  expect(alert).toHaveTextContent('req-trace-1');
});

it('keeps derived dependencies in order and removes dataset-only configuration', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response(preview));
  vi.stubGlobal('fetch', fetch);
  render(<PromotionPlannerPanel project={project} />);
  fill();
  fireEvent.change(screen.getByLabelText(/必选过滤条件/), { target: { value: 'paid' } });
  await userEvent.selectOptions(screen.getByLabelText('目标范围'), 'derived');
  fireEvent.change(screen.getByLabelText(/依赖指标 ref/), { target: { value: 'metric:air__profit, metric:air__sales' } });
  fireEvent.change(screen.getByLabelText('指标表达式 SQL'), { target: { value: 'AGG(orders.profit) / AGG(orders.sales)' } });
  await userEvent.click(planButton());
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toMatchObject({
    operation: { target_scope: 'derived', dataset_name: null, required_filters: [],
      depends_on_metrics: ['metric:air__profit', 'metric:air__sales'] }, setup: [],
  });
});

it('invalidates a preview on edit and on a registration conflict without dropping inputs', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response(preview)).mockResolvedValueOnce(response(preview))
    .mockResolvedValueOnce(response(null, 409, 'PROMOTION_STALE'));
  vi.stubGlobal('fetch', fetch);
  render(<PromotionPlannerPanel project={project} />);
  fill();
  await userEvent.click(planButton());
  expect(registerButton()).toBeEnabled();
  const metric = screen.getByLabelText('指标名称');
  await userEvent.type(metric, '2');
  expect(screen.queryByText(/原地保留 ref/)).toBeNull();
  expect(registerButton()).toBeDisabled();
  await userEvent.click(planButton());
  await userEvent.click(registerButton());
  expect(await screen.findByRole('alert')).toHaveTextContent('登记冲突（409）');
  expect(screen.getByRole('alert')).toHaveTextContent('req-trace-1');
  expect(registerButton()).toBeDisabled();
  expect(metric).toHaveValue('rate2');
});

it('discards delayed plans after input and project changes', async () => {
  const replies: ((response: Response) => void)[] = [];
  const fetch = vi.fn(() => new Promise<Response>(resolve => replies.push(resolve)));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(<PromotionPlannerPanel project={project} />);
  fill();
  await userEvent.click(planButton());
  await userEvent.type(screen.getByLabelText('指标名称'), '2');
  await userEvent.click(planButton());
  await act(async () => replies[1](response(preview)));
  await act(async () => replies[0](response({ ...preview, ready: false })));
  expect(registerButton()).toBeEnabled();
  await userEvent.click(planButton());
  rerender(<PromotionPlannerPanel project={catalogWarehouse('other')} />);
  await act(async () => replies[2](response(preview)));
  expect(screen.queryByText(/原地保留 ref/)).toBeNull();
  expect(registerButton()).toBeDisabled();
  expect(screen.getByLabelText('指标名称')).toHaveValue('');
});

const page = { page: 1, page_size: 20, total: 0, total_pages: 0, items: [], current: null, active_job_id: null };
function builds(p = project) {
  return <MemoryRouter><BuildPanel project={p} canDebug={false} canGovernDocuments={false} /></MemoryRouter>;
}

it.each([200, 409, 500])('submits R0 once without a body and refreshes history after HTTP %i', async status => {
  let finish!: (value: Response) => void;
  const fetch = vi.fn().mockResolvedValueOnce(response(page))
    .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }))
    .mockResolvedValueOnce(response(page));
  vi.stubGlobal('fetch', fetch);
  render(builds());
  const button = await screen.findByRole('button', { name: 'R0 纯 B 区冷启动发布' });
  await userEvent.dblClick(button);
  expect(button).toBeDisabled();
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenNthCalledWith(2, '/api/v1/builds/proj_dw/coldstart', expect.objectContaining({ method: 'POST', body: undefined }));
  finish(status === 200 ? response({ job_id: 'r0-job' }) : response(null, status, 'COLDSTART_NOT_READY'));
  expect(await screen.findByRole('status')).toHaveTextContent(status === 200 ? 'r0-job' : status === 409 ? '冲突（409）' : '未能确认');
  if (status !== 200) expect(screen.getByRole('status')).toHaveTextContent('req-trace-1');
  await waitFor(() => expect(button).toBeEnabled());
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(fetch.mock.calls[0][0]).toContain('cause_version=2');
  expect(fetch.mock.calls[2][0]).toBe(fetch.mock.calls[0][0]);
});

it.each([{ type: 'knowledge_only' }, { status: 'archived' }] as const)('hides R0 for %o', async changes => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response(page)));
  render(builds({ ...project, ...changes }));
  await screen.findByRole('button', { name: '全量构建' });
  expect(screen.queryByText(/R0/)).toBeNull();
});

it('opens a historical job link and shows grouped current impacts on both build screens', async () => {
  const data = { ...page, root_cause_count: 4, root_cause_groups: [{
    id: 'missing', cause_code: 'b1_missing_column', root_ref: ref, reason: '缺少退款列',
    trigger_evidence: '批次 2', affected_count: 1, affected_refs: [ref],
  }] };
  const fetch = vi.fn().mockImplementation(async () => response(data));
  vi.stubGlobal('fetch', fetch);
  const view = render(builds());
  expect(await screen.findByText('根因故障 · 4')).toBeVisible();
  view.unmount();
  render(<MemoryRouter initialEntries={['/p/proj_dw/builds/diff?job_id=job_history']}>
    <BuildDiffPanel warehouse projectId="proj_dw" canAlign />
  </MemoryRouter>);
  expect(await screen.findByText('根因故障 · 4')).toBeVisible();
  expect(screen.getByText(/快照差异仅用于历史构建追溯/)).toBeVisible();
  expect(fetch.mock.calls.at(-1)?.[0]).toContain('job_id=job_history');
});

it('BuildDiffPanel for warehouse projects requests cause_version=2, renders independent causes, and honors warehouse toggle', async () => {
  const fetch = vi.fn().mockImplementation(async () => response({
    ...page,
    impacts: [{
      ref: 'metric:air__rate',
      status: 'quarantine',
      causes: [{
        id: 'b1_missing_column',
        cause_code: 'b1_missing_column',
        ref: 'metric:air__rate',
        definition_sha256: 'b'.repeat(64),
        reason: '字段 deleted_col 已下线',
        trigger_evidence: '批次 2',
        recovery_basis: null,
      }],
    }],
  }));
  vi.stubGlobal('fetch', fetch);
  const view = render(<MemoryRouter><BuildDiffPanel warehouse projectId="proj_dw" canAlign /></MemoryRouter>);
  const summary = await screen.findByRole('button', { name: /metric:air__rate · 禁止取数/ });
  await userEvent.click(summary);
  expect(screen.getByText('B1 缺列')).toBeVisible();
  expect(fetch.mock.calls[0][0]).toContain('cause_version=2');

  // 非数仓 / 切换 warehouse=false 时重新请求且不附带 cause_version=2
  view.rerender(<MemoryRouter><BuildDiffPanel warehouse={false} projectId="proj_dw" canAlign /></MemoryRouter>);
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  expect(fetch.mock.calls[1][0]).not.toContain('cause_version=2');

  // 省略 warehouse 时与 false 等价，向后兼容不重复请求且不附带 cause_version=2
  view.rerender(<MemoryRouter><BuildDiffPanel projectId="proj_dw" canAlign /></MemoryRouter>);
  expect(fetch).toHaveBeenCalledTimes(2);
  cleanup();
  render(<MemoryRouter><BuildDiffPanel projectId="proj_dw" canAlign /></MemoryRouter>);
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(3));
  expect(fetch.mock.calls[2][0]).not.toContain('cause_version=2');
});
