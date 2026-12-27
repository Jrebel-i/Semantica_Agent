/** @vitest-environment-options {"url":"https://workbench.example.org/"} */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { components } from '../api/schema.generated';
import type { SessionData } from '../lib/authApi';
import { activeSessionResponse, deferredResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { PersonalMcpSaPanel } from './PersonalMcpSaPanel';

const root='/api/v1/chat/cli-contributions';
const ok=(data:unknown)=>okResponse('req',data);
const row:components['schemas']['CliContributionReceipt']={project_id:'proj_dw',clue_id:'clue1',stage:'captured',state:'ACTIVE',
  selected_ref:'metric:net_sales',consent_version:1,created_at:'2026-12-15T12:00:00Z',revoked_at:null,reason:null};
const revoked={...row,state:'REVOKED',consent_version:2,revoked_at:'2026-12-16T12:00:00Z',reason:'信息有误'};
const denied=(status:number)=>jsonResponse({code:'DENIED',message:'denied',request_id:'req',data:null},status);
async function start(handler:(url:string,init?:RequestInit)=>Response|Promise<Response>) {
  const permissions=['ask:chat','personal:workspace'];
  const session:SessionData=(await activeSessionResponse('req',{
    session_id:'login',user:{user_id:'u',username:'alice',display_name:'成员',role_id:'user',role_name:'问数成员',permissions},
    authorized_projects:['proj_dw','other'].map(project_id=>({project_id,name:project_id,type:'warehouse',status:'active',effective_permissions:permissions})),
  }).json()).data;
  vi.stubGlobal('fetch',vi.fn(async(path:string,init?:RequestInit)=>path.startsWith(root)?handler(path,init):ok({items:[],issuable_projects:[],total:0})));
  const unauthorized=vi.fn();
  const panel=(projectId:string)=><PersonalMcpSaPanel projectId={projectId} session={session} onUnauthorized={unauthorized}/>;
  const app=render(panel('proj_dw'));
  return {change:()=>app.rerender(panel('other')),unauthorized};
}
afterEach(()=>vi.unstubAllGlobals());

it('本地接入列出六个阶段，可切换到全部有权项目',async()=>{
  const paths:string[]=[];
  await start(url=>{
    paths.push(url);
    return ok(url===root?[{...revoked,project_id:'other',selected_ref:'metric:other'}]:
      ['captured','clustered','drafted','in_review','sealed_or_committed','published'].map((stage,i)=>({...row,stage,clue_id:`id${i}`})));
  });
  await screen.findByText('已捕获');
  for (const text of ['我授权的 CLI 演进线索','已归并事项','已生成初稿','审校中','已封组/已提交','已发布']) expect(screen.getByText(text)).toBeVisible();
  expect(screen.getAllByText('撤回授权')).toHaveLength(6);
  fireEvent.change(screen.getByLabelText('线索项目范围'),{target:{value:'all'}});
  await screen.findByText('metric:other');
  expect(paths).toEqual([root+'?project_id=proj_dw',root]);
  expect(screen.queryByText('撤回授权')).toBeNull();
});

it('二次确认撤回只写一次，按返回的版本、时间和原因更新，禁止重复撤回',async()=>{
  const late=deferredResponse();
  const writes:unknown[]=[];
  await start((url,init)=>{
    if(init?.method!=='POST') return ok([row]);
    writes.push([url,JSON.parse(String(init.body))]);
    return late.promise;
  });
  fireEvent.click(await screen.findByText('撤回授权'));
  expect(writes).toEqual([]);
  const modal=screen.getByRole('dialog');
  expect(modal).toHaveTextContent('clue1');
  expect(modal).toHaveTextContent('创建时间');
  fireEvent.change(screen.getByLabelText('撤回原因'),{target:{value:'信息有误'}});
  const button=screen.getByText('确认撤回');
  fireEvent.click(button);
  fireEvent.click(button);
  expect(writes).toEqual([[root+'/clue1/revoke?project_id=proj_dw',{reason:'信息有误'}]]);
  await act(async()=>late.resolve(ok(revoked)));
  const statusChip=await screen.findByText(/已撤回/);
  expect(statusChip).toBeVisible();
  expect(document.activeElement).toBe(statusChip);
  expect(screen.getByText(/信息有误/)).toHaveTextContent('信息有误');
  expect(screen.getByText(/授权版本 2/)).toBeVisible();
  expect(screen.getByText(/撤回时间/)).toBeVisible();
  expect(screen.queryByText('撤回授权')).toBeNull();
});

it.each([401,403])('撤回遇到 %s 清除旧线索和弹窗',async status=>{
  const app=await start((_,init)=>init?.method==='POST'?denied(status):ok([row]));
  fireEvent.click(await screen.findByText('撤回授权'));
  fireEvent.click(screen.getByText('确认撤回'));
  await screen.findByText(status===401?/请重新登录/:/无权访问/);
  expect(screen.queryByText('metric:net_sales')).toBeNull();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(app.unauthorized).toHaveBeenCalledTimes(status===401?1:0);
});

it.each(['GET','POST'])('切项目后丢弃旧项目迟到的 %s',async method=>{
  const late=deferredResponse();
  let waiting=false;
  const app=await start((url,init)=>{
    if(url.endsWith('project_id=other')) return ok([{...row,project_id:'other',selected_ref:'metric:other'}]);
    if((init?.method??'GET')===method) {waiting=true;return late.promise;}
    return ok([row]);
  });
  if(method==='POST') {
    fireEvent.click(await screen.findByText('撤回授权'));
    fireEvent.click(screen.getByText('确认撤回'));
  }
  await waitFor(()=>expect(waiting).toBe(true));
  app.change();
  await screen.findByText('metric:other');
  await act(async()=>late.resolve(ok(method==='GET'?[row]:revoked)));
  expect(screen.queryByText('metric:net_sales')).toBeNull();
  expect(screen.queryByText(/信息有误/)).toBeNull();
  expect(screen.getByText('metric:other')).toBeVisible();
});
