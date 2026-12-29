import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { components } from '../api/schema.generated';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
import { deferredResponse, okResponse } from '../test/httpFixtures';
import { pngItem } from './chatFixtures';

const root = '/api/v1/chat/sessions';
const project = {project_id:'kb_gamma',name:'知识丙',type:'knowledge_only',status:'active'};
const permissions = ['ask:chat','personal:workspace'];
const session = {session_id:'s1',title:'口径',project_id:project.project_id,lifecycle:'active',agent_runner:'pi',model_id:'vision',thinking_level:'high'};
const other = {...session,session_id:'s2',title:'其他会话'};
const ok = (data:unknown) => okResponse('req_chat',data);
const ref = 'metric:air__net_sales_amt';
function events(session_id:string, index:number, release_id='v24') {
  const frame = (seq:number,event:string,fields={})=>({event,data:{session_id,run_id:`r${index}`,message_id:`m${index}`,seq,...fields}});
  return [frame(1,'session.ready',{release_id,backend:'pg'}),
    frame(2,'tool.call',{tool:'search_knowledge',call_id:'tc_01',args:{query:'净销售额'}}),
    frame(3,'tool.result',{tool:'search_knowledge',call_id:'tc_01',elapsed_ms:164,summary:'命中依据',citations:[
      {id:'a',zone:'A',release_id,ref:'policy.md#L15',excerpt:'原文'},
      {id:'c',zone:'C',release_id,ref,excerpt:'审定指标',source_path:'c_zone/semantic_models/air.semantic_model.yaml',anchor:ref},
    ]}),frame(4,'message.delta',{delta:`回答${index}`}),frame(5,'run.completed')];
}
function start(handler:(url:URL,method:string,body:unknown)=>Response|Promise<Response>, files=false) {
  localStorage.setItem(AUTH_TOKEN_STORAGE_KEY,'test.jwt.token');
  history.pushState({},'','/p/kb_gamma');
  vi.stubGlobal('fetch',vi.fn(async (path:string,init?:RequestInit)=>{
    const url=new URL(path,location.origin);
    if (path.endsWith('/auth/session')) return ok({session_id:'login',user:{user_id:'u1',status:'active',display_name:'成员',permissions},
      authorized_projects:[{...project,effective_permissions:permissions}],credential_status:{litellm_sk_bound:true}});
    if (path.endsWith('/projects')) return ok({items:[project],total:1});
    if (path.endsWith('/me/agent-model-bindings')) return ok({bound:true,runners:[{agent_id:'pi',display_name:'Pi',selected_model_ids:['vision'],models:[{model_id:'vision',vision_supported:true,thinking_levels:['high']}]}]});
    if (path.endsWith('/me/skills')) return ok({items:[],total:0});
    if (url.pathname.endsWith('/attachments')) return ok({items:files?[pngItem]:[]});
    if (url.pathname===root && init?.method!=='POST') return ok({items:[session,other],total:2,total_pages:1});
    for (const row of [session,other]) if (url.pathname===`${root}/${row.session_id}`) return ok({...row,runs:[1,2].map(i=>({
      run_id:`r${i}`,message_id:`m${i}`,content:`原问题${i}`,status:'completed',events:events(row.session_id,i),
    }))});
    if (path.startsWith(root)) return handler(url,init?.method??'GET',init?.body && JSON.parse(String(init.body)));
    return ok({ready:true,build_id:'test'});
  }));
  render(<App/>);
  return screen.findByRole('button',{name:'口径'}).then(button=>fireEvent.click(button));
}

afterEach(()=>{vi.unstubAllGlobals(); localStorage.clear(); sessionStorage.clear();});

it.each([
  ['created',true,'已新建纠错','已触发初稿生成'],
  ['merged',false,'已合并到已有事项','未触发新的初稿生成'],
  ['replayed',false,'已返回原回执','未触发新的初稿生成'],
] as const)('从引用锁定纠错目标，按 %s 回执提示并刷新',async (registration_kind,auto_draft_triggered,label,draft)=>{
  const writes:unknown[]=[];
  let reads=0;
  await start((url,method,body)=>{
    if(method==='GET') {reads++; return ok({items:[]});}
    writes.push([url.pathname,body]);
    return ok({channel:'correction',item_id:'fix',receipt_id:'receipt1',registration_kind,auto_draft_triggered});
  });
  fireEvent.click((await screen.findAllByText(/查看引用/))[0]);
  const evidence=screen.getByRole('complementary',{name:'本轮引用'});
  fireEvent.click(within(evidence).getByText('纠正这条定义'));
  const target=screen.getByLabelText('纠错目标');
  expect(target).toBeDisabled();
  expect(target).toHaveValue(ref);
  const reasons=['口径/公式有误','缺少排除或过滤条件','业务术语/别名不准','字段或表映射不对','统计时间窗口/粒度有误'];
  for(const text of reasons) fireEvent.click(screen.getByText(text));
  const reason=screen.getByLabelText('纠错原因');
  for(const text of reasons) expect((reason as HTMLTextAreaElement).value).toContain(text);
  fireEvent.change(reason,{target:{value:'退票未排除'}});
  fireEvent.change(screen.getByLabelText('期望定义'),{target:{value:'按出票日\n排除退票'}});
  expect(within(screen.getByRole('dialog')).getByLabelText('期望定义')).toHaveValue('按出票日\n排除退票');
  expect(evidence).toBeInTheDocument();
  fireEvent.click(screen.getByText('提交纠错'));
  expect(await screen.findByText(new RegExp(label))).toHaveTextContent(draft);
  expect(writes).toEqual([[root+'/s1/corrections',{message_id:'m1',target_entity_ref:ref,reason:'退票未排除',expected_definition:'按出票日\n排除退票'}]]);
  await waitFor(()=>expect(reads).toBe(2));
});

type Receipt = components['schemas']['PersonalCorrection'];
function receipt(status:Receipt['status'],adoption:Receipt['adoption']='undecided',message_id='m1'):Receipt {
  return {status,adoption,message_id,receipt_id:`${status}-${adoption}`,item_id:'same-topic',registration_kind:'created',
    target_entity_ref:ref,adopted_release_id:status==='adopted_effective'?'v25':status==='topic_updated'?'v26':null,
    created_at:'2026-12-15T10:00:00Z',updated_at:'2026-12-16T10:00:00Z'};
}
const accepted=receipt('adopted_effective','accepted');

it('已采纳但未发布时，回执显示待发布且不能用新知识重问',async()=>{
  await start(()=>ok({items:[receipt('in_review','accepted'),receipt('in_review','partially_accepted')]}));
  expect(await screen.findByText('已采纳 · 待发布')).toBeVisible();
  expect(screen.getByText('部分采纳 · 待发布')).toBeVisible();
  expect(screen.queryByText('已采纳并生效')).toBeNull();
  expect(screen.queryByText('用最新知识重新提问')).toBeNull();
});

it('批量读取本人回执，按消息与个人立场区分同一事项的七种状态',async()=>{
  const reads:URL[]=[];
  await start(url=>{
    reads.push(url);
    return ok({items:[accepted,receipt('topic_updated'),receipt('not_adopted','rejected','m2'),receipt('not_adopted','unrelated','m2'),
      receipt('rolled_back'),receipt('superseded'),receipt('in_review'),receipt('submitted')]});
  });
  await screen.findByText('已采纳并生效', undefined, {timeout: 5000});
  const [first,second]=screen.getAllByRole('article');
  for(const label of ['已采纳并生效','关联专题已更新','v25','v26','已回滚','已被更新版本替代','审校处理中','已登记待整理']) expect(first).toHaveTextContent(label);
  expect(second).toHaveTextContent('本次未采纳');
  expect(second).toHaveTextContent('建议被驳回');
  expect(second).toHaveTextContent('建议与本次变更无关');
  expect(second).not.toHaveTextContent('已采纳并生效');
  expect(within(second).queryByText('用最新知识重新提问')).toBeNull();
  fireEvent.change(screen.getByLabelText('问数草稿'),{target:{value:'草稿'}});
  expect(reads).toHaveLength(1);
  expect(reads[0].pathname).toBe(root+'/s1/corrections');
  expect(reads[0].searchParams.get('project_id')).toBe('kb_gamma');
  expect(reads[0].searchParams.getAll('message_ids')).toEqual(['m1','m2']);
});

it('切会话后忽略相同消息编号的迟到回执',async()=>{
  const late=deferredResponse();
  await start(url=>url.pathname===root+'/s1/corrections'?late.promise:ok({items:[receipt('submitted')]}));
  await screen.findByText('回答1');
  fireEvent.click(screen.getByRole('button',{name:'其他会话'}));
  await screen.findByText('已登记待整理');
  await act(async()=>late.resolve(ok({items:[accepted]})));
  expect(screen.queryByText('已采纳并生效')).toBeNull();
  expect(screen.getByText('已登记待整理')).toBeVisible();
});

it('保护草稿，修改后按新发布追加到原会话尾部，只发送新问题和当前配置',async()=>{
  const sends:unknown[]=[];
  await start((url,method,body)=>{
    if(method==='GET') return ok({items:[accepted]});
    sends.push([url.pathname,body]);
    const stream=events('s1',3,'v30').map(({event,data})=>`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join('');
    return new Response(stream,{headers:{'Content-Type':'text/event-stream'}});
  },true);
  const ask=await screen.findByText('用最新知识重新提问');
  await waitFor(()=>expect(ask).toBeEnabled());
  const input=screen.getByLabelText('问数草稿');
  fireEvent.change(input,{target:{value:'未发草稿'}});
  const confirm=vi.fn().mockReturnValue(false);
  vi.stubGlobal('confirm',confirm);
  fireEvent.click(ask);
  expect(confirm).toHaveBeenCalledOnce();
  expect(input).toHaveValue('未发草稿');
  confirm.mockReturnValue(true);
  fireEvent.click(ask);
  expect(input).toHaveValue('原问题1');
  expect(screen.getByText('来自第 1 轮 · 原 v24')).toBeVisible();
  expect(sends).toEqual([]);
  fireEvent.click(ask);
  fireEvent.click(screen.getByRole('button',{name:'其他会话'}));
  await screen.findByRole('heading',{name:'其他会话'});
  fireEvent.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('来自第 1 轮 · 原 v24');
  await waitFor(()=>expect(screen.getByRole('button',{name:'发送问题'})).toBeEnabled());
  fireEvent.change(input,{target:{value:'修改后提问'}});
  fireEvent.click(screen.getByRole('button',{name:'发送问题'}));
  await screen.findByText('回答3');
  expect(sends).toEqual([[root+'/s1/messages',{content:'修改后提问',agent_runner:'pi',model_id:'vision',thinking_level:'high',client_request_id:expect.any(String)}]]);
  const articles=screen.getAllByRole('article');
  expect(articles).toHaveLength(3);
  articles.forEach((article,i)=>expect(article).toHaveTextContent(`回答${i+1}`));
  expect(articles[0]).toHaveTextContent('v24');
  expect(articles[2]).toHaveTextContent('v30');
  expect(screen.queryByText('来自第 1 轮 · 原 v24')).toBeNull();
});

it('专题更新可新建会话预填，保留原会话草稿',async()=>{
  const writes:string[]=[];
  await start((url,method)=>{
    if(method==='GET') return ok({items:[receipt('topic_updated','undecided','m2')]});
    writes.push(url.pathname);
    return ok({...session,session_id:'s3',title:'新会话',runs:[]});
  });
  const ask=await screen.findByText('在新会话提问');
  await waitFor(()=>expect(ask).toBeEnabled());
  fireEvent.change(screen.getByLabelText('问数草稿'),{target:{value:'私有草稿'}});
  fireEvent.click(ask);
  await screen.findByText('来自第 2 轮 · 原 v24');
  expect(screen.getByLabelText('问数草稿')).toHaveValue('原问题2');
  expect(writes).toEqual([root]);
  expect(screen.queryByText('回答1')).toBeNull();
  fireEvent.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('回答1');
  expect(screen.getByLabelText('问数草稿')).toHaveValue('私有草稿');
});

it('B1: 重问后切会话、切回、清空输入并重输发送，仍不重新携带旧暂存附件',async()=>{
  const sends:unknown[]=[];
  await start((url,method,body)=>{
    if(method==='GET') return ok({items:[accepted]});
    sends.push([url.pathname,body]);
    return new Response(`event: session.ready\ndata: {"session_id":"s1","run_id":"r3","message_id":"m3","seq":1,"release_id":"v30","backend":"pg"}\n\nevent: message.delta\ndata: {"session_id":"s1","run_id":"r3","message_id":"m3","seq":2,"delta":"回答3"}\n\nevent: run.completed\ndata: {"session_id":"s1","run_id":"r3","message_id":"m3","seq":3}\n\n`,{headers:{'content-type':'text/event-stream'}});
  },true);
  const ask=await screen.findByText('用最新知识重新提问');
  await waitFor(()=>expect(ask).toBeEnabled());
  fireEvent.click(ask);
  await screen.findByText('来自第 1 轮 · 原 v24');
  // 切换至 s2 再切回 s1（服务端会重新返回旧暂存附件 pngItem）
  fireEvent.click(screen.getByRole('button',{name:'其他会话'}));
  await waitFor(()=>expect(screen.getByLabelText('问数草稿')).toHaveValue(''));
  fireEvent.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('来自第 1 轮 · 原 v24');
  const input=screen.getByLabelText('问数草稿');
  // 清空输入框（清除 source 来源标签），再重新输入发送
  fireEvent.change(input,{target:{value:''}});
  expect(screen.queryByText('来自第 1 轮 · 原 v24')).toBeNull();
  fireEvent.change(input,{target:{value:'清空后重新提问'}});
  await waitFor(()=>expect(screen.getByRole('button',{name:'发送问题'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'发送问题'}));
  await screen.findByText('回答3');
  expect(sends).toEqual([[root+'/s1/messages',{content:'清空后重新提问',agent_runner:'pi',model_id:'vision',thinking_level:'high',client_request_id:expect.any(String)}]]);
});

it('B2: 独立物理核查轮次禁用原会话与新会话直接复制重问',async()=>{
  localStorage.setItem(AUTH_TOKEN_STORAGE_KEY,'test.jwt.token');
  history.pushState({},'','/p/kb_gamma');
  vi.stubGlobal('fetch',vi.fn(async (path:string)=>{
    const url=new URL(path,location.origin);
    if (path.endsWith('/auth/session')) return ok({session_id:'login',user:{user_id:'u1',status:'active',display_name:'成员',permissions},
      authorized_projects:[{...project,effective_permissions:permissions}],credential_status:{litellm_sk_bound:true}});
    if (path.endsWith('/projects')) return ok({items:[project],total:1});
    if (path.endsWith('/me/agent-model-bindings')) return ok({bound:true,runners:[{agent_id:'pi',display_name:'Pi',selected_model_ids:['vision'],models:[{model_id:'vision',vision_supported:true,thinking_levels:['high']}]}]});
    if (path.endsWith('/me/skills')) return ok({items:[],total:0});
    if (url.pathname.endsWith('/attachments')) return ok({items:[]});
    if (url.pathname===root) return ok({items:[session],total:1,total_pages:1});
    if (url.pathname===`${root}/s1`) return ok({...session,runs:[{
      run_id:'r1',message_id:'m1',content:'独立物理核查 db.schema.orders amount',status:'completed',events:events('s1',1),
    }]});
    if (url.pathname===`${root}/s1/corrections`) return ok({items:[accepted]});
    return ok({ready:true,build_id:'test'});
  }));
  render(<App/>);
  fireEvent.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText(/独立物理核查轮次不支持直接复制重问/);
  expect(screen.queryByText('用最新知识重新提问')).toBeNull();
  expect(screen.queryByText('在新会话提问')).toBeNull();
});

it.each([200,201])('B3: %d 条 32 位真实消息 ID 按 URL 长度安全分批，且第二批期间切会话丢弃过期结果',async count=>{
  const ids=Array.from({length:count},(_,i)=>i.toString(16).padStart(32,'0'));
  const reads:string[]=[];
  const secondBatch=deferredResponse();
  localStorage.setItem(AUTH_TOKEN_STORAGE_KEY,'test.jwt.token');
  history.pushState({},'','/p/kb_gamma');
  vi.stubGlobal('fetch',vi.fn(async (path:string)=>{
    const url=new URL(path,location.origin);
    if (path.endsWith('/auth/session')) return ok({session_id:'login',user:{user_id:'u1',status:'active',display_name:'成员',permissions},
      authorized_projects:[{...project,effective_permissions:permissions}],credential_status:{litellm_sk_bound:true}});
    if (path.endsWith('/projects')) return ok({items:[project],total:1});
    if (path.endsWith('/me/agent-model-bindings')) return ok({bound:true,runners:[{agent_id:'pi',display_name:'Pi',selected_model_ids:['vision'],models:[{model_id:'vision',vision_supported:true,thinking_levels:['high']}]}]});
    if (path.endsWith('/me/skills')) return ok({items:[],total:0});
    if (url.pathname.endsWith('/attachments')) return ok({items:[]});
    if (url.pathname===root) return ok({items:[session,other],total:2,total_pages:1});
    if (url.pathname===`${root}/s1`) return ok({...session,runs:ids.map((id,i)=>({
      run_id:`r${i}`,message_id:id,content:`问题${i}`,status:'completed',
      events:[{event:'session.ready',data:{session_id:'s1',run_id:`r${i}`,message_id:id,seq:1,release_id:'v24',backend:'pg'}},
        {event:'message.delta',data:{session_id:'s1',run_id:`r${i}`,message_id:id,seq:2,delta:`答${i}`}},
        {event:'run.completed',data:{session_id:'s1',run_id:`r${i}`,message_id:id,seq:3}}],
    }))});
    if (url.pathname===`${root}/s2`) return ok({...other,runs:[{run_id:'r1',message_id:'m1',content:'新问题',status:'completed',events:events('s2',1)}]});
    if (url.pathname===`${root}/s1/corrections`) {
      reads.push(path);
      if (reads.length===2) return secondBatch.promise;
      return ok({items:reads.length===1?[receipt('adopted_effective','accepted',ids[0])]:[]});
    }
    if (url.pathname===`${root}/s2/corrections`) return ok({items:[receipt('in_review','undecided','m1')]});
    return ok({ready:true,build_id:'test'});
  }));
  render(<App/>);
  fireEvent.click(await screen.findByRole('button',{name:'口径'}));
  await waitFor(()=>expect(reads.length).toBe(2), {timeout: 5000});
  for (const req of reads) {
    expect(req.length).toBeLessThan(4500);
    const parsed=new URL(req,location.origin);
    expect(parsed.searchParams.getAll('message_ids').length).toBeLessThanOrEqual(80);
  }
  // 第二批请求挂起期间切到 s2，之后解决旧批次不应污染 s2
  fireEvent.click(screen.getByRole('button',{name:'其他会话'}));
  await screen.findByText('审校处理中', undefined, {timeout: 5000});
  await act(async()=>secondBatch.resolve(ok({items:[receipt('adopted_effective','accepted',ids[80])]})));
  expect(screen.queryByText('已采纳并生效')).toBeNull();
  expect(screen.getByText('审校处理中')).toBeVisible();
}, 20000);

it.each([200,201])('B3: %d 条 32 位消息 ID 完整遍历全部安全分批并汇总渲染',async count=>{
  const ids=Array.from({length:count},(_,i)=>i.toString(16).padStart(32,'0'));
  const seenIds:string[]=[];
  const reads:string[]=[];
  localStorage.setItem(AUTH_TOKEN_STORAGE_KEY,'test.jwt.token');
  history.pushState({},'','/p/kb_gamma');
  vi.stubGlobal('fetch',vi.fn(async (path:string)=>{
    const url=new URL(path,location.origin);
    if (path.endsWith('/auth/session')) return ok({session_id:'login',user:{user_id:'u1',status:'active',display_name:'成员',permissions},
      authorized_projects:[{...project,effective_permissions:permissions}],credential_status:{litellm_sk_bound:true}});
    if (path.endsWith('/projects')) return ok({items:[project],total:1});
    if (path.endsWith('/me/agent-model-bindings')) return ok({bound:true,runners:[{agent_id:'pi',display_name:'Pi',selected_model_ids:['vision'],models:[{model_id:'vision',vision_supported:true,thinking_levels:['high']}]}]});
    if (path.endsWith('/me/skills')) return ok({items:[],total:0});
    if (url.pathname.endsWith('/attachments')) return ok({items:[]});
    if (url.pathname===root) return ok({items:[session],total:1,total_pages:1});
    if (url.pathname===`${root}/s1`) return ok({...session,runs:ids.map((id,i)=>({
      run_id:`r${i}`,message_id:id,content:`问题${i}`,status:'completed',
      events:[{event:'session.ready',data:{session_id:'s1',run_id:`r${i}`,message_id:id,seq:1,release_id:'v24',backend:'pg'}},
        {event:'message.delta',data:{session_id:'s1',run_id:`r${i}`,message_id:id,seq:2,delta:`答${i}`}},
        {event:'run.completed',data:{session_id:'s1',run_id:`r${i}`,message_id:id,seq:3}}],
    }))});
    if (url.pathname===`${root}/s1/corrections`) {
      reads.push(path);
      const batchIds=url.searchParams.getAll('message_ids');
      seenIds.push(...batchIds);
      const last=ids[count-1];
      return ok({items:batchIds.includes(last)?[receipt('adopted_effective','accepted',last)]:[]});
    }
    return ok({ready:true,build_id:'test'});
  }));
  render(<App/>);
  fireEvent.click(await screen.findByRole('button',{name:'口径'}));
  await screen.findByText('已采纳并生效', undefined, {timeout: 5000});
  expect(reads.length).toBe(3);
  for (const req of reads) {
    expect(req.length).toBeLessThan(4500);
    expect(new URL(req,location.origin).searchParams.getAll('message_ids').length).toBeLessThanOrEqual(80);
  }
  expect(seenIds).toEqual(ids);
}, 20000);
