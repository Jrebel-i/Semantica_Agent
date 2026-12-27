import { Panel } from './ui/Panel';
import { Notice } from './ui/Notice';
import { Button } from './ui/Button';
import { useEffect, useState } from 'react';
import { fetchZoneCFiles, type BatchChange } from '../lib/semanticsApi';
import { fileFolder } from './semanticBrowser';
import type { Baselines } from './pendingMetrics';

type Props = {
  projectId: string;
  bases: Baselines;
  files: BatchChange[];
  autoRead: boolean;
  adopt: (latest: Baselines) => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
};


export function RevisionConflict({ projectId, bases, files, autoRead, adopt, onUnauthorized }: Props) {
  const [attempt, setAttempt] = useState(autoRead ? 1 : 0);
  const [latest, setLatest] = useState<Baselines>();
  const [error, setError] = useState('');
  useEffect(() => {
    if (!attempt) return;
    const controller = new AbortController();
    async function compare() {
      const next: Baselines = {};
      for (const path of Object.keys(bases)) {
        const res = await fetchZoneCFiles(
          projectId,
          { folder: fileFolder(path) ?? undefined, path },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        if (res.kind === 'unauthorized') onUnauthorized?.(res);
        const file = res.data?.selected_file;
        if (
          !res.ok ||
          !file?.commit_sha ||
          file.file_path !== path ||
          typeof file.yaml_content !== 'string' ||
          (file.project_id && file.project_id !== projectId)
        ) {
          setError(`无法读取最新基准 · ${path}，当前输入已保留。`);
          return;
        }
        next[path] = file;
      }
      setLatest(next);
    }
    void compare();
    return () => controller.abort();
  }, [attempt, projectId, bases, onUnauthorized]);
  const changed =
    latest && Object.keys(latest).filter((path) => latest[path].commit_sha !== bases[path].commit_sha);
  return (
    <Panel variant="subtle" title="核对草稿基准" className="space-y-3 [overflow-wrap:anywhere]"
      description="先读取当前文件并与草稿逐项比较。采用新基准会保留你的输入，请手动合并需要保留的更改，再重新预览校验。">
      <Button
        loading={!!attempt && !latest && !error}
        onClick={() => {
          setLatest(undefined);
          setError('');
          setAttempt((n) => n + 1);
        }}
      >
        读取最新基准并核对差异
      </Button>
      {error && <Notice tone="danger">{error}</Notice>}
      {latest &&
        changed &&
        (changed.length ? (
          <>
            <h4>基准冲突 · 请比较最新文件与人工输入</h4>
            {changed.map((path) => {
              const draft = files.find((f) => f.file_path === path);
              return (
                <section key={path} className="space-y-2">
                  <p>
                    {path} · {bases[path].commit_sha} → {latest[path].commit_sha}
                  </p>
                  <div className="grid gap-3 md:grid-cols-2">
                    <div className="min-w-0">
                      最新基准
                      <pre tabIndex={0} className="max-h-60 overflow-auto rounded-lg bg-[var(--rail)] p-3 text-[13px] leading-relaxed">{latest[path].yaml_content}</pre>
                    </div>
                    <div className="min-w-0">
                      我的输入
                      <pre tabIndex={0} className="max-h-60 overflow-auto rounded-lg bg-[var(--rail)] p-3 text-[13px] leading-relaxed">
                        {draft?.yaml_content ?? JSON.stringify(draft?.structured_doc, null, 2) ?? '删除'}
                      </pre>
                    </div>
                  </div>
                </section>
              );
            })}
            <Button variant="primary" onClick={() => adopt(latest)}>
              确认采用最新基准
            </Button>
          </>
        ) : (
          <p>文件基准未变化，请核对校验结果。</p>
        ))}
    </Panel>
  );
}
