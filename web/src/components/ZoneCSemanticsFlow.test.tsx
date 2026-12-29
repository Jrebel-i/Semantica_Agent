import { deferredResponse } from '../test/httpFixtures';
import { catalogWarehouse } from '../test/projectFixtures';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import contract from '../generated/ossieContract.generated.json';
import preview from '../test/adp-preview.json';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project = catalogWarehouse();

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
  vi.restoreAllMocks();
});
function ok(data: unknown) {
  return Response.json({ code: 'OK', request_id: 'adp', message: 'success', data });
}
const proposalReceipt = (proposal_id: string) =>
  ok({
    proposal_id,
    project_id: project.project_id,
    source: 'manual',
    status: 'pending_review',
    title: '原生模型修订',
    summary: '',
    current_revision: 1,
    files: [],
    revisions: [{ revision: 1, summary_note: '' }],
    decisions: [],
  });
const empty = () => ok({ items: { items: [], total: 0 }, folders: [] });

function mockDownload(url: string) {
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = () => url;
    static revokeObjectURL = vi.fn();
  });
  return click;
}

const air = contract.templates.ontology;
const airFile = {
  file_path: air.path,
  commit_sha: 'file-c1',
  template_version: 1,
  content_sha256: 'a'.repeat(64),
  yaml_content: air.text,
  validation: { valid: true },
  structured_doc: preview.files_summary.find((f) => f.file_path === air.path)!.structured_doc,
};

it('offers file tabs and a read-only offline contract in both project types', async () => {
  const user = userEvent.setup();
  const fetcher = vi.fn(empty);
  vi.stubGlobal('fetch', fetcher);
  const download = mockDownload('blob:file');
  const view = render(panel());
  const tabs = () => screen.getAllByRole('tab').map((t) => t.textContent);
  expect(tabs()).toEqual(['本体模型', '语义模型', '映射模型', '知识专题', '模型契约']);
  await user.click(screen.getByRole('tab', { name: '模型契约' }));
  view.rerender(panel({ type: 'knowledge_only' }));
  expect(tabs()).toEqual(['本体模型', '知识专题', '模型契约']);
  expect(screen.queryByTestId('btn-open-zone-c-editor')).toBeNull();
  fetcher.mockClear();
  await user.click(screen.getByText('版本详情与许可'));
  expect(screen.getByText(contract.revision)).toBeVisible();
  for (const [key, name] of [
    ['ontology', '本体模型'],
    ['semantic', '语义模型'],
    ['mapping', '映射模型'],
    ['knowledge', '知识专题'],
  ] as const) {
    await user.click(screen.getByRole('button', { name }));
    await user.click(screen.getByText('复制模板'));
    expect(await navigator.clipboard.readText()).toBe(contract.templates[key].text);
    await user.click(screen.getByText('下载模板'));
    expect(download.mock.contexts.at(-1)).toHaveProperty(
      'download',
      contract.templates[key].path.split('/').at(-1),
    );
    if (key === 'knowledge') continue;
    expect(screen.getAllByText(contract.schemas[key].sha256).length).toBeGreaterThan(0);
    await user.click(screen.getByText('上游 JSON Schema'));
    await user.click(screen.getByText('复制 Schema'));
    expect(await navigator.clipboard.readText()).toBe(contract.schemas[key].text);
    await user.click(screen.getByText('下载 Schema'));
    expect(download.mock.contexts.at(-1)).toHaveProperty(
      'download',
      contract.schemas[key].path.split('/').at(-1),
    );
  }
  expect(fetcher).not.toHaveBeenCalled();
});

it('distinguishes a commit-filtered list from current file download and never submits it', async () => {
  const user = userEvent.setup();
  const click = mockDownload('blob:current');
  const requests: string[] = [];
  vi.stubGlobal('fetch', async (url: string) => {
    requests.push(url);
    return ok({ items: { items: [] }, current_head: 'tree-now', selected_file: airFile });
  });
  render(
    <MemoryRouter initialEntries={['/?commit_sha=historical&path=' + air.path]}>
      <ZoneCSemanticsPanel project={project} />
    </MemoryRouter>,
  );
  expect(await screen.findByText(/当前文件提交/)).toHaveTextContent('file-c1');
  expect(screen.getByText(/列表按提交/)).toHaveTextContent('historical');
  await user.click(screen.getByText('下载当前文件源码'));
  expect(click.mock.contexts[0]).toHaveProperty('download', 'air.ontology.yaml');
  expect(requests).toHaveLength(1);
  expect(requests[0]).toContain('commit_sha=historical');
});

it('starts a mapping draft in its owning folder and guards local dismissal', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', empty);
  const discard = vi.spyOn(window, 'confirm').mockReturnValue(false);
  render(panel());
  await user.click(screen.getByRole('tab', { name: '映射模型' }));
  await user.click(screen.getByText('新建草稿'));
  const path = contract.templates.mapping.path;
  expect(screen.getByLabelText('文件路径 1')).toHaveValue(path);
  expect(screen.queryByLabelText('文件路径 2')).toBeNull();
  fireEvent.change(screen.getByLabelText(path), { target: { value: '保留草稿' } });
  await user.keyboard('{Escape}');
  expect(discard).toHaveBeenCalled();
  expect(screen.getByLabelText(path)).toHaveValue('保留草稿');
});

it('opens just the first file alongside its directory', async () => {
  const paths: (string | null)[] = [];
  vi.stubGlobal('fetch', async (url: string) => {
    const path = new URL(url, location.origin).searchParams.get('path');
    paths.push(path);
    return ok({ items: { items: [airFile, { file_path: 'ontology/shop.ontology.yaml' }] }, selected_file: path ? airFile : null });
  });
  render(panel());
  expect(await screen.findByText('结构视图')).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByTestId('zone-c-file-' + air.path)).toHaveAttribute('aria-pressed', 'true');
  expect(paths).toEqual([null, air.path]);
  expect(screen.getByTestId('zone-c-file-ontology/shop.ontology.yaml')).toBeVisible();
});

it('restores filtered page, focus and scroll after item drill-down', async () => {
  const user = userEvent.setup();
  const requests: URL[] = [];
  const ref = 'concept:air__order_code';
  vi.stubGlobal('fetch', async (url: string) => {
    const u = new URL(url, location.origin);
    requests.push(u);
    if (u.pathname.endsWith('/entities'))
      return ok({
        items: { items: [] },
        selected_entity: {
          entity_ref: ref,
          entity_kind: 'concept',
          file_path: air.path,
          commit_sha: 'file-c1',
          yaml_content: '摘录内容',
          structured_payload: {},
        },
      });
    return ok({
      items: {
        items: [{ file_path: air.path }, { file_path: 'ontology/shop.ontology.yaml' }],
        total_pages: 2,
      },
      current_head: 'tree-c2',
      selected_file: u.searchParams.has('path') ? airFile : null,
    });
  });
  render(panel());
  await user.click(await screen.findByText('下一页'));
  await user.type(screen.getByLabelText('已加载文件名筛选'), 'air');
  const index = screen.getByTestId('zone-c-index-pane');
  index.scrollTop = 74;
  await user.click(await screen.findByTestId('zone-c-file-' + air.path));
  expect(await screen.findByText('概念定义', { exact: false })).toBeVisible();
  expect(screen.getByText('校验通过')).toBeVisible();
  expect(screen.getByRole('group', { name: '文件视图' })).toBeVisible();
  expect(screen.getByText(/file-c1/)).toBeVisible();
  expect(screen.getByText(/tree-c2/)).toBeVisible();
  await user.click(screen.getByText('完整文件源码'));
  expect(screen.getByText('完整文件源码')).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByText('完整文件源码')).toHaveClass('aria-pressed:font-semibold');
  expect(document.querySelector('pre')?.textContent).toBe(air.text);
  expect(Object.fromEntries(requests.at(-1)!.searchParams)).toMatchObject({
    folder: 'ontology',
    page: '2',
    path: air.path,
  });
  await user.click(screen.getByText('结构视图'));
  expect(screen.getByText('结构视图')).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByText('结构视图')).toHaveClass('aria-pressed:font-semibold');
  await user.click(screen.getByText(ref));
  expect(await screen.findByText('摘录内容')).toBeVisible();
  await user.click(screen.getByText('返回文件内容'));
  await waitFor(() => expect(screen.getByText(ref).closest('button')).toHaveFocus());
  expect(screen.getByTestId('zone-c-file-' + air.path)).toHaveAttribute('aria-pressed', 'true');
  expect(index.scrollTop).toBe(74);
  expect(screen.getByLabelText('已加载文件名筛选')).toHaveValue('air');
  expect(requests.at(-1)?.searchParams.get('page')).toBe('2');
});

it('retains invalid source and exact field paths, then protects a conflicted human revision', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', async (url: string) =>
    url.endsWith('/validate-batch')
      ? ok({
          valid: true,
          manifest_sha256: 'new',
          base_commits: { [air.path]: 'c2' },
          files_summary: [{ file_path: air.path, diff_text: '- 最新提交\n+ 人工修改' }],
        })
      : ok({
          items: { items: [airFile] },
          selected_file: {
            ...airFile,
            validation: { valid: false, issues: [{ path: 'ontology[0].type', message: '类型无效' }] },
          },
        }),
  );
  render(panel());
  await user.click(await screen.findByText('air.ontology.yaml'));
  expect(await screen.findByRole('alert')).toHaveTextContent('ontology[0].type');
  expect(document.querySelector('pre')?.textContent).toBe(air.text);
  expect(screen.queryByText('结构视图')).toBeNull();
  await user.click(screen.getByText('编辑完整文件草稿'));
  fireEvent.change(screen.getByLabelText(air.path), { target: { value: '人工修改' } });
  await user.click(screen.getByText('预览校验'));
  expect(await screen.findByText(/基准冲突/)).toBeVisible();
  expect(screen.getByText(/最新提交/)).toBeVisible();
  expect(screen.getByLabelText(air.path)).toHaveValue('人工修改');
  expect(screen.getByText('保存草稿并送审')).toBeDisabled();
});

it.each(['ontology', 'semantic_models'] as const)(
  'returns from a scoped %s reference after search and paging',
  async (folder) => {
    const user = userEvent.setup();
    const mapping = contract.templates.mapping;
    const name = folder === 'ontology' ? 'air' : 'air_order';
    const path = folder === 'ontology' ? air.path : contract.templates.semantic.path;
    const requests: URL[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      const u = new URL(url, location.origin);
      requests.push(u);
      const params = u.searchParams;
      if (params.get('folder') === 'mappings')
        return ok({
          items: { items: [{ file_path: mapping.path }] },
          selected_file: params.has('path')
            ? {
                ...airFile,
                file_path: mapping.path,
                structured_doc: { ontology_ref: { name: 'air' }, semantic_model_ref: { name: 'air_order' } },
                yaml_content: mapping.text,
              }
            : null,
        });
      return ok({
        items: {
          items: [{ file_path: path }, { file_path: path.replace(name, `not_${name}`) }],
          total_pages: 2,
        },
      });
    });
    render(<MemoryRouter initialEntries={['/?tab=mappings']}>
      <ZoneCSemanticsPanel project={project} />
    </MemoryRouter>);
    await user.click(await screen.findByTestId('zone-c-file-' + mapping.path));
    const trigger = folder === 'ontology' ? /本体 · air →/ : /语义模型 · air_order →/;
    const button = await screen.findByRole('button', { name: trigger });
    const pane = screen.getByTestId('zone-c-detail-pane');
    pane.scrollTop = 128;
    await user.click(button);
    expect(await screen.findByTestId('zone-c-file-' + path)).toBeVisible();
    expect(screen.queryByText(/not_air/)).toBeNull();
    expect(requests.at(-1)?.searchParams.get('folder')).toBe(folder);
    expect(requests.at(-1)?.searchParams.has('path')).toBe(false);
    fireEvent.change(screen.getByLabelText('已加载文件名筛选'), { target: { value: 'air' } });
    await user.click(screen.getByText('下一页'));
    expect(requests.at(-1)?.searchParams.get('page')).toBe('2');
    await user.click(screen.getByText('返回文件内容'));
    await waitFor(() => expect(screen.getByRole('button', { name: trigger })).toHaveFocus());
    expect(pane.scrollTop).toBe(128);
    expect(requests.every((u) => u.pathname.endsWith('/files'))).toBe(true);
    expect(requests.filter((u) => u.searchParams.has('path')).map((u) => u.searchParams.get('path'))).toEqual(
      [mapping.path, mapping.path],
    );
  },
);

it('uses one keyboard stop and links every tab with its panel', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', empty);
  render(panel());
  const tabs = screen.getAllByRole('tab');
  tabs[0].focus();
  for (const [key, i] of [
    ['ArrowRight', 1],
    ['End', 4],
    ['ArrowRight', 0],
    ['ArrowLeft', 4],
    ['Home', 0],
  ] as const) {
    await user.keyboard(`{${key}}`);
    expect(tabs[i]).toHaveFocus();
    expect(tabs.filter((t) => t.tabIndex === 0)).toEqual([tabs[i]]);
    const panel = screen.getByRole('tabpanel');
    expect(panel).toHaveAttribute('id', tabs[i].getAttribute('aria-controls'));
    expect(panel).toHaveAttribute('aria-labelledby', tabs[i].id);
  }
});

it.each([true, false])(
  'adopts both newer file bases explicitly after valid=%s and revalidates unchanged edits',
  async (valid) => {
    const user = userEvent.setup();
    const model = contract.templates.semantic;
    let advanced = false;
    const batches: unknown[] = [];
    const proposals: unknown[] = [];
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      if (url.endsWith('/proposals')) {
        proposals.push(JSON.parse(String(init.body)));
        return proposalReceipt('recovered');
      }
      if (url.endsWith('/validate-batch')) {
        advanced = true;
        batches.push(JSON.parse(String(init.body)));
        if (!valid && batches.length === 1)
          return ok({ valid: false, issues: [{ path: 'ontology[0]', message: '引用缺失' }] });
        return ok({
          valid: true,
          manifest_sha256: 'fresh',
          base_commits: { [air.path]: 'c2', [model.path]: 'm2' },
        });
      }
      const path = new URL(url, location.origin).searchParams.get('path');
      const file =
        path === model.path
          ? {
              ...airFile,
              file_path: path,
              commit_sha: advanced ? 'm2' : 'm1',
              yaml_content: advanced ? '最新模型' : model.text,
            }
          : {
              ...airFile,
              commit_sha: advanced ? 'c2' : 'c1',
              yaml_content: advanced ? '最新本体' : air.text,
            };
      return ok({ items: { items: [airFile] }, selected_file: path ? file : null });
    });
    render(panel());
    await user.click(await screen.findByTestId('zone-c-file-' + air.path));
    await user.click(await screen.findByText('编辑完整文件草稿'));
    fireEvent.change(screen.getByLabelText('关联已有文件路径'), { target: { value: model.path } });
    await user.click(screen.getByText('添加已有文件'));
    fireEvent.change(await screen.findByLabelText(model.path), { target: { value: '我的模型' } });
    fireEvent.change(screen.getByLabelText(air.path), { target: { value: '我的本体' } });
    await user.click(screen.getByText('预览校验'));
    if (valid) await user.click(await screen.findByText('读取最新基准并核对差异'));
    else expect(await screen.findByText(/引用缺失/)).toBeVisible();
    expect(await screen.findByText('最新模型')).toBeVisible();
    expect(screen.getByText('最新本体')).toBeVisible();
    expect(screen.getByText('保存草稿并送审')).toBeDisabled();
    await user.click(screen.getByText('确认采用最新基准'));
    expect(screen.getByLabelText(air.path)).toHaveValue('我的本体');
    expect(screen.getByLabelText(model.path)).toHaveValue('我的模型');
    expect(screen.getByText('保存草稿并送审')).toBeDisabled();
    await user.click(screen.getByText('预览校验'));
    await user.click(screen.getByText('保存草稿并送审'));
    expect(await screen.findByText(/recovered/)).toBeVisible();
    expect(batches[1]).toEqual(batches[0]);
    expect(proposals).toMatchObject([
      {
        preview_manifest_sha256: 'fresh',
        files: [{ yaml_content: '我的本体' }, { yaml_content: '我的模型' }],
      },
    ]);
  },
);

function marginMetrics(ref: string) {
  return {
    metrics: [{
      expression: { sql: 'SUM(profit) / SUM(income)' },
      nonportable_extensions: [{ data: { ref } }],
    }],
  };
}

it.each(['identifier', 'formula', 'scenario', 'dependency'] as const)(
  'blocks pending metric %s loss in whole-file revisions',
  async (loss) => {
    const user = userEvent.setup();
    const ref = 'metric:air__margin';
    const original = { ref, business_formula: '利润除以收入' };
    const dependency = {
      ref: 'metric:air__target',
      business_formula: '利润率目标',
      depends_on_metrics: [ref],
    };
    const scenarios = [{ ref: 'scenario:air__orders', metric_groups: [{ metrics: [ref] }] }];
    const structured_doc = {
      annotations: { semantica: { pending_metrics: [original, dependency], scenarios } },
    };
    const promote = loss === 'scenario' || loss === 'dependency';
    const candidate = {
      annotations: {
        semantica: {
          pending_metrics: [
            ...(promote
              ? []
              : [
                  loss === 'identifier'
                    ? { ...original, ref: 'metric:air__other' }
                    : { ...original, business_formula: '错误公式' },
                ]),
            loss === 'dependency' ? { ...dependency, depends_on_metrics: [] } : dependency,
          ],
          scenarios: loss === 'scenario' ? [] : scenarios,
        },
      },
    };
    vi.stubGlobal('fetch', async (url: string) =>
      url.endsWith('/validate-batch')
        ? ok({
            valid: true,
            manifest_sha256: 'invalid',
            base_commits: { [air.path]: airFile.commit_sha },
            files_summary: [
              { file_path: air.path, structured_doc: candidate },
              ...(promote
                ? [
                    {
                      file_path: contract.templates.semantic.path,
                      structured_doc: marginMetrics(ref),
                    },
                  ]
                : []),
            ],
            impact_summary: { promotions: { [ref]: original } },
          })
        : ok({ items: { items: [airFile] }, selected_file: { ...airFile, structured_doc } }),
    );
    render(panel());
    await user.click(await screen.findByTestId('zone-c-file-' + air.path));
    await user.click(await screen.findByText('编辑完整文件草稿'));
    if (promote) await user.click(screen.getByText('添加语义文件'));
    await user.click(screen.getByText('预览校验'));
    expect(await screen.findByText(/须保留原引用|请保留待绑定指标|业务公式已改变/)).toHaveTextContent(ref);
    expect(screen.getByText('保存草稿并送审')).toBeDisabled();
  },
);

it('groups full-repository hits, preserves a pending formula and previews promotion under the same ID', async () => {
  const user = userEvent.setup();
  const ref = 'metric:air__margin';
  const pending = {
    ref,
    display_name: '利润率',
    business_formula: '利润合计除以收入合计',
    pending_reason: '缺成本',
  };
  const detail = {
    entity_ref: ref,
    display_name: '利润率',
    entity_kind: 'pending_metric',
    binding_status: 'pending_binding',
    file_path: air.path,
    commit_sha: 'file-c1',
    structured_payload: pending,
    yaml_content: 'business_formula: 利润合计除以收入合计',
  };
  const paths = [air.path, 'ontology/shop.ontology.yaml'];
  const queries: URLSearchParams[] = [];
  const model = {
    ...contract.templates.semantic,
    text: contract.templates.semantic.text.replace(
      '  nonportable_extensions:',
      '  - {name: profit, expression: {sql: profit}}\n  - {name: income, expression: {sql: income}}\n  nonportable_extensions:',
    ),
  };
  const posts: { files: { file_path: string; yaml_content: string }[] }[] = [];
  const airSource =
    air.text +
    `annotations:\n  semantica:\n    schema_version: 1\n    pending_metrics: [${JSON.stringify(pending)}]\n`;
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const query = new URL(url, location.origin).searchParams;
    if (url.includes('/entities?')) {
      queries.push(query);
      return ok({
        items: { items: [detail, { ...detail, entity_ref: 'metric:shop__margin', file_path: paths[1] }] },
        selected_entity: query.has('entity_ref') ? detail : null,
      });
    }
    if (url.includes('/files?'))
      return ok({
        items: { items: [] },
        selected_file:
          query.get('path') === model.path
            ? { ...airFile, file_path: model.path, commit_sha: 'm1', yaml_content: model.text }
            : {
                ...airFile,
                yaml_content: airSource,
                structured_doc: { annotations: { semantica: { pending_metrics: [pending] } } },
              },
      });
    posts.push(JSON.parse(String(init.body)));
    if (url.endsWith('/proposals')) return proposalReceipt('margin-1');
    return ok({
      valid: true,
      manifest_sha256: 'promotion',
      base_commits: { [air.path]: 'file-c1', [model.path]: 'm1' },
      files_summary: [
        {
          file_path: air.path,
          structured_doc:
            posts.length === 1
              ? {
                  annotations: {
                    semantica: { pending_metrics: [{ ...pending, business_formula: '已篡改' }] },
                  },
                }
              : airFile.structured_doc,
        },
        {
          file_path: model.path,
          structured_doc: {
            datasets: [
              marginMetrics(ref),
            ],
          },
        },
      ],
      impact_summary: { promotions: { [ref]: pending } },
    });
  });
  render(panel());
  const toggle = screen.getByRole('button', {name: '筛选条件'});
  expect(toggle).toHaveAttribute('aria-expanded', 'false');
  expect(screen.queryByLabelText('搜索范围')).toBeNull();
  await user.click(toggle);
  expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await user.selectOptions(screen.getByLabelText('搜索范围'), 'repository');
  await user.type(screen.getByLabelText('全库实体检索'), '利润率');
  await user.selectOptions(screen.getByLabelText('绑定状态'), 'pending_binding');
  for (const path of paths) expect(await screen.findByText(path)).toBeVisible();
  const hit = () => screen.getByTestId('zone-c-index-pane').querySelector<HTMLElement>(`[data-location="${ref}"]`)!;
  await user.click(hit());
  expect(await screen.findByText(/业务公式 利润合计/)).toBeVisible();
  await user.click(screen.getByText('返回搜索结果'));
  await waitFor(() => expect(hit()).toHaveFocus());
  expect(screen.getByLabelText('全库实体检索')).toHaveValue('利润率');
  await user.keyboard('{Enter}');
  expect(await screen.findByText(/业务公式 利润合计/)).toBeVisible();
  expect(Object.fromEntries(queries.at(-1)!)).toMatchObject({
    entity_ref: ref,
    binding_status: 'pending_binding',
    search: '利润率',
    page: '1',
  });
  await user.click(screen.getByText('编辑完整文件草稿'));
  expect(screen.getByLabelText(air.path)).toHaveValue(airSource);
  fireEvent.change(screen.getByLabelText('关联已有文件路径'), { target: { value: model.path } });
  await user.click(screen.getByText('添加已有文件'));
  const source = await screen.findByLabelText(model.path);
  fireEvent.change(source, {
    target: {
      value:
        model.text +
        `  metrics:\n  - name: margin\n    description: 利润合计除以收入合计\n    expression: {sql: SUM(profit) / SUM(income)}\n    nonportable_extensions: [{vendor_name: SEMANTICA, data: {schema_version: 1, ref: ${ref}}}]\n`,
    },
  });
  fireEvent.change(screen.getByLabelText(air.path), {
    target: { value: airSource.replace(pending.business_formula, '已篡改') },
  });
  await user.click(screen.getByText('预览校验'));
  expect(await screen.findByText(/业务公式已改变/)).toHaveTextContent(ref);
  expect(screen.getByText('保存草稿并送审')).toBeDisabled();
  fireEvent.change(screen.getByLabelText(air.path), { target: { value: air.text } });
  await user.click(screen.getByText('预览校验'));
  expect(await screen.findByText(/已按原标识核对/)).toHaveTextContent(ref);
  expect(screen.getByText(/原业务公式/)).toHaveTextContent(pending.business_formula);
  expect(screen.getByText(/SUM\(profit\)/, { selector: 'pre' })).toBeVisible();
  await user.click(screen.getByText('保存草稿并送审'));
  expect(posts[2].files).toEqual(posts[1].files);
  expect(posts[1].files[1].yaml_content).toContain(ref);
});

it('blocks warehouse paths locally in knowledge-only projects and keeps denied evidence out of proposals', async () => {
  const user = userEvent.setup();
  const posts: string[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method !== 'POST') return empty();
    posts.push(url);
    return Response.json({ code: 'FORBIDDEN', message: '无权引用证据' }, { status: 403 });
  });
  render(panel({ type: 'knowledge_only' }));
  await user.click(screen.getByText('新建草稿'));
  fireEvent.change(screen.getByLabelText('文件路径 1'), {
    target: { value: contract.templates.mapping.path },
  });
  await user.click(screen.getByText('预览校验'));
  expect(await screen.findByText(/纯知识项目仅允许/)).toBeVisible();
  expect(posts).toHaveLength(0);
  fireEvent.change(screen.getByLabelText('文件路径 1'), { target: { value: air.path } });
  await user.click(screen.getByText('预览校验'));
  expect(await screen.findByText('无权引用证据')).toBeVisible();
  expect(screen.getByText('保存草稿并送审')).toBeDisabled();
  expect(posts).toHaveLength(1);
});

it('previews a standalone topic without activating links or parsing YAML', async () => {
  const user = userEvent.setup();
  const path = 'knowledge/air/adp_flow.md';
  const text = '# 结算流程\n\n核对支付日期。';
  const posts: unknown[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'POST') posts.push(JSON.parse(String(init.body)));
    if (url.endsWith('/validate-batch'))
      return ok({
        valid: true,
        manifest_sha256: 'hash',
        files_summary: [{ file_path: path, normalized_yaml: text, diff_text: '+核对支付日期。' }],
      });
    if (url.endsWith('/proposals')) return proposalReceipt('flow-proposal');
    return empty();
  });
  const { container } = render(panel());
  await user.click(screen.getByTestId('tab-zone-c-knowledge'));
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  const input = screen.getByLabelText(path);
  fireEvent.change(input, {
    target: { value: '# 草稿\n<img src="//outside">\n<script>alert()</script>\n![x](//outside)' },
  });
  expect(container.querySelector('img,script,iframe')).toBeNull();
  expect(screen.getByText('<script>alert()</script>')).toBeVisible();
  fireEvent.change(input, { target: { value: '## 范围\n### 例外\n- `订单`\n- 支付\n> <img src="//outside">' } });
  expect(screen.getByRole('heading', { level: 2, name: '范围' })).toBeVisible();
  expect(screen.getByRole('heading', { level: 3, name: '例外' })).toBeVisible();
  const article = screen.getByLabelText('专题预览');
  expect(article.querySelectorAll('ul > li')).toHaveLength(2);
  expect(article.querySelector('code')).toHaveTextContent('订单');
  expect(article.querySelector('blockquote')).toHaveTextContent('<img src="//outside">');
  expect(article.querySelector('img')).toBeNull();
  fireEvent.change(input, { target: { value: text } });
  expect(screen.getByRole('heading', { name: '结算流程' })).toBeVisible();
  await user.click(screen.getByText('预览校验'));
  await user.click(await screen.findByText(/核对差异/));
  expect(screen.getByText('+核对支付日期。')).toBeVisible();
  await user.click(screen.getByText('保存草稿并送审'));
  expect(posts[1]).toMatchObject({ files: [{ file_path: path, operation: 'create', yaml_content: text }] });
});

it('round-trips a form through the server while keeping Markdown in the same revision', async () => {
  const user = userEvent.setup();
  const payloads: string[] = [];
  const topic = '# 结算\n\n以支付日期为准。';
  const model = preview.files_summary.find((file) => file.file_path === air.path)!;
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (!url.endsWith('/validate-batch')) return empty();
    payloads.push(String(init.body));
    return ok({
      ...preview,
      files_summary: preview.files_summary.map((file) =>
        file === model ? { ...file, normalized_yaml: air.text.replace('机票业务', '机票交易') } : file,
      ),
    });
  });
  render(panel());
  await user.click(screen.getByText('新建草稿'));
  await user.click(screen.getByText('添加专题'));
  fireEvent.change(screen.getByLabelText('knowledge/air/adp_flow.md'), { target: { value: topic } });
  await user.click(screen.getByText('表单'));
  const field = await screen.findByDisplayValue('机票业务');
  fireEvent.change(field, { target: { value: '机票交易' } });
  await user.click(screen.getByText('YAML'));
  expect(await screen.findByLabelText(air.path)).toHaveValue(air.text.replace('机票业务', '机票交易'));
  expect(screen.getByLabelText('knowledge/air/adp_flow.md')).toHaveValue(topic);
  expect(JSON.parse(payloads[1]).files[0].structured_doc.description).toBe('机票交易');
  expect(JSON.parse(payloads[1]).files[3].yaml_content).toBe(topic);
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
    if (url.endsWith('/proposals')) return proposalReceipt('adp-1');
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
  await user.click(screen.getByRole('button', { name: /定位.*datasets\[0\].metrics\[0\].expression.sql/ }));
  expect(input).toHaveFocus();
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
    if (url.endsWith('/proposals')) return proposalReceipt('pending-rate');
    if (!url.endsWith('/validate-batch')) return empty();
    return ok({
      ...preview,
      impact_summary: {
        scoped_assets: rows,
        affected_metrics: ['metric:air__other_gmv'],
        pending_expansions: pending
          ? [
              {
                ref: 'metric:air__total',
                depends_on_metrics: ['metric:air__rate'],
                reason: '无法证明空值与舍入语义一致',
              },
            ]
          : [],
      },
    });
  });
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  await user.click(screen.getByRole('button', { name: '表单' }));
  await user.selectOptions(await screen.findByLabelText('指标作用域'), 'metric:air__other_gmv');
  expect(screen.queryByText('SUM(first_amount)')).toBeNull();
  for (const text of [
    'SUM(second_amount)',
    '切片 安卓 · os = android',
    '绑定 departure · orders.起飞机场',
    '绑定 arrival · orders.降落机场',
    '本次影响 · metric:air__other_gmv',
  ])
    expect(screen.getByText(text)).toBeTruthy();
  pending = true;
  await user.click(screen.getByText('预览校验'));
  expect(await screen.findByText(/无法证明空值与舍入语义一致.*metric:air__rate/)).toBeTruthy();
  await user.click(screen.getByText('保存草稿并送审'));
  expect(await screen.findByText(/pending-rate.*尚未发布/)).toBeTruthy();
});

it('shows removed metrics even when there are no remaining scoped assets', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', async (url: string) =>
    url.endsWith('/validate-batch')
      ? ok({ ...preview, impact_summary: { scoped_assets: [], affected_metrics: ['metric:air__gone'] } })
      : empty(),
  );
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  await user.click(screen.getByText('预览校验'));
  expect(await screen.findByText('本次影响 · metric:air__gone')).toBeTruthy();
  expect(screen.queryByLabelText('指标作用域')).toBeNull();
});

it('reads a pinned release and discards a late response on project switch', async () => {
  const { promise: pending, resolve: finish } = deferredResponse();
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
  function showPublished() {
    fireEvent.click(screen.getByLabelText('更多操作'));
    fireEvent.click(screen.getByText('核对发布'));
  }
  showPublished();
  fireEvent.change(screen.getByLabelText('发布号'), { target: { value: 'r1' } });
  fireEvent.click(screen.getByText('读取发布'));
  await waitFor(() =>
    expect(fetcher.mock.calls.some(([u]) => u.endsWith('published?release_id=r1'))).toBe(true),
  );
  view.rerender(panel({ project_id: 'other' }));
  showPublished();
  expect(screen.getByLabelText('发布号')).toHaveValue('');
  fireEvent.click(screen.getByText('读取发布'));
  expect(await screen.findByText(/SUM\(other_total\)/)).toBeInTheDocument();
  await act(async () => {
    finish(
      ok({
        release_id: 'r1',
        commit_sha: 'abc',
        items: [{ entity_ref: 'metric:air__gmv', definition: { expression: { sql: 'SUM(pay_amount)' } } }],
      }),
    );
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
  vi.stubGlobal('fetch', async (url: string) => (url.endsWith('/validate-batch') ? ok(preview) : empty()));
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
    (screen.getByLabelText('semantic_models/air_order.semantic_model.yaml') as HTMLTextAreaElement).value,
  ).toContain('SUM(pay_amount)');
});

it('shows a retryable request ID without disclosing denied entity details', async () => {
  const user = userEvent.setup();
  let denied = true;
  vi.stubGlobal('fetch', async (url: string) =>
    url.includes('/entities?') && denied
      ? Response.json(
          { code: 'FORBIDDEN', message: 'restricted.yaml', request_id: 'entities-403' },
          { status: 403 },
        )
      : empty(),
  );
  render(panel());
  await user.click(screen.getByLabelText('筛选条件'));
  await user.selectOptions(screen.getByLabelText('搜索范围'), 'repository');
  const error = await screen.findByRole('alert');
  expect(error).toHaveTextContent('entities-403');
  expect(error).not.toHaveTextContent('restricted.yaml');
  denied = false;
  await user.click(screen.getByText('重试'));
  expect(await screen.findByText('暂无匹配结果')).toBeVisible();
  expect(screen.queryByText(/entities-403/)).toBeNull();
});

it('clears stale files on a directory error and restores the directory on retry', async () => {
  const user = userEvent.setup();
  let reads = 0;
  vi.stubGlobal('fetch', async (url: string) => {
    if (!url.includes('/zone-c/files')) return empty();
    reads++;
    if (reads === 2)
      return Response.json(
        { code: 'FILES_UNAVAILABLE', message: '目录暂时不可读', request_id: 'files-2' },
        { status: 503 },
      );
    return ok({
      folders: [],
      drafts: [],
      current_head: reads === 1 ? 'old123' : 'new456',
      items: { items: [], total: 0 },
    });
  });
  render(panel());
  expect(await screen.findByText(/old123/)).toBeVisible();
  await user.click(screen.getByRole('tab', { name: '语义模型' }));
  expect(await screen.findByText('目录暂时不可读')).toBeVisible();
  expect(screen.getByRole('alert')).toHaveTextContent('request_id: files-2');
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
    if (url.includes('/files?'))
      return ok({
        items: { items: [] },
        selected_file: {
          ...airFile,
          file_path: model.file_path,
          commit_sha: 'c1',
          yaml_content: yaml,
          structured_doc: model.structured_doc,
        },
      });
    if (url.includes('/entities')) {
      return ok({ items: { items: [detail], total: 1 }, selected_entity: detail });
    }
    if (url.endsWith('/validate-batch')) {
      return ok({ ...preview, base_commits: { [model.file_path]: 'c1' }, files_summary: [model] });
    }
    if (url.endsWith('/proposals')) {
      submissions.push(JSON.parse(String(init.body)));
      return proposalReceipt('revision-1');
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

it.each([
  ['adp_settlement_v2', ''],
  ['billing', ''],
  ['fees', 'background'],
  ['refunds', 'explanation'],
])('moves a topic and updates its YAML reference to %s', async (key, purpose) => {
  const user = userEvent.setup();
  const oldPath = 'knowledge/air/adp_settlement.md';
  const newPath = `knowledge/air/${key}.md`;
  const ontPath = 'ontology/air.ontology.yaml';
  function ontology(target: string) {
    const ref = `knowledge:air__${target}`;
    if (!purpose) return `name: air\n# ref: ${ref}\n`;
    return `${air.text.trimEnd()}\n      knowledge_refs:\n        - ref: ${ref}\n          purpose: ${purpose}\n`;
  }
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
  type Change = { file_path: string; operation: string; yaml_content?: string };
  const previews: Change[][] = [];
  const submissions: { files: Change[]; preview_manifest_sha256: string }[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.includes('/entities')) {
      return ok({ items: { items: [topicDetail], total: 1 }, selected_entity: topicDetail });
    }
    if (url.includes(encodeURIComponent(oldPath)))
      return ok({
        items: { items: [] },
        selected_file: {
          ...airFile,
          file_path: oldPath,
          commit_sha: 'c1',
          yaml_content: topicDetail.source_file_yaml,
          structured_doc: { display_name: 'ADP 结算' },
        },
      });
    if (url.includes('/zone-c/files') && url.includes(encodeURIComponent(ontPath))) {
      return ok({
        folders: [],
        drafts: [],
        items: { items: [], total: 0 },
        selected_file: {
          file_path: ontPath,
          commit_sha: 'c1',
          yaml_content: ontology('adp_settlement'),
        },
      });
    }
    if (url.endsWith('/validate-batch')) {
      previews.push(JSON.parse(String(init?.body)).files);
      return ok({
        valid: true,
        manifest_sha256: 'b'.repeat(64),
        base_commits: { [oldPath]: 'c1', [ontPath]: 'c1' },
        files_summary: [],
      });
    }
    if (url.endsWith('/proposals')) {
      submissions.push(JSON.parse(String(init?.body)));
      return proposalReceipt('move-1');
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
  const updated = ontology(key);
  const editor = await screen.findByLabelText(ontPath);
  expect(editor).toHaveValue(ontology('adp_settlement'));
  fireEvent.change(editor, { target: { value: updated } });
  await user.click(screen.getByText('预览校验'));
  await user.click(screen.getByText('保存草稿并送审'));
  expect(await screen.findByText(/move-1/)).toBeVisible();
  expect(submissions).toHaveLength(1);
  expect(previews).toEqual([submissions[0].files]);
  expect(submissions[0].preview_manifest_sha256).toBe('b'.repeat(64));
  expect(submissions[0].files[1].yaml_content).toBe(topicDetail.source_file_yaml);
  expect(submissions[0].files[2].yaml_content).toBe(updated);
  expect(submissions[0].files.map((f) => [f.file_path, f.operation])).toEqual([
    [oldPath, 'delete'],
    [newPath, 'create'],
    [ontPath, 'update'],
  ]);
});

it('keeps both files available when switching between siblings', async () => {
  const user = userEvent.setup();
  const secondPath = 'ontology/airport.ontology.yaml';
  const secondFile = {
    ...airFile,
    file_path: secondPath,
    content_sha256: 'c'.repeat(64),
    structured_doc: { name: 'airport', display_name: '机场业务本体', concepts: [] },
  };
  vi.stubGlobal('fetch', async (url: string) => {
    const sp = new URL(url, location.origin).searchParams;
    const requested = sp.get('path');
    return ok({
      current_head: 'c1',
      folders: [],
      drafts: [],
      items: {
        items: [
          { file_path: air.path, content_sha256: airFile.content_sha256, commit_sha: 'c1' },
          { file_path: secondPath, content_sha256: secondFile.content_sha256, commit_sha: 'c1' },
        ],
        total: 2,
        total_pages: 1,
      },
      selected_file: requested === secondPath ? secondFile : requested === air.path ? airFile : null,
    });
  });
  render(panel());
  expect(await screen.findByText(air.path)).toBeVisible();
  await user.click(screen.getByTestId(`zone-c-file-${secondPath}`));
  expect(await screen.findByText(secondPath)).toBeVisible();
  expect(screen.getByTestId('zone-c-detail-pane')).toHaveFocus();
  expect(screen.getByTestId('zone-c-file-' + secondPath)).toHaveAttribute('aria-pressed', 'true');
  await user.click(screen.getByTestId('zone-c-file-' + air.path));
  expect(await screen.findByText(air.path)).toBeVisible();
  expect(screen.getByTestId('zone-c-file-' + secondPath)).toHaveAttribute('aria-pressed', 'false');
});

it('shows field locator button when validating an existing file returns empty base_commits with schema issues', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', async (url: string) => {
    if (url.endsWith('/validate-batch')) {
      return ok({
        valid: false,
        manifest_version: 'v1',
        manifest_sha256: '',
        base_commits: {},
        issues: [
          {
            file_path: air.path,
            path: 'concepts[0].display_name',
            message: '概念名称不能为空',
          },
        ],
      });
    }
    return ok({
      current_head: 'c1',
      folders: [],
      drafts: [],
      items: {
        items: [{ file_path: air.path, content_sha256: airFile.content_sha256, commit_sha: 'c1' }],
        total: 1,
        total_pages: 1,
      },
      selected_file: airFile,
    });
  });
  render(panel());
  expect(await screen.findByText(air.path)).toBeVisible();
  await user.click(screen.getByTestId('btn-edit-selected-entity'));
  await user.click(screen.getByRole('button', { name: '预览校验' }));
  expect((await screen.findAllByText(/概念名称不能为空/)).length).toBeGreaterThan(0);
  const locateBtn = screen.getByRole('button', { name: new RegExp(`定位 ${air.path}.*concepts\\[0\\]\\.display_name`) });
  expect(locateBtn).toBeVisible();
  await user.click(locateBtn);
  expect(screen.getByRole('button', { name: '保存草稿并送审' })).toBeDisabled();
});
