import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiRequestOptions, type ApiResult } from '../lib/apiClient';
import { downloadOssie, previewOssie, type OssieReport } from '../lib/semanticsApi';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView, type RequestViewState } from './RequestStateView';

interface ExportProps {
  disabled: boolean;
  projectId: string;
  onUnauthorized: ApiRequestOptions['onUnauthorized'];
}

export function ZoneCOssieExport({ disabled, projectId, onUnauthorized }: ExportProps) {
  const guard = useRef(new RequestGenerationGuard()).current;
  const [state, setState] = useState<RequestViewState | { kind: 'ready'; report: OssieReport } | null>(null);
  useEffect(() => () => guard.abort(), [guard]);

  function close() {
    guard.abort();
    setState(null);
  }

  function fail({ kind, code, message, requestId }: ApiResult<unknown>) {
    if (kind === 'unauthorized') onUnauthorized?.({ code, message, requestId });
    setState(kind === 'forbidden' || kind === 'unauthorized'
      ? { kind, code, requestId }
      : { kind: 'error', code, message, requestId, onRetry: preview });
  }

  async function preview() {
    const { signal, generation } = guard.next();
    setState({ kind: 'loading', label: '正在检查当前生效版本…' });
    const result = await previewOssie(projectId, signal);
    if (!guard.isCurrent(generation)) return;
    if (!result.ok) return fail(result);
    const report = result.data;
    if (report?.project_id !== projectId || !report.release_id || !Array.isArray(report.scope) || !Array.isArray(report.issues)) {
      setState({ kind: 'error', message: '预览与当前项目或发布版本不匹配', onRetry: preview });
      return;
    }
    setState({ kind: 'ready', report });
  }

  async function download(report: OssieReport) {
    const { signal, generation } = guard.next();
    setState({ kind: 'loading', label: '正在下载归档…' });
    const result = await downloadOssie(projectId, report.release_id, signal);
    if (!guard.isCurrent(generation)) return;
    if (!result.ok || !result.data) return fail(result);
    const link = document.createElement('a');
    link.href = URL.createObjectURL(result.data);
    link.download = `ossie-${projectId}-${report.release_id}.zip`;
    link.click();
    URL.revokeObjectURL(link.href);
    close();
  }

  const report = state?.kind === 'ready' ? state.report : null;
  return (
    <>
      <button type="button" disabled={disabled} onClick={preview}
        className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)] disabled:opacity-50">
        导出 Ossie
      </button>
      <AccessibleModal open={!!state} onClose={close} title="导出 Ossie"
        description="仅导出当前生效版本，不包含内部三层 YAML、待审草稿或个人样本。">
        {state && state.kind !== 'ready' && <RequestStateView state={state} />}
        {report && (
          <div className="space-y-4 break-words text-[13px]">
            <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1.5 [&_dt]:text-[var(--muted)] [&_dd]:break-all">
              <dt>项目</dt><dd>{report.project_id}</dd>
              <dt>生效版本</dt><dd>{report.release_id}</dd>
              <dt>C 区提交</dt><dd>{report.c_commit}</dd>
              <dt>B 区快照</dt><dd>{report.b_version}</dd>
              <dt>目录范围</dt><dd>{report.scope.join("、")}</dd>
              <dt>范围摘要</dt><dd>{report.scope_hash}</dd>
              <dt>目标版本</dt><dd>Ossie {report.target_version}</dd>
              <dt>校验器</dt><dd>{report.validator}</dd>
            </dl>
            {report.datasets === 0 && <p>没有可导出的数据集，归档仅包含转换报告。</p>}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p>{report.datasets} 个数据集 · {report.fields} 个字段 · {report.metrics} 个指标 · {report.relationships} 条关系</p>
              <button type="button" disabled={!report.compatible && report.datasets !== 0} onClick={() => download(report)}
                className="rounded-[9px] bg-[var(--primary)] px-3.5 py-1.5 font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-50">
                {report.datasets === 0 ? '下载报告 ZIP' : report.compatible ? '下载 ZIP' : '校验未通过，无法下载'}
              </button>
            </div>
            <section className="border-t border-[var(--line)] pt-3">
              <h3 className="font-semibold">无法无损表示的内容（{report.issues.length}）</h3>
              <ul className="mt-2 max-h-32 space-y-2 overflow-y-auto sm:max-h-52">
                {report.issues.map(({ ref, reason }, index) => (
                  <li key={index}>
                    <code className="break-all">{ref}</code>
                    <p className="text-[var(--muted)]">{reason}</p>
                  </li>
                ))}
              </ul>
            </section>
          </div>
        )}
      </AccessibleModal>
    </>
  );
}
