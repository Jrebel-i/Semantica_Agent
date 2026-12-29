import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { SelectField, TextareaField, TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { PageControls } from './ui/PageControls';
import { Panel } from './ui/Panel';
import { Toolbar } from './ui/Toolbar';
import {useReview, type DenialInfo} from './ReviewBatch';
import {ReviewAuditDetails} from './ReviewAuditDetails';
import {ReviewMarkdownView} from './ReviewMarkdownView';
import {StatusBadge} from './ui/StatusBadge';
import {CONTRIBUTION_KIND_LABELS, SOURCE_KIND_LABELS, PENDING_STATUS_META, labelOf} from '../lib/reviewLabels';
import {FeedbackScan} from './FeedbackScan';
import {ColdstartWizard} from './ColdstartWizard';
import {useCallback, useEffect, useRef, useState, type ReactNode} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest, RequestGenerationGuard, type ApiRequestOptions, type ApiResult} from '../lib/apiClient';

type ReceiptStatus=components['schemas']['PersonalCorrection']['status'];
export const RECEIPT_STATUS_LABELS:Readonly<Record<ReceiptStatus,string>>={
  adopted_effective:'已采纳生效',topic_updated:'专题已更新',rolled_back:'已随发布回滚',
  superseded:'已被后续版本替代',not_adopted:'未采纳',in_review:'审校中',submitted:'已提交',
};
const sourceLabels={...SOURCE_KIND_LABELS,mcp_supplement:'MCP 知识补充',mcp_correction:'MCP 纠错',
  gaps:'知识缺口',web_gap:'Web · 知识缺口',web_correction:'用户纠错'};
// A shared feedback item alone cannot establish the current user's adoption outcome.
type Feedback = components['schemas']['FeedbackItem'];
function requestError(message:string,result:ApiResult<unknown>) {
  return `${message} code ${result.ok?'INVALID_RESPONSE':result.code} · request_id ${result.requestId || '未知'}`;
}
type Page = components['schemas']['FeedbackPage'];
type Props = {
  project: components['schemas']['ProjectItem'];
  channel: Feedback['channel'];
  promotionSlot?: ReactNode;
  canRetry: boolean;
  canReadKnowledge?: boolean;
  canReadBuilds?: boolean;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
  initialItemId?: string;
  onDone?: ()=>void;
  renderProposal?: (id:string, deny:()=>void)=>ReactNode;
};


function FeedbackBadges({item}:{item:Feedback}) {
  const personal=item.source_kind==='mcp_correction' || item.source_kind==='mcp_supplement';
  const source=labelOf(sourceLabels,item.source_kind || item.channel,channelLabels[item.channel]);
  return <span className="my-1 flex flex-wrap gap-1">
    <StatusBadge tone="info">{source}</StatusBadge>
    {item.contribution_kind && <StatusBadge tone="neutral">建议类型 · {labelOf(CONTRIBUTION_KIND_LABELS,item.contribution_kind,'其他')}</StatusBadge>}
    {personal && <StatusBadge tone="amber">需本人核验</StatusBadge>}
    {item.requires_manual_review && <StatusBadge tone="amber">强制人工审校</StatusBadge>}
  </span>;
}
const channelLabels={gaps:'知识缺口',correction:'用户纠错',conversation:'对话演化',coldstart:'冷启动向导'};
const labels:Record<string,string> = {
  open:'已入队', RESOLVED:'已完成核验', CONFLICTED:'存在冲突', UNRESOLVED:'未解决',
  BUDGET_EXHAUSTED:'预算耗尽', SOURCE_UNAVAILABLE:'来源不可用',
};
const gapLabels={pending_triage:'待管理员分诊',closed:'已关闭',...labels};
const limit=20;
type Query={keyword:string;status:string;offset:number;source_kind?:string};

export function FeedbackPanel({project,channel,canRetry,onUnauthorized,initialItemId,onDone,renderProposal,promotionSlot,canReadKnowledge=true,canReadBuilds=true}:Props) {
  const statusLabels=channel==='gaps'?gapLabels:labels;
  const root='/api/v1/distillation/'+encodeURIComponent(project.project_id)+'/'+channel+'/items';
  const [stale,setStale]=useState(false);
  const [denied,setDenied]=useState(false);
  const {filters,deny:denyReview}=useReview();
  const [wide,setWide]=useState(false);
  const expand=useRef<HTMLButtonElement>(null);
  const [keyword,setKeyword]=useState(filters.get(channel)?.keyword ?? '');
  const [query,setQuery]=useState<Query>(filters.get(channel) ?? {keyword:'',status:'',offset:0});
  const [page,setPage]=useState<Page|null>(null);
  const [selected,setSelected]=useState('');
  const hasSelection=useRef(false);
  hasSelection.current=!!selected;
  const [item,setItem]=useState<Feedback|null>(null);
  const [loading,setLoading]=useState(false);
  const [error,setError]=useState('');
  const [hint,setHint]=useState('');
  const [invalidHint,setInvalidHint]=useState(false);
  const [expanded,setExpanded]=useState<boolean|null>(null);
  const guard=useRef(new RequestGenerationGuard());
  const deny=useCallback((result?:DenialInfo)=>{
    guard.current.abort();
    denyReview({code:result?.code,requestId:result?.requestId});
    setDenied(true);
    setLoading(false);
    setStale(false);
    setPage(null);
    setItem(null);
    setSelected('');
    setHint('');
    setError('');
  },[denyReview]);
  useEffect(()=>{
    expand.current?.focus();
  },[wide]);
  useEffect(()=>{
    if(!initialItemId) filters.set(channel,query);
    setWide(false);
    const requests=guard.current;
    const {signal}=requests.next();
    setLoading(true);
    setStale(false);
    setPage(null);
    setSelected('');
    setItem(null);
    setHint('');
    setInvalidHint(false);
    setError('');
    if(initialItemId){
      void apiRequest<Feedback>(root+'/'+encodeURIComponent(initialItemId),{signal,onUnauthorized,cache:'no-store'}).then(result=>{
        if(signal.aborted) return;
        setLoading(false);
        if(result.httpStatus===403 || result.httpStatus===401) return deny(result);
        const row=result.data;
        if(!result.ok || !row || row.item_id!==initialItemId || row.channel!==channel){
          return setError(requestError('详情加载失败，请刷新重试。',result));
        }
        setItem(row);
        setHint(row.expert_hint);
      });
      return ()=>requests.abort();
    }
    const params=new URLSearchParams({...query,offset:String(query.offset),limit:String(limit)});
    void apiRequest<Page>(root+'?'+params,{signal,onUnauthorized,cache:'no-store'}).then(result=>{
      if(signal.aborted) return;
      setLoading(false);
      if(result.httpStatus===403 || result.httpStatus===401) return deny(result);
      if(!result.ok || !result.data || result.data.items.some(row=>row.channel!==channel)) {
        return setError(requestError('列表加载失败，请刷新重试。',result));
      }
      setDenied(false);
      setPage(result.data);
    });
    return ()=>requests.abort();
  },[root,channel,query,deny,onUnauthorized,initialItemId]);

  async function inspect(id:string,retry=false){
    if(retry && (loading || !canRetry)) return;
    if(!retry && item?.item_id===id) return;
    const {signal}=guard.current.next();
    setSelected(id);
    setLoading(true);
    setError('');
    setExpanded(null);
    setInvalidHint(false);
    if(!retry) setItem(null);
    const result=await apiRequest<Feedback>(root+'/'+encodeURIComponent(id)+(retry?'/retry':''),{
      signal,onUnauthorized,cache:'no-store',
      ...(retry && {method:'POST',body:{expert_hint:hint.trim()} satisfies components['schemas']['Retry']}),
    });
    if(signal.aborted) return;
    setLoading(false);
    if(result.httpStatus===403 || result.httpStatus===401) return deny(result);
    const row=result.data;
    if(!result.ok || !row || row.channel!==channel || row.item_id!==id) {
      const message=result.httpStatus===409?'反馈状态已变化，请刷新查看。'
        : !retry?'详情加载失败，请重新选择问题。'
        : item?.status==='pending_triage'?'起草失败，请检查补充内容或稍后重试。':'重试失败，请检查专家提示或稍后再试。';
      return setError(requestError(message,result));
    }
    if(retry) onDone?.();
    if(!initialItemId && query.status && row.status!==query.status) {
      setQuery({...query,offset:0});
      return;
    }
    setPage(prev=>prev && {...prev,items:prev.items.map(old=>old.item_id===id?row:old)});
    setItem(row);
    setHint(row.expert_hint);
  }

  const inline=channel==='gaps';
  const needsHint=inline && item?.source_kind!=='mcp_supplement';
  const triage=needsHint && item?.status==='pending_triage';
  const failure=error && !item && <Notice tone="danger" action={<Button size="sm" onClick={()=>{
    if(selected) void inspect(selected);
    else setQuery({...query});
  }}>重试</Button>}>{error}</Notice>;
  const detail=item && <article hidden={wide} className="min-w-0 space-y-4 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4">
        <header className="space-y-2">
          <h3 className="text-[20px] font-semibold leading-[30px]">{item.question}</h3>
          <div className="flex flex-wrap items-center gap-2 text-[12px] text-[var(--muted)]">
            <StatusBadge tone={PENDING_STATUS_META[item.status as keyof typeof PENDING_STATUS_META]?.tone ?? 'neutral'}>
              {labelOf(statusLabels,item.status)}
            </StatusBadge>
            <span>触发 {item.trigger_count} 次</span>
            <FeedbackBadges item={item}/>
          </div>
        </header>
        {(item.reason || item.expected_definition) && <div className={'grid gap-3 '+(item.reason && item.expected_definition ? 'grid-cols-2' : '')}>
          {item.reason && <section className="min-w-0 space-y-2 rounded-xl bg-[var(--warm)] p-3">
            <h4 className="font-medium text-[var(--warning)]">{channel==='correction'?'纠错原因':'登记原因'}</h4>
            <ReviewMarkdownView compact text={item.reason}/>
          </section>}
          {item.expected_definition && <section className="min-w-0 space-y-2 rounded-xl bg-[var(--tint2)] p-3">
            <h4 className="font-medium text-[var(--accent)]">期望定义</h4>
            <ReviewMarkdownView compact text={item.expected_definition}/>
          </section>}
        </div>}
        <dl className="space-y-2">
          <Field title="有冲突的其他期望定义" value={item.alternatives}/>
          <Field title="建议业务域" value={item.domain_key ?? undefined}/>
          <Field title="适用范围" value={typeof item.scope==='string' ? item.scope :
            Object.entries(item.scope ?? {}).map(([key,value])=>`${key}：${value}`)}/>
          <Field title="建议有效期" value={[
            item.effective_from && `自 ${item.effective_from}`,item.effective_to && `至 ${item.effective_to}`,
          ].filter(Boolean).join(' ')}/>
          <Field title="来源引用" value={item.source_refs}/>
          <Field title="目标引用" value={item.target_entity_ref}/>
          <Field title="缺失概念" value={item.missing_concepts}/>
          <Field title="已检索范围" value={item.searched_scope}/>
          {project.type==='warehouse' && <Field title="候选 B 区表" value={item.candidate_b_tables}/>}
          <Field title="待核实" value={item.remaining}/>
          <Field title="已有专家提示" value={item.expert_hint}/>
        </dl>
        <details className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 text-sm">
          <summary className="cursor-pointer font-medium text-[var(--accent)]">查看证据与补证预算</summary>
          <p>已用 {item.budget?.rounds ?? item.rounds} / 4 轮 · {item.budget?.calls ?? item.calls} / 12 次调用 · {(item.budget?.elapsed_ms ?? item.elapsed_ms)/1000} / 90 秒</p>
          {item.budget && <div className="space-y-1 text-sm [overflow-wrap:anywhere]">
            <p>{item.budget.model} · 窗口 {item.budget.window} · 单轮输入上限 {item.budget.input_limit} 字节 · 输出预留 {item.budget.output_reserve}</p>
            <p>本次补证累计输入 {item.budget.input_tokens} · 累计输出 {item.budget.output_tokens} Token</p>
            {item.budget.unknown>0 && <p>{item.budget.unknown} 次用量待核对，累计值包含预留上限。</p>}
            <p className="text-[12px] text-[var(--muted)]">预算版本 {item.budget.version}</p>
          </div>}
          <dl><Field title="证据来源" value={item.evidence_refs}/></dl>
          {item.evidence_items?.map((anchor,index)=>{
            if(project.type==='knowledge_only' && anchor.source_type==='zone_b') return null;
            const lines=anchor.start_line ? 'L'+anchor.start_line+
              (anchor.end_line && anchor.end_line!==anchor.start_line ? '–L'+anchor.end_line : '') : '';
            return <blockquote key={index} className="space-y-1 rounded-lg border-l-2 border-[var(--accent)] bg-[var(--tint2)] p-3">
              <p className="font-mono text-[13px] text-[var(--sub)]">
                {[anchor.doc_id,anchor.target_ref,anchor.version_id,lines].filter(Boolean).join(' · ')}
              </p>
              <ReviewMarkdownView compact text={anchor.excerpt ?? ''}/>
            </blockquote>;
          })}
        </details>
        {item.proposal_id ? !renderProposal ? <Notice>已有提案，请刷新事项后查看修订与发布状态。</Notice> : <Button aria-expanded={!!expanded}
          onClick={()=>setExpanded(!expanded)}>{expanded?'收起':'查看'}候选定义与修订</Button>
        : item.status==='open' ? <Notice>正在等待初稿，请稍后刷新。</Notice>
        : item.status==='closed' ? <Notice>该缺口已关闭，沿用现有知识。</Notice>
        : !canRetry ? <Notice tone="warning">生成初稿需要同时具备问数与审校权限。</Notice>
        : project.status==='active' && <form noValidate className="space-y-2" onSubmit={e=>{
          e.preventDefault();
          if(needsHint && !hint.trim()) {
            setInvalidHint(true);
            e.currentTarget.querySelector('textarea')?.focus();
            return;
          }
          void inspect(item.item_id,true);
        }}>
          {triage && <h4 className="font-semibold">专家提示补证</h4>}
          {triage && <Notice>请先核对已有知识和检索范围。需要新增口径时，用自然语言写明定义、适用范围或依据。初稿须经人工审校后才能提交。</Notice>}
          <TextareaField id={`${channel}-hint`} label={triage?'补充业务口径或依据':'专家提示'} rows={3} maxLength={400} value={hint}
            required={needsHint} error={invalidHint?'请填写专家提示，说明缺失的定义、范围或依据。':undefined}
            hint={`${needsHint?'必填':'选填'}，最多 400 字。请勿填写结果行、附件内容或凭据。`} disabled={loading}
            onValue={value=>{setHint(value);if(value.trim()) setInvalidHint(false);}}/>
          {error && <Notice tone="danger">{error}</Notice>}
          <Button type="submit" variant="primary" disabled={loading}>
            {loading?'正在提交…':triage && !error?'确认缺口并生成初稿':'重试生成初稿'}
          </Button>
        </form>}
        <ReviewAuditDetails subtitle="反馈编号与发布版本" items={[
          {label:'反馈编号',value:item.item_id}, {label:'发布版本',value:item.release_id},
        ]}/>
      </article>;
  const proposal=item?.proposal_id && expanded!==null && <div hidden={!expanded} className={wide?undefined:'ml-6 border-l-2 border-[var(--line)] pl-3'}>
      <Button ref={expand} onClick={()=>setWide(!wide)}>{wide?'返回问题详情':'宽屏编辑'}</Button>
      {renderProposal?.(item.proposal_id,deny)}
    </div>;
  if(initialItemId) return <>
    {failure}
    {loading && <p role="status">请求处理中…</p>}
    {item?.item_id===initialItemId && <>{detail}{proposal}</>}
  </>;
  const scanProps={project,canScan:canRetry,onUnauthorized,onDenied:deny,onScanned:()=>{
    if(hasSelection.current) setStale(true);
    else setQuery(prev=>({...prev,offset:0}));
  }};
  const currentPage=query.offset/limit+1;
  const totalPages=page ? Math.ceil(page.total/limit) : 0;
  return <Panel title={project.name ? `${channelLabels[channel]} · ${project.name}` : channelLabels[channel]} className="space-y-4 text-[14px] [overflow-wrap:anywhere]">
    {!denied && channel==='conversation' && <FeedbackScan key={project.project_id+":"+project.status+String(canRetry)} channel={channel} {...scanProps}/>}
    {!denied && channel==='coldstart' && <>
      <ColdstartWizard {...scanProps} canReadKnowledge={canReadKnowledge} canReadBuilds={canReadBuilds} promotionSlot={promotionSlot}/>
      <h3 className="border-t border-[var(--line)] pt-4 font-semibold">历史冷启动反馈与提案审校</h3>
    </>}
    {stale && <Notice>扫描完成，已保留当前详情。请先保存修改，再刷新候选列表。</Notice>}
    <form hidden={wide} onSubmit={e=>{
      e.preventDefault();
      setQuery({...query,keyword:keyword.trim(),offset:0});
    }}>
      <Toolbar className="[&>div]:items-end">
        <TextField id={`${channel}-keyword`} label="问题或编号" placeholder="搜索问题或编号" maxLength={120} value={keyword} onValue={setKeyword}/>
        {inline && <SelectField id="gaps-source-kind" label="反馈来源" value={query.source_kind ?? ''}
          onChange={e=>{
            const next={...query,keyword:keyword.trim(),offset:0};
            if(e.target.value) next.source_kind=e.target.value;
            else delete next.source_kind;
            setQuery(next);
          }}>
          <option value="">全部来源</option>
          <option value="mcp_supplement">用户主动补充</option>
          <option value="mcp_gap">MCP 知识缺口</option>
          <option value="web_gap">Web 知识缺口</option>
        </SelectField>}
        <SelectField id={`${channel}-status`} label="验证状态" value={query.status}
          onChange={e=>setQuery({...query,keyword:keyword.trim(),status:e.target.value,offset:0})}>
          <option value="">全部验证状态</option>
          {Object.entries(statusLabels).map(([code,label])=><option key={code} value={code}>{label}</option>)}
        </SelectField>
        <Button size="sm" type="submit" variant="primary">搜索</Button>
        <Button size="sm" onClick={()=>setQuery({...query})}>刷新</Button>
      </Toolbar>
    </form>
    {failure}
    {loading && <p role="status">请求处理中…</p>}
    {page && <div className={inline?'space-y-3':wide?'hidden':'grid gap-4 grid-cols-[minmax(0,1fr)_minmax(0,2fr)]'}>
      <div className="space-y-2">
        {!page.items.length && <div role="status"><EmptyState title="没有符合条件的问题。"/></div>}
        <div className={inline?"space-y-3":"max-h-[65vh] space-y-2 overflow-y-auto"}>
          {page.items.map(row=><div key={row.item_id} className="space-y-2">
          <Button aria-pressed={selected===row.item_id}
            className={'w-full space-y-1 whitespace-normal p-3 text-left aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold '+(wide?'hidden':'block')}
            onClick={()=>void inspect(row.item_id)}>
            <span className="block text-sm">{row.question}</span>
            <FeedbackBadges item={row}/>
            <span className="flex flex-wrap items-center gap-2 text-[12px] text-[var(--sub)]">
              <StatusBadge tone={PENDING_STATUS_META[row.status as keyof typeof PENDING_STATUS_META]?.tone ?? 'neutral'}>{labelOf(statusLabels,row.status)}</StatusBadge>
              {row.proposal_id && <StatusBadge tone="info">已有提案</StatusBadge>}
              累计触发 {row.trigger_count} 次
            </span>
          </Button>
          {inline && item?.item_id===row.item_id && <>{detail}{proposal}</>}
          </div>)}
        </div>
        <div hidden={wide}>
          {currentPage>totalPages && currentPage>1 ? <Button size="sm" onClick={()=>setQuery({...query,offset:query.offset-limit})}>上一页</Button>
            : totalPages>1 ? <PageControls prefix={`feedback-${channel}`} page={currentPage} totalPages={totalPages} total={page.total}
              setPage={update=>setQuery({...query,offset:(update(currentPage)-1)*limit})}/>
            : <p className="text-[13px] text-[var(--sub)]">共 {page.total} 项</p>}
        </div>
      </div>
      {!inline && detail}
    </div>}
    {!inline && proposal}
  </Panel>;
}

function Field({title,value}:{title:string;value?:string|string[]}) {
  if(!value?.length) return null;
  return <div className="grid gap-1 grid-cols-[9rem_1fr]">
    <dt className="text-[var(--muted)]">{title}</dt>
    <dd className="whitespace-pre-wrap">{Array.isArray(value)?value.join('、'):value}</dd>
  </div>;
}
