import {render, screen, within} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach, expect, it, vi} from 'vitest';
import {AlignmentReview} from './AlignmentReview';
import {ReviewWorkspace} from './ReviewBatch';

const root='/api/v1/distillation/dw/alignment';
const target={reconcile_side:'c_head',target_ref:'air.tickets',diff_fingerprint:'a'.repeat(64)};
const record={...target,scope_epoch:7,ignore_id:'x/1',reason:'工作台人工忽略',ignored_by:'u1',ignored_at:'2026-12-01T00:00:00Z'};
afterEach(()=>vi.unstubAllGlobals());

function mount(readOnly=false, rejection=0, legacy=false, search='?job_id=old&b_version=old&entity_ref=old') {
  const onUnauthorized=vi.fn();
  const writes:unknown[]=[];
  const reads:string[]=[];
  let ignored=false;
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    const write=init.method==='POST' || init.method==='DELETE';
    if(write) {
      writes.push([init.method,path,init.body && JSON.parse(String(init.body))]);
      if(!rejection) ignored=init.method==='POST';
    }
    const params=new URL(path,'http://localhost').searchParams;
    const reconcile_side=params.get('reconcile_side') ?? 'c_head';
    const row={...target,reconcile_side,scope_epoch:legacy?undefined:7,diff_kind:'missing_column',severity:'hard',state:ignored?'ignored':'open',
      target:'air.tickets',direction:'b_to_c',reason:'字段缺失',evidence:['缺少 refund_ticket_cnt'],proposal_id:'p1',
      observed:{affected_refs:['metric:air__refund_ticket_cnt','metric:air__net_ticket_cnt','metric:air__refund_ticket_ratio']}};
    const items=params.get('state')==='resolved' ? [{...row,state:'resolved',target_ref:'air.closed'}] :
      reconcile_side==='c_live' ? [{...row,alignment_id:'live-id',target_ref:'air.online',state:'pending_publish'}] : [row,
        {...row,alignment_id:'head-id',target_ref:'air.price',state:'in_review',severity:'soft',evidence:[],proposal_id:null,observed:{}},
        {...row,target_ref:'air.price',diff_fingerprint:'b'.repeat(64),state:'in_review',proposal_id:'p2',observed:{}}];
    if(!write) reads.push(path);
    const data=write ? (ignored ? record : null) : path===root+'/ignores' ? {items:[
      ...(!legacy?[{...record,scope_epoch:6,ignore_id:'old'}]:[]), {...record,reconcile_side:'c_live',ignore_id:'live'},
      {...record,target_ref:'air.price',ignore_id:'price'}, {...record,diff_fingerprint:'c'.repeat(64),ignore_id:'other'}, record,
    ]} : {items,reconcile_side,b_version:'B3',coverage_complete:false,remaining:1,processed:2,failed:0};
    const status=write && rejection || 200;
    const code=status===409?'ALIGNMENT_SCOPE_EPOCH_MISMATCH':status===200?'OK':'DENIED';
    return new Response(JSON.stringify({code,message:'test',request_id:'r',data:status===200?data:null}),{status});
  }));
  render(<ReviewWorkspace projectId="dw" canAlign canReadBuilds onUnauthorized={onUnauthorized}>
    <AlignmentReview projectId="dw" readOnly={readOnly} search={search}
      onUnauthorized={onUnauthorized} render={id=><p>{id || '审校队列'}</p>}/>
  </ReviewWorkspace>);
  return {user:userEvent.setup(),writes,reads,onUnauthorized};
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
  expect(screen.getAllByText('air.price')).toHaveLength(2);
  await user.click(screen.getByRole('button',{name:'全部'}));
  await user.click(screen.getByText('C_live（在线发布）'));
  expect(await screen.findByText('air.online')).toBeVisible();
  expect(screen.queryByText('air.price')).toBeNull();
});

it.each([false,true])('只撤销匹配的忽略并刷新到待处理（旧行缺少范围版本 %s）',async legacy=>{
  const {user,writes}=mount(false,0,legacy);
  const row=within(await screen.findByRole('row',{name:/air.tickets/}));
  await user.click(row.getByText('忽略该指纹'));
  await user.click(screen.getByRole('button',{name:'已忽略'}));
  await user.click(await screen.findByRole('button',{name:'取消忽略'}));
  await user.click(screen.getByRole('button',{name:'待处理'}));
  expect(await screen.findByText('air.tickets')).toBeVisible();
  expect(writes).toStrictEqual([['POST',root+'/ignores',{...target,expected_scope_epoch:legacy?1:7,reason:'工作台人工忽略'}],
    ['DELETE',root+'/ignores/x%2F1',undefined]]);
});

it('范围版本冲突时提示刷新并暂停忽略',async()=>{
  const {user}=mount(false,409);
  const row=within(await screen.findByRole('row',{name:/air.tickets/}));
  await user.click(row.getByText('忽略该指纹'));
  expect(await screen.findByText(/范围已变化.*刷新/)).toBeVisible();
  expect(row.getByText('忽略该指纹')).toBeDisabled();
  await user.click(screen.getByText('刷新对齐结果'));
  expect(row.getByText('忽略该指纹')).toBeEnabled();
});

it('按侧查询已自动关闭项，退出筛选时重新读取活跃队列',async()=>{
  const {user,reads}=mount();
  await screen.findByText('air.tickets');
  await user.click(screen.getByRole('button',{name:'已自动关闭'}));
  expect(await screen.findByText('air.closed')).toBeVisible();
  expect(reads.at(-1)).toBe(root+'?reconcile_side=c_head&state=resolved');
  expect(screen.queryByText('忽略该指纹')).toBeNull();
  await user.click(screen.getByText('C_live（在线发布）'));
  expect(reads.at(-1)).toBe(root+'?reconcile_side=c_live&state=resolved');
  await user.click(screen.getByText('全部'));
  expect(await screen.findByText('air.online')).toBeVisible();
  expect(reads.at(-1)).toBe(root+'?reconcile_side=c_live');
});

it('按根因汇总去重受影响资产数，展开展示受影响指标并保留明细操作',async()=>{
  const {user}=mount();
  await screen.findByText('air.tickets');
  await user.click(screen.getByText('按根因汇总'));
  const ticketSummary=screen.getByText(/missing_column.*air.tickets.*受影响 3 项资产/);
  await user.click(ticketSummary);
  expect(screen.getByText('metric:air__refund_ticket_cnt')).toBeVisible();
  expect(screen.getByText('metric:air__net_ticket_cnt')).toBeVisible();
  expect(screen.getByText('metric:air__refund_ticket_ratio')).toBeVisible();
  const summary=screen.getByText(/missing_column.*air.price.*受影响 1 项资产（2 条记录）/);
  await user.click(summary);
  await user.click(screen.getByText('核对提案 p2'));
  expect(screen.getByText('p2')).toBeVisible();
  await user.click(screen.getByText('返回对齐结果'));
  await user.click(screen.getByText('按明细列表'));
  expect(screen.getAllByRole('row')).toHaveLength(4);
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

it('从工作台按记录标识打开没有提案的差异，可回到当前队列',async()=>{
  const {user}=mount(false,0,false,'?alignment_id=head-id&reconcile_side=c_head');
  expect(await screen.findByText('air.price')).toBeVisible();
  expect(screen.queryByText('air.tickets')).toBeNull();
  await user.click(screen.getByText('查看该侧全部差异'));
  expect(screen.getByText('air.tickets')).toBeVisible();
});

it('工作台定位线上差异并提示失效的标识',async()=>{
  const {reads}=mount(false,0,false,'?alignment_id=missing&reconcile_side=c_live');
  expect(await screen.findByText(/当前队列中没有这条差异/)).toBeVisible();
  expect(reads.at(-1)).toBe(root+'?reconcile_side=c_live');
  expect(screen.queryByText('air.online')).toBeNull();
});
