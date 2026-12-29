import { useEffect, useRef, useState } from 'react';
import type { ApiResult } from '../../lib/apiClient';
import { listBuilds, startBuild } from '../../lib/buildsApi';
import type { DistillationProposalDetail, InboxRow } from '../../lib/distillationApi';
import { Button } from '../ui/Button';
import { Notice } from '../ui/Notice';

type Props = {
  detail: DistillationProposalDetail;
  problem?: InboxRow['delivery_problem'];
  busy: boolean;
  canCommit: boolean;
  canBuild: boolean;
  reconcile: () => void;
  resubmit: () => void;
  reopen?: () => void;
  refresh: () => void;
  denied: (result: ApiResult<unknown>) => void;
};

export function deliveryProblem(detail: DistillationProposalDetail, problem?: InboxRow['delivery_problem']): InboxRow['delivery_problem'] {
  const delivery = detail.delivery ?? detail.delivery_summary;
  const status = detail.commit_status;
  if (detail.status !== 'approved') return null;
  if (status === 'conflict') return 'conflict';
  if (delivery?.effective) return delivery.waiting_reason === 'group_needs_reconcile' ? 'needs_reconcile' : null;
  if (status === 'needs_reconcile' ||
      ['commit_reconcile_required', 'group_needs_reconcile'].includes(delivery?.waiting_reason ?? '') ||
      [delivery?.stage, delivery?.state].some(value => value?.toLowerCase() === 'needs_reconcile')) return 'needs_reconcile';
  if (status === 'failed' || delivery?.waiting_reason === 'commit_failed') return 'failed';
  if (status === 'build_failed' || delivery?.waiting_reason === 'build_failed' || delivery?.stage === 'build_failed' ||
      (delivery?.state === 'failed' && status === 'committed')) return 'build_failed';
  if (status === 'committed' || status === 'queued' || status === 'evidence_only') {
    return problem === 'build_failed' && !delivery ? 'build_failed' : null;
  }
  return problem ?? null;
}

export function DeliveryRecovery(props: Props) {
  const { detail, problem, busy, canCommit, reconcile, reopen, resubmit } = props;
  if (!problem) return null;
  if (problem === 'build_failed') return <BuildRetry key={detail.delivery?.job_id ?? detail.build_job_id} {...props} />;
  if (problem === 'conflict') return (
    <Notice tone="danger" action={canCommit && <Button disabled={busy || !reopen} onClick={reopen}>重开并重新审校</Button>}>
      基线冲突。请核对最新 C 区差异，重开修订并重新审批后再提交。
    </Notice>
  );
  return (
    <Notice
      tone="danger"
      action={
        canCommit && (problem === 'needs_reconcile' ? (
          <Button disabled={busy} onClick={reconcile}>对账恢复提交</Button>
        ) : (
          <Button disabled={busy} onClick={() => {
            if (window.confirm(`确认重新提交已审批的修订 rev ${detail.current_revision}？`)) resubmit();
          }}>重新提交审批版本</Button>
        ))
      }
    >
      提交异常。{canCommit ? '先核对 Git 提交记录，避免重复写入。' : '请联系有知识资产权限的维护者核对 Git 提交。'}
    </Notice>
  );
}

function BuildRetry({ detail, busy, canBuild, refresh, denied }: Props) {
  const project = detail.project_id;
  const job = detail.delivery?.job_id ?? detail.build_job_id;
  const [checking, setChecking] = useState(false);
  const [message, setMessage] = useState('');
  const [submitted, setSubmitted] = useState(false);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  async function retry() {
    if (checking || !canBuild || busy || submitted) return;
    if (!job) return setMessage('缺少失败任务编号，请核对构建记录。');
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    setChecking(true);
    try {
      let page = 1;
      let history = await listBuilds(project, page, signal);
      while (!signal.aborted && history.ok && history.data && !history.data.active_job_id &&
             page < history.data.total_pages && Array.isArray(history.data.items) && !history.data.items.some(item => item.job_id === job)) {
        history = await listBuilds(project, ++page, signal);
      }
      if (signal.aborted) return;
      if ([401, 403].includes(history.httpStatus)) return denied(history);
      const failed = history.data?.items?.find((item) => item.job_id === job);
      if (
        !history.ok ||
        history.data?.active_job_id ||
        failed?.status !== 'failed' ||
        (failed.mode !== 'full' && failed.mode !== 'incremental') ||
        (failed.mode === 'incremental' && !history.data?.current)
      ) {
        setMessage('无法确认当前可重试的失败任务，请核对构建记录。');
        return;
      }
      const mode = failed.mode === 'full' ? '全量' : '增量';
      if (!window.confirm(`将按当前来源和生效策略重新发起${mode}构建，确认重试？`)) return;
      const result = await startBuild(project, failed.mode, `重试发布构建 ${job}`, signal);
      if (signal.aborted) return;
      if ([401, 403].includes(result.httpStatus)) return denied(result);
      setSubmitted(true);
      setMessage(
        result.ok && result.data?.job_id
          ? `已受理构建 ${result.data.job_id}，请核对发布进度。`
          : `未确认重试结果，请先核对构建记录。${result.message} ${result.requestId ?? ''}`
      );
      refresh();
    } finally {
      if (!signal.aborted) setChecking(false);
    }
  }
  return (
    <Notice
      tone={submitted ? 'warning' : 'danger'}
      action={
        canBuild &&
        !submitted && (
          <Button disabled={checking || busy} onClick={retry}>
            重试发布构建
          </Button>
        )
      }
    >
      {message || (canBuild ? '发布构建失败，原发布继续生效。' : '发布构建失败，请联系有构建权限的维护者。')}
      {canBuild && (
        <a className="ml-2 underline" href={`/p/${encodeURIComponent(project)}/builds/pipeline`}>
          核对构建记录
        </a>
      )}
    </Notice>
  );
}
