import preview from '../test/adp-preview.json';
import userEvent from '@testing-library/user-event';
import { fireEvent, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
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

function panel(overrides: Partial<ProjectItem> = {}) {
  return (
    <MemoryRouter>
      <ZoneCSemanticsPanel project={{ ...project, ...overrides }} />
    </MemoryRouter>
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it('preserves the complete native model when changing only the metric label', async () => {
  const user = userEvent.setup();
  const requests: { files: { file_path: string; structured_doc: unknown }[] }[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (!url.endsWith('/zone-c/validate-batch')) {
      return Response.json({ code: 'OK', data: { items: { items: [] }, folders: [] } });
    }
    requests.push(JSON.parse(String(init.body)));
    return Response.json({
      code: 'OK',
      data:
        requests.length === 1
          ? preview
          : {
              valid: false,
              issues: [
                {
                  file_path: 'semantic_models/air_order.semantic_model.yaml',
                  path: 'datasets[0].metrics[0]',
                  message: '基准冲突',
                },
              ],
            },
    });
  });
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  await user.click(screen.getByText('表单'));
  const name = await screen.findByLabelText('datasets[0].metrics[0].display_name');
  fireEvent.change(name, { target: { value: '机票 GMV' } });
  await user.click(screen.getByText('YAML'));
  expect(await screen.findByText(/基准冲突/)).toBeVisible();
  expect(name).toHaveValue('机票 GMV');
  for (const f of requests[1].files) {
    const original = preview.files_summary.find((row) => row.file_path === f.file_path)!.structured_doc;
    expect(f.structured_doc).toEqual(
      JSON.parse(JSON.stringify(original).replace('机票成交金额', '机票 GMV')),
    );
  }
});

it.each([
  {
    path: 'mappings/air.mapping.yaml',
    label: '筛选谓词',
    value: "os_type = 'android'",
    doc: {
      layer: 'mapping',
      template_version: 1,
      concept_mappings: [
        {
          ref: 'binding:air__arrival',
          concept_ref: 'concept:air__airport',
          dataset: 'sales',
          field: 'arrival',
          role_alias: 'arrival',
        },
      ],
      segments: [
        {
          ref: 'segment:air__android',
          display_name: '安卓',
          dataset: 'sales',
          filter_predicate: "os_type = 'android'",
        },
      ],
    },
  },
  {
    path: 'semantic/air.yaml',
    label: '分组角色 · concept:air__airport',
    value: 'arrival',
    doc: {
      layer: 'semantic',
      template_version: 2,
      metrics: [
        {
          ref: 'metric:air__amount',
          display_name: '票款',
          description: '金额',
          origin: 'manual',
          approval_policy: 'manual_required',
          scope: 'dataset',
          dataset: 'sales',
          expression: { sql: 'SUM(amount)' },
          unit: '元',
          required_filters: ["os_type IN ('android', 'ios')"],
          supported_dimensions: ['concept:air__airport'],
          dimension_roles: { 'concept:air__airport': 'arrival' },
        },
      ],
    },
  },
])('rejects the previous $path without converting extensions', async ({ path, doc }) => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', async (url: string) => {
    if (!url.endsWith('/zone-c/validate-batch')) {
      return Response.json({ code: 'OK', data: { items: { items: [] }, folders: [] } });
    }
    return Response.json({
      code: 'OK',
      data: {
        valid: false,
        issues: [
          {
            file_path: path,
            path: 'layer',
            message: '只接受独立的原生 Ossie 文档',
          },
        ],
      },
    });
  });
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  fireEvent.change(screen.getByLabelText('文件路径 1'), { target: { value: path } });
  const source = screen.getAllByLabelText(path)[0];
  fireEvent.change(source, { target: { value: JSON.stringify(doc) } });
  await user.click(screen.getByText('表单'));
  expect(await screen.findByText(/只接受独立/)).toHaveTextContent(path);
  expect(source).toHaveValue(JSON.stringify(doc));
  expect(screen.getByText('保存草稿并送审')).toBeDisabled();
});
