import {render, screen, within} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach, expect, it, vi} from 'vitest';
import {AlignmentReview} from './AlignmentReview';
import {ReviewWorkspace} from './ReviewBatch';

const root='/api/v1/distillation/dw/alignment';
const target={reconcile_side:'c_head',target_ref:'air.tickets',diff_kind:'missing_column',diff_fingerprint:'current'};
afterEach(()=>vi.unstubAllGlobals());

function mount(readOnly=false, rejection=0) {
  const onUnauthorized=vi.fn();
  const writes:unknown[]=[];
  let ignored=false;
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    const write=init.method==='POST' || init.method==='DELETE';
    if(write) {
      writes.push([init.method,path,init.body && JSON.parse(String(init.body))]);
      ignored=init.method==='POST';
    }
    const items=[{...target,severity:'hard',state:ignored?'ignored':'open',evidence:['缺少 refund_ticket_cnt'],proposal_id:'p1'},
      {...target,target_ref:'air.price',state:'in_review',severity:'soft',evidence:[]},
      {...target,reconcile_side:'c_live',target_ref:'air.online',state:'pending_publish',severity:'diagnostic',evidence:[]}];
    const data=path===root?{items,coverage_complete:false,remaining:1,processed:2,failed:0}:
      {items:ignored?[{...target,diff_fingerprint:'old',ignore_id:'old'},{...target,ignore_id:'x/1'}]:[]};
    const status=write && rejection || 200;
    return new Response(JSON.stringify({code:status===200?'OK':'DENIED',message:'test',request_id:'r',data}),{status});
  }));
  render(<ReviewWorkspace projectId="dw" canAlign canReadBuilds onUnauthorized={onUnauthorized}>
    <AlignmentReview projectId="dw" readOnly={readOnly} search="?job_id=old&b_version=old&entity_ref=old"
      onUnauthorized={onUnauthorized} render={id=><p>{id || '审校队列'}</p>}/>
  </ReviewWorkspace>);
  return {user:userEvent.setup(),writes,onUnauthorized};
}

it('旧链接不限制当前队列，按状态和对账侧查看证据及提案',async()=>{
  const {user}=mount();
  const row=within(await screen.findByRole('row',{name:/air.tickets/}));
  for(const text of ['hard','missing_column','缺少 refund_ticket_cnt','待处理']) expect(row.getByText(text)).toBeVisible();
  expect(screen.getByText('审校队列')).toBeVisible();
  await user.click(row.getByText('核对提案 p1'));
  expect(screen.getByText('p1')).toBeVisible();
  await user.click(screen.getByText('返回对齐结果'));
  await user.click(screen.getByRole('button',{name:'审校中'}));
  expect(screen.queryByText('air.tickets')).toBeNull();
  expect(screen.getByText('air.price')).toBeVisible();
  await user.click(screen.getByRole('button',{name:'全部'}));
  await user.click(screen.getByText('C_live（在线发布）'));
  expect(screen.getByText('air.online')).toBeVisible();
  expect(screen.queryByText('air.price')).toBeNull();
});

it('只撤销当前侧、目标和证据一致的忽略，刷新后回到待处理',async()=>{
  const {user,writes}=mount();
  const row=within(await screen.findByRole('row',{name:/air.tickets/}));
  await user.click(row.getByText('忽略该指纹'));
  await user.click(screen.getByRole('button',{name:'已忽略'}));
  await user.click(await screen.findByRole('button',{name:'取消忽略'}));
  await user.click(screen.getByRole('button',{name:'待处理'}));
  expect(await screen.findByText('air.tickets')).toBeVisible();
  expect(writes).toEqual([['POST',root+'/ignores',target],['DELETE',root+'/ignores/x%2F1',undefined]]);
});

it('只读时保留查看入口并隐藏写入操作',async()=>{
  mount(true);
  expect(await screen.findByText('核对提案 p1')).toBeVisible();
  expect(screen.queryByRole('button',{name:/扫描|忽略该指纹|取消忽略/})).toBeNull();
});

it.each([401,403])('忽略返回 %i 时清空工作台',async status=>{
  const {user,onUnauthorized}=mount(false,status);
  const row=within(await screen.findByRole('row',{name:/air.tickets/}));
  await user.click(row.getByText('忽略该指纹'));
  expect(await screen.findByRole('alert')).toHaveTextContent('无权访问');
  expect(screen.queryByText('air.tickets')).toBeNull();
  expect(onUnauthorized).toHaveBeenCalledTimes(status===401?1:0);
});
