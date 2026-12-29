import {render, screen, waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach, expect, it, vi} from 'vitest';
import {MigrationRun} from './MigrationRun';
import {MigrationTasks} from './MigrationTasks';

const access={projectId:'kb',onDenied:vi.fn()};
const page={items:[],page:1,page_size:10,total_pages:0,total:0,version:3};
const run={
  project_id:'kb',task_id:'task1',synthesis_run_id:'run1',version:3,target:'GMV',phase:'blocked',
  release_id:'release-1',available_actions:['resume','reanalyze'],coverage:{denominator:1,verified:0,merged:0,
    by_status:{CONFLICTED:1},blocked:true},usage:{input_tokens:20,output_tokens:10,batches:2},
  unconfirmed_request_ids:[],review_kind:'conflict',blocker:'业务分歧 · 退款归属日尚未确认',
};

function reply(data:unknown,status=200){
  return new Response(JSON.stringify({code:status===200?'OK':'STALE',message:'范围已变化',request_id:'test',data}),{status});
}

afterEach(()=>{vi.unstubAllGlobals();});

it('从迁移历史用原执行编号定位无文件待办',async()=>{
  vi.stubGlobal('fetch', async()=>reply({...page,items:[run],total:1}));
  render(<MigrationTasks access={access} initial="task1" back={vi.fn()}/>);
  expect(await screen.findByRole('link',{name:'在演进工作台查看GMV · 待裁决'}))
    .toHaveAttribute('href','/p/kb/distillation/all?migration=run1');
});

it('版本冲突保留补证，再核对后提交原执行并刷新待办',async()=>{
  const user=userEvent.setup();
  const onResolved=vi.fn();
  const writes:unknown[]=[];
  let version=3;
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('/evidence?')) return reply({...page,version});
    if(url.endsWith('/review')){
      writes.push(JSON.parse(String(init.body)));
      version++;
      return version===4?reply(null,409):reply({synthesis_run_id:'run1',version,phase:'queued'});
    }
    return reply(version===5?{...run,version,phase:'queued',review_kind:null,blocker:null}:{...run,version});
  });
  render(<MigrationRun id="run1" workbench access={access} onChange={vi.fn()} onResolved={onResolved}/>);
  const input=await screen.findByLabelText('补充依据');
  const send=screen.getByRole('button',{name:'提交补证并重新分析'});
  expect(send).toBeDisabled();
  await user.type(input,'按退款完成日归属');
  await user.click(send);
  expect(await screen.findByText(/版本或范围已变化/)).toBeVisible();
  expect(input).toHaveValue('按退款完成日归属');
  expect(onResolved).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button',{name:'刷新执行'}));
  await waitFor(()=>expect(send).toBeEnabled());
  await user.click(send);
  await waitFor(()=>expect(onResolved).toHaveBeenCalledTimes(1));
  expect(writes).toEqual([3,4].map(expected_version=>({
    expected_version,decision:'supplement',reason:'按退款完成日归属',idempotency_key:expect.any(String),
  })));
});

it('沿用现状要求理由并展示回执',async()=>{
  const user=userEvent.setup();
  let kept=false;
  const reason='退款时间未确认，沿用原支付日';
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    if(url.includes('/evidence?')) return reply({...page,version:kept?4:3});
    if(url.endsWith('/review')){
      expect(JSON.parse(String(init.body))).toMatchObject({decision:'keep',reason,expected_version:3});
      kept=true;
      return reply({synthesis_run_id:'run1',version:4,phase:'kept'});
    }
    return reply(kept?{...run,version:4,phase:'kept',review_kind:null,blocker:null,
      review_history:[{decision:'keep',reason,user_id:'reviewer',created_at:'2026-01-01',version:4}]}:run);
  });
  render(<MigrationRun id="run1" workbench access={access} onChange={vi.fn()}/>);
  await user.click(await screen.findByLabelText('沿用现状'));
  const send=screen.getByRole('button',{name:'确认沿用现状'});
  expect(send).toBeDisabled();
  await user.type(screen.getByLabelText('沿用现状的理由'),reason);
  await user.click(send);
  expect(await screen.findByText(reason)).toBeVisible();
  expect(screen.queryByRole('button',{name:'确认沿用现状'})).toBeNull();
});
