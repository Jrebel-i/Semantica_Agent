// Captured from the S06.4 authenticated warehouse release preview.
import emptyReport from '../test/ossie-empty.json';
import zipResponse from '../test/ossie-zip.json';
import report from '../test/ossie-report.json';
import userEvent from '@testing-library/user-event';
import { act, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project: ProjectItem = {
  storage_backend: 'legacy',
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

it('offers Ossie export only for warehouse projects and disables it after archival', async () => {
  vi.stubGlobal('fetch', async () => Response.json({
    code: 'OK', data: { items: { items: [] }, folders: [] },
  }));
  const { rerender } = render(panel());
  await screen.findByTestId('tab-zone-c-concepts');
  expect(screen.getByRole('button', { name: '导出 Ossie' })).toBeEnabled();
  rerender(panel({ status: 'archived' }));
  expect(screen.getByRole('button', { name: '导出 Ossie' })).toBeDisabled();
  rerender(panel({ type: 'knowledge_only' }));
  expect(screen.queryByRole('button', { name: '导出 Ossie' })).toBeNull();
});

const endpoint = '/api/v1/knowledge/proj_dw/export/ossie';

async function openExport(reply: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', (url: string, init: RequestInit) => {
    if (url.startsWith(endpoint)) return reply(url, init);
    return Response.json({ code: 'OK', data: { items: { items: [] }, folders: [] } });
  });
  const { rerender } = render(panel());
  await user.click(screen.getByRole('button', { name: '导出 Ossie' }));
  return { user, rerender };
}

it('shows a missing release instead of offering a draft download', async () => {
  await openExport(() => Response.json({
    code: 'RELEASE_NOT_FOUND', request_id: 'req_missing', message: '当前项目尚无生效版本',
  }, { status: 404 }));
  expect(await screen.findByRole('alert')).toHaveTextContent('当前项目尚无生效版本');
  expect(screen.queryByRole('button', { name: /下载/ })).toBeNull();
});

const preview = () => Response.json({ code: 'OK', message: 'success', request_id: 'preview', data: report });
const zip = () => new Response(Uint8Array.from(atob(zipResponse.base64), c => c.charCodeAt(0)), {
  headers: { 'Content-Type': 'application/zip' },
});

function interceptDownloads() {
  const downloads: string[] = [];
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = () => 'blob:archive';
    static revokeObjectURL = vi.fn();
  });
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    downloads.push(this.download);
  });
  return downloads;
}

it('previews the released scope and conversion losses, then downloads exactly that release', async () => {
  const requests: string[] = [];
  const downloads = interceptDownloads();
  const { user } = await openExport((url, init) => {
    requests.push(`${init.method} ${url}`);
    return url.endsWith('?preview=true') ? preview() : zip();
  });
  const download = await screen.findByRole('button', { name: '下载 ZIP' });
  const dialog = screen.getByRole('dialog');
  for (const value of [report.release_id, report.b_version, report.c_commit, ...report.scope, report.scope_hash,
    report.validator, report.target_version, '3 个数据集', '14 个字段', '0 个指标', '0 条关系',
    ...report.issues.flatMap(({ ref, reason }) => [ref, reason])]) {
    expect(dialog).toHaveTextContent(value);
  }
  expect(requests).toEqual([`GET ${endpoint}?preview=true`]);
  await user.click(download);
  expect(requests[1]).toBe(`GET ${endpoint}?release_id=${report.release_id}`);
  expect(downloads).toEqual([`ossie-proj_dw-${report.release_id}.zip`]);
});

it('labels an empty release as report only and requires a new preview after a release change', async () => {
  const empty = { ...emptyReport, project_id: project.project_id };
  const { user } = await openExport((url) => url.endsWith('?preview=true')
    ? Response.json({ code: 'OK', data: empty })
    : Response.json({ code: 'RELEASE_CHANGED', message: '生效版本已变更，请重新预览' }, { status: 409 }));
  await user.click(await screen.findByRole('button', { name: '下载报告 ZIP' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('生效版本已变更，请重新预览');
  expect(screen.queryByRole('button', { name: /下载/ })).toBeNull();
  await user.click(screen.getByRole('button', { name: '重试' }));
  expect(await screen.findByRole('button', { name: '下载报告 ZIP' })).toBeEnabled();
});

it('rejects a preview that names a different project', async () => {
  await openExport(() => Response.json({ code: 'OK', data: { ...report, project_id: 'proj_other' } }));
  expect(await screen.findByRole('alert')).toHaveTextContent('预览与当前项目或发布版本不匹配');
  expect(screen.queryByText(report.release_id)).toBeNull();
  expect(screen.queryByRole('button', { name: /下载/ })).toBeNull();
});

it('discards a delayed ZIP after switching projects even if the transport ignores abort', async () => {
  const downloads = interceptDownloads();
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { finish = resolve; });
  const { user, rerender } = await openExport((url) => url.endsWith('?preview=true') ? preview() : pending);
  await user.click(await screen.findByRole('button', { name: '下载 ZIP' }));
  expect(screen.getByText('正在下载归档…')).toBeInTheDocument();
  rerender(panel({ project_id: 'proj_other' }));
  await act(async () => { finish(zip()); });
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(downloads).toEqual([]);
});
