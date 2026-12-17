import {render,screen} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach,expect,it,vi} from 'vitest';
import {MigrationReview,StatementRoutes} from './MigrationReview';
import type {Schema} from './useMigration';

afterEach(()=>vi.unstubAllGlobals());
function evidence(destination:string,doc='指标字典'):Schema['SynthesisEvidenceItem']{
  return {fingerprint:doc,anchor:{doc_id:doc,version_id:'v1',section_id:'正文',start_line:2,end_line:3,
    parser_version:'v2',start_offset:null,end_offset:null},status:'MERGED',required:true,mention_count:1,
    reason:'已核实',rules:[{fingerprint:doc,status:'MERGED',destination,reason:'逐项核实',alternatives:[]}]};
}
it.each([['topic','专题段落'],['rule','业务规则'],['metric','正式指标候选'],['scenario','业务场景'],
  ['pending_metrics','待绑定，不能取数'],['unassigned','待归属本体'],['reference','仅引用'],
  ['skip','确认跳过 · 无需生成资产'],['reuse','复用既有定义']])('展示 %s 的去向和理由',(key,label)=>{
  render(<StatementRoutes item={evidence(key)} projectId="dw"/>);
  expect(screen.getByText(label)).toBeVisible();
  expect(screen.getByText('逐项核实')).toBeVisible();
});

it.each([
  ['ontology/air.ontology.yaml 与人工稿存在差异，请核对文件后重新分析','先核对人工稿与候选文件的差异'],
  ['业务分歧 · 双方口径不一致','先核对双方出处和适用范围'],
  ['已达到本次六批额度，仍有证据待续扫','核对剩余出处和可用额度后继续原任务'],
])('按阻断原因给出操作并直接进入该执行 %s',async(blocker,hint)=>{
  const user=userEvent.setup();
  const run={project_id:'dw',proposal_id:'p',revision:3,target:'订单',phase:'blocked',blocker,
    synthesis_run_id:'run-42',version:5,available_actions:['resume','reanalyze'],usage:{},
    coverage:{denominator:2,by_status:{PENDING:1}}};
  const fetch=vi.fn(async(path:string)=>new Response(JSON.stringify({code:'OK',request_id:'test',message:'',
    data:path.endsWith('runs/run-42')?run:{items:[],page:1,total:0,total_pages:0,version:3,runs:[run]}})));
  vi.stubGlobal('fetch',fetch);
  render(<MigrationReview access={{projectId:'dw',onDenied:vi.fn()}} proposal="p" revision={3}/>);
  await user.click(screen.getByRole('button',{name:'核对迁移去向与出处'}));
  expect(await screen.findByText(new RegExp(hint))).toBeVisible();
  if(!blocker.includes('续扫')) expect(screen.queryByText(/核对剩余出处和可用额度/)).toBeNull();
  await user.click(screen.getByRole('button',{name:'查看订单的执行详情'}));
  expect(await screen.findByRole('button',{name:'刷新执行'})).toBeVisible();
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/dw/synthesis-runs/run-42'),expect.anything());
});

it('按修订读取两处原文与已发布口径，切换后清除上一修订',async()=>{
  const user=userEvent.setup();
  const items=['指标字典','结算政策'].map((doc,i)=>{
    const row=evidence('conflict',doc);
    row.status='CONFLICTED';
    row.rules[0].status='CONFLICTED';
    row.rules[0].conflict_quote=i?'退款排除':'退款计入';
    if(!i) row.rules[0].alternatives=[{ref:'metric:air__gmv',path:'semantic_models/air.semantic_model.yaml',definition:'按净额'}];
    return row;
  });
  const fetch=vi.fn(async()=>new Response(JSON.stringify({code:'OK',message:'',request_id:'test',data:{items,page:1,total:2,total_pages:1,version:3}})));
  vi.stubGlobal('fetch',fetch);
  const access={projectId:'dw',onDenied:vi.fn()};
  const view=render(<MigrationReview key="3" access={access} proposal="p" revision={3}/>);
  await user.click(screen.getByRole('button',{name:'核对迁移去向与出处'}));
  expect(await screen.findByText('退款排除')).toBeVisible();
  expect(screen.getByText('退款计入')).toBeVisible();
  expect(screen.getByText('按净额')).toBeVisible();
  expect(screen.getByText(/结算政策.*2–3/)).toBeVisible();
  expect(screen.getByText(/指标字典.*2–3/)).toBeVisible();
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/dw/synthesis-reviews/p?expected_revision=3'),expect.anything());
  view.rerender(<MigrationReview key="4" access={access} proposal="p" revision={4}/>);
  expect(screen.queryByText('退款计入')).toBeNull();
});
