import {field, useReview} from './ReviewBatch';
import {ReviewAuditDetails} from './ReviewAuditDetails';
import {ReviewMarkdownView} from './ReviewMarkdownView';
import {StatusBadge} from './ui/StatusBadge';
import {CONTRIBUTION_KIND_LABELS, SOURCE_KIND_LABELS, PENDING_STATUS_META, labelOf} from '../lib/reviewLabels';
import {FeedbackScan} from './FeedbackScan';
import {ColdstartWizard} from './ColdstartWizard';
import {useCallback, useEffect, useRef, useState, type ReactNode} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest, RequestGenerationGuard, type ApiRequestOptions} from '../lib/apiClient';

type Feedback = components['schemas']['FeedbackItem'];
type Page = components['schemas']['FeedbackPage'];
type Props = {
  project: components['schemas']['ProjectItem'];
  channel: Feedback['channel'];
  promotionSlot?: ReactNode;
  canRetry: boolean;
  canReadKnowledge?: boolean;
  canReadBuilds?: boolean;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
  renderProposal: (id:string, deny:()=>void)=>ReactNode;
};


function FeedbackBadges({item}:{item:Feedback}) {
  if(!item.source_kind && !item.contribution_kind && !item.requires_manual_review) return null;
  const badge='rounded-full bg-[var(--tint2)] px-2 py-0.5';
  return <span className="my-1 flex flex-wrap gap-1 text-xs">
    {item.source_kind && <span className={badge}>{labelOf(SOURCE_KIND_LABELS,item.source_kind,'其他')}</span>}
    {item.contribution_kind && <span className={badge}>建议类型 · {labelOf(CONTRIBUTION_KIND_LABELS,item.contribution_kind,'其他')}</span>}
    {item.requires_manual_review && <span className={badge+' font-medium text-[var(--accent)]'}>强制人工审校</span>}
  </span>;
}
const channelLabels={gaps:'知识缺口',correction:'用户纠错',conversation:'对话演化',coldstart:'冷启动向导'};
const labels:Record<string,string> = {
  open:'已入队', RESOLVED:'已解决', CONFLICTED:'存在冲突', UNRESOLVED:'未解决',
  BUDGET_EXHAUSTED:'预算耗尽', SOURCE_UNAVAILABLE:'来源不可用',
};
const control='wb-btn wb-btn-border';
const action='wb-btn wb-btn-primary';
const limit=20;

export function FeedbackPanel({project,channel,canRetry,onUnauthorized,renderProposal,promotionSlot,canReadKnowledge=true,canReadBuilds=true}:Props) {
  const root='/api/v1/distillation/'+encodeURIComponent(project.project_id)+'/'+channel+'/items';
  const [stale,setStale]=useState(false);
  const [denied,setDenied]=useState(false);
  const {filters,deny:denyReview}=useReview();
  const [wide,setWide]=useState(false);
  const expand=useRef<HTMLButtonElement>(null);
  const [keyword,setKeyword]=useState(filters.get(channel)?.keyword ?? '');
  const [query,setQuery]=useState(filters.get(channel) ?? {keyword:'',status:'',offset:0});
  const [page,setPage]=useState<Page|null>(null);
  const [selected,setSelected]=useState('');
  const hasSelection=useRef(false);
  hasSelection.current=!!selected;
  const [item,setItem]=useState<Feedback|null>(null);
  const [loading,setLoading]=useState(false);
  const [error,setError]=useState('');
  const [hint,setHint]=useState('');
  const [expanded,setExpanded]=useState<boolean|null>(null);
  const [mobileDetail,setMobileDetail]=useState(false);
  const activeButton=useRef<HTMLButtonElement>(null);
  const backButton=useRef<HTMLButtonElement>(null);
  useEffect(()=>{
    if(mobileDetail) backButton.current?.focus();
    else activeButton.current?.focus({preventScroll:true});
  },[mobileDetail]);
  const guard=useRef(new RequestGenerationGuard());
  const deny=useCallback(()=>{
    guard.current.abort();
    denyReview();
    setDenied(true);
    setLoading(false);
    setMobileDetail(false);
    setStale(false);
    setPage(null);
    setItem(null);
    setSelected('');
    setHint('');
    setError('当前无权访问此来源，请检查项目权限。');
  },[denyReview]);
  useEffect(()=>{
    expand.current?.focus();
  },[wide]);
  useEffect(()=>{
    filters.set(channel,query);
    setWide(false);
    const requests=guard.current;
    const {signal}=requests.next();
    setLoading(true);
    setMobileDetail(false);
    setStale(false);
    setPage(null);
    setSelected('');
    setItem(null);
    setHint('');
    setError('');
    const params=new URLSearchParams({...query,offset:String(query.offset),limit:String(limit)});
    void apiRequest<Page>(root+'?'+params,{signal,onUnauthorized,cache:'no-store'}).then(result=>{
      if(signal.aborted) return;
      setLoading(false);
      if(result.httpStatus===403 || result.httpStatus===401) return deny();
      if(!result.ok || !result.data || result.data.items.some(row=>row.channel!==channel)) {
        return setError('列表加载失败，请刷新重试。');
      }
      setDenied(false);
      setPage(result.data);
    });
    return ()=>requests.abort();
  },[root,channel,query,deny,onUnauthorized]);

  async function inspect(id:string,retry=false){
    if(retry && (loading || !canRetry)) return;
    if(!retry && item?.item_id===id) return setMobileDetail(true);
    const {signal}=guard.current.next();
    setSelected(id);
    setLoading(true);
    setError('');
    setExpanded(null);
    if(!retry) setItem(null);
    const result=await apiRequest<Feedback>(root+'/'+encodeURIComponent(id)+(retry?'/retry':''),{
      signal,onUnauthorized,cache:'no-store',
      ...(retry && {method:'POST',body:{expert_hint:hint.trim()} satisfies components['schemas']['Retry']}),
    });
    if(signal.aborted) return;
    setLoading(false);
    if(result.httpStatus===403 || result.httpStatus===401) return deny();
    const row=result.data;
    if(!result.ok || !row || row.channel!==channel || row.item_id!==id) {
      if(result.httpStatus===409) return setError('任务已入队或已有初稿，请刷新查看。');
      return setError(retry?'重试失败，请检查专家提示或稍后再试。':'详情加载失败，请重新选择问题。');
    }
    if(query.status && row.status!==query.status) {
      setQuery({...query,offset:0});
      return;
    }
    setPage(prev=>prev && {...prev,items:prev.items.map(old=>old.item_id===id?row:old)});
    setItem(row);
    if(!retry) setMobileDetail(true);
    setHint(row.expert_hint);
  }

  const inline=channel==='gaps';
  const detail=item && <article className={'min-w-0 space-y-4 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4 '+(wide?'hidden':mobileDetail?'':'hidden lg:block')}>
        <button ref={backButton} type="button" className={control+' lg:hidden'}
          onClick={()=>setMobileDetail(false)}>返回问题列表</button>
        <header className="space-y-2">
          <h3 className="text-lg font-semibold">{item.question}</h3>
          <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--muted)]">
            <StatusBadge tone={PENDING_STATUS_META[item.status as keyof typeof PENDING_STATUS_META]?.tone ?? 'neutral'}>
              {labelOf(labels,item.status)}
            </StatusBadge>
            <span>触发 {item.trigger_count} 次</span>
            <FeedbackBadges item={item}/>
          </div>
        </header>
        {(item.reason || item.expected_definition) && <div className={'grid gap-3 '+(item.reason && item.expected_definition ? 'min-[721px]:grid-cols-2' : '')}>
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
            <p className="text-xs text-[var(--muted)]">预算版本 {item.budget.version}</p>
          </div>}
          <dl><Field title="证据来源" value={item.evidence_refs}/></dl>
          {item.evidence_items?.map((anchor,index)=>{
            if(project.type==='knowledge_only' && anchor.source_type==='zone_b') return null;
            const lines=anchor.start_line ? 'L'+anchor.start_line+
              (anchor.end_line && anchor.end_line!==anchor.start_line ? '–L'+anchor.end_line : '') : '';
            return <blockquote key={index} className="space-y-1 rounded-lg border-l-2 border-[var(--accent)] bg-[var(--tint2)] p-3">
              <p className="text-xs text-[var(--muted)]">
                {[anchor.doc_id,anchor.target_ref,anchor.version_id,lines].filter(Boolean).join(' · ')}
              </p>
              <ReviewMarkdownView compact text={anchor.excerpt ?? ''}/>
            </blockquote>;
          })}
        </details>
        {item.proposal_id ? <button className={control} aria-expanded={!!expanded}
          onClick={()=>setExpanded(!expanded)}>{expanded?'收起':'查看'}候选定义与修订</button>
        : item.status==='open' ? <p>正在等待初稿，请稍后刷新。</p>
        : !canRetry ? <p>重试需要同时具备问数与审校权限。</p>
        : project.status==='active' && <form className="space-y-2" onSubmit={e=>{
          e.preventDefault();
          void inspect(item.item_id,true);
        }}>
          <label>专家提示<textarea rows={3} className={field+' mt-1 block w-full'} maxLength={400} value={hint}
            placeholder="选填，最多 400 字。请勿填写结果行、附件内容或凭据。"
            disabled={loading} onChange={e=>setHint(e.target.value)}/></label>
          <button className={action} disabled={loading}>重试生成初稿</button>
        </form>}
        <ReviewAuditDetails subtitle="反馈编号与发布版本" items={[
          {label:'反馈编号',value:item.item_id}, {label:'发布版本',value:item.release_id},
        ]}/>
      </article>;
  const proposal=item?.proposal_id && expanded!==null && <div hidden={!expanded} className={!expanded?undefined:!mobileDetail?'hidden lg:block':wide?'':'lg:ml-6 lg:border-l-2 lg:border-[var(--line)] lg:pl-3'}>
      <button className={control} ref={expand} onClick={()=>setWide(!wide)}>{wide?'返回问题详情':'宽屏编辑'}</button>
      {renderProposal(item.proposal_id,deny)}
    </div>;
  const scanProps={project,canScan:canRetry,onUnauthorized,onDenied:deny,onScanned:()=>{
    if(hasSelection.current) setStale(true);
    else setQuery(prev=>({...prev,offset:0}));
  }};
  const offset=query.offset;
  return <section className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4 text-[14px] [overflow-wrap:anywhere]">
    <h2 className="text-base font-semibold">{channelLabels[channel]} · {project.name}</h2>
    {!denied && channel==='conversation' && <FeedbackScan key={project.status+String(canRetry)} channel={channel} {...scanProps}/>}
    {!denied && channel==='coldstart' && <>
      <ColdstartWizard {...scanProps} canReadKnowledge={canReadKnowledge} canReadBuilds={canReadBuilds} promotionSlot={promotionSlot}/>
      <h3 className="border-t border-[var(--line)] pt-4 font-semibold">历史冷启动反馈与提案审校</h3>
    </>}
    {stale && <p role="status">扫描完成，已保留当前详情。请先保存修改，再刷新候选列表。</p>}
      <form className={wide?'hidden':'flex flex-wrap gap-2'} onSubmit={e=>{
      e.preventDefault();
      setQuery({...query,keyword:keyword.trim(),offset:0});
    }}>
      <input className={field+' min-w-0 grow'} aria-label="问题或编号" placeholder="搜索问题或编号"
        maxLength={120} value={keyword} onChange={e=>setKeyword(e.target.value)}/>
      <select className={field} aria-label="验证状态" value={query.status}
        onChange={e=>setQuery({keyword:keyword.trim(),status:e.target.value,offset:0})}>
        <option value="">全部验证状态</option>
        {Object.entries(labels).map(([code,label])=><option key={code} value={code}>{label}</option>)}
      </select>
      <button className={action}>搜索</button>
      <button type="button" className={control} onClick={()=>setQuery({...query})}>刷新</button>
    </form>
    {error && <p role="alert">{error}</p>}
    {loading && <p role="status">请求处理中…</p>}
    {page && <div className={inline?'space-y-3':wide?'hidden':'grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]'}>
      <div className={!inline && mobileDetail && item ? 'hidden space-y-2 lg:block' : 'space-y-2'}>
        {!page.items.length && <p role="status">没有符合条件的问题。</p>}
        <div className={inline?"space-y-3":"max-h-60 space-y-2 overflow-y-auto lg:max-h-[65vh]"}>
          {page.items.map(row=><div key={row.item_id} className="space-y-2">
          <button ref={selected===row.item_id?activeButton:null} aria-pressed={selected===row.item_id}
            className={control+' w-full space-y-1 whitespace-normal rounded-xl bg-[var(--paper)] p-3 text-left aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold '+(wide?'hidden':inline && mobileDetail?'hidden lg:block':'block')}
            onClick={()=>void inspect(row.item_id)}>
            <span className="block text-sm">{row.question}</span>
            {(channel==='gaps' || channel==='correction') && <FeedbackBadges item={row}/>}
            <span className="text-xs text-[var(--muted)]">{labelOf(labels,row.status)} · 触发 {row.trigger_count} 次</span>
          </button>
          {inline && item?.item_id===row.item_id && <>{detail}{proposal}</>}
          </div>)}
        </div>
        <div className={'flex-wrap items-center gap-2 text-xs '+(wide?'hidden':inline && mobileDetail?'hidden lg:flex':'flex')}>
          共 {page.total} 项{page.total_pages>1 && ` · 第 ${page.page} / ${page.total_pages} 页`}
          <button className={control} disabled={!offset} onClick={()=>setQuery({...query,offset:offset-limit})}>上一页</button>
          <button className={control} disabled={offset+limit>=page.total} onClick={()=>setQuery({...query,offset:offset+limit})}>下一页</button>
        </div>
      </div>
      {!inline && detail}
    </div>}
    {!inline && proposal}
  </section>;
}

function Field({title,value}:{title:string;value?:string|string[]}) {
  if(!value?.length) return null;
  return <div className="grid gap-1 sm:grid-cols-[9rem_1fr]">
    <dt className="text-[var(--muted)]">{title}</dt>
    <dd className="whitespace-pre-wrap">{Array.isArray(value)?value.join('、'):value}</dd>
  </div>;
}
