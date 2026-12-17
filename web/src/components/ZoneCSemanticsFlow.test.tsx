import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import preview from '../test/adp-preview.json';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project: ProjectItem = {
  storage_backend: 'postgresql',
  project_id: 'proj_dw',
  name: '航线数仓',
  type: 'warehouse',
  status: 'active',
  description: '',
  dtb_pull_configured: true,
  b_table_count: 3,
  members_version: 1,
  git_repo_url: '',
  created_at_utc: '',
  updated_at_utc: '',
  provision_state: { postgresql: 'done' },
};

function panel(props: Partial<ProjectItem> = {}) {
  return (
    <MemoryRouter>
      <ZoneCSemanticsPanel project={{ ...project, ...props }} />
    </MemoryRouter>
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
function ok(data: unknown) {
  return Response.json({ code: 'OK', request_id: 'adp', message: 'success', data });
}
const empty = () => ok({ items: { items: [], total: 0 }, folders: [] });

it('previews a standalone topic without activating links or parsing YAML', async () => {
  const user = userEvent.setup();
  const path = 'knowledge/air/adp_flow.md';
  const text = '# 结算流程\n\n核对支付日期。';
  const posts: unknown[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') posts.push(JSON.parse(String(init.body)));
    if (url.endsWith('/validate-batch')) return ok({valid:true, manifest_sha256:'hash', files_summary:[{file_path:path,normalized_yaml:text,diff_text:'+核对支付日期。'}]});
    if (url.endsWith('/proposals')) return ok({proposal_id:'flow-proposal'});
    return empty();
  });
  const {container} = render(panel());
  await user.click(screen.getByTestId('tab-zone-c-knowledge'));
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  const input = screen.getByLabelText(path);
  fireEvent.change(input,{target:{value:'# 草稿\n<img src="//outside">\n<script>alert()</script>\n![x](//outside)'}});
  expect(container.querySelector('img,script,iframe')).toBeNull();
  expect(screen.getByText('<script>alert()</script>')).toBeVisible();
  fireEvent.change(input,{target:{value:text}});
  expect(screen.getByRole('heading',{name:'结算流程'})).toBeVisible();
  await user.click(screen.getByText('预览校验'));
  await user.click(await screen.findByText(/核对差异/));
  expect(screen.getByText('+核对支付日期。')).toBeVisible();
  await user.click(screen.getByText('保存草稿并送审'));
  expect(posts[1]).toMatchObject({files:[{file_path:path,operation:'create',yaml_content:text}]});
});

it('previews native YAML and form through the same batch API, then submits only the previewed revision', async () => {
  const user = userEvent.setup();
  const requests: { url: string; body: string }[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') requests.push({ url, body: String(init.body) });
    if (url.endsWith('/validate-batch')) {
      const body = JSON.parse(String(init.body));
      if (String(init.body).includes('SUM(missing)'))
        return ok({
          valid: false,
          issues: [
            {
              file_path: 'semantic_models/air_order.semantic_model.yaml',
              path: 'datasets[0].metrics[0].expression.sql',
              message: '缺少字段',
            },
          ],
        });
      return ok({
        ...preview,
        files_summary: preview.files_summary.map((f) => ({
          ...f,
          structured_doc:
            body.files.find((x: { file_path: string }) => x.file_path === f.file_path)?.structured_doc ??
            f.structured_doc,
        })),
      });
    }
    if (url.endsWith('/proposals')) return ok({ proposal_id: 'adp-1', revision: 1 });
    return empty();
  });
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  await user.click(screen.getByRole('button', { name: '表单' }));
  const input = await screen.findByLabelText('datasets[0].metrics[0].expression.sql');
  expect(JSON.parse(requests[0].body).files).toHaveLength(3);
  expect(requests[0].body).toContain('OrderCode');
  fireEvent.change(input, { target: { value: 'SUM(missing)' } });
  await user.click(screen.getByRole('button', { name: '预览校验' }));
  expect(await screen.findByText(/缺少字段/)).toBeTruthy();
  expect((input as HTMLInputElement).value).toBe('SUM(missing)');
  expect((screen.getByText('保存草稿并送审') as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(input, { target: { value: 'SUM(pay_amount)' } });
  await user.click(screen.getByRole('button', { name: '预览校验' }));
  await user.click(screen.getByText('保存草稿并送审'));
  expect(await screen.findByText(/adp-1/)).toBeTruthy();
  expect(requests.map((r) => r.url.split('/').pop())).toEqual([
    'validate-batch',
    'validate-batch',
    'validate-batch',
    'proposals',
  ]);
  expect(requests[2].body).toContain('structured_doc');
  expect(JSON.parse(requests[3].body)).toMatchObject({
    preview_manifest_sha256: preview.manifest_sha256,
    files: JSON.parse(requests[2].body).files,
  });
});

it('shows scoped GMV, segment and roles and saves unproved expansion for review', async () => {
  const user = userEvent.setup();
  const rows = [
    { ref: 'metric:air__gmv', scope: 'air.orders.gmv', detail: 'SUM(first_amount)' },
    { ref: 'metric:air__other_gmv', scope: 'air.other_orders.gmv', detail: 'SUM(second_amount)' },
    { ref: 'segment:air__android', scope: 'air.orders', detail: '切片 安卓 · os = android' },
    { ref: 'binding:air__departure', scope: 'air.orders', detail: '绑定 departure · orders.起飞机场' },
    { ref: 'binding:air__arrival', scope: 'air.orders', detail: '绑定 arrival · orders.降落机场' },
  ];
  let pending = false;
  vi.stubGlobal('fetch', async (url: string) => {
    if (url.endsWith('/proposals')) return ok({ proposal_id: 'pending-rate', revision: 1 });
    if (!url.endsWith('/validate-batch')) return empty();
    return ok({
      ...preview,
      impact_summary: {
        scoped_assets: rows,
        affected_metrics: ['metric:air__other_gmv'],
        pending_expansions: pending ? [{
          ref: 'metric:air__total',
          depends_on_metrics: ['metric:air__rate'],
          reason: '无法证明空值与舍入语义一致',
        }] : [],
      },
    });
  });
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  await user.click(screen.getByRole('button', {name:'表单'}));
  await user.selectOptions(await screen.findByLabelText('指标作用域'), 'metric:air__other_gmv');
  expect(screen.queryByText('SUM(first_amount)')).toBeNull();
  for (const text of ['SUM(second_amount)', '切片 安卓 · os = android', '绑定 departure · orders.起飞机场', '绑定 arrival · orders.降落机场','本次影响 · metric:air__other_gmv']) expect(screen.getByText(text)).toBeTruthy();
  pending = true;
  await user.click(screen.getByText('预览校验'));
  expect(await screen.findByText(/无法证明空值与舍入语义一致.*metric:air__rate/)).toBeTruthy();
  await user.click(screen.getByText('保存草稿并送审'));
  expect(await screen.findByText(/pending-rate.*尚未发布/)).toBeTruthy();
});

it('shows removed metrics even when there are no remaining scoped assets', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', async (url: string) => url.endsWith('/validate-batch')
    ? ok({ ...preview, impact_summary: { scoped_assets: [], affected_metrics: ['metric:air__gone'] } })
    : empty());
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  await user.click(screen.getByText('预览校验'));
  expect(await screen.findByText('本次影响 · metric:air__gone')).toBeTruthy();
  expect(screen.queryByLabelText('指标作用域')).toBeNull();
});

it('reads a pinned release and discards a late response on project switch', async () => {
  let finish!: (r: Response) => void;
  const pending = new Promise<Response>((resolve) => {
    finish = resolve;
  });
  const fetcher = vi.fn(async (url: string) => {
    if (url.includes('/other/zone-c/published'))
      return ok({
        release_id: 'r2',
        commit_sha: 'def',
        items: [
          {
            entity_ref: 'metric:other__gmv',
            definition: { expression: { sql: 'SUM(other_total)' } },
          },
        ],
      });
    return url.includes('/published') ? pending : empty();
  });
  vi.stubGlobal('fetch', fetcher);
  const view = render(panel());
  fireEvent.change(screen.getByLabelText('发布号'), { target: { value: 'r1' } });
  fireEvent.click(screen.getByText('读取发布'));
  await waitFor(() =>
    expect(fetcher.mock.calls.some(([u]) => u.endsWith('published?release_id=r1'))).toBe(true),
  );
  view.rerender(panel({ project_id: 'other' }));
  expect(screen.getByLabelText('发布号')).toHaveValue('');
  fireEvent.click(screen.getByText('读取发布'));
  expect(await screen.findByText(/SUM\(other_total\)/)).toBeInTheDocument();
  await act(async () => {
    finish(ok({
      release_id: 'r1', commit_sha: 'abc',
      items: [{ entity_ref: 'metric:air__gmv', definition: { expression: { sql: 'SUM(pay_amount)' } } }],
    }));
    await pending;
  });
  expect(screen.getByText(/r2 · def/)).toBeVisible();
  expect(screen.getByText(/metric:other__gmv/)).toBeVisible();
  expect(screen.getByText(/SUM\(other_total\)/)).toBeInTheDocument();
  expect(screen.queryByText(/r1 · abc|metric:air__gmv|SUM\(pay_amount\)/)).toBeNull();
  view.rerender(panel({ type: 'knowledge_only' }));
  expect(screen.queryByLabelText('发布号')).toBeNull();
});

it('imports a YAML file into only the selected document and fences stale previews', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', async (url: string) =>
    url.endsWith('/validate-batch') ? ok(preview) : empty(),
  );
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  await user.click(screen.getByText('预览校验'));
  expect(screen.getByText('保存草稿并送审')).toBeEnabled();
  const source = screen.getByLabelText('ontology/air.ontology.yaml') as HTMLTextAreaElement;
  const next = source.value.replace('机票业务', '机票交易');
  await user.upload(screen.getByLabelText('导入 YAML · 1'), new File([next], 'air.ontology.yaml'));
  await waitFor(() => expect(source).toHaveValue(next));
  expect(screen.getByText('保存草稿并送审')).toBeDisabled();
  expect(
    (screen.getByLabelText('semantic_models/air_order.semantic_model.yaml') as HTMLTextAreaElement)
      .value,
  ).toContain('SUM(pay_amount)');
});

it('clears stale files on a directory error and restores the directory on retry', async () => {
  const user = userEvent.setup();
  let reads = 0;
  vi.stubGlobal('fetch', async (url: string) => {
    if (!url.includes('/zone-c/files')) return empty();
    reads++;
    if (reads === 2) return Response.json(
      { code: 'FILES_UNAVAILABLE', message: '目录暂时不可读', request_id: 'files-2' },
      { status: 503 },
    );
    return ok({ folders: [], drafts: [], current_head: reads === 1 ? 'old123' : 'new456',
      items: { items: [], total: 0 } });
  });
  render(panel());
  await user.click(screen.getByText('契约与目录树'));
  expect(await screen.findByText(/old123/)).toBeVisible();
  await user.click(screen.getByText('概念 (Ontology)'));
  await user.click(screen.getByText('契约与目录树'));
  expect(await screen.findByText('目录暂时不可读')).toBeVisible();
  expect(screen.queryByText(/old123|当前项目 C 区目录为空/)).toBeNull();
  await user.click(screen.getByText('重试'));
  expect(await screen.findByText(/new456/)).toBeVisible();
  expect(screen.queryByText('目录暂时不可读')).toBeNull();
});

it('caps the revision title without truncating the approved model display name', async () => {
  const user = userEvent.setup();
  const name = '额'.repeat(256);
  const model = preview.files_summary.find((file) => file.file_path.startsWith('semantic_models/'))!;
  const yaml = model.normalized_yaml.replace('机票成交金额', name);
  const detail = {
    entity_id: 'ent_gmv',
    entity_ref: 'metric:air__gmv',
    entity_kind: 'metric',
    display_name: name,
    file_path: model.file_path,
    commit_sha: 'c1',
    source_file_yaml: yaml,
    structured_payload: {},
  };
  const submissions: { title: string; files: { yaml_content: string }[] }[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.includes('/entities')) {
      return ok({ items: { items: [detail], total: 1 }, selected_entity: detail });
    }
    if (url.endsWith('/validate-batch')) {
      return ok({ ...preview, base_commits: { [model.file_path]: 'c1' }, files_summary: [model] });
    }
    if (url.endsWith('/proposals')) {
      submissions.push(JSON.parse(String(init.body)));
      return ok({ proposal_id: 'revision-1' });
    }
    return empty();
  });
  render(
    <MemoryRouter initialEntries={['/?tab=metrics&entity_ref=metric:air__gmv']}>
      <ZoneCSemanticsPanel project={project} />
    </MemoryRouter>,
  );
  await user.click(await screen.findByTestId('btn-edit-selected-entity'));
  await user.click(screen.getByText('预览校验'));
  await user.click(screen.getByText('保存草稿并送审'));
  expect(await screen.findByText(/revision-1/)).toBeVisible();
  expect(submissions[0].title).toBe('修订 ' + '额'.repeat(253));
  expect(submissions[0].files[0].yaml_content).toContain(name);
});

it('moves an existing topic and attaches a referencing YAML file in one atomic batch', async () => {
  const user = userEvent.setup();
  const oldPath = 'knowledge/air/adp_settlement.md';
  const newPath = 'knowledge/air/adp_settlement_v2.md';
  const ontPath = 'ontology/air.ontology.yaml';
  const topicDetail = {
    entity_id: 'ent_topic',
    entity_ref: 'knowledge:air__adp_settlement',
    entity_kind: 'knowledge',
    display_name: 'ADP 结算',
    file_path: oldPath,
    commit_sha: 'c1',
    source_file_yaml: '# ADP 结算\n\n结算口径说明。\n',
    structured_payload: {},
  };
  const submissions: { files: { file_path: string; operation: string; yaml_content?: string }[] }[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.includes('/entities')) {
      return ok({ items: { items: [topicDetail], total: 1 }, selected_entity: topicDetail });
    }
    if (url.includes('/zone-c/files') && url.includes(encodeURIComponent(ontPath))) {
      return ok({
        folders: [],
        drafts: [],
        items: { items: [], total: 0 },
        selected_file: { file_path: ontPath, yaml_content: 'name: air\n# ref: knowledge:air__adp_settlement\n' },
      });
    }
    if (url.endsWith('/validate-batch')) {
      return ok({
        valid: true,
        manifest_sha256: 'b'.repeat(64),
        base_commits: { [oldPath]: 'c1', [ontPath]: 'c1' },
        files_summary: [],
      });
    }
    if (url.endsWith('/proposals')) {
      submissions.push(JSON.parse(String(init?.body)));
      return ok({ proposal_id: 'move-1' });
    }
    return empty();
  });
  render(
    <MemoryRouter initialEntries={['/?tab=concepts&entity_ref=knowledge:air__adp_settlement']}>
      <ZoneCSemanticsPanel project={project} />
    </MemoryRouter>,
  );
  await user.click(await screen.findByTestId('btn-edit-selected-entity'));
  await user.click(screen.getByText('移动/改键'));
  const path2 = screen.getByLabelText('文件路径 2') as HTMLInputElement;
  await user.clear(path2);
  await user.type(path2, newPath);
  await user.type(screen.getByLabelText('关联已有文件路径'), ontPath);
  await user.click(screen.getByText('添加已有文件'));
  await waitFor(() => expect(screen.getByLabelText(ontPath)).toBeVisible());
  await user.click(screen.getByText('预览校验'));
  await user.click(screen.getByText('保存草稿并送审'));
  expect(await screen.findByText(/move-1/)).toBeVisible();
  expect(submissions[0].files.map((f) => [f.file_path, f.operation])).toEqual([
    [oldPath, 'delete'],
    [newPath, 'create'],
    [ontPath, 'update'],
  ]);
});
