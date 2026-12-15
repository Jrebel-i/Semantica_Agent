import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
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

  it('expands search matches and restores folders on clear, uploads under selected folder, locates doc, and clears checkboxes on project switch', async () => {
    const user = userEvent.setup();
    let missing = false;
    let latestReturned = false;
    const ranges: string[] = [];
    const kbProj: ProjectItem = {
      storage_backend: 'legacy',
      project_id: 'proj_kb',
      name: '纯知识甲',
      description: '',
      type: 'knowledge_only',
      default_dialect: null,
      git_repo_url: '',
      dtb_pull_configured: false,
      neo4j_db: 'sda_proj_kb',
      milvus_collection: 'sda_proj_kb_chunks',
      status: 'active',
      provision_state: { graph_db: 'done', vector_collection: 'done' },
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
      neo4j_db: 'sda_proj_dw',
      milvus_collection: 'sda_proj_dw_chunks',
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
                neo4j_db: 'sda_proj_dw',
                milvus_collection: 'sda_proj_dw_chunks',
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
              folder_path: 'air/rules',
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
                        doc_count: uploadedDocCreated ? 2 : 1,
                        matching_count: filtered.filter((i) => i.folder_path === 'air/rules').length,
                        children: [],
                      },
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
          uploadedDocCreated = true;
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'processed',
              request_id: 'req_upload_ok',
              data: {
                project_id: 'proj_kb',
                folder_path: 'air/rules',
                accepted_count: 1,
                duplicate_count: 0,
                failed_count: 1,
                items: [
                  {
                    filename: 'new_guide.md',
                    folder_path: 'air/rules',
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
                    folder_path: 'air/rules',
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
                folder_path: 'air/rules',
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
    expect(screen.getByTestId('doc-row-doc_2')).toHaveTextContent('air/archive');

    // Initially child folders under `air` are collapsed; searching expands them, clearing collapses again!
    expect(screen.queryByTestId('select-folder-air/rules')).not.toBeInTheDocument();
    await user.type(screen.getByTestId('zone-a-search-input'), '归档');
    await waitFor(() => {
      expect(screen.getByTestId('select-folder-air/archive')).toBeInTheDocument();
    });
    await user.clear(screen.getByTestId('zone-a-search-input'));
    await waitFor(() => {
      expect(screen.queryByTestId('select-folder-air/archive')).not.toBeInTheDocument();
    });

    // 2. Expand `air`, select `air/rules`, open upload modal -> pre-fills `air/rules`.
    await user.click(screen.getByTestId('toggle-folder-air'));
    await user.click(screen.getByTestId('select-folder-air/rules'));
    await user.click(screen.getByTestId('btn-open-upload-docs'));
    expect(screen.getByTestId('input-upload-folder-path')).toHaveValue('air/rules');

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

    // 3. Check document box then switch project -> selection is cleared cleanly!
    await user.click(screen.getByTestId('checkbox-doc-doc_new'));
    expect(screen.getByTestId('zone-a-selected-bar')).toHaveTextContent('已勾选 1 篇');

    await user.click(screen.getByTestId('header-project-context'));
    await user.click(screen.getByTestId('project-option-proj_dw'));
    await waitFor(() => {
      expect(screen.queryByTestId('zone-a-selected-bar')).not.toBeInTheDocument();
    });
  });
});
