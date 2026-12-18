import {useEffect, useState} from 'react';
import {fetchPlatformSkConfig, updatePlatformSkConfig, type PlatformSkConfigData} from '../lib/operationsApi';
import {field, useMigration, type Access} from './useMigration';
import {useUnsavedChanges} from './UnsavedChanges';

export function ModelRecord({generate,verify}:{generate?:string|null;verify?:string|null}) {
  return <p className="text-xs text-[var(--muted)]">
    {generate || verify ? `计划配置 · 推理 ${generate || '未知'} / 核对 ${verify || '未知'}` : '启动时配置 · 未知'}　实际调用 · 未知
  </p>;
}

export function ModelPolicy() {
  return <p className="text-xs leading-relaxed text-[var(--muted)]">后台只用平台凭据，不使用个人密钥。推理模型提取定义和依据，核对模型对照原文查漏，留空时沿用推理模型。推理模型留空时仅单篇核验回退到 qwen-plus。跨篇合成必须配置平台推理模型和两步所需预算。</p>;
}

function blockers(config:PlatformSkConfigData) {
  const model=config.default_distill_model;
  const verify=config.default_verify_model || model;
  const issues=[];
  if(!config.bound) issues.push('未绑定平台凭据');
  if(!config.base_url) issues.push('未配置平台网关');
  if(!model) issues.push('未配置推理模型');
  for(const name of new Set([model,verify])) {
    if(name && !config.model_budgets?.some(b=>b.model===name && b.input_limit>0))
      issues.push(`${name===model?'推理':'核对'}模型缺少可用预算`);
  }
  return issues;
}

type Draft = Pick<PlatformSkConfigData,'default_distill_model'|'default_verify_model'>;

// Kept in the workspace so history and baseline selection do not unmount the draft.
export function usePlatformModels(access:Access, admin:boolean, invalidate:()=>void) {
  const {request,busy,error,conflict}=useMigration(access);
  const [config,setConfig]=useState<PlatformSkConfigData>();
  const [draft,setDraft]=useState<Draft>();
  const [saved,setSaved]=useState(false);
  const issues=config?blockers(config):[];
  const dirty=!!draft;
  useUnsavedChanges(dirty);
  async function load() {
    if(!admin || busy) return;
    invalidate();
    setSaved(false);
    const data=await request(fetchPlatformSkConfig);
    if(data){
      invalidate();
      setConfig(data);
      if(draft && draft.default_distill_model===data.default_distill_model && draft.default_verify_model===data.default_verify_model) setDraft(undefined);
    }
  }
  useEffect(()=>{if(admin) void load();},[admin]);
  async function save() {
    if(!admin || !config || busy || !draft || conflict) return;
    invalidate();
    const data=await request(signal=>updatePlatformSkConfig({
      expected_version:config.version,secret_action:'keep',base_url:config.base_url,
      default_distill_model:draft.default_distill_model.trim(),default_verify_model:draft.default_verify_model.trim(),
    },signal));
    if(data){
      invalidate();
      setConfig(data);
      setDraft(undefined);
      setSaved(true);
    }
  }
  function edit(next:Draft) {
    if(!config || busy) return;
    invalidate();
    setSaved(false);
    setDraft(next.default_distill_model===config.default_distill_model && next.default_verify_model===config.default_verify_model ? undefined : next);
  }
  return {config,values:draft ?? config,dirty,issues,edit,load,save,busy,error,conflict,saved,
    blocked:admin && (!config || dirty || !!error || issues.length>0)};
}

export function PlatformModels({models,disabled}:{models:ReturnType<typeof usePlatformModels>;disabled:boolean}) {
  const {config,values,dirty,issues,edit,load,save,busy,error,conflict,saved}=models;
  return <fieldset disabled={disabled || busy} className="min-w-0 space-y-2 rounded-xl border border-[var(--line)] p-3">
    <legend>当前平台配置 · 修改影响所有项目</legend>
    {config && values && <>
      <p>版本 {config.version} · 推理 {config.default_distill_model || '未配置'} · 核对 {config.default_verify_model || '沿用推理模型'}
        {config.default_distill_model && (!config.default_verify_model || config.default_verify_model===config.default_distill_model) && '（两步使用同一模型）'}</p>
      {issues.length>0 && <p role="alert">跨篇合成受阻 · {issues.join('、')}。请在下方修改模型，凭据和预算请到平台设置核对。</p>}
      {dirty && <p>以下为未保存的模型草稿，请与上方平台配置核对。</p>}
      <div className="grid gap-2 md:grid-cols-2">
        <label>推理模型<input className={field+' block w-full'} maxLength={128} value={values.default_distill_model}
          onChange={e=>edit({default_distill_model:e.target.value,default_verify_model:values.default_verify_model})}/></label>
        <label>核对模型<input className={field+' block w-full'} maxLength={128} value={values.default_verify_model}
          onChange={e=>edit({default_distill_model:values.default_distill_model,default_verify_model:e.target.value})}/></label>
      </div>
      <button className={field} disabled={!dirty || conflict} onClick={()=>void save()}>保存平台模型</button>
      {dirty && <button className={field} onClick={()=>edit(config)}>撤销模型修改</button>}
    </>}
    <button className={field} onClick={()=>void load()}>重新读取平台配置</button>
    {busy && <p role="status">正在核对平台配置…</p>}
    {error && <p role="alert">{conflict?'平台配置版本已变化，请重新读取后核对。':'无法确认平台配置，请重新读取后核对。'}</p>}
    {saved && <p role="status">平台模型已更新，已保留选择，请重新预览。</p>}
  </fieldset>;
}
