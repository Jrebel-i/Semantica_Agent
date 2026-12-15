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

it('edits a rule without creating a concept or dropping provenance and exceptions', async () => {
  const user = userEvent.setup();
  const requests: Record<string, unknown>[] = [];
  const rule = { ref: 'rule:air__refund', display_name: '原路退款', description: '按原支付渠道退款',
    concept_refs: ['concept:air__airport'], exceptions: ['联程, 未使用'], scope: '境内航段',
    ai_context: { synonyms: ['原退', '退款, 原渠道'] },
    overrides: { target_ref: 'rule:air__refund', base_sha256: 'a'.repeat(64) } };
  const doc = { layer: 'ontology', template_version: 3, rules: [rule] };
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (!url.endsWith('/zone-c/validate')) return Response.json({ code: 'OK', data: { items: { items: [] }, folders: [] } });
    requests.push(JSON.parse(String(init.body)));
    return Response.json({ code: 'OK', data: { valid: true, issues: [], structured_doc: doc, normalized_yaml: 'ok' } });
  });
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  fireEvent.change(screen.getByLabelText('目标路径'), { target: { value: 'overrides/air.yaml' } });
  await user.click(screen.getByTestId('btn-mode-form'));
  const description = await screen.findByLabelText('规则说明');
  fireEvent.change(description, { target: { value: '退回原账户' } });
  await user.click(screen.getByTestId('btn-mode-yaml'));
  expect(requests.at(-1)?.structured_doc).toEqual({ ...doc, rules: [{ ...rule, description: '退回原账户' }] });
});

it.each([
  {
    path: 'mappings/air.mapping.yaml', label: '筛选谓词', value: "os_type = 'android'",
    doc: { layer: 'mapping', template_version: 1,
      concept_mappings: [{ ref: 'binding:air__arrival', concept_ref: 'concept:air__airport', dataset: 'sales', field: 'arrival', role_alias: 'arrival' }],
      segments: [{ ref: 'segment:air__android', display_name: '安卓', dataset: 'sales', filter_predicate: "os_type = 'android'" }] },
  },
  {
    path: 'semantic/air.yaml', label: '分组角色 · concept:air__airport', value: 'arrival',
    doc: { layer: 'semantic', template_version: 2, metrics: [{ ref: 'metric:air__amount',
      display_name: '票款', description: '金额', origin: 'manual', approval_policy: 'manual_required',
      scope: 'dataset', dataset: 'sales', expression: { sql: 'SUM(amount)' }, unit: '元',
      required_filters: ["os_type IN ('android', 'ios')"], supported_dimensions: ['concept:air__airport'],
      dimension_roles: { 'concept:air__airport': 'arrival' } }] },
  },
])('preserves $path on round trip and keeps errors in the editor', async ({ path, label, value, doc }) => {
  const user = userEvent.setup();
  let body: Record<string, unknown> = {};
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (!url.endsWith('/zone-c/validate')) return Response.json({ code: 'OK', data: { items: { items: [] }, folders: [] } });
    body = JSON.parse(String(init.body));
    if (body.structured_doc) return Response.json({ code: 'OK', data: { valid: false, issues: [{ code: 'SEMANTIC_INVALID_ROLE', path: label, message: '冲突' }] } });
    return Response.json({ code: 'OK', data: { valid: true, issues: [], structured_doc: doc, normalized_yaml: 'ok' } });
  });
  render(panel());
  await user.click(screen.getByTestId('btn-open-zone-c-editor'));
  fireEvent.change(screen.getByLabelText('目标路径'), { target: { value: path } });
  await user.click(screen.getByTestId('btn-mode-form'));
  expect(await screen.findByLabelText(label)).toHaveValue(value);
  await user.click(screen.getByTestId('btn-mode-yaml'));
  expect(await screen.findByRole('alert')).toHaveTextContent('冲突');
  expect(screen.getByLabelText(label)).toHaveValue(value);
  expect(body.structured_doc).toEqual(doc);
});
