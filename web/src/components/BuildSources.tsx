import { Copy } from 'lucide-react';
import { Link } from 'react-router-dom';
import type { BuildPage } from '../lib/buildsApi';
import { buildWorkbenchPath } from '../lib/routes';
import { StatusBadge } from './ui/StatusBadge';
import { TableContainer } from './ui/TableContainer';

type CopyValue = (label: string, value: string) => void;
interface Props {
  history: BuildPage;
  projectId: string;
  warehouse: boolean;
  canReview: boolean;
  canAlign: boolean;
  onCopy: CopyValue;
}

export function CopyButton({ label, value, onCopy }: { label: string; value: string; onCopy: CopyValue }) {
  return <button type="button" aria-label={`复制${label}`} onClick={() => onCopy(label, value)}
    className="inline-grid size-7 shrink-0 place-items-center rounded-md text-[var(--sub)] hover:bg-[var(--rail)] hover:text-[var(--accent)] focus-visible:ring-2 focus-visible:ring-[var(--accent)]">
    <Copy size={15} aria-hidden />
  </button>;
}

function comparison(history: BuildPage, zone: 'B' | 'C', pinned?: string | null, latest?: string | null) {
  if (!history.current) return '尚未发布';
  if (!latest || !pinned) return '待核对';
  if (pinned === latest) return zone === 'C' && history.latest_c_evidence_pending ? '证据待发布' : '版本一致';
  if (zone === 'C') return '提交不同';
  return history.b_index_equivalent ? '内容一致' : '批次不同';
}

export function BuildSources({ history, projectId, warehouse, canReview, canAlign, onCopy }: Props) {
  const live = history.current;
  const link = 'font-medium text-[var(--accent)] underline underline-offset-4 focus-visible:ring-2';
  const zones = warehouse ? ['B', 'C'] as const : ['C'] as const;
  const rows = zones.map(zone => {
    const pinned = zone === 'B' ? live?.b_version : live?.c_commit;
    const latest = zone === 'B' ? history.latest_b_version : history.latest_c_commit;
    const counts = live?.index_zones?.find(item => item.zone === zone);
    const result = comparison(history, zone, pinned, latest);
    const pending = result === '证据待发布' || result === '批次不同' || result === '提交不同';
    return { zone, pinned, latest, counts, result, pending };
  });
  const pendingZones = rows.filter(row => row.pending).map(row => `${row.zone} 区`);
  return <div className="min-w-0 space-y-2">
    <TableContainer aria-label="发布来源">
      <table className="w-full table-fixed" aria-label="线上检索与最新来源">
        <thead><tr>
          <th scope="col" className="w-32">知识来源</th>
          <th scope="col">线上检索</th>
          <th scope="col">最新来源</th>
          <th scope="col" className="w-[24%]">线上索引</th>
          <th scope="col" className="w-32">版本核对</th>
        </tr></thead>
        <tbody>{rows.map(({ zone, pinned, latest, counts, result, pending }) => <tr key={zone}>
          <th scope="row">{zone === 'B' ? 'B 区 · 数仓' : 'C 区 · 语义'}</th>
          {[pinned, latest].map((value, index) => <td key={index}>
            {!index && !live ? '尚未发布' : value === 'empty_tree' ? '空版本' : value ?
              <div className="flex min-w-0 items-center gap-1">
                <code className="min-w-0 text-xs [overflow-wrap:anywhere]">{value}</code>
                <CopyButton label={`${zone} 区${index ? '最新来源' : '线上版本'}`} value={value} onCopy={onCopy} />
              </div> : zone === 'B' ? '暂无有效交付' : '暂无提交'}
          </td>)}
          <td className="text-xs tabular-nums">{counts ? `${counts.graph_count} 个节点 · ${counts.chunk_count} 个分块` : '未记录'}</td>
          <td><StatusBadge tone={pending ? 'amber' : result === '版本一致' || result === '内容一致' ? 'green' : 'neutral'} dot>{result}</StatusBadge></td>
        </tr>)}</tbody>
      </table>
    </TableContainer>
    <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs">
      {pendingZones.length > 0 && <strong className="text-[var(--warning)]">{pendingZones.join('、')}来源待发布</strong>}
      <span className="mr-auto text-[var(--sub)]">{warehouse
        ? '新会话检索线上发布，SQL 按最新交付的 B 区核对表和列。' : '新会话从线上发布检索，已提交的变更需发布后生效。'}</span>
      {warehouse && <Link className={link} to={buildWorkbenchPath({ projectId, view: 'builds', subView: 'dtb-pull' })}>查看拉取与交付</Link>}
      {canReview && <Link className={link} to={buildWorkbenchPath({ projectId, view: 'distillation', subView: 'all' })}>查看知识提案</Link>}
      {warehouse && canAlign && <Link className={link} to={buildWorkbenchPath({ projectId, view: 'distillation', subView: 'alignment' })}>前往 B-C 对齐工作台</Link>}
    </div>
  </div>;
}
