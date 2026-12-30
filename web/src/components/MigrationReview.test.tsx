import {render,screen,within} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {afterEach,expect,it,vi} from 'vitest';
import {MigrationReview,StatementRoutes} from './MigrationReview';
import {migrationLocations} from './migrationLocations';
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
  const concept={...item.rules[0],display_name:'订单编号',target_ref:'concept:air__order_code',mapping_status:'bound' as const,mapping_refs:['binding:air__order_code','binding:air__order_code']};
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

it('缺少 mapping_status 时不得把映射引用标成已核验映射',()=>{
  const item=evidence('concept');
  item.rules=[{...item.rules[0],display_name:'旧概念',mapping_refs:['binding:legacy__code']}];
  render(<StatementRoutes item={item} projectId="dw"/>);
  expect(screen.getByText('历史映射引用 1 项')).toBeVisible();
  expect(screen.queryByText(/已核验映射/)).toBeNull();
});

it.each([
  ['bound','已绑定'],['reused','已复用'],['not_required','不需要绑定'],['missing_evidence','没有对应依据'],
  ['candidate_pending','候选待核实'],['unknown','映射状态未知'],
] as const)('明确标识映射状态 %s',(mapping_status,label)=>{
  const item=evidence('concept');
  item.rules[0].mapping_status=mapping_status;
  render(<StatementRoutes item={item} projectId="dw"/>);
  expect(screen.getByText(label)).toBeVisible();
});

it('从目标业务名核对逻辑字段、物理依据和独立专题归属',async()=>{
  const item=evidence('concept');
  item.rules[0]={...item.rules[0],target_display_name:'订单终端',display_name:'旧名称',target_ref:'concept:terminal',
    mapping_status:'reused',mapping_refs:['binding:terminal'],mapping_details:[{binding_ref:'binding:terminal',concept_display_name:'终端类型',
      semantic_model:'订单明细',logical_field:'终端字段',role_alias:'预订',filter_predicate:'active = 1',source_table:'dw.orders',reused:true}],
    topic_details:{knowledge_ref:'knowledge:air',section_anchor:'order',title:'订单流程',standalone:true,write_reason:'补充流程例外',owner_names:['订单渠道']}};
  const {container}=render(<StatementRoutes item={item} projectId="dw"/>);
  expect(container).not.toHaveTextContent('旧名称');
  for(const text of ['订单终端','concept:terminal','已核验映射 1 项','binding:terminal','终端类型','订单明细.终端字段','预订','已复用',
    '订单流程','knowledge:air#order','补充流程例外','订单渠道','归属待核对']) expect(container).toHaveTextContent(text);
  await userEvent.click(screen.getByText('查看物理依据'));
  expect(screen.getByText(/dw.orders/)).toBeVisible();
  expect(screen.getByText(/active = 1/)).toBeVisible();
  expect(container.querySelector('svg')).toHaveAttribute('aria-hidden','true');
  expect(container.textContent).not.toMatch(/\p{Extended_Pictographic}/u);
});

it.each([
  ['knowledge:air__crv#p1','第一行\n第二行'],['knowledge:air__crv#p2','第三行'],['knowledge:air__crv#p0',undefined],
  ['knowledge:air__crv#p3',undefined],['knowledge:other__crv#p1',undefined],['knowledge:air__crv#p1junk',undefined],
] as const)('按完整引用解析当前修订段落 %s',(ref,text)=>{
  const file={base_commit:null,content_sha256:'sha',diff_text:'',operation:'create',structured_doc:{},template_version:1,
    layer:'knowledge',file_path:'knowledge/air/crv.md',yaml_content:'# 标题\r\n第一行\r\n第二行\r\n## 小节\r\n第三行'};
  expect(migrationLocations([file]).paragraph(ref)?.text).toBe(text);
  expect(migrationLocations([file,file]).paragraph(ref)).toBeUndefined();
  expect(migrationLocations([{...file,operation:'delete'}]).paragraph(ref)).toBeUndefined();
});

it('未知状态只展示历史映射引用',()=>{
  const item=evidence('concept');
  Object.assign(item.rules[0],{mapping_status:'unknown',mapping_refs:['binding:old'],mapping_details:[{binding_ref:'binding:old'}]});
  render(<StatementRoutes item={item} projectId="dw"/>);
  expect(screen.getByText('映射状态未知')).toBeVisible();
  expect(screen.getByText('历史映射引用 1 项')).toBeVisible();
  expect(screen.queryByText(/已核验映射/)).toBeNull();
  expect(screen.getByText('物理依据不可用')).toBeVisible();
});

it('CRV 四行条件逐行核对用途、结构化去向、专题锚点、原文与问题',async()=>{
  const item=evidence('metric');
  item.rules[0].topic_details={knowledge_ref:'knowledge:crv',title:'CRV 供采差价',standalone:false};
  const conditions=["Category = 'A'",'Amount > 10','Amount > 20',"DayKey = '<time>'"];
  const issues=[['待确认强制性','存在未核实的必选过滤'],['仅剩分类','缺少取值'],['未找到引用方'],[]];
  item.rules[0].filter_facts=conditions.map((predicate,i)=>({fact_id:`f${i}`,kind:'filter',predicate,public_text:`业务说明 ${i}`,
    purpose_label:['业务默认筛选','业务筛选','业务筛选','时间示例'][i],structured_target:i===0?'required_filters':null,
    topic_paragraph:`knowledge:crv#p${i+1}`,source_lines:[i+5],source_spans:i?[{doc_id:'CRV',version_id:'v4',start_line:i+9,end_line:i+10}]:[],issues:issues[i]}));
  item.rules[0].target_ref='metric:air__crv';
  const file={base_commit:null,content_sha256:'sha',diff_text:'',operation:'create',structured_doc:{},template_version:1};
  const files=[{...file,layer:'knowledge',file_path:'knowledge/crv.md',yaml_content:'# CRV\n分类说明\n\n超过十元\n## 例外\n超过二十元'},
    {...file,layer:'semantic',file_path:'semantic_models/air_order.semantic_model.yaml',yaml_content:'required_filters: []',
      structured_doc:{datasets:[{metrics:[{nonportable_extensions:[{vendor_name:'SEMANTICA',data:{ref:'metric:air__crv',required_filters:[conditions[0]]}}]}]}]}}];
  const onSelectFile=vi.fn();
  const view=render(<StatementRoutes item={item} projectId="dw" files={files} onSelectFile={onSelectFile}/>);
  const rows=within(screen.getByRole('table',{name:'筛选条件与专题正文'})).getAllByRole('row').slice(1);
  expect(rows).toHaveLength(4);
  const target=(name:string)=>document.getElementById(screen.getByRole('link',{name}).getAttribute('href')!.slice(1))!;
  const ten=target('knowledge:crv#p2'),twenty=target('knowledge:crv#p3');
  expect(ten).not.toBe(twenty);
  expect(ten).toHaveTextContent('超过十元');
  expect(ten).not.toHaveTextContent('超过二十元');
  expect(twenty).toHaveTextContent('超过二十元');
  await userEvent.click(within(ten).getByRole('button'));
  expect(onSelectFile).toHaveBeenLastCalledWith(files[0].file_path);
  await userEvent.click(within(target('required_filters')).getByRole('button'));
  expect(onSelectFile).toHaveBeenLastCalledWith(files[1].file_path);
  expect(within(rows[1]).getByText('Amount > 10')).not.toBeVisible();
  await userEvent.click(within(rows[1]).getByText('查看物理条件'));
  expect(within(rows[1]).getByText('Amount > 10')).toBeVisible();
  rows.forEach((row,i)=>{
    for(const text of [conditions[i],`业务说明 ${i}`,`knowledge:crv#p${i+1}`,i?'仅专题':'required_filters',
      i?`CRV · v4 · 第 ${i+9}–${i+10} 行`:'第 5 行',...issues[i]]) expect(row).toHaveTextContent(text);
    if(i===3) expect(row).toHaveTextContent('已完整交付');
    else expect(row).not.toHaveTextContent('已完整交付');
  });
  item.rules[0].filter_facts![0].predicate=null;
  view.rerender(<StatementRoutes item={item} projectId="dw"/>);
  expect(target('knowledge:crv#p2')).not.toBe(target('knowledge:crv#p3'));
  expect(target('knowledge:crv#p2')).toHaveTextContent('需在提案文件差异中核对完整段落');
  expect(screen.getByText('物理依据不可用')).toBeVisible();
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
