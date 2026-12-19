import {draftPng, pngItem} from './chatFixtures';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
async function ensureAskSettings(user: ReturnType<typeof userEvent.setup>) {
  if (!screen.queryByRole('dialog', { name: '问数设置' })) {
    await user.click(await screen.findByRole('button', { name: '问数设置' }));
  }
}
async function askControl(user: ReturnType<typeof userEvent.setup>, label: string) {
  await ensureAskSettings(user);
  return screen.getByLabelText(label);
}
async function askButton(user: ReturnType<typeof userEvent.setup>, testId: string) {
  await ensureAskSettings(user);
  return screen.getByTestId(testId);
}
async function askText(user: ReturnType<typeof userEvent.setup>, matcher: RegExp) {
  await ensureAskSettings(user);
  return screen.getByText(matcher);
}
async function goPersonalSettings(user: ReturnType<typeof userEvent.setup>) {
  await ensureAskSettings(user);
  await user.click(within(screen.getByRole('dialog', { name: '问数设置' })).getByRole('link', { name: '个人设置' }));
}
async function openSessionFilter(user: ReturnType<typeof userEvent.setup>) {
  if (!screen.queryByLabelText('搜索会话')) {
    await user.click(await screen.findByRole('button', { name: '筛选会话' }));
  }
}
async function askAction(user: ReturnType<typeof userEvent.setup>, name: string) {
  await ensureAskSettings(user);
  return within(screen.getByRole('dialog', { name: '问数设置' })).getByRole('button', { name });
}
async function goModelSettings(user: ReturnType<typeof userEvent.setup>) {
  await ensureAskSettings(user);
  await user.click(within(screen.getByRole('dialog', { name: '问数设置' })).getByRole('link', { name: '模型偏好' }));
}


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

type Handler = (url: URL, method: string, body: unknown) => Response | Promise<Response>;

function start(chat:Handler, context?:Handler, bound=true, search='', pool?:unknown[], workspace=true) {
  const grants = !workspace ? ['ask:chat'] : search === '/governance' ? [...permissions, 'iam:grant_users'] : permissions;
  let pendingImage = false;
  let selected = ['text', 'vision'];
  window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'test.jwt.token');
  window.history.pushState({}, '', '/p/kb_gamma'+search);
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    if (path.includes('/attachments') || path.endsWith('/me/skills')) {
      if (context) return context(new URL(path, window.location.origin),options?.method ?? 'GET',options?.body);
      if (path.endsWith('/me/skills')) return ok({items: [], total: 0});
      if (options?.method==='POST') {
        pendingImage = true;
        return ok(pngItem);
      }
      return ok({items:pendingImage?[pngItem]:[]});
    }
    if (path.startsWith('/api/v1/chat/')) return chat(new URL(path, window.location.origin), options?.method ?? 'GET',
      options?.body ? JSON.parse(String(options.body)) : null);
    if (path.endsWith('/auth/session')) return ok({
      session_id: 'login', user: { user_id: 'u1', status: 'active', display_name: '成员', permissions: grants },
      authorized_projects: projects.map(p => ({ ...p, effective_permissions: grants })),
      credential_status: { litellm_sk_bound: bound, dtb_dev_key_bound: false },
    });
    if (path.includes('/iam/') || path.includes('/members')) return ok({ items: [], permission_catalog: [], total_pages: 1 });
    if (path.endsWith('/projects')) return ok({ items: projects, total: 2 });
    if (path.endsWith('/me/agent-model-bindings') && options?.method === 'PUT') {
      selected = JSON.parse(String(options.body)).model_ids;
    }
    if (path.endsWith('/me/agent-model-bindings') || path.endsWith('/me/litellm/sync-models')) {
      const levels = path.endsWith('/sync-models') ? ['high'] : ['low', 'high'];
      return ok({ bound: true, runners: pool ?? [
        { agent_id: 'pi', display_name: 'Pi', selected_model_ids: selected, models: [
          { model_id: 'text', vision_supported: false, thinking_levels: [] },
          { model_id: 'vision', vision_supported: true, thinking_levels: levels },
        ] },
      ] });
    }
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

it('keeps the unbound Ask composer visible and fills a contextual example without sending', async () => {
  const user = start(url => url.pathname === root ? ok({items: [], total_pages: 1, total: 0}) : ok({ ...item, runs: [] }), undefined, false);
  expect(await screen.findByLabelText('问数草稿')).toBeVisible();
  expect(screen.getByRole('button', { name: '发送问题' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '查政策' })).toBeVisible();
  expect(screen.getByRole('button', { name: '看定义' })).toBeVisible();
  expect(screen.getByRole('button', { name: '核依据' })).toBeVisible();
  expect(screen.getByRole('link', { name: '前往绑定个人凭据' })).toBeVisible();
  expect(screen.queryByRole('dialog', {name:'问数设置'})).toBeNull();
  expect(screen.queryByText(/支持 UTF-8 文本/)).toBeNull();
  expect(screen.queryByText(/本轮个人技能/)).toBeNull();
  expect(screen.queryByText('今天想了解什么？')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '查政策' }));
  expect(screen.getByLabelText('问数草稿')).toHaveValue('查找与当前业务相关的政策要求和适用范围');
  const draft = screen.getByLabelText('问数草稿');
  expect(draft).toHaveFocus();
  expect(screen.queryByText(/暂无可用运行器/)).toBeNull();
  expect(screen.queryByText(/无权访问模型偏好/)).toBeNull();
  await user.keyboard('{Enter}');
  expect(screen.getByRole('button', {name:'发送问题'})).toBeDisabled();
  expect(vi.mocked(fetch).mock.calls.some(([path,init]) => String(path).includes('/events') || init?.method==='POST')).toBe(false);
  await user.click(screen.getByRole('link',{name:'前往绑定个人凭据'}));
  expect(await screen.findByRole('tab',{name:'个人凭据'})).toHaveAttribute('aria-selected','true');
});

it.each([true,false])('disables the composer without workspace permission, bound=%s',async bound=>{
  const user = userEvent.setup();
  start(()=>ok(page),undefined,bound,'',undefined,false);
  expect(await screen.findByLabelText('问数草稿')).toBeDisabled();
  expect(screen.getByRole('button',{name:'发送问题'})).toBeDisabled();
  expect(screen.getByRole('button',{name:'查政策'})).toBeDisabled();
  expect(await askButton(user, 'btn-ask-send')).toBeDisabled();
  expect(screen.queryByRole('link',{name:'前往绑定个人凭据'})).toBeNull();
  expect(vi.mocked(fetch).mock.calls.some(([path])=>String(path).endsWith('/me/skills'))).toBe(false);
});

it('blocks Enter above 512 characters and protects Shift+Enter and IME composition', async () => {
  const writes:string[]=[];
  start((url,method)=>{
    if(method==='POST') writes.push(url.pathname);
    return ok(page);
  });
  const draft=await screen.findByLabelText('问数草稿');
  const send=screen.getByRole('button',{name:'发送问题'});
  const limit='问'.repeat(512);
  fireEvent.change(draft,{target:{value:limit}});
  await waitFor(()=>expect(send).toBeEnabled());
  fireEvent.keyDown(draft,{key:'Enter',isComposing:true});
  fireEvent.keyDown(draft,{key:'Enter',shiftKey:true});
  fireEvent.change(draft,{target:{value:limit+'？'}});
  expect(send).toBeDisabled();
  fireEvent.keyDown(draft,{key:'Enter'});
  expect(writes).toEqual([]);
  expect(draft).toHaveValue(limit+'？');
  fireEvent.change(draft,{target:{value:limit}});
  fireEvent.keyDown(draft,{key:'Enter'});
  await waitFor(()=>expect(writes).toEqual([root]));
});

it.each(['/settings','/governance'])('reads only history on %s with a saved running session', async path => {
  sessionStorage.setItem('chat-selection:'+JSON.stringify(['u1','login','kb_gamma',true]), 's1');
  const requests: string[] = [];
  start(url => {
    requests.push(url.pathname);
    if (url.pathname === root) return ok(page);
    if (url.pathname.endsWith('/events')) return stream([], true);
    return ok({ ...item, runs: [active] });
  }, url => { requests.push(url.pathname); return ok({ items: [] }); }, true, path);
  expect(await screen.findByRole('button', { name: '口径' })).toBeVisible();
  if (path === '/governance') expect(screen.getByTestId('tab-gov-rbac')).toBeVisible();
  expect(requests).toEqual([root]);
  expect(screen.queryByLabelText('问数草稿')).toBeNull();
});

it('stops the running subscription when leaving ask, then revalidates on return', async () => {
  const user = start(url => url.pathname === root ? ok(page) : url.pathname.endsWith('/events')
    ? stream([], true) : ok({ ...item, runs: [active] }));
  await user.click(await screen.findByRole('button', { name: '口径' }));
  const streams = () => vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes('/events?'));
  await waitFor(() => expect(streams()).toHaveLength(1));
  const signal = streams()[0][1]?.signal;
  await goPersonalSettings(user);
  await screen.findByTestId('btn-settings-return-workbench');
  expect(signal?.aborted).toBe(true);
  expect(streams()).toHaveLength(1);
  await user.click(screen.getByRole('link', { name: '返回问数' }));
  await waitFor(() => expect(streams()).toHaveLength(2));
});

it('blocks a same-project share history transition until draft loss is confirmed', async () => {
  const user = start(url => url.pathname === root ? ok(page) : ok({}));
  await user.type(await screen.findByLabelText('问数草稿'), '未发送的内容');
  window.history.pushState({ idx: 1 }, '', '/p/kb_gamma?share=shared');
  fireEvent.popState(window, { state: window.history.state });
  await user.click(await screen.findByText('取消留在当前页'));
  expect(screen.getByLabelText('问数草稿')).toHaveValue('未发送的内容');
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes('/shares/'))).toBe(false);
});

it.each(['POST','PATCH','DELETE'])('holds %s pending until history reconciliation and requires verification', async method => {
  let writes = 0;
  let resolve!: (res: Response) => void;
  const history = new Promise<Response>(done => { resolve = done; });
  const user = start((url, verb) => {
    if (verb === method) {
      writes++;
      return new Response(JSON.stringify({ code: 'TIMEOUT', message: '回执超时', request_id: 'req_lost' }), { status: 504 });
    }
    if (url.pathname === root && writes) return history;
    return ok(url.pathname === root ? page : item);
  });
  if (method === 'POST') {
    await user.type(await askControl(user, '会话名称'), '口径');
    await user.type(await screen.findByLabelText('问数草稿'), '仍可修订');
  } else {
    await user.click(await screen.findByRole('button', { name: '口径' }));
    await user.click(await screen.findByRole('button', { name: method === 'PATCH' ? '改名' : '删除' }));
    if (method === 'PATCH') await user.type(screen.getByLabelText('新名称'), '甲');
  }
  const button = screen.getByRole('button', { name: method === 'POST' ? '创建会话' : method === 'PATCH' ? '保存名称' : '确认永久删除' });
  await user.click(button);
  await waitFor(() => expect(writes).toBe(1));
  expect(button).toBeDisabled();
  expect(screen.getByText('正在处理会话…')).toBeVisible();
  await act(async () => resolve(ok(page)));
  expect(await screen.findByText(/req_lost/)).toHaveTextContent('核实');
  expect(button).toBeDisabled();
  await user.click(button);
  expect(writes).toBe(1);
  if (method === 'POST') expect(screen.getByLabelText('问数草稿')).toHaveValue('仍可修订');
  if (method === 'PATCH') expect(screen.getByLabelText('新名称')).toHaveValue('口径甲');
  await user.click(screen.getByText('已核实，允许重新提交'));
  expect(button).toBeEnabled();
  expect(writes).toBe(1);
});

it('returns to a new conversation when a lost delete is confirmed by the session endpoint', async () => {
  let deletes = 0;
  const user = start((url, verb) => {
    if (verb === 'DELETE') {
      deletes++;
      return new Response(JSON.stringify({ code: 'TIMEOUT', request_id: 'delete_req' }), { status: 408 });
    }
    if (url.pathname === root) return ok(deletes ? { items: [], total: 0 } : page);
    return deletes ? new Response(JSON.stringify({ code: 'CHAT_SESSION_NOT_FOUND' }), { status: 404 }) : ok(item);
  });
  await user.click(await screen.findByRole('button', { name: '口径' }));
  await user.click(await screen.findByRole('button', { name: '删除' }));
  await user.click(screen.getByRole('button', { name: '确认永久删除' }));
  expect(await screen.findByText(/原会话已不存在/)).toHaveTextContent('delete_req');
  expect(await askControl(user, '会话名称')).toBeVisible();
  expect(deletes).toBe(1);
});

it('retries a failed reconciliation without repeating a lost create or clearing input', async () => {
  let posts = 0;
  let reads = 0;
  const user = start((url, verb) => {
    if (verb === 'POST') { posts++; throw new TypeError('Network error'); }
    if (posts && url.pathname === root && ++reads === 1) return new Response('', { status: 503 });
    return ok(page);
  });
  await user.type(await screen.findByLabelText('问数草稿'), '保留问题');
  await user.click(await askAction(user, '创建会话'));
  await screen.findByText('重新回读会话');
  expect(await askAction(user, '创建会话')).toBeDisabled();
  await user.click(screen.getByText('重新回读会话'));
  await screen.findByText('已核实，允许重新提交');
  expect(screen.getByLabelText('问数草稿')).toHaveValue('保留问题');
  expect(await askAction(user, '创建会话')).toBeDisabled();
  expect([posts, reads]).toEqual([1, 2]);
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
  expect(await screen.findByText('暂无近期对话')).toBeVisible();
  expect(screen.queryByLabelText('问数方言')).toBeNull();
  await user.selectOptions(await screen.findByLabelText('问数模型'), 'vision');
  await user.selectOptions(screen.getByLabelText('思考档位'), 'high');
  await user.type(await askControl(user, '会话名称'), '口径');
  await user.type(screen.getByLabelText('问数草稿'), '草稿');
  await user.click(await askAction(user, '创建会话'));
  expect(await screen.findByRole('heading', {name:'口径'})).toBeVisible();
  expect(writes).toEqual([{project_id:'kb_gamma', title:'口径', agent_runner:'pi', model_id:'vision', thinking_level:'high'}]);
  await user.upload(screen.getByLabelText('添加图片'), draftPng());
  await goPersonalSettings(user);
  await user.click(await screen.findByTestId('btn-settings-return-workbench'));
  expect(await screen.findByRole('heading', {name:'口径'})).toBeVisible();
  expect(screen.getByLabelText('问数草稿')).toHaveValue('草稿');
  expect(screen.getByTestId('header-project-context')).toHaveTextContent('kb_gamma');
  await user.selectOptions(screen.getByLabelText('问数模型'), 'text');
  expect(screen.getByText(/不支持图片/)).toBeVisible();
  expect(await askAction(user, '保存会话设置')).toBeDisabled();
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
  await openSessionFilter(user);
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
  expect(await screen.findByText('暂无近期对话')).toBeVisible();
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
  await user.click(screen.getByRole('button', { name: '放弃更改并离开' }));
  expect(await screen.findByLabelText('问数方言')).toHaveValue('Presto');
  await act(async ()=>complete(ok(item)));
  expect(screen.queryByRole('heading',{name:'口径'})).toBeNull();
  expect(screen.getByLabelText('问数草稿')).toHaveValue('');
  expect(screen.getByText('暂无近期对话')).toBeVisible();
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
  expect(await askAction(user, '保存会话设置')).toBeDisabled();
  await user.selectOptions(screen.getByLabelText('问数模型'), 'text');
  expect(await askAction(user, '保存会话设置')).toBeEnabled();
});

it('requires reselection when preferences remove the model used by default at creation', async () => {
  const created = { ...item, model_id: 'text', thinking_level: null };
  const user = start((_, method) => method === 'POST' ? ok(created) : ok({ items: [], total: 0 }));
  await user.type(await screen.findByLabelText('问数草稿'), '问题');
  expect(screen.getByLabelText('问数模型')).toHaveValue('text');
  await user.click(await askAction(user, '创建会话'));
  await screen.findByRole('heading', { name: '口径' });
  await goModelSettings(user);
  await user.click(await screen.findByLabelText('text'));
  await screen.findByText('已选 1 个模型');
  await user.click(screen.getByTestId('btn-settings-return-desktop'));
  expect(await screen.findByLabelText('问数模型')).toHaveValue('');
  expect(screen.getByLabelText('问数草稿')).toHaveValue('问题');
  expect(await askAction(user, '保存会话设置')).toBeDisabled();
  await user.selectOptions(screen.getByLabelText('问数模型'), 'vision');
  expect(await askAction(user, '保存会话设置')).toBeEnabled();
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
  await user.upload(screen.getByLabelText('添加图片'), draftPng());
  expect(screen.getByLabelText('思考档位')).toHaveValue('low');
  await user.click(await askAction(user, '保存会话设置'));
  await screen.findByText(/会话设置已保存/);
  await goModelSettings(user);
  await user.click(await screen.findByRole('button', { name: '同步模型' }));
  await user.click(screen.getByTestId('btn-settings-return-desktop'));
  expect(await screen.findByLabelText('思考档位')).toHaveValue('');
  expect(screen.getByLabelText('问数草稿')).toHaveValue('草稿');
  expect(screen.getByText('draft.png')).toBeVisible();
  expect(await askAction(user, '保存会话设置')).toBeDisabled();
  await user.selectOptions(screen.getByLabelText('思考档位'), 'high');
  expect(await askAction(user, '保存会话设置')).toBeEnabled();
});

function frame(seq:number, event:string, fields = {}) {
  return {event, data:{session_id:'s1', run_id:'r1', message_id:'m1', seq, ...fields}};
}
const evidence = [
  frame(1,'session.ready',{release_id:'release-old',backend:'pg'}),
  frame(2,'tool.call',{tool:'search_knowledge',call_id:'tc_01',args:{query:'净销售额'}}),
  frame(3,'tool.result',{tool:'search_knowledge',call_id:'tc_01',elapsed_ms:164,summary:'联合命中两条证据',
    citations:[
      {id:'cite-a',zone:'A',release_id:'release-old',doc_id:'doc-policy',version_id:'version-2',detail:'版本二完整条目',ref:'policy.md#L15',excerpt:'第十五行原文'},
      {id:'cite-c',zone:'C',release_id:'release-old',ref:'metric:air__net_sales_amt',excerpt:'审定指标',source_path:'c_zone/semantic_models/air.semantic_model.yaml',anchor:'metric:air__net_sales_amt',start_line:null,end_line:null},
      {id:'wrong',zone:'C',release_id:'release-new',ref:'metric:new',excerpt:'跨版本引用'},
    ]}),
  frame(4,'message.delta',{delta:'根据审定指标'}),
];
const active = {run_id:'r1', message_id:'m1', content:'净销售额怎么算', status:'running', events:evidence};
const page = {items:[item],total_pages:1,total:1};

it('restores a collapsed tool trace and opens only the cited release alongside the question', async () => {
  const completed = {...active,status:'completed',events:[...evidence,frame(5,'run.completed')]};
  const user = start(url => ok(url.pathname===root ? page : {...item,runs:[completed]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByText('根据审定指标')).toBeVisible();
  expect(screen.getByText('联合命中两条证据')).not.toBeVisible();
  await user.click(screen.getByText(/运行过程/));
  expect(screen.getAllByText(/search_knowledge/)).toHaveLength(1);
  expect(screen.getByText(/164 ms/)).toBeVisible();
  expect(screen.getByText('联合命中两条证据')).toBeVisible();
  await user.click(screen.getByRole('button',{name:/查看引用/}));
  const drawer = screen.getByRole('dialog');
  for (const text of ['净销售额怎么算','release-old','doc-policy','version-2','policy.md#L15','第十五行原文','metric:air__net_sales_amt']) {
    expect(drawer).toHaveTextContent(text);
  }
  expect(drawer).toHaveTextContent('c_zone/semantic_models/air.semantic_model.yaml · metric:air__net_sales_amt');
  expect(drawer).not.toHaveTextContent('跨版本引用');
  expect(screen.getByText('版本二完整条目')).not.toBeVisible();
  await user.tab();
  expect(screen.getByText('查看原文详情')).toHaveFocus();
  await user.click(screen.getByText('查看原文详情'));
  expect(screen.getByText('版本二完整条目')).toBeVisible();
  await user.keyboard('{Escape}');
  expect(screen.getByRole('button',{name:/查看引用/})).toHaveFocus();
});

function stream(events:ReturnType<typeof frame>[], hold=false) {
  const bytes = new TextEncoder().encode(events.map(({event,data}) =>
    'event: '+event+'\r\ndata: '+JSON.stringify(data)+'\r\n\r\n').join(''));
  return new Response(new ReadableStream({start(controller){
    for (const byte of bytes) controller.enqueue(Uint8Array.of(byte));
    if (!hold) controller.close();
  }}),{headers:{'Content-Type':'text/event-stream; charset=utf-8'}});
}

it('sends once, resumes Chinese after a disconnect, ignores duplicate and late frames', async () => {
  const writes:unknown[] = [];
  const cursors:string[] = [];
  const user = start((url,method,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/messages') && method==='POST') {
      writes.push(body);
      return stream(evidence);
    }
    if (url.pathname.endsWith('/runs/r1/events')) {
      cursors.push(url.searchParams.get('after')!);
      return stream([evidence[3],frame(5,'message.delta',{delta:'计算。'}),frame(6,'run.completed'),
        frame(7,'message.delta',{delta:'迟到内容'})]);
    }
    return ok({...item,runs:[]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.type(screen.getByLabelText('问数草稿'),active.content);
  await user.dblClick(screen.getByRole('button',{name:'发送问题'}));
  expect(await screen.findByText('根据审定指标计算。')).toBeVisible();
  expect(writes).toEqual([{content:active.content,client_request_id:expect.any(String),agent_runner:'pi',
    model_id:'vision',thinking_level:'high'}]);
  expect(cursors).toEqual(['4']);
  expect(screen.getByLabelText('问数草稿')).toHaveValue('');
});

it('reloads the persisted cursor at a gap, then stops that run and rejects further deltas', async ()=>{
  let reads = 0;
  const cursors:string[] = [];
  const stops:unknown[] = [];
  const extra = frame(5,'message.delta',{delta:'继续'});
  const user = start((url,method,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/stop') && method==='POST') {
      stops.push(body);
      return ok({...active,status:'cancelled',events:[...evidence,extra,frame(6,'run.cancelled'),
        frame(7,'message.delta',{delta:'不应显示'})]});
    }
    if (url.pathname.endsWith('/events')) {
      cursors.push(url.searchParams.get('after')!);
      return stream(cursors.length===1?[frame(6,'message.delta',{delta:'缺帧内容'})]:[],true);
    }
    reads++;
    return ok({...item,runs:[reads===1 ? active : {...active,events:[...evidence,extra]}]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByText('根据审定指标继续')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'停止生成'}));
  expect(await screen.findByText('已停止生成')).toBeVisible();
  expect(screen.getByText('根据审定指标继续')).toBeVisible();
  expect(stops).toEqual([{run_id:'r1'}]);
  expect(cursors).toEqual(['4','5']);
  expect(reads).toBe(2);
});

it.each(['http','event'])('clears visible evidence and blocks sending on revocation via %s',async mode=>{
  let finish!:(response:Response)=>void;
  const wait = new Promise<Response>(resolve=>{finish=resolve;});
  const user = start(url=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/events')) return wait;
    return ok({...item,runs:[active]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:/查看引用/}));
  await act(async ()=>finish(mode==='http' ? new Response('',{status:403}) :
    stream([frame(5,'run.failed',{code:'ACCESS_REVOKED'})])));
  expect(await screen.findByText('已无权访问此会话。')).toBeVisible();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.queryByText('根据审定指标')).toBeNull();
  expect(screen.queryByText(active.content)).toBeNull();
  expect(screen.getByLabelText('问数草稿')).toBeDisabled();
});

it('creates the session on send and retries a lost acknowledgement with the same request id',async ()=>{
  const ids:string[] = [];
  const user = start((url,method,body)=>{
    if (url.pathname===root) return ok(method==='POST'?item:page);
    if (url.pathname.endsWith('/messages')) {
      ids.push((body as {client_request_id:string}).client_request_id);
      if (ids.length===1) throw new Error('lost connection');
      return stream([...evidence,frame(5,'run.completed')]);
    }
    return ok(item);
  });
  await user.type(await screen.findByLabelText('问数草稿'),active.content);
  await user.click(screen.getByRole('button',{name:'发送问题'}));
  expect(await screen.findByText('根据审定指标')).toBeVisible();
  expect(ids[0]).toBeTruthy();
  expect(ids).toEqual([ids[0],ids[0]]);
  expect(screen.getByLabelText('问数草稿')).toHaveValue('');
});

it('can stop while the pod starts before the first frame',async ()=>{
  const stops:unknown[] = [];
  const user = start((url,_,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/messages')) {
      const response = stream([],true);
      response.headers.set('X-Chat-Run-Id','r1');
      response.headers.set('X-Chat-Message-Id','m1');
      return response;
    }
    if (url.pathname.endsWith('/stop')) {
      stops.push(body);
      return ok({...active,status:'cancelled',events:[frame(1,'run.cancelled')]});
    }
    return ok(item);
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.type(screen.getByLabelText('问数草稿'),active.content);
  await user.click(screen.getByRole('button',{name:'发送问题'}));
  await user.click(await screen.findByRole('button',{name:'停止生成'}));
  expect(await screen.findByText('已停止生成')).toBeVisible();
  expect(stops).toEqual([{run_id:'r1'}]);
});

it('cancels the subscription on project switch and ignores a delayed replay',async ()=>{
  let finish!:(response:Response)=>void;
  const wait = new Promise<Response>(resolve=>{finish=resolve;});
  const user = start(url=>{
    if (url.pathname===root) return ok(url.searchParams.get('project_id')===project.project_id?page:{items:[],total:0});
    if (url.pathname.endsWith('/events')) return wait;
    return ok({...item,runs:[active]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('根据审定指标');
  const replay = vi.mocked(fetch).mock.calls.find(([url])=>String(url).includes('/events?'));
  expect(replay?.[1]?.signal?.aborted).toBe(false);
  await user.click(screen.getByTestId('header-project-context'));
  await user.click(screen.getByTestId('project-option-dw_alpha'));
  await screen.findByLabelText('问数方言');
  expect(replay?.[1]?.signal?.aborted).toBe(true);
  await act(async ()=>finish(stream([frame(5,'message.delta',{delta:'旧项目数据'}),frame(6,'run.completed')])));
  expect(screen.queryByText(/根据审定指标|旧项目数据/)).toBeNull();
});

it('reuses the lost request id when the user explicitly retries an unacknowledged send',async ()=>{
  const ids:string[] = [];
  const user = start((url,_,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/messages')) {
      ids.push((body as {client_request_id:string}).client_request_id);
      if (ids.length<=3) throw new Error('offline');
      return stream([...evidence,frame(5,'run.completed')]);
    }
    return ok(item);
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.type(screen.getByLabelText('问数草稿'),active.content);
  await user.click(screen.getByRole('button',{name:'发送问题'}));
  await screen.findByText(/连接中断/);
  await user.click(screen.getByRole('button',{name:'发送问题'}));
  expect(await screen.findByText('根据审定指标')).toBeVisible();
  expect(new Set(ids).size).toBe(1);
});

it('keeps repeated questions tied to their own releases and distinguishes retrieval failures',async ()=>{
  const first = {...active,status:'completed',events:[...evidence,frame(5,'run.completed')]};
  const next = {...active,run_id:'r2',message_id:'m2',status:'failed',events:[
    frame(1,'session.ready',{release_id:'release-new',backend:'pg'}),
    frame(2,'tool.call',{tool:'search_knowledge',call_id:'tc_01'}),
    frame(3,'run.failed',{code:'RETRIEVAL_FAILED'}),
  ].map(e=>({...e,data:{...e.data,run_id:'r2',message_id:'m2'}}))};
  const user = start(url=>ok(url.pathname===root ? page : {...item,runs:[first,next]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByText('知识检索失败，请稍后重试。')).toBeVisible();
  expect(screen.getAllByText(active.content)).toHaveLength(2);
  await user.click(screen.getAllByText(/运行过程/)[1]);
  expect(screen.getByText(/release-new/)).toBeVisible();
  await user.click(screen.getByRole('button',{name:/查看引用/}));
  expect(screen.getByRole('dialog')).toHaveTextContent('release-old');
  expect(screen.getByRole('dialog')).not.toHaveTextContent('release-new');
  expect(screen.queryByText(/知识缺口/)).toBeNull();
});

it('allows another question after reauthorization despite a past revoked run',async ()=>{
  const prior = {...active,status:'failed',events:[...evidence,frame(5,'run.failed',{code:'ACCESS_REVOKED'})]};
  const user = start(url=>ok(url.pathname===root ? page : {...item,runs:[prior]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByText('本轮已中断，请重新提问。')).toBeVisible();
  await user.type(screen.getByLabelText('问数草稿'),'重新提问');
  expect(screen.getByRole('button',{name:'发送问题'})).toBeEnabled();
});

const note = {attachment_id:'att_note',filename:'note.txt',media_type:'text/plain',size_bytes:6};
it('creates a session before uploading a draft and deletes just that attachment',async ()=>{
  const writes:string[] = [];
  let uploaded:File|null = null;
  const user = start((url,method)=>{
    if (method==='POST') writes.push(url.pathname);
    return ok(method==='POST'?item:page);
  },(url,method,body)=>{
    if (method==='GET') return ok({items:[]});
    writes.push([method,url.pathname,url.searchParams.get('project_id')].join(' '));
    if (body instanceof FormData) uploaded = body.get('file') as File;
    return ok(note);
  });
  await user.type(await screen.findByLabelText('问数草稿'),'查看说明');
  await user.upload(screen.getByLabelText('添加附件'),new File(['说明'],'note.txt',{type:'text/plain'}));
  expect(await screen.findByText('note.txt')).toBeVisible();
  expect(uploaded).toMatchObject({name:'note.txt',size:6});
  expect(screen.getByLabelText('问数草稿')).toHaveValue('查看说明');
  await user.click(screen.getByRole('button',{name:'移除 note.txt'}));
  expect(screen.queryByText('note.txt')).toBeNull();
  expect(writes).toEqual([root,'POST '+root+'/s1/attachments kb_gamma','DELETE '+root+'/s1/attachments/att_note kb_gamma']);
});

const mySkill = {skill_id:'my_skill',name:'周报',version:3,enabled:true};
it('restores pending files and only sends enabled personal skills and attachment ids once', async ()=>{
  const posts:Record<string,unknown>[] = [];
  const user = start((url,_,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/messages')) {
      posts.push(body as Record<string,unknown>);
      const context = posts.length===1?{attachments:[note],skills:[{...mySkill,version:3}]}:{};
      return stream([frame(1,'session.ready',{release_id:'release-old',...context}), frame(2,'run.completed')]);
    }
    return ok(item);
  },url=>url.pathname.endsWith('/me/skills')?
    ok({items:[mySkill,{...mySkill,skill_id:'disabled',name:'已停用技能',enabled:false}]}):ok({items:[note]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByText('note.txt')).toBeVisible();
  expect(screen.queryByText('已停用技能')).toBeNull();
  await user.click(await askText(user, /本轮个人技能/));
  await user.click(screen.getByRole('checkbox',{name:/周报/}));
  const send = screen.getByRole('button',{name:'发送问题'});
  await user.type(screen.getByLabelText('问数草稿'),'查看附件');
  await user.click(send);
  expect(await screen.findByText(/已挂载/)).toHaveTextContent('note.txt');
  expect(screen.getByText(/已挂载/)).toHaveTextContent('周报 v3');
  expect(screen.getByRole('checkbox',{name:/周报/})).not.toBeChecked();
  expect(screen.queryByRole('button',{name:'移除 note.txt'})).toBeNull();
  await user.type(screen.getByLabelText('问数草稿'),'独立问题');
  await user.click(send);
  expect(posts).toHaveLength(2);
  expect(posts[0]).toMatchObject({attachments:['att_note'],active_personal_skill_ids:['my_skill']});
  expect(posts[1].attachments ?? []).toEqual([]);
  expect(posts[1].active_personal_skill_ids ?? []).toEqual([]);
});

it.each([
  [[],0,'附件不能为空'],
  [[],262145,'单个附件不能超过 256 KiB'],
  [[{...note,size_bytes:262144},{...note,attachment_id:'b',size_bytes:262144}],1,'附件合计不能超过 512 KiB'],
  [Array.from({length:5},(_,i)=>({...note,attachment_id:String(i)})),1,'最多选择 5 个附件'],
] as const)('rejects excessive or empty uploads locally with %s (%i bytes)',async (items,size,message)=>{
  let uploads = 0;
  const user = start(url=>ok(url.pathname===root?page:item),(url,method)=>{
    if (method==='POST') uploads++;
    return ok({items:url.pathname.endsWith('/me/skills')?[]:items});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.upload(screen.getByLabelText('添加附件'),new File([new Uint8Array(size)],'data.txt'));
  expect(screen.getByText(message)).toBeVisible();
  expect(uploads).toBe(0);
});

it('hides pending file names and cancels attachment edits when access is revoked',async ()=>{
  let finish!:(response:Response)=>void;
  const wait = new Promise<Response>(resolve=>{finish=resolve;});
  const user = start(url=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/events')) return wait;
    return ok({...item,runs:[active]});
  },url=>ok({items:url.pathname.endsWith('/me/skills')?[]:[note]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByText('note.txt')).toBeVisible();
  await act(async ()=>finish(new Response('',{status:403})));
  expect(await screen.findByText('已无权访问此会话。')).toBeVisible();
  expect(screen.queryByText('note.txt')).toBeNull();
  expect(screen.getByLabelText('添加附件')).toBeDisabled();
});

it('rejects late attachment results across projects without reusing the pending file',async ()=>{
  let finish!:(response:Response)=>void;
  const wait = new Promise<Response>(resolve=>{finish=resolve;});
  const user = start(url=>ok(url.pathname===root?
    url.searchParams.get('project_id')===project.project_id?page:{items:[],total:0}:item),
    (_,method)=>method==='POST'?wait:ok({items:[]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.upload(screen.getByLabelText('添加附件'),new File(['说明'],'note.txt'));
  const upload = vi.mocked(fetch).mock.calls.find(([,init])=>init?.body instanceof FormData);
  expect(upload?.[1]?.signal?.aborted).toBe(false);
  await user.click(screen.getByTestId('header-project-context'));
  await user.click(screen.getByTestId('project-option-dw_alpha'));
  await screen.findByLabelText('问数方言');
  expect(upload?.[1]?.signal?.aborted).toBe(true);
  await act(async ()=>finish(ok(note)));
  expect(screen.queryByText('note.txt')).toBeNull();
});

it('fails closed on a rejected attachment listing and restores only after an authorized retry',async ()=>{
  let reads = 0;
  const user = start(url=>ok(url.pathname===root?page:item),url=>{
    if (url.pathname.endsWith('/me/skills')) return ok({items:[]});
    return ++reads===1?new Response('other.txt',{status:500}):ok({items:[note]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.type(screen.getByLabelText('问数草稿'),'查看说明');
  expect(screen.getByRole('button',{name:'发送问题'})).toBeDisabled();
  expect(screen.queryByText('other.txt')).toBeNull();
  await user.click(screen.getByRole('button',{name:'重新加载附件'}));
  expect(await screen.findByText('note.txt')).toBeVisible();
  expect(screen.getByRole('button',{name:'发送问题'})).toBeEnabled();
});

it.each(['CHAT_SKILL_NOT_FOUND','CHAT_ATTACHMENT_NOT_FOUND'])('allows correcting stale context after %s without losing the question', async code=>{
  const user = start(url=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/messages')) {
      return new Response(JSON.stringify({code,message:'sensitive',request_id:'req_denied'}),{status:404});
    }
    return ok(item);
  },url=>ok({items:url.pathname.endsWith('/me/skills')?[mySkill]:[note]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('note.txt');
  await user.click(await askText(user, /本轮个人技能/));
  await user.click(screen.getByRole('checkbox',{name:/周报/}));
  await user.type(screen.getByLabelText('问数草稿'),'重新选择');
  await user.click(screen.getByRole('button',{name:'发送问题'}));
  expect(await screen.findByText(/请重新选择/)).toBeVisible();
  expect(screen.getByLabelText('问数草稿')).toBeEnabled();
  expect(screen.getByLabelText('问数草稿')).toHaveValue('重新选择');
  expect(screen.queryByText('sensitive')).toBeNull();
});

it('limits personal skills to five and requires a new choice after a version change',async ()=>{
  let version = 3;
  const user = start(()=>ok(page),()=>ok({
    items:Array.from({length:6},(_,i)=>({...mySkill,skill_id:'sk'+i,name:'周报'+i,version})),
  }));
  await user.type(await screen.findByLabelText('问数草稿'),'问题');
  await user.click(await askText(user, /本轮个人技能/));
  const choices = screen.getAllByRole('checkbox',{name:/周报/});
  for (const choice of choices.slice(0,5)) await user.click(choice);
  expect(choices[5]).toBeDisabled();
  version++;
  await goPersonalSettings(user);
  await user.click(await screen.findByTestId('btn-settings-return-workbench'));
  expect(await screen.findByText(/原选技能已变更/)).toBeVisible();
  expect(screen.getByRole('button',{name:'发送问题'})).toBeDisabled();
  await user.click(screen.getByRole('button',{name:'清空技能选择'}));
  expect(screen.getByRole('button',{name:'发送问题'})).toBeEnabled();
});

it('does not expose or submit malformed file metadata after restoring a session',async ()=>{
  const user = start(url=>ok(url.pathname===root?page:item),url=>ok({
    items:url.pathname.endsWith('/me/skills')?[]:[{...note,filename:'bad.txt',size_bytes:262145}],
  }));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.type(screen.getByLabelText('问数草稿'),'测试');
  expect(screen.queryByText('bad.txt')).toBeNull();
  expect(screen.getByRole('button',{name:'发送问题'})).toBeDisabled();
  expect(screen.getByRole('button',{name:'重新加载附件'})).toBeEnabled();
});

it('allows removal of an unsent attachment even after unbinding the model credential',async ()=>{
  const removals:string[] = [];
  const user = start(url=>ok(url.pathname===root?page:item),(url,method)=>{
    if (method==='DELETE') {
      removals.push(url.pathname);
      return ok(note);
    }
    return ok({items:url.pathname.endsWith('/me/skills')?[]:[note]});
  },false);
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:'移除 note.txt'}));
  expect(removals).toEqual([root+'/s1/attachments/att_note']);
  expect(screen.queryByText('note.txt')).toBeNull();
  expect(screen.getByRole('button',{name:'发送问题'})).toBeDisabled();
});

it('pins the selected skill version and reloads choices on a concurrent update',async ()=>{
  let version = 3;
  const posts:unknown[] = [];
  const user = start((url,_,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/messages')) {
      posts.push(body);
      version = 4;
      return new Response(JSON.stringify({code:'CHAT_SKILL_CHANGED',message:'changed',request_id:'req'}),{status:409});
    }
    return ok(item);
  },url=>ok({items:url.pathname.endsWith('/me/skills')?[{...mySkill,version}]:[]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.click(await askText(user, /本轮个人技能/));
  await user.click(screen.getByRole('checkbox',{name:/周报 v3/}));
  await user.type(screen.getByLabelText('问数草稿'),'问题');
  await user.click(screen.getByRole('button',{name:'发送问题'}));
  expect(posts[0]).toMatchObject({active_personal_skill_ids:['my_skill'],active_personal_skill_versions:{my_skill:3}});
  expect(await screen.findByText('个人技能版本已变更，请重新选择。')).toBeVisible();
  expect(await screen.findByRole('checkbox',{name:/周报 v4/})).not.toBeChecked();
  expect(screen.getByLabelText('问数草稿')).toHaveValue('问题');
});

it.each([true,false])('reconciles a send interrupted by switching sessions by request id (committed: %s)',async committed=>{
  let finish!:(response:Response)=>void;
  const wait = new Promise<Response>(resolve=>{finish=resolve;});
  const posts:Record<string,unknown>[] = [];
  const user = start((url,_,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/messages')) {
      posts.push(body as Record<string,unknown>);
      if (posts.length===1) return wait;
      return stream([...evidence,frame(5,'run.completed')]);
    }
    const previous = {...active,status:'completed',events:[...evidence,frame(5,'run.completed')],
      client_request_id:committed?posts[0]?.client_request_id:'another-request'};
    return ok({...item,runs:posts.length?[previous]:[]});
  },url=>ok({items:url.pathname.endsWith('/me/skills')?[mySkill]:[]}));
  const open = async ()=>{
    await user.click(await screen.findByRole('button',{name:'口径'}));
    await screen.findByRole('heading',{name:'口径'});
  };
  await open();
  await user.click(await askText(user, /本轮个人技能/));
  await user.click(screen.getByRole('checkbox',{name:/周报/}));
  await user.type(screen.getByLabelText('问数草稿'),active.content);
  await user.click(screen.getByRole('button',{name:'发送问题'}));
  await user.click(screen.getByRole('link',{name:'新建问数'}));
  await open();
  await act(async ()=>finish(stream([frame(1,'run.failed',{code:'ACCESS_REVOKED'})])));
  expect(await askText(user, /本轮个人技能/)).toHaveTextContent('已选 0/5');
  expect(screen.getByLabelText('问数草稿')).toHaveValue(committed?'':active.content);
  if (!committed) {
    await user.click(screen.getByRole('button',{name:/重试上次发送/}));
    expect(posts[1]).toEqual(posts[0]);
  } else {
    await user.type(screen.getByLabelText('问数草稿'),'下一轮');
    await user.click(screen.getByRole('button',{name:'发送问题'}));
    expect(posts[1].active_personal_skill_ids ?? []).toEqual([]);
    expect(posts[1].client_request_id).not.toBe(posts[0].client_request_id);
  }
});

it('does not discard edits made after a lost acknowledgement when the old request appears in history',async ()=>{
  let requestId = '';
  const user = start((url,_,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/messages')) {
      requestId = (body as {client_request_id:string}).client_request_id;
      throw new Error('lost');
    }
    return ok({...item,runs:requestId?[{...active,status:'completed',client_request_id:requestId,
      events:[...evidence,frame(5,'run.completed')]}]:[]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.type(screen.getByLabelText('问数草稿'),active.content);
  await user.click(screen.getByRole('button',{name:'发送问题'}));
  await screen.findByText(/连接中断/);
  await user.type(screen.getByLabelText('问数草稿'),'新草稿');
  await user.click(screen.getByRole('link',{name:'新建问数'}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('根据审定指标');
  expect(screen.getByLabelText('问数草稿')).toHaveValue(active.content+'新草稿');
});

const shared = {
  project_id:project.project_id, share_id:'share-1',release_id:'release-old',
  question_summary:'指标口径是什么',answer_summary:'按审定口径汇总',
  created_at:new Date().toISOString(),expires_at:new Date(Date.now()+86400000).toISOString(),
};
const sharedPath = '/api/v1/chat/shares/share-1';
const completed = {...active,status:'completed',events:[...evidence,frame(5,'run.completed')]};

const previewData = {question_summary:shared.question_summary,answer_summary:shared.answer_summary,release_id:shared.release_id,preview_digest:'verified'};

it('previews a server summary and submits only the bound turn, digest and expiry',async ()=>{
  const writes:unknown[] = [];
  const previews:unknown[] = [];
  const user = start((url,method,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/share-preview')) {
      previews.push([url.search,method,body]);
      return ok(previewData);
    }
    if (method==='PATCH') writes.push(body);
    return ok({...item,runs:[completed],shares:writes.length?[shared]:[]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:'分享本轮摘要'}));
  expect(screen.queryByLabelText('问题摘要')).toBeNull();
  expect(screen.queryByLabelText('回答摘要')).toBeNull();
  expect(await screen.findByLabelText('分享有效期')).toHaveValue('7');
  expect(previews).toEqual([['?project_id=kb_gamma','POST',{message_id:'m1'}]]);
  await user.selectOptions(screen.getByLabelText('分享有效期'),'1');
  expect(writes).toEqual([]);
  const preview = screen.getByRole('dialog');
  expect(preview).toHaveTextContent(shared.answer_summary);
  expect(preview).not.toHaveTextContent(active.content);
  expect(preview).not.toHaveTextContent('第十五行原文');
  await user.click(screen.getByRole('button',{name:'生成并复制链接'}));
  expect(writes).toEqual([{share:{message_id:'m1',expires_days:1,preview_digest:'verified'}}]);
  expect(await screen.findByText('分享链接已复制')).toBeVisible();
  expect(await navigator.clipboard.readText()).toBe(window.location.origin+'/p/kb_gamma?share=share-1');
  expect(await screen.findByRole('button',{name:'复制分享链接'})).toBeVisible();
});

it.each(['','/governance'])('pins another row without selecting it on %s',async route=>{
  const other = {...item,session_id:'s2',title:'另一会话',pinned:false};
  const writes:unknown[] = [];
  let details = 0;
  const user = start((url,method,body)=>{
    if (url.pathname===root) return ok({...page,items:[item,other]});
    if (method==='PATCH') {
      writes.push([url.pathname,url.search,body]);
      return ok(Object.assign(other,body));
    }
    details++;
    return ok(item);
  },undefined,true,route);
  if (!route) {
    await user.click(await screen.findByRole('button',{name:'口径'}));
    await screen.findByRole('heading',{name:'口径'});
    await user.type(screen.getByLabelText('问数草稿'),'保留草稿');
  }
  for (const label of ['置顶','取消置顶']) {
    await user.click(await screen.findByRole('button',{name:'另一会话的会话操作'}));
    await user.click(screen.getByRole('button',{name:label}));
  }
  expect(writes).toEqual([true,false].map(pinned=>[root+'/s2','?project_id=kb_gamma',{pinned}]));
  expect(details).toBe(route?0:1);
  if (!route) expect(screen.getByLabelText('问数草稿')).toHaveValue('保留草稿');
});

it('reads another session for sharing and archives it without interrupting my SSE',async ()=>{
  const other = {...item,session_id:'s2',title:'另一会话'};
  let archived = false;
  const user = start((url,method)=>{
    if (url.pathname===root) return ok({...page,items:archived?[item]:[item,other]});
    if (url.pathname.endsWith('/events')) return stream([],true);
    if (url.pathname===root+'/s2/share-preview') return ok(previewData);
    if (url.pathname===root+'/s2') {
      if (method==='PATCH') archived=true;
      return ok({...other,lifecycle:archived?'archived':'active',runs:[{...completed,events:completed.events.map(frame=>({...frame,data:{...frame.data,session_id:'s2'}}))}]});
    }
    return ok({...item,runs:[active]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('根据审定指标');
  const signal = vi.mocked(fetch).mock.calls.find(([path])=>String(path).includes('/events?'))?.[1]?.signal;
  await user.click(screen.getByRole('button',{name:'另一会话的会话操作'}));
  await user.click(screen.getAllByRole('button',{name:'分享'})[0]);
  await screen.findByText(shared.answer_summary);
  await user.keyboard('{Escape}');
  await user.click(screen.getByRole('button',{name:'另一会话的会话操作'}));
  await user.click(screen.getAllByRole('button',{name:'归档'})[0]);
  expect(archived).toBe(true);
  expect(signal?.aborted).toBe(false);
  expect(screen.getByRole('heading',{name:'口径'})).toBeVisible();
  expect(vi.mocked(fetch).mock.calls.some(([path])=>String(path).includes('s2/attachments'))).toBe(false);
});

it.each(['s1','s2'])('cross-page deletion only cancels the matching late selection of %s',async saved=>{
  const key='chat-selection:'+JSON.stringify(['u1','login','kb_gamma',true]);
  sessionStorage.setItem(key,saved);
  const other={...item,session_id:'s2',title:'保留会话'};
  let finishDelete!:(response:Response)=>void;
  let finishRead!:(response:Response)=>void;
  const deletion=new Promise<Response>(resolve=>{finishDelete=resolve;});
  const read=new Promise<Response>(resolve=>{finishRead=resolve;});
  let deleted=false;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok({...page,items:deleted?[other]:[item,other]});
    if(method==='DELETE') return deletion;
    return read;
  },undefined,true,'/settings');
  await user.click(await screen.findByRole('button',{name:'口径的会话操作'}));
  await user.click(screen.getByText('删除'));
  await user.click(screen.getByText('确认永久删除'));
  await user.click(screen.getByRole('link',{name:'返回问数'}));
  await screen.findByText('正在处理会话…');
  deleted=true;
  await act(async()=>finishDelete(ok(item)));
  await act(async()=>finishRead(ok(saved==='s1'?{...item,runs:[completed]}:other)));
  if(saved==='s1') {
    expect(sessionStorage.getItem(key)).toBeNull();
    expect(await askControl(user, '会话名称')).toBeVisible();
    expect(screen.queryByText('根据审定指标')).toBeNull();
    expect(vi.mocked(fetch).mock.calls.some(([url])=>String(url).includes('/s1/attachments'))).toBe(false);
  } else {
    expect(await screen.findByRole('heading',{name:'保留会话'})).toBeVisible();
    expect(sessionStorage.getItem(key)).toBe('s2');
  }
});

it.each([true,false])('cross-page archive reconciles a paused run when return happens first=%s',async returnFirst=>{
  let finish!:(response:Response)=>void;
  const patch=new Promise<Response>(resolve=>{finish=resolve;});
  const archived={...item,lifecycle:'archived',runs:[]};
  let done=false;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    if(url.pathname.endsWith('/events')) return stream([],true);
    if(method==='PATCH') return patch;
    return ok(done?archived:{...item,runs:[active]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('停止生成');
  await goPersonalSettings(user);
  await user.click(await screen.findByRole('button',{name:'口径的会话操作'}));
  await user.click(screen.getByText('归档'));
  const back=()=>user.click(screen.getByRole('link',{name:'返回问数'}));
  if(returnFirst) {
    await back();
    await screen.findByText('停止生成');
  }
  done=true;
  await act(async()=>finish(ok(archived)));
  if(!returnFirst) await back();
  await waitFor(()=>expect(screen.getByRole('button',{name:'恢复会话'})).toBeEnabled());
  expect(screen.queryByText('停止生成')).toBeNull();
});

it.each(['置顶','取消置顶','归档'])('rejects unchanged row readback after an uncertain %s',async action=>{
  const unchanged={...item,pinned:action==='取消置顶'};
  let reads=0;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok({...page,items:[unchanged]});
    if(method==='PATCH') return new Response('',{status:408});
    reads++;
    return ok(unchanged);
  },undefined,true,'/governance');
  await user.click(await screen.findByRole('button',{name:'口径的会话操作'}));
  await user.click(screen.getByRole('button',{name:action}));
  expect(await screen.findByText(/未确认变更/)).toBeVisible();
  expect(reads).toBe(1);
  await user.click(screen.getByRole('button',{name:'口径的会话操作'}));
  expect(screen.getByRole('button',{name:action})).toBeEnabled();
});

it('keeps an uncertain rename editable until readback confirms the requested title',async()=>{
  let writes=0;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    if(method==='PATCH') {writes++;return new Response('',{status:504});}
    return ok(writes===1?item:{...item,title:'口径乙'});
  });
  await user.click(await screen.findByRole('button',{name:'口径的会话操作'}));
  await user.click(screen.getByText('改名'));
  await user.type(screen.getByLabelText('新名称'),'乙');
  await user.click(screen.getByText('保存名称'));
  expect(screen.getByLabelText('新名称')).toHaveValue('口径乙');
  expect(within(screen.getByRole('dialog')).getByRole('alert')).toHaveTextContent('未确认');
  await user.click(screen.getByText('保存名称'));
  expect(screen.queryByLabelText('新名称')).toBeNull();
  expect(writes).toBe(2);
});

it('opens the latest turn from the header and restores focus to its evidence button', async () => {
  vi.stubGlobal('innerWidth',1366);
  const latest = {...completed,content:'最新一轮问题',message_id:'m2',run_id:'r2',
    events:completed.events.map(e=>({...e,data:{...e.data,message_id:'m2',run_id:'r2'}}))};
  const user=start(url=>ok(url.pathname===root?page:{...item,runs:[completed,latest]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  const button=await screen.findByRole('button',{name:'查看依据',pressed:false});
  expect(screen.queryByRole('button',{name:/查政策|看定义|核依据/})).toBeNull();
  await user.click(button);
  const pane=screen.getByRole('complementary',{name:'本轮引用'});
  expect(pane).toHaveTextContent(latest.content);
  expect(pane).not.toHaveTextContent(completed.content);
  expect(button).toHaveAttribute('aria-pressed','true');
  await user.click(within(pane).getByRole('button',{name:'关闭依据'}));
  expect(button).toHaveFocus();
  expect(button).toHaveAttribute('aria-pressed','false');
  const first=screen.getAllByRole('button',{name:/查看引用/})[0];
  await user.click(first);
  await user.click(button);
  expect(first).toHaveFocus();
  expect(screen.queryByRole('complementary',{name:'本轮引用'})).toBeNull();
});

it('shows desktop evidence alongside the chat, switching to a trapped drawer at 1120px',async ()=>{
  vi.stubGlobal('innerWidth',1121);
  const user = start(url=>ok(url.pathname===root?page:{...item,runs:[completed]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  const trigger = await screen.findByRole('button',{name:/查看引用/});
  await user.click(trigger);
  expect(screen.getByRole('complementary',{name:'本轮引用'})).toHaveTextContent('release-old');
  expect(screen.queryByRole('dialog')).toBeNull();
  vi.stubGlobal('innerWidth',1120);
  fireEvent(window,new Event('resize'));
  expect(screen.getByRole('dialog')).toHaveTextContent('第十五行原文');
  await user.tab({shift:true});
  expect(screen.getByText('查看原文详情')).toHaveFocus();
  await user.keyboard('{Escape}');
  expect(trigger).toHaveFocus();
});

it('focuses desktop evidence, respects the top modal and restores focus on window Escape',async()=>{
  vi.stubGlobal('innerWidth',1440);
  const user=start(url=>ok(url.pathname===root?page:{...item,runs:[completed]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  const trigger=await screen.findByRole('button',{name:/查看引用/});
  await user.click(trigger);
  const heading=screen.getByRole('heading',{name:'本轮引用'});
  expect(heading).toHaveFocus();
  await user.click(screen.getByRole('button',{name:'改名'}));
  await user.keyboard('{Escape}');
  expect(heading).toBeVisible();
  await user.click(screen.getByLabelText('问数草稿'));
  await user.keyboard('{Escape}');
  expect(heading).not.toBeInTheDocument();
  expect(trigger).toHaveFocus();
});

it('renders the historical citation display name alongside its immutable ref and location',async()=>{
  const history={...completed,events:completed.events.map(e=>e.event!=='tool.result'?e:{...e,data:{...e.data,citations:[
    {id:'ok',zone:'C',release_id:'release-old',ref:'metric:old',display_name:'历史指标名',excerpt:'旧定义',source_path:'old.yaml',anchor:'old'},
    {id:'bad',zone:'C',release_id:'release-old',ref:'metric:bad',display_name:{},excerpt:'非法引用'},
  ]}})};
  const user=start(url=>ok(url.pathname===root?page:{...item,runs:[history]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:/查看引用/}));
  const drawer=screen.getByRole('dialog');
  for(const text of ['历史指标名','metric:old','old.yaml · old']) expect(drawer).toHaveTextContent(text);
  expect(drawer).not.toHaveTextContent('非法引用');
});

it('defaults to the newest turn and discards its delayed preview after switching',async ()=>{
  const latest = {...completed,message_id:'m2',run_id:'r2',events:completed.events.map(e=>({...e,data:{...e.data,message_id:'m2',run_id:'r2'}}))};
  const seen:string[] = [];
  let finish!:(response:Response)=>void;
  const delayed = new Promise<Response>(resolve=>{finish=resolve;});
  const user = start((url,_,body)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/share-preview')) {
      const mid = (body as {message_id:string}).message_id;
      seen.push(mid);
      return mid==='m2'?delayed:ok(previewData);
    }
    return ok({...item,runs:[completed,latest]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:'分享'}));
  expect(await screen.findByLabelText('选择分享轮次')).toHaveValue('m2');
  expect(screen.queryByText('生成并复制链接')).toBeNull();
  await user.selectOptions(screen.getByLabelText('选择分享轮次'),'m1');
  await screen.findByText(shared.answer_summary);
  await act(async()=>finish(ok({...previewData,answer_summary:'迟到的摘要'})));
  expect(screen.queryByText('迟到的摘要')).toBeNull();
  expect(seen).toEqual(['m2','m1']);
  await user.keyboard('{Escape}');
  await user.click(screen.getAllByText('分享本轮摘要')[0]);
  expect(await screen.findByLabelText('选择分享轮次')).toHaveValue('m1');
});

it('renames, archives, restores and deletes an inactive row without replacing the open draft',async ()=>{
  let other:typeof item|null = {...item,session_id:'s2',title:'另一会话'};
  const user = start((url,method,body)=>{
    if (url.pathname===root) return ok({...page,items:[item,other].filter(r=>r?.lifecycle===url.searchParams.get('lifecycle'))});
    if (url.pathname===root+'/s1') return ok(item);
    if (method==='DELETE') { const removed = other;other=null;return ok(removed); }
    return ok(other={...other!,...body as object});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.type(screen.getByLabelText('问数草稿'),'继续编辑');
  async function menu(name:string,action:string) {
    await user.click(await screen.findByRole('button',{name:name+'的会话操作'}));
    await user.click(within(screen.getByRole('group',{name:'会话操作'})).getByRole('button',{name:action}));
  }
  await menu('另一会话','改名');
  await user.type(screen.getByLabelText('新名称'),'乙');
  await user.click(screen.getByText('保存名称'));
  await menu('另一会话乙','归档');
  await openSessionFilter(user);
  await user.click(screen.getByRole('button',{name:'已归档'}));
  await menu('另一会话乙','恢复');
  await user.click(screen.getByRole('button',{name:'活跃'}));
  await menu('另一会话乙','删除');
  expect(other).not.toBeNull();
  await user.click(screen.getByText('确认永久删除'));
  expect(other).toBeNull();
  expect(screen.getByLabelText('问数草稿')).toHaveValue('继续编辑');
});

it('archives the selected row into read-only history and returns to new chat on deletion',async ()=>{
  let current={...item};
  let removed=false;
  const user=start((url,method,body)=>{
    if(url.pathname===root) return ok({...page,items:!removed && current.lifecycle===url.searchParams.get('lifecycle')?[current]:[]});
    if(method==='PATCH') current={...current,...body as object};
    if(method==='DELETE') removed=true;
    return ok(current);
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.click(screen.getByRole('button',{name:'口径的会话操作'}));
  await user.click(within(screen.getByRole('group',{name:'会话操作'})).getByText('归档'));
  expect(await screen.findByText(/已归档，只能查看/)).toBeVisible();
  expect(screen.queryByRole('button',{name:/查政策|看定义|核依据/})).toBeNull();
  expect(screen.getByLabelText('问数草稿')).toBeDisabled();
  await user.click(await screen.findByRole('button',{name:'口径的会话操作'}));
  const menu = within(screen.getByRole('group',{name:'会话操作'}));
  expect(menu.queryByText('分享')).toBeNull();
  expect(menu.getByText('恢复')).toBeVisible();
  await user.click(menu.getByText('删除'));
  await user.click(screen.getByText('确认永久删除'));
  expect(await askControl(user, '会话名称')).toBeVisible();
});

it('keeps unsafe turns out of the share form and never substitutes private text',async ()=>{
  const user=start((url,method)=>{
    if (method==='POST') return new Response(JSON.stringify({code:'CHAT_SHARE_UNSAFE'}),{status:422});
    return ok(url.pathname===root?page:{...item,runs:[completed]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:'分享本轮摘要'}));
  await screen.findByText(/本轮没有可安全分享/);
  const modal=screen.getByRole('dialog');
  expect(modal).not.toHaveTextContent(active.content);
  expect(modal).not.toHaveTextContent('根据审定指标');
  expect(within(modal).queryByRole('textbox')).toBeNull();
  expect(within(modal).queryByText('生成并复制链接')).toBeNull();
});

it.each(['concurrent','uncertain','stale','clipboard'])('handles %s during link creation',async mode=>{
  let previews = 0;
  let writes = 0;
  const user = start((url,method)=>{
    if (url.pathname===root) return ok(page);
    if (url.pathname.endsWith('/share-preview')) return ok({...previewData,preview_digest:String(++previews)});
    if (method==='PATCH') {
      writes++;
      if (mode==='uncertain') return new Response('',{status:504});
      if (mode==='stale') return new Response(JSON.stringify({code:'CHAT_SHARE_PREVIEW_STALE'}),{status:409});
    }
    return ok({...item,runs:[completed],shares:!writes?[]:mode==='concurrent'?[shared,{...shared,share_id:'other'}]:[shared]});
  });
  const copy = vi.spyOn(navigator.clipboard,'writeText').mockRejectedValue(new Error('denied'));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:'分享'}));
  await user.click(await screen.findByRole('button',{name:'生成并复制链接'}));
  if (mode==='stale') {
    await screen.findByText(/预览已变化/);
    expect(previews).toBe(2);
  } else if (mode==='clipboard') {
    await screen.findByText(/请手动复制/);
    expect(screen.getByLabelText('分享链接')).toHaveFocus();
  } else if (mode==='concurrent') {
    expect(await screen.findAllByLabelText('分享链接')).toHaveLength(2);
    expect(screen.getByText(/无法唯一确定/)).toBeVisible();
  } else {
    expect(await screen.findByText(/已回读链接/)).toBeVisible();
    expect(screen.getByLabelText('分享链接')).toBeVisible();
  }
  expect(writes).toBe(1);
  expect(copy).toHaveBeenCalledTimes(mode==='clipboard'?1:0);
  expect(screen.queryByText(/已复制/)).toBeNull();
  copy.mockRestore();
});

it('copies only a scoped workbench URL and revokes the selected share',async ()=>{
  const deletes:URL[] = [];
  const stale = {...shared,share_id:'expired',question_summary:'已过期',expires_at:new Date(Date.now()-1000).toISOString()};
  const user = start((url,method)=>{
    if (method==='DELETE') {
      deletes.push(url);
      return ok(shared);
    }
    if (url.pathname===root) return ok(page);
    return ok({...item,shares:[shared,stale,{...shared,project_id:'dw_alpha',question_summary:'别的项目'}]});
  },undefined,true,'?project_id=dw_alpha&other=no');
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:'管理链接'}));
  await user.click(await screen.findByRole('button',{name:'复制分享链接'}));
  expect(await navigator.clipboard.readText()).toBe(window.location.origin+'/p/kb_gamma?share=share-1');
  expect(screen.queryByText(/别的项目|已过期/)).toBeNull();
  await user.click(screen.getByRole('button',{name:'撤销分享'}));
  expect(deletes).toHaveLength(0);
  await user.click(screen.getByRole('button',{name:'确认撤销'}));
  expect(deletes.map(url=>url.pathname+url.search)).toEqual([sharedPath+'?project_id=kb_gamma']);
  expect(screen.getByRole('button',{name:'分享其他轮次'})).toHaveFocus();
  expect(screen.queryByRole('button',{name:'复制分享链接'})).toBeNull();
});

it('opens a link without restoring private history, and removes the summary on loss of access',async ()=>{
  const reads:string[] = [];
  const scope = JSON.stringify(['u1','login','kb_gamma',true]);
  window.sessionStorage.setItem('chat-selection:'+scope,'s1');
  let revoked = false;
  start(url=>{
    reads.push(url.pathname+url.search);
    if (url.pathname!==sharedPath) return ok(url.pathname===root?page:item);
    if (revoked) return new Response('sensitive',{status:404});
    return ok({...shared,content:'不能展示的原文',attachments:[note],sql:'SELECT hidden'});
  },undefined,true,'?share=share-1');
  expect(await screen.findByText(shared.answer_summary)).toBeVisible();
  expect(screen.getByText(shared.question_summary)).toBeVisible();
  expect(screen.queryByText(/不能展示的原文|note.txt|SELECT hidden/)).toBeNull();
  expect(screen.queryByLabelText('搜索会话')).toBeNull();
  expect(screen.queryByLabelText('问数草稿')).toBeNull();
  expect(reads).toEqual([sharedPath+'?project_id=kb_gamma']);
  revoked = true;
  await act(async ()=>{ window.dispatchEvent(new Event('focus')); });
  expect(await screen.findByText('分享已失效或无权访问。')).toBeVisible();
  expect(screen.queryByText(shared.answer_summary)).toBeNull();
  expect(screen.queryByRole('button',{name:'克隆到我的会话'})).toBeNull();
});

it.each(['?share=','?share=one&share=two','?share=../x','?share=share-1&project_id=dw_alpha'])(
  'does not send ambiguous or malformed share query %s to the server',async search=>{
    const reads:string[] = [];
    start(url=>{reads.push(url.pathname);return ok(page);},undefined,true,search);
    expect(await screen.findByText('分享链接无效。')).toBeVisible();
    expect(reads).toEqual([]);
  });

it('clones only the fixed summaries into a new private chat using my selected pi configuration',async ()=>{
  const writes:unknown[] = [];
  const summary = {release_id:shared.release_id,question_summary:shared.question_summary,answer_summary:shared.answer_summary};
  const cloned = {...item,session_id:'mine',title:'分享问答',shared_summary:summary};
  const user = start((url,method,body)=>{
    if (url.pathname===sharedPath) return ok({...shared,agent_runner:'other',model_id:'secret-model'});
    if (method==='POST') writes.push([url.pathname+url.search,body]);
    if (url.pathname===root) return ok({items:[cloned],total:1});
    return ok(cloned);
  },undefined,true,'?share=share-1');
  await user.selectOptions(await screen.findByLabelText('克隆问数模型'),'vision');
  await user.selectOptions(screen.getByLabelText('克隆思考档位'),'high');
  await user.click(screen.getByRole('button',{name:'克隆到我的会话'}));
  expect(await screen.findByRole('heading',{name:'分享问答'})).toBeVisible();
  expect(writes).toEqual([[sharedPath+'/clone?project_id=kb_gamma',{agent_runner:'pi',model_id:'vision',thinking_level:'high'}]]);
  expect(window.location.search).toBe('');
  expect(screen.getByText(shared.answer_summary)).toBeVisible();
  expect(screen.getByLabelText('问数草稿')).toHaveValue('');
  await user.type(screen.getByLabelText('问数草稿'),'追问');
  expect(screen.getByRole('button',{name:'发送问题'})).toBeEnabled();
});

it('clears the previously loaded snapshot if cloning is no longer authorized',async ()=>{
  const user = start((_,method)=>method==='POST'?new Response('',{status:404}):ok(shared),undefined,true,'?share=share-1');
  await user.click(await screen.findByRole('button',{name:'克隆到我的会话'}));
  expect(await screen.findByText('分享已失效或无权访问。')).toBeVisible();
  expect(screen.queryByText(shared.answer_summary)).toBeNull();
  expect(screen.queryByRole('button',{name:'克隆到我的会话'})).toBeNull();
});

it.each([{project_id:'dw_alpha'},{share_id:'other'},{expires_at:'bad-time'},{expires_at:new Date(0).toISOString()}])(
  'rejects invalid or mismatched snapshot metadata %j',async overrides=>{
    start(()=>ok({...shared,...overrides}),undefined,true,'?share=share-1');
    expect(await screen.findByText('分享已失效或无权访问。')).toBeVisible();
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
    expect(screen.queryByRole('button',{name:'克隆到我的会话'})).toBeNull();
  });

it('aborts a shared read when changing project and never forwards its query to the next project',async ()=>{
  let finish!:(response:Response)=>void;
  const wait = new Promise<Response>(resolve=>{finish=resolve;});
  const urls:URL[] = [];
  const user = start(url=>{
    urls.push(url);
    return url.pathname===sharedPath?wait:ok({items:[],total:0});
  },undefined,true,'?share=share-1');
  await screen.findByText('正在读取分享…');
  await waitFor(()=>expect(urls.some(url=>url.pathname===sharedPath)).toBe(true));
  const first = vi.mocked(fetch).mock.calls.find(([url])=>String(url).startsWith(sharedPath));
  expect(first?.[1]?.cache).toBe('no-store');
  await user.click(screen.getByTestId('header-project-context'));
  await user.click(screen.getByTestId('project-option-dw_alpha'));
  await screen.findByLabelText('问数方言');
  expect(first?.[1]?.signal?.aborted).toBe(true);
  await act(async ()=>finish(ok(shared)));
  expect(screen.queryByText(shared.answer_summary)).toBeNull();
  expect(window.location.search).toBe('');
  expect(urls.filter(url=>url.pathname===sharedPath).map(url=>url.search)).toEqual(['?project_id=kb_gamma']);
});

it('does not expose a share action for a failed or stopped run',async ()=>{
  const failed = {...active,status:'failed',events:[...evidence,frame(5,'run.failed')]};
  const user = start(url=>ok(url.pathname===root?page:{...item,runs:[failed]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('根据审定指标');
  expect(screen.queryByRole('button',{name:'分享本轮摘要'})).toBeNull();
});

it.each([0,503])('hides a summary and offers retry on temporary failure %i',async status=>{
  let failed = false;
  const user = start(()=>{
    if (failed && !status) throw new Error('offline');
    return failed?new Response('temporary',{status}):ok(shared);
  },undefined,true,'?share=share-1');
  await screen.findByText(shared.answer_summary);
  failed = true;
  await act(async ()=>{window.dispatchEvent(new Event('focus'));});
  expect(screen.queryByText(shared.answer_summary)).toBeNull();
  expect(screen.queryByText('分享已失效或无权访问。')).toBeNull();
  failed = false;
  await user.click(screen.getByRole('button',{name:'重新读取分享'}));
  expect(await screen.findByText(shared.answer_summary)).toBeVisible();
});

it('bounds the display time during a stalled authorization refresh and ignores its late success',async ()=>{
  vi.useFakeTimers();
  try {
    let reads = 0;
    let finish!:(response:Response)=>void;
    const wait = new Promise<Response>(resolve=>{finish=resolve;});
    await act(async ()=>{start(()=>++reads===1?ok(shared):wait,undefined,true,'?share=share-1');});
    expect(screen.getByText(shared.answer_summary)).toBeVisible();
    await act(async ()=>{await vi.advanceTimersByTimeAsync(26000);});
    expect(reads).toBe(2);
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
    expect(screen.getByRole('button',{name:'重新读取分享'})).toBeEnabled();
    await act(async ()=>finish(ok(shared)));
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it.each(['row','header'])('manages archived links without preview or creation from %s',async entry=>{
  const archived={...item,lifecycle:'archived',shares:[shared]};
  const methods:string[]=[];
  const user=start((url,method)=>{
    if(url.pathname===root) return ok({...page,items:url.searchParams.get('lifecycle')==='archived'?[archived]:[]});
    methods.push(method);
    return ok(method==='DELETE'?shared:archived);
  });
  await openSessionFilter(user);
  await user.click(await screen.findByRole('button',{name:'已归档'}));
  await user.click(await screen.findByRole('button',{name:entry==='row'?'口径的会话操作':'口径'}));
  await user.click(await screen.findByRole('button',{name:'管理链接'}));
  await user.click(await screen.findByText('复制分享链接'));
  expect(await navigator.clipboard.readText()).toContain('?share=share-1');
  expect(screen.queryByText('分享其他轮次')).toBeNull();
  expect(screen.queryByText('生成并复制链接')).toBeNull();
  await user.click(screen.getByText('撤销分享'));
  await user.click(screen.getByText('确认撤销'));
  expect(screen.queryByLabelText('分享链接')).toBeNull();
  expect(methods).toEqual(['GET','DELETE']);
});

it.each(['lost','wrong-scope','offline','malformed','network'])('rechecks uncertain revocation and prevents stale copies on %s',async mode=>{
  let reads=0;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    if(method==='DELETE') {
      if (mode==='malformed') return ok({...shared,share_id:'other'});
      if (mode==='network') throw new Error('network');
      return new Response('',{status:504});
    }
    reads++;
    if(reads===1) return ok({...item,shares:[shared]});
    if(reads===2 && mode==='wrong-scope') return ok({...item,session_id:'other',shares:[]});
    if(reads===2 && ['offline','malformed','network'].includes(mode)) throw new Error('offline');
    return ok({...item,shares:[]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:'管理链接'}));
  await user.click(await screen.findByText('撤销分享'));
  await user.click(screen.getByText('确认撤销'));
  if(mode!=='lost') {
    expect(screen.getByText('复制分享链接')).toBeDisabled();
    expect(screen.queryByLabelText('分享链接')).toBeNull();
    await user.click(screen.getByText('重新核对链接'));
  }
  expect(await screen.findByText('暂无有效链接。')).toBeVisible();
  expect(screen.queryByText('复制分享链接')).toBeNull();
  expect(reads).toBe(mode==='lost'?2:3);
});

it('retries a failed turn preview in compose even with existing links',async()=>{
  let previews=0;
  const user=start(url=>{
    if(url.pathname===root) return ok(page);
    if(url.pathname.endsWith('/share-preview')) return ++previews===1?new Response('',{status:503}):ok(previewData);
    return ok({...item,shares:[shared],runs:[completed]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByText('分享本轮摘要'));
  await user.click(await screen.findByText('重新读取'));
  expect(await screen.findByText('生成并复制链接')).toBeEnabled();
  expect(previews).toBe(2);
});

it.each([200,404])('moves focus after confirmed revocation and reports uncertainty on HTTP %i',async status=>{
  const user = start((url,method)=>{
    if (method==='DELETE') return status===200?ok(shared):new Response('',{status});
    return ok(url.pathname===root?page:{...item,shares:[shared,{...shared,share_id:'second'}]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('heading',{name:'口径'});
  await user.click(await screen.findByRole('button',{name:'管理链接'}));
  await user.click(screen.getAllByRole('button',{name:'撤销分享'})[0]);
  await user.click(screen.getByRole('button',{name:'确认撤销'}));
  if (status===200) {
    expect(screen.getByRole('button',{name:'复制分享链接'})).toHaveFocus();
  } else {
    expect(screen.getByText(/未能确认撤销/)).toBeVisible();
    expect(screen.getAllByRole('button',{name:'撤销分享'})).toHaveLength(2);
  }
});

it('keeps a hidden snapshot masked until foreground authorization succeeds again',async ()=>{
  let reads = 0;
  let finish!:(response:Response)=>void;
  const wait = new Promise<Response>(resolve=>{finish=resolve;});
  const hidden = vi.spyOn(document,'hidden','get').mockReturnValue(false);
  try {
    start(()=>++reads===1?ok(shared):wait,undefined,true,'?share=share-1');
    await screen.findByText(shared.question_summary);
    hidden.mockReturnValue(true);
    await act(async ()=>{document.dispatchEvent(new Event('visibilitychange'));});
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
    hidden.mockReturnValue(false);
    await act(async ()=>{document.dispatchEvent(new Event('visibilitychange'));});
    expect(reads).toBe(2);
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
    await act(async ()=>finish(ok(shared)));
    expect(screen.getByText(shared.answer_summary)).toBeVisible();
  } finally {
    hidden.mockRestore();
  }
});

it('submits only the correction and a cited target against its own completed message',async ()=>{
  const writes:unknown[] = [];
  const user = start((url,method,body)=>{
    if (url.pathname===root) return ok(page);
    if (method==='POST') {
      writes.push([url.pathname+url.search,body]);
      return ok({item_id:'fix_01',channel:'correction',auto_draft_triggered:false});
    }
    return ok({...item,runs:[completed]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:'就地提纠错'}));
  expect(screen.getByRole('button',{name:'提交纠错'})).toBeDisabled();
  expect(screen.queryByRole('option',{name:/policy.md/})).toBeNull();
  await user.selectOptions(screen.getByLabelText('纠错目标'),'metric:air__net_sales_amt');
  await user.type(screen.getByLabelText('纠错原因'),'未考虑退票');
  await user.type(screen.getByLabelText('期望定义'),'排除退票');
  await user.dblClick(screen.getByRole('button',{name:'提交纠错'}));
  expect(await screen.findByText(/fix_01/)).toHaveTextContent('未触发');
  expect(writes).toEqual([[root+'/s1/corrections?project_id=kb_gamma',{
    message_id:'m1',target_entity_ref:'metric:air__net_sales_amt',reason:'未考虑退票',expected_definition:'排除退票',
  }]]);
});

it('restores a reported gap without creating a second record or exposing tool payloads',async ()=>{
  const writes:string[] = [];
  const gap = frame(4,'gap.reported',{gap_id:'GAP-24',reason:'净出票量因依赖字段缺失已隔离',missing_terms:['联运分摊毛利'],message:'private tool payload'});
  const run = {...active,status:'completed',events:[...evidence.slice(0,3),gap,frame(5,'run.completed')]};
  const user = start((url,method)=>{
    if (method!=='GET') writes.push(method);
    return ok(url.pathname===root?page:{...item,runs:[run]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByText(/知识缺口 GAP-24/)).toBeVisible();
  expect(screen.getByText('净出票量因依赖字段缺失已隔离')).toBeVisible();
  expect(screen.queryByText(/原始出票张数/)).toBeNull();
  expect(screen.queryByText('private tool payload')).toBeNull();
  expect(writes).toEqual([]);
});

it('keeps correction fields on validation failure and does not assume a target',async()=>{
  const writes:unknown[]=[];
  const user=start((url,method,body)=>{
    if(method!=='POST') return ok(url.pathname===root?page:{...item,runs:[completed]});
    writes.push(body);
    return new Response('',{status:422});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByRole('button',{name:'就地提纠错'}));
  await user.type(screen.getByLabelText('纠错原因'),'原定义不准确');
  await user.type(screen.getByLabelText('期望定义'),'排除退票');
  await user.click(screen.getByRole('button',{name:'提交纠错'}));
  expect(await screen.findByText('请检查纠错内容与目标。')).toBeVisible();
  expect(screen.getByLabelText('期望定义')).toHaveValue('排除退票');
  expect(screen.queryByText(/已登记纠错/)).toBeNull();
  expect(writes).toEqual([{message_id:'m1',reason:'原定义不准确',expected_definition:'排除退票'}]);
});

it('upvotes a completed turn once without sending content and restores its ticket status',async()=>{
  const writes:unknown[]=[];
  let ticket:{ticket_id:string;status:string}|undefined;
  const user=start((url,method,body)=>{
    if(method==='POST'){
      writes.push([url.pathname+url.search,body]);
      ticket={ticket_id:'T1',status:'pending'};
      return ok(ticket);
    }
    return ok(url.pathname===root?page:{...item,runs:[{...completed,ticket}]});
  });
  const open=await screen.findByRole('button',{name:'口径'});
  await user.click(open);
  await user.dblClick(await screen.findByRole('button',{name:'点赞收录工单'}));
  expect(await screen.findByText('已点赞 · T1 · 待审定')).toBeVisible();
  expect(screen.queryByRole('link',{name:/评测|评估|历史工单/})).toBeNull();
  expect(vi.mocked(fetch).mock.calls.map(([path])=>String(path)).join(' ')).not.toMatch(/\/api\/v1\/(eval|tickets)\//);
  expect(writes).toEqual([[root+'/s1/messages/m1/upvote-ticket?project_id=kb_gamma',null]]);
  ticket={ticket_id:'T1',status:'approved'};
  await user.click(screen.getByRole('button',{name:'口径'}));
  expect(await screen.findByText('已点赞 · T1 · 已审定')).toBeVisible();
  expect(screen.queryByRole('button',{name:'点赞收录工单'})).toBeNull();
});

it.each(['hitl.clarification','gap.reported','run.failed','run.cancelled'])('blocks ticket collection on %s',async event=>{
  const status=event==='run.failed'?'failed':event==='run.cancelled'?'cancelled':'completed';
  const events=[...evidence,frame(5,event,{gap_id:'g1'})];
  if(status==='completed') events.push(frame(6,'run.completed'));
  const user=start(url=>ok(url.pathname===root?page:{...item,runs:[{...active,status,events}]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('根据审定指标');
  expect(screen.queryByRole('button',{name:'点赞收录工单'})).toBeNull();
});

it.each([true,false])('only offers collection for resolved non-evaluation turns (evaluation: %s)',async evaluation=>{
  const run={...completed,is_evaluation:evaluation,resolved_clarification:'净额',events:[
    ...evidence,frame(5,'hitl.clarification'),frame(6,'run.completed'),
  ]};
  const user=start((url,method)=>{
    if(method==='POST') return new Response('',{status:422});
    return ok(url.pathname===root?page:{...item,runs:[run]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('根据审定指标');
  if(evaluation) expect(screen.queryByText('点赞收录工单')).toBeNull();
  else{
    await user.click(screen.getByText('点赞收录工单'));
    expect(await screen.findByText(/未通过收录检查/)).toBeVisible();
    expect(screen.queryByText(/已点赞 ·/)).toBeNull();
  }
});

const multiRunnerPool=[
  ['pi','Pi','pi_rpc','pi-model'],
  ['claude','Claude Code','anthropic_claude','sonnet#claude'],
  ['codex','Codex','openai_codex','gpt#codex'],
  ['team','受控运行器','openai_codex','team#codex'],
].map(([agent_id,display_name,protocol_family,model])=>({
  agent_id,display_name,protocol_family,mode:'custom',model_ids:[model],selected_model_ids:[model],
  models:[{model_id:'excluded',thinking_levels:[]},{model_id:model,thinking_levels:agent_id==='pi'?['high']:['low']}],
}));

it.each(multiRunnerPool)('creates and asks with the selected $agent_id runner, resetting stale model and level',async runner=>{
  const writes:unknown[]=[];
  const model_id=runner.selected_model_ids[0];
  const config={agent_runner:runner.agent_id,model_id,thinking_level:runner.agent_id==='pi'?'high':'low'};
  const user=start((url,method,body)=>{
    if(method==='GET') return ok(page);
    writes.push(body);
    if(url.pathname===root) return ok({...item,...config});
    return stream([...evidence,frame(5,'run.completed')]);
  },undefined,true,'',multiRunnerPool);
  await user.selectOptions(await screen.findByLabelText('问数运行器'),runner.agent_id);
  expect(screen.getByLabelText('问数模型')).toHaveValue(model_id);
  expect(screen.queryByRole('option',{name:'excluded'})).toBeNull();
  await user.type(screen.getByLabelText('问数草稿'),'销售额');
  expect(screen.getByText('发送问题')).toBeEnabled();
  await user.click(screen.getByText('发送问题'));
  expect(await screen.findByText('根据审定指标')).toBeVisible();
  expect(writes).toEqual([
    {...config,project_id:'kb_gamma',title:'新会话'},
    {...config,content:'销售额',client_request_id:expect.any(String)},
  ]);
});

it('clones with the chosen personal runner even without pi and ignores unavailable models',async()=>{
  const writes:unknown[]=[];
  const user=start((url,method,body)=>{
    if(url.pathname===sharedPath) return ok({...shared,agent_runner:'pi'});
    if(method==='POST') writes.push(body);
    if(url.pathname===root) return ok(page);
    return ok({...item,agent_runner:'team',model_id:'team#codex',thinking_level:'low',shared_summary:shared});
  },undefined,true,'?share=share-1',multiRunnerPool.slice(1));
  await user.selectOptions(await screen.findByLabelText('克隆运行器'),'team');
  expect(screen.getByLabelText('克隆问数模型')).toHaveValue('team#codex');
  expect(screen.queryByRole('option',{name:'excluded'})).toBeNull();
  await user.click(screen.getByText('克隆到我的会话'));
  expect(await screen.findByText('已克隆的问答摘要')).toBeVisible();
  expect(writes).toEqual([{agent_runner:'team',model_id:'team#codex',thinking_level:'low'}]);
});

it('blocks creation and sending while the previously saved runner is absent from the pool',async()=>{
  const writes:unknown[]=[];
  const user=start((url,method,body)=>{
    if(method!=='GET') writes.push(body);
    return ok(url.pathname===root?page:item);
  },undefined,true,'',multiRunnerPool.slice(1));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByText('运行器已停用，请重选')).toBeInTheDocument();
  await user.type(screen.getByLabelText('问数草稿'),'销售额');
  expect(screen.getByText('发送问题')).toBeDisabled();
  expect(await askAction(user, '保存会话设置')).toBeDisabled();
  await user.selectOptions(screen.getByLabelText('问数运行器'),'codex');
  expect(screen.getByText('发送问题')).toBeEnabled();
  expect(writes).toEqual([]);
});

it.each(multiRunnerPool)('stops the active tool-using run for $agent_id without a command payload',async runner=>{
  const writes:unknown[]=[];
  const config={agent_runner:runner.agent_id,model_id:runner.selected_model_ids[0],
    thinking_level:runner.agent_id==='pi'?'high':'low'};
  const user=start((url,method,body)=>{
    if(method==='GET') return ok(page);
    if(url.pathname===root) return ok({...item,...config});
    if(url.pathname.endsWith('/messages')) return stream(evidence,true);
    writes.push([url.pathname+url.search,body]);
    return ok({...active,status:'cancelled',events:[...evidence,frame(5,'run.cancelled')]});
  },undefined,true,'',multiRunnerPool);
  await user.selectOptions(await screen.findByLabelText('问数运行器'),runner.agent_id);
  await user.type(screen.getByLabelText('问数草稿'),active.content);
  await user.click(screen.getByText('发送问题'));
  expect(await screen.findByText('根据审定指标')).toBeVisible();
  expect(screen.getByText('search_knowledge')).toBeInTheDocument();
  await user.click(screen.getByText('停止生成'));
  expect(await screen.findByText('已停止生成')).toBeVisible();
  expect(writes).toEqual([[root+'/s1/stop?project_id=kb_gamma',{run_id:'r1'}]]);
});

it.each(['','?share=share-1'])('disallows new sessions when no runner is available %s',async search=>{
  const writes:unknown[]=[];
  const user=start((url,method,body)=>{
    if(method!=='GET') writes.push(body);
    return ok(url.pathname===sharedPath?shared:page);
  },undefined,true,search,[]);
  expect(await screen.findByText(/暂无可用运行器/)).toBeVisible();
  if(!search){
    await user.type(screen.getByLabelText('问数草稿'),'销售额');
    expect(screen.getByText('发送问题')).toBeDisabled();
    expect(await askAction(user, '创建会话')).toBeDisabled();
  }
  expect(screen.queryByText('克隆到我的会话')).toBeNull();
  expect(writes).toEqual([]);
});

const clarification={
  clarification_id:'clar1',question:'请选择承运人口径',revision:0,
  options:[
    {key:'ticket',title:'出票承运人',description:'按销售归属统计',evidence_ref:'policy.md#L15',badge:'财务口径'},
    {key:'flight',title:'主飞承运人',description:'按实际执飞统计',evidence_ref:'metric:air__net_sales_amt'},
  ],
};
const paused=[...evidence.slice(0,3),frame(4,'hitl.clarification',clarification)];
const proposal=(revision:number,key:string,summary:string)=>frame(4+revision,'plan.proposed',{
  clarification_id:'clar1',revision,selected_option_key:key,summary,can_generate_sql:false,
});
const resolvePath=root+'/s1/clarifications/clar1/resolve';
const continuePath=root+'/s1/clarifications/clar1/continue';

it('previews and replaces clarification plans before resuming once, preserving pinned evidence',async()=>{
  const writes:unknown[]=[];
  const plans=[proposal(1,'ticket','按出票生成的方案'),proposal(2,'flight','按主飞生成的方案')];
  const user=start((url,method,body)=>{
    if(method==='GET') return ok(url.pathname===root?page:{...item,runs:[]});
    writes.push([url.pathname+url.search,body]);
    if(url.pathname.endsWith('/messages')) return stream(paused);
    if(url.pathname===resolvePath) return stream([...paused,...plans.slice(0,writes.length-1)]);
    if(url.pathname===continuePath) return stream([...paused,...plans,
      frame(7,'clarification.resumed',{clarification_id:'clar1',revision:2}),
      frame(8,'message.delta',{delta:'根据主飞口径回答'}),frame(9,'run.completed')]);
    return new Response('',{status:404});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.type(await screen.findByLabelText('问数草稿'),'承运人');
  await user.click(screen.getByText('发送问题'));
  expect(await screen.findByText('请选择承运人口径')).toBeVisible();
  expect(screen.getByText('按销售归属统计')).toBeVisible();
  expect(screen.getByText('按实际执飞统计')).toBeVisible();
  expect(screen.getByText('发送问题')).toBeDisabled();
  await user.click(screen.getByText('查看出票承运人依据'));
  expect(screen.getByText('第十五行原文')).toBeVisible();
  await user.dblClick(screen.getByText('出票承运人'));
  expect(await screen.findByText('按出票生成的方案')).toBeVisible();
  expect(screen.getByText('本轮方案 · 出票承运人')).toHaveFocus();
  expect(writes).toHaveLength(2);
  await user.click(screen.getByText('主飞承运人'));
  expect(await screen.findByText('按主飞生成的方案')).toBeVisible();
  expect(screen.queryByText('按出票生成的方案')).toBeNull();
  await user.dblClick(screen.getByText('继续回答'));
  expect(await screen.findByText('根据主飞口径回答')).toBeVisible();
  expect(screen.queryByText('继续回答')).toBeNull();
  expect(screen.getByText('查看引用（2）')).toBeVisible();
  expect(writes.slice(1)).toEqual([
    [resolvePath+'?project_id=kb_gamma',{selected_option_key:'ticket',expected_revision:0}],
    [resolvePath+'?project_id=kb_gamma',{selected_option_key:'flight',expected_revision:1}],
    [continuePath+'?project_id=kb_gamma',{expected_revision:2}],
  ]);
});

it('loads only personal CLI clarifications on demand and resolves a version once',async()=>{
  const requests:unknown[]=[];
  let finish!:(response:Response)=>void;
  const pending=new Promise<Response>(resolve=>{finish=resolve;});
  const user=start((url,method,body)=>{
    if(url.pathname===root) return ok(page);
    requests.push([url.pathname+url.search,method,body]);
    if(method==='GET') return ok([{...clarification,selected_option_key:null}]);
    return pending;
  });
  const trigger=await askText(user, /处理 CLI 澄清/);
  expect(requests).toEqual([]);
  await user.click(trigger);
  expect(await screen.findByText(clarification.question)).toBeVisible();
  expect(screen.getByText('policy.md#L15')).toBeVisible();
  await user.dblClick(screen.getByText('出票承运人'));
  await act(async()=>finish(ok({...clarification,selected_option_key:'ticket',revision:1})));
  expect(await screen.findByText('已确认 · 出票承运人')).toBeVisible();
  expect(screen.getByText('已确认 · 出票承运人')).toHaveFocus();
  await user.keyboard('{Escape}');
  await waitFor(()=>expect(screen.getByRole('button',{name:'问数设置'})).toHaveFocus());
  expect(requests).toEqual([
    ['/api/v1/chat/clarifications?project_id=kb_gamma','GET',null],
    ['/api/v1/chat/clarifications/clar1/resolve?project_id=kb_gamma','POST',{selected_option_key:'ticket',expected_revision:0}],
  ]);
});

it('removes stale CLI choices on conflict and retries against a fresh snapshot',async()=>{
  let conflict=false;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    if(method==='GET') return ok(conflict?[]:[clarification]);
    conflict=true;
    return new Response('',{status:409});
  });
  await user.click(await askText(user, /处理 CLI 澄清/));
  await user.click(await screen.findByText('主飞承运人'));
  expect(await screen.findByText(/澄清状态已变化/)).toBeVisible();
  expect(screen.queryByText('主飞承运人')).toBeNull();
  await user.click(screen.getByText('重新加载'));
  expect(await screen.findByText('暂无待处理的 CLI 澄清。')).toBeVisible();
});

it.each(['planned','clarifying'])('reopens and stops a %s turn without reposting or following the stream',async status=>{
  const requests:string[]=[];
  const events=status==='planned'?[...paused,proposal(1,'ticket','仅按出票解释')]:paused;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    requests.push(method+' '+url.pathname);
    if(method==='POST') return ok({...active,status:'cancelled',events:[...events,frame(events.length+1,'run.cancelled')]});
    return ok({...item,runs:[{...active,status,events}]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByText(clarification.question)).toBeVisible();
  expect(screen.getByText('查看引用（2）')).toBeVisible();
  if(status==='planned'){
    expect(screen.getByText('仅按出票解释')).toBeVisible();
    expect(screen.getByRole('button',{name:/出票承运人/})).toHaveAttribute('aria-pressed','true');
    expect(screen.getByText('仅解释口径，不生成 SQL。')).toBeVisible();
  }
  await user.click(screen.getByText('停止生成'));
  expect(await screen.findByText('已停止生成')).toBeVisible();
  expect(screen.queryByText('继续回答')).toBeNull();
  expect(screen.getByRole('button',{name:/主飞承运人/})).toBeDisabled();
  expect(requests).toEqual(['GET '+root+'/s1','POST '+root+'/s1/stop']);
});

it('discards stale confirmation on conflict and waits for explicit confirmation of the new plan',async()=>{
  const writes:unknown[]=[];
  const plans=[proposal(1,'ticket','旧方案'),proposal(2,'flight','新方案')];
  const user=start((url,method,body)=>{
    if(url.pathname===root) return ok(page);
    if(method==='POST'){
      writes.push([url.pathname,body]);
      return new Response('',{status:409});
    }
    const events=[...paused,...plans.slice(0,writes.length+1)];
    return ok({...item,runs:[{...active,status:'planned',events}]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByText('继续回答'));
  expect(await screen.findByText('新方案')).toBeVisible();
  expect(screen.queryByText('旧方案')).toBeNull();
  expect(screen.getByText(/请核对最新方案/)).toBeVisible();
  expect(writes).toEqual([[continuePath,{expected_revision:1}]]);
});

it('blocks options without A or C evidence in the pinned release',async()=>{
  const options=clarification.options.map((option,i)=>({...option,evidence_ref:i?'metric:new':'table:b'}));
  const events=[...evidence.slice(0,3),
    frame(4,'tool.result',{call_id:'b',citations:[{id:'cite-b',zone:'B',ref:'table:b',release_id:'release-old',excerpt:'表'}]}),
    frame(5,'hitl.clarification',{...clarification,options})];
  const user=start(url=>ok(url.pathname===root?page:{...item,runs:[{...active,status:'clarifying',events}]}));
  await user.click(await screen.findByRole('button',{name:'口径'}));
  expect(await screen.findByRole('button',{name:/出票承运人/})).toBeDisabled();
  expect(screen.getByRole('button',{name:/主飞承运人/})).toBeDisabled();
});

it('replays an already resumed clarification without reusing the confirmation for another turn',async()=>{
  const writes:string[]=[];
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    if(method==='GET') return ok({...item,runs:[]});
    writes.push(url.pathname);
    return stream([...paused,proposal(1,'flight','按主飞回答'),frame(6,'clarification.resumed',{clarification_id:'clar1',revision:1}),
      frame(7,'message.delta',{delta:'已恢复的回答'}),frame(8,'run.completed')]);
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.type(await screen.findByLabelText('问数草稿'),'恢复请求');
  await user.click(screen.getByText('发送问题'));
  expect(await screen.findByText('已恢复的回答')).toBeVisible();
  expect(screen.queryByText('继续回答')).toBeNull();
  expect(screen.getByRole('button',{name:/出票承运人/})).toBeDisabled();
  expect(screen.getByLabelText('问数草稿')).toBeEnabled();
  expect(writes).toEqual([root+'/s1/messages']);
});

it('drops a delayed clarification response after entering a new session',async()=>{
  let finish!:(response:Response)=>void;
  const waiting=new Promise<Response>(resolve=>{finish=resolve;});
  const user=start((url,method)=>{
    if(method==='POST') return waiting;
    return ok(url.pathname===root?page:{...item,runs:[{...active,status:'clarifying',events:paused}]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(await screen.findByText('主飞承运人'));
  await user.click(screen.getByRole('link',{name:'新建问数'}));
  await act(async()=>finish(stream([...paused,proposal(1,'flight','属于旧会话的方案')])));
  expect(screen.queryByText('属于旧会话的方案')).toBeNull();
  expect(screen.queryByText('继续回答')).toBeNull();
  expect(screen.getByLabelText('问数草稿')).toBeEnabled();
});

it('restores independent choices and evidence for identical questions without re-confirming',async()=>{
  const writes:string[]=[];
  const runs=['ticket','flight'].map((key,index)=>{
    const run_id='r'+index;
    const message_id='m'+index;
    const events=[...paused,proposal(1,key,key+'方案'),frame(6,'clarification.resumed',{clarification_id:'clar1',revision:1}),
      frame(7,'run.completed')].map(event=>({
        ...event,data:{...event.data,run_id,message_id,clarification_id:run_id},
      }));
    return {...active,run_id,message_id,status:'completed',events};
  });
  const user=start((url,method)=>{
    if(method!=='GET') writes.push(method);
    return ok(url.pathname===root?page:{...item,runs});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  const turns=await screen.findAllByRole('article');
  expect(turns).toHaveLength(2);
  expect(turns[0]).toHaveTextContent('本轮方案 · 出票承运人');
  expect(turns[1]).toHaveTextContent('本轮方案 · 主飞承运人');
  expect(screen.getAllByText('查看引用（2）')).toHaveLength(2);
  expect(screen.queryByText('继续回答')).toBeNull();
  expect(writes).toEqual([]);
});

it('clears CLI options when access is revoked on submission',async()=>{
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    return method==='GET'?ok([clarification]):new Response('',{status:403});
  });
  await user.click(await askText(user, /处理 CLI 澄清/));
  await user.click(await screen.findByText('主飞承运人'));
  expect(await screen.findByText('当前无法访问该澄清。')).toBeVisible();
  expect(screen.queryByText(clarification.question)).toBeNull();
  expect(screen.queryByText('policy.md#L15')).toBeNull();
});

it('keeps CLI evidence visible after selection and replaces only the current revision',async()=>{
  const writes:unknown[]=[];
  const user=start((url,method,body)=>{
    if(url.pathname===root) return ok(page);
    if(method==='GET') return ok([{...clarification,revision:3,selected_option_key:'ticket'}]);
    writes.push(body);
    return ok({...clarification,revision:4,selected_option_key:'flight'});
  });
  await user.click(await askText(user, /处理 CLI 澄清/));
  expect(await screen.findByText('已确认 · 出票承运人')).toBeVisible();
  expect(screen.getByText('policy.md#L15')).toBeVisible();
  expect(screen.getByText('按销售归属统计')).toBeVisible();
  expect(screen.getByRole('button',{name:/出票承运人/,pressed:true})).toBeDisabled();
  expect(screen.getByText(/旧的 SQL 校验将失效/)).toBeVisible();
  await user.click(screen.getByRole('button',{name:/主飞承运人/,pressed:false}));
  expect(await screen.findByText('已确认 · 主飞承运人')).toHaveFocus();
  expect(screen.getByText('metric:air__net_sales_amt')).toBeVisible();
  expect(screen.getByRole('button',{name:/主飞承运人/,pressed:true})).toBeDisabled();
  expect(screen.getByRole('button',{name:/出票承运人/,pressed:false})).toBeEnabled();
  expect(writes).toEqual([{selected_option_key:'flight',expected_revision:3}]);
});

it('preserves unresolved ambiguous POST writeCheck across new-session navigation until verified',async()=>{
  let postCount=0;
  let historyCalls=0;
  const user=start((url,method)=>{
    if(url.pathname===root && method==='POST'){
      postCount+=1;
      return new Response('',{status:500});
    }
    if(url.pathname===root && method==='GET'){
      historyCalls+=1;
      if(historyCalls>=2) return new Response('',{status:503});
      return ok({items:[],total:0,total_pages:1});
    }
    return ok(page);
  });
  await user.type(await screen.findByLabelText('问数草稿'),'需要防重的提问');
  await user.click(await askAction(user, '创建会话'));
  expect(await screen.findByRole('button',{name:'重新回读会话'})).toBeVisible();
  expect(postCount).toBe(1);
  expect(await askAction(user, '创建会话')).toBeDisabled();

  await user.click(screen.getByRole('link',{name:'新建问数'}));
  expect(screen.getByRole('button',{name:'重新回读会话'})).toBeVisible();
  expect(await askAction(user, '创建会话')).toBeDisabled();
  expect(postCount).toBe(1);
});

it('reconciles session A unresolved PATCH without replacing session B when user switched sessions',async()=>{
  const sessionA={...item,session_id:'s1',title:'会话甲'};
  const runB={...completed,events:completed.events.map(ev=>({...ev,data:{...ev.data,session_id:'s2'}}))};
  const sessionB={...item,session_id:'s2',title:'会话乙',runs:[runB]};
  let listCalls=0;
  const user=start((url,method)=>{
    if(url.pathname===root && method==='GET'){
      listCalls+=1;
      if(listCalls===2) return new Response('',{status:503});
      return ok({items:[sessionA,sessionB],total:2,total_pages:1});
    }
    if(url.pathname===root+'/s1' && method==='PATCH') return new Response('',{status:500});
    if(url.pathname===root+'/s1' && method==='GET') return ok({...sessionA,title:'会话甲-新名'});
    if(url.pathname===root+'/s2' && method==='GET') return ok(sessionB);
    return ok(page);
  });
  await user.click(await screen.findByRole('button',{name:'会话甲'}));
  await user.click(await screen.findByRole('button',{name:'归档'}));
  expect(await screen.findByRole('button',{name:'重新回读会话'})).toBeVisible();

  // Switch to session B before retrying reconciliation for session A.
  await user.click(screen.getByRole('button',{name:'会话乙'}));
  expect(await screen.findByRole('heading',{name:'会话乙'})).toBeInTheDocument();
  expect(await screen.findByText('根据审定指标')).toBeVisible();

  await user.click(screen.getByRole('button',{name:'重新回读会话'}));
  expect(await screen.findByText(/已回读会话「会话甲-新名」/)).toBeVisible();
  expect(screen.getByRole('heading',{name:'会话乙'})).toBeInTheDocument();
  expect(screen.getByText('根据审定指标')).toBeVisible();
});

it('retains inactive session configuration draft protection when switching projects',async()=>{
  const sessionA={...item,session_id:'s1',title:'会话甲',thinking_level:'low'};
  const sessionB={...item,session_id:'s2',title:'会话乙',thinking_level:'low'};
  const user=start((url,method)=>{
    if(url.pathname===root && method==='GET') return ok({items:[sessionA,sessionB],total:2,total_pages:1});
    if(url.pathname===root+'/s1' && method==='GET') return ok(sessionA);
    if(url.pathname===root+'/s2' && method==='GET') return ok(sessionB);
    return ok(page);
  });
  await user.click(await screen.findByRole('button',{name:'会话甲'}));
  await user.selectOptions(await screen.findByLabelText('思考档位'),'high');
  // Switch to session B, leaving session A with an unsaved config-only draft.
  await user.click(screen.getByRole('button',{name:'会话乙'}));
  expect(await screen.findByRole('heading',{name:'会话乙'})).toBeInTheDocument();

  // Switching projects must prompt because inactive session A has an unsaved config-only draft.
  await user.click(screen.getByTestId('header-project-context'));
  await user.click(screen.getByTestId('project-option-dw_alpha'));
  expect(await screen.findByText('有未保存的更改')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'取消留在当前页'}));
  expect(screen.getByTestId('header-project-context')).toHaveTextContent('知识丙');
});

it('settles busy state when archive reconciliation GET fails so archived session stays restorable',async()=>{
  let archived=false;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok({items:[{...item,lifecycle:archived?'archived':'active'}],total:1,total_pages:1});
    if(method==='PATCH'){ archived=true; return ok({...item,lifecycle:'archived'}); }
    if(archived) return new Response('',{status:500});
    if(url.pathname.endsWith('/events')) return new Promise<Response>(()=>{});
    return ok({...item,runs:[active]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByRole('button',{name:'停止生成'});
  await user.click(screen.getByRole('button',{name:'口径的会话操作'}));
  await user.click(within(screen.getByRole('group',{name:'会话操作'})).getByRole('button',{name:'归档'}));
  const restore = await screen.findByRole('button',{name:'恢复会话'});
  expect(restore).toBeEnabled();
});

it('blocks duplicate share creation across dialog reopen after uncertain failure until readback succeeds',async()=>{
  let reads=0;
  let patches=0;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    if(url.pathname.endsWith('/share-preview')) return ok(previewData);
    if(method==='PATCH'){ patches++; return new Response('',{status:504}); }
    reads++;
    if(reads===1) return ok({...item,runs:[completed]});
    if(reads===2) return new Response('',{status:503});
    return ok({...item,runs:[completed],shares:[shared]});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  const header = document.querySelector('header')!;
  await user.click(within(header).getByRole('button',{name:'分享'}));
  await user.click(await screen.findByRole('button',{name:'生成并复制链接'}));
  expect(await screen.findByText(/无法核实生成结果/)).toBeVisible();
  expect(patches).toBe(1);
  // Close and reopen: must force scoped readback rather than allowing duplicate creation.
  await user.keyboard('{Escape}');
  await user.click(within(header).getByRole('button',{name:'分享'}));
  expect(await screen.findByLabelText('分享链接')).toBeVisible();
  expect(reads).toBe(3);
  expect(patches).toBe(1);
});

it.each(['resolve','reject'] as const)('preserves delayed clipboard %s feedback after switching to manage view',async outcome=>{
  let settle!:()=>void;
  let fail!:(err:Error)=>void;
  const writeSpy = vi.spyOn(navigator.clipboard,'writeText').mockImplementation(()=>new Promise<void>((res,rej)=>{
    settle=()=>res(); fail=rej;
  }));
  try {
    const user=start((url,method)=>{
      if(url.pathname===root) return ok(page);
      if(url.pathname.endsWith('/share-preview')) return ok(previewData);
      if(method==='PATCH') return ok({...item,shares:[shared]});
      return ok({...item,runs:[completed]});
    });
    await user.click(await screen.findByRole('button',{name:'口径'}));
    await user.click(within(document.querySelector('header')!).getByRole('button',{name:'分享'}));
    await user.click(await screen.findByRole('button',{name:'生成并复制链接'}));
    await screen.findByLabelText('分享链接');
    if(outcome==='resolve') {
      await act(async ()=>{ settle(); });
      expect(await screen.findByText('分享链接已复制')).toBeVisible();
    } else {
      await act(async ()=>{ fail(new Error('denied')); });
      expect(await screen.findByText(/复制失败/)).toBeVisible();
      expect(screen.getByLabelText('分享链接')).toHaveFocus();
    }
  } finally {
    writeSpy.mockRestore();
  }
});

it('clears cached share links immediately when revocation readback is forbidden',async()=>{
  let reads=0;
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    if(method==='DELETE') return new Response('',{status:504});
    reads++;
    if(reads===1) return ok({...item,shares:[shared,{...shared,share_id:'share-2'}]});
    return new Response(JSON.stringify({code:'FORBIDDEN',message:'无权访问'}),{status:403,headers:{'Content-Type':'application/json'}});
  });
  await user.click(await screen.findByRole('button',{name:'口径'}));
  await user.click(within(document.querySelector('header')!).getByRole('button',{name:'管理链接'}));
  await user.click(screen.getAllByRole('button',{name:'撤销分享'})[0]);
  await user.click(screen.getByRole('button',{name:'确认撤销'}));
  await waitFor(()=>{
    expect(screen.queryByLabelText('分享链接')).toBeNull();
    expect(screen.queryByRole('button',{name:'复制分享链接'})).toBeNull();
    expect(screen.queryByText(shared.answer_summary)).toBeNull();
  });
});

it('retains duplicate protection when uncertain creation readback omits shares and clears sidebar dialog on forbidden creation',async()=>{
  let reads=0;
  let mode:'incomplete'|'forbidden'='incomplete';
  const user=start((url,method)=>{
    if(url.pathname===root) return ok(page);
    if(url.pathname.endsWith('/share-preview')) return ok(previewData);
    if(method==='PATCH') return new Response('',{status:504});
    reads++;
    if(reads===1) return ok({...item,runs:[completed],shares:[shared]});
    if(mode==='incomplete' && reads===2) {
      const {shares:_omitted,...withoutShares} = item as typeof item & {shares?:unknown};
      void _omitted;
      return ok({...withoutShares,runs:[completed]});
    }
    if(mode==='forbidden') return new Response(JSON.stringify({code:'FORBIDDEN',message:'无权'}),{status:403,headers:{'Content-Type':'application/json'}});
    return ok({...item,runs:[completed],shares:[shared]});
  });
  await user.click(await screen.findByRole('button',{name:'口径的会话操作'}));
  await user.click(within(screen.getByRole('group',{name:'会话操作'})).getByRole('button',{name:'分享'}));
  await user.click(await screen.findByRole('button',{name:'分享其他轮次'}));
  await user.click(await screen.findByRole('button',{name:'生成并复制链接'}));
  expect(await screen.findByText(/无法核实生成结果/)).toBeVisible();
  // Reopen: readback without shares must NOT have cleared unverifiedShares -> forces read #3.
  await user.keyboard('{Escape}');
  await user.click(screen.getByRole('button',{name:'口径的会话操作'}));
  await user.click(within(screen.getByRole('group',{name:'会话操作'})).getByRole('button',{name:'分享'}));
  expect(await screen.findByLabelText('分享链接')).toBeVisible();
  expect(reads).toBe(3);

  // Forbidden creation reconciliation must immediately clear cached links in sidebar-mounted dialog.
  mode='forbidden';
  await user.click(screen.getByRole('button',{name:'分享其他轮次'}));
  await user.click(await screen.findByRole('button',{name:'生成并复制链接'}));
  expect(await screen.findByText('无权访问该会话的分享链接。')).toBeVisible();
  expect(screen.queryByLabelText('分享链接')).toBeNull();
  expect(screen.queryByText(shared.answer_summary)).toBeNull();
});
