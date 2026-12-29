import { Link } from 'react-router-dom';
import type { BuildPage } from '../lib/buildsApi';
import { buildWorkbenchPath } from '../lib/routes';
import { StatusBadge } from './ui/StatusBadge';
import { TableContainer } from './ui/TableContainer';

interface Props {
  history: BuildPage;
  projectId: string;
  warehouse: boolean;
  canReview: boolean;
  canAlign: boolean;
}

function identity(zone: 'B' | 'C', version?: string | null) {
  if (version === 'empty_tree') return '空版本';
  if (!version) return zone === 'B' ? '暂无有效交付' : '暂无提交';
  const label = /^[0-9a-f]{32,64}$/i.test(version) ? version.slice(0, 12) + '…' + version.slice(-4) : version;
  return <code className="text-xs" aria-label={version} title={version}>{label}</code>;
}

export function BuildSources({ history, projectId, warehouse, canReview, canAlign }: Props) {
  const live = history.current;
  const link = 'font-medium text-[var(--accent)] underline underline-offset-4';
  const zones = warehouse ? ['B', 'C'] as const : ['C'] as const;
  return <div className="space-y-2">
    <TableContainer aria-label="发布来源">
      <table className="w-full table-fixed" aria-label="线上检索与最新来源">
        <thead><tr>
          <th scope="col" className="w-[15%]">知识来源</th>
          <th scope="col">线上检索</th>
          <th scope="col">最新来源</th>
          <th scope="col" className="w-[25%]">线上索引</th>
          <th scope="col" className="w-32">版本核对</th>
        </tr></thead>
        <tbody>{zones.map(zone => {
          const b = zone === 'B';
          const pinned = b ? live?.b_version : live?.c_commit;
          const latest = b ? history.latest_b_version : history.latest_c_commit;
          const counts = live?.index_zones?.find(item => item.zone === zone);
          const same = pinned === latest;
          const equivalent = b && history.b_index_equivalent;
          return <tr key={zone}>
            <th scope="row">{b ? 'B 区 · 数仓' : 'C 区 · 语义'}</th>
            <td>{live ? identity(zone, pinned) : '尚未发布'}</td>
            <td>{identity(zone, latest)}</td>
            <td className="text-xs tabular-nums">{!live ? '—' : !live.index_zones ? '未记录'
              : <>{counts?.graph_count ?? 0} 个节点 · {counts?.chunk_count ?? 0} 个分块</>}</td>
            <td>{!live || !latest ? <StatusBadge tone="neutral">{live ? '待核对' : '未发布'}</StatusBadge>
              : same || equivalent ? <StatusBadge tone="green" dot>{same ? '版本一致' : '内容一致'}</StatusBadge>
                : <StatusBadge tone="amber" dot>{b ? '批次不同' : '提交不同'}</StatusBadge>}</td>
          </tr>;
        })}</tbody>
      </table>
    </TableContainer>
    <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs">
      <span className="mr-auto text-[var(--sub)]">{warehouse
        ? '新会话检索线上发布，SQL 按最新交付的 B 区核对表和列。' : '新会话从线上发布检索，已提交的变更需发布后生效。'}</span>
      {warehouse && <Link className={link} to={buildWorkbenchPath({ projectId, view: 'builds', subView: 'dtb-pull' })}>查看拉取与交付</Link>}
      {canReview && <Link className={link} to={buildWorkbenchPath({ projectId, view: 'distillation', subView: 'all' })}>查看知识提案</Link>}
      {warehouse && canAlign && <Link className={link} to={buildWorkbenchPath({ projectId, view: 'distillation', subView: 'alignment' })}>前往 B-C 对齐工作台</Link>}
    </div>
  </div>;
}
