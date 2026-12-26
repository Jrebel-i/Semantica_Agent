import {act,cleanup,fireEvent,render,screen,within} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach,expect,it,vi} from 'vitest';
import type {components} from '../api/schema.generated';
import {CasePanel} from './CasePanel';

const root='/api/v1/eval/proj_kb/cases';
const project={project_id:'proj_kb',type:'knowledge_only',name:'订单中心',status:'active'} as components['schemas']['ProjectItem'];
const gold={question:'有效订单如何定义',expected_answer:'已支付',references:['concept:orders'],clarifications:['订单口径'],
  dialect:null,gold_sql:null,comparison:null};
const item={case_id:'C1',project_id:'proj_kb',ticket_id:'T-44',revision:1,status:'pending_review',
  created_at:'2026-12-01T04:30:00Z',updated_at:'2026-12-01T04:30:00Z',reviewer_id:null,reviewed_at:null,gold};
const page={items:[item],page:1,page_size:20,total:1,total_pages:1};
const empty={...page,items:[],total:0,total_pages:0};
function reply(data:unknown,status=200){
  return new Response(JSON.stringify({data,code:status===200?'OK':'ERROR',message:'不应回显',request_id:'case'}),{status});
}
function setup(handler:(path:string,method:string,body:unknown)=>Response|Promise<Response>,context=project){
  vi.stubGlobal('fetch',vi.fn(async(path:string,init:RequestInit)=>handler(path,init.method??'GET',init.body?JSON.parse(String(init.body)):null)));
  const view=render(<CasePanel project={context}/>);
  return Object.assign(userEvent.setup(),{view});
}
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it('reviews a pending ticket without claiming a run and toggles availability using server revisions',async()=>{
  const writes:unknown[]=[];
  const user=setup((path,method,body)=>{
    if(method==='GET') return reply(page);
    writes.push([path,method,body]);
    return reply({...item,revision:writes.length+1,status:writes.length===2?'disabled':'approved',
      reviewer_id:'审核员甲',reviewed_at:'2026-12-04T06:00:00Z'});
  });
  await user.click(await screen.findByRole('button',{name:/有效订单如何定义/}));
  const dialog=within(screen.getByRole('dialog'));
  expect(dialog.getByText(/T-44/)).toBeVisible();
  expect(dialog.getByText('已支付')).toBeVisible();
  expect(dialog.getByText('concept:orders')).toBeVisible();
  expect(dialog.getByText('订单口径')).toBeVisible();
  expect(dialog.getByText(/待审未启用/)).toBeVisible();
  expect(dialog.queryByText(/评测通过|金标 SQL/)).toBeNull();
  await user.click(dialog.getByText('审定并启用'));
  expect(await dialog.findByText(/审核员甲/)).toBeVisible();
  await user.click(dialog.getByText('停用'));
  expect(await dialog.findByText(/已停用/)).toBeVisible();
  await user.click(dialog.getByText('重新启用'));
  expect(await dialog.findByText(/已启用/)).toBeVisible();
  expect(writes).toEqual(['approve','disable','enable'].map((action,index)=>[root+'/C1','PUT',{expected_revision:index+1,action}]));
  await user.keyboard('{Escape}');
  expect(screen.getByRole('button',{name:/有效订单如何定义/})).toHaveFocus();
});

const warehouse={...project,type:'warehouse'} as const;
it('revises warehouse gold SQL and comparison rules and returns to pending review',async()=>{
  const user=setup((path,method,body)=>{
    if(method==='GET') return reply({...page,items:[{...item,status:'approved'}]});
    writes.push([path,method,body]);
    return reply({...item,revision:2,gold:updated});
  },warehouse);
  const writes:unknown[]=[];
  const updated={...gold,expected_answer:'已收款',dialect:'Presto',gold_sql:'SELECT amount FROM orders',
    comparison:{ordered:true,columns:['amount'],tolerance:0.01}};
  await user.click(await screen.findByRole('button',{name:/有效订单如何定义/}));
  await user.click(screen.getByText('编辑金标'));
  expect(screen.getByText(/重新审定/)).toBeVisible();
  fireEvent.change(screen.getByLabelText('期望回答'),{target:{value:'已收款'}});
  await user.selectOptions(screen.getByLabelText('SQL 方言'),'Presto');
  await user.type(screen.getByLabelText('金标 SQL'),updated.gold_sql);
  await user.type(screen.getByLabelText('比较列'), 'amount');
  fireEvent.change(screen.getByLabelText('数值容差'),{target:{value:'0.01'}});
  await user.click(screen.getByLabelText('按顺序比较'));
  await user.click(screen.getByText('保存新修订'));
  const dialog=within(screen.getByRole('dialog'));
  expect(await dialog.findByText(/修订 2 · 待审未启用/)).toBeVisible();
  expect(dialog.getByText(updated.gold_sql)).toBeVisible();
  expect(dialog.getByText(/amount · 按顺序 · 容差 0.01/)).toBeVisible();
  expect(writes).toEqual([[root+'/C1','PUT',{expected_revision:1,action:'edit',gold:updated}]]);
});

it('keeps knowledge edits on revision conflict, blocks stale saves and reloads on close',async()=>{
  let writes=0;
  const user=setup((_,method)=>{
    if(method==='GET') return reply(writes?{...page,items:[{...item,revision:2}]}:page);
    writes++;
    return reply(null,409);
  });
  await user.click(await screen.findByRole('button',{name:/有效订单如何定义/}));
  await user.click(screen.getByText('编辑金标'));
  expect(screen.queryByLabelText('金标 SQL')).toBeNull();
  await user.type(screen.getByLabelText('期望回答'),'且未退款');
  await user.click(screen.getByText('保存新修订'));
  expect(await screen.findByRole('alert')).toHaveTextContent('版本已变化');
  expect(screen.getByRole('alert')).toHaveTextContent('request_id: case');
  expect(screen.getByLabelText('期望回答')).toHaveValue('已支付且未退款');
  expect(screen.getByText('保存新修订')).toBeDisabled();
  await user.keyboard('{Escape}');
  expect(await screen.findByRole('dialog',{name:/放弃未保存/})).toBeVisible();
  await user.click(screen.getByText('放弃更改'));
  expect(await screen.findByText(/修订 2/)).toBeVisible();
  expect(writes).toBe(1);
});

it('adds a single pending knowledge question without warehouse fields or a run',async()=>{
  const writes:unknown[]=[];
  const user=setup((path,method,body)=>{
    if(method==='GET') return reply(writes.length?page:empty);
    writes.push([path,method,body]);
    return reply({items:[item],errors:[],valid_count:1});
  });
  await user.click(await screen.findByText('新增题目'));
  await user.type(screen.getByLabelText('问题'),gold.question);
  await user.type(screen.getByLabelText('期望回答'),gold.expected_answer);
  await user.type(screen.getByLabelText('期望引用'),gold.references[0]);
  await user.type(screen.getByLabelText('可接受澄清'),gold.clarifications[0]);
  expect(screen.queryByLabelText('SQL 方言')).toBeNull();
  await user.click(screen.getByText('保存为待审题'));
  expect(await screen.findByText('已新增 1 题，待审未启用。')).toBeVisible();
  expect(writes).toEqual([[root,'POST',{preview:false,items:[gold]}]]);
});

it.each(['order', 'question', 'answer'])('requires a fresh server preview after changing batch %s',async mode=>{
  const writes:unknown[]=[];
  const second={...gold,question:'退款订单如何界定'};
  const changed = mode === 'order' ? [second, gold] : [gold, {
    ...second, [mode === 'answer' ? 'expected_answer' : 'question']: '修订后的退款口径',
  }];
  const user=setup((path,method,body)=>{
    if(method==='GET') return reply(empty);
    writes.push([path,body]);
    if(writes.length===1) return reply({items:[],errors:[{row:2,message:'引用不适用于当前项目'}],valid_count:1});
    return reply({items:writes.length===4?[item,{...item,case_id:'C2',gold:second}]:[],errors:[],valid_count:2});
  });
  await user.click(await screen.findByText('批量导入'));
  const input=screen.getByLabelText('题目 JSON 数组');
  const preview=screen.getByText('预览导入');
  const confirm=screen.getByText('确认导入');
  const change=(items:unknown[])=>fireEvent.change(input,{target:{value:JSON.stringify(items)}});
  change([gold,{...second,references:['foreign']}]);
  await user.click(preview);
  expect(await screen.findByText(/第 2 行.*引用不适用/)).toBeVisible();
  expect(confirm).toBeDisabled();
  change([gold,second]);
  await user.click(preview);
  expect(await screen.findByText(/可导入 2 题/)).toBeVisible();
  expect(confirm).toBeEnabled();
  change(changed);
  expect(confirm).toBeDisabled();
  await user.click(preview);
  expect(await screen.findByText(/可导入 2 题/)).toBeVisible();
  await user.dblClick(confirm);
  expect(await screen.findByText('已新增 2 题，待审未启用。')).toBeVisible();
  expect(writes.slice(-2)).toEqual([true,false].map(preview=>[root,{preview,items:changed}]));
  expect(writes).toHaveLength(4);
});

it('checks local batch rows before preview and rejects SQL on knowledge projects',async()=>{
  const writes:unknown[]=[];
  const user=setup((_,method,body)=>{
    if(method!=='GET') writes.push(body);
    return reply(empty);
  });
  await user.click(await screen.findByText('批量导入'));
  const file=new File([JSON.stringify([gold,{...gold,dialect:'Doris'}])],'qa.json',{type:'application/json'});
  await user.upload(screen.getByLabelText('上传题目文件'),file);
  await user.click(screen.getByText('预览导入'));
  expect(await screen.findByText(/第 2 行.*纯知识题/)).toBeVisible();
  expect(screen.getByText('确认导入')).toBeDisabled();
  expect(writes).toEqual([]);
});

it('requires a reference or expected answer before approval',async()=>{
  const user=setup(()=>reply({...page,items:[{...item,gold:{...gold,expected_answer:'',references:[]}}]}));
  await user.click(await screen.findByRole('button',{name:/有效订单如何定义/}));
  expect(screen.getByText('审定并启用')).toBeDisabled();
  expect(screen.getByText(/请先补充期望回答或引用/)).toBeVisible();
});

it('preserves the status filter and focus after the only matching item changes status',async()=>{
  const reads:string[]=[];
  let approved=false;
  const user=setup((path,method)=>{
    if(method==='PUT'){
      approved=true;
      return reply({...item,status:'approved',revision:2});
    }
    reads.push(path);
    return reply(approved?empty:page);
  });
  const status=screen.getByLabelText('题目状态');
  await user.selectOptions(status,'pending_review');
  await user.click(await screen.findByRole('button',{name:/有效订单如何定义/}));
  await user.click(screen.getByText('审定并启用'));
  expect(await screen.findByText('没有符合条件的题目。')).toBeVisible();
  expect(status).toHaveValue('pending_review');
  expect(status).toHaveFocus();
  expect(reads.at(-1)).toBe(root+'?page=1&page_size=20&keyword=&status=pending_review');
});

it('drops a late preview and clears the batch on project switching',async()=>{
  let finish!:(response:Response)=>void;
  const wait=new Promise<Response>(resolve=>{finish=resolve;});
  const user=setup((_,method)=>method==='POST'?wait:reply(empty));
  await user.click(await screen.findByText('批量导入'));
  fireEvent.change(screen.getByLabelText('题目 JSON 数组'),{target:{value:JSON.stringify([gold])}});
  await user.click(screen.getByText('预览导入'));
  user.view.rerender(<CasePanel project={{...project,project_id:'other'}}/>);
  await act(async()=>finish(reply({items:[],errors:[],valid_count:1})));
  expect(screen.queryByRole('dialog')).toBeNull();
  await user.click(await screen.findByText('批量导入'));
  expect(screen.getByLabelText('题目 JSON 数组')).toHaveValue('');
  expect(screen.getByText('确认导入')).toBeDisabled();
});

it('hides cross-project responses and disallows archived edits',async()=>{
  const user=setup(()=>reply(page),{...project,status:'archived'});
  await user.click(await screen.findByRole('button',{name:/有效订单如何定义/}));
  expect(screen.queryByText('编辑金标')).toBeNull();
  expect(screen.queryByText('批量导入')).toBeNull();
  expect(screen.queryByText('审定并启用')).toBeNull();
  user.view.rerender(<CasePanel project={{...project,project_id:'other'}}/>);
  expect(await screen.findByRole('alert')).toHaveTextContent('题库加载失败');
  expect(screen.getByRole('alert')).toHaveTextContent('request_id: case');
  expect(screen.queryByText(gold.question)).toBeNull();
  expect(screen.queryByText('新增题目')).toBeNull();
});

it('clears inaccessible details after permission loss during an edit',async()=>{
  const user=setup((_,method)=>method==='GET'?reply(page):reply(null,403));
  await user.click(await screen.findByRole('button',{name:/有效订单如何定义/}));
  await user.click(screen.getByText('编辑金标'));
  await user.click(screen.getByText('保存新修订'));
  expect(await screen.findByRole('alert')).toHaveTextContent('无权操作');
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.queryByText(gold.question)).toBeNull();
  expect(screen.queryByText('新增题目')).toBeNull();
});

it('rejects oversized files, accepts a corrected file and blocks import if final row validation fails',async()=>{
  const writes:unknown[]=[];
  const user=setup((_,method,body)=>{
    if(method==='GET') return reply(empty);
    writes.push(body);
    return reply(writes.length===1?{items:[],errors:[],valid_count:1}:
      {items:[],errors:[{row:1,message:'来源过期'}],valid_count:0});
  });
  await user.click(await screen.findByText('批量导入'));
  const upload=screen.getByLabelText('上传题目文件');
  await user.upload(upload,new File([' '.repeat(1048577)],'large.json',{type:'application/json'}));
  expect(await screen.findByRole('alert')).toHaveTextContent('1 MiB');
  expect(writes).toEqual([]);
  await user.upload(upload,new File([JSON.stringify([gold])],'qa.json',{type:'application/json'}));
  expect(await screen.findByDisplayValue(JSON.stringify([gold]))).toBeVisible();
  await user.click(screen.getByText('预览导入'));
  await user.click(screen.getByText('确认导入'));
  expect(await screen.findByText(/第 1 行.*来源过期/)).toBeVisible();
  expect(screen.getByText('确认导入')).toBeDisabled();
  expect(screen.queryByText(/已新增/)).toBeNull();
  expect(writes).toHaveLength(2);
});

it('loads the requested page and resets it on keyword search',async()=>{
  const paths:string[]=[];
  const user=setup(path=>{
    paths.push(path);
    return reply(path.includes('page=2')?{...page,page:2,total_pages:2,total:21}:{...page,total_pages:2,total:21});
  });
  await user.click(await screen.findByText('下一页'));
  expect(await screen.findByText(/第 2 \/ 2 页/)).toBeVisible();
  await user.type(screen.getByLabelText('搜索题库'),' C1 {Enter}');
  expect(await screen.findByText(/第 1 \/ 2 页/)).toBeVisible();
  expect(paths.slice(-2)).toEqual([root+'?page=2&page_size=20&keyword=',root+'?page=1&page_size=20&keyword=C1']);
});

it('refetches an edited question when it may no longer match the keyword',async()=>{
  const paths:string[]=[];
  let edited=false;
  const user=setup((path,method)=>{
    if(method==='PUT'){
      edited=true;
      return reply({...item,revision:2,gold:{...gold,question:'退款定义'}});
    }
    paths.push(path);
    return reply(edited?empty:page);
  });
  await user.type(screen.getByLabelText('搜索题库'),'订单{Enter}');
  await user.click(await screen.findByRole('button',{name:/有效订单如何定义/}));
  await user.click(screen.getByText('编辑金标'));
  fireEvent.change(screen.getByLabelText('问题'),{target:{value:'退款定义'}});
  await user.click(screen.getByText('保存新修订'));
  expect(await screen.findByText('没有符合条件的题目。')).toBeVisible();
  expect(screen.queryByText('退款定义')).toBeNull();
  expect(paths.slice(-2)).toEqual([1,2].map(()=>root+'?page=1&page_size=20&keyword='+encodeURIComponent('订单')));
});

it('reloads the same page after review reorders the queue',async()=>{
  let approved=false;
  const user=setup((path,method)=>{
    if(method==='PUT'){
      approved=true;
      return reply({...item,status:'approved',revision:2});
    }
    const second=path.includes('page=2');
    return reply({...page,total_pages:2,total:21,page:second?2:1,items:second && approved?
      [{...item,case_id:'C20',gold:{...gold,question:'重新排序后的题目'}}]:[item]});
  });
  await user.click(await screen.findByText('下一页'));
  expect(await screen.findByText(/第 2 \/ 2 页/)).toBeVisible();
  await user.click(screen.getByRole('button',{name:/有效订单如何定义/}));
  await user.click(screen.getByText('审定并启用'));
  expect(await screen.findByText('重新排序后的题目')).toBeVisible();
  expect(screen.getByText(/第 2 \/ 2 页/)).toBeVisible();
});

it.each(['large','invalid'])('retains the previous batch on %s replacement file errors and requires a fresh preview',async kind=>{
  const user=setup((_,method)=>reply(method==='GET'?empty:{items:[],valid_count:1,errors:[]}));
  await user.click(await screen.findByText('批量导入'));
  const input=screen.getByLabelText('题目 JSON 数组');
  const value=JSON.stringify([gold]);
  fireEvent.change(input,{target:{value}});
  await user.click(screen.getByText('预览导入'));
  expect(await screen.findByText(/可导入 1 题/)).toBeVisible();
  const data=kind==='large'?' '.repeat(1048577):new Uint8Array([255,255]);
  await user.upload(screen.getByLabelText('上传题目文件'),new File([data],'bad.json',{type:'application/json'}));
  expect(await screen.findByRole('alert')).toHaveTextContent(kind==='large'?'1 MiB':'UTF-8');
  expect(input).toHaveValue(value);
  expect(screen.getByText('确认导入')).toBeDisabled();
});
