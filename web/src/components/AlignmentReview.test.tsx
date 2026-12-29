import {fireEvent, render, screen, waitFor, within} from '@testing-library/react';
import {affectedAssets} from './AlignmentDiffDetail';
import type {DeclarativeAlignmentItem} from '../lib/distillationApi';
import userEvent from '@testing-library/user-event';
import {afterEach, expect, it, vi} from 'vitest';
import {AlignmentDiffDetail,AlignmentReview} from './AlignmentReview';
import {ReviewWorkspace} from './ReviewBatch';

const root='/api/v1/distillation/dw/alignment';
const target={reconcile_side:'c_head',target_ref:'air.tickets',diff_fingerprint:'a'.repeat(64)};
const record={...target,scope_epoch:7,ignore_id:'x/1',reason:'已核对，等待上游修复',ignored_by:'u1',ignored_at:'2026-12-01T00:00:00Z'};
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
    ]} : {items,reconcile_side,b_version:'B3',coverage_complete:true,remaining:0,processed:2,failed:0};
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

async function submitIgnore(user:ReturnType<typeof userEvent.setup>,row:ReturnType<typeof within>){
  await user.click(row.getByText('忽略该指纹'));
  await user.type(row.getByLabelText('忽略理由'),`  ${record.reason}  `);
  await user.click(row.getByText('确认忽略'));
}

it('拒绝空白理由，Esc 关闭后焦点回到原按钮',async()=>{
  const {user,writes}=mount();
  const row=within(await screen.findByRole('row',{name:/air.tickets/}));
  const opener=row.getByText('忽略该指纹');
  await user.click(opener);
  const input=row.getByLabelText('忽略理由');
  expect(input).toHaveFocus();
  expect(input).toHaveAccessibleDescription(/fingerprint.*scope_epoch/);
  await user.click(row.getByText('确认忽略'));
  expect(input).toHaveAccessibleDescription(/请填写/);
  fireEvent.change(input,{target:{value:'字'.repeat(513)}});
  await user.click(row.getByText('确认忽略'));
  expect(input).toHaveAccessibleDescription(/请填写/);
  await user.clear(input);
  await user.type(input,'   ');
  await user.click(row.getByText('确认忽略'));
  expect(input).toHaveAccessibleDescription(/请填写/);
  expect(writes).toEqual([]);
  await user.keyboard('{Escape}');
  expect(opener).toHaveFocus();
});

it.each([false,true])('只撤销匹配的忽略并刷新到待处理（旧行缺少范围版本 %s）',async legacy=>{
  const {user,writes}=mount(false,0,legacy);
  const row=within(await screen.findByRole('row',{name:/air.tickets/}));
  await submitIgnore(user,row);
  await user.click(screen.getByRole('button',{name:'已忽略'}));
  await user.click(await screen.findByRole('button',{name:'取消忽略'}));
  await user.click(screen.getByRole('button',{name:'待处理'}));
  expect(await screen.findByText('air.tickets')).toBeVisible();
  expect(writes).toStrictEqual([['POST',root+'/ignores',{...target,expected_scope_epoch:legacy?1:7,reason:record.reason}],
    ['DELETE',root+'/ignores/x%2F1',undefined]]);
});

it('范围版本冲突时提示刷新并暂停忽略',async()=>{
  const {user}=mount(false,409);
  const row=within(await screen.findByRole('row',{name:/air.tickets/}));
  await submitIgnore(user,row);
  expect(await screen.findByText(/范围已变化.*刷新/)).toHaveTextContent('请求编号 r');
  expect(row.getByLabelText('忽略理由')).toHaveValue(`  ${record.reason}  `);
  expect(row.getByLabelText('忽略理由')).toHaveAccessibleDescription(/范围已变化/);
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
  await submitIgnore(user,row);
  expect(await screen.findByRole('alert')).toHaveTextContent('无权访问');
  expect(screen.queryByText('air.tickets')).toBeNull();
  expect(onUnauthorized).toHaveBeenCalledTimes(status===401?1:0);
});

it.each([
  ['absent',{},['air.tickets']],
  ['empty',{affected_refs:[]},[]],
  ['malformed',{affected_refs:'bad'},['air.tickets']],
  ['invalid entries',{affected_refs:[null,3,'  ',{}]},[]],
  ['duplicates',{affected_refs:[' metric:a ','metric:a','metric:b']},['metric:a','metric:b']],
] as const)('affectedAssets %s',(_,observed,expected)=>{
  const row={...target,observed} as DeclarativeAlignmentItem;
  expect(affectedAssets([row,row])).toEqual(expected);
});

it('切换筛选和分组保留草稿，成功移除当前行后焦点回到筛选',async()=>{
  const {user}=mount();
  await screen.findByText('air.tickets');
  const filter=screen.getByRole('button',{name:'待处理'});
  await user.click(filter);
  await user.click(screen.getByText('忽略该指纹'));
  await user.type(screen.getByLabelText('忽略理由'),record.reason);
  await user.click(screen.getByRole('button',{name:'审校中'}));
  await user.click(screen.getByText('按根因汇总'));
  await user.click(filter);
  await user.click(screen.getByText(/missing_column.*air.tickets/));
  expect(screen.getByLabelText('忽略理由')).toHaveValue(record.reason);
  await user.click(screen.getByText('确认忽略'));
  await waitFor(()=>expect(filter).toHaveFocus());
  expect(screen.queryByText('air.tickets')).toBeNull();
});

it('写入期间切换筛选和分组仍回读已忽略记录',async()=>{
  const {user}=mount();
  const original=fetch;
  let release!:()=>void;
  const gate=new Promise<void>(resolve=>{release=resolve;});
  vi.stubGlobal('fetch',async(path:string,init:RequestInit)=>{
    if(init.method==='POST') await gate;
    return original(path,init);
  });
  await submitIgnore(user,within(await screen.findByRole('row',{name:/air.tickets/})));
  await user.click(screen.getByRole('button',{name:'已忽略'}));
  await user.click(screen.getByText('按根因汇总'));
  release();
  await user.click(await screen.findByText(/missing_column.*air.tickets/));
  expect(await screen.findByText(/忽略理由 · 已核对/)).toBeVisible();
});

it.each([401,403])('对侧 %i 无需等待另一个请求，撤销读取且仅通知一次',async status=>{
  const onUnauthorized=vi.fn();
  let sibling:AbortSignal|null|undefined;
  vi.stubGlobal('fetch',async(path:string,init:RequestInit)=>{
    if(path.endsWith('c_head')){
      sibling=init.signal;
      return new Promise<Response>(()=>{});
    }
    return new Response(JSON.stringify({code:'DENIED',request_id:'deny-id',message:'denied',data:null}),{status});
  });
  render(<AlignmentDiffDetail projectId="dw" fingerprint="id" side="c_head" readOnly={false} onUnauthorized={onUnauthorized}/>);
  expect(await screen.findByRole('alert')).toHaveTextContent(/无权.*deny-id/);
  expect(sibling?.aborted).toBe(true);
  expect(onUnauthorized).toHaveBeenCalledTimes(status===401?1:0);
});

it.each([
  ['history','历史扫描记录（非最新快照）'],['partial','历史扫描记录（非最新快照）'],
  ['peer-history','对侧扫描未覆盖'],['peer-partial','对侧扫描未覆盖'],
  ['failure','对侧加载失败，无法核对'],['absent','对侧无此差异'],
])('比较时区分历史记录、未覆盖与读取失败 %s',async(mode,label)=>{
  vi.stubGlobal('fetch',async(path:string)=>{
    const peer=path.endsWith('c_live');
    const side=peer?'c_live':'c_head';
    const failed=peer && mode==='failure';
    const row={...target,reconcile_side:side,alignment_id:'id',state:'open',severity:'hard',diff_kind:'missing_column',
      generation:mode===(peer?'peer-history':'history')?1:2,observed:{column:'amount'}};
    const data={items:peer && mode==='absent'?[]:[row],generation:2,b_version:'B3',coverage_complete:mode!==(peer?'peer-partial':'partial')};
    return new Response(JSON.stringify({code:failed?'FAILED':'OK',request_id:'peer-id',message:'test',data:failed?null:data}),{status:failed?500:200});
  });
  render(<AlignmentDiffDetail projectId="dw" fingerprint="id" side="c_head" readOnly={false} onUnauthorized={vi.fn()}/>);
  expect(await screen.findByText(label)).toBeVisible();
  expect(screen.queryByText('无匹配记录')).toBeNull();
  if(mode==='failure') expect(screen.getByText(/peer-id/)).toBeVisible();
  if(mode==='history' || mode==='partial'){
    expect(screen.queryByText('B_latest')).toBeNull();
    expect(screen.getByText('忽略该指纹')).toBeDisabled();
  }
});

function focusedReport(){
  let ignored=false;
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    const side=new URL(path,'http://localhost').searchParams.get('reconcile_side') ?? 'c_head';
    if(init.method==='POST' || init.method==='DELETE'){
      writes.push([init.method,path,init.body && JSON.parse(String(init.body))]);
      if(!path.endsWith('/scan')) ignored=init.method==='POST';
    }
    const row={...target,reconcile_side:side,alignment_id:`${side}-id`,scope_epoch:7,
      diff_kind:'type_incompatible',severity:'hard',state:ignored?'ignored':'open',occurrence_count:4,
      target:'air.tickets',reason:'类型不兼容',proposal_id:'p1',evidence:['B1 类型变化'],
      expected:{column:'refund',data_type:side==='c_head'?'decimal':'bigint'},
      observed:{column:'refund',data_type:'string',lineage:['raw.tickets'],affected_refs:['metric:refund']}};
    const data=path===root+'/ignores'?{items:[{...record,scope_epoch:6,ignore_id:'old'},record]}:
      {items:[{...row,alignment_id:'other',diff_fingerprint:'b'.repeat(64),target_ref:'other'},row],reconcile_side:side,b_version:'B3'};
    return new Response(JSON.stringify({code:'OK',message:'',request_id:'r',data}));
  }));
  return {user:userEvent.setup(),writes};
}

it('刷新时两侧同时拒绝，立即清除已加载内容且只通知一次',async()=>{
  const {user}=focusedReport();
  const onUnauthorized=vi.fn();
  render(<AlignmentDiffDetail projectId="dw" fingerprint="c_head-id" side="c_head" readOnly={false} onUnauthorized={onUnauthorized}/>);
  await screen.findByText('metric:refund');
  vi.stubGlobal('fetch',async()=>new Response(JSON.stringify({code:'DENIED',request_id:'revoked',message:'denied',data:null}),{status:403}));
  await user.click(screen.getByText('刷新对齐结果'));
  expect(await screen.findByRole('alert')).toHaveTextContent('revoked');
  expect(screen.queryByText('metric:refund')).toBeNull();
  expect(screen.queryByRole('table')).toBeNull();
  expect(onUnauthorized).toHaveBeenCalledTimes(0);
});

it('嵌入详情按记录标识比较三侧，核对提案、忽略、撤销并发起扫描',async()=>{
  const {user,writes}=focusedReport();
  const onChanged=vi.fn();
  const onOpenProposal=vi.fn();
  render(<AlignmentDiffDetail projectId="dw" fingerprint="c_head-id" side="c_head" readOnly={false}
    canReadBuilds onUnauthorized={vi.fn()} onOpenProposal={onOpenProposal} onChanged={onChanged}/>);
  const table=within(await screen.findByRole('table',{name:'预期与实际差异'}));
  for(const text of ['C_live','C_head','B_latest','实际 · B3','decimal','bigint','string']) expect(table.getByText(text)).toBeVisible();
  expect(table.getByText(/raw.tickets/)).toBeVisible();
  for(const text of ['metric:refund','B1 类型变化','hard','type_incompatible','累计发现 4 次']) expect(screen.getByText(text)).toBeVisible();
  await user.click(screen.getByText('核对提案 p1'));
  expect(onOpenProposal).toHaveBeenCalledWith('p1');
  await submitIgnore(user,within(screen.getByRole('region',{name:'B-C 对齐差异'})));
  const unignore=await screen.findByRole('button',{name:'取消忽略'});
  expect(unignore).toHaveFocus();
  await user.click(unignore);
  await screen.findByRole('button',{name:'忽略该指纹'});
  await user.click(screen.getByText('扫描对齐目标'));
  expect(onChanged).toHaveBeenCalledTimes(3);
  expect(writes).toEqual([['POST',root+'/ignores',{...target,expected_scope_epoch:7,reason:record.reason}],
    ['DELETE',root+'/ignores/x%2F1',undefined],['POST',root+'/scan',{limit:60,reconcile_side:'c_head'}]]);
});

it('嵌入工作台按侧和差异指纹定位，只读时无操作，切换后清除旧目标',async()=>{
  focusedReport();
  const props={projectId:'dw',readOnly:true,onUnauthorized:vi.fn(),embedded:true,focusSide:'c_live' as const};
  const view=render(<AlignmentReview {...props} focusFingerprint={target.diff_fingerprint}/>);
  expect(await screen.findByRole('heading',{name:'C_live · air.tickets'})).toBeVisible();
  expect(screen.queryByRole('button',{name:/忽略|扫描/})).toBeNull();
  expect(screen.getByRole('link',{name:'核对提案 p1'})).toHaveAttribute('href','/p/dw/distillation/all?proposal=p1');
  view.rerender(<AlignmentReview {...props} focusFingerprint="c_head-id"/>);
  expect(await screen.findByText(/未找到唯一匹配/)).toBeVisible();
  expect(screen.queryByText('metric:refund')).toBeNull();
});

it('从工作台按记录标识打开没有提案的差异，可回到当前队列',async()=>{
  const {user}=mount(false,0,false,'?alignment_id=head-id&reconcile_side=c_head');
  expect(await screen.findByRole('heading',{name:'C_head · air.price'})).toBeVisible();
  expect(screen.queryByText('air.tickets')).toBeNull();
  await user.click(screen.getByText('返回对齐列表'));
  expect(await screen.findByText('air.tickets')).toBeVisible();
  await user.click(within(screen.getAllByRole('row',{name:/air.price/})[0]).getByText('查看三方对比详情'));
  expect(await screen.findByRole('table',{name:'预期与实际差异'})).toBeVisible();
  await user.click(screen.getByText('返回对齐列表'));
  await waitFor(()=>expect(within(screen.getAllByRole('row',{name:/air.price/})[0]).getByText('查看三方对比详情')).toHaveFocus());
});

it('工作台定位线上差异并提示失效的标识',async()=>{
  const {reads}=mount(false,0,false,'?alignment_id=missing&reconcile_side=c_live');
  expect(await screen.findByText(/未找到唯一匹配/)).toBeVisible();
  expect(reads).toContain(root+'?reconcile_side=c_live');
  expect(screen.queryByText('air.online')).toBeNull();
});
