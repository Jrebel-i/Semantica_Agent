import type { BuildItem, BuildPage } from '../lib/buildsApi';
import { Button } from './ui/Button';
import { StatusBadge } from './ui/StatusBadge';
import { TableContainer } from './ui/TableContainer';

const stages: Record<string, string> = {
  queued: '已排队', graph: '写入图索引', vectors: '写入向量索引',
  missing_index: '索引缺失，需重新构建', verify: '完整性校验', published: '已发布', failed: '构建失败',
};

export function BuildStage({ job }: { job: BuildItem }) {
  if (job.status === 'needs_reconcile') return <StatusBadge tone="amber" dot>已暂停 / 待核对</StatusBadge>;
  if (job.retry_pending) return <StatusBadge tone="amber" dot>向量服务暂不可用，等待重试</StatusBadge>;
  const failed = job.status === 'failed' || job.stage === 'missing_index';
  const published = job.status === 'succeeded' && job.stage === 'published';
  return <StatusBadge tone={failed ? 'danger' : published ? 'green' : 'info'} dot>
    {job.status === 'pending_dispatch' ? '等待调度' : stages[job.stage] ?? '等待状态更新'}
  </StatusBadge>;
}

interface Props {
  history: BuildPage;
  selected: BuildItem;
  locked: boolean;
  currentUnverified?: boolean;
  onSelect: (id: string) => void;
  onCompare: (release: string, trigger: HTMLButtonElement) => void;
}

export function BuildHistoryTable({ history, selected, locked, currentUnverified = false, onSelect, onCompare }: Props) {
  return <TableContainer aria-label="构建记录列表" stickyHeader className="max-h-[52dvh]">
    <table aria-label="构建记录" className="w-full table-fixed [overflow-wrap:anywhere] [&_:is(th,td)]:px-2 [&_:is(th,td)]:py-2 [&_.wb-chip]:max-w-full [&_.wb-chip]:whitespace-normal [&_.wb-chip]:px-1.5 [&_button]:focus-visible:ring-2">
      <thead><tr>
        <th scope="col">任务 / 方式</th>
        <th scope="col" className="w-[22%]">构建阶段</th>
        <th scope="col">发布号</th>
        <th scope="col" className="w-24">创建时间</th>
        <th scope="col" className="w-28">版本操作</th>
      </tr></thead>
      <tbody>{history.items.map(job => {
        const release = job.release_id;
        const isCurrentRelease = !!release && release === history.current?.release_id;
        const current = !currentUnverified && isCurrentRelease;
        const selectedRow = selected.job_id === job.job_id;
        const created = new Date(job.created_at);
        return <tr key={job.job_id} className={selectedRow ? 'bg-[var(--tint2)]' : undefined}>
          <th scope="row" className={selectedRow ? 'font-semibold text-[var(--accent)]' : 'font-medium'}>
            <span className="block font-mono text-xs">{job.job_id}</span>
            <span className="text-[var(--sub)]">{job.mode === 'full' ? '全量' : '增量'}</span>
          </th>
          <td><BuildStage job={job} /></td>
          <td><span className="block font-mono text-xs">{release ?? '尚未发布'}</span>{current && <StatusBadge tone="green">当前生效</StatusBadge>}</td>
          <td className="text-xs tabular-nums text-[var(--sub)]"><time dateTime={job.created_at}>
            {created.toLocaleDateString()}<br />{created.toLocaleTimeString()}
          </time></td>
          <td><div className="flex flex-col items-start gap-1">
            <Button size="sm" aria-label={`查看详情 · ${job.job_id}`} aria-pressed={selectedRow}
              aria-controls="build-detail" onClick={() => onSelect(job.job_id)}>详情</Button>
            {job.status === 'succeeded' && release && history.current?.release_id && !isCurrentRelease && (
              <Button size="sm" variant="danger" disabled={locked} onClick={event => onCompare(release, event.currentTarget)}>对比并回滚</Button>
            )}
          </div></td>
        </tr>;
      })}</tbody>
    </table>
  </TableContainer>;
}
