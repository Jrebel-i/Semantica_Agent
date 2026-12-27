import {act,cleanup,render,screen,within} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach,expect,it,vi} from 'vitest';
import * as sessions from './ChatSessions';
import {TicketVote} from './TicketVote';
import {startTurn} from '../lib/chatRun';
import {App} from '../App';
import {AUTH_TOKEN_STORAGE_KEY} from '../lib/apiClient';

const project={project_id:'proj_dw',name:'数仓甲',type:'warehouse',status:'active',default_dialect:'Presto'};
const knowledge={project_id:'kb_gamma',name:'知识丙',type:'knowledge_only',status:'active'};
const ticket={ticket_id:'T1',project_id:'proj_dw',release_id:'rev1',question:'净额怎么计算',voter:'审定员',
  created_at:'2026-12-15T00:05:00Z',clarification:'剔除退票',references:['metric:net_amt'],
  tables:['dw.sales.orders'],verified_dialect:'Presto',verified_sql:'【仅展示】SELECT COUNT(*) FROM dw.sales.orders',
  case_id:null,evolution_id:null,status:'pending'};
const root='/api/v1/tickets/proj_dw';
const initial=root+'?page=1&page_size=20&keyword=';
function reply(data:unknown,status=200){
  return new Response(JSON.stringify({data,code:status===200?'OK':'ERROR',message:'test',request_id:'r'}),{status});
}
function page(items:unknown[]){
  return reply({items,page:1,page_size:20,total:items.length,total_pages:items.length?1:0});
}
function start(handler:(path:string,init:RequestInit)=>Response|Promise<Response>,pid='proj_dw',permissions=['eval:manage','distill:manage'],view='tickets'){
  const projects=[project,knowledge];
  window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY,'test');
  window.history.pushState({},'','/p/'+pid+'/'+view);
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(path.endsWith('/auth/session')) return reply({
      session_id:'login',user:{user_id:'u1',display_name:'成员',status:'active',permissions},
      authorized_projects:projects.map(p=>({...p,effective_permissions:permissions})),credential_status:{},
    });
    if(path.endsWith('/projects')) return reply({items:projects,total:2});
    if(path.startsWith('/api/v1/tickets/') || path.startsWith('/api/v1/eval/') || path.endsWith('/warehouse-overview')) return handler(path,init);
    return reply({ready:true,build_id:'test'});
  }));
  const user=userEvent.setup();
  render(<App/>);
  return user;
}
afterEach(()=>{
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

it('shows the failed vote request number without requesting ticket or case details',async()=>{
  const user=userEvent.setup();
  vi.spyOn(sessions,'useChatSessions').mockReturnValue({current:{project_id:'proj_dw',session_id:'s1',lifecycle:'active'},pending:false} as ReturnType<typeof sessions.useChatSessions>);
  vi.stubGlobal('fetch',vi.fn(async()=>reply(null,422)));
  render(<TicketVote turn={{...startTurn('待核对'),message_id:'m1',status:'completed'}}/>);
  await user.click(screen.getByText('点赞收录工单'));
  expect(await screen.findByRole('alert')).toHaveTextContent('request_id: r');
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(vi.mocked(fetch).mock.calls[0][0]).toContain('/messages/m1/upvote-ticket');
});

it('propagates request_id to runs.revoke and displays it when voting is forbidden (403)', async () => {
  const user = userEvent.setup();
  const { useChatRuns } = await import('./useChatRuns');
  function Harness() {
    const runs = useChatRuns('proj_dw', () => {});
    vi.spyOn(sessions, 'useChatSessions').mockReturnValue({
      current: { project_id: 'proj_dw', session_id: 's1', lifecycle: 'active' },
      pending: false,
      runs,
    } as ReturnType<typeof sessions.useChatSessions>);
    return (
      <div>
        <TicketVote turn={{ ...startTurn('待核对'), message_id: 'm1', status: 'completed' }} />
        {runs.problem && <p role="alert">{runs.problem}</p>}
      </div>
    );
  }
  vi.stubGlobal('fetch', vi.fn(async () => reply(null, 403)));
  render(<Harness />);
  await user.click(screen.getByText('点赞收录工单'));
  expect(await screen.findByRole('alert')).toHaveTextContent('request_id: r');
});

it('keeps a safe request number when the ticket list fails',async()=>{
  start(()=>reply(null,503));
  expect(await screen.findByText(/工单加载失败/)).toHaveTextContent('request_id: r');
});

it('groups tickets by recorded day and separates approval, pending evaluation and evolution',async()=>{
  const writes:unknown[]=[];
  const approved={...ticket,status:'approved'};
  const promoted={...approved,case_id:'case1'};
  const user=start((path,init)=>{
    if(path===initial) return page([ticket,{...ticket,ticket_id:'T2',question:'另一问题'},
      {...ticket,ticket_id:'T3',question:'昨天问题',created_at:'2026-12-14T23:58:00Z'}]);
    writes.push([path,init.method,init.body]);
    if(path===root+'/T1/approve') return reply(approved);
    if(path===root+'/T1/promote-to-eval') return reply(promoted);
    if(path===root+'/T1/evolution') return reply({ticket_id:promoted.ticket_id,evolution_id:'evo1',feedback_id:'fb1'});
    return reply(null,404);
  });
  await user.click(await screen.findByText(ticket.question));
  await user.keyboard('{Escape}');
  expect(screen.queryByText('剔除退票')).toBeNull();
  expect(screen.getByText(ticket.question).closest('button')).toHaveFocus();
  await user.click(screen.getByText(ticket.question));
  expect(screen.getByText('2026-12-15')).toBeVisible();
  expect(screen.getByText('2026-12-14')).toBeVisible();
  for(const value of ['剔除退票','metric:net_amt','dw.sales.orders']) expect(screen.getByText(value)).toBeVisible();
  expect(screen.queryByText('转为评测题')).toBeNull();
  await user.click(screen.getByText('查看脱敏 SQL'));
  expect(screen.getByText(ticket.verified_sql)).toBeVisible();
  await user.click(screen.getByText('复制 SQL'));
  expect(await navigator.clipboard.readText()).toBe(ticket.verified_sql);
  await user.dblClick(screen.getByText('审定并允许召回'));
  await user.click(await screen.findByText('转为评测题'));
  expect(await screen.findByText(/case1 · 转入时待审未启用/)).toBeVisible();
  await user.click(screen.getByText('转入演化'));
  expect(await screen.findByText(/evo1 · 待处理/)).toBeVisible();
  expect(screen.queryByText('转为评测题')).toBeNull();
  expect(writes).toEqual(['approve','promote-to-eval','evolution'].map(op=>[root+'/T1/'+op,'POST',undefined]));
});

it('confirms removal and clears stale details when the filtered page is empty',async()=>{
  const writes:unknown[]=[];
  const user=start((path,init)=>{
    if(path===initial) return page([{...ticket,status:'approved'}]);
    if(path===root+'?page=1&page_size=20&keyword=&status=in_eval') return page([]);
    writes.push([path,init.method,init.body]);
    return reply({...ticket,status:'removed'});
  },'proj_dw',['eval:manage']);
  await user.click(await screen.findByText(ticket.question));
  expect(screen.queryByText('转入演化')).toBeNull();
  const panel=screen.getByRole('heading',{level:1,name:'历史工单'}).closest('section')!;
  expect(within(panel).getByRole('link',{name:'效果评估'})).toHaveAttribute('href','/p/proj_dw/evaluation');
  const remove=screen.getByText('移除工单');
  await user.click(remove);
  await user.keyboard('{Escape}');
  expect(writes).toEqual([]);
  expect(remove).toHaveFocus();
  await user.click(remove);
  await user.click(screen.getByText('确认移除'));
  const trigger=await screen.findByRole('button',{name:/已移除 · 已停止召回/});
  expect(trigger).toHaveFocus();
  expect(writes).toEqual([[root+'/T1','DELETE',undefined]]);
  expect(screen.queryByText('转为评测题')).toBeNull();
  await user.selectOptions(screen.getByLabelText('工单状态'),'in_eval');
  expect(await screen.findByText('没有符合条件的工单。')).toBeVisible();
  expect(screen.queryByText('剔除退票')).toBeNull();
  expect(screen.queryByText(ticket.verified_sql)).toBeNull();
});

it.each(['knowledge','missing','unsafe'])('never exposes or copies unapproved SQL (%s)',async kind=>{
  const pid=kind==='knowledge'?'kb_gamma':'proj_dw';
  const user=start(()=>page([{...ticket,project_id:pid,
    verified_sql:kind==='unsafe'?'SELECT raw':ticket.verified_sql,verified_dialect:kind==='missing'?null:'Presto'}]),pid);
  await user.click(await screen.findByText(ticket.question));
  expect(screen.getByText('剔除退票')).toBeVisible();
  expect(screen.queryByText('查看脱敏 SQL')).toBeNull();
  expect(screen.queryByText('复制 SQL')).toBeNull();
  expect(screen.queryByText(/SELECT/)).toBeNull();
  if(kind==='knowledge') expect(screen.queryByText('dw.sales.orders')).toBeNull();
});

it('discards a delayed approval when switching projects',async()=>{
  let finish!:(res:Response)=>void;
  const wait=new Promise<Response>(resolve=>{finish=resolve;});
  const user=start(path=>{
    if(path===initial) return page([ticket]);
    if(path===root+'/T1/approve') return wait;
    return page([]);
  });
  await user.click(await screen.findByText(ticket.question));
  await user.click(screen.getByText('审定并允许召回'));
  await user.click(screen.getByTestId('header-project-context'));
  await user.click(screen.getByTestId('project-option-kb_gamma'));
  expect(await screen.findByText('没有符合条件的工单。')).toBeVisible();
  await act(async()=>finish(reply({...ticket,status:'approved'})));
  expect(screen.queryByText('剔除退票')).toBeNull();
  expect(screen.queryByText(ticket.question)).toBeNull();
});

it.each([403,409])('clears revoked or stale tickets on %s',async status=>{
  const user=start(path=>path===initial?page([ticket]):reply(null,status));
  await user.click(await screen.findByText(ticket.question));
  await user.click(screen.getByText('审定并允许召回'));
  expect(await screen.findByText(status===403?/无权操作当前项目工单/:/工单状态已变化/)).toHaveTextContent('request_id: r');
  expect(screen.queryByText('剔除退票')).toBeNull();
  expect(screen.queryByText(ticket.question)).toBeNull();
});

it('uses server pagination, resetting to page one when searching for a different ticket',async()=>{
  const user=start(path=>{
    if(path===initial) return reply({items:[ticket],total:21,page:1,page_size:20,total_pages:2});
    if(path===root+'?page=2&page_size=20&keyword=') return reply({
      items:[{...ticket,question:'第二页工单',ticket_id:'T21'}],total:21,page:2,page_size:20,total_pages:2});
    if(path===root+'?page=1&page_size=20&keyword=missing') return page([]);
    return reply(null,400);
  });
  await user.click(await screen.findByText(ticket.question));
  await user.click(screen.getByText('下一页'));
  expect(await screen.findByText('第二页工单')).toBeVisible();
  expect(screen.queryByText('剔除退票')).toBeNull();
  expect(screen.getByText('下一页')).toBeDisabled();
  await user.type(screen.getByLabelText('搜索工单'),'missing{Enter}');
  expect(await screen.findByText('没有符合条件的工单。')).toBeVisible();
});

it('returns focus to the current filter when approval removes its last pending match',async()=>{
  let changed=false;
  const user=start(path=>{
    if(path===root+'/T1/approve'){
      changed=true;
      return reply({...ticket,status:'approved'});
    }
    return page(changed?[]:[ticket]);
  });
  const filter=await screen.findByLabelText('工单状态');
  await user.selectOptions(filter,'pending');
  await user.click(await screen.findByText(ticket.question));
  await user.click(screen.getByText('审定并允许召回'));
  expect(await screen.findByText('没有符合条件的工单。')).toBeVisible();
  expect(filter).toHaveFocus();
});

it('returns focus to the approved filter after removal without promising recall',async()=>{
  let removed=false;
  const user=start((path,init)=>{
    if(path===root+'/T1' && init.method==='DELETE'){
      removed=true;
      return reply({...ticket,status:'removed'});
    }
    return page(removed?[]:[{...ticket,status:'approved'}]);
  });
  const filter=await screen.findByLabelText('工单状态');
  await user.selectOptions(filter,'approved');
  await user.click(await screen.findByText(ticket.question));
  expect(screen.queryByText(/可召回/)).toBeNull();
  await user.click(screen.getByText('移除工单'));
  await user.click(screen.getByText('确认移除'));
  expect(await screen.findByText('没有符合条件的工单。')).toBeVisible();
  expect(filter).toHaveFocus();
});

it.each([true,false])('loads only the case bank for an authorized evaluator %s',async allowed=>{
  const paths:string[]=[];
  start(path=>{paths.push(path);return page([]);},'proj_dw',allowed?['eval:manage']:['distill:manage'],'evaluation');
  if(allowed) expect(await screen.findByText('没有符合条件的题目。')).toBeVisible();
  else expect(await screen.findByTestId('state-forbidden')).toHaveTextContent('IAM_PERMISSION_DENIED');
  expect(paths).toEqual(allowed?['/api/v1/eval/proj_dw/cases?page=1&page_size=20&keyword=']:[]);
});

it('renders safely outside router context and hides evaluation link without eval permission', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => page([])));
  const { TicketPanel } = await import('./TicketPanel');
  render(<TicketPanel project={{
    project_id: 'proj_dw', name: '销售数仓', type: 'warehouse', status: 'active',
    description: '', dtb_pull_configured: true, b_table_count: 1, members_version: 1,
    git_repo_url: '', created_at_utc: '', updated_at_utc: '',
    storage_backend: 'postgresql', provision_state: { postgresql: 'done' },
  }} canEvolve={false} canEvaluate={true} />);
  expect(await screen.findByText('没有符合条件的工单。')).toBeVisible();
  expect(screen.queryByRole('link', { name: /效果评估/ })).toBeNull();
});
