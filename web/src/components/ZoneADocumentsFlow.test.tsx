import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { ZoneADocumentsPanel } from './ZoneADocumentsPanel';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
import type { ProjectItem } from '../lib/projectsApi';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function versionAndReady(url: string) {
  if (url.includes('/api/v1/system/version')) {
    return jsonResponse({
      code: 'OK',
      message: 'success',
      request_id: 'req_ver',
      data: {
        app_version: '0.1.0',
        git_sha: 'abc1234',
        build_id: '0.1.0+abc1234',
        migration_head: '0009_zone_a_documents',
        web_build: null,
        build_aligned: true,
        alignment_status: 'aligned',
        alignment_reason: 'ok',
        server_time_utc: '2026-12-14T00:00:00Z',
      },
    });
  }
  return jsonResponse({
    code: 'OK',
    message: 'ready',
    request_id: 'req_ready',
    data: {
      status: 'ready',
      ready: true,
      checks: { database: 'ok', migrations: 'ok' },
      migration_head: '0009_zone_a_documents',
      expected_migration_head: '0009_zone_a_documents',
      detail: 'ready',
      checked_at_utc: '2026-12-14T00:00:00Z',
    },
  });
}

describe('Zone A Documents multi-folder tree, search, upload, version reader, and switch reset', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'jwt_docs_user');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([720, 721])('opens only the first document above 720px and respects back at %i', async width => {
    vi.stubGlobal('innerWidth', width);
    const project = { project_id: 'kb', name: '业务', status: 'active', type: 'knowledge_only' } as ProjectItem;
    const doc = { project_id: 'kb', doc_id: 'd', folder_path: '规则', filename: '订单.md', migration_status: 'pending' };
    const version = { version_id: 'v', version_number: 1, content_sha256: 'hash', migration_status: 'pending' };
    const reads: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      const ok = (data: unknown) => jsonResponse({code:'OK',message:'ok',request_id:'r',data});
      if (url.includes('/tree?')) return ok({project_id:'kb',folders:[],items:[doc,{...doc,doc_id:'other',filename:'规则.md'}],status_counts:{all:2},total_pages:1});
      reads.push(url.split('/').at(-1)!);
      return ok({...doc,active_version:version,versions:[version],sections:[],lines:[{line_no:1,text:'订单范围'}],mentions:[],verification_diffs:[]});
    });
    render(<ZoneADocumentsPanel project={project}/>);
    const row = await screen.findByTestId('open-doc-d');
    if (width === 720) {
      expect(reads).toEqual([]);
      await userEvent.click(row);
    }
    expect(await screen.findByText('订单范围')).toBeVisible();
    expect(reads).toEqual(['d']);
    if (width === 720) {
      await userEvent.click(screen.getByTestId('btn-mobile-back-to-list'));
      await waitFor(() => expect(row).toHaveFocus());
      expect(screen.queryByTestId('btn-mobile-back-to-list')).toBeNull();
      expect(reads).toEqual(['d']);
    }
  });

  it.each([true,false])('冻结请求迟到时按最新搜索刷新目录，清空搜索=%s',async clear=>{
    const user=userEvent.setup();
    const queries:string[]=[];
    const project={project_id:'kb',name:'业务',status:'active',type:'knowledge_only'} as ProjectItem;
    const doc={project_id:'kb',doc_id:'d',folder_path:'规则',filename:'订单.md',migration_status:'pending'};
    const version={version_id:'v',version_number:1,content_sha256:'hash',migration_status:'pending'};
    let finish!:(value:Response)=>void;
    const ok=(data:unknown)=>jsonResponse({code:'OK',message:'ok',request_id:'r',data});
    vi.stubGlobal('fetch',async(url:string)=>{
      if(url.endsWith('/flags')) return new Promise<Response>(resolve=>{finish=resolve;});
      if(url.includes('/tree?')){
        const search=new URL(url,'https://local.test').searchParams.get('search') || '';
        queries.push(search);
        return ok({project_id:'kb',folders:[],items:search==='其他'?[]:[doc],status_counts:{all:1},total_pages:1});
      }
      return ok({...doc,active_version:version,versions:[version],sections:[],lines:[],mentions:[],verification_diffs:[]});
    });
    render(<ZoneADocumentsPanel project={project}/>);
    const search=screen.getByTestId('zone-a-search-input');
    if(clear) await user.type(search,'订单');
    await user.click(await screen.findByTestId('open-doc-d'));
    await user.click(await screen.findByTestId('btn-toggle-frozen'));
    await user.click(screen.getByTestId('btn-mobile-back-to-list'));
    if(clear) await user.click(screen.getByText('清空搜索'));
    else await user.type(search,'其他');
    const count=queries.length;
    finish(ok({...doc,is_frozen:true}));
    await waitFor(()=>expect(queries.length).toBeGreaterThan(count));
    expect(queries.at(-1)).toBe(clear?'':'其他');
    expect(search).toHaveValue(clear?'':'其他');
    expect(!!screen.queryByTestId('open-doc-d')).toBe(clear);
  });

  it('expands search matches and restores folders on clear, uploads under selected folder, locates doc, and clears checkboxes on project switch', async () => {
    const user = userEvent.setup();
    let missing = false;
    let latestReturned = false;
    const ranges: string[] = [];
    const kbProj: ProjectItem = {
      storage_backend: 'postgresql',
      project_id: 'proj_kb',
      name: '纯知识甲',
      description: '',
      type: 'knowledge_only',
      default_dialect: null,
      git_repo_url: '',
      dtb_pull_configured: false,
      status: 'active',
      provision_state: { postgresql: 'done' },
      last_error: null,
      git_head: null,
      b_table_count: 0,
      members_version: 1,
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
      archived_at_utc: null,
    };
    const dwProj: ProjectItem = {
      ...kbProj,
      project_id: 'proj_dw',
      name: '数仓乙',
      type: 'warehouse',
      default_dialect: 'Doris',
    };

    let uploadedDocCreated = false;
    window.history.pushState({}, '', '/p/proj_kb/knowledge/documents');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || 'GET').toUpperCase();

        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_sess',
              data: {
                session_id: 'sess_docs',
                expires_at_utc: '2026-12-14T20:00:00Z',
                user: {
                  user_id: 'usr_maint',
                  username: 'maint-1',
                  display_name: '知识维护者',
                  auth_method: 'password',
                  status: 'active',
                  role_id: 'admin',
                  role_name: '平台管理员',
                  permissions: ['ask:chat', 'personal:workspace', 'knowledge:assets', 'admin:platform'],
                },
                authorized_projects: [
                  { project_id: 'proj_kb', name: '纯知识甲', effective_permissions: ['knowledge:assets', 'admin:platform'] },
                  { project_id: 'proj_dw', name: '数仓乙', effective_permissions: ['knowledge:assets', 'admin:platform'] },
                ],
                credential_status: {
                  litellm_sk_bound: false,
                  litellm_sk_masked: null,
                  litellm_base_url: null,
                  dtb_dev_key_bound: false,
                  dtb_dev_key_masked: null,
                },
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_projs',
              data: { items: [kbProj, dwProj], total: 2 },
            }),
          );
        }
        if (url.includes('/api/v1/projects/proj_dw/warehouse-overview')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_wo',
              data: {
                project_id: 'proj_dw',
                default_dialect: 'Doris',
                storage_backend: 'postgresql',
                dtb_pull_configured: false,
                b_table_count: 0,
                git_head: null,
              },
            }),
          );
        }
        if (url.includes('/api/v1/knowledge/proj_kb/zone-a/tree')) {
          const parsed = new URL(url, 'http://localhost');
          const search = parsed.searchParams.get('search') || '';
          const folderFilter = parsed.searchParams.get('folder_path') || '';
          const baseItems = [
            {
              doc_id: 'doc_1',
              project_id: 'proj_kb',
              folder_path: 'air/rules',
              filename: 'spec.md',
              title: '出票规范',
              file_format: 'markdown',
              latest_version_id: 'ver_1',
              latest_version_number: 1,
              published_version_id: null,
              migration_status: 'pending',
              is_deprecated: false,
              is_frozen: false,
              latest_task_id: 'tsk_1',
              updated_at_utc: '2026-12-14T00:00:00Z',
            },
            {
              doc_id: 'doc_2',
              project_id: 'proj_kb',
              folder_path: 'air/archive',
              filename: 'spec.md',
              title: '历史归档规范',
              file_format: 'markdown',
              latest_version_id: 'ver_2',
              latest_version_number: 1,
              published_version_id: null,
              migration_status: 'pending',
              is_deprecated: false,
              is_frozen: false,
              latest_task_id: 'tsk_2',
              updated_at_utc: '2026-12-14T00:00:00Z',
            },
          ];
          if (uploadedDocCreated) {
            baseItems.unshift({
              doc_id: 'doc_new',
              project_id: 'proj_kb',
              folder_path: 'air/empty',
              filename: 'new_guide.md',
              title: '新导入指南',
              file_format: 'markdown',
              latest_version_id: 'ver_new_2',
              latest_version_number: 2,
              published_version_id: null,
              migration_status: 'pending',
              is_deprecated: false,
              is_frozen: false,
              latest_task_id: 'tsk_new',
              updated_at_utc: '2026-12-14T00:05:00Z',
            });
          }
          const filtered = baseItems.filter((item) => {
            if (folderFilter && item.folder_path !== folderFilter) {
              return false;
            }
            if (search && !item.title.includes(search) && !item.filename.includes(search)) {
              return false;
            }
            return true;
          });
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_tree_kb',
              data: {
                project_id: 'proj_kb',
                project_type: 'knowledge_only',
                folders: [
                  {
                    path: 'air',
                    name: 'air',
                    doc_count: baseItems.length,
                    matching_count: filtered.length,
                    children: [
                      {
                        path: 'air/rules',
                        name: 'rules',
                        doc_count: 1,
                        matching_count: filtered.filter((i) => i.folder_path === 'air/rules').length,
                        children: [],
                      },
                      {path:'air/empty',name:'empty',doc_count:uploadedDocCreated?1:0,matching_count:0,children:[]},
                      {
                        path: 'air/archive',
                        name: 'archive',
                        doc_count: 1,
                        matching_count: filtered.filter((i) => i.folder_path === 'air/archive').length,
                        children: [],
                      },
                    ],
                  },
                ],
                status_counts: { all: baseItems.length, synced: 0, migrating: 0, verify_warning: 0, pending: baseItems.length, failed: 0 },
                items: filtered,
                page: 1,
                page_size: 6,
                total: filtered.length,
                total_pages: 1,
              },
            }),
          );
        }
        if (url.includes('/api/v1/knowledge/proj_dw/zone-a/tree')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_tree_dw',
              data: {
                project_id: 'proj_dw',
                project_type: 'warehouse',
                folders: [],
                status_counts: { all: 0, synced: 0, migrating: 0, verify_warning: 0, pending: 0, failed: 0 },
                items: [],
                page: 1,
                page_size: 6,
                total: 0,
                total_pages: 0,
              },
            }),
          );
        }
        if (url.includes('/api/v1/knowledge/proj_kb/zone-a/documents') && method === 'POST') {
          expect((init?.body as FormData).get('folder_path')).toBe('air/empty');
          uploadedDocCreated = true;
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'processed',
              request_id: 'req_upload_ok',
              data: {
                project_id: 'proj_kb',
                folder_path: 'air/empty',
                accepted_count: 1,
                duplicate_count: 0,
                failed_count: 1,
                items: [
                  {
                    filename: 'new_guide.md',
                    folder_path: 'air/empty',
                    outcome: 'accepted',
                    doc_id: 'doc_new',
                    version_id: 'ver_new_2',
                    version_number: 2,
                    task_id: 'tsk_new',
                    job_id: 'job_new',
                    content_sha256: 'abc123',
                    error_code: null,
                    message: 'Imported version v2',
                  },
                  {
                    filename: 'scanned.pdf',
                    folder_path: 'air/empty',
                    outcome: 'failed',
                    doc_id: null,
                    version_id: null,
                    version_number: null,
                    task_id: null,
                    job_id: null,
                    content_sha256: null,
                    error_code: 'DOC_NO_READABLE_TEXT',
                    message: 'PDF contains no readable text',
                  },
                ],
              },
            }),
          );
        }
        if (url.includes('/api/v1/knowledge/proj_kb/zone-a/documents/doc_new')) {
          const isV1 = url.includes('version_id=ver_new_1') && !latestReturned;
          if (isV1 && missing) {
            return Promise.resolve(jsonResponse({ code: 'DOC_VERSION_NOT_FOUND', message: 'not found', request_id: 'r1' }, 404));
          }
          ranges.push(url.split('?')[1]);
          const sec1Highlighted = url.includes('section_id=sec_2');
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_doc_new',
              data: {
                doc_id: 'doc_new',
                project_id: 'proj_kb',
                folder_path: 'air/empty',
                filename: 'new_guide.md',
                title: isV1 ? '新导入指南 v1' : '新导入指南 v2',
                file_format: 'markdown',
                is_deprecated: false,
                is_frozen: false,
                active_version: {
                  version_id: isV1 ? 'ver_new_1' : 'ver_new_2',
                  version_number: isV1 ? 1 : 2,
                  content_sha256: isV1 ? '1111aaaa' : '2222bbbb',
                  file_format: 'markdown',
                  file_size_bytes: 120,
                  parser_version: 'zone_a_parser_v1',
                  migration_status: 'pending',
                  created_at_utc: '2026-12-14T00:00:00Z',
                },
                versions: [
                  {
                    version_id: 'ver_new_2',
                    version_number: 2,
                    content_sha256: '2222bbbb',
                    file_format: 'markdown',
                    file_size_bytes: 120,
                    parser_version: 'zone_a_parser_v1',
                    migration_status: 'pending',
                    created_at_utc: '2026-12-14T00:05:00Z',
                  },
                  {
                    version_id: 'ver_new_1',
                    version_number: 1,
                    content_sha256: '1111aaaa',
                    file_format: 'markdown',
                    file_size_bytes: 100,
                    parser_version: 'zone_a_parser_v1',
                    migration_status: 'synced',
                    created_at_utc: '2026-12-14T00:00:00Z',
                  },
                ],
                sections: [
                  { section_id: 'sec_1', title: '概览', level: 1, start_line: 1, end_line: 1, page_number: null, paragraph_index: null, occurrence: 1 },
                  { section_id: 'sec_2', title: '核心规则', level: 2, start_line: 2, end_line: 2, page_number: null, paragraph_index: null, occurrence: 1 },
                ],
                lines: [
                  { line_no: 1, text: isV1 ? '# 新导入指南 v1' : '# 新导入指南 v2', section_id: 'sec_1', page_number: null, paragraph_index: null },
                  { line_no: 2, text: '## 核心规则正文内容', section_id: 'sec_2', page_number: null, paragraph_index: null },
                ],
                mentions: [{ mention_id: 'men_1', normalized_term: '指南', start_line: 1, end_line: 2 }],
                highlighted_range: sec1Highlighted ? { start_line: 2, end_line: 2, section_id: 'sec_2' } : null,
                editable: false,
              },
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    // 1. Two identically named files in distinct directories are both shown distinctly.
    await waitFor(() => {
      expect(screen.getByTestId('doc-row-doc_1')).toHaveTextContent('air/rules');
    });
    expect(screen.getByRole('checkbox',{name:'勾选 air/rules/spec.md'})).toBeVisible();
    expect(screen.getByRole('checkbox',{name:'勾选 air/archive/spec.md'})).toBeVisible();

    const status = screen.getByRole('combobox', {name:'核验与迁移状态'});
    await user.selectOptions(status, 'pending');
    expect(status).toHaveValue('pending');
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes('status=pending'))).toBe(true);
    await user.selectOptions(status, 'ALL');

    // Small tree auto-expands folders with documents on initial load; collapsing `air` hides
    // both its subfolders and nested files. Searching expands matches and clearing restores
    // the pre-search collapsed state.
    expect(screen.getByTestId('select-folder-air/rules')).toBeVisible();
    await user.click(screen.getByTestId('toggle-folder-air'));
    expect(screen.queryByTestId('select-folder-air/rules')).not.toBeInTheDocument();
    expect(screen.queryByTestId('doc-row-doc_1')).not.toBeInTheDocument();
    await user.type(screen.getByTestId('zone-a-search-input'), '归档');
    await waitFor(() => {
      expect(screen.getByTestId('select-folder-air/archive')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('select-folder-air/rules')).not.toBeInTheDocument();
    await user.clear(screen.getByTestId('zone-a-search-input'));
    await waitFor(() => {
      expect(screen.queryByTestId('select-folder-air/archive')).not.toBeInTheDocument();
    });

    // Verify both individual folder toggle and expand-all action.
    await user.click(screen.getByTestId('toggle-folder-air'));
    expect(screen.getByTestId('select-folder-air/rules')).toBeVisible();
    await user.click(screen.getByTestId('toggle-folder-air'));
    expect(screen.queryByTestId('select-folder-air/rules')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', {name:'展开全部'}));
    expect(screen.getByTestId('select-folder-air/rules')).toBeVisible();
    expect(screen.getByTestId('select-folder-air/empty')).toBeVisible();
    expect(screen.getByRole('button', { name: '上传至此目录' })).toBeVisible();
    await user.click(screen.getByTestId('select-folder-air/empty'));
    await user.click(screen.getByTestId('btn-open-upload-docs'));
    expect(screen.getByTestId('input-upload-folder-path')).toHaveValue('air/empty');
    await user.keyboard('{Escape}');
    await user.type(screen.getByTestId('zone-a-search-input'),'归档');
    await user.click(await screen.findByRole('checkbox',{name:'勾选 air/archive/spec.md'}));
    await user.click(screen.getByRole('button',{name:'清空搜索'}));
    expect(screen.getByTestId('select-folder-air/empty')).toHaveAttribute('aria-pressed','true');
    expect(screen.getByTestId('zone-a-search-input')).toHaveFocus();
    await user.click(screen.getByText('清空勾选'));
    await user.click(screen.getByTestId('btn-open-upload-docs'));
    expect(screen.getByTestId('input-upload-folder-path')).toHaveValue('air/empty');

    const mdFile = new File(['# Guide'], 'new_guide.md', { type: 'text/markdown' });
    const pdfFile = new File(['%PDF-1.4'], 'scanned.pdf', { type: 'application/pdf' });
    await user.upload(screen.getByTestId('input-zone-a-files'), [mdFile, pdfFile]);
    await user.click(screen.getByTestId('btn-submit-upload-docs'));

    await waitFor(() => {
      expect(screen.getByTestId('upload-result-scanned.pdf')).toHaveTextContent('DOC_NO_READABLE_TEXT');
    });
    expect(screen.getByTestId('upload-result-new_guide.md')).toHaveTextContent('accepted');

    // Auto-located document reader displays v2, allows section highlight & historical v1 switch.
    await waitFor(() => {
      expect(screen.getByTestId('select-doc-version')).toHaveValue('ver_new_2');
    });
    await user.click(screen.getByTestId('btn-section-sec_2'));
    await waitFor(() => {
      expect(screen.getByTestId('doc-line-2')).toHaveAttribute('data-highlighted', 'true');
    });
    await user.selectOptions(screen.getByTestId('select-doc-version'), 'ver_new_1');
    await waitFor(() => {
      expect(screen.getByTestId('doc-line-1')).toHaveTextContent('v1');
    });

    await user.click(screen.getByTestId('tab-doc-candidates'));
    await user.click(screen.getByTestId('btn-jump-mention-men_1'));
    expect(await screen.findByTestId('doc-line-2')).toHaveAttribute('data-highlighted', 'true');
    expect(screen.getByTestId('doc-line-1')).toHaveTextContent('v1');
    missing = true;
    await user.click(screen.getByTestId('btn-section-sec_2'));
    expect(await screen.findByTestId('state-error')).toHaveTextContent('历史证据不可用');
    expect(screen.queryByTestId('doc-line-1')).toBeNull();
    expect(ranges.map((query) => Object.fromEntries(new URLSearchParams(query)))).toContainEqual({
      version_id: 'ver_new_1', start_line: '1', end_line: '2',
    });
    latestReturned = true;
    await user.click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByTestId('state-error')).toHaveTextContent('DOC_VERSION_MISMATCH');
    expect(screen.queryByTestId('doc-line-1')).toBeNull();
    expect(new URLSearchParams(ranges.at(-1)).get('version_id')).toBe('ver_new_1');

    await user.keyboard('{Escape}');
    await user.click(screen.getByTestId('btn-mobile-back-to-list'));
    const open = screen.getByTestId('open-doc-doc_new');
    await user.click(open);
    expect(screen.getByTestId('btn-mobile-back-to-list')).toHaveFocus();
    await user.keyboard('{Enter}');
    await waitFor(()=>expect(open).toHaveFocus());
    // 3. Check document box then switch project -> selection is cleared cleanly!
    await user.click(screen.getByTestId('checkbox-doc-doc_new'));
    expect(screen.getByTestId('zone-a-selected-bar')).toHaveTextContent('已勾选 1 篇');

    await user.click(screen.getByTestId('header-project-context'));
    await user.click(screen.getByTestId('project-option-proj_dw'));
    await waitFor(() => {
      expect(screen.queryByTestId('zone-a-selected-bar')).not.toBeInTheDocument();
    });
  }, 20_000);

  it('nests deep 5-level folders inline without repeating paths and lazily paginates >50-doc sibling folders', async () => {
    const user = userEvent.setup();
    const project = {
      project_id: 'proj_big',
      name: '机票数仓大库',
      status: 'active',
      type: 'warehouse',
    } as ProjectItem;
    const deepPath = 'business-scenarios/air/operating-analysis/profitability/order-profit-components';
    const deepDocs = [
      {
        doc_id: 'doc_ndc',
        project_id: 'proj_big',
        folder_path: deepPath,
        filename: 'NDC航段奖励.md',
        title: 'NDC航段奖励',
        file_format: 'markdown',
        latest_version_id: 'v_ndc',
        latest_version_number: 1,
        published_version_id: null,
        migration_status: 'verify_warning',
        is_deprecated: false,
        is_frozen: false,
        latest_task_id: null,
        updated_at_utc: '2026-12-21T00:00:00Z',
      },
      {
        doc_id: 'doc_vcc',
        project_id: 'proj_big',
        folder_path: deepPath,
        filename: 'VCC后返.md',
        title: 'VCC后返',
        file_format: 'markdown',
        latest_version_id: 'v_vcc',
        latest_version_number: 1,
        published_version_id: null,
        migration_status: 'synced',
        is_deprecated: false,
        is_frozen: false,
        latest_task_id: null,
        updated_at_utc: '2026-12-21T00:00:00Z',
      },
    ];
    const metricPage1 = [
      {
        ...deepDocs[0],
        doc_id: 'doc_m1',
        folder_path: 'metric-semantics',
        filename: '机票GMV口径.md',
        title: '机票GMV口径',
        migration_status: 'pending',
      },
    ];
    const metricPage2 = [
      {
        ...deepDocs[0],
        doc_id: 'doc_m51',
        folder_path: 'metric-semantics',
        filename: '航司结算毛利.md',
        title: '航司结算毛利',
        migration_status: 'synced',
      },
    ];
    const treeFolders = [
      {
        path: 'business-scenarios',
        name: 'business-scenarios',
        doc_count: 2,
        matching_count: 2,
        children: [
          {
            path: 'business-scenarios/air',
            name: 'air',
            doc_count: 2,
            matching_count: 2,
            children: [
              {
                path: 'business-scenarios/air/operating-analysis',
                name: 'operating-analysis',
                doc_count: 2,
                matching_count: 2,
                children: [
                  {
                    path: 'business-scenarios/air/operating-analysis/profitability',
                    name: 'profitability',
                    doc_count: 2,
                    matching_count: 2,
                    children: [
                      {
                        path: deepPath,
                        name: 'order-profit-components',
                        doc_count: 2,
                        matching_count: 2,
                        children: [],
                      },
                    ],
                  },
                ],
              },
            ],
          },
        ],
      },
      {
        path: 'metric-semantics',
        name: 'metric-semantics',
        doc_count: 131,
        matching_count: 131,
        children: [],
      },
    ];

    const treeQueries: string[] = [];
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      const url = String(input);
      const ok = (data: unknown) => jsonResponse({ code: 'OK', message: 'ok', request_id: 'r_big', data });
      if (url.includes('/zone-a/tree')) {
        const parsed = new URL(url, 'http://localhost');
        const fp = parsed.searchParams.get('folder_path') || '';
        const pg = Number(parsed.searchParams.get('page') || '1');
        treeQueries.push(`${fp}@${pg}`);
        if (fp === 'metric-semantics') {
          return ok({
            project_id: 'proj_big',
            project_type: 'warehouse',
            folders: treeFolders,
            status_counts: { all: 133, synced: 100, migrating: 0, verify_warning: 1, pending: 32, failed: 0 },
            items: pg === 2 ? metricPage2 : metricPage1,
            page: pg,
            page_size: 50,
            total: 131,
            total_pages: 3,
          });
        }
        return ok({
          project_id: 'proj_big',
          project_type: 'warehouse',
          folders: treeFolders,
          status_counts: { all: 133, synced: 100, migrating: 0, verify_warning: 1, pending: 32, failed: 0 },
          items: [...deepDocs, ...metricPage1],
          page: pg,
          page_size: 50,
          total: 133,
          total_pages: 3,
        });
      }
      const docId = url.split('/').at(-1)?.split('?')[0] ?? 'doc_ndc';
      const active = [...deepDocs, ...metricPage1, ...metricPage2].find((d) => d.doc_id === docId) ?? deepDocs[0];
      const version = {
        version_id: active.latest_version_id,
        version_number: 1,
        content_sha256: 'sha_big',
        migration_status: active.migration_status,
      };
      return ok({
        ...active,
        active_version: version,
        versions: [version],
        sections: [],
        lines: [{ line_no: 1, text: `# ${active.title}` }],
        mentions: [],
        verification_diffs: [],
      });
    });

    render(<ZoneADocumentsPanel project={project} />);

    // Deep active branch auto-expands and nests clean filenames inline; sibling 131-doc folder starts folded
    const ndcBtn = await screen.findByTestId('open-doc-doc_ndc');
    expect(ndcBtn.querySelector('span > span')?.textContent).toBe('NDC航段奖励.md');
    expect(screen.getByTestId('doc-row-doc_vcc')).toBeVisible();
    expect(screen.queryByTestId('doc-row-doc_m1')).not.toBeInTheDocument();
    // No global bottom root pager when all docs live inside folders
    expect(screen.queryByTestId('zone-a-page-indicator')).not.toBeInTheDocument();

    // Expanding metric-semantics lazily fetches page 1 of that folder and renders inline pagination
    await user.click(screen.getByTestId('toggle-folder-metric-semantics'));
    expect(await screen.findByTestId('doc-row-doc_m1')).toBeVisible();
    expect(treeQueries).toContain('metric-semantics@1');
    expect(screen.getByText('1 / 3')).toBeVisible();
    // Previously expanded deep branch remains visible without vanishing
    expect(screen.getByTestId('doc-row-doc_ndc')).toBeVisible();

    // Inline pagination inside metric-semantics advances to page 2 cleanly
    await user.click(screen.getByRole('button', { name: '下一页' }));
    expect(await screen.findByTestId('doc-row-doc_m51')).toBeVisible();
    expect(treeQueries).toContain('metric-semantics@2');
    expect(screen.getByText('2 / 3')).toBeVisible();
  });

  it('renders Markdown by default with toggle to raw lines and hides boilerplate/SHA details until expanded', async () => {
    const user = userEvent.setup();
    const project = {
      project_id: 'proj_md',
      name: '指标文档库',
      status: 'active',
      type: 'warehouse',
    } as ProjectItem;
    const item = {
      doc_id: 'doc_usd',
      project_id: 'proj_md',
      folder_path: 'metric-semantics/air',
      filename: 'variant_001.md',
      title: '口径变体：美元GMV',
      file_format: 'markdown',
      latest_version_id: 'ver_77596cfe',
      latest_version_number: 1,
      published_version_id: 'ver_77596cfe',
      migration_status: 'synced',
      is_deprecated: false,
      is_frozen: false,
      latest_task_id: 'tsk_usd',
      updated_at_utc: '2026-12-21T00:00:00Z',
    };
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      const url = String(input);
      const ok = (data: unknown) => jsonResponse({ code: 'OK', message: 'ok', request_id: 'r_md', data });
      if (url.includes('/zone-a/tree')) {
        return ok({
          project_id: 'proj_md',
          project_type: 'warehouse',
          folders: [
            {
              path: 'metric-semantics',
              name: 'metric-semantics',
              doc_count: 1,
              matching_count: 1,
              children: [
                {
                  path: 'metric-semantics/air',
                  name: 'air',
                  doc_count: 1,
                  matching_count: 1,
                  children: [],
                },
              ],
            },
          ],
          status_counts: { all: 1, synced: 1, migrating: 0, verify_warning: 0, pending: 0, failed: 0 },
          items: [item],
          page: 1,
          page_size: 50,
          total: 1,
          total_pages: 1,
        });
      }
      return ok({
        ...item,
        effective_version_id: 'ver_77596cfe',
        active_version: {
          version_id: 'ver_77596cfe',
          version_number: 1,
          content_sha256: '4ce8554b29e50000111122223333444455556666777788889999aaaabbbbcccc',
          snapshot_sha256: '8a6cf67d6a1156c2b1c2f7ab9ded25eb6c455b2e4820f7fb55e96f41984bfbc6',
          file_format: 'markdown',
          file_size_bytes: 512,
          parser_version: 'zone_a_parser_v2',
          migration_status: 'synced',
          created_at_utc: '2026-12-21T00:00:00Z',
        },
        versions: [
          {
            version_id: 'ver_77596cfe',
            version_number: 1,
            content_sha256: '4ce8554b29e50000111122223333444455556666777788889999aaaabbbbcccc',
            file_format: 'markdown',
            file_size_bytes: 512,
            parser_version: 'zone_a_parser_v2',
            migration_status: 'synced',
            created_at_utc: '2026-12-21T00:00:00Z',
          },
        ],
        sections: [
          { section_id: 'sec_1', title: '口径变体：美元GMV', level: 1, start_line: 1, end_line: 2, occurrence: 1 },
          { section_id: 'sec_2', title: '身份', level: 2, start_line: 3, end_line: 5, occurrence: 1 },
        ],
        lines: [
          { line_no: 1, text: '# 口径变体：美元GMV', section_id: 'sec_1' },
          { line_no: 2, text: '', section_id: 'sec_1' },
          { line_no: 3, text: '## 身份', section_id: 'sec_2' },
          { line_no: 4, text: '- fingerprint: `fp_cbf69831`', section_id: 'sec_2' },
          { line_no: 5, text: '- variant_id: `001`', section_id: 'sec_2' },
        ],
        latest_task: {
          task_id: 'tsk_usd',
          project_id: 'proj_md',
          doc_id: 'doc_usd',
          version_id: 'ver_77596cfe',
          status: 'synced',
          stage: 'import_confirmed',
          generate_model: 'deepseek-v4.1-flash',
          verify_model: 'glm-5.3-flash',
          batches: [{ number: 1, start_line: 1, end_line: 5, stage: 'verified', context: [] }],
        },
        mentions: [],
        verification_diffs: [],
      });
    });

    render(<ZoneADocumentsPanel project={project} />);

    // Default renders formatted Markdown without raw # prefix or boilerplate ModelPolicy/SHA noise
    const mdArticle = await screen.findByTestId('zone-a-markdown-article');
    expect(mdArticle.querySelector('h1')).toHaveTextContent('口径变体：美元GMV');
    expect(mdArticle.querySelector('code')).toHaveTextContent('fp_cbf69831');
    expect(screen.getByTestId('btn-view-markdown')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.queryByText(/后台只用平台凭据/)).not.toBeInTheDocument();
    expect(screen.queryByText(/8a6cf67d6a1156c2/)).not.toBeInTheDocument();

    // Expanding 核验详情 reveals snapshot SHA-256 and model record on demand
    await user.click(screen.getByTestId('btn-toggle-migration-details'));
    expect(screen.getByTestId('zone-a-migration-details')).toHaveTextContent('8a6cf67d6a1156c2');
    expect(screen.getByTestId('zone-a-migration-details')).toHaveTextContent('deepseek-v4.1-flash');

    // Switching to 原文 displays numbered raw lines, and switching back returns to Markdown
    await user.click(screen.getByTestId('btn-view-raw'));
    const rawArticle = screen.getByTestId('zone-a-raw-article');
    expect(rawArticle).toHaveTextContent('# 口径变体：美元GMV');
    expect(rawArticle).toHaveTextContent('L4');
    await user.click(screen.getByTestId('btn-view-markdown'));
    expect(screen.getByTestId('zone-a-markdown-article')).toBeVisible();
  });
});
