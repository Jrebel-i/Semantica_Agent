import { useCallback, useEffect, useRef, useState } from 'react';
import type { ApiResult } from '../lib/apiClient';
import { fetchZoneCEntities, fetchZoneCFiles } from '../lib/semanticsApi';
import { allowed, fileFolder, type View } from './semanticBrowser';

type Denied = (info: { code: string; message: string; requestId: string | null }) => void;

// Never return the previous selection while a new query is being scheduled.
function useRead<T extends { project_id: string; items: { items: unknown[] } }>(
  project: string,
  enabled: boolean,
  read: (signal: AbortSignal) => Promise<ApiResult<T>>,
  onUnauthorized?: Denied,
) {
  const [revision, retry] = useState(0);
  const [result, setResult] = useState<{ read: typeof read; revision: number; response: ApiResult<T> }>();
  const unauthorized = useRef(onUnauthorized);
  useEffect(() => {
    unauthorized.current = onUnauthorized;
  }, [onUnauthorized]);
  useEffect(() => {
    if (!enabled) {
      setResult(undefined);
      return;
    }
    const controller = new AbortController();
    void read(controller.signal).then((response) => {
      if (controller.signal.aborted) return;
      if (response.kind === 'unauthorized') unauthorized.current?.(response);
      setResult({ read, revision, response });
    });
    return () => controller.abort();
  }, [enabled, read, revision]);
  const res = enabled && result?.read === read && result.revision === revision ? result.response : undefined;
  const data =
    res?.ok &&
    Array.isArray(res.data?.items?.items) &&
    (!res.data.project_id || res.data.project_id === project)
      ? res.data
      : undefined;
  const denied = res?.kind === 'forbidden' || res?.kind === 'unauthorized';
  const error =
    res && !data
      ? {
          denied,
          requestId: res.requestId,
          message: denied ? '无权浏览语义资产' : res.ok ? '目录响应不完整' : res.message || '读取失败',
        }
      : undefined;
  return { data, error, denied, loading: enabled && !res, reload: () => retry((n) => n + 1) };
}

export function useSemanticCatalog(
  project: string,
  view: View,
  knowledgeOnly: boolean,
  onUnauthorized?: Denied,
) {
  const { tab, ledger, entry, repository, page, search, binding, commit } = view;
  const browse = tab !== 'contract' && !ledger;
  const remote = entry.includes(':') && tab !== 'scenarios' ? entry : '';
  const query = useCallback(
    (signal: AbortSignal) =>
      fetchZoneCEntities(
        project,
        {
          page,
          pageSize: 8,
          search,
          bindingStatus: knowledgeOnly ? undefined : binding,
          entityRef: remote,
        },
        signal,
      ),
    [project, page, search, binding, knowledgeOnly, remote],
  );
  const entities = useRead(project, browse && (repository || !!remote), query, onUnauthorized);
  const selected = entities.data?.selected_entity;
  const entity = selected?.entity_ref === remote ? selected : undefined;
  const path = view.path || entity?.file_path || '';
  const folder = path ? fileFolder(path) : tab === 'scenarios' ? 'ontology' : tab;
  const canLoad = folder && allowed(folder, knowledgeOnly);
  const filesQuery = useCallback(
    (signal: AbortSignal) =>
      fetchZoneCFiles(
        project,
        {
          folder: folder || undefined,
          path,
          page,
          pageSize: 8,
          commitSha: tab === 'scenarios' ? undefined : commit,
        },
        signal,
      ),
    [project, folder, path, page, tab, commit],
  );
  const files = useRead(
    project,
    browse && !!canLoad && (!repository || !!path) && (!remote || !!path) && !entities.denied,
    filesQuery,
    onUnauthorized,
  );
  const file = path ? files.data?.selected_file : undefined;
  const mismatch =
    (remote && entities.data && (!entity || entity.file_path !== path)) ||
    (path &&
      files.data &&
      (!file || file.file_path !== path || (file.project_id && file.project_id !== project)));
  return {
    entities,
    files,
    entity,
    file: !mismatch && !entities.denied ? file : undefined,
    error:
      entities.error ||
      files.error ||
      (mismatch || !canLoad
        ? { message: '无法确认所选文件或条目，请返回重新选择。', requestId: null, denied: false }
        : undefined),
  };
}
