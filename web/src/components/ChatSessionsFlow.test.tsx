import {draftPng, pngItem} from './chatFixtures';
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

type Handler = (url: URL, method: string, body: unknown) => Response | Promise<Response>;

function start(chat:Handler, context?:Handler, bound=true) {
  let pendingImage = false;
  let selected = ['text', 'vision'];
  window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'test.jwt.token');
  window.history.pushState({}, '', '/p/kb_gamma');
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
    if (path.startsWith(root)) return chat(new URL(path, window.location.origin), options?.method ?? 'GET',
      options?.body ? JSON.parse(String(options.body)) : null);
    if (path.endsWith('/auth/session')) return ok({
      session_id: 'login', user: { user_id: 'u1', status: 'active', display_name: '成员', permissions },
      authorized_projects: projects.map(p => ({ ...p, effective_permissions: permissions })),
      credential_status: { litellm_sk_bound: bound, dtb_dev_key_bound: false },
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
  await user.upload(screen.getByLabelText('添加图片'), draftPng());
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
  await user.upload(screen.getByLabelText('添加图片'), draftPng());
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

function frame(seq:number, event:string, fields = {}) {
  return {event, data:{session_id:'s1', run_id:'r1', message_id:'m1', seq, ...fields}};
}
const evidence = [
  frame(1,'session.ready',{release_id:'release-old',backend:'pg'}),
  frame(2,'tool.call',{tool:'search_knowledge',call_id:'tc_01',args:{query:'净销售额'}}),
  frame(3,'tool.result',{tool:'search_knowledge',call_id:'tc_01',elapsed_ms:164,summary:'联合命中两条证据',
    citations:[
      {id:'cite-a',zone:'A',release_id:'release-old',doc_id:'doc-policy',version_id:'version-2',detail:'版本二完整条目',ref:'policy.md#L15',excerpt:'第十五行原文'},
      {id:'cite-c',zone:'C',release_id:'release-old',ref:'metric:air__net_sales_amt',excerpt:'审定指标'},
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
  await user.click(screen.getByText(/本轮个人技能/));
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
  await user.click(screen.getByText(/本轮个人技能/));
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
  await user.click(await screen.findByText(/本轮个人技能/));
  const choices = screen.getAllByRole('checkbox',{name:/周报/});
  for (const choice of choices.slice(0,5)) await user.click(choice);
  expect(choices[5]).toBeDisabled();
  version++;
  await user.click(screen.getByRole('link',{name:'问数设置'}));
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
  expect(screen.queryByRole('button',{name:'发送问题'})).toBeNull();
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
  await user.click(screen.getByText(/本轮个人技能/));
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
  await user.click(screen.getByText(/本轮个人技能/));
  await user.click(screen.getByRole('checkbox',{name:/周报/}));
  await user.type(screen.getByLabelText('问数草稿'),active.content);
  await user.click(screen.getByRole('button',{name:'发送问题'}));
  await user.click(screen.getByRole('link',{name:'新建问数'}));
  await open();
  await act(async ()=>finish(stream([frame(1,'run.failed',{code:'ACCESS_REVOKED'})])));
  expect(screen.getByText(/本轮个人技能/)).toHaveTextContent('已选 0/5');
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
