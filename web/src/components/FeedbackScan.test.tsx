import {act, cleanup, fireEvent, render, screen, within} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach, expect, it, vi} from 'vitest';
import type {components} from '../api/schema.generated';
import {DistillationReviewPanel} from './DistillationReviewPanel';

const project:components['schemas']['ProjectItem']={project_id:'proj_dw',name:'订单分析',type:'warehouse',status:'active',
  description:'',git_repo_url:'',dtb_pull_configured:true,storage_backend:'postgresql',provision_state:{postgresql:'done'},b_table_count:0,members_version:1,
  created_at_utc:'2026-12-01T00:00:00Z',updated_at_utc:'2026-12-01T00:00:00Z'};
const root='/api/v1/distillation/proj_dw/';
const report={
  scan_id:'scan-1',channel:'conversation',release_id:'r9',created_at:'2026-12-15T05:00:00Z',
  start:'2026-12-01T00:00:00.000Z',end:'2026-12-13T00:00:00.000Z',
  discovered:0,qualified:0,scanned:8,registered:5,budget_blocked:2,deduplicated:3,queued:2,drafted:1,failed:2,skipped:1,failures:['当日自动起草额度已用尽','单条调查超出时间窗'],
} satisfies components['schemas']['ScanReport'];
const empty={items:[],total:0,page:1,page_size:20,total_pages:0};
function reply(data:unknown,status=200){
  return new Response(JSON.stringify({code:status===200?'OK':'ERROR',message:'原始报错勿回显',request_id:'scan',data}),{status});
}
function wizardReply(path:string){
  if(path.includes('/catalog-tree')) return reply({project_id:path.split('/')[4],personal_key_required:false,total_tables:0,queryable_count:0,lineage_only_count:0,catalogs:[]});
  if(path.includes('/jobs?')) return reply({...empty,active_job_id:null,current:null});
  if(path.includes('/templates?')) return reply({...empty,page_size:10});
}
function openScan(){
  fireEvent.click(screen.getByRole('button',{name:/2 · 采集 SQL/}));
}
function fields(){
  fireEvent.change(screen.getByLabelText('开始时间（UTC）'),{target:{value:'2026-12-01T00:00'}});
  fireEvent.change(screen.getByLabelText('结束时间（UTC）'),{target:{value:'2026-12-13T00:00'}});
  fireEvent.change(screen.getByLabelText('扫描上限'),{target:{value:'36'}});
}
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it('scans summary clues on explicit selection and separates queued from drafted',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  const reads:string[]=[];
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(init.method==='POST'){
      writes.push([path,JSON.parse(String(init.body))]);
      return reply(report);
    }
    reads.push(path);
    return reply(path.endsWith('/scans')?[]:empty);
  }));
  render(<DistillationReviewPanel project={project} canRetryFeedback subView="conversation"/>);
  await user.selectOptions(await screen.findByLabelText('对话扫描范围'),'summary');
  const submit=await screen.findByRole('button',{name:'扫描对话'});
  expect(submit).toBeDisabled();
  expect(screen.getByText(/本人已完成的澄清/)).toBeVisible();
  expect(screen.getByText(/排除评测/)).toBeVisible();
  fields();
  await user.click(screen.getByLabelText(/我已获授权/));
  await user.dblClick(submit);
  expect(await screen.findByText('扫描 8')).toBeVisible();
  for(const value of ['去重 3','入队 2','成稿 1','失败 2','跳过 1',...report.failures]){
    expect(screen.getByText(value)).toBeVisible();
  }
  expect(submit).toBeDisabled();
  expect(writes).toEqual([[root+'conversation/extract',{start:report.start,end:report.end,authorized:true,limit:36}]]);
  expect(reads.filter(path=>path.includes('/conversation/items?'))).toHaveLength(2);
  expect(reads).toContain(root+'conversation/scans');
});

it('defaults to full interactions without granting consent and records the selected mode',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(init.method==='POST'){
      writes.push([path,JSON.parse(String(init.body))]);
      return reply({...report,mode:'interaction'});
    }
    return reply(path.endsWith('/scans')?[]:empty);
  }));
  render(<DistillationReviewPanel project={project} canRetryFeedback subView="conversation"/>);
  const mode=await screen.findByLabelText('对话扫描范围');
  expect(mode).toHaveValue('interaction');
  expect(screen.getByLabelText(/我已获授权/)).not.toBeChecked();
  expect(writes).toEqual([]);
  fields();
  const consent=screen.getByLabelText(/我已获授权/);
  await user.click(consent);
  await user.selectOptions(mode,'summary');
  expect(consent).not.toBeChecked();
  await user.click(consent);
  await user.selectOptions(mode,'interaction');
  expect(consent).not.toBeChecked();
  expect(screen.getByLabelText('扫描范围预览')).toHaveTextContent('本项目已授权的完整交互');
  expect(screen.getByText(/完整提问、用户看到的完整回答和每条 SQL 的正文与状态/)).toBeVisible();
  const submit=screen.getByRole('button',{name:'提取完整交互'});
  expect(submit).toBeDisabled();
  await user.click(consent);
  await user.click(submit);
  expect(await screen.findByText('完整交互 · 扫描 8')).toBeVisible();
  expect(screen.getByText('登记 5')).toBeVisible();
  expect(screen.getByText('预算阻塞 2')).toBeVisible();
  expect(screen.getByText(/额度或调查预算受限.*重试/)).toBeVisible();
  expect(consent).not.toBeChecked();
  expect(writes).toEqual([[root+'conversation/extract',{start:report.start,end:report.end,authorized:true,limit:36,mode:'interaction'}]]);
});

const record={source_id:'log_22',occurred_at:'2026-12-01T13:00:00+08:00',dialect:'Presto',sql:'SELECT quantity FROM orders'};
it.each(['paste','upload'])('sends only the authorized SQL batch via %s, clears it and shows its source',async mode=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  const candidate={item_id:'i9',channel:'coldstart',question:'订单量口径',release_id:'r9',status:'open',
    source_kind:'sql',source_refs:['log_22'],trigger_count:3};
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(init.method==='POST'){
      writes.push([path,JSON.parse(String(init.body))]);
      return reply({...report,channel:'coldstart',mode:'discovery'});
    }
    if(path.endsWith('/scans')) return reply([]);
    if(path.endsWith('/items/i9')) return reply(candidate);
    return wizardReply(path)??reply(writes.length?{...empty,total:1,items:[candidate]}:empty);
  }));
  render(<DistillationReviewPanel project={project} canRetryFeedback subView="coldstart"/>);
  openScan();
  const submit=await screen.findByRole('button',{name:'扫描历史 SQL'});
  expect(screen.getByText(/仅静态分析获准且已脱敏的历史 SQL，不会执行/)).toBeVisible();
  expect(screen.getByText(/独立证据/)).toBeVisible();
  fields();
  fireEvent.change(screen.getByLabelText('最低模板频次'),{target:{value:'1'}});
  const textarea=screen.getByLabelText('脱敏 SQL 批次');
  const consent=screen.getByLabelText(/我已获授权/);
  const value=JSON.stringify([record]);
  if(mode==='paste') fireEvent.change(textarea,{target:{value}});
  else await user.upload(screen.getByLabelText('上传 JSON 文件'),new File([value],'batch.json',{type:'application/json'}));
  const preview=screen.getByLabelText('扫描范围预览');
  expect(preview).toHaveTextContent('2026-12-01T00:00 至 2026-12-13T00:00');
  expect(preview).toHaveTextContent('上限 36 条');
  expect(preview).toHaveTextContent('最低频次 1');
  expect(preview).not.toHaveTextContent(record.sql);
  await user.click(consent);
  await user.click(submit);
  expect(await screen.findByText('扫描 8')).toBeVisible();
  expect(textarea).toHaveValue('');
  expect(consent).not.toBeChecked();
  expect(writes).toEqual([[root+'coldstart/scan',{start:report.start,end:report.end,authorized:true,limit:36,mode:'discovery',min_frequency:1,records:[record]}]]);
  await user.click(await screen.findByRole('button',{name:/订单量口径/}));
  expect(await screen.findByText('log_22')).toBeVisible();
  expect(screen.getAllByText('脱敏历史 SQL')).toHaveLength(2);
  expect(screen.queryByText(record.sql)).toBeNull();
});

it('does not load SQL history for knowledge projects, even on direct entry',async()=>{
  const fetch=vi.fn(async()=>reply([]));
  vi.stubGlobal('fetch',fetch);
  render(<DistillationReviewPanel project={{...project,type:'knowledge_only'}} canRetryFeedback subView="coldstart"/>);
  expect(screen.queryByLabelText('上传 JSON 文件')).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it.each(['unauthorized','archived'])('allows viewing recent reports without scans for %s',async mode=>{
  const fetch=vi.fn(async(path:string)=>reply(path.endsWith('/scans')?[report,{...report,scan_id:'scan-0'}]:empty));
  vi.stubGlobal('fetch',fetch);
  const user=userEvent.setup();
  render(<DistillationReviewPanel project={mode==='archived'?{...project,status:'archived'}:project}
    canRetryFeedback={mode==='archived'} subView="conversation"/>);
  expect(await screen.findByText(/scan-1/)).toBeVisible();
  expect(screen.queryByRole('button',{name:'扫描对话'})).toBeNull();
  expect(screen.queryByRole('button',{name:'提取完整交互'})).toBeNull();
  expect(screen.queryByLabelText('对话扫描范围')).toBeNull();
  expect(screen.queryByRole('checkbox')).toBeNull();
  await user.click(screen.getByText(/更早的扫描/));
  const table=within(screen.getByRole('table',{name:'扫描历史'}));
  expect(table.getByRole('columnheader',{name:'登记'})).toBeVisible();
  expect(table.getByRole('columnheader',{name:'预算阻塞'})).toBeVisible();
  const row=within(table.getByRole('row',{name:/scan-0/}));
  expect(row.getAllByRole('cell').map(cell=>cell.textContent)).toEqual(['8','5','2','3','2','1','2','1']);
  expect(table.getByText(/额度或调查预算受限.*重试/)).toBeVisible();
});

it('requires new consent after edits and rejects mixed, oversized and invalid batches before sending',async()=>{
  const user=userEvent.setup();
  const writes:string[]=[];
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(init.method==='POST') writes.push(path);
    return wizardReply(path)??reply(path.endsWith('/scans')?[]:empty);
  }));
  render(<DistillationReviewPanel project={project} canRetryFeedback subView="coldstart"/>);
  openScan();
  const submit=screen.getByText('扫描历史 SQL');
  const consent=screen.getByLabelText(/我已获授权/);
  const textarea=screen.getByLabelText('脱敏 SQL 批次');
  const upload=screen.getByLabelText('上传 JSON 文件');
  await user.click(consent);
  fields();
  expect(consent).not.toBeChecked();
  fireEvent.change(screen.getByLabelText('开始时间（UTC）'),{target:{value:'2025-12-01T00:00'}});
  await user.click(consent);
  await user.click(submit);
  expect(await screen.findByRole('alert')).toHaveTextContent('90 天');
  fields();
  await user.click(consent);
  fireEvent.change(textarea,{target:{value:'not JSON'}});
  expect(consent).not.toBeChecked();
  await user.click(consent);
  await user.click(submit);
  expect(await screen.findByRole('alert')).toHaveTextContent('JSON');
  expect(textarea).toHaveValue('not JSON');
  const value=JSON.stringify([record]);
  fireEvent.change(textarea,{target:{value}});
  await user.click(consent);
  await user.upload(upload,new File([value],'both.json',{type:'application/json'}));
  expect(consent).not.toBeChecked();
  await user.click(consent);
  await user.click(submit);
  expect(await screen.findByRole('alert')).toHaveTextContent('只能选择一种');
  fireEvent.change(textarea,{target:{value:''}});
  await user.upload(upload,new File([' '.repeat(1048576)+value],'large.json',{type:'application/json'}));
  await user.click(consent);
  await user.click(submit);
  expect(await screen.findByRole('alert')).toHaveTextContent('1 MiB');
  expect(writes).toEqual([]);
});

it('keeps input after a failed scan, hides raw errors and clears both reports and candidates on revocation',async()=>{
  let submissions=0;
  const user=userEvent.setup();
  const candidate={item_id:'c1',question:'订单线索',channel:'coldstart',status:'open',trigger_count:1};
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(init.method==='POST') return reply(null,++submissions===1?503:403);
    return wizardReply(path)??reply(path.endsWith('/scans')?[{...report,channel:'coldstart',mode:'discovery'}]:{...empty,total:1,items:[candidate]});
  }));
  render(<DistillationReviewPanel project={project} canRetryFeedback subView="coldstart"/>);
  openScan();
  expect(await screen.findByText(/scan-1/)).toBeVisible();
  expect(await screen.findByText('订单线索')).toBeVisible();
  const input=screen.getByLabelText('脱敏 SQL 批次');
  const value=JSON.stringify([record]);
  fireEvent.change(input,{target:{value}});
  const authorize=screen.getByLabelText(/我已获授权/);
  const submit=screen.getByText('扫描历史 SQL');
  await user.click(authorize);
  await user.click(submit);
  expect(await screen.findByRole('alert')).toHaveTextContent('无法确认');
  expect(screen.queryByText(/原始报错/)).toBeNull();
  expect(input).toHaveValue(value);
  expect(screen.getByRole('alert')).toHaveTextContent(/code.*ERROR.*request_id.*scan/);
  expect(authorize).not.toBeChecked();
  await user.click(authorize);
  await user.click(submit);
  expect(await screen.findByRole('alert')).toHaveTextContent(/当前无权访问此来源.*code.*ERROR.*request_id.*scan/);
  expect(screen.queryByText(/scan-1/)).toBeNull();
  expect(screen.queryByText('订单线索')).toBeNull();
  expect(screen.queryByLabelText('脱敏 SQL 批次')).toBeNull();
});

it('does not restore the old scan receipt or its batch after switching projects',async()=>{
  const user=userEvent.setup();
  let finish!:(response:Response)=>void;
  const wait=new Promise<Response>(resolve=>{finish=resolve;});
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(init.method==='POST') return wait;
    return wizardReply(path)??reply(path.endsWith('/scans')?[]:empty);
  }));
  const view=render(<DistillationReviewPanel project={project} canRetryFeedback subView="coldstart"/>);
  openScan();
  fireEvent.change(screen.getByLabelText('脱敏 SQL 批次'),{target:{value:JSON.stringify([record])}});
  await user.click(screen.getByLabelText(/我已获授权/));
  await user.click(screen.getByText('扫描历史 SQL'));
  expect(await screen.findByText('扫描中…')).toBeVisible();
  view.rerender(<DistillationReviewPanel project={{...project,project_id:'other'}} canRetryFeedback subView="coldstart"/>);
  openScan();
  await act(async()=>finish(reply({...report,channel:'coldstart',mode:'discovery'})));
  expect(screen.queryByText(/scan-1/)).toBeNull();
  expect(screen.getByLabelText('脱敏 SQL 批次')).toHaveValue('');
  expect(screen.getByLabelText(/我已获授权/)).not.toBeChecked();
});

it('clears only batch content and consent, leaving the configured scan window intact',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>wizardReply(path)??reply(path.endsWith('/scans')?[]:empty)));
  render(<DistillationReviewPanel project={project} canRetryFeedback subView="coldstart"/>);
  openScan();
  fields();
  const file=screen.getByLabelText<HTMLInputElement>('上传 JSON 文件');
  const text=screen.getByLabelText('脱敏 SQL 批次');
  await user.upload(file,new File(['[]'],'wrong.json',{type:'application/json'}));
  fireEvent.change(text,{target:{value:JSON.stringify([record])}});
  await user.click(screen.getByLabelText(/我已获授权/));
  await user.click(screen.getByText('清空批次'));
  expect(text).toHaveValue('');
  expect(file.files).toHaveLength(0);
  expect(screen.getByLabelText(/我已获授权/)).not.toBeChecked();
  expect(screen.getByLabelText('扫描上限')).toHaveValue(36);
});

it('shows refreshed draft counts and does not resubmit a scan on refresh',async()=>{
  const user=userEvent.setup();
  const writes:string[]=[];
  let reads=0;
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(init.method==='POST') writes.push(path);
    return reply(path.endsWith('/scans')?[{...report,drafted:reads++}]:empty);
  }));
  render(<DistillationReviewPanel project={project} subView="conversation"/>);
  expect(await screen.findByText('成稿 0')).toBeVisible();
  await user.click(screen.getByText('刷新记录'));
  expect(await screen.findByText('成稿 1')).toBeVisible();
  expect(writes).toEqual([]);
});

it('does not reuse consent when scan permissions are restored in place',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',vi.fn(async(path:string)=>wizardReply(path)??reply(path.endsWith('/scans')?[]:empty)));
  const editable=<DistillationReviewPanel project={project} canRetryFeedback subView="coldstart"/>;
  const view=render(editable);
  openScan();
  await user.click(screen.getByLabelText(/我已获授权/));
  view.rerender(<DistillationReviewPanel project={project} subView="coldstart"/>);
  expect(screen.queryByRole('checkbox')).toBeNull();
  view.rerender(editable);
  openScan();
  expect(await screen.findByText('暂无扫描记录。')).toBeVisible();
  expect(await screen.findByText('没有符合条件的问题。')).toBeVisible();
  expect(screen.getByLabelText(/我已获授权/)).not.toBeChecked();
});

it('keeps expert edits and the original candidate visible when new conversation clues arrive',async()=>{
  const user=userEvent.setup();
  const candidate={item_id:'c1',question:'订单线索',channel:'conversation',source_kind:'ticket',
    source_refs:['T-1'],status:'BUDGET_EXHAUSTED',expert_hint:'',trigger_count:1};
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>{
    if(init.method==='POST') return reply(report);
    if(path.endsWith('/items/c1')) return reply(candidate);
    return reply(path.endsWith('/scans')?[]:{...empty,total:1,items:[candidate]});
  }));
  render(<DistillationReviewPanel project={project} canRetryFeedback subView="conversation"/>);
  await user.click(await screen.findByText('订单线索'));
  expect(screen.getAllByText('审定工单')).toHaveLength(2);
  await user.type(screen.getByLabelText('专家提示'),'核对日期');
  await user.selectOptions(screen.getByLabelText('对话扫描范围'),'summary');
  await user.click(screen.getByLabelText(/我已获授权/));
  await user.click(screen.getByText('扫描对话'));
  expect(await screen.findByText('扫描 8')).toBeVisible();
  expect(screen.getByLabelText('专家提示')).toHaveValue('核对日期');
});
