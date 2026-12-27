import { GitCompareArrows, History } from 'lucide-react';
import type { DistillationProposalDetail, DistillationRevisionDetail } from '../lib/distillationApi';
import { formatShortTime, labelOf } from '../lib/reviewLabels';

export function ReviewImpact({ activeView }: {
  activeView: DistillationProposalDetail | DistillationRevisionDetail;
}) {
  const impact = activeView.impact_summary ?? {};
  const reverseDeps = Array.isArray(impact.reverse_dependencies)
    ? (impact.reverse_dependencies as Array<Record<string, unknown>>)
    : [];
  const uneditedFiles = Array.isArray(impact.unedited_checked_files)
    ? (impact.unedited_checked_files as string[])
    : [];
  const fieldPairs = activeView.field_pairs ?? [];

  return (
    <div data-testid="review-tab-panel-impact" className="space-y-4 text-sm leading-relaxed">
      {reverseDeps.length > 0 && (
        <div data-testid="distill-reverse-deps" className="space-y-1.5">
          <h4 className="text-base font-semibold">反向引用影响清单 ({reverseDeps.length} 项)</h4>
          <div className="overflow-x-auto rounded-lg border border-[var(--line)] bg-[var(--sheet)]">
            <table className="w-full text-left text-[12px]">
              <thead className="border-b border-[var(--line)] text-[var(--muted)]">
                <tr>
                  <th className="px-2.5 py-1.5">变更来源</th>
                  <th className="px-2.5 py-1.5">受影响下游</th>
                  <th className="px-2.5 py-1.5">所在文件</th>
                  <th className="px-2.5 py-1.5">关系</th>
                </tr>
              </thead>
              <tbody>
                {reverseDeps.map((dep, idx) => (
                  <tr key={idx} className="border-t border-[var(--line)] font-mono">
                    <td className="px-2.5 py-1.5">{String(dep.source_ref ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(dep.dependent_ref ?? dep.ref ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(dep.dependent_file_path ?? dep.file_path ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(dep.relationship ?? dep.relation ?? '')}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {uneditedFiles.length > 0 && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3">
          <span className="text-[var(--muted)]">已同步重验的未改动下游文件：</span>
          <span className="font-mono">{uneditedFiles.join(', ')}</span>
        </div>
      )}

      {fieldPairs.length > 0 && (
        <div data-testid="distill-field-pairs" className="space-y-1.5">
          <div className="flex items-center gap-1.5 text-[12px] font-semibold">
            <GitCompareArrows className="h-3.5 w-3.5 text-[var(--accent)]" />
            <span>新旧字段对照</span>
          </div>
          <div className="overflow-x-auto rounded-lg border border-[var(--line)] bg-[var(--sheet)]">
            <table className="w-full text-left text-[12px]">
              <thead className="border-b border-[var(--line)] text-[var(--muted)]">
                <tr>
                  <th className="px-2.5 py-1.5">旧字段</th>
                  <th className="px-2.5 py-1.5">新字段</th>
                  <th className="px-2.5 py-1.5">目标资产</th>
                  <th className="px-2.5 py-1.5">状态</th>
                </tr>
              </thead>
              <tbody>
                {fieldPairs.map((fp, idx) => (
                  <tr key={idx} className="border-t border-[var(--line)] font-mono">
                    <td className="px-2.5 py-1.5">{String(fp.old_field ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(fp.new_field ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(fp.target_asset ?? '')}</td>
                    <td className="px-2.5 py-1.5">{labelOf({ matched: '已匹配', ambiguous: '待澄清' }, fp.status, String(fp.status ?? ''))}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

export function DecisionHistory({detail}: {detail: DistillationProposalDetail}) {
  return <div className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3" data-testid="distill-history">
        <div className="mb-1.5 flex items-center gap-1.5 font-semibold">
          <History className="h-3.5 w-3.5 text-[var(--accent)]" />
          <span>
            审校决策台账 ({detail.revisions.length} 版本 / {detail.decisions.length} 决策)
          </span>
        </div>
        <div className="space-y-3 text-[13px] text-[var(--sub)]">
          {detail.decisions.length === 0 ? <p>尚无批准、驳回或重开记录。</p> : detail.decisions.map(dec => (
            <div key={dec.decision_id} className="border-l-2 border-[var(--line)] pl-3">
              <div className="flex flex-wrap items-center gap-2">
                <strong className="text-[var(--ink)]">{labelOf({ approve: '批准', reject: '驳回', reopen: '重开' }, dec.action, '其他操作')}</strong>
                <span>第 {dec.revision} 次修订 · {dec.reviewer_username}</span>
                <time dateTime={dec.created_at}>{formatShortTime(dec.created_at)}</time>
              </div>
              {dec.comment && <p className="mt-1 whitespace-pre-wrap text-[var(--ink)]">{dec.comment}</p>}
            </div>
          ))}
        </div>
      </div>;
}
