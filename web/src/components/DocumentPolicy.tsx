import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import { changePolicy, previewPolicy, type PolicyChange, type PolicyPreview } from '../lib/buildsApi';
import { AccessibleModal } from './AccessibleModal';

const labels = { bootstrap: '冷启动', continuous: '持续治理', frozen: '冻结归档' };
const field = 'mt-1 block w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2';
const secondary = 'rounded-lg border border-[var(--line)] px-3 py-1.5 hover:bg-[var(--hover)] disabled:opacity-50';

export function policyLabel(mode: string | null | undefined, online: boolean | null | undefined) {
  if (!mode || !Object.hasOwn(labels, mode) || online == null) return '策略未记录';
  return `${labels[mode as PolicyChange['mode']]} · 在线召回${online ? '开启' : '关闭'}`;
}

interface FormProps {
  preview: PolicyPreview;
  busy: boolean;
  locked: boolean;
  onSubmit: (change: PolicyChange) => void;
}

function PolicyForm({ preview, busy, locked, onSubmit }: FormProps) {
  const [mode, setMode] = useState(preview.mode);
  const [online, setOnline] = useState(preview.online_recall);
  const [reason, setReason] = useState('');
  const [authorize, setAuthorize] = useState(false);
  const [reviews, setReviews] = useState<NonNullable<PolicyChange['reviews']>>({});
  const [regression, setRegression] = useState('');
  const [differences, setDifferences] = useState('');
  const unfreeze = preview.mode === 'frozen' && mode !== 'frozen';
  const changed = mode !== preview.mode || online !== preview.online_recall;
  const reviewed = preview.documents.every(doc => reviews[doc.version_id]) &&
    !preview.blockers.length && !!regression.trim() && differences === '0';
  const ready = changed && !locked && !busy && !preview.pending_mode && reason.trim() &&
    (!unfreeze || authorize) && (online || reviewed);

  function selectTarget(target: PolicyChange['mode'], recall: boolean) {
    setMode(target);
    setOnline(recall);
    setAuthorize(false);
    setReviews({});
    setRegression('');
    setDifferences('');
  }

  return (
    <form onSubmit={event => {
      event.preventDefault();
      if (ready) onSubmit({
        expected_release: preview.release_id, preview_sha256: preview.preview_sha256,
        mode, online_recall: online, reason: reason.trim(), authorize_unfreeze: unfreeze && authorize,
        reviews: online ? {} : reviews, regression: online ? '' : regression.trim(),
        regression_differences: online ? 0 : Number(differences),
      });
    }}>
      <fieldset disabled={busy || locked || !!preview.pending_mode} className="min-w-0 space-y-4">
        <div className="space-y-1 rounded-xl bg-[var(--rail)] p-3">
          <p className="font-semibold">当前 · {policyLabel(preview.mode, preview.online_recall)}</p>
          <p>发布版本 · {preview.release_id}</p>
          {preview.reason && <p>上次变更 · {preview.reason}</p>}
          {preview.regression && <p>上次回归 · {preview.regression}</p>}
          {preview.pending_mode && <p role="status">构建中 · {labels[preview.pending_mode]}，请等待发布后重新预览。</p>}
          {preview.pending_mode === 'frozen' && <p>冻结候选已提交，文档写入已暂停。</p>}
        </div>
        <div className="grid items-end gap-3 sm:grid-cols-2">
          <label>目标模式
            <select className={field} value={mode}
              onChange={event => selectTarget(event.target.value as PolicyChange['mode'], event.target.value === 'bootstrap')}>
              {Object.entries(labels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
          <div className="space-y-1">
            <p>项目建议 · {labels[preview.recommended]}</p>
            <label className="flex items-center gap-2">
              <input type="checkbox" disabled={mode !== 'continuous'} checked={online}
                onChange={event => selectTarget(mode, event.target.checked)} />开启在线召回
            </label>
          </div>
        </div>
        <p className="text-[var(--muted)]">目标写入 · {mode === 'frozen' ? '冻结' : '开放'} · 后台取证按原授权保留</p>
        {mode === 'bootstrap' && <p>开放文档写入与召回，优先采用 C 区已审口径。纯知识项目可长期保留 A 区。</p>}
        {mode === 'continuous' && <p>保留上传、迁移和重试。默认关闭在线召回，仍可按授权核验历史依据。</p>}
        {(mode === 'frozen' || unfreeze) && (
          <p>从提交冻结候选起暂停上传、更新、迁移和撤回。冻结不等于撤权，仍可按授权核验历史依据。解除冻结不会恢复已撤权限。</p>
        )}
        {unfreeze && <label className="flex items-center gap-2 font-semibold">
          <input type="checkbox" checked={authorize} onChange={event => setAuthorize(event.target.checked)} />
          我授权解除写入冻结，发布成功后恢复写入
        </label>}
        <section className="space-y-2">
          <h3 className="font-semibold">影响范围 · {preview.documents.length} 个文档版本 · 待审或待提交 {preview.pending_reviews} · 在途迁移 {preview.pending_tasks}</h3>
          {preview.blockers.length > 0 && <div className="text-amber-800 dark:text-amber-300">
            <p>关闭召回前须解决以下问题</p>
            <ul className="list-inside list-disc">{preview.blockers.map((issue, index) => <li key={index}>{issue}</li>)}</ul>
          </div>}
          {preview.documents.map(doc => (
            <div key={doc.version_id} className="space-y-1 rounded-lg border border-[var(--line)] p-3">
              <p className="font-medium">{doc.filename} · {doc.version_id}</p>
              <p>涉及术语 · {doc.terms.join('、') || '无'}</p>
              <p>C 区已审依据 · {doc.evidence_refs.join('、') || '无'}</p>
              {!online && <select className={field} aria-label={`核对 ${doc.filename} · ${doc.version_id}`}
                value={reviews[doc.version_id] ?? ''} onChange={event => {
                  const choice = event.target.value;
                  const next = { ...reviews };
                  if (choice === 'covered' || choice === 'background') next[doc.version_id] = choice;
                  else delete next[doc.version_id];
                  setReviews(next);
                }}>
                <option value="">待处理，仍有规则缺口或争议</option>
                <option value="covered" disabled={!doc.evidence_refs.length}>关键规则已由 C 区承接</option>
                <option value="background">仅为背景资料，无待迁移规则</option>
              </select>}
            </div>
          ))}
        </section>
        {!online && <div className="grid gap-3 sm:grid-cols-[1fr_9rem]">
          <label>人工金标回归记录
            <textarea className={field} maxLength={500} required placeholder="填写题集、核对范围和结论"
              value={regression} onChange={event => setRegression(event.target.value)} />
          </label>
          <label>回归差异数
            <input aria-label="回归差异数" className={field} type="number" min={0} step={1} required value={differences}
              onChange={event => setDifferences(event.target.value)} />
            <span className="text-[var(--muted)]">仅无差异时可提交</span>
          </label>
        </div>}
        <label className="block">变更理由
          <input className={field} required maxLength={200} value={reason} onChange={event => setReason(event.target.value)} />
        </label>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p>{changed ? `目标 · ${policyLabel(mode, online)}` : '请选择不同的模式或召回设置'}</p>
          <button disabled={!ready} className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50">
            {busy ? '正在提交…' : '提交候选构建'}
          </button>
        </div>
      </fieldset>
    </form>
  );
}

interface Props {
  projectId: string;
  locked: boolean;
  accessDenied: (result: ApiResult<unknown>) => boolean;
  onSubmitted: (jobId?: string) => void;
}

export function DocumentPolicy({ projectId, locked, accessDenied, onSubmitted }: Props) {
  const [open, setOpen] = useState(false);
  const [preview, setPreview] = useState<PolicyPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const guard = useRef(new RequestGenerationGuard());

  useEffect(() => {
    const requests = guard.current;
    return () => requests.abort();
  }, []);

  async function load() {
    setOpen(true);
    setPreview(null);
    setError('');
    const { generation, signal } = guard.current.next();
    const result = await previewPolicy(projectId, signal);
    if (!guard.current.isCurrent(generation) || accessDenied(result)) return;
    if (result.ok && result.data) setPreview(result.data);
    else setError(result.message || '预览不可用，请重试。');
  }

  async function submit(change: PolicyChange) {
    if (busy || locked) return;
    setBusy(true);
    const { generation, signal } = guard.current.next();
    const result = await changePolicy(projectId, change, signal);
    if (!guard.current.isCurrent(generation) || accessDenied(result)) return;
    setBusy(false);
    if (result.ok || result.httpStatus === 0 || result.httpStatus >= 500) {
      setOpen(false);
      onSubmitted(result.ok ? result.data?.job_id : undefined);
    } else {
      setPreview(null);
      setError(`${result.message}（${result.code}），请重新预览并核对。`);
    }
  }

  return (
    <>
      <button className={secondary} onClick={() => void load()}>A 区治理</button>
      <AccessibleModal open={open} title="A 区治理" maxWidthClass="max-w-3xl"
        description="变更将生成新候选。校验通过后整版生效，失败时保留当前版本。"
        onClose={() => { if (!busy) { guard.current.abort(); setOpen(false); } }}>
        {error && <p role="alert">{error}</p>}
        {!preview && !error && <p role="status">正在核对文档与发布版本…</p>}
        {preview && <PolicyForm preview={preview} busy={busy} locked={locked} onSubmit={submit} />}
        <button className={`mt-3 ${secondary}`} disabled={busy} onClick={() => void load()}>重新预览</button>
      </AccessibleModal>
    </>
  );
}
