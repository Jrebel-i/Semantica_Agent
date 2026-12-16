import {render,screen} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach,expect,it,vi} from 'vitest';
import type {ProjectItem} from '../lib/projectsApi';
import {ZoneADocumentsPanel} from './ZoneADocumentsPanel';

afterEach(()=>vi.unstubAllGlobals());
const project={project_id:'kb',name:'规则库',type:'knowledge_only',status:'active'} as ProjectItem;
const page={items:[],page:1,page_size:10,total_pages:0,total:0};
const preview={target_documents:1,evidence_documents:4,target_count:1,targets:['合规订单'],
  input_limit:5000,output_limit:500,batch_limit:6,release_id:'release-1',preview_digest:'a'.repeat(64)};
function reply(data:unknown,status=200){
  return new Response(JSON.stringify({code:status===200?'OK':'STALE',message:'范围已变化',request_id:'test',data}),{status});
}
const button=(name:string)=>screen.getByRole('button',{name});

it('从业务文档预览目标与取证范围，改变概念后不能提交旧预览，Esc 恢复焦点',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',async(url:string)=>reply(url.endsWith('/preview')?preview:page));
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  const trigger=button('知识迁移');
  await user.click(trigger);
  await user.selectOptions(screen.getByLabelText('迁移范围'),'concept');
  await user.type(screen.getByLabelText('指定概念'),'合规订单');
  await user.click(button('预览范围'));
  expect(await screen.findByText(/目标文档 1 篇.*授权取证 4 篇/)).toBeVisible();
  expect(button('开始迁移')).toBeEnabled();
  await user.type(screen.getByLabelText('指定概念'),'数');
  expect(screen.queryByRole('button',{name:'开始迁移'})).toBeNull();
  await user.keyboard('{Escape}');
  expect(trigger).toHaveFocus();
});

const run={project_id:'kb',task_id:'task1',synthesis_run_id:'run1',version:3,target:'合规订单',phase:'blocked',
  release_id:'release-1',available_actions:['resume','reanalyze'],coverage:{denominator:4,verified:3,merged:1,
  by_status:{PENDING:1,CONFLICTED:1},blocked:true},usage:{input_tokens:20,output_tokens:10,batches:2},unconfirmed_request_ids:[]};

it('从全量预览进入无提案的概念，续扫提交当前版本，并发变动后要求刷新',async()=>{
  const user=userEvent.setup();
  const writes:Record<string,unknown>[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/preview')) return reply(preview);
    if(init.body){
      writes.push(JSON.parse(String(init.body)));
      return url.endsWith('/resume')?reply(null,409):reply({task_id:'task1'});
    }
    if(url.endsWith('/runs/run1') || url.endsWith('synthesis-runs/run1')) return reply(run);
    if(url.includes('tasks/task1?')) return reply({...page,items:[run],total:1});
    return reply({...page,version:3});
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(button('知识迁移'));
  await user.click(button('预览范围'));
  await user.click(button('开始迁移'));
  await user.click(await screen.findByRole('button',{name:/合规订单/}));
  expect(await screen.findByText(/核实 3.*归并 1.*未读 1.*冲突 1/)).toBeVisible();
  await user.click(button('继续原任务'));
  expect(await screen.findByRole('alert')).toHaveTextContent('刷新');
  expect(writes).toEqual([
    expect.objectContaining({mode:'full',preview_digest:preview.preview_digest,idempotency_key:expect.any(String)}),
    expect.objectContaining({expected_version:3,idempotency_key:expect.any(String)}),
  ]);
});

it('逐条核实原文版本与行号才能排除，逐级返回后恢复焦点',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  const anchor={doc_id:'doc1',version_id:'v5',parser_version:'parser1',section_id:'intro',start_line:4,end_line:4};
  const evidence={anchor,required:true,status:'PENDING',fingerprint:'fp',rules:[],reason:'需核实'};
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('tasks?')) return reply({...page,items:[{mode:'full',task_id:'task1',total:1,merged:0,blocked:1}]});
    if(url.includes('tasks/task1?')) return reply({...page,items:[run],total:1});
    if(url.endsWith('synthesis-runs/run1')) return reply(run);
    if(url.endsWith('/evidence/fp/exclude')){
      writes.push(JSON.parse(String(init.body)));
      return reply({synthesis_run_id:'run1',version:4});
    }
    if(url.includes('evidence?') && url.includes('expected_version=3')) return reply({...page,items:[evidence],version:3});
    if(url.endsWith('documents/doc1?version_id=v5&section_id=intro&start_line=4&end_line=4'))
      return reply({project_id:'kb',doc_id:'doc1',active_version:anchor,lines:[{line_no:4,section_id:'intro',text:'本段仅作示例'}]});
    return reply(page);
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(button('知识迁移'));
  await user.click(button('迁移任务'));
  await user.click(await screen.findByRole('button',{name:/全量.*task1/}));
  await user.click(await screen.findByRole('button',{name:/合规订单/}));
  expect(screen.queryByLabelText('排除理由')).toBeNull();
  await user.click(await screen.findByRole('button',{name:'核对原文'}));
  expect(await screen.findByText(/本段仅作示例/)).toBeVisible();
  expect(button('排除此条并记录')).toBeDisabled();
  await user.type(screen.getByLabelText('排除理由'),'仅作演示');
  await user.click(button('排除此条并记录'));
  expect(writes).toEqual([{reason:'仅作演示',expected_version:3,idempotency_key:expect.any(String)}]);
  await user.click(button('返回概念列表'));
  expect(await screen.findByRole('button',{name:/合规订单/})).toHaveFocus();
  await user.click(button('返回迁移任务'));
  expect(await screen.findByRole('button',{name:/全量.*task1/})).toHaveFocus();
  await user.click(button('返回范围选择'));
  expect(button('迁移任务')).toHaveFocus();
});

it('过期任务只提供执行编号，明确确认后按最新发布版重分析',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('tasks?')) return reply({...page,items:[{mode:'full',task_id:'task1',total:1,merged:0,blocked:1}]});
    if(url.includes('tasks/task1?')) return reply(null,409);
    if(url.endsWith('tasks/task1/references')) return reply({items:[{synthesis_run_id:'old',version:7}]});
    if(url.endsWith('runs/old/reanalyze')){
      writes.push(JSON.parse(String(init.body)));
      return reply({synthesis_run_id:'run1',previous_id:'old'});
    }
    if(url.endsWith('runs/run1')) return reply(run);
    return reply({...page,version:3});
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(button('知识迁移'));
  await user.click(button('迁移任务'));
  await user.click(await screen.findByRole('button',{name:/全量.*task1/}));
  await user.click(await screen.findByRole('button',{name:'用最新版重新分析'}));
  expect(writes).toEqual([]);
  await user.click(button('确认用最新版重新分析'));
  expect(await screen.findByText(/合规订单 · 待核对/)).toBeVisible();
  expect(writes).toEqual([expect.objectContaining({expected_version:7})]);
});

it('归档或无权时隐藏入口，撤权后不再展示已选范围',async()=>{
  const user=userEvent.setup();
  vi.stubGlobal('fetch',async(url:string)=>url.endsWith('/preview')?reply(null,403):reply(page));
  const app=render(<ZoneADocumentsPanel project={project}/>);
  expect(screen.queryByText('知识迁移')).toBeNull();
  app.rerender(<ZoneADocumentsPanel project={{...project,status:'archived'}} canMigrate/>);
  expect(screen.queryByText('知识迁移')).toBeNull();
  app.rerender(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(button('知识迁移'));
  await user.click(button('预览范围'));
  expect(await screen.findByText(/没有知识迁移权限/)).toBeVisible();
  expect(screen.queryByLabelText('迁移范围')).toBeNull();
});

it('切项目丢弃旧项目迟到的预览',async()=>{
  const user=userEvent.setup();
  let finish!:(response:Response)=>void;
  let signal:AbortSignal|undefined;
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/preview')){
      signal=init.signal ?? undefined;
      return new Promise<Response>(resolve=>{finish=resolve;});
    }
    return reply(page);
  });
  const app=render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(button('知识迁移'));
  await user.click(button('预览范围'));
  app.rerender(<ZoneADocumentsPanel project={{...project,project_id:'new'}} canMigrate/>);
  expect(signal?.aborted).toBe(true);
  finish(reply(preview));
  await user.click(button('知识迁移'));
  expect(screen.queryByText(/release-1/)).toBeNull();
});

it('增量以已完成任务为基准，无变更不创建任务',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('tasks?')) return reply({...page,items:[{mode:'full',task_id:'baseline',total:1,merged:1,blocked:0}]});
    if(init.body){
      writes.push(JSON.parse(String(init.body)));
      return reply({...preview,target_count:0,targets:[]});
    }
    return reply(page);
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(button('知识迁移'));
  await user.selectOptions(screen.getByLabelText('迁移范围'),'incremental');
  expect(button('预览范围')).toBeDisabled();
  await user.click(button('选择基准'));
  await user.click(await screen.findByRole('button',{name:'用作增量基准'}));
  await user.click(button('预览范围'));
  expect(await screen.findByText('没有需要迁移的变更')).toBeVisible();
  expect(screen.queryByText('开始迁移')).toBeNull();
  expect(writes).toEqual([{mode:'incremental',baseline_task_id:'baseline'}]);
});

it('按勾选文档或完整目录限定目标，切换范围不混用选择',async()=>{
  const user=userEvent.setup();
  const writes:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.endsWith('/preview')){
      writes.push(JSON.parse(String(init.body)));
      return reply(preview);
    }
    return reply({...page,project_id:'kb',status_counts:{all:1},total:1,total_pages:1,
      folders:[{name:'规则',path:'业务/规则',children:[],doc_count:1,matching_count:1}],
      items:[{doc_id:'doc1',filename:'订单.md',folder_path:'业务/规则',migration_status:'synced',latest_version_number:2}]});
  });
  render(<ZoneADocumentsPanel project={project} canMigrate/>);
  await user.click(await screen.findByTestId('select-folder-业务/规则'));
  await user.click(await screen.findByTestId('checkbox-doc-doc1'));
  await user.click(button('知识迁移'));
  for(const mode of ['documents','folder']){
    await user.selectOptions(screen.getByLabelText('迁移范围'),mode);
    await user.click(button('预览范围'));
  }
  expect(writes).toEqual([{mode:'selected',doc_ids:['doc1']},{mode:'selected',folder_path:'业务/规则'}]);
});
