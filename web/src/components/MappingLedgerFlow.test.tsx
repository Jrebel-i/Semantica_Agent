import previews from '../test/mapping-previews.json';
import { act, cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ledger from '../test/mapping-ledger.json';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project: ProjectItem = {
  storage_backend: 'legacy',
  project_id: ledger.project_id, name: '航线数仓', type: 'warehouse', status: 'active',
  description: '', dtb_pull_configured: true, b_table_count: 3, members_version: 1,
  git_repo_url: '', neo4j_db: 'sda_proj_air', milvus_collection: 'sda_proj_air_chunks',
  created_at_utc: '', updated_at_utc: '', provision_state: { graph_db: 'done', vector_collection: 'done' },
};
const android = 'concept:channel__android_native_client';
const table = 'hive.air_dw.dws_air_ticket_sales_1d';
const binding = 'binding:air__sales_android';
const refunded = 'field:sales.refunded';
const metric = 'metric:air__refund_ticket_cnt';
const file = 'mappings/air.mapping.yaml';
// Captured from the S06 Git/B1 test using the air YAML fixtures and simulated column rename.
const version = { batch_id: ledger.batch_id, commit_sha: ledger.commit_sha };
const impacts = ledger.items.find(i => i.ref === refunded)!.affected_metrics;
const preview = previews.remap;

function openLedger(data = ledger, path = '/mapping', status = 200) {
  const writes: Record<string, unknown>[] = [];
  const reads: URLSearchParams[] = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    const query = new URL(url, location.origin).searchParams;
    const reply = (body: unknown, http = 200) => Response.json({
      code: http === 200 ? 'OK' : 'IAM_PERMISSION_DENIED', request_id: 'test',
      message: http === 200 ? 'success' : '禁止查看 secret.yaml', data: body,
    }, { status: http });
    if (init.method === 'POST') {
      writes.push(JSON.parse(String(init.body)));
      return reply(url.endsWith('/preview') ? (writes.at(-1)?.action === 'bind' ? previews.bind : preview) : { status: 'pending_review', proposal_id: 'proposal' });
    }
    if (url.includes('/mapping-ledger')) {
      reads.push(query);
      return reply(query.has('entity_ref') ? { ...data, impact_refs: impacts } : data, status);
    }
    return reply({ items: { items: [] }, folders: [] });
  }));
  render(<MemoryRouter initialEntries={[path]}><ZoneCSemanticsPanel project={project} initialSubView="mapping" /></MemoryRouter>);
  return { user: userEvent.setup(), reads, writes };
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('filters mappings, keeps the search on return, and shows unverified join conditions', async () => {
  const { user } = openLedger();
  const search = await screen.findByRole('searchbox', { name: '搜索映射' });
  await user.type(search, 'os_type');
  await user.click(screen.getByTestId('mapping-binding-' + binding));
  const detail = screen.getByTestId('mapping-detail');
  expect(detail).toHaveTextContent(table);
  expect(detail).toHaveTextContent("os_type = 'android'");
  await user.click(screen.getByTestId('mapping-yaml'));
  expect(detail).toHaveTextContent('field: os_type');
  await user.click(screen.getByTestId('mapping-back'));
  expect(search).toHaveValue('os_type');
  await user.clear(search);
  await user.click(screen.getByTestId('tab-mapping-joins'));
  expect(screen.getByTestId('mapping-detail')).toHaveTextContent('tickets.day_num = terminals.day_num');
  expect(screen.getByTestId('mapping-detail')).toHaveTextContent('待核验');
  expect(screen.getByTestId('mapping-detail')).toHaveTextContent('不可用于自动生成 SQL');
});

it('prevents duplicate bindings and invalidates the preview when the predicate changes', async () => {
  const { user, writes } = openLedger();
  await user.click(await screen.findByTestId('mapping-new'));
  await user.selectOptions(screen.getByTestId('mapping-concept'), android);
  await user.selectOptions(screen.getByTestId('mapping-dataset'), 'sales');
  await user.selectOptions(screen.getByTestId('mapping-field'), 'os_type');
  expect(screen.getByTestId('mapping-preview')).toBeDisabled();
  await user.selectOptions(screen.getByTestId('mapping-concept'), 'concept:air__carrier_code');
  await user.selectOptions(screen.getByTestId('mapping-dataset'), 'tickets');
  await user.selectOptions(screen.getByTestId('mapping-field'), 'terminal_id');
  await user.click(screen.getByTestId('mapping-preview'));
  expect(await screen.findByTestId('mapping-save')).toBeEnabled();
  expect(writes).toEqual([{ ...version, action: 'bind', dataset: 'tickets', field: 'terminal_id', concept_ref: 'concept:air__carrier_code' }]);
  expect(screen.getByRole('dialog')).toHaveTextContent('binding:manual__');
  await user.type(screen.getByTestId('mapping-predicate'), 'x');
  expect(screen.queryByTestId('mapping-save')).toBeNull();
});

it('pins impact and remap to the selected versions, saves the preview once and leaves the old column dangling', async () => {
  const { user, reads, writes } = openLedger(ledger, '/mapping?' + new URLSearchParams({ ...version, entity_ref: refunded }));
  const detail = await screen.findByTestId('mapping-detail');
  expect(detail).toHaveTextContent('悬空');
  expect(Object.fromEntries(reads[0])).toMatchObject(version);
  await user.click(screen.getByTestId('mapping-delete-impact'));
  expect(await screen.findByTestId('mapping-impact')).toHaveTextContent('当期退票张数');
  expect(screen.getByTestId('mapping-impact')).not.toHaveTextContent('净销售额');
  expect(Object.fromEntries(reads.at(-1)!)).toEqual({ ...version, entity_ref: refunded });
  await user.click(screen.getByTestId('mapping-remap-' + refunded));
  await user.selectOptions(screen.getByTestId('mapping-column'), 'refund_ticket_num');
  await user.click(screen.getByTestId('mapping-preview'));
  const dialog = within(screen.getByRole('dialog'));
  expect(await dialog.findByText(/column: refund_ticket_num/)).toBeVisible();
  expect(dialog.getByText(/当期退票张数率/)).toHaveTextContent('净出票量');
  expect(dialog.queryByText(/净销售额/)).toBeNull();
  expect(writes).toEqual([{ ...version, action: 'remap', dataset: 'sales', field: 'refunded', column: 'refund_ticket_num' }]);
  await user.click(dialog.getByTestId('mapping-save'));
  expect(await dialog.findByTestId('mapping-saved')).toHaveTextContent('proposal');
  expect(dialog.queryByTestId('mapping-save')).toBeNull();
  expect(writes[1]).toMatchObject({ operation: 'update', base_commit: preview.base_commit, file_path: file,
    mapping_batch_id: version.batch_id, mapping_commit_sha: version.commit_sha, yaml_content: preview.yaml_content });
  expect(detail).toHaveTextContent('悬空');
});

it('hides names and paths on denial', async () => {
  openLedger(ledger, '/mapping', 403);
  expect(await screen.findByRole('alert')).toHaveTextContent('无权');
  expect(document.body).not.toHaveTextContent('secret.yaml');
  expect(document.body).not.toHaveTextContent(table);
});


it('keeps historical dependency navigation on one snapshot and disables all physical edits', async () => {
  const { user, reads, writes } = openLedger({ ...ledger, read_only: true },
    '/mapping?' + new URLSearchParams({ ...version, entity_ref: metric }));
  const detail = await screen.findByTestId('mapping-detail');
  await user.click(within(detail).getByRole('button', { name: /sales.refunded/ }));
  expect(screen.getByTestId('mapping-detail')).toHaveTextContent('refund_ticket_cnt');
  expect(screen.queryByTestId('mapping-remap-' + refunded)).toBeNull();
  expect(screen.queryByTestId('mapping-new')).toBeNull();
  await user.click(screen.getByTestId('mapping-template-impact'));
  expect(await screen.findByTestId('mapping-impact')).toHaveTextContent('模板升级影响');
  expect(reads.map(q => Object.fromEntries(q))).toEqual([version, { ...version, entity_ref: 'template:mapping' }]);
  expect(writes).toHaveLength(0);
});

it('drops a late response after switching to a project without access', async () => {
  let release!: (response: Response) => void;
  const pending = new Promise<Response>(resolve => { release = resolve; });
  const fetch = vi.fn(async (url: string) => {
    if (url.includes('/proj_air/')) return pending;
    return Response.json({ code: 'IAM_PERMISSION_DENIED', message: 'denied', data: null }, { status: 403 });
  });
  vi.stubGlobal('fetch', fetch);
  const view = (id: string) => (
    <MemoryRouter>
      <ZoneCSemanticsPanel project={{ ...project, project_id: id }} initialSubView="mapping" />
    </MemoryRouter>
  );
  const mounted = render(view('proj_air'));
  expect(fetch).toHaveBeenCalledTimes(1);
  mounted.rerender(view('proj_other'));
  expect(await screen.findByRole('alert')).toHaveTextContent('无权');
  await act(async () => {
    release(Response.json({ code: 'OK', data: ledger }));
    await pending;
  });
  expect(screen.getByRole('alert')).toHaveTextContent('无权');
  expect(document.body).not.toHaveTextContent(table);
  expect(screen.queryByTestId('mapping-new')).toBeNull();
});

it('follows an asset source using the tree commit instead of the individual file commit', async () => {
  const user = userEvent.setup();
  const source = ledger.items.find(i => i.ref === metric)!;
  const requests: URLSearchParams[] = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const reply = (data: unknown) => Response.json({ code: 'OK', data });
    if (url.includes('/mapping-ledger')) {
      requests.push(new URL(url, location.origin).searchParams);
      return reply(ledger);
    }
    return reply({ project_id: ledger.project_id, items: { items: [], total_pages: 1 }, selected_entity: {
      entity_ref: metric, entity_kind: source.kind, display_name: source.name, file_path: source.file_path,
      tree_commit_sha: version.commit_sha, batch_id: version.batch_id, commit_sha: 'older-file-version',
      binding_status: source.status, sources: source.sources, structured_payload: source.payload,
      reverse_references: [{ entity_ref: 'metric:air__refund_ticket_ratio', display_name: '当期退票张数率' }],
    } });
  }));
  render(<MemoryRouter initialEntries={['/semantics?tab=metrics&entity_ref=' + metric]}>
    <ZoneCSemanticsPanel project={project} initialSubView="semantics" />
  </MemoryRouter>);
  const deps = await screen.findByTestId('asset-dependencies');
  expect(deps).toHaveTextContent('当期退票张数率');
  await user.click(within(deps).getByRole('button', { name: /field:sales.refunded/ }));
  expect(await screen.findByTestId('mapping-detail')).toHaveTextContent('refund_ticket_cnt');
  expect(requests.map(q => Object.fromEntries(q))).toEqual([version]);
});

it('binds a quality report to the directed JOIN, reviewer and expiry', async () => {
  const copy = structuredClone(ledger);
  const join = copy.items.find(item => item.kind === 'join')!;
  const scope = { tables: ['hive.air_dw.dwd_air_order_issue_di','hive.air_dw.dim_client_terminal'],
    batch_id: copy.batch_id, mapping_sha256: 'f'.repeat(64), source_sha256: 'd'.repeat(64) };
  Object.assign(join, {
    status: 'valid', issues: [], sql_eligible: true, join_scope: scope,
    join_proof: {scope,verified_by:'quality-team', expires_at:'2030-01-10T00:00:00+00:00',
      reviewer_user_id:'user_approved', revision:2, proposal_id:'proposal_1',
      report_sha256:'c'.repeat(64),right:{rows:120,distinct_keys:120,null_keys:0,overlapping_intervals:0}},
  });
  const {user}=openLedger(copy);
  await user.click(await screen.findByTestId('tab-mapping-joins'));
  const detail=screen.getByTestId('mapping-detail');
  for (const label of ['quality-team','user_approved','2030-01-10','右侧','120','c'.repeat(64)]) {
    expect(detail).toHaveTextContent(label);
  }
});
