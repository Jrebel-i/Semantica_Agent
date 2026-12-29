import { catalogWarehouse } from '../test/projectFixtures';
import previews from '../test/mapping-previews.json';
import { act, cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ledger from '../test/mapping-ledger';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project = catalogWarehouse(ledger.project_id);
const android = 'concept:channel__android_native_client';
const table = 'hive.air_dw.dws_air_ticket_sales_1d';
const binding = 'binding:air__sales_android';
const refunded = 'field:air.sales.refunded';
const metric = 'metric:air__refund_ticket_cnt';
const file = 'semantic_models/air.semantic_model.yaml';
// Captured from the S06 Git/B1 test using the air YAML fixtures and simulated column rename.
const version = { batch_id: ledger.batch_id, commit_sha: ledger.commit_sha };
const impacts = ledger.items.find(i => i.ref === refunded)!.affected_metrics;
const preview = previews.remap;

function openLedger(data = ledger, path = '/mapping?tab=mapping', status = 200, conflictAt?:string) {
  let advanced=false;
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
      if (!advanced && conflictAt && url.endsWith(conflictAt)) {
        advanced=true;
        return Response.json({code:'CONFLICT',message:'基准变化'},{status:409});
      }
      if (advanced && url.endsWith('/preview')) return reply({...preview,base_commit:'file-v2',yaml_content:'updated preview'});
      return reply(url.endsWith('/preview') ? (writes.at(-1)?.action === 'bind' ? previews.bind : preview) : { status: 'pending_review', proposal_id: 'proposal' });
    }
    if (url.includes('/mapping-ledger')) {
      reads.push(query);
      if (advanced) return reply({...data,batch_id:'b2',commit_sha:'c2',items:data.items.map(i=>i.ref===refunded?{...i,column:'changed_column'}:i)});
      return reply(query.has('entity_ref') ? { ...data, impact_refs: impacts } : data, status);
    }
    return reply({ items: { items: [] }, folders: [], current_head:path.includes('batch_id')?'unrelated-head':undefined });
  }));
  render(<MemoryRouter initialEntries={[path]}><ZoneCSemanticsPanel project={project} initialSubView="mapping" /></MemoryRouter>);
  return { user: userEvent.setup(), reads, writes };
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each<Record<string,string>>([{commit_sha:version.commit_sha},{batch_id:version.batch_id},version])('retains explicit ledger pins %j without entity_ref',async pins=>{
  const {user,reads}=openLedger(ledger,'/p/proj_dw/knowledge/mapping?'+new URLSearchParams(pins));
  await user.click(screen.getByRole('button',{name:/映射台账/}));
  await screen.findByRole('searchbox',{name:'搜索映射'});
  expect(Object.fromEntries(reads[0])).toEqual(pins);
});

it('keeps the filtered mapping list beside details and shows unverified join conditions', async () => {
  const { user } = openLedger(ledger, '/p/proj_dw/knowledge/mapping');
  expect(screen.getByRole('tab',{name:'映射模型'})).toHaveAttribute('aria-selected','true');
  await user.click(screen.getByRole('button',{name:/映射台账/}));
  const search = await screen.findByRole('searchbox', { name: '搜索映射' });
  await user.type(search, 'os_type');
  await user.click(screen.getByTestId('mapping-binding-' + binding));
  const detail = screen.getByTestId('mapping-detail');
  expect(detail).toHaveTextContent(table);
  expect(detail).toHaveTextContent("os_type = 'android'");
  await user.click(screen.getByTestId('mapping-yaml'));
  expect(detail).toHaveTextContent('field: os_type');
  expect(screen.getByTestId('mapping-binding-' + binding)).toHaveAttribute('aria-current', 'true');
  expect(search).toBeVisible();
  expect(search).toHaveValue('os_type');
  await user.clear(search);
  await user.click(screen.getByTestId('tab-mapping-joins'));
  expect(screen.getByTestId('mapping-detail')).toHaveTextContent('air.tickets.day_num = air.terminals.day_num');
  expect(screen.getByTestId('mapping-detail')).toHaveTextContent('待核验');
  expect(screen.getByTestId('mapping-detail')).toHaveTextContent('请核对下方问题。问数时将校验关联路径和最新表结构，缺少证明本身不会阻断取数。');
});

it('prevents duplicate bindings and invalidates the preview when the predicate changes', async () => {
  const { user, writes } = openLedger();
  await user.click(await screen.findByTestId('mapping-new'));
  await user.selectOptions(screen.getByTestId('mapping-concept'), android);
  await user.selectOptions(screen.getByTestId('mapping-dataset'), 'air.sales');
  await user.selectOptions(screen.getByTestId('mapping-field'), 'os_type');
  expect(screen.getByTestId('mapping-preview')).toBeDisabled();
  await user.selectOptions(screen.getByTestId('mapping-concept'), 'concept:air__carrier_code');
  await user.selectOptions(screen.getByTestId('mapping-dataset'), 'air.tickets');
  await user.selectOptions(screen.getByTestId('mapping-field'), 'terminal_id');
  await user.click(screen.getByTestId('mapping-preview'));
  expect(await screen.findByTestId('mapping-save')).toBeEnabled();
  expect(writes).toEqual([{ ...version, action: 'bind', dataset: 'air.tickets', field: 'terminal_id', concept_ref: 'concept:air__carrier_code' }]);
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
  expect(await dialog.findByText(/sql: refund_ticket_num/)).toBeVisible();
  expect(dialog.getByText(/当期退票张数率/, {selector: 'p'})).toHaveTextContent('净出票量');
  expect(preview.impact_refs).not.toContain('metric:air__net_sales_amt');
  expect(writes).toEqual([{ ...version, action: 'remap', dataset: 'air.sales', field: 'refunded', column: 'refund_ticket_num' }]);
  await user.click(dialog.getByTestId('mapping-save'));
  expect(await dialog.findByTestId('mapping-saved')).toHaveTextContent('proposal');
  expect(dialog.queryByTestId('mapping-save')).toBeNull();
  expect(writes[1]).toMatchObject({ operation: 'update', base_commit: preview.base_commit, file_path: file,
    mapping_batch_id: version.batch_id, mapping_commit_sha: version.commit_sha, yaml_content: preview.yaml_content });
  expect(detail).toHaveTextContent('悬空');
});

it.each(['/preview','/drafts'])('adopts latest ledger after %s conflict and saves only a fresh preview', async conflictAt=>{
  const {user,reads,writes}=openLedger(ledger,'/mapping?'+new URLSearchParams({...version,entity_ref:refunded}),200,conflictAt);
  await user.click(await screen.findByTestId('mapping-remap-'+refunded));
  await user.selectOptions(screen.getByTestId('mapping-column'),'refund_ticket_num');
  await user.click(screen.getByTestId('mapping-preview'));
  if (conflictAt==='/drafts') await user.click(await screen.findByTestId('mapping-save'));
  expect(await screen.findByRole('alert')).toHaveTextContent('基准冲突');
  expect(screen.getByText(/最新基准 · b2/)).toHaveTextContent('changed_column');
  expect(Object.fromEntries(reads.at(-1)!)).toEqual({});
  expect(screen.getByTestId('mapping-column')).toHaveValue('refund_ticket_num');
  expect(screen.getByTestId('mapping-preview')).toBeDisabled();
  await user.click(screen.getByText('确认采用最新基准'));
  await user.click(screen.getByTestId('mapping-preview'));
  expect(writes.at(-1)).toMatchObject({batch_id:'b2',commit_sha:'c2',column:'refund_ticket_num'});
  await user.click(await screen.findByTestId('mapping-save'));
  expect(await screen.findByTestId('mapping-saved')).toBeVisible();
  expect(writes.at(-1)).toMatchObject({mapping_batch_id:'b2',mapping_commit_sha:'c2',base_commit:'file-v2',yaml_content:'updated preview'});
});

it.each([401, 403])('hides names, paths and edits on %i', async status => {
  const { writes } = openLedger(ledger, '/mapping?tab=mapping', status);
  expect(await screen.findByRole('alert')).toHaveTextContent('无权');
  expect(document.body).not.toHaveTextContent('secret.yaml');
  expect(document.body).not.toHaveTextContent(table);
  expect(screen.queryByTestId('mapping-new')).toBeNull();
  expect(writes).toHaveLength(0);
});

it.each(['preview', 'save'].flatMap(action => [401, 403].map(status => ({ action, status }))))(
  'clears the open mapping and editor after $action returns $status', async ({ action, status }) => {
    const { user } = openLedger(ledger, '/mapping?' + new URLSearchParams({ ...version, entity_ref: refunded }));
    await user.click(await screen.findByTestId('mapping-remap-' + refunded));
    await user.selectOptions(screen.getByTestId('mapping-column'), 'refund_ticket_num');
    if (action === 'save') await user.click(screen.getByTestId('mapping-preview'));
    const submit = await screen.findByTestId('mapping-' + action);
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ code: 'DENIED', message: 'denied' }, { status }));
    await user.click(submit);
    expect(await screen.findByRole('alert')).toHaveTextContent('无权');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByTestId('mapping-new')).toBeNull();
    expect(screen.queryByTestId('mapping-detail')).toBeNull();
    expect(document.body).not.toHaveTextContent(table);
  },
);


it('keeps historical dependency navigation on one snapshot and disables all physical edits', async () => {
  const { user, reads, writes } = openLedger({ ...ledger, read_only: true },
    '/mapping?' + new URLSearchParams({ ...version, entity_ref: metric }));
  const detail = await screen.findByTestId('mapping-detail');
  await user.click(within(detail).getByRole('button', { name: /sales.refunded/ }));
  expect(screen.getByTestId('mapping-detail')).toHaveTextContent('refund_ticket_cnt');
  expect(screen.queryByTestId('mapping-remap-' + refunded)).toBeNull();
  expect(screen.queryByTestId('mapping-new')).toBeNull();
  await user.click(screen.getByTestId('mapping-template-impact'));
  expect(await screen.findByTestId('mapping-impact')).toHaveTextContent('模型升级影响');
  expect(reads.map(q => Object.fromEntries(q))).toEqual([version, { ...version, entity_ref: 'template:semantic' }]);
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
    <MemoryRouter initialEntries={['/mapping?tab=mapping']}>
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
    if (url.includes('/files?')) return reply({project_id:ledger.project_id,items:{items:[]},selected_file:{
      file_path:source.file_path,commit_sha:'older-file-version',yaml_content:source.yaml_content,
      structured_doc:{},validation:{valid:true},
    }});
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
  await user.click(within(deps).getByRole('button', { name: /field:air.sales.refunded/ }));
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
