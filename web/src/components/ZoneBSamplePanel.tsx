import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';
import { sampleZoneBTable, type SampleResult, type ZoneBTableDetailData } from '../lib/warehouseApi';

import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { TableContainer } from './ui/TableContainer';
import { Toolbar } from './ui/Toolbar';

const sampleErrors: Record<number, string> = {
  401: '登录已失效，请重新登录。',
  403: '当前身份无权取样，请核对项目和列权限。',
  409: '当前发布、批次或分区不可用，请刷新目录后核对。',
  412: '请从左下角头像进入个人设置，在「账号与凭据」绑定本人数仓取数凭据。',
  422: '无法取样，请核对所选列、映射及最新分区。',
};

interface Props {
  detail: ZoneBTableDetailData;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
}

export function ZoneBSamplePanel({ detail, onUnauthorized }: Props) {
  const guard = useRef(new RequestGenerationGuard());
  const [result, setResult] = useState<SampleResult | null>(null);
  const [limit, setLimit] = useState(5);
  const [columns, setColumns] = useState<string[]>([]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [denied, setDenied] = useState(false);

  useEffect(() => {
    const current = guard.current;
    return () => current.abort();
  }, []);

  async function sample() {
    if (pending || denied || limit > 20 || detail.query_policy !== 'queryable') return;
    const { generation, signal } = guard.current.next();
    setResult(null);
    setPending(true);
    setError('');
    const response = await sampleZoneBTable(detail.project_id, detail.table_fqn, {
      batch_id: detail.batch_id,
      limit,
      columns: columns.length ? columns : undefined,
    }, signal);
    if (!guard.current.isCurrent(generation)) return;
    setPending(false);
    const { httpStatus, data } = response;
    if (!response.ok || !data) {
      setError(sampleErrors[httpStatus] ?? '取样失败，请确认查询状态后再试。');
      if (httpStatus === 401 || httpStatus === 403) setDenied(true);
      if (httpStatus === 401) {
        onUnauthorized?.({ code: response.code, requestId: response.requestId, message: sampleErrors[401] });
      }
      return;
    }
    if (data.batch_id !== detail.batch_id || data.table_fqn !== detail.table_fqn) {
      setError(sampleErrors[409]);
      return;
    }
    if (data.rows.length > limit) {
      setError('实际返回行数超过取样上限，已丢弃结果。');
      return;
    }
    setResult(data);
  }

  return (
    <div className="space-y-4">
      <Panel title="当前登录用户（本人）" badge={<StatusBadge tone="info">仅本人可见</StatusBadge>}
        description="使用本人数仓凭据，只读当前发布的授权列，最多 20 行。样本不写入共享快照或索引。">
      <fieldset disabled={pending || denied} className="min-w-0 space-y-3">
        <details className="rounded-lg bg-[var(--rail)] px-3 py-2 text-[13px]">
          <summary className="cursor-pointer font-medium text-[var(--ink)]">
            选择列 · {columns.length ? `已选 ${columns.length} / 15` : '自动选取最多 15 列'}
          </summary>
          <div className="mt-2.5 grid max-h-44 gap-2 overflow-auto border-t border-[var(--line)] pt-2.5 sm:grid-cols-2">
            {detail.columns?.map(({ column_name: name }) => (
              <label key={name} className="flex items-center gap-2 break-all font-mono text-[12px]">
                <input type="checkbox" checked={columns.includes(name)}
                  disabled={columns.length >= 15 && !columns.includes(name)}
                  className="h-3.5 w-3.5 accent-[var(--primary)]"
                  onChange={event => {
                    setColumns(event.target.checked ? [...columns, name] : columns.filter(c => c !== name));
                    setResult(null);
                    setError('');
                  }} />
                {name}
              </label>
            ))}
          </div>
        </details>
        <Toolbar actions={<Button variant="primary" onClick={sample} loading={pending}>
          {pending ? '取样中…' : '开始取样'}
        </Button>}>
          <label className="inline-flex items-center gap-2 text-[var(--sub)]">
            <span>取样行数</span>
            <select className="wb-field min-h-9 w-auto text-[var(--ink)]"
              value={limit} onChange={event => {
                setLimit(Number(event.target.value));
                setResult(null);
                setError('');
              }}>
              {[5, 10, 20].map(n => <option key={n} value={n}>{n}</option>)}
            </select>
          </label>
        </Toolbar>
      </fieldset>
      </Panel>
      {error && <Notice tone="danger">{error}</Notice>}
      {result && (
        <Panel variant="section" title="个人取样结果" badge={
          <StatusBadge tone="neutral" role="status">实际返回 {result.rows.length} 行 · {result.columns.length} 列</StatusBadge>
        } className="space-y-3">
          <div className="space-y-1 text-[13px]">
            <p className="break-all text-[var(--sub)]">
              分区筛选 {Object.entries(result.partitions)
                .map(([key, value]) => `${key}=${value}`).join(' · ') || '无分区'} · 取样时间 {result.sampled_at}
            </p>
            <p className="break-all font-mono text-[12px] text-[var(--muted)]">
              发布 {result.release_id}
            </p>
          </div>
          {!result.rows.length && <Notice>本次取样未返回数据。</Notice>}
          <TableContainer stickyHeader aria-label="滚动查看取样数据" className="max-h-80">
            <table aria-label="个人取样结果" className="whitespace-pre font-mono">
              <thead>
                <tr>{result.columns.map(column => <th key={column} scope="col" className="px-3 py-2 font-medium">{column}</th>)}</tr>
              </thead>
              <tbody className="divide-y divide-[var(--line)]">
                {result.rows.map((row, i) => (
                  <tr key={i} className="hover:bg-[var(--tint2)]/60">
                    {row.map((cell, j) => (
                      <td key={j} className="px-3 py-2">{cell ?? <em className="text-[var(--muted)]">NULL</em>}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </TableContainer>
        </Panel>
      )}
    </div>
  );
}
