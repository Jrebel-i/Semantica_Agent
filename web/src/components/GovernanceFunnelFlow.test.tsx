import { openClues } from '../test/reviewFixtures';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { UnsavedChanges } from './UnsavedChanges';
import { afterEach, expect, it, vi } from 'vitest';
import { projectFixture } from '../test/projectFixtures';
import { jsonResponse, okResponse } from '../test/httpFixtures';
import * as api from '../lib/governanceApi';
import { DistillationReviewPanel } from './DistillationReviewPanel';

const project = projectFixture({ project_id: 'dw', type: 'warehouse', name: '航旅' });
const ui = (current = project) => <DistillationReviewPanel project={current} subView="all" currentUserId="alice" canAlign />;
const ok = (data: unknown) => okResponse('r', data, 'ok');
const policy = { approval_mode: 'manual_all', daily_llm_call_budget: 80,
  auto_alignment_enabled: true, auto_alignment_actor_user_id: 'operator', auto_alignment_daily_cap: 6 };
const inbox = { items: [], page: 1, page_size: 20, total: 0, total_pages: 1, snapshot_id: 'snapshot',
  outstanding_total: 0, actionable_total: 0, by_stage: {}, by_source: {}, non_additive: true, truncated: false };
function start(handle: (path: string, method: string, body: unknown) => Response | Promise<Response> | undefined, current = project, protect = false) {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    const path = url.replace('/api/v1/distillation/dw/', '');
    if (path.endsWith('inbox/summary')) return ok({ actionable_total: 0, by_stage: {}, by_source: {} });
    if(path.startsWith('items?')) return ok({items:[],total:0});
    return handle(path, init.method ?? 'GET', init.body ? JSON.parse(String(init.body)) : undefined) ??
      ok(path.includes('/inbox') || path.startsWith('inbox') ? inbox : path.endsWith('/policy') ? { ...policy, policy_version: 1 } :
        path.endsWith('/domains') ? { items: [] } : null);
  }));
  if (protect) {
    const router = createMemoryRouter([{ path: '/', element: <UnsavedChanges>{ui(current)}</UnsavedChanges> }]);
    const view=render(<RouterProvider router={router} />); openClues(); return view;
  }
  const view=render(ui(current)); openClues(); return view;
}
afterEach(() => vi.unstubAllGlobals());
const click = async (name: string) => {
  if(['治理策略','演进漏斗'].includes(name)) fireEvent.click(screen.getByLabelText('更多工具'));
  fireEvent.click(await screen.findByRole('button',{name}));
};
const change = (name: string, value: string) => fireEvent.change(screen.getByLabelText(name), { target: { value } });

it.each([undefined,true])('读取外部 MCP 贡献策略并仅保存切换项，原值 %s', async initial => {
  const writes: unknown[] = [];
  start((path, method, body) => {
    if (path !== 'governance/policy') return;
    if (method === 'PUT') writes.push(body);
    return ok({ ...policy, allow_mcp_knowledge_contributions: initial, ...Object(body), policy_version: 1 + writes.length });
  });
  await click('治理策略');
  const toggle = await screen.findByLabelText(/允许外部 MCP 主动提交知识纠错与补充/);
  expect(toggle).toHaveProperty('checked', initial ?? false);
  fireEvent.click(toggle);
  await click('保存治理策略');
  await screen.findByText('治理策略已保存');
  expect(writes).toEqual([{ allow_mcp_knowledge_contributions: !initial }]);
  expect(toggle).toHaveProperty('checked', !initial);
});

it('治理策略保存返回相反的外部贡献开关值时拒绝假成功并保留草稿', async () => {
  start((path, method) => {
    if (path !== 'governance/policy') return;
    if (method === 'PUT') return ok({ ...policy, allow_mcp_knowledge_contributions: true, policy_version: 2 });
    return ok({ ...policy, allow_mcp_knowledge_contributions: true, policy_version: 1 });
  });
  await click('治理策略');
  const toggle = await screen.findByLabelText(/允许外部 MCP 主动提交知识纠错与补充/);
  expect(toggle).toHaveProperty('checked', true);
  fireEvent.click(toggle);
  await click('保存治理策略');
  expect(await screen.findByRole('alert')).toHaveTextContent('INVALID_RESPONSE');
  expect(screen.queryByText('治理策略已保存')).toBeNull();
  expect(toggle).toHaveProperty('checked', false);
});

it('审批规则只读，预算调整独立于外部交互回传', async () => {
  const writes: unknown[] = [];
  start((path, method, body) => {
    if (path === 'governance/policy' && method === 'PUT') {
      writes.push(body);
      return ok({ ...policy, ...Object(body), policy_version: 2 });
    }
  });
  await click('治理策略');
  expect(await screen.findByLabelText('每日 LLM 调用预算')).toHaveValue(80);
  expect(screen.getByText(/平台已开启全人工审批/)).toBeVisible();
  expect(screen.queryByLabelText('允许 L0 自动审批')).toBeNull();
  const upload = screen.getByLabelText('允许本地 Agent 回传完整交互');
  expect(upload).not.toBeChecked();
  fireEvent.click(upload);
  change('每日 LLM 调用预算', '0');
  await click('保存治理策略');
  await screen.findByText('治理策略已保存');
  expect(writes).toEqual([{ allow_interaction_upload: true, daily_llm_call_budget: 0 }]);
});

it('文档迁移自动审批显示限制，回传授权回读不一致时保留草稿', async () => {
  start(path => path.endsWith('/policy') ? ok({ ...policy, policy_version: 1,
    approval_mode: 'verified_migration', allow_interaction_upload: false }) : undefined);
  await click('治理策略');
  expect(await screen.findByText(/仅独立核验通过/)).toHaveTextContent('无冲突');
  const upload = screen.getByLabelText('允许本地 Agent 回传完整交互');
  fireEvent.click(upload);
  await click('保存治理策略');
  expect(await screen.findByRole('alert')).toHaveTextContent('INVALID_RESPONSE');
  expect(upload).toBeChecked();
});

const problem = (code: string, message: string, status = 409) => jsonResponse({ code, message, request_id: 'err', data: null }, status);
it('部分对齐任务防双击，展示日限额、授权失败及重试任务', async () => {
  const job = { job_id: 'job1', state: 'succeeded', b_version: 'b7', partial: true, failed: 2, processed: 4, remaining: 3, error_code: 'PARTIAL' };
  let attempts = 0;
  let finish!: (response: Response) => void;
  start((path, method) => {
    if (path === 'governance/auto-alignment') return ok(job);
    if (path === 'governance/auto-alignment/trigger' && method === 'POST') {
      attempts++;
      if (attempts === 1) return new Promise(resolve => { finish = resolve; });
      if (attempts === 2) return problem('FORBIDDEN', '授权已撤销', 403);
      return ok({ ...job, job_id: 'job2', state: 'queued', failed: 0, partial: false, error_code: null });
    }
  });
  await click('治理策略');
  await screen.findByText(/已处理 4 · 剩余 3 · 失败 2 · 部分完成/);
  const retry = await screen.findByRole('button', { name: /恢复失败候选/ });
  fireEvent.click(retry);
  fireEvent.click(retry);
  expect(attempts).toBe(1);
  await act(async () => finish(problem('AUTO_ALIGNMENT_DAILY_CAP', '限额')));
  await screen.findByText(/今日自动对齐次数已达上限/);
  fireEvent.click(retry);
  await screen.findByText(/权限不足/);
  fireEvent.click(retry);
  await screen.findByText(/job2 · queued · B 版本 b7/);
});

const domain = { domain_key: '机票', owner_user_id: null, ontology_file_path: 'ontology/机票.ontology.yaml',
  description: null, updated_by_user_id: null, updated_at: new Date().toISOString() };
it('业务域绑定成员并显式置空解绑', async () => {
  const writes: unknown[] = [];
  start((path, method, body) => {
    if (path === 'governance/domains') return ok({ items: [domain] });
    if (path === `governance/domains/${encodeURIComponent('机票')}` && method === 'PUT') {
      writes.push(body);
      return ok({ ...domain, ...Object(body) });
    }
  });
  await click('治理策略');
  await screen.findByLabelText('机票负责人 ID');
  change('机票负责人 ID', 'alice');
  await click('指定负责人');
  await screen.findByText(/alice/);
  await click('解除指派');
  await screen.findByText('机票 已解除指派');
  expect(writes).toEqual([{ owner_user_id: 'alice' }, { owner_user_id: null }]);
});

const funnel = { total_turns: 100, retrieval_hit: 80, clarification_triggered: 10, sql_validated: 50, sql_executed: 49,
  corrections_submitted: 30, cases_clustered: 25, proposals_drafted: 20, proposals_published: 15, verified_resolved: 8,
  published_unverified_count: 5, regressed_count: 2, recurrence_rate: 0.2, daily_budget: { limit: 100, used: 36, inflight: 4, remaining: 60 } };
it('展示十阶段漏斗、复发率和含在途预算，按时间窗重新加载', async () => {
  const windows: number[] = [];
  start(path => {
    if (path.startsWith('governance/funnel?days=')) {
      const days = Number(path.split('=')[1]);
      windows.push(days);
      return ok({ ...funnel, days, total_turns: 100 + days });
    }
  });
  await click('演进漏斗');
  await screen.findByText('130');
  for (const label of ['问数轮次','检索命中','澄清触发','SQL 校验','SQL 执行','纠错提交','事项聚类','提案成稿','提案发布','已验证解决']) expect(screen.getByText(label)).toBeVisible();
  expect(screen.getByText(/复发率/)).toHaveTextContent('20%');
  expect(screen.getByRole('progressbar', { name: '当日 LLM 预算占用' })).toHaveValue(40);
  expect(screen.getByText(/已用 36/)).toHaveTextContent('在途 4 · 剩余 60');
  for (const days of [1, 7, 90]) {
    await click(`${days} 天`);
    await screen.findByText(String(100 + days));
  }
  expect(windows).toEqual([30, 1, 7, 90]);
});

const row = { work_key: 'proposal:p', case_id: 'c', proposal_id: 'p', generation: 3, priority: 'P2', next_action: 'wait_system', requires_action: false,
  signal_count: 2, title: '订单口径', target_ref: 'concept:order', source_channels: ['correction'], status: 'PUBLISHED_UNVERIFIED',
  has_conflict: false, updated_at: new Date().toISOString(), unique_reporters: 2 };
const record = { case_id: 'c', proposal_id: 'p', status: row.status, release_id: 'rel1', verification_id: 'v1',
  basis: '首版交付', created_at: row.updated_at, verified_by_user_id: null, verified_at: null, recurrence_count: 0 };
const proposal = (id: string) => ({ project_id: 'dw', proposal_id: id, title: '订单定义', source: 'gaps',
  status: 'approved', current_revision: 1, manifest_sha256: 'manifest', evidence_sha256: 'evidence', base_commits: {},
  files: [], file_paths: [], affected_metrics: [], revisions: [], decisions: [], field_pairs: [], evidence_refs: [], ambiguous_candidates: [] });
function caseFlow(status: string, archived = false, stays = false, intercept?: (path: string) => Response | undefined) {
  let reads = 0;
  let caseReads = 0;
  let current: Omit<typeof row, 'proposal_id'> & { proposal_id: string | null } = { ...row, status };
  const writes: unknown[] = [];
  const history = [record];
  const app = start((path, method, body) => {
    const override = intercept?.(path);
    if (override) return override;
    if (path.startsWith('inbox')) {
      reads++;
      return ok(!stays && reads > 1 ? inbox : { ...inbox, total: 1, items: [current] });
    }
    if (path === 'items/p') return ok(proposal('p'));
    if (path === 'cases/c') {
      caseReads++;
      return ok({ ...current, claim_groups: [], actions: [], signals: [] });
    }
    if (path === 'cases/c/verifications') return ok({ items: history });
    if (path === 'cases/c/verify' && method === 'POST') {
      writes.push(body);
      if (writes.length === 1) return problem('CASE_NOT_PUBLISHED', '发布版本未覆盖该提案');
      const { outcome, basis, release_id } = Object(body);
      current = outcome === 'REGRESSED'
        ? { ...current, generation: 4, proposal_id: null, priority: 'P1', status: 'NEEDS_REVIEW', requires_action: true, next_action: 'triage', title: '订单口径（已重开）' }
        : { ...current, generation: 4, status: outcome };
      history.unshift({ ...record, status: outcome, basis, release_id, verification_id: 'v2' });
      return ok(history[0]);
    }
  }, archived ? { ...project, status: 'archived' } : project);
  return { ...app, writes, reads: () => reads, caseReads: () => caseReads };
}
it.each([['PUBLISHED_UNVERIFIED', '已发布待复验', 'VERIFIED_RESOLVED'], ['VERIFIED_RESOLVED', '已验证解决', 'REGRESSED']])(
  '%s 读取历史、保留冲突输入并提交 %s 的复验结论', async (status, badge, outcome) => {
    const app = caseFlow(status);
    fireEvent.click(await screen.findByTestId('distill-item-p'));
    await screen.findByText('首版交付');
    expect(screen.getAllByText(badge).length).toBeGreaterThan(0);
    expect(screen.getByLabelText('发布版本 ID')).toHaveValue('rel1');
    const readsBeforeVerification=app.caseReads();
    change('复验结论', outcome);
    if (outcome === 'REGRESSED') expect(screen.getByText(/自动重新打开事项并升至 P1/)).toBeVisible();
    change('复验依据', '同题回放');
    const submit = screen.getByRole('button', { name: '提交复验' });
    await act(async()=>{
      fireEvent.click(submit);
      fireEvent.click(submit);
    });
    await screen.findByText(/发布版本未覆盖该提案/);
    expect(app.writes).toHaveLength(1);
    expect(app.reads()).toBe(1);
    expect(screen.getByLabelText('复验依据')).toHaveValue('同题回放');
    change('发布版本 ID', 'rel2');
    expect(screen.getByLabelText('发布版本 ID')).toHaveValue('rel2');
    fireEvent.click(submit);
    await waitFor(() => expect(app.reads()).toBe(2));
    await waitFor(() => expect(app.caseReads()).toBeGreaterThan(readsBeforeVerification));
    expect(app.writes).toEqual(['rel1', 'rel2'].map(release_id => ({ release_id, outcome, basis: '同题回放' })));
    if (outcome === 'REGRESSED') {
      await screen.findByLabelText('处置方式');
      expect(await screen.findByRole('heading', { name: '订单口径（已重开）' })).toBeVisible();
      expect(screen.getByText(/已重新打开事项/)).toBeVisible();
      expect(screen.queryByText('订单定义')).toBeNull();
    } else await screen.findByText('同题回放');
  });

it('复发后留在队列，解除旧稿并刷新当前漏斗窗口', async () => {
  const windows: number[] = [];
  caseFlow('VERIFIED_RESOLVED', false, true, path => {
    if (path.startsWith('governance/funnel')) {
      const days = Number(path.split('=')[1]);
      windows.push(days);
      return ok({ ...funnel, days });
    }
  });
  await click('演进漏斗');
  await click('7 天');
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  change('复验结论', 'REGRESSED');
  change('复验依据', '回放失败');
  await click('提交复验');
  await screen.findByText(/发布版本未覆盖/);
  await click('提交复验');
  await screen.findByLabelText('处置方式');
  expect(screen.queryByText('订单定义')).toBeNull();
  expect(screen.getByText(/已重新打开事项/)).toBeVisible();
  expect(await screen.findByRole('heading', { name: '订单口径（已重开）' })).toBeVisible();
  expect(windows).toEqual([30, 7, 7]);
});

it('普通刷新发现其他审校人已解绑提案时清除旧详情', async () => {
  let reopened = false;
  const updated = { ...row, proposal_id: null, status: 'NEEDS_REVIEW', generation: 4, priority: 'P1', next_action: 'triage' };
  caseFlow('COMMITTED', false, true, path => {
    if (!reopened) return;
    if (path.startsWith('inbox')) return ok({ ...inbox, items: [updated], total: 1 });
    if (path === 'cases/c') return ok({ ...updated, claim_groups: [], signals: [], actions: [] });
  });
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  reopened = true;
  await click('刷新');
  await screen.findByLabelText('处置方式');
  expect(screen.queryByTestId('distill-detail-panel')).toBeNull();
  expect(screen.queryByText('提交复验')).toBeNull();
});

it('409 后切项返回及刷新详情仍保留该事项的复验草稿', async () => {
  caseFlow('COMMITTED', false, true);
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  change('复验结论', 'REGRESSED');
  change('发布版本 ID', 'r3');
  change('复验依据', '重新回放');
  await click('提交复验');
  await screen.findByText(/发布版本未覆盖/);
  fireEvent.click(screen.getByText('返回审校列表'));
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  expect(screen.getByLabelText('复验依据')).toHaveValue('重新回放');
  await click('刷新');
  await screen.findByText('首版交付');
  expect(screen.getByLabelText('复验结论')).toHaveValue('REGRESSED');
  expect(screen.getByLabelText('发布版本 ID')).toHaveValue('r3');
  expect(screen.getByLabelText('复验依据')).toHaveValue('重新回放');
});

it('归档项目仍可查阅已提交事项历史，禁止写入策略、域、自动对齐和复验', async () => {
  caseFlow('COMMITTED', true);
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  expect(screen.getByRole('region',{name:'发布后复验'})).toHaveTextContent('已提交');
  await click('治理策略');
  for (const name of ['保存治理策略', '手动触发', '登记业务域', '提交复验']) {
    expect(await screen.findByRole('button', { name })).toBeDisabled();
  }
});

it('治理草稿跨工具和关闭保留，切项目后清空', async () => {
  const app = start(() => undefined);
  await click('治理策略');
  await screen.findByLabelText('每日 LLM 调用预算');
  change('每日 LLM 调用预算', '17');
  change('新业务域', '订单');
  change('新业务域负责人 ID', 'alice');
  await click('演进漏斗');
  await click('治理策略');
  await click('治理策略');
  await click('治理策略');
  expect(await screen.findByLabelText('每日 LLM 调用预算')).toHaveValue(17);
  expect(screen.getByLabelText('新业务域')).toHaveValue('订单');
  expect(screen.getByLabelText('新业务域负责人 ID')).toHaveValue('alice');
  app.rerender(ui({ ...project, project_id: 'other' }));
  await click('治理策略');
  expect(await screen.findByLabelText('每日 LLM 调用预算')).toHaveValue(80);
  expect(screen.getByLabelText('新业务域负责人 ID')).toHaveValue('');
});

it.each(['每日 LLM 调用预算', '新业务域负责人 ID'])('隐藏治理工具后 %s 草稿仍阻止离开', async label => {
  start(() => undefined, project, true);
  await click('治理策略');
  await screen.findByLabelText(label);
  change(label, '17');
  await click('治理策略');
  expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(false);
});

it('不同事项独立保留复验依据，失权后清空全部受限草稿', async () => {
  const other = { ...row, work_key: 'proposal:q', case_id: 'd', proposal_id: 'q' };
  const app = start(path => {
    if (path.startsWith('inbox')) return ok({ ...inbox, items: [row, other], total: 2 });
    if (path.startsWith('items/')) return ok(proposal(path.slice(6)));
    if (path.endsWith('/verifications')) return ok({ items: [] });
    if (path.startsWith('cases/')) return ok({ ...(path === 'cases/c' ? row : other), claim_groups: [], signals: [] });
  });
  const open = async (id: string) => {
    fireEvent.click(await screen.findByTestId(`distill-item-${id}`));
    await screen.findByText('暂无复验记录');
  };
  await open('p');
  change('复验依据', '甲事项');
  await open('q');
  expect(screen.getByLabelText('复验依据')).toHaveValue('');
  change('复验依据', '乙事项');
  await open('p');
  expect(screen.getByLabelText('复验依据')).toHaveValue('甲事项');
  await click('治理策略');
  await screen.findByLabelText('新业务域');
  change('新业务域', '临时域');
  app.rerender(<DistillationReviewPanel project={project} subView="all" canAlign={false} />);
  openClues();
  await open('p');
  expect(screen.getByLabelText('复验依据')).toHaveValue('');
  await click('治理策略');
  expect(await screen.findByLabelText('新业务域')).toHaveValue('');
});

it('执行人撤权后停用对齐时清空执行人', async () => {
  const writes: unknown[] = [];
  start((path, method, body) => {
    if (method === 'PUT' && path.endsWith('/policy')) {
      writes.push(body);
      return Object(body).auto_alignment_actor_user_id ? problem('FORBIDDEN', '撤权', 403)
        : ok({ ...policy, ...Object(body), policy_version: 2 });
    }
  });
  await click('治理策略');
  fireEvent.click(await screen.findByLabelText('启用自动对齐'));
  await click('保存治理策略');
  expect(writes).toEqual([{ auto_alignment_enabled: false, auto_alignment_actor_user_id: null }]);
  await screen.findByText('治理策略已保存');
});

const input = { release_id: 'rel1', outcome: 'REGRESSED' as const, basis: '复发' };
const jobData = { job_id: 'j', state: 'running', b_version: 'b', partial: false, failed: 0, processed: 0, remaining: 2 };
const validPolicy = { ...policy, policy_version: 1 };
it.each([
  ['策略枚举', () => api.getPolicy('dw'), { ...validPolicy, approval_mode: 'invalid' }],
  ['策略版本', () => api.putPolicy('dw', policy as api.PolicyInput), { ...validPolicy, policy_version: -1 }],
  ['业务域列表', () => api.getDomains('dw'), { items: [{ ...domain, owner_user_id: 3 }] }],
  ['业务域关联', () => api.putDomain('dw', 'other', { owner_user_id: null }), domain],
  ['任务缺字段', () => api.getAutoAlignment('dw'), { ...jobData, partial: undefined }],
  ['任务状态', () => api.triggerAutoAlignment('dw'), { ...jobData, state: 'unknown' }],
  ['触发返回空', () => api.triggerAutoAlignment('dw'), null],
  ['历史数组', () => api.getVerifications('dw', 'c'), {}],
  ['历史跨事项', () => api.getVerifications('dw', 'c'), { items: [{ ...record, case_id: 'other' }] }],
  ['复验版本', () => api.verifyCase('dw', 'c', input), { ...record, status: 'REGRESSED', release_id: 'other' }],
  ['复验结论', () => api.verifyCase('dw', 'c', input), record],
  ['窗口', () => api.getFunnel('dw', 30), { ...funnel, days: 7 }],
] as const)('拒绝异常响应 %s', async (_, request, data) => {
  vi.stubGlobal('fetch', vi.fn(async () => ok(data)));
  expect(await request()).toMatchObject({ ok: false, requestId: 'r', data: null });
});

it('九个请求均禁止缓存，最近任务允许 null', async () => {
  const fetcher = vi.fn(async (_url: string, _init: RequestInit) => ok(null));
  vi.stubGlobal('fetch', fetcher);
  expect(await api.getAutoAlignment('dw')).toMatchObject({ ok: true, data: null });
  await Promise.all([api.getPolicy('dw'), api.putPolicy('dw', policy as api.PolicyInput), api.getDomains('dw'),
    api.putDomain('dw', 'a', { owner_user_id: null }), api.triggerAutoAlignment('dw'), api.getFunnel('dw', 7),
    api.getVerifications('dw', 'c'), api.verifyCase('dw', 'c', input)]);
  expect(fetcher.mock.calls.map(([, options]) => options.cache)).toEqual(Array(9).fill('no-store'));
});

it.each([{ recurrence_rate: undefined }, { total_turns: '100' }, { daily_budget: { limit: 1 } }, { days: 1 }, { recurrence_rate: 1.2 }])('漏斗异常时关闭统计并提供请求号 %j', async patch => {
  start(path => path.startsWith('governance/funnel') ? ok({ ...funnel, days: 30, ...patch }) : undefined);
  await click('演进漏斗');
  await screen.findByText(/request_id.*r/);
  expect(screen.queryByRole('progressbar')).toBeNull();
});

it('策略写入断网后保留草稿，回读失败继续锁定，核对成功后才可重试', async () => {
  let reads = 0;
  let writes = 0;
  start((path, method) => {
    if (path !== 'governance/policy') return;
    if (method === 'PUT') { writes++; throw new TypeError('offline'); }
    reads++;
    if (reads === 2) return problem('READ_FAILED', '策略读取失败', 503);
    return ok({ ...validPolicy, policy_version: reads });
  });
  await click('治理策略');
  await screen.findByLabelText('每日 LLM 调用预算');
  change('每日 LLM 调用预算', '19');
  await click('保存治理策略');
  await screen.findByText(/策略读取失败.*request_id.*err/);
  expect(screen.getByText('保存治理策略')).toBeDisabled();
  expect(screen.queryByText('已核对回读结果')).toBeNull();
  await click('重新读取');
  await screen.findByText(/服务端策略 v3.*预算 80/);
  expect(screen.getByLabelText('每日 LLM 调用预算')).toHaveValue(19);
  expect(screen.getByText('保存治理策略')).toBeDisabled();
  await click('已核对回读结果');
  expect(screen.getByText('保存治理策略')).toBeEnabled();
  expect(writes).toBe(1);
});

it('负责人写入响应不可解析，自动回读台账且不丢失输入', async () => {
  let reads = 0;
  start((path, method) => {
    if (method === 'PUT') return new Response('broken', { headers: { 'X-Request-Id': 'broken-id' } });
    if (path === 'governance/domains') return ok({ items: [{ ...domain, owner_user_id: ++reads === 1 ? null : 'alice' }] });
  });
  await click('治理策略');
  await screen.findByLabelText('机票负责人 ID');
  change('机票负责人 ID', 'alice');
  await click('指定负责人');
  await screen.findByText(/写入结果不确定.*broken-id/);
  await screen.findByText(/· alice/);
  expect(screen.getByLabelText('机票负责人 ID')).toHaveValue('alice');
  expect(screen.getByText('指定负责人')).toBeDisabled();
  expect(reads).toBe(2);
});

it('触发返回 503 后在回读期间及核对前锁定，切工具不会绕过', async () => {
  let reads = 0;
  let finish!: (response: Response) => void;
  start(path => {
    if (path.endsWith('/trigger')) return problem('TIMEOUT', '任务超时', 503);
    if (path.endsWith('/auto-alignment')) return ++reads === 1 ? ok(null) : new Promise(resolve => { finish = resolve; });
  });
  await click('治理策略');
  await screen.findByText('暂无任务');
  await click('手动触发');
  await screen.findByText(/写入结果不确定.*err/);
  expect(screen.getByText('手动触发')).toBeDisabled();
  await click('演进漏斗');
  await act(async () => finish(ok(jobData)));
  await click('治理策略');
  await screen.findByText(/j · running/);
  expect(screen.getByText('手动触发')).toBeDisabled();
  await click('已核对回读结果');
  expect(screen.getByText('手动触发')).toBeEnabled();
  expect(reads).toBe(2);
});

it('复验写入关联异常自动回读历史，刷新后仍需核对', async () => {
  let reads = 0;
  caseFlow('COMMITTED', false, true, path => {
    if (path.endsWith('/verify')) return ok({ ...record, status: 'VERIFIED_RESOLVED', proposal_id: 'wrong' });
    if (path.endsWith('/verifications')) return ok({ items: [{ ...record, basis: ++reads === 1 ? '首版交付' : '回读历史' }] });
  });
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  change('复验依据', '待保留输入');
  await click('提交复验');
  await screen.findByText('回读历史');
  expect(screen.getByText('提交复验')).toBeDisabled();
  expect(reads).toBe(2);
  await click('刷新');
  await screen.findByText('回读历史');
  expect(screen.getByLabelText('复验依据')).toHaveValue('待保留输入');
  expect(screen.getByText('提交复验')).toBeDisabled();
  await click('已核对回读结果');
  expect(screen.getByText('提交复验')).toBeEnabled();
});

it('历史缺少数组时即使填写依据也不能复验', async () => {
  caseFlow('COMMITTED', false, true, path => path.endsWith('/verifications') ? ok({}) : undefined);
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText(/响应格式.*request_id.*r/);
  expect(screen.getByLabelText('复验依据')).toBeDisabled();
  expect(screen.getByText('提交复验')).toBeDisabled();
});

it('策略未知审批模式时禁止保存和触发，重新读取后恢复', async () => {
  let reads = 0;
  start(path => path.endsWith('/policy') ? ok(++reads === 1 ? { ...validPolicy, approval_mode: 'unknown' } : validPolicy) : undefined);
  await click('治理策略');
  await screen.findByText(/响应格式.*request_id.*r/);
  expect(screen.queryByText('保存治理策略')).toBeNull();
  expect(screen.getByText('手动触发')).toBeDisabled();
  await click('重新读取');
  expect(await screen.findByText('保存治理策略')).toBeEnabled();
});

it('策略阻止触发时提供请求号和刷新入口，重新读取停用状态后禁止触发', async () => {
  let reads = 0;
  start(path => {
    if (path.endsWith('/policy')) return ok({ ...validPolicy, auto_alignment_enabled: ++reads === 1 });
    if (path.endsWith('/trigger')) return problem('AUTO_ALIGNMENT_POLICY_BLOCKED', '已停用');
  });
  await click('治理策略');
  await screen.findByText('暂无任务');
  await click('手动触发');
  await screen.findByText(/请刷新策略.*执行人授权.*request_id.*err/);
  await click('刷新策略');
  await waitFor(() => expect(screen.getByLabelText('启用自动对齐')).not.toBeChecked());
  expect(screen.getByText('手动触发')).toBeDisabled();
});

it('任务刷新异常时禁止沿用上次的触发权限', async () => {
  let reads = 0;
  start(path => path.endsWith('/auto-alignment') ? ok(++reads === 1 ? null : { job_id: 'missing' }) : undefined);
  await click('治理策略');
  await screen.findByText('暂无任务');
  await click('刷新任务');
  await screen.findByText(/响应格式.*request_id.*r/);
  expect(screen.getByText('手动触发')).toBeDisabled();
});

it('复验历史隐藏疑似凭据，表单阻止发送并提示脱敏', async () => {
  const app = caseFlow('COMMITTED', false, true, path => path.endsWith('/verifications')
    ? ok({ items: [{ ...record, basis: 'Bearer sample-only' }] }) : undefined);
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('已隐藏疑似凭据');
  expect(screen.queryByText(/sample-only/)).toBeNull();
  for (const value of ['sk-example', 'Bearer example', 'eyJexample.payload']) {
    change('复验依据', value);
    expect(screen.getByText('提交复验')).toBeDisabled();
    fireEvent.submit(screen.getByText('提交复验').closest('form')!);
  }
  expect(app.writes).toEqual([]);
  change('复验依据', '已脱敏');
  expect(screen.getByText('提交复验')).toBeEnabled();
});

it('切换到纯知识项目后丢弃旧项目迟到的域台账，并隐藏自动对齐', async () => {
  let finish!: (response: Response) => void;
  const app = start(path => {
    if (path === 'governance/domains') return new Promise(resolve => { finish = resolve; });
  });
  await click('治理策略');
  await screen.findByLabelText('每日 LLM 调用预算');
  app.rerender(ui({ ...project, project_id: 'other', type: 'knowledge_only' }));
  await click('治理策略');
  await screen.findByText('暂无登记业务域');
  await act(async () => finish(ok({ items: [domain] })));
  expect(screen.queryByLabelText('机票负责人 ID')).toBeNull();
  expect(screen.queryByText('启用自动对齐')).toBeNull();
});

it('外部审校人解绑提案且事项离开当前筛选时，普通刷新按 case_id 同步解除旧详情与草稿', async () => {
  let reopened = false;
  const updated = { ...row, proposal_id: null, status: 'NEEDS_REVIEW', generation: 4, priority: 'P1', next_action: 'triage', title: '订单口径（外部回退）' };
  start(path => {
    if (path.startsWith('inbox')) return ok(reopened ? inbox : { ...inbox, items: [row], total: 1 });
    if (path === 'items/p') return ok(proposal('p'));
    if (path === 'cases/c/verifications') return ok({ items: [record] });
    if (path === 'cases/c') return ok({ ...(reopened ? updated : row), claim_groups: [], signals: [], actions: [] });
  }, project, true);
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  change('复验依据', '尚未提交的草稿');
  expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(false);
  reopened = true;
  await click('刷新');
  await screen.findByLabelText('处置方式');
  expect(await screen.findByRole('heading', { name: '订单口径（外部回退）' })).toBeVisible();
  expect(screen.queryByTestId('distill-detail-panel')).toBeNull();
  expect(screen.queryByText('提交复验')).toBeNull();
  expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true);
});

it.each([
  ['缺少 message/request_id/data', { code: 'OK' }],
  ['缺少 request_id', { code: 'OK', message: 'ok', data: null }],
  ['空白 request_id', { code: 'OK', message: 'ok', request_id: '   ', data: null }],
  ['缺少 message', { code: 'OK', request_id: 'r', data: null }],
  ['message 非字符串', { code: 'OK', message: 123, request_id: 'r', data: null }],
] as const)('最近任务异常成功信封（%s）进入错误态并锁定手动触发', async (_, payload) => {
  start(path => path === 'governance/auto-alignment' ? jsonResponse(payload, 200) : undefined);
  await click('治理策略');
  await screen.findByText(/响应信封格式异常/);
  expect(screen.queryByText('暂无任务')).toBeNull();
  expect(screen.getByRole('button', { name: '手动触发' })).toBeDisabled();
});

it('复发回退已落库但收到 503，自动回读历史核对提交人归属后立即同步解绑并刷新漏斗当前窗口', async () => {
  const windows: number[] = [];
  let committed = false;
  const reopened = { ...row, proposal_id: null, status: 'NEEDS_REVIEW', generation: 4, priority: 'P1', next_action: 'triage', title: '订单口径（503已落库）' };
  const persisted = { ...record, verification_id: 'v2', status: 'REGRESSED', release_id: 'rel1', basis: '同题回放复发', verified_by_user_id: 'alice' };
  start((path, method) => {
    if (path.startsWith('governance/funnel')) {
      const days = Number(path.split('=')[1]);
      windows.push(days);
      return ok({ ...funnel, days });
    }
    if (path.startsWith('inbox')) return ok(committed ? inbox : { ...inbox, items: [row], total: 1 });
    if (path === 'items/p') return ok(proposal('p'));
    if (path === 'cases/c') return ok({ ...(committed ? reopened : row), claim_groups: [], signals: [], actions: [] });
    if (path === 'cases/c/verifications') return ok({ items: committed ? [persisted, record] : [record] });
    if (path === 'cases/c/verify' && method === 'POST') {
      committed = true;
      return problem('UPSTREAM_TIMEOUT', '上游响应超时', 503);
    }
  }, project, true);
  await click('演进漏斗');
  await click('7 天');
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  change('复验结论', 'REGRESSED');
  change('复验依据', '同题回放复发');
  await click('提交复验');
  await screen.findByLabelText('处置方式');
  expect(await screen.findByRole('heading', { name: '订单口径（503已落库）' })).toBeVisible();
  expect(screen.getByText(/回读确认提交已生效：已重新打开事项/)).toBeVisible();
  expect(screen.queryByTestId('distill-detail-panel')).toBeNull();
  expect(screen.queryByText('提交复验')).toBeNull();
  expect(windows).toEqual([30, 7, 7]);
  expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true);
});

it('两名维护者并发修改策略不同字段时，刷新合并未编辑项且保存仅提交本人改动', async () => {
  const writes: unknown[] = [];
  let serverPolicy: Record<string, unknown> = { ...policy, policy_version: 1 };
  start((path, method, body) => {
    if (path !== 'governance/policy') return;
    if (method === 'GET') return ok(serverPolicy);
    if (method === 'PUT') {
      writes.push(body);
      serverPolicy = { ...serverPolicy, ...Object(body), policy_version: Number(serverPolicy.policy_version) + 1 };
      return ok(serverPolicy);
    }
  });
  await click('治理策略');
  await screen.findByLabelText('每日 LLM 调用预算');
  expect(screen.getByLabelText('启用自动对齐')).toBeChecked();
  change('每日 LLM 调用预算', '50');
  serverPolicy = { ...serverPolicy, auto_alignment_enabled: false, auto_alignment_actor_user_id: null, policy_version: 2 };
  await click('刷新策略');
  await screen.findByText(/服务端策略已更新至 v2/);
  expect(screen.getByLabelText('启用自动对齐')).not.toBeChecked();
  expect(screen.getByLabelText('每日 LLM 调用预算')).toHaveValue(50);
  await click('保存治理策略');
  await screen.findByText('治理策略已保存');
  expect(writes).toEqual([{ daily_llm_call_budget: 50 }]);
  expect(serverPolicy.auto_alignment_enabled).toBe(false);
});

it('两名维护者修改同一策略字段时，刷新展示冲突告警并需明确确认后才允许覆盖', async () => {
  const writes: unknown[] = [];
  let serverPolicy: Record<string, unknown> = { ...policy, policy_version: 1 };
  start((path, method, body) => {
    if (path !== 'governance/policy') return;
    if (method === 'GET') return ok(serverPolicy);
    if (method === 'PUT') {
      writes.push(body);
      serverPolicy = { ...serverPolicy, ...Object(body), policy_version: Number(serverPolicy.policy_version) + 1 };
      return ok(serverPolicy);
    }
  });
  await click('治理策略');
  await screen.findByLabelText('每日 LLM 调用预算');
  change('每日 LLM 调用预算', '50');
  serverPolicy = { ...serverPolicy, daily_llm_call_budget: 60, policy_version: 2 };
  await click('刷新策略');
  await screen.findByText(/存在冲突.*每日 LLM 调用预算（服务端最新：60）/);
  expect(screen.getByRole('button', { name: '保存治理策略' })).toBeDisabled();
  await click('确认按草稿覆盖冲突字段');
  expect(screen.getByRole('button', { name: '保存治理策略' })).toBeEnabled();
  await click('保存治理策略');
  await screen.findByText('治理策略已保存');
  expect(writes).toEqual([{ daily_llm_call_budget: 50 }]);
});

it('深链选中事项在外部解绑离开筛选且回读延迟时仍解除旧详情，中途切项则忽略迟到回读', async () => {
  window.history.pushState({}, '', '/p/dw/distillation/all?proposal=p');
  try {
    let reopened = false;
    let delayed = false;
    let resolveCase!: (response: Response) => void;
    const other = { ...row, work_key: 'proposal:q', case_id: 'd', proposal_id: 'q', title: '另一事项' };
    const updated = { ...row, proposal_id: null, status: 'NEEDS_REVIEW', generation: 4, priority: 'P1', next_action: 'triage', title: '深链回退事项' };
    start(path => {
      if (path.startsWith('inbox')) return ok(reopened ? { ...inbox, items: [other], total: 1 } : { ...inbox, items: [row, other], total: 2 });
      if (path === 'items/p') return ok(proposal('p'));
      if (path === 'items/q') return ok({ ...proposal('q'), title: '另一提案' });
      if (path === 'cases/c/verifications') return ok({ items: [record] });
      if (path === 'cases/d/verifications') return ok({ items: [{ ...record, case_id: 'd', proposal_id: 'q' }] });
      if (path === 'cases/c') {
        if (reopened && !delayed) {
          delayed = true;
          return new Promise(resolve => { resolveCase = resolve; });
        }
        return ok({ ...(reopened ? updated : row), claim_groups: [], signals: [], actions: [] });
      }
      if (path === 'cases/d') return ok({ ...other, claim_groups: [], signals: [], actions: [] });
    });
    await screen.findByText('首版交付');
    reopened = true;
    await click('刷新');
    await waitFor(() => expect(resolveCase).toBeTypeOf('function'));
    await act(async () => resolveCase(ok({ ...updated, claim_groups: [], signals: [], actions: [] })));
    await screen.findByLabelText('处置方式');
    expect(await screen.findByRole('heading', { name: '深链回退事项' })).toBeVisible();
    expect(screen.queryByTestId('distill-detail-panel')).toBeNull();

    // 切到另一事项后再次触发离开筛选与延迟回读，中途返回列表不应被迟到响应覆盖
    fireEvent.click(await screen.findByTestId('distill-item-q'));
    await screen.findByText('另一提案');
    let resolveOther!: (response: Response) => void;
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      const path = url.replace('/api/v1/distillation/dw/', '');
      if (path.startsWith('inbox')) return ok(inbox);
      if (path === 'cases/d') return new Promise(resolve => { resolveOther = resolve; });
      return ok(null);
    }));
    await click('刷新');
    await waitFor(() => expect(resolveOther).toBeTypeOf('function'));
    fireEvent.click(screen.getByText('返回审校列表'));
    await act(async () => resolveOther(ok({ ...other, proposal_id: null, status: 'NEEDS_REVIEW', generation: 4, title: '不应抢占' })));
    expect(screen.queryByRole('heading', { name: '不应抢占' })).toBeNull();
  } finally {
    window.history.pushState({}, '', '/');
  }
});

it.each([
  ['响应头存在但正文缺 request_id', { code: 'OK', message: 'ok', data: null }],
  ['响应头存在但正文 request_id 为空串', { code: 'OK', message: 'ok', request_id: '', data: null }],
  ['响应头存在但正文缺 data 字段', { code: 'OK', message: 'ok', request_id: 'body-id' }],
] as const)('携带 X-Request-Id 响应头时仍拒绝异常正文信封（%s）并保留诊断请求号', async (_, payload) => {
  start(path => path === 'governance/auto-alignment'
    ? new Response(JSON.stringify(payload), { status: 200, headers: { 'Content-Type': 'application/json', 'X-Request-Id': 'header-id' } })
    : undefined);
  await click('治理策略');
  await screen.findByText(/响应信封格式异常.*request_id (?:body-id|header-id)/);
  expect(screen.queryByText('暂无任务')).toBeNull();
  expect(screen.getByRole('button', { name: '手动触发' })).toBeDisabled();
});

it('提交复验通过遇 503，回读出现其他审校人的复发回退时同步解绑但不误报本人提交生效', async () => {
  const windows: number[] = [];
  let submitted = false;
  const reopened = { ...row, proposal_id: null, status: 'NEEDS_REVIEW', generation: 4, priority: 'P1', next_action: 'triage', title: '他人回退后重开' };
  const otherRegression = { ...record, verification_id: 'v-other', status: 'REGRESSED', release_id: 'rel1', basis: '其他审校人回放失败', verified_by_user_id: 'bob' };
  start((path, method) => {
    if (path.startsWith('governance/funnel')) {
      const days = Number(path.split('=')[1]);
      windows.push(days);
      return ok({ ...funnel, days });
    }
    if (path.startsWith('inbox')) return ok(submitted ? inbox : { ...inbox, items: [row], total: 1 });
    if (path === 'items/p') return ok(proposal('p'));
    if (path === 'cases/c') return ok({ ...(submitted ? reopened : row), claim_groups: [], signals: [], actions: [] });
    if (path === 'cases/c/verifications') return ok({ items: submitted ? [otherRegression, record] : [record] });
    if (path === 'cases/c/verify' && method === 'POST') {
      submitted = true;
      return problem('UPSTREAM_TIMEOUT', '上游超时', 503);
    }
  });
  await click('演进漏斗');
  await click('7 天');
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  change('复验结论', 'VERIFIED_RESOLVED');
  change('复验依据', '我方验证通过');
  await click('提交复验');
  await screen.findByLabelText('处置方式');
  expect(screen.getByText(/未确认本次提交生效；回读发现事项已产生复发回退记录（提交人 bob）/)).toBeVisible();
  expect(screen.queryByText(/回读确认提交已生效/)).toBeNull();
  expect(screen.queryByTestId('distill-detail-panel')).toBeNull();
  expect(windows).toEqual([30, 7, 7]);
});

it('他人提交完全相同内容的复发回退且本人提交收到 503 时，同步解绑但不误报本人提交生效', async () => {
  let submitted = false;
  const reopened = { ...row, proposal_id: null, status: 'NEEDS_REVIEW', generation: 4, priority: 'P1', next_action: 'triage', title: '他人同内容回退' };
  const sameContentOtherUser = { ...record, verification_id: 'v-bob', status: 'REGRESSED', release_id: 'rel1', basis: '回放失败', verified_by_user_id: 'bob' };
  start((path, method) => {
    if (path.startsWith('inbox')) return ok(submitted ? inbox : { ...inbox, items: [row], total: 1 });
    if (path === 'items/p') return ok(proposal('p'));
    if (path === 'cases/c') return ok({ ...(submitted ? reopened : row), claim_groups: [], signals: [], actions: [] });
    if (path === 'cases/c/verifications') return ok({ items: submitted ? [sameContentOtherUser, record] : [record] });
    if (path === 'cases/c/verify' && method === 'POST') {
      submitted = true;
      return problem('UPSTREAM_TIMEOUT', '上游超时', 503);
    }
  });
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  change('复验结论', 'REGRESSED');
  change('复验依据', '回放失败');
  await click('提交复验');
  await screen.findByLabelText('处置方式');
  expect(screen.getByText(/未确认本次提交生效；回读发现事项已产生复发回退记录（提交人 bob）/)).toBeVisible();
  expect(screen.queryByText(/回读确认提交已生效/)).toBeNull();
});

it('默认策略 v1 与他人首次持久化 v1 发生同字段修改时，刷新识别冲突并阻断直接覆盖', async () => {
  const writes: unknown[] = [];
  let serverPolicy: Record<string, unknown> = { ...policy, daily_llm_call_budget: 200, policy_version: 1 };
  start((path, method, body) => {
    if (path !== 'governance/policy') return;
    if (method === 'GET') return ok(serverPolicy);
    if (method === 'PUT') {
      writes.push(body);
      serverPolicy = { ...serverPolicy, ...Object(body), policy_version: 2 };
      return ok(serverPolicy);
    }
  });
  await click('治理策略');
  expect(await screen.findByLabelText('每日 LLM 调用预算')).toHaveValue(200);
  change('每日 LLM 调用预算', '50');
  serverPolicy = { ...serverPolicy, daily_llm_call_budget: 60, policy_version: 1 };
  await click('刷新策略');
  await screen.findByText(/存在冲突.*每日 LLM 调用预算（服务端最新：60）/);
  expect(screen.getByRole('button', { name: '保存治理策略' })).toBeDisabled();
  expect(writes).toEqual([]);
});

it('非当前事项被外部解绑后，刷新列表自动清理该事项残留复验草稿并解除离开保护', async () => {
  let unboundA = false;
  const other = { ...row, work_key: 'proposal:q', case_id: 'd', proposal_id: 'q', title: '事项 B' };
  const reopenedA = { ...row, proposal_id: null, status: 'NEEDS_REVIEW', generation: 4, priority: 'P1', next_action: 'triage' };
  start(path => {
    if (path.startsWith('inbox')) return ok({ ...inbox, items: [unboundA ? reopenedA : row, other], total: 2 });
    if (path === 'items/p') return ok(proposal('p'));
    if (path === 'items/q') return ok(proposal('q'));
    if (path === 'cases/c/verifications') return ok({ items: [record] });
    if (path === 'cases/d/verifications') return ok({ items: [{ ...record, case_id: 'd', proposal_id: 'q' }] });
    if (path === 'cases/c') return ok({ ...(unboundA ? reopenedA : row), claim_groups: [], signals: [], actions: [] });
    if (path === 'cases/d') return ok({ ...other, claim_groups: [], signals: [], actions: [] });
  }, project, true);
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  change('复验依据', '事项 A 草稿');
  expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(false);
  fireEvent.click(await screen.findByTestId('distill-item-q'));
  await screen.findByText('首版交付');
  unboundA = true;
  await click('刷新');
  await waitFor(() => expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true));
});

it('取消自动对齐与他人更换执行人并发时，刷新检出执行人联动冲突并阻断直接清空', async () => {
  const writes: unknown[] = [];
  let serverPolicy: Record<string, unknown> = { ...policy, auto_alignment_enabled: true, auto_alignment_actor_user_id: 'operator', policy_version: 1 };
  start((path, method, body) => {
    if (path !== 'governance/policy') return;
    if (method === 'GET') return ok(serverPolicy);
    if (method === 'PUT') {
      writes.push(body);
      serverPolicy = { ...serverPolicy, ...Object(body), policy_version: Number(serverPolicy.policy_version) + 1 };
      return ok(serverPolicy);
    }
  });
  await click('治理策略');
  fireEvent.click(await screen.findByLabelText('启用自动对齐'));
  serverPolicy = { ...serverPolicy, auto_alignment_actor_user_id: 'bob', policy_version: 2 };
  await click('刷新策略');
  await screen.findByText(/存在冲突.*执行人用户 ID（服务端最新：bob）/);
  expect(screen.getByRole('button', { name: '保存治理策略' })).toBeDisabled();
  expect(writes).toEqual([]);
  await click('确认按草稿覆盖冲突字段');
  await click('保存治理策略');
  await screen.findByText('治理策略已保存');
  expect(writes).toEqual([{ auto_alignment_enabled: false, auto_alignment_actor_user_id: null }]);
});

it('修改执行人与他人停用自动对齐并发时，刷新告警且确认覆盖后真实提交启用与新执行人而非空载荷', async () => {
  const writes: unknown[] = [];
  let serverPolicy: Record<string, unknown> = { ...policy, auto_alignment_enabled: true, auto_alignment_actor_user_id: 'operator', policy_version: 1 };
  start((path, method, body) => {
    if (path !== 'governance/policy') return;
    if (method === 'GET') return ok(serverPolicy);
    if (method === 'PUT') {
      writes.push(body);
      serverPolicy = { ...serverPolicy, ...Object(body), policy_version: Number(serverPolicy.policy_version) + 1 };
      return ok(serverPolicy);
    }
  });
  await click('治理策略');
  await screen.findByLabelText('执行人用户 ID');
  change('执行人用户 ID', 'carol');
  serverPolicy = { ...serverPolicy, auto_alignment_enabled: false, auto_alignment_actor_user_id: null, policy_version: 2 };
  await click('刷新策略');
  await screen.findByText(/存在冲突.*启用自动对齐（服务端最新：关）/);
  expect(screen.getByRole('button', { name: '保存治理策略' })).toBeDisabled();
  await click('确认按草稿覆盖冲突字段');
  expect(screen.getByLabelText('启用自动对齐')).toBeChecked();
  expect(screen.getByLabelText('执行人用户 ID')).toHaveValue('carol');
  await click('保存治理策略');
  await screen.findByText('治理策略已保存');
  expect(writes).toEqual([{ auto_alignment_enabled: true, auto_alignment_actor_user_id: 'carol' }]);
});

it('停用基线下临时勾选启用并填写执行人后再取消勾选，仍可正常保存预算修改且清空无效执行人草稿', async () => {
  const writes: unknown[] = [];
  let serverPolicy: Record<string, unknown> = {
    ...policy, daily_llm_call_budget: 80, auto_alignment_enabled: false, auto_alignment_actor_user_id: null, policy_version: 1,
  };
  start((path, method, body) => {
    if (path !== 'governance/policy') return;
    if (method === 'GET') return ok(serverPolicy);
    if (method === 'PUT') {
      writes.push(body);
      serverPolicy = { ...serverPolicy, ...Object(body), policy_version: Number(serverPolicy.policy_version) + 1 };
      return ok(serverPolicy);
    }
  });
  await click('治理策略');
  expect(await screen.findByLabelText('每日 LLM 调用预算')).toHaveValue(80);
  change('每日 LLM 调用预算', '52');
  fireEvent.click(screen.getByLabelText('启用自动对齐'));
  change('执行人用户 ID', 'carol');
  fireEvent.click(screen.getByLabelText('启用自动对齐'));
  expect(screen.getByLabelText('执行人用户 ID')).toHaveValue('');
  await click('保存治理策略');
  await screen.findByText('治理策略已保存');
  expect(writes).toEqual([{ daily_llm_call_budget: 52 }]);
});

it('深链直达时普通刷新回读事项返回 503，在主区域也输出可读错误与 request_id', async () => {
  window.history.pushState({}, '', '/p/dw/distillation/all?proposal=p');
  try {
    let leftFilter = false;
    start(path => {
      if (path.startsWith('inbox')) return ok(leftFilter ? inbox : { ...inbox, items: [row], total: 1 });
      if (path === 'items/p') return ok(proposal('p'));
      if (path === 'cases/c/verifications') return ok({ items: [record] });
      if (path === 'cases/c') return leftFilter ? problem('CASE_READ_FAILED', '服务暂不可用', 503) : ok({ ...row, claim_groups: [], signals: [], actions: [] });
    });
    await screen.findByText('首版交付');
    leftFilter = true;
    await click('刷新');
    await screen.findByText(/当前打开事项的最新状态尚未确认.*request_id err/);
  } finally {
    window.history.pushState({}, '', '/');
  }
});

it('同项目切换 currentUserId 时隔离并清空治理与复验草稿', async () => {
  const app = start(path => {
    if (path.startsWith('inbox')) return ok({ ...inbox, items: [row], total: 1 });
    if (path === 'items/p') return ok(proposal('p'));
    if (path === 'cases/c/verifications') return ok({ items: [record] });
    if (path === 'cases/c') return ok({ ...row, claim_groups: [], signals: [], actions: [] });
  });
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  change('复验依据', 'alice 的未保存依据');
  await click('治理策略');
  await screen.findByLabelText('每日 LLM 调用预算');
  change('每日 LLM 调用预算', '42');
  app.rerender(<DistillationReviewPanel project={project} subView="all" currentUserId="bob" canAlign />); openClues();
  fireEvent.click(await screen.findByTestId('distill-item-p'));
  await screen.findByText('首版交付');
  expect(screen.getByLabelText('复验依据')).toHaveValue('');
  await click('治理策略');
  expect(await screen.findByLabelText('每日 LLM 调用预算')).toHaveValue(80);
});
