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
  ['review_blocker','审校受阻'],['pending_metrics','待绑定，不能取数'],['unassigned','待归属本体'],['reference','仅引用'],
  ['skip','确认跳过 · 无需生成资产'],['reuse','复用既有定义']])('展示 %s 的去向和理由',(key,label)=>{
  render(<StatementRoutes item={evidence(key)} projectId="dw"/>);
  expect(screen.getByText(label)).toBeVisible();
  expect(screen.getByText('逐项核实')).toBeVisible();
});

it.each([
  ['technical','技术故障','commit_failed','提交失败'],
  ['conflict','待裁决','committed','已提交待发布'],
  ['budget','预算不足','published','已生效'],
  ['dependency','依赖受阻','pending_review','待人工审校'],
  ['evidence','待补证','kept','沿用现状'],
  ['authorization','授权受限','approved','已批准待提交'],
  ['stale','基准已过期','rejected','未采纳'],
])('按结构化阻断原因展示 %s 和执行结果',async(blocker_kind,hint,outcome,label)=>{
  const user=userEvent.setup();
  const run={project_id:'dw',proposal_id:'p',revision:3,target:'订单',phase:'blocked',blocker:'业务分歧 · 旧说明',
    blocker_kind,blocker_code:'CHECK_REQUIRED',blocker_details:{codes:['VERIFY_SOURCE']},outcome,
    synthesis_run_id:'run-42',version:5,available_actions:['reanalyze'],usage:{},
    coverage:{denominator:2,by_status:{PENDING:1}}};
  const fetch=vi.fn(async(path:string)=>new Response(JSON.stringify({code:'OK',request_id:'test',message:'',
    data:path.endsWith('runs/run-42')?run:{items:[],page:1,total:0,total_pages:0,version:3,runs:[run]}})));
  vi.stubGlobal('fetch',fetch);
  render(<MigrationReview access={{projectId:'dw',onDenied:vi.fn()}} proposal="p" revision={3}/>);
  await user.click(screen.getByRole('button',{name:'核对迁移去向与出处'}));
  expect(await screen.findByText(new RegExp(hint))).toBeVisible();
  expect(screen.getByText('CHECK_REQUIRED')).toBeVisible();
  expect(screen.getByText('VERIFY_SOURCE')).toBeVisible();
  expect(screen.getByText(label)).toBeVisible();
  if(blocker_kind!=='conflict') expect(screen.queryByText('待裁决')).toBeNull();
  await user.click(screen.getByRole('button',{name:'查看订单的执行详情'}));
  expect(await screen.findByRole('button',{name:'刷新执行'})).toBeVisible();
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/dw/synthesis-runs/run-42'),expect.anything());
});

it('提案依据返回 A_EVIDENCE_STALE 时提示重新分析并允许重新核对',async()=>{
  const user=userEvent.setup();
  const fetch=vi.fn(async()=>new Response(JSON.stringify({code:'A_EVIDENCE_STALE',message:'冻结版本已过期，请重新取证',request_id:'stale',data:null}),{status:409}));
  vi.stubGlobal('fetch',fetch);
  render(<MigrationReview access={{projectId:'dw',onDenied:vi.fn()}} proposal="p" revision={3}/>);
  await user.click(screen.getByText('核对迁移去向与出处'));
  expect(await screen.findByText(/基准.*过期.*重新分析/)).toBeVisible();
  expect(screen.getByRole('link',{name:'前往业务文档'})).toHaveAttribute('href','/p/dw/knowledge/documents');
  await user.click(screen.getByText('重新核对证据'));
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenCalledWith('/api/v1/distillation/dw/synthesis-reviews/p?expected_revision=3&page=1',expect.anything());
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

it('按单条陈述去重展示核验映射，保留专题段落与未映射依据',()=>{
  const item=evidence('concept');
  const concept={...item.rules[0],display_name:'订单编号',target_ref:'concept:air__order_code',mapping_refs:['binding:air__order_code','binding:air__order_code']};
  const pending={...evidence('pending_metrics','补充说明').rules[0],mapping_refs:[],reason:'缺少来源表',paragraph:'knowledge:air#gmv'};
  item.rules=[concept,pending];
  render(<StatementRoutes item={item} projectId="dw"/>);
  expect(screen.getByText('订单编号')).toBeVisible();
  expect(screen.getByText('已核验映射 1 项')).toBeVisible();
  expect(screen.getByText('binding:air__order_code')).toBeVisible();
  expect(screen.getByText('缺少来源表')).toBeVisible();
  expect(screen.getByText(/专题段落.*knowledge:air#gmv/)).toBeVisible();
  expect(screen.queryByText(/已核验映射 0 项/)).toBeNull();
});

it('旧概念无映射记录时保留未知，缺少范围时仍展示生效日期',()=>{
  const item=evidence('concept');
  item.rules[0].effective_from='2026-01-01';
  render(<StatementRoutes item={item} projectId="dw"/>);
  expect(screen.queryByText(/已核验映射|缺少映射/)).toBeNull();
  expect(screen.getByText(/适用范围.*未记录.*2026-01-01/)).toBeVisible();
});

it('专题按段落展示引用方，独立流程专题保留原有理由',()=>{
  const item=evidence('topic');
  const topic={...item.rules[0],paragraph:'knowledge:air#order',topic_owners:['concept:air__order_code','rule:air__refund']};
  const process={...evidence('topic','流程').rules[0],paragraph:'knowledge:air#process',topic_owners:[],reason:'独立流程专题'};
  item.rules=[topic,process];
  render(<StatementRoutes item={item} projectId="dw"/>);
  expect(screen.getByText('专题引用方 2 项')).toBeVisible();
  expect(screen.getByText('concept:air__order_code')).toBeVisible();
  expect(screen.getByText('rule:air__refund')).toBeVisible();
  expect(screen.getByText('独立流程专题')).toBeVisible();
  expect(screen.queryByText(/缺少引用方|专题引用方 0 项/)).toBeNull();
});
