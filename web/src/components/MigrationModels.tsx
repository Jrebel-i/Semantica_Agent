import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useEffect, useState} from 'react';
import {fetchPlatformSkConfig, updatePlatformSkConfig, modelSlotError, type ModelSlots as Draft, type PlatformSkConfigData} from '../lib/operationsApi';
import {migrationModelIssues, ModelReadiness} from './PlatformModelBudgets';
import {StatusBadge} from './ui/StatusBadge';
import {modelLabel, operationText} from './operationLabels';
import {useMigration, type Access, type Schema} from './useMigration';
import {useUnsavedChanges} from './UnsavedChanges';

type SlotKey = keyof Draft;
type SlotDraft = Partial<Record<SlotKey, string>>;

function isProtected(name?: string | null) {
  return !!name && modelLabel(name) !== name;
}

type Receipt = Schema['MigrationVerificationSummary'];
const stages = {
  verified_dual: ['双核验通过', 'green'], pending: ['待执行', 'info'],
  incomplete: ['核验未完成', 'amber'], unknown: ['历史记录未知', 'neutral'],
} as const;

export function ModelRecord({generate,verify,receipt}: {generate?:string|null;verify?:string|null;receipt?:Receipt|null}) {
  if (!receipt) return <p className="text-xs text-[var(--sub)]">
    {(generate || verify) && `计划配置 · 推理 ${generate ? modelLabel(generate) : '未知'} / 核对 ${verify ? modelLabel(verify) : '未知'} · `}
    历史记录未知
  </p>;
  const reasons = receipt.auto_approval_blockers ?? [];
  const unknown = receipt.stage1_status === 'unknown' || receipt.stage2_status === 'unknown';
  const eligible = reasons.length ? false : unknown ? null : receipt.auto_approval_eligible;
  const slots = [['推理',receipt.primary_model],['核验 1',receipt.verifier_1_model],['核验 2',receipt.verifier_2_model]];
  if (receipt.escalation_model) slots.push(['升级',receipt.escalation_model]);
  return <section aria-label="冻结核验回执" className="min-w-0 space-y-2 border-t border-[var(--line)] pt-2 text-[13px] tabular-nums [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center gap-2" aria-live="polite">
      <strong>冻结核验回执</strong>
      {[receipt.stage1_status,receipt.stage2_status].map((status,i)=>{
        const [label,tone] = stages[status] ?? stages.unknown;
        return <span key={i}>阶段 {i+1} <StatusBadge tone={tone}>{label}</StatusBadge></span>;
      })}
    </div>
    <p className="text-[var(--sub)]">协议 {operationText(receipt.protocol || '未知')} · 规则 {operationText(receipt.rules_version || '未知')}</p>
    <dl className="grid grid-cols-3 gap-2">
      {slots.map(([role,name])=><div key={role} className="min-w-0"><dt className="text-[var(--sub)]">{role}</dt><dd className="font-medium">{name ? modelLabel(name) : '未知'}</dd></div>)}
    </dl>
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
      {[[receipt.verifier_1_passed,receipt.verifier_1_total],[receipt.verifier_2_passed,receipt.verifier_2_total]].map(([passed,total],i)=>
        <span key={i} className="whitespace-nowrap">核验 {i+1}: {passed == null || total == null || (unknown && !total) ? '未知' : `${passed}/${total}`}</span>)}
      <StatusBadge tone={eligible == null ? 'neutral' : eligible ? 'green' : 'amber'}>
        {eligible == null ? '自动审批资格未知' : eligible ? '符合自动审批条件' : '暂不符合自动审批条件'}
      </StatusBadge>
    </div>
    {!!reasons.length && <ul aria-label="自动审批阻断原因" className="list-inside list-disc text-[var(--warning)]">
      {reasons.map((reason,i)=><li key={i}>{operationText(reason)}</li>)}
    </ul>}
  </section>;
}

export function ModelPolicy() {
  return <p className="text-xs leading-relaxed text-[var(--muted)]">后台只用平台凭据，不使用个人密钥。推理模型提取定义和依据。另需两个不同的核对模型，分别盲读原文、核查遗漏与冲突。三个模型须互不相同，两个核对模型均须通过。</p>;
}

function savedSlots(config:Draft):Draft {
  return {
    default_distill_model:(config.default_distill_model ?? '').trim(),
    default_verify_model:(config.default_verify_model ?? '').trim(),
    secondary_verify_model:(config.secondary_verify_model ?? '').trim(),
  };
}

function cleanDraft(next:SlotDraft, config:PlatformSkConfigData):SlotDraft {
  const saved=savedSlots(config);
  const cleaned:SlotDraft={};
  for(const key of ['default_distill_model','default_verify_model','secondary_verify_model'] as const) {
    if(key in next && next[key]!==saved[key]) cleaned[key]=next[key];
  }
  return cleaned;
}

// Kept in the workspace so history and baseline selection do not unmount the draft.
export function usePlatformModels(access:Access, admin:boolean, invalidate:()=>void) {
  const {request,busy,error,conflict}=useMigration(access);
  const [config,setConfig]=useState<PlatformSkConfigData>();
  const [draft,setDraft]=useState<SlotDraft>({});
  const [saved,setSaved]=useState(false);
  const dirty=Object.keys(draft).length>0;
  const effective=config?{...savedSlots(config),...draft}:undefined;
  const issues=config && effective?migrationModelIssues({...config,...effective},dirty):[];
  const invalid=!!effective && dirty && !!modelSlotError(effective);
  useUnsavedChanges(dirty);
  async function load() {
    if(!admin || busy) return;
    invalidate();
    setSaved(false);
    const data=await request(fetchPlatformSkConfig);
    if(data){
      invalidate();
      setConfig(data);
      setDraft(prev=>cleanDraft(prev,data));
    }
  }
  useEffect(()=>{if(admin) void load();},[admin]);
  async function save() {
    if(!admin || !config || !effective || busy || !dirty || conflict || invalid) return;
    invalidate();
    const data=await request(signal=>updatePlatformSkConfig({
      expected_version:config.version,secret_action:'keep',base_url:config.base_url,
      ...savedSlots(effective),
    },signal));
    if(data){
      invalidate();
      setConfig(data);
      setDraft({});
      setSaved(true);
    }
  }
  function editSlot(key:SlotKey, value:string) {
    if(!config || busy) return;
    invalidate();
    setSaved(false);
    setDraft(prev=>cleanDraft({...prev,[key]:value},config));
  }
  function reset() {
    if(!config || busy) return;
    invalidate();
    setSaved(false);
    setDraft({});
  }
  function displayValue(key:SlotKey) {
    if(!config) return '';
    if(key in draft) return draft[key] ?? '';
    const current=savedSlots(config)[key] ?? '';
    return isProtected(current) ? '' : current;
  }
  function protectedSlot(key:SlotKey) {
    return !!config && !(key in draft) && isProtected(savedSlots(config)[key]);
  }
  return {config,values:effective,dirty,invalid,issues,editSlot,reset,displayValue,protectedSlot,load,save,busy,error,conflict,saved,
    blocked:admin && (!config || dirty || !!error || issues.length>0)};
}

export function PlatformModels({models,disabled,editingScope=false}:{models:ReturnType<typeof usePlatformModels>;disabled:boolean;editingScope?:boolean}) {
  const {config,values,dirty,issues,editSlot,reset,displayValue,protectedSlot,load,save,busy,error,conflict,saved}=models;
  const policy=config?.verification_policy;
  return <fieldset disabled={disabled || busy} className="min-w-0 space-y-2 rounded-xl border border-[var(--line)] p-3">
    <legend>当前平台配置 · 修改影响所有项目</legend>
    {config && values && <>
      <ModelReadiness config={{...config,...values}} dirty={dirty}/>
      <p>版本 {config.version} · 推理 {config.default_distill_model ? modelLabel(config.default_distill_model) : '未配置'} · 核对 {config.default_verify_model ? modelLabel(config.default_verify_model) : '未配置'}
        {' · 核对 2 '}{config.secondary_verify_model ? modelLabel(config.secondary_verify_model) : '未配置'}</p>
      {policy && <p>独立核验模型 {policy.independent_verifier_count} 个 · 需 2 个全部通过</p>}
      {issues.length>0 && <Notice tone="danger">暂不能迁移 · {issues.join('、')}。可在下方保存模型，或前往
        <a className="underline" href="/governance?tab=platform#platform-models" target="_blank" rel="noopener noreferrer">平台配置（新窗口）</a>
        核对凭据和预算。修改后请重新读取平台配置。</Notice>}
      {dirty && <p>以下为未保存的模型草稿，请与上方平台配置核对。</p>}
      <div className="grid grid-cols-3 gap-2">
        <label>推理模型<input className="wb-field min-h-9 py-2" maxLength={128} value={displayValue('default_distill_model')}
          placeholder={protectedSlot('default_distill_model') ? '保留当前模型（受保护）' : undefined}
          onChange={e=>editSlot('default_distill_model',e.target.value)}/></label>
        <label>核对模型<input className="wb-field min-h-9 py-2" maxLength={128} value={displayValue('default_verify_model')}
          placeholder={protectedSlot('default_verify_model') ? '保留当前模型（受保护）' : undefined}
          onChange={e=>editSlot('default_verify_model',e.target.value)}/></label>
        <label>核对模型 2<input className="wb-field min-h-9 py-2" maxLength={128} value={displayValue('secondary_verify_model')}
          placeholder={protectedSlot('secondary_verify_model') ? '保留当前模型（受保护）' : undefined}
          onChange={e=>editSlot('secondary_verify_model',e.target.value)}/></label>
      </div>
      <Button variant={editingScope && dirty && !conflict && !models.invalid?'primary':'secondary'} disabled={!dirty || conflict || models.invalid} onClick={()=>void save()}>保存平台模型</Button>
      {dirty && <Button onClick={reset}>撤销模型修改</Button>}
    </>}
    <Button onClick={()=>void load()}>重新读取平台配置</Button>
    {busy && <Notice>正在核对平台配置…</Notice>}
    {error && <Notice tone="danger">{conflict?'平台配置版本已变化，请重新读取后核对。':'无法确认平台配置，请重新读取后核对。'}</Notice>}
    {saved && <Notice>平台模型已更新，已保留选择。{issues.length ? '请补全配置后再预览。' : '请重新预览。'}</Notice>}
  </fieldset>;
}
