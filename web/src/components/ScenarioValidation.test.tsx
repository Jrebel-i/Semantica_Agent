import userEvent from '@testing-library/user-event';
import { fireEvent, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project: ProjectItem = {
  storage_backend: "legacy",
  project_id: 'proj_dw', name: '航线数仓', type: 'warehouse', status: 'active',
  description: '', dtb_pull_configured: true, b_table_count: 3, members_version: 1,
  git_repo_url: '', neo4j_db: 'sda_proj_dw', milvus_collection: 'sda_proj_dw_chunks',
  created_at_utc: '', updated_at_utc: '', provision_state: { graph_db: 'done', vector_collection: 'done' },
};

function panel(overrides: Partial<ProjectItem> = {}) {
  return <MemoryRouter><ZoneCSemanticsPanel project={{ ...project, ...overrides }} /></MemoryRouter>;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const path = 'scenarios/air/adp.yaml';
const yaml = `layer: scenario
template_version: 1
scenarios:
  - ref: scenario:air__adp
    display_name: 机票 ADP
    description: 机票 ADP 业务的经营分析与效果评估
    document_refs: [{doc_id: air_adp_guide}]
    metric_groups:
      - name: 经营规模
        metrics: [metric:air__adp_gmv]
      - name: 盈利能力
        metrics: [metric:air__adp_profit]
`;
const issue = {
  path: 'scenarios[0].metric_groups[1].metrics[0]',
  code: 'SEMANTIC_UNRESOLVED_REF',
  message: '当前项目和版本中无法解析该引用',
};

it('retains ADP source and reports the precise error, then shows confirmed versions only in that project', async () => {
  const user = userEvent.setup();
  const requests: unknown[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (!url.endsWith('/zone-c/validate')) {
      return Response.json({ code: 'OK', data: { items: { items: [] }, folders: [] } });
    }
    const body = JSON.parse(String(init.body));
    requests.push(body);
    const valid = body.yaml_content === yaml;
    return Response.json({
      code: 'OK',
      data: {
        layer: 'scenario', template_version: 1, valid,
        issues: valid ? [] : [issue],
        document_versions: valid ? { air_adp_guide: 'v_adp_1' } : {},
        normalized_yaml: 'normalized',
      },
    });
  });
  const { rerender } = render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  const source = screen.getByTestId('textarea-draft-yaml');
  const invalid = yaml.replace('adp_profit', 'missing');
  fireEvent.change(screen.getByLabelText('目标路径'), { target: { value: path } });
  fireEvent.change(source, { target: { value: invalid } });
  screen.getByTestId('btn-validate-draft').focus();
  await user.keyboard('{Enter}');
  expect(await screen.findByRole('alert')).toHaveTextContent(issue.path);
  expect(source).toHaveValue(invalid);
  expect(requests).toEqual([expect.objectContaining({ file_path: path, yaml_content: invalid })]);
  fireEvent.change(source, { target: { value: yaml } });
  expect(screen.queryByRole('alert')).toBeNull();
  await user.click(screen.getByTestId('btn-validate-draft'));
  expect(await screen.findByText(/v_adp_1/)).toHaveTextContent('air_adp_guide');
  expect(source).toHaveValue(yaml);
  expect(screen.getByTestId('btn-mode-form')).toBeDisabled();
  expect(screen.getByTestId('btn-save-draft')).toBeDisabled();
  rerender(panel({ project_id: 'proj_other' }));
  expect(screen.queryByText(/v_adp_1/)).toBeNull();
  expect(screen.queryByRole('dialog')).toBeNull();
});
