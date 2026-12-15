import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

const root = '/api/v1/chat/sessions';
const project = { project_id: 'kb_gamma', name: '知识丙', type: 'knowledge_only', status: 'active' };
const warehouse = { project_id: 'dw_alpha', name: '数仓甲', type: 'warehouse', status: 'active', default_dialect: 'Presto' };
const projects = [project, warehouse];
const permissions = ['ask:chat', 'personal:workspace'];
const item = { session_id: 's1', title: '口径', lifecycle: 'active', project_id: project.project_id,
  agent_runner: 'pi', model_id: 'vision', dialect: null, thinking_level: 'high' };

function ok(data: unknown) {
  return new Response(JSON.stringify({ code: 'OK', message: 'success', request_id: 'req_chat', data }));
}

function start(chat: (url: URL, method: string, body: unknown) => Response | Promise<Response>) {
  let selected = ['text', 'vision'];
  window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'test.jwt.token');
  window.history.pushState({}, '', '/p/kb_gamma');
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    if (path.startsWith(root)) return chat(new URL(path, window.location.origin), options?.method ?? 'GET',
      options?.body ? JSON.parse(String(options.body)) : null);
    if (path.endsWith('/auth/session')) return ok({
      session_id: 'login', user: { user_id: 'u1', status: 'active', display_name: '成员', permissions },
      authorized_projects: projects.map(p => ({ ...p, effective_permissions: permissions })),
      credential_status: { litellm_sk_bound: true, dtb_dev_key_bound: false },
    });
    if (path.endsWith('/projects')) return ok({ items: projects, total: 2 });
    if (path.endsWith('/me/agent-model-bindings') && options?.method === 'PUT') {
      selected = JSON.parse(String(options.body)).model_ids;
    }
    if (path.endsWith('/me/agent-model-bindings') || path.endsWith('/me/litellm/sync-models')) {
      const levels = path.endsWith('/sync-models') ? ['high'] : ['low', 'high'];
      return ok({ bound: true, runners: [
        { agent_id: 'pi', display_name: 'Pi', selected_model_ids: selected, models: [
          { model_id: 'text', vision_supported: false, thinking_levels: [] },
          { model_id: 'vision', vision_supported: true, thinking_levels: levels },
        ] },
      ] });
    }
    if (path.endsWith('/me/skills')) return ok({items: [], total: 0});
    if (path.endsWith('/me/credentials')) return ok({litellm_sk_bound: true});
    return ok({ready: true, build_id: 'test'});
  }));
  const app = render(<App />);
  return Object.assign(userEvent.setup(), { unmount: app.unmount });
}

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

it('creates an empty knowledge session and preserves its draft and image through settings', async () => {
  const writes: unknown[] = [];
  const user = start((_, method, body) => {
    if (method === 'POST') {
      writes.push(body);
      return ok(item);
    }
    return ok({items: writes.length ? [item] : [], total_pages: writes.length, total: writes.length});
  });
  expect(await screen.findByText('暂无活跃会话')).toBeVisible();
  expect(screen.queryByLabelText('问数方言')).toBeNull();
  await user.selectOptions(await screen.findByLabelText('问数模型'), 'vision');
  await user.selectOptions(screen.getByLabelText('思考档位'), 'high');
  await user.type(screen.getByLabelText('会话名称'), '口径');
  await user.type(screen.getByLabelText('问数草稿'), '草稿');
  await user.click(screen.getByRole('button', { name: '创建会话' }));
  expect(await screen.findByRole('heading', {name:'口径'})).toBeVisible();
  expect(writes).toEqual([{project_id:'kb_gamma', title:'口径', agent_runner:'pi', model_id:'vision', thinking_level:'high'}]);
  await user.upload(screen.getByLabelText('添加图片'), new File([''], 'draft.png', { type: 'image/png' }));
  await user.click(screen.getByRole('link',{name:'问数设置'}));
  await user.click(await screen.findByTestId('btn-settings-return-workbench'));
  expect(await screen.findByRole('heading', {name:'口径'})).toBeVisible();
  expect(screen.getByLabelText('问数草稿')).toHaveValue('草稿');
  expect(screen.getByTestId('header-project-context')).toHaveTextContent('kb_gamma');
  await user.selectOptions(screen.getByLabelText('问数模型'), 'text');
  expect(screen.getByText(/不支持图片/)).toBeVisible();
  expect(screen.getByRole('button', {name:'保存会话设置'})).toBeDisabled();
});

it('restores preferences, isolates drafts, renames, archives, restores and confirms deletion', async () => {
  let saved: typeof item | null = {...item};
  const writes: unknown[] = [];
  const user = start((url, method, body) => {
    if (url.pathname === root) {
      const rows = saved && saved.lifecycle === url.searchParams.get('lifecycle') &&
        saved.title.includes(url.searchParams.get('search') ?? '') ? [saved] : [];
      return ok({items:rows,total_pages:rows.length,total:rows.length});
    }
    if (method !== 'GET') writes.push([method, body]);
    if (method === 'PATCH') saved = Object.assign({}, saved, body);
    const response = ok(saved);
    if (method === 'DELETE') saved = null;
    return response;
  });
  await user.type(await screen.findByLabelText('问数草稿'), '未建草稿');
  await user.type(screen.getByLabelText('搜索会话'), '成本');
  expect(await screen.findByText('没有匹配的会话')).toBeVisible();
  await user.clear(screen.getByLabelText('搜索会话'));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByRole('heading',{name:'口径'})).toBeVisible();
  expect(screen.getByLabelText('问数模型')).toHaveValue('vision');
  expect(screen.getByLabelText('思考档位')).toHaveValue('high');
  expect(screen.getByLabelText('问数草稿')).toHaveValue('');
  await user.type(screen.getByLabelText('问数草稿'), '一');
  await user.click(screen.getByRole('link',{name:'新建问数'}));
  expect(screen.getByLabelText('问数草稿')).toHaveValue('未建草稿');
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await waitFor(()=>expect(screen.getByLabelText('问数草稿')).toHaveValue('一'));
  await user.click(screen.getByRole('button',{name:'改名'}));
  await user.type(screen.getByLabelText('新名称'), '甲');
  await user.click(screen.getByRole('button',{name:'保存名称'}));
  expect(await screen.findByRole('heading',{name:'口径甲'})).toBeVisible();
  await user.click(screen.getByRole('button',{name:'归档'}));
  await user.click(await screen.findByRole('button',{name:'恢复会话'}));
  await user.click(await screen.findByRole('button',{name:'删除'}));
  await user.keyboard('{Escape}');
  expect(writes).toEqual([['PATCH',{title:'口径甲'}],['PATCH',{lifecycle:'archived'}],['PATCH',{lifecycle:'active'}]]);
  await user.click(screen.getByRole('button',{name:'删除'}));
  await user.click(screen.getByRole('button',{name:'确认永久删除'}));
  expect(await screen.findByText('暂无活跃会话')).toBeVisible();
  expect(writes.at(-1)).toEqual(['DELETE',null]);
  expect(screen.getByLabelText('问数草稿')).toHaveValue('未建草稿');
});

it('drops late session details after a project switch and uses the warehouse default', async () => {
  let complete!: (response:Response) => void;
  const delayed = new Promise<Response>(resolve=>{complete=resolve;});
  const user = start((url) => {
    if (url.pathname !== root) return delayed;
    const items = url.searchParams.get('project_id')==='kb_gamma' ? [item] : [];
    return ok({items, total:items.length, total_pages:items.length});
  });
  await user.type(await screen.findByLabelText('问数草稿'), '知识草稿');
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(screen.getByText('正在处理会话…')).toBeVisible();
  await user.click(screen.getByTestId('header-project-context'));
  await user.click(screen.getByTestId('project-option-dw_alpha'));
  expect(await screen.findByLabelText('问数方言')).toHaveValue('Presto');
  await act(async ()=>complete(ok(item)));
  expect(screen.queryByRole('heading',{name:'口径'})).toBeNull();
  expect(screen.getByLabelText('问数草稿')).toHaveValue('');
  expect(screen.getByText('暂无活跃会话')).toBeVisible();
});

it('reloads the selected session without persisting a draft or silently replacing an unavailable model', async () => {
  const existing = { ...item, model_id: 'removed' };
  const user = start(url => url.pathname === root ? ok({items:[existing],total_pages:1,total:1}) : ok(existing));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.type(screen.getByLabelText('问数草稿'), '未发送');
  user.unmount();
  render(<App />);
  expect(await screen.findByRole('heading',{name:'口径'})).toBeVisible();
  expect(screen.getByLabelText('问数草稿')).toHaveValue('');
  expect(screen.getByLabelText('问数模型')).toHaveValue('');
  expect(screen.getByRole('button',{name:'保存会话设置'})).toBeDisabled();
  await user.selectOptions(screen.getByLabelText('问数模型'), 'text');
  expect(screen.getByRole('button',{name:'保存会话设置'})).toBeEnabled();
});

it('requires reselection when preferences remove the model used by default at creation', async () => {
  const created = { ...item, model_id: 'text', thinking_level: null };
  const user = start((_, method) => method === 'POST' ? ok(created) : ok({ items: [], total: 0 }));
  await user.type(await screen.findByLabelText('问数草稿'), '问题');
  expect(screen.getByLabelText('问数模型')).toHaveValue('text');
  await user.click(screen.getByRole('button', { name: '创建会话' }));
  await screen.findByRole('heading', { name: '口径' });
  await user.click(screen.getByRole('link', { name: '模型偏好' }));
  await user.click(await screen.findByLabelText('text'));
  await screen.findByText('已选 1 个模型');
  await user.click(screen.getByTestId('btn-settings-return-desktop'));
  expect(await screen.findByLabelText('问数模型')).toHaveValue('');
  expect(screen.getByLabelText('问数草稿')).toHaveValue('问题');
  expect(screen.getByRole('button', { name: '保存会话设置' })).toBeDisabled();
  await user.selectOptions(screen.getByLabelText('问数模型'), 'vision');
  expect(screen.getByRole('button', { name: '保存会话设置' })).toBeEnabled();
});

it('keeps the saved default thinking level and requires a new choice after capability sync', async () => {
  const initial = { ...item, model_id: 'text', thinking_level: null };
  const user = start((url, method) => {
    if (method === 'PATCH') return ok({ ...item, thinking_level: 'low' });
    return url.pathname === root ? ok({ items: [initial], total: 1 }) : ok(initial);
  });
  await user.click(await screen.findByRole('button', { name: '口径' }));
  await screen.findByRole('heading', { name: '口径' });
  await user.selectOptions(screen.getByLabelText('问数模型'), 'vision');
  await user.type(screen.getByLabelText('问数草稿'), '草稿');
  await user.upload(screen.getByLabelText('添加图片'), new File([''], 'draft.png', { type: 'image/png' }));
  expect(screen.getByLabelText('思考档位')).toHaveValue('low');
  await user.click(screen.getByRole('button', { name: '保存会话设置' }));
  await screen.findByText(/会话设置已保存/);
  await user.click(screen.getByRole('link', { name: '模型偏好' }));
  await user.click(await screen.findByRole('button', { name: '同步模型' }));
  await user.click(screen.getByTestId('btn-settings-return-desktop'));
  expect(await screen.findByLabelText('思考档位')).toHaveValue('');
  expect(screen.getByLabelText('问数草稿')).toHaveValue('草稿');
  expect(screen.getByText('draft.png')).toBeVisible();
  expect(screen.getByRole('button', { name: '保存会话设置' })).toBeDisabled();
  await user.selectOptions(screen.getByLabelText('思考档位'), 'high');
  expect(screen.getByRole('button', { name: '保存会话设置' })).toBeEnabled();
});
