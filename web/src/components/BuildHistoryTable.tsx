import type { BuildItem, BuildPage } from '../lib/buildsApi';
import { Button } from './ui/Button';
import { StatusBadge } from './ui/StatusBadge';
import { TableContainer } from './ui/TableContainer';

const stages: Record<string, string> = {
  queued: '已排队', graph: '写入图索引', vectors: '写入向量索引',
  missing_index: '索引缺失，需重新构建', verify: '完整性校验', published: '已发布', failed: '构建失败',
};

export function BuildStage({ job }: { job: BuildItem }) {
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
  onCompare: (release: string) => void;
}

export function BuildHistoryTable({ history, selected, locked, currentUnverified = false, onSelect, onCompare }: Props) {
  return <TableContainer aria-label="构建记录列表" stickyHeader className="max-h-[52dvh]">
    <table aria-label="构建记录" className="min-w-[960px] table-fixed">
      <thead><tr>
        <th scope="col" className="w-[20%]">任务 / 方式</th>
        <th scope="col" className="w-44">构建阶段</th>
        <th scope="col">发布号</th>
        <th scope="col">触发原因</th>
        <th scope="col" className="w-40">创建时间</th>
        <th scope="col" className="w-52">版本操作</th>
      </tr></thead>
      <tbody>{history.items.map(job => {
        const release = job.release_id;
        const isCurrentRelease = !!release && release === history.current?.release_id;
        const current = !currentUnverified && isCurrentRelease;
        return <tr key={job.job_id} className={selected === job ? 'bg-[var(--tint2)]' : undefined}>
          <th scope="row" className="font-medium">
            <span className="block font-mono">{job.job_id}</span>
            <span className="text-[var(--sub)]">{job.mode === 'full' ? '全量' : '增量'}</span>
          </th>
          <td><BuildStage job={job} /></td>
          <td>{current && <StatusBadge tone="green">当前生效</StatusBadge>}<span className="block font-mono">{release ?? '尚未发布'}</span></td>
          <td>{job.trigger_reason}</td>
          <td className="tabular-nums">{new Date(job.created_at).toLocaleString()}</td>
          <td><div className="flex flex-wrap items-center gap-1">
            <Button size="sm" aria-label={`查看详情 · ${job.job_id}`} aria-pressed={selected === job}
              aria-controls="build-detail" onClick={() => onSelect(job.job_id)}>详情</Button>
            {job.status === 'succeeded' && release && history.current?.release_id && !isCurrentRelease && (
              <Button size="sm" variant="danger" disabled={locked} onClick={() => onCompare(release)}>对比并回滚</Button>
            )}
          </div></td>
        </tr>;
      })}</tbody>
    </table>
  </TableContainer>;
}
