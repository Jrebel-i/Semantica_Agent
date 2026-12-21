import { ArrowLeft, BookOpen, ChevronRight, Ellipsis, FileCode2, FileText, Plus, Search, SlidersHorizontal } from 'lucide-react';
import { PageHeader } from './ui/PageHeader';
import { type ReactNode, useId, useLayoutEffect, useRef, useState } from 'react';
import { ScenarioEditor } from './ScenarioEditor';
import { useSearchParams } from 'react-router-dom';
import type { ProjectItem } from '../lib/projectsApi';
import { MappingLedgerPanel, mappingStatuses } from './MappingLedgerPanel';
import { NativeEditor, PublishedModels } from './NativeModels';
import { OssieContractPanel } from './OssieContractPanel';
import { ScenarioPanel } from './ScenarioPanel';
import { SemanticFile, action, filename, title } from './SemanticFile';
import { ZoneCOssieExport } from './ZoneCOssieExport';
import {
  allowed,
  back,
  descend,
  fileFolder,
  groupPaths,
  initialView,
  labels,
  type History,
  type Tab,
  type View,
} from './semanticBrowser';
import { useSemanticCatalog } from './useSemanticCatalog';

type Props = {
  project: ProjectItem;
  storageDetail?: ReactNode;
  initialSubView?: string | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
};

export function ZoneCSemanticsPanel(props: Props) {
  const { project_id, type, status } = props.project;
  return (
    <ProjectSemantics key={JSON.stringify([project_id, type, status, props.initialSubView])} {...props} />
  );
}

function scrollers(element: HTMLElement | null) {
  const nodes: HTMLElement[] = [];
  for (let node = element; node; node = node.parentElement) nodes.push(node);
  return nodes;
}

function ProjectSemantics({ storageDetail, project, initialSubView, onUnauthorized }: Props) {
  const projectId = project.project_id;
  const knowledgeOnly = project.type === 'knowledge_only';
  const archived = project.status === 'archived';
  const [params, setParams] = useSearchParams();
  const route = params.toString();
  const lastRoute = useRef(route);
  const [history, setHistory] = useState<History & { implicit?: boolean }>(() => ({
    current: initialView(params, knowledgeOnly, initialSubView),
    stack: [],
  }));
  const [names, setNames] = useState<Record<string, string>>({});
  const [more, setMore] = useState(false);
  const [filterOpen, setFilterOpen] = useState(false);
  const [published, setPublished] = useState(false);
  const [editor, setEditor] = useState<'new' | 'file'>();
  const panelId = useId();
  const [scenarioEdit, setScenarioEdit] = useState<{ scenario_ref: string }>();
  const scenes = useRef<HTMLDivElement>(null);
  const root = useRef<HTMLDivElement>(null);
  const index = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const view = history.current;
  const { tab, entry, ledger, repository, page } = view;
  const { files, entities, entity, file, error } = useSemanticCatalog(
    projectId,
    view,
    knowledgeOnly,
    onUnauthorized,
  );
  const selectedTab = tab === 'scenarios' ? 'ontology' : tab;
  const scenarioView =
    tab === 'scenarios' ? view : history.stack.find((frame) => frame.view.tab === 'scenarios')?.view;
  const detail = !!(view.path || entry);
  useLayoutEffect(() => {
    if (files.denied || entities.denied) {
      setNames({});
      setScenarioEdit(undefined);
      setEditor(undefined);
      setPublished(false);
    } else if (file?.validation?.valid && file.content_sha256) {
      setNames((current) => ({ ...current, [file.content_sha256]: title(file) }));
    }
  }, [file, files.denied, entities.denied]);
  const previous = history.stack.at(-1)?.view;
  const pages = (repository ? entities.data : files.data)?.items.total_pages ?? 1;
  const loading = files.loading || entities.loading;
  const common = { projectId, archived, onUnauthorized, onSaved: files.reload };

  useLayoutEffect(() => {
    if (lastRoute.current === route) return;
    lastRoute.current = route;
    setScenarioEdit(undefined);
    setHistory({ current: initialView(params, knowledgeOnly, initialSubView), stack: [] });
    setEditor(undefined);
    setMore(false);
  }, [route, params, knowledgeOnly, initialSubView]);

  function navigate(next: History) {
    const v = next.current;
    const query = new URLSearchParams(params);
    const fields = {
      tab: v.ledger ? 'mapping' : v.tab,
      page: String(v.page),
      path: v.path,
      entity_ref: v.entry.includes(':') ? v.entry : '',
      commit_sha: v.commit,
      batch_id: v.batch,
      a_snapshot_ref: v.snapshot,
    };
    for (const [key, value] of Object.entries(fields)) {
      if (value) query.set(key, value);
      else query.delete(key);
    }
    lastRoute.current = query.toString();
    setScenarioEdit(undefined);
    setHistory(next);
    setMore(false);
    if (route !== lastRoute.current) setParams(query, { replace: true });
  }
  function switchTab(tab: View['tab']) {
    setFilterOpen(false);
    navigate({ current: { ...initialView(new URLSearchParams(), knowledgeOnly), tab }, stack: [] });
    setPublished(false);
  }
  function filter(patch: Partial<View>) {
    navigate({ current: { ...view, page: 1, path: '', entry: '', ...patch }, stack: history.stack });
  }
  function visit(patch: Partial<View>, focus = '') {
    const fromList = !detail || index.current?.contains(document.activeElement);
    const pane = tab === 'scenarios' ? scenes.current : fromList ? index.current : content.current;
    const trigger = document.activeElement as HTMLElement | null;
    const key = focus || trigger?.dataset.location || trigger?.textContent || '';
    const next = descend(
      history,
      { ...view, ...patch },
      key,
      scrollers(pane).map((n) => n.scrollTop),
    );
    navigate(next);
  }
  function goBack() {
    if (previous) navigate(back(history));
    else if (entry && !ledger && file) filter({ path: file.file_path, page });
    else if (detail && !ledger) {
      const offsets = scrollers(index.current).map(node => node.scrollTop);
      navigate({ current: { ...view, path: '', entry: '' }, stack: [], restore: { focus: view.path, offsets } });
    } else switchTab(tab);
  }
  const restore = history.restore;
  useLayoutEffect(() => {
    if (loading || error) return;
    const pane = tab === 'scenarios' ? scenes.current : detail || ledger ? content.current : index.current;
    if (restore && pane) {
      scrollers(pane).forEach((node, i) => {
        node.scrollTop = restore.offsets[i] ?? 0;
      });
      const trigger = Array.from(pane.querySelectorAll<HTMLElement>('button')).find(
        (el) => el.dataset.location === restore.focus || el.textContent === restore.focus,
      );
      const group = trigger?.closest('details');
      if (group) group.open = true;
      (trigger ?? pane).focus({ preventScroll: true });
    } else if (detail && pane && !history.implicit) {
      pane.scrollTop = 0;
      pane.focus();
    }
  }, [tab, detail, ledger, loading, error, restore, entry, view.path, history.implicit]);
  const backLabel =
    previous?.tab === 'scenarios'
      ? '返回场景'
      : previous?.entry
        ? '返回上一级'
        : previous?.path || (!previous && entry && !ledger)
          ? '返回文件内容'
          : previous?.repository
            ? '返回搜索结果'
            : '返回文件列表';
  const mobileOnlyBack = backLabel === '返回文件列表';
  const backButton = (
    <button
      type="button"
      className={
        'inline-flex items-center gap-1.5 text-[13px] font-medium text-[var(--accent)] hover:underline ' +
        (mobileOnlyBack ? 'min-[721px]:hidden' : '')
      }
      data-testid="btn-zone-c-mobile-back"
      onClick={goBack}
    >
      <ArrowLeft size={15} />
      <span>{backLabel}</span>
    </button>
  );
  const openLedger = (ref = '') =>
    visit({
      tab: 'mappings',
      ledger: true,
      entry: ref,
      path: '',
      repository: false,
      commit: view.commit || (view.batch ? '' : entity?.tree_commit_sha || files.data?.current_head || ''),
      batch: view.batch || (view.commit ? '' : entity?.batch_id || ''),
    });
  const tabs = (Object.keys(labels) as Tab[]).filter((t) => allowed(t, knowledgeOnly));
  const showFilters = filterOpen || repository || !!view.binding;
  const folderFiles = files.data?.items.items.filter((f) => fileFolder(f.file_path) === tab);
  const exactModelFiles = view.modelName
    ? folderFiles?.filter(
        (f) => filename(f.file_path) === view.filter || names[f.content_sha256] === view.modelName,
      )
    : undefined;
  const modelFallback = Boolean(view.modelName && folderFiles?.length && !exactModelFiles?.length);
  const directory = view.modelName
    ? modelFallback
      ? folderFiles
      : exactModelFiles
    : folderFiles?.filter((f) =>
        filename(f.file_path)?.toLowerCase().includes(view.filter.trim().toLowerCase()),
      );
  const denied = files.denied || entities.denied;
  const firstPath = directory?.[0]?.file_path;
  // Keep implicit selection local. Restored lists and cross-model lookups own their navigation.
  useLayoutEffect(() => {
    if (typeof window !== 'undefined' && window.innerWidth <= 720) return;
    if (tab === 'contract' || tab === 'scenarios' || repository || ledger || detail || previous || restore ||
        loading || error || denied || !firstPath) return;
    setHistory(current => current === history
      ? { current: { ...view, path: firstPath }, stack: [], implicit: true }
      : current);
  }, [tab, repository, ledger, detail, previous, restore, loading, error, denied, firstPath, history, view]);
  const FileIcon = tab === 'knowledge' ? FileText : FileCode2;

  return (
    <div
      ref={root}
      data-testid="zone-c-semantics-panel"
      className="min-w-0 space-y-4 text-sm [overflow-wrap:anywhere]"
    >
      <PageHeader title="语义资产" actions={
        <div className="flex flex-wrap items-center gap-2">
          {tab !== 'contract' && tab !== 'scenarios' && !ledger && !denied && (
            <button
              disabled={archived}
              data-testid="btn-open-zone-c-editor"
              className="wb-btn wb-btn-primary order-last disabled:opacity-50"
              onClick={() => setEditor('new')}
            >
              <Plus size={16} />
              新建草稿
            </button>
          )}
          <div
            className="relative"
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                setMore(false);
                e.currentTarget.querySelector('button')?.focus();
              }
            }}
          >
            <button
              type="button"
              className="wb-icon-btn h-[35px] w-[35px] border border-[var(--line)] bg-[var(--sheet)]"
              aria-label="更多操作"
              aria-expanded={more}
              onClick={() => setMore(!more)}
            >
              <Ellipsis size={17} />
            </button>
            {more && (
              <div className="wb-session-popup absolute right-0 z-10 mt-2 grid w-64 max-w-[85vw] gap-1 rounded-[12px] border border-[var(--line)] bg-[var(--sheet)] p-1.5">
                <button
                  type="button"
                  className="flex w-full items-center gap-2 rounded-[7px] px-3 py-2 text-left text-[13px] text-[var(--ink)] hover:bg-[var(--tint2)] hover:text-[var(--accent)]"
                  onClick={() => switchTab('scenarios')}
                >
                  按场景浏览
                </button>
                {!knowledgeOnly && (
                  <>
                    <button
                      type="button"
                      className="flex w-full items-center gap-2 rounded-[7px] px-3 py-2 text-left text-[13px] text-[var(--ink)] hover:bg-[var(--tint2)] hover:text-[var(--accent)] disabled:opacity-50"
                      disabled={archived}
                      onClick={() => {
                        setPublished(!published);
                        setMore(false);
                      }}
                    >
                      核对发布
                    </button>
                    <div className="border-t border-[var(--line)] pt-1">
                      <ZoneCOssieExport
                        projectId={projectId}
                        disabled={archived}
                        onUnauthorized={onUnauthorized}
                      />
                    </div>
                  </>
                )}
                {storageDetail && (
                  <div className="border-t border-[var(--line)] px-2 pt-1.5 text-[12px] text-[var(--muted)]">
                    {storageDetail}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      } />
      {published && !knowledgeOnly && !denied && (
        <PublishedModels projectId={projectId} onUnauthorized={onUnauthorized} />
      )}
      <div
        role="tablist"
        aria-label="语义资产"
        className="flex gap-6 overflow-x-auto border-b border-[var(--line)] max-[720px]:justify-between max-[720px]:gap-1"
      >
        {tabs.map((t) => (
          <button
            key={t}
            role="tab"
            id={`${panelId}-tab-${t}`}
            aria-controls={`${panelId}-panel-${t}`}
            tabIndex={selectedTab === t ? 0 : -1}
            aria-selected={selectedTab === t}
            data-testid={`tab-zone-c-${t}`}
            onClick={() => switchTab(t)}
            onKeyDown={(e) => {
              const i = tabs.indexOf(t);
              const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
              if (next === undefined) return;
              e.preventDefault();
              const target = tabs[(next + tabs.length) % tabs.length];
              root.current?.querySelector<HTMLElement>(`[data-testid="tab-zone-c-${target}"]`)?.focus();
              switchTab(target);
            }}
            className={
              'inline-flex shrink-0 items-center gap-1.5 border-b-2 border-transparent px-0.5 py-2.5 text-[14px] text-[var(--sub)] transition-colors hover:text-[var(--accent)] aria-selected:border-[var(--accent)] aria-selected:font-semibold aria-selected:text-[var(--accent)] max-[720px]:text-[13px] ' +
              (t === 'contract' ? 'min-[721px]:ml-auto' : '')
            }
          >
            {t === 'contract' && <BookOpen size={15} className="max-[720px]:hidden" />}
            {labels[t]}
          </button>
        ))}
      </div>
      {tabs
        .filter((t) => t !== selectedTab)
        .map((t) => (
          <div
            key={t}
            hidden
            role="tabpanel"
            id={`${panelId}-panel-${t}`}
            aria-labelledby={`${panelId}-tab-${t}`}
          />
        ))}
      <div
        role="tabpanel"
        id={`${panelId}-panel-${selectedTab}`}
        aria-labelledby={`${panelId}-tab-${selectedTab}`}
        className="min-w-0 space-y-4"
      >
        {scenarioView && !denied && (
          <div hidden={tab !== 'scenarios'} ref={scenes} tabIndex={-1} className="space-y-4">
            <h3 className="text-xl font-semibold">按场景浏览</h3>
            <ScenarioPanel
              {...common}
              scenarioRef={scenarioView.entry || undefined}
              drafts={tab === 'scenarios' ? files.data?.drafts : undefined}
              warehouse={!knowledgeOnly}
              commit={scenarioView.commit || undefined}
              snapshot={scenarioView.snapshot || undefined}
              onMetric={(ref) =>
                visit({ tab: 'ontology', entry: ref, path: '', commit: '', snapshot: '' }, 'edit-scenario')
              }
            />
          </div>
        )}
        {tab === 'scenarios' && error && (
          <div role="alert" className="flex flex-wrap items-center gap-3">
            <span>{denied ? '无权浏览业务场景' : error.message}</span>
            {error.requestId && <code>request_id: {error.requestId}</code>}
            <button className={action} onClick={files.reload}>
              重试
            </button>
          </div>
        )}
        {tab === 'contract' ? (
          <OssieContractPanel />
        ) : tab === 'scenarios' ? null : ledger ? (
          <div ref={content} tabIndex={-1} className="space-y-3">
            {backButton}
            <MappingLedgerPanel
              {...common}
              key={JSON.stringify([view.commit, view.batch, entry])}
              commitSha={view.commit || null}
              batchId={view.batch || null}
              entityRef={entry || null}
            />
          </div>
        ) : (
          <>
            {!detail && previous && backButton}
            {tab === 'mappings' && !denied && (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] bg-[var(--tint2)] px-3.5 py-2 text-[12.5px]">
                <span className="text-[var(--sub)]">需要核对绑定状态、关联唯一性证明或反查物理变更影响？</span>
                <button
                  type="button"
                  className="inline-flex items-center gap-1 font-medium text-[var(--accent)] hover:underline"
                  onClick={() => openLedger()}
                >
                  <span>映射台账 · 绑定、关联证明与影响反查</span>
                  <ChevronRight size={14} />
                </button>
              </div>
            )}
            {error && (
              <div role="alert" className="flex flex-wrap items-center gap-3 rounded-[9px] bg-[var(--rose)] px-3.5 py-2.5 text-[13px] text-[var(--danger)]">
                <span>{error.message}</span>
                {error.requestId && <code className="text-[12px]">request_id: {error.requestId}</code>}
                <button
                  type="button"
                  className="wb-btn wb-btn-border !min-h-[28px] !px-2.5 !py-1 !text-[12px]"
                  onClick={() => {
                    files.reload();
                    entities.reload();
                  }}
                >
                  重试
                </button>
              </div>
            )}
            <div className="grid min-w-0 gap-6 min-[721px]:grid-cols-[minmax(268px,31%)_minmax(0,1fr)]">
              <div
                ref={index}
                tabIndex={-1}
                data-testid="zone-c-index-pane"
                className={
                  'min-w-0 space-y-3 focus:outline-none [&:focus-visible]:outline-none min-[721px]:sticky min-[721px]:top-4 min-[721px]:self-start min-[721px]:border-r min-[721px]:border-[var(--line)] min-[721px]:pr-5 ' +
                  (detail ? 'max-[720px]:hidden' : '')
                }
              >
                <div className="flex items-center gap-2">
                  <div className="relative min-w-0 flex-1">
                    <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-[var(--muted)]" />
                    <input
                      type="search"
                      maxLength={120}
                      className="w-full rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] py-1.5 pl-9 pr-3 text-[13px]"
                      aria-label={repository ? '全库实体检索' : '已加载文件名筛选'}
                      placeholder={repository ? '跨文件搜索名称、标识、描述或路径' : '筛选本页文件名'}
                      value={repository ? view.search : view.filter}
                      onChange={(e) =>
                        filter(
                          repository
                            ? { search: e.target.value }
                            : { filter: e.target.value, page, modelName: undefined },
                        )
                      }
                    />
                  </div>
                  <button
                    type="button"
                    className="wb-icon-btn h-[35px] w-[35px] shrink-0 rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] aria-expanded:border-[var(--accent)] aria-expanded:bg-[var(--tint)] aria-expanded:text-[var(--accent)]"
                    aria-label="筛选条件"
                    aria-expanded={showFilters}
                    onClick={() => {
                      setFilterOpen(!showFilters);
                      if (showFilters && (repository || view.binding)) {
                        filter({ repository: false, binding: '', search: '', filter: view.search || view.filter });
                      }
                    }}
                  >
                    <SlidersHorizontal size={15} />
                  </button>
                </div>
                {showFilters && (
                  <div className="grid gap-2">
                    <select
                      className="w-full rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1.5 text-[13px]"
                      aria-label="搜索范围"
                      value={repository ? 'repository' : 'files'}
                      onChange={(e) =>
                        filter({
                          repository: e.target.value === 'repository',
                          search: '',
                          binding: '',
                          modelName: undefined,
                        })
                      }
                    >
                      <option value="files">已加载文件名筛选</option>
                      <option value="repository">全库实体检索</option>
                    </select>
                    {repository && !knowledgeOnly && (
                      <select
                        className="w-full rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1.5 text-[13px]"
                        aria-label="绑定状态"
                        value={view.binding}
                        onChange={(e) => filter({ binding: e.target.value })}
                      >
                        <option value="">全部绑定状态</option>
                        <option value="bound">已绑定</option>
                        {Object.entries(mappingStatuses).map(([key, label]) => (
                          <option key={key} value={key}>{label}</option>
                        ))}
                      </select>
                    )}
                  </div>
                )}
                {repository && (
                  <button
                    type="button"
                    className="text-[12.5px] font-medium text-[var(--accent)] hover:underline"
                    onClick={() => {
                      setFilterOpen(false);
                      filter({ repository: false, search: '', binding: '', filter: '' });
                    }}
                  >
                    清空并返回文件列表
                  </button>
                )}
                {!repository && !loading && (
                  <div className="flex flex-wrap items-center justify-between gap-1 px-0.5 text-[12px] text-[var(--muted)]">
                    <span>模型文件 · {directory?.length ?? 0}</span>
                    {!denied && files.data?.current_head && (
                      <span className="max-w-[55%] truncate font-mono text-[11px]" title={files.data.current_head}>
                        最新提交 · {files.data.current_head.slice(0, 10)}
                      </span>
                    )}
                    {view.filter && <span>已加载文件名筛选</span>}
                  </div>
                )}
                {!repository && view.commit && (
                  <p className="rounded-[8px] bg-[var(--tint2)] px-2.5 py-1.5 text-[12px] text-[var(--sub)]">
                    列表按提交 {view.commit} 筛选，详情始终读取当前文件。
                  </p>
                )}
                <div className="max-h-[calc(100dvh-260px)] space-y-1 overflow-y-auto pr-0.5">
                  {loading && <p role="status" className="px-2 py-4 text-[13px] text-[var(--muted)]">正在读取…</p>}
                  {!error &&
                    !repository &&
                    directory?.map((f) => (
                      <button
                        key={f.file_path}
                        type="button"
                        data-location={f.file_path}
                        data-testid={'zone-c-file-' + f.file_path}
                        aria-pressed={f.file_path === view.path}
                        title={f.file_path}
                        onClick={() => {
                          if (f.file_path === view.path && !entry) {
                            content.current?.focus();
                            return;
                          }
                          const siblingFromList = (!history.stack.length && (history.implicit || (view.path && !entry))) ||
                            (history.stack.length === 1 && !previous?.path && !previous?.entry && !previous?.repository && previous?.tab === tab);
                          if (siblingFromList) {
                            const base: History = { current: { ...view, path: '', entry: '' }, stack: [] };
                            navigate(descend(base, { ...view, path: f.file_path, entry: '' }, f.file_path, scrollers(index.current).map(n => n.scrollTop)));
                          } else {
                            visit({ path: f.file_path, entry: '' }, f.file_path);
                          }
                        }}
                        className="group relative flex w-full items-center gap-2.5 overflow-hidden rounded-[9px] px-3 py-2.5 text-left transition-colors hover:bg-[var(--tint2)] aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)] aria-pressed:before:absolute aria-pressed:before:inset-y-0 aria-pressed:before:left-0 aria-pressed:before:w-[3px] aria-pressed:before:bg-[var(--accent)]"
                      >
                        <FileIcon size={17} className="shrink-0 text-[var(--muted)] group-aria-pressed:text-[var(--accent)]" />
                        <span className="min-w-0 flex-1">
                          {names[f.content_sha256] && names[f.content_sha256] !== filename(f.file_path) ? (
                            <>
                              <strong className="block truncate text-[13.5px] font-semibold">
                                {names[f.content_sha256]}
                              </strong>
                              <code className="block truncate text-[12px] text-[var(--sub)] group-aria-pressed:text-[var(--accent)]/85">
                                {filename(f.file_path)}
                              </code>
                            </>
                          ) : (
                            <code className="block truncate text-[13px] font-medium">
                              {filename(f.file_path)}
                            </code>
                          )}
                          {tab === 'knowledge' && (
                            <small className="block truncate text-[11.5px] text-[var(--muted)]">
                              {f.file_path}
                            </small>
                          )}
                        </span>
                        <ChevronRight size={14} className="shrink-0 text-[var(--muted)]" />
                      </button>
                    ))}
                  {!error &&
                    repository &&
                    groupPaths(entities.data?.items.items ?? []).map(([path, hits]) => {
                      const folder = fileFolder(path);
                      if (!folder || !allowed(folder, knowledgeOnly)) return null;
                      return (
                        <section key={path} className="space-y-1 pb-2">
                          <code className="block truncate px-1 text-[11.5px] text-[var(--muted)]">{path}</code>
                          {hits.map((hit) => (
                            <button
                              type="button"
                              className="block w-full rounded-[8px] px-2.5 py-2 text-left transition-colors hover:bg-[var(--tint2)]"
                              key={hit.entity_ref}
                              data-location={hit.entity_ref}
                              onClick={() =>
                                visit({ path, tab: folder, entry: hit.entity_ref }, hit.entity_ref)
                              }
                            >
                              <div className="flex items-center justify-between gap-2">
                                <strong className="truncate text-[13px] text-[var(--ink)]">{hit.display_name}</strong>
                                {!knowledgeOnly && mappingStatuses[hit.binding_status] && (
                                  <span className="shrink-0 text-[11px] text-[var(--muted)]">
                                    {mappingStatuses[hit.binding_status]}
                                  </span>
                                )}
                              </div>
                              <code className="block truncate text-[11.5px] text-[var(--muted)]">{hit.entity_ref}</code>
                            </button>
                          ))}
                        </section>
                      );
                    })}
                  {modelFallback && (
                    <p role="status" className="px-1 text-xs text-[var(--muted)]">
                      未按文件名匹配模型「{view.modelName}」，已列出{labels[tab]}全部文件供选择。
                    </p>
                  )}
                  {!loading &&
                    !error &&
                    !(repository ? entities.data?.items.items.length : directory?.length) && (
                      <p className="px-2 py-6 text-center text-[13px] text-[var(--muted)]">暂无匹配结果</p>
                    )}
                </div>
                {pages > 1 && (
                  <nav aria-label="资产翻页" className="flex items-center justify-between gap-2 border-t border-[var(--line)] pt-2 text-[12px]">
                    <button
                      type="button"
                      className="wb-btn wb-btn-border !min-h-[28px] !px-2.5 !py-1 !text-[12px]"
                      disabled={page <= 1}
                      onClick={() => filter({ page: page - 1 })}
                    >
                      上一页
                    </button>
                    <span className="tabular-nums text-[var(--muted)]">
                      {page} / {pages}
                    </span>
                    <button
                      type="button"
                      className="wb-btn wb-btn-border !min-h-[28px] !px-2.5 !py-1 !text-[12px]"
                      disabled={page >= pages}
                      onClick={() => filter({ page: page + 1 })}
                    >
                      下一页
                    </button>
                  </nav>
                )}
                {!denied &&
                  files.data?.drafts
                    ?.filter((d) => fileFolder(d.file_path) === tab)
                    .map((d) => (
                      <p key={d.draft_id || d.proposal_id} className="rounded-[8px] bg-[var(--warm)] px-2.5 py-1.5 text-[11.5px] text-[var(--warning)]">
                        待审草稿 · {d.file_path} · {d.status} · 未提交
                      </p>
                    ))}
              </div>
              <div
                ref={content}
                tabIndex={-1}
                data-testid="zone-c-detail-pane"
                className={
                  'min-w-0 space-y-3 pb-10 focus:outline-none [&:focus-visible]:outline-none ' + (!detail ? 'max-[720px]:hidden' : '')
                }
              >
                {detail && backButton}
                {!detail ? (
                  <p className="py-8 text-center text-[var(--muted)]">选择文件查看内容</p>
                ) : loading ? (
                  <p>正在加载文件内容…</p>
                ) : (
                  file &&
                  !error && (
                    <SemanticFile
                      key={JSON.stringify([file.file_path, file.content_sha256, entry])}
                      {...common}
                      warehouse={!knowledgeOnly}
                      file={file}
                      entity={entity}
                      entry={entry}
                      edit={() => setEditor('file')}
                      ledger={openLedger}
                      editScenario={() => setScenarioEdit({ scenario_ref: entry })}
                      modelReference={(folder, name) =>
                        visit(
                          {
                            tab: folder,
                            repository: false,
                            path: '',
                            entry: '',
                            search: '',
                            binding: '',
                            page: 1,
                            modelName: name,
                            filter: `${name}.${folder === 'ontology' ? 'ontology' : 'semantic_model'}.yaml`,
                            commit: '',
                            batch: '',
                          },
                          folder === 'ontology' ? 'ontology_ref' : 'semantic_model_ref',
                        )
                      }
                      open={(key) =>
                        visit({ entry: key, path: entry ? '' : file.file_path }, entry ? '' : key)
                      }
                    />
                  )
                )}
              </div>
            </div>
          </>
        )}
      </div>
      {scenarioEdit && file && !archived && !denied && (
        <ScenarioEditor
          {...common}
          selection={scenarioEdit}
          ownerPath={file.file_path}
          commit={entity?.tree_commit_sha || files.data?.current_head || ''}
          onClose={() => setScenarioEdit(undefined)}
          onMetric={(ref) => visit({ entry: ref, path: '' }, '编辑场景')}
        />
      )}
      {editor && !archived && !denied && (editor === 'new' || file) && (
        <NativeEditor
          projectId={projectId}
          topicOnly={tab === 'knowledge'}
          initialFolder={tab === 'semantic_models' || tab === 'mappings' ? tab : undefined}
          knowledgeOnly={knowledgeOnly}
          pending={editor === 'file' && entity?.entity_kind === 'pending_metric' ? entity : undefined}
          detail={
            editor === 'file' && file
              ? {
                  file_path: file.file_path,
                  display_name: entity?.display_name ?? title(file),
                  structured_doc: file.structured_doc,
                  source_file_yaml: file.yaml_content,
                  commit_sha: file.commit_sha,
                }
              : null
          }
          onUnauthorized={onUnauthorized}
          close={() => setEditor(undefined)}
        />
      )}
    </div>
  );
}
