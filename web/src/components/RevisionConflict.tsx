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

const button = 'rounded-lg border border-[var(--line)] px-3 py-2 text-sm disabled:opacity-50';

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
    <section className="space-y-3">
      <button
        className={button}
        disabled={!!attempt && !latest && !error}
        onClick={() => {
          setLatest(undefined);
          setError('');
          setAttempt((n) => n + 1);
        }}
      >
        读取最新基准并核对差异
      </button>
      {error && <p role="alert">{error}</p>}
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
                      <pre className="max-h-60 overflow-auto text-xs">{latest[path].yaml_content}</pre>
                    </div>
                    <div className="min-w-0">
                      我的输入
                      <pre className="max-h-60 overflow-auto text-xs">
                        {draft?.yaml_content ?? JSON.stringify(draft?.structured_doc, null, 2) ?? '删除'}
                      </pre>
                    </div>
                  </div>
                </section>
              );
            })}
            <button className={button} onClick={() => adopt(latest)}>
              确认采用最新基准
            </button>
          </>
        ) : (
          <p>文件基准未变化，请核对校验结果。</p>
        ))}
    </section>
  );
}
