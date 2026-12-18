// Captured from authenticated S17.11 releases in test_ossie_export.py.
import empty from '../test/ossie-empty.json';
import mapping from '../test/ossie-mapping.json';
import bundle from '../test/ossie-report.json';
import { webcrypto } from 'node:crypto';
import userEvent from '@testing-library/user-event';
import { act, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import { ZoneCOssieExport } from './ZoneCOssieExport';
import { ZoneCSemanticsPanel } from './ZoneCSemanticsPanel';

const project: ProjectItem = {
  storage_backend: 'postgresql',
  project_id: 'proj_dw', name: '航线数仓', type: 'warehouse', status: 'active',
  description: '', dtb_pull_configured: true, b_table_count: 3, members_version: 1,
  git_repo_url: '',
  created_at_utc: '', updated_at_utc: '', provision_state: { postgresql: 'done' },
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
  const user = userEvent.setup();
  await screen.findByTestId('tab-zone-c-ontology');
  await user.click(screen.getByLabelText('更多操作'));
  expect(screen.getByRole('button', { name: '导出 Ossie' })).toBeEnabled();
  rerender(panel({ status: 'archived' }));
  await user.click(screen.getByLabelText('更多操作'));
  expect(screen.getByRole('button', { name: '导出 Ossie' })).toBeDisabled();
  rerender(panel({ type: 'knowledge_only' }));
  await user.click(screen.getByLabelText('更多操作'));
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
  await user.click(screen.getByLabelText('更多操作'));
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

const { report } = bundle;
type Fixture = typeof bundle | typeof mapping | typeof empty;
const preview = (fixture: Fixture = bundle) => Response.json({ code: 'OK', message: 'success', request_id: 'preview', data: fixture.report }, {
  headers: { 'X-Archive-SHA256': fixture.digest },
});
function zip(fixture: Fixture = bundle, corrupt = false) {
  const bytes = Uint8Array.from(atob(fixture.base64), c => c.charCodeAt(0));
  if (corrupt) bytes[10] ^= 1;
  return new Response(bytes, { headers: { 'Content-Type': 'application/zip', 'X-Archive-SHA256': fixture.digest } });
}

function interceptDownloads() {
  vi.stubGlobal('crypto', webcrypto);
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
    return url.includes('preview=true') ? preview() : zip();
  });
  const download = await screen.findByRole('button', { name: '下载 ZIP' });
  const dialog = screen.getByRole('dialog');
  for (const value of [report.release_id, report.b_version, report.c_commit, ...report.scope, report.scope_hash,
    report.validator, report.target_version, '1 个数据集', '4 个字段', '4 个指标', '0 条关联',
    ...report.files.flatMap(({ file_path, sha256 }) => [file_path, sha256]),
    ...report.unattached_topics.flatMap(({ ref, display_name, file_path }) => [ref, display_name, file_path])]) {
    expect(dialog).toHaveTextContent(value);
  }
  expect(requests).toEqual([`GET ${endpoint}?preview=true&scope=bundle`]);
  expect(dialog).toHaveTextContent('不含 C 区知识专题正文');
  expect(dialog).toHaveTextContent('依赖范围');
  await user.click(download);
  expect(requests[1]).toBe(`GET ${endpoint}?release_id=${report.release_id}&scope=bundle&expected_sha256=${bundle.digest}&active_only=true`);
  await screen.findByRole('button', { name: '导出 Ossie' });
  expect(downloads).toEqual([`ossie-proj_dw-${report.release_id}-bundle.zip`]);
});

it('rejects R1 when R2 becomes active between preview and ZIP and refreshes on retry', async () => {
  const downloads=interceptDownloads();
  const urls:string[]=[];
  const {user}=await openExport(url=>{
    urls.push(url);
    if (url.includes('preview=true')) return urls.length===1 ? preview() : preview(empty);
    return Response.json({code:'RELEASE_CHANGED',message:'生效版本已变更'},{status:409});
  });
  await user.click(await screen.findByRole('button',{name:'下载 ZIP'}));
  expect(await screen.findByRole('alert')).toHaveTextContent('请刷新并重新预览');
  expect(Object.fromEntries(new URL(urls[1],location.origin).searchParams)).toMatchObject({release_id:report.release_id,active_only:'true'});
  expect(downloads).toEqual([]);
  await user.click(screen.getByText('重试'));
  expect(await screen.findByText(empty.report.release_id)).toBeVisible();
});

it('labels an empty release as report only and requires a new preview after a release change', async () => {
  const { user } = await openExport((url) => url.includes('preview=true')
    ? preview(empty)
    : Response.json({ code: 'EXPORT_CHANGED', message: '导出内容已变更，请重新预览' }, { status: 409 }));
  await user.click(await screen.findByRole('button', { name: '下载报告 ZIP' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('导出内容已变更，请重新预览');
  expect(screen.queryByRole('button', { name: /下载/ })).toBeNull();
  await user.click(screen.getByRole('button', { name: '重试' }));
  expect(await screen.findByRole('button', { name: '下载报告 ZIP' })).toBeEnabled();
});

it('pins the requested history and shows every mapping and metric loss before downloading', async () => {
  const downloads = interceptDownloads();
  const urls: string[] = [];
  const { user } = await openExport(url => {
    urls.push(url);
    if (!url.includes('preview=true')) return zip(mapping);
    return url.includes('scope=mapping') ? preview(mapping) : preview();
  });
  await screen.findByRole('button', { name: '下载 ZIP' });
  await user.selectOptions(screen.getByLabelText('导出范围'), 'mapping');
  expect(screen.queryByRole('button', { name: /下载/ })).toBeNull();
  const id = mapping.report.release_id;
  await user.type(screen.getByLabelText('发布 ID'), `${id}{Enter}`);
  const download = await screen.findByRole('button', { name: '下载 ZIP' });
  expect(urls[1]).toBe(`${endpoint}?preview=true&scope=mapping&release_id=${id}`);
  const dialog = screen.getByRole('dialog');
  expect(dialog).toHaveTextContent(mapping.report.scope_description);
  for (const issue of mapping.report.issues) {
    expect(dialog).toHaveTextContent(issue.ref);
    expect(dialog).toHaveTextContent(issue.reason);
  }
  await user.click(download);
  expect(urls[2]).toBe(`${endpoint}?release_id=${id}&scope=mapping&expected_sha256=${mapping.digest}&active_only=true`);
  expect(downloads).toEqual([`ossie-proj_dw-${id}-mapping.zip`]);
});

it.each(['checksum', 'bytes'])('blocks a changed archive %s and allows keyboard dismissal', async mode => {
  const downloads = interceptDownloads();
  const { user } = await openExport(url => url.includes('preview=true') ? preview() : mode === 'bytes' ? zip(bundle, true) : zip(mapping));
  await user.click(await screen.findByRole('button', { name: '下载 ZIP' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('下载文件与预览不一致');
  expect(downloads).toEqual([]);
  await user.keyboard('{Escape}');
  expect(screen.queryByRole('dialog')).toBeNull();
});

it('rejects a preview that names a different project', async () => {
  await openExport(() => preview({ ...bundle, report: { ...report, project_id: 'proj_other' } }));
  expect(await screen.findByRole('alert')).toHaveTextContent('预览与当前项目或发布版本不匹配');
  expect(screen.queryByText(report.release_id)).toBeNull();
  expect(screen.queryByRole('button', { name: /下载/ })).toBeNull();
});

it('discards a delayed ZIP after switching projects even if the transport ignores abort', async () => {
  const downloads = interceptDownloads();
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { finish = resolve; });
  const { user, rerender } = await openExport((url) => url.includes('preview=true') ? preview() : pending);
  await user.click(await screen.findByRole('button', { name: '下载 ZIP' }));
  expect(screen.getByText('正在下载归档…')).toBeInTheDocument();
  rerender(panel({ project_id: 'proj_other' }));
  await act(async () => { finish(zip()); });
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(downloads).toEqual([]);
});

it.each([401, 403])('routes non-JSON %s during download to auth/permission handling instead of checksum mismatch', async (status) => {
  const onUnauthorized = vi.fn();
  const user = userEvent.setup();
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.includes('preview=true')) return preview();
    return new Response('gateway denied', { status, headers: { 'Content-Type': 'text/plain' } });
  }));
  render(<ZoneCOssieExport disabled={false} projectId="proj_dw" onUnauthorized={onUnauthorized} />);
  await user.click(screen.getByRole('button', { name: '导出 Ossie' }));
  await user.click(await screen.findByRole('button', { name: '下载 ZIP' }));
  const alert = await screen.findByRole('alert');
  expect(alert).not.toHaveTextContent('下载文件与预览不一致');
  if (status === 401) {
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  } else {
    expect(onUnauthorized).not.toHaveBeenCalled();
  }
});
