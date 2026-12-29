import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { components } from '../api/schema.generated';
import type { BuildPage } from '../lib/buildsApi';
import { ColdstartWizard } from './ColdstartWizard';
import { DistillationReviewPanel } from './DistillationReviewPanel';
import { FeedbackPanel } from './FeedbackPanel';
import { ReviewWorkspace } from './ReviewBatch';
const created = '2026-12-15T05:00:00Z';
const project: components['schemas']['ProjectItem'] = { project_id: 'proj_dw', name: '订单', type: 'warehouse', status: 'active',
  description: '', git_repo_url: '', dtb_pull_configured: true, storage_backend: 'postgresql', provision_state: { postgresql: 'done' }, b_table_count: 0, members_version: 1, created_at_utc: created, updated_at_utc: created };
const report = { channel: 'coldstart', mode: 'discovery', scan_id: 'scan', created_at: created, release_id: 'r1',
  scanned: 2, registered: 0, budget_blocked: 0, deduplicated: 0, queued: 0, drafted: 0, failed: 1, skipped: 0, discovered: 0, qualified: 0,
  start: '2026-12-01T00:00:00Z', end: '2026-12-14T00:00:00Z' } satisfies components['schemas']['ScanReport'];
const job = { retry_pending: false, job_id: 'job', status: 'queued', storage_backend: 'postgresql', mode: 'full', trigger_reason: 'coldstart', stage: 'queued',
  created_at: created, graph_count: 0, graph_total: 0, chunk_count: 0, chunk_total: 0, reused_chunks: 0,
  a_version: null, b_version: 'batch', c_commit: null, release_id: null, failure: null } satisfies components['schemas']['BuildItem'];
const props = { project, canScan: true, onDenied: vi.fn(), onScanned: vi.fn() };
const empty = { items: [], page: 1, page_size: 10, total: 0, total_pages: 0 };
const table = 'hive.air_dw.dwd_orders';
const builds = { ...empty, page_size: 20, current: null, active_job_id: null, b_index_equivalent: false, latest_c_evidence_pending: false } satisfies BuildPage;
function entry(table_name: string, table_layer = ''): components['schemas']['ZoneBCatalogTableEntry'] {
  return { table_name, table_layer, table_fqn: 'hive.air_dw.' + table_name, catalog_name: 'hive', database_name: 'air_dw',
    table_comment: '', query_policy: 'queryable', column_count: 2, partition_count: 0, unknown_seq_count: 0, diagnostic_count: 0, b1_sha256: 'a'.repeat(64) };
}
function tree(tables: ReturnType<typeof entry>[] = [], project_id = 'proj_dw') {
  const table_count = tables.length;
  return { project_id, personal_key_required: false, batch_id: 'batch', total_tables: table_count, queryable_count: table_count, lineage_only_count: 0,
    catalogs: [{ catalog_name: 'hive', table_count, database_count: 1, databases: [{ database_name: 'air_dw', table_count, tables }] }] };
}
const template = {
  b_batch_id: 'batch', template_hash: 'hash', joins: [], filters: [], distinct_source_count: 4, status: 'discovered',
  template_id: 'tpl', tables: [table], columns: ['paid_cny'], aggregations: [['SUM', 'paid_cny']],
  normalized_template: 'canary', frequency: 4, pre_aggregated_metrics: { [table]: ['paid_cny'] },
  anti_double_agg_warnings: ['上游已汇总，请核对粒度'], b3_evidence_unavailable: true,
} satisfies components['schemas']['TemplateItem'];
function reply(data: unknown, status = 200) {
  return new Response(JSON.stringify({ code: status === 200 ? 'OK' : 'ERROR', message: 'canary', request_id: 'req', data }), { status });
}
function stub(handler: (url: URL, init: RequestInit) => Response | Promise<Response> | undefined) {
  const fetch = vi.fn(async (path: string, init: RequestInit) => {
    const url = new URL(path, location.origin);
    const result = handler(url, init);
    if (result) return result;
    if (url.pathname.endsWith('/scans')) return reply([]);
    if (url.pathname.endsWith('/catalog-tree')) return reply(tree());
    if (url.pathname.endsWith('/jobs')) return reply(builds);
    return reply(empty);
  });
  vi.stubGlobal('fetch', fetch);
  return fetch;
}
function click(label: string | RegExp) {
  fireEvent.click(screen.getByRole('button', { name: label }));
}
function change(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

function declarations(tables: ReturnType<typeof entry>[]) {
  return tables.map(t => ({ ...t, state: 'UNCONFIRMED', scope_hash: 'scope', schema_core_hash: 'schema', batch_id: 'batch',
    raw_grain_candidates: [] as string[], columns: [] as string[], inferred_grain_candidates: [['ID']] }));
}
function grainPage(rows: ReturnType<typeof declarations>, page = 1) {
  return { items: rows.slice((page - 1) * 200, page * 200), page, page_size: 200, total: rows.length, total_pages: Math.ceil(rows.length / 200) };
}

it.each([[1, 0], [0, 1], [1, 1]])('guides modeling with %i B1 and %i D2 proofs', async (raw, confirmed) => {
  const tables = [entry('dwd_a&b'), entry('other'), entry('ignored')];
  const rows = declarations(tables);
  if (raw) rows[0].raw_grain_candidates = ['raw_id'];
  if (confirmed) Object.assign(rows[1], { state: 'CONFIRMED', columns: ['manual_id'], raw_grain_candidates: ['ignored_id'] });
  stub(({ pathname }) => {
    if (pathname.endsWith('/catalog-tree')) return reply(tree(tables));
    if (pathname.endsWith('/grain-declarations')) return reply(grainPage(rows));
  });
  render(<ColdstartWizard {...props}/>);
  const summary = await screen.findByText(/3 \/ 3 张表/);
  expect(summary).toHaveTextContent(`B1 原始粒度 ${raw} 张`);
  expect(summary).toHaveTextContent(`D2 已确认 ${confirmed} 张`);
  expect(screen.getByText(/1 · 确定主题/)).toHaveClass('bg-[var(--tint)]');
  const progress = screen.getByRole('progressbar', { name: '冷启动步骤' });
  expect(progress).toHaveAttribute('value', '1');
  click('下一步');
  expect(progress).toHaveAttribute('value', '2');
  expect(screen.getByRole('button', { current: 'step' })).toHaveTextContent('采集 SQL 线索');
  click(/暂无历史 SQL/);
  expect(screen.getByText(/暂无历史 SQL/)).toHaveClass('bg-[var(--tint)]');
  expect(screen.getByText('新建/查看首个业务本体')).toHaveAttribute('href', '/p/proj_dw/knowledge/semantics?tab=ontology');
  const links = screen.getAllByRole('link', { name: '进入语义模型新建草稿' });
  expect(links).toHaveLength(raw + confirmed);
  if (raw) {
    expect(links[0].parentElement).toHaveTextContent('B1 原始粒度 raw_id');
    expect(links[0]).toHaveAttribute('href', '/p/proj_dw/knowledge/semantics?tab=semantic_models&table=hive.air_dw.dwd_a%26b');
  }
  if (confirmed) {
    expect(links[raw].parentElement).toHaveTextContent('D2 已确认 manual_id');
    expect(links[raw]).toHaveAttribute('href', '/p/proj_dw/knowledge/semantics?tab=semantic_models&table=hive.air_dw.other');
  }
});

it.each([[true, false], [false, true], [false, false]])('gates knowledge %s and builds %s independently through FeedbackPanel', async (knowledge, buildsAllowed) => {
  const fetch = stub(({ pathname }) => pathname.endsWith('/catalog-tree') ? reply(tree([entry('orders')])) : undefined);
  render(<ReviewWorkspace projectId={project.project_id} canAlign={knowledge} canReadBuilds={buildsAllowed} onUnauthorized={undefined}>
    <FeedbackPanel project={project} channel="coldstart" canRetry canReadKnowledge={knowledge} canReadBuilds={buildsAllowed} renderProposal={() => null}/>
  </ReviewWorkspace>);
  await screen.findByText(knowledge ? /1 \/ 1 张表/ : /无权查看 B 区/);
  expect(!!screen.queryByText(/触发 R0 纯 B/)).toBe(buildsAllowed);
  click('下一步');
  click(/暂无历史 SQL/);
  expect(!!screen.queryByText('新建/查看首个业务本体')).toBe(knowledge);
  click('下一步');
  await screen.findByText('已发现模板 0');
  expect(!!screen.queryByText('查看发布构建')).toBe(buildsAllowed);
  for (const endpoint of ['catalog-tree', 'grain-declarations', '/jobs']) {
    expect(fetch.mock.calls.some(([url]) => url.includes(endpoint))).toBe(endpoint === '/jobs' ? buildsAllowed : knowledge);
  }
});

it('previews 500 tables with one catalog, three grain pages and no detail requests', async () => {
  const tables = Array.from({ length: 500 }, (_, i) => entry('ods_' + i));
  const rows = declarations(tables);
  const fetch = stub(({ pathname, searchParams }) => {
    if (pathname.endsWith('/catalog-tree')) return reply(tree(tables));
    if (pathname.endsWith('/grain-declarations')) return reply(grainPage(rows, Number(searchParams.get('page'))));
  });
  render(<ColdstartWizard {...props}/>);
  await screen.findByText(/500 \/ 500/);
  fireEvent.click(screen.getByText('按相同候选粒度分组预览'));
  expect(screen.getByText(/泛化列名在不同表可能含义不同/)).toBeVisible();
  expect(screen.getByText(/第二步发现模板后按高频表筛选/)).toBeVisible();
  expect(screen.getByText('整组确认（500）')).toBeDisabled();
  const paths = fetch.mock.calls.map(([url]) => url);
  expect(paths.filter(p => p.includes('catalog-tree'))).toHaveLength(1);
  expect(paths.filter(p => p.includes('grain-declarations'))).toHaveLength(3);
  expect(paths.filter(p => p.includes('/tables/'))).toHaveLength(0);
});

it.each(['partial', '403', 'drift'])('handles declaration result %s safely', async outcome => {
  const tables = ['a', 'b', 'c'].map(name => entry(name));
  const rows = declarations(tables);
  if (outcome === 'drift') rows[1].batch_id = 'new';
  stub(({ pathname }, init) => {
    if (pathname.endsWith('/catalog-tree')) return reply(tree(tables));
    if (!pathname.endsWith('/grain-declarations')) return;
    if (init.method !== 'POST') return reply(grainPage(rows));
    if (outcome === '403') return reply(null, 403);
    return reply({ items: [{ table_fqn: rows[0].table_fqn, state: 'CONFIRMED' },
      { table_fqn: rows[1].table_fqn, error_code: 'GRAIN_COLUMNS_INVALID' }, { table_fqn: rows[2].table_fqn, error_code: 'canary' }] });
  });
  render(<ColdstartWizard {...props}/>);
  await screen.findByText(/3 \/ 3 张表/);
  if (outcome === 'drift') {
    expect(screen.getByText(/快照已变化/)).toBeVisible();
    expect(screen.queryByText('按相同候选粒度分组预览')).toBeNull();
    return;
  }
  click('按相同候选粒度分组预览');
  fireEvent.click(screen.getByLabelText(/已核对整组/));
  click('整组确认（3）');
  if (outcome === '403') expect(await screen.findByText(/无权确认粒度/)).toBeVisible();
  else {
    const notice = await screen.findByText(/已确认 1 张表/);
    expect(notice).toHaveTextContent('hive.air_dw.b（GRAIN_COLUMNS_INVALID）');
    expect(notice).toHaveTextContent('hive.air_dw.c（未知原因）');
    expect(document.body).not.toHaveTextContent('canary');
  }
});

it('does not infer modeling eligibility when grain reads return 403', async () => {
  stub(({ pathname }) => {
    if (pathname.endsWith('/catalog-tree')) return reply(tree([entry('orders')]));
    if (pathname.endsWith('/grain-declarations')) return reply(null, 403);
  });
  render(<ColdstartWizard {...props}/>);
  expect(await screen.findByText('无权读取粒度声明。')).toBeVisible();
  expect(screen.queryByText('按相同候选粒度分组预览')).toBeNull();
  click('下一步');
  click(/暂无历史 SQL/);
  expect(screen.queryByText('进入语义模型新建草稿')).toBeNull();
});

it('ignores legacy report and impact data when checking R0 availability', async () => {
  stub(({ pathname }) => pathname.endsWith('/jobs') ? reply({ ...builds, report: {}, impacts: [null] }) : undefined);
  render(<ColdstartWizard {...props}/>);
  await waitFor(() => expect(screen.getByText(/触发 R0 纯 B/)).toBeEnabled());
});

it.each([{ current: undefined }, { active_job_id: 42 }, { items: [null], total: 1, total_pages: 1 }, { page: 2 }, { total: -1 }, { active_job_id: '' }])('keeps R0 disabled for malformed builds %j', async patch => {
  stub(({ pathname }) => pathname.endsWith('/jobs') ? reply({ ...builds, ...patch }) : undefined);
  render(<ColdstartWizard {...props}/>);
  expect(await screen.findByText(/发布状态读取失败/)).toBeVisible();
  expect(screen.getByText(/触发 R0 纯 B/)).toBeDisabled();
});

it.each([{ aggregations: ['bad'] }, { pre_aggregated_metrics: { orders: 42 } }, { anti_double_agg_warnings: [{}] }, { b_batch_id: undefined }])('rejects malformed template %j', async patch => {
  stub(({ pathname }) => pathname.endsWith('/templates') ? reply({ ...empty, total: 1, total_pages: 1, items: [{ ...template, ...patch }] }) : undefined);
  render(<ColdstartWizard {...props}/>);
  click('下一步');
  expect(await screen.findByText(/模板读取失败/)).toBeVisible();
});

it.each([{ databases: {} }, { databases: [{ tables: [null] }] }])('rejects malformed catalog %j before reading grains', async bad => {
  const fetch = stub(({ pathname }) => pathname.endsWith('/catalog-tree') ? reply({ ...tree(), catalogs: [bad] }) : undefined);
  render(<ColdstartWizard {...props}/>);
  expect(await screen.findByText('B 区目录读取失败。')).toBeVisible();
  expect(fetch.mock.calls.some(([url]) => url.includes('grain-declarations'))).toBe(false);
});

it.each([{ mode: 'future' }, { scanned: -1 }, { created_at: undefined }, { structured_failures: [null] }, { error_buckets: { SQL_GRAIN_UNVERIFIED: '1' } }])('rejects malformed scan %j', async patch => {
  stub(({ pathname }) => pathname.endsWith('/scans') ? reply([{ ...report, ...patch }]) : undefined);
  render(<ColdstartWizard {...props}/>);
  click('下一步');
  expect(await screen.findByText(/扫描记录加载失败/)).toBeVisible();
  expect(screen.queryByText('已映射模式')).toBeNull();
});

it('filters 205 tables without detail fan-out, confirms only the previewed group and guides modeling without SQL', async () => {
  const tables = Array.from({ length: 205 }, (_, i) => {
    const table_name = i < 2 ? 'dwd_orders' + i : 'dim_users' + i;
    return entry(table_name, i < 2 ? '' : 'DIM');
  });
  const grains = declarations(tables).map(row => ({ ...row, inferred_grain_candidates: [['order_no']] }));
  const details: string[] = [];
  const writes: unknown[] = [];
  stub(({ pathname, searchParams }, init) => {
    if (pathname.endsWith('/catalog-tree')) return reply(tree(tables));
    if (pathname.endsWith('/grain-declarations')) {
      if (init.method === 'POST') {
        writes.push(JSON.parse(String(init.body)));
        const items = grains.slice(0, 2);
        for (const item of items) { item.state = 'CONFIRMED'; item.columns = ['order_no']; }
        return reply({ items });
      }
      const page = Number(searchParams.get('page'));
      return reply(grainPage(grains, page));
    }
    if (pathname.includes('/tables/')) {
      details.push(pathname);
      return reply({ ...tables[0], project_id: 'proj_dw', batch_id: searchParams.get('batch_id')!, query_policy: 'queryable',
        policy_reason: '', b1_file_path: 'orders.yaml', b1_ossie_yaml: '', schema_core_hash: 'schema', schema_meta_hash: 'meta',
        created_at_utc: created, b2_edge_count: 0, b2_file_path: '', b3_file_path: '', b3_statement_count: 0,
        lineage_collected: false, lineage_has_cycle: false, personal_key_required: false, sampling_requires_personal_key: true,
        columns: [{ column_name: 'order_no', data_type: 'STRING', column_comment: '订单编号', comment: '', comment_source: 'none',
          column_business_comment: '', is_nullable: false, is_partition: false, partition_status: 'non_partition' }] } satisfies components['schemas']['ZoneBTableDetailData']);
    }
  });
  render(<ColdstartWizard {...props} promotionSlot={<p>转正计划</p>}/>);
  expect(await screen.findByText(/205 \/ 205/)).toBeVisible();
  change('Catalog', 'hive');
  change('数据库', 'air_dw');
  change('表层', 'DWD（前缀推断）');
  change('表关键词', 'orders1');
  expect(screen.getByText(/1 \/ 205/)).toBeVisible();
  change('表关键词', 'orders');
  click('按相同候选粒度分组预览');
  expect(screen.getByText(/影响 2 张表/)).toBeVisible();
  expect(details).toHaveLength(0);
  fireEvent.click(screen.getAllByText('核对列')[0]);
  expect(await screen.findByText(/订单编号/)).toBeVisible();
  expect(details).toHaveLength(1);
  expect(screen.getByText('整组确认（2）')).toBeDisabled();
  fireEvent.click(screen.getByLabelText(/已核对整组/));
  click('整组确认（2）');
  expect(await screen.findByText(/D2 已确认 2 张/)).toBeVisible();
  expect(screen.getByText(/已确认 2 张表，需重新发布/)).toBeVisible();
  expect(writes).toEqual([{ action: 'confirm', expected_batch_id: 'batch', items: [0, 1].map(i => ({
    table_fqn: table + i, batch_id: 'batch', scope_hash: 'scope', schema_core_hash: 'schema', columns: ['order_no'],
  })) }]);
  click('下一步');
  click(/暂无历史 SQL/);
  expect(screen.queryByLabelText('脱敏 SQL 批次')).toBeNull();
  expect(screen.getByText(`${table}0 · D2 已确认 order_no`)).toBeVisible();
  expect(screen.getAllByText('进入语义模型新建草稿')[0]).toHaveAttribute('href', '/p/proj_dw/knowledge/semantics?tab=semantic_models&table=' + table + '0');
  click('下一步');
  expect(screen.getByText('转正计划')).toBeVisible();
  expect(screen.getByText('查看发布构建')).toHaveAttribute('href', '/p/proj_dw/builds/pipeline');
  expect(await screen.findByText('已发现模板 0')).toBeVisible();
});

it.each([[200, /R0 已提交 · job/], [409, /R0 发布冲突/], [503, /无法确认 R0/], [403, /无权触发 R0/]] as const)('submits R0 once and explains HTTP %i', async (status, text) => {
  const writes: string[] = [];
  let reads = 0;
  stub(({ pathname }, init) => {
    if (pathname.endsWith('/jobs')) return reply({ ...builds, active_job_id: ++reads > 1 ? 'job' : null });
    if (init.method === 'POST') {
      writes.push(pathname);
      return reply(status === 200 ? job : null, status);
    }
  });
  render(<ColdstartWizard {...props}/>);
  const button = screen.getByText(/触发 R0 纯 B/);
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  fireEvent.click(button);
  expect(await screen.findByText(text)).toBeVisible();
  if (status !== 403) {
    expect(await screen.findByText('构建中 · job')).toBeVisible();
    expect(screen.queryByText(/尚未发布/)).toBeNull();
  }
  expect(reads).toBe(status === 403 ? 1 : 2);
  expect(writes).toEqual(['/api/v1/builds/proj_dw/coldstart']);
  expect(button).toBeDisabled();
});

it('reports nine discovery buckets, refreshes safe template evidence and explicitly supports mapped scans', async () => {
  const errors = {
    SQL_OUT_OF_WINDOW_OR_DUPLICATE: '超出时间窗或重复', SQL_SENSITIVE_OR_REDACTED: '敏感或已脱敏内容',
    SQL_UNSAFE_OR_NON_READONLY: '不安全或非只读', SQL_DIALECT_OR_SYNTAX_INVALID: '方言或语法错误',
    SQL_TABLE_NOT_IN_B1: '表不在已发布 B1', SQL_TABLE_QUARANTINED_OR_UNQUERYABLE: '表已隔离或不可查询',
    SQL_COLUMN_NOT_FOUND: '字段不存在', SQL_GRAIN_UNVERIFIED: '粒度未验证', SQL_MAPPING_UNMAPPED_OR_AMBIGUOUS: '未映射或映射有歧义',
  };
  const modes: string[] = [];
  const dialects: string[][] = [];
  stub(({ pathname }, init) => {
    if (pathname.endsWith('/scan')) {
      const { mode, records } = JSON.parse(String(init.body));
      modes.push(mode);
      dialects.push(records.map((row: { dialect: string }) => row.dialect));
      return reply({ ...report, scan_id: 'scan' + modes.length, mode, discovered: 3, qualified: 1, failures: ['canary'],
        structured_failures: [{ index: 2, code: 'SQL_DIALECT_OR_SYNTAX_INVALID' }],
        error_buckets: Object.fromEntries(Object.keys(errors).map((code, i) => [code, i + 1])) });
    }
    if (pathname.endsWith('/templates') && modes.length) return reply({ ...empty, items: [template], total: 1, total_pages: 1 });
  });
  render(<ColdstartWizard {...props}/>);
  click('下一步');
  await screen.findByText('暂无扫描记录。');
  expect(screen.getByLabelText('扫描模式')).toHaveValue('discovery');
  function submit() {
    const row = { source_id: 'src', occurred_at: '2026-12-01T13:00:00Z', dialect: 'Doris', sql: "SELECT paid_cny FROM orders WHERE client_os='canary'" };
    change('脱敏 SQL 批次', JSON.stringify(modes.length ? [row] : [row, { ...row, source_id: 'src2', dialect: 'Spark' }]));
    fireEvent.click(screen.getByLabelText(/我已获授权/));
    click('扫描历史 SQL');
  }
  submit();
  expect(await screen.findByText('发现 3')).toBeVisible();
  expect(screen.getByText('达标 1')).toBeVisible();
  Object.values(errors).forEach((label, i) => expect(screen.getByText(label)).toHaveTextContent(`${label} ${i + 1}`));
  expect(screen.getByText('第 2 条 · 方言或语法错误')).toBeVisible();
  expect(await screen.findByText(/防二次聚合 · 上游已汇总/)).toBeVisible();
  expect(screen.getByText(/预聚合指标 .*paid_cny/)).toBeVisible();
  expect(screen.getByText(/B3 证据不可用/)).toBeVisible();
  expect(document.body).not.toHaveTextContent('canary');
  expect(screen.getByLabelText('脱敏 SQL 批次')).toHaveValue('');
  change('扫描模式', 'mapped');
  submit();
  await waitFor(() => expect(modes).toEqual(['discovery', 'mapped']));
  expect(dialects).toEqual([['Doris', 'Spark'], ['Doris']]);
  await waitFor(() => expect(props.onScanned).toHaveBeenCalledTimes(2));
});

it('cancels an in-flight scan, clears its batch and ignores the late receipt', async () => {
  let finish!: (response: Response) => void;
  const delayed = new Promise<Response>(resolve => { finish = resolve; });
  const fetch = stub(({ pathname }) => pathname.endsWith('/scan') ? delayed : undefined);
  render(<ColdstartWizard {...props}/>);
  click('下一步');
  await screen.findByText('暂无扫描记录。');
  change('脱敏 SQL 批次', JSON.stringify([{ source_id: 'src', occurred_at: '2026-12-01T13:00:00Z', dialect: 'Doris', sql: 'SELECT paid_cny FROM orders' }]));
  fireEvent.click(screen.getByLabelText(/我已获授权/));
  click('扫描历史 SQL');
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.endsWith('/scan'))).toBe(true));
  expect(screen.getByLabelText('脱敏 SQL 批次')).toHaveValue('');
  click('取消等待');
  await act(async () => finish(reply({ ...report, scan_id: 'late-scan' })));
  expect(screen.queryByText(/late-scan/)).toBeNull();
  expect(props.onScanned).not.toHaveBeenCalled();
  expect(screen.getByText('扫描历史 SQL')).toBeDisabled();
});

it('discards stale filter and project responses, pages templates and blocks writes in archived projects', async () => {
  let finish!: (response: Response) => void;
  const delayed = new Promise<Response>(resolve => { finish = resolve; });
  const fetch = stub(({ pathname, searchParams }) => {
    if (pathname.includes('/other/')) {
      if (pathname.endsWith('/catalog-tree')) return reply(tree([entry('orders')], 'other'));
      if (/\/(templates|grain-declarations)$/.test(pathname)) return reply(null, 409);
    }
    if (!pathname.endsWith('/templates')) return;
    if (searchParams.get('min_frequency') === '3') return delayed;
    const page = Number(searchParams.get('page'));
    return reply({ ...empty, page, items: [{ ...template, frequency: page + 10 }], total: 11, total_pages: 2 });
  });
  const view = render(<ColdstartWizard {...props}/>);
  click('下一步');
  await screen.findByText(/频次 11 ·/);
  click('模板下一页');
  await screen.findByText(/频次 12 ·/);
  change('模板频次下限', '3');
  click('筛选模板');
  change('模板频次下限', '4');
  click('筛选模板');
  await screen.findByText(/频次 11 ·/);
  await act(async () => finish(reply({ ...empty, total: 99 })));
  expect(screen.queryByText('已发现模板 99')).toBeNull();
  view.rerender(<ColdstartWizard {...props} project={{ ...project, project_id: 'other', status: 'archived' }}/>);
  expect(screen.queryByText(/频次 11 ·/)).toBeNull();
  await screen.findByText(/当前发布 · 尚未发布/);
  expect(screen.getByText(/触发 R0 纯 B/)).toBeDisabled();
  click('下一步');
  await screen.findByText('暂无扫描记录。');
  expect(screen.getByText(/归档.*只读/)).toBeVisible();
  expect(screen.queryByText('扫描历史 SQL')).toBeNull();
  click('下一步');
  expect(screen.queryByText('刷新模板')).toBeNull();
  expect(fetch.mock.calls.filter(([url]) => /\/other\/.*(grain-declarations|templates)/.test(url))).toHaveLength(0);
  expect(fetch.mock.calls.some(([, init]) => init.method === 'POST')).toBe(false);
});

it('DistillationReviewPanel 冷启动向导挂载真实转正规划器并严格透传知识与构建权限', async () => {
  const fetch = stub(({ pathname }) => {
    if (pathname.endsWith('/coldstart/items')) return reply(empty);
    if (pathname.endsWith('/templates')) return reply(empty);
    if (pathname.endsWith('/scans')) return reply({ items: [] });
    if (pathname.endsWith('/catalog-tree')) return reply(tree([entry('orders')]));
    if (pathname.endsWith('/grain-declarations')) return reply(empty);
    if (pathname.includes('/builds/')) return reply(builds);
  });
  const view = render(
    <DistillationReviewPanel
      project={project}
      subView="coldstart"
      canAlign={false}
      canReadBuilds={false}
      canRetryFeedback
    />,
  );
  await screen.findByText('无权查看 B 区目录和粒度，请检查知识资产权限。');
  expect(screen.getByText('无权查看构建状态或触发 R0。')).toBeVisible();
  click('下一步');
  click('下一步');
  expect(await screen.findByRole('button', { name: '生成转正规划' })).toBeVisible();
  expect(fetch.mock.calls.some(([url]) => /\/(catalog-tree|grain-declarations|builds\/)/.test(url))).toBe(false);

  // 仅开知识权限、关构建权限：允许读目录/粒度，禁止读构建
  fetch.mockClear();
  view.rerender(
    <DistillationReviewPanel
      project={project}
      subView="coldstart"
      canAlign
      canReadBuilds={false}
      canRetryFeedback
    />,
  );
  await screen.findByText('无权查看构建状态或触发 R0。');
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes('/catalog-tree'))).toBe(true));
  expect(fetch.mock.calls.some(([url]) => url.includes('/builds/'))).toBe(false);

  // 仅开构建权限、关知识权限：允许读构建，禁止读目录/粒度
  fetch.mockClear();
  view.rerender(
    <DistillationReviewPanel
      project={project}
      subView="coldstart"
      canAlign={false}
      canReadBuilds
      canRetryFeedback
    />,
  );
  await screen.findByText('无权查看 B 区目录和粒度，请检查知识资产权限。');
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes('/builds/'))).toBe(true));
  expect(fetch.mock.calls.some(([url]) => /\/(catalog-tree|grain-declarations)/.test(url))).toBe(false);
});
