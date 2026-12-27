import { catalogWarehouse } from '../test/projectFixtures';
import userEvent from '@testing-library/user-event';
import { fireEvent, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import { sameScenarioContext, withEntries } from './ScenarioForm';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project = catalogWarehouse();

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
it('allows only the selected scenario to change in a validated ontology', () => {
  const entry = {ref:'scenario:air__adp',display_name:'机票',description:'经营'};
  const sibling = {...entry,ref:'scenario:air__orders'};
  const base = withEntries({name:'air'},[entry,sibling]);
  for (const selected of [0, 1]) {
    for (let mask = 0; mask < 4; mask++) {
      const next = [entry, sibling].map((row, i) => mask & (1 << i) ? { ...row, description: '支付' } : row);
      const changedSibling = Boolean(mask & (1 << (1 - selected)));
      expect(sameScenarioContext(base, withEntries(base, next), selected)).toBe(!changedSibling);
    }
    expect(sameScenarioContext(base,{...base,name:'changed'},selected)).toBe(false);
  }
});

it('keeps rejected scenario YAML in the editor and clears it on project change', async () => {
  const user = userEvent.setup();
  const requests: unknown[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (!url.endsWith('/zone-c/validate-batch')) {
      return Response.json({ code: 'OK', data: { items: { items: [] }, folders: [] } });
    }
    requests.push(JSON.parse(String(init.body)));
    return Response.json({
      code: 'OK',
      data: {
        valid: false,
        issues: [
          {
            file_path: path,
            path: 'files[0].file_path',
            code: 'SEMANTIC_INVALID_PATH',
            message: '只支持原生本体、语义模型或独立映射路径',
          },
        ],
      },
    });
  });
  const { rerender } = render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  fireEvent.change(screen.getByLabelText('文件路径 1'), { target: { value: path } });
  const source = screen.getByLabelText(path);
  fireEvent.change(source, { target: { value: yaml } });
  screen.getByText('预览校验').focus();
  await user.keyboard('{Enter}');
  expect(await screen.findByText(/files\[0\].file_path/)).toHaveTextContent(path);
  await user.click(screen.getByRole('button', { name: /定位.*files\[0\].file_path/ }));
  expect(screen.getByLabelText('文件路径 1')).toHaveFocus();
  expect(source).toHaveValue(yaml);
  expect(requests).toMatchObject([{ files: [{ file_path: path, yaml_content: yaml }, {}, {}] }]);
  expect(screen.getByText('保存草稿并送审')).toBeDisabled();
  rerender(panel({ project_id: 'proj_other' }));
  expect(screen.queryByRole('dialog')).toBeNull();
});
