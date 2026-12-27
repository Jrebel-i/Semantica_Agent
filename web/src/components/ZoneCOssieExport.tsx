import { SelectField, TextField } from './ui/FormControls';
import { TableContainer } from './ui/TableContainer';
import { Button } from './ui/Button';
import { useId, useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiRequestOptions, type ApiResult } from '../lib/apiClient';
import { downloadOssie, previewOssie, type OssieReport, type OssieScope } from '../lib/semanticsApi';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView, type RequestViewState } from './RequestStateView';

interface ExportProps {
  disabled: boolean;
  projectId: string;
  onUnauthorized: ApiRequestOptions['onUnauthorized'];
}

type Preview = { kind: 'ready'; report: OssieReport; digest: string };
const scopes: Record<OssieScope, string> = {
  bundle: '整包', ontology: '本体', semantic: '语义模型', mapping: 'Mapping 及引用文件',
};


export function ZoneCOssieExport({ disabled, projectId, onUnauthorized }: ExportProps) {
  const guard = useRef(new RequestGenerationGuard()).current;
  const id = useId();
  const [state, setState] = useState<RequestViewState | Preview | { kind: 'editing' } | null>(null);
  const [scope, setScope] = useState<OssieScope>('bundle');
  const [release, setRelease] = useState('');
  useEffect(() => () => guard.abort(), [guard]);

  function close() {
    guard.abort();
    setState(null);
    setScope('bundle');
    setRelease('');
  }

  function fail({ kind, code, message, requestId }: ApiResult<unknown>) {
    if (kind === 'unauthorized') onUnauthorized?.({ code, message, requestId });
    setState(kind === 'forbidden' || kind === 'unauthorized'
      ? { kind, code, requestId }
      : { kind: 'error', code, message, requestId, onRetry: () => void preview() });
  }

  async function preview(requested = release.trim()) {
    const { signal, generation } = guard.next();
    setState({ kind: 'loading', label: '正在核对发布文件与权限…' });
    const result = await previewOssie(projectId, signal, scope, requested);
    if (!guard.isCurrent(generation)) return;
    if (!result.ok) return fail(result);
    const { data: report, archiveSha256: digest } = result;
    if (report?.project_id !== projectId || !report.release_id || (requested && report.release_id !== requested) ||
        report.export_scope !== scope || !digest || !/^[a-f0-9]{64}$/.test(digest) ||
        !Array.isArray(report.scope) || !Array.isArray(report.issues) || !Array.isArray(report.unattached_topics) ||
        !Array.isArray(report.files) || report.compatible !== (report.files.length > 0)) {
      setState({ kind: 'error', message: '预览与当前项目或发布版本不匹配', onRetry: () => void preview() });
      return;
    }
    setState({ kind: 'ready', report, digest });
  }

  async function download({ report, digest }: Preview) {
    const { signal, generation } = guard.next();
    setState({ kind: 'loading', label: '正在下载归档…' });
    // The server compares the pinned release with the active pointer inside the ZIP request.
    const result = await downloadOssie(projectId, report.release_id, signal, report.export_scope, digest, {
      activeOnly: true,
    });
    if (!guard.isCurrent(generation)) return;
    if (result.kind === 'unauthorized' || result.kind === 'forbidden') return fail(result);
    if (result.httpStatus === 409 && result.code === 'RELEASE_CHANGED') {
      setRelease('');
      setState({ kind: 'error', message: '生效发布已变更，请刷新并重新预览当前发布', onRetry: () => preview('') });
      return;
    }
    if (result.code === 'INVALID_RESPONSE') {
      setState({ kind: 'error', message: '下载文件与预览不一致，请重新预览', onRetry: () => void preview() });
      return;
    }
    if (!result.ok || !result.data) return fail(result);
    const link = document.createElement('a');
    link.href = URL.createObjectURL(result.data);
    link.download = `ossie-${projectId}-${report.release_id}-${scope}.zip`;
    link.click();
    URL.revokeObjectURL(link.href);
    close();
  }

  function edit() {
    guard.abort();
    setState({ kind: 'editing' });
  }

  return (
    <>
      <Button type="button" disabled={disabled} onClick={() => void preview()}
        size="sm">
        导出 Ossie
      </Button>
      <AccessibleModal open={!!state} onClose={close} title="导出 Ossie" maxWidthClass="max-w-2xl"
        description="仅导出指定的当前生效发布。ZIP 包含校验报告，不含 C 区知识专题正文、来源证据和待审草稿。">
        <form className="mb-4 flex flex-wrap items-end gap-2 text-[13px]" onSubmit={event => { event.preventDefault(); void preview(); }}>
          <div className="min-w-0 grow">
            <SelectField id={`${id}-scope`} label="导出范围" value={scope}
              onChange={event => { edit(); setScope(event.target.value as OssieScope); }}>
              {Object.entries(scopes).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </SelectField>
          </div>
          <div className="min-w-0 grow">
            <TextField id={`${id}-release`} label="发布 ID" value={release} maxLength={64}
              placeholder="留空使用当前发布" onValue={value => { edit(); setRelease(value); }} />
          </div>
          <Button type="submit" size="sm">预览</Button>
        </form>
        {state && state.kind !== 'ready' && state.kind !== 'editing' && <RequestStateView state={state} />}
        {state?.kind === 'ready' && <Report report={state.report} download={() => download(state)} />}
      </AccessibleModal>
    </>
  );
}

function Report({ report, download }: { report: OssieReport; download: () => void }) {
  return (
    <div className="space-y-4 break-words text-[13px]">
      <p>依赖范围 · {report.scope_description}</p>
      <p>映射依赖所引用的本体和语义模型。请对照文件清单和转换损失核查可移植范围。</p>
      <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1.5 [&_dt]:text-[var(--muted)] [&_dd]:break-all">
        <dt>项目</dt><dd>{report.project_id}</dd>
        <dt>固定发布</dt><dd>{report.release_id}</dd>
        <dt>C 区提交</dt><dd>{report.c_commit}</dd>
        <dt>B 区快照</dt><dd>{report.b_version}</dd>
        <dt>目录范围</dt><dd>{report.scope.join('、')}</dd>
        <dt>范围摘要</dt><dd>{report.scope_hash}</dd>
        <dt>目标版本</dt><dd>Ossie {report.target_version}</dd>
        <dt>校验器</dt><dd>{report.validator}</dd>
      </dl>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p>{report.concepts} 个概念 · {report.bindings} 个绑定 · {report.datasets} 个数据集 · {report.fields} 个字段 · {report.metrics} 个指标 · {report.relationships} 条关联</p>
        <Button type="button" onClick={download} variant="primary">
          {report.files.length ? '下载 ZIP' : '下载报告 ZIP'}
        </Button>
      </div>
      <h3 className="font-semibold">导出文件与 SHA-256（{report.files.length}）</h3>
      {!report.files.length && <p>所选范围没有可导出的文件，归档仅包含报告。</p>}
      {!!report.files.length && <TableContainer stickyHeader aria-label="导出文件校验清单" className="max-h-64">
        <table className="min-w-[32rem] table-fixed">
          <thead><tr><th scope="col">文件路径</th><th scope="col">SHA-256</th></tr></thead>
          <tbody>{report.files.map(file => <tr key={file.file_path} className="break-all align-top">
            <td>{file.file_path}</td><td><code>{file.sha256}</code></td>
          </tr>)}</tbody>
        </table>
      </TableContainer>}
      <h3 className="font-semibold">发布中的映射、指标及其他损失（{report.issues.length}）</h3>
      <ul className="max-h-52 space-y-2 overflow-y-auto">{report.issues.map(({ ref, reason }) => (
        <li key={`${ref}-${reason}`}><code className="break-all">{ref}</code><p className="text-[var(--muted)]">{reason}</p></li>
      ))}</ul>
      <h3 className="font-semibold">可见但未随附的专题（{report.unattached_topics.length}）</h3>
      <ul className="space-y-2 break-all">{report.unattached_topics.map(topic => (
        <li key={topic.ref}>{topic.display_name} · {topic.ref}<p className="text-[var(--muted)]">{topic.file_path}</p></li>
      ))}</ul>
    </div>
  );
}
