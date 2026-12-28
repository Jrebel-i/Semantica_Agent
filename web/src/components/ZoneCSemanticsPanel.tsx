import { WorkbenchTabs } from './WorkbenchTabs';
import { EmptyState } from './ui/EmptyState';
import { SelectField, TextField } from './ui/FormControls';
import { IconButton } from './ui/IconButton';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { SplitPane } from './ui/SplitPane';
import { Button } from './ui/Button';
import { ArrowLeft, ChevronRight, Ellipsis, FileCode2, FileText, Plus, SlidersHorizontal } from 'lucide-react';
import { PageHeader } from './ui/PageHeader';
import { type ReactNode, useId, useLayoutEffect, useRef, useState } from 'react';
import { ScenarioEditor } from './ScenarioEditor';
import { useSearchParams } from 'react-router-dom';
import type { ProjectItem } from '../lib/projectsApi';
import { MappingLedgerPanel, mappingStatuses } from './MappingLedgerPanel';
import { NativeEditor, PublishedModels } from './NativeModels';
import { OssieContractPanel } from './OssieContractPanel';
import { ScenarioPanel } from './ScenarioPanel';
import { SemanticFile, filename, title } from './SemanticFile';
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
  const [scenarioEdit, setScenarioEdit] = useState<{
    selection: { scenario_ref: string };
    ownerPath: string;
    commit: string;
  }>();
  const scenes = useRef<HTMLDivElement>(null);
  const index = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLElement>(null);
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
      if (pane === content.current && !ledger && pane.parentElement) pane.parentElement.scrollTop = 0;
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
    <Button variant="ghost" className={mobileOnlyBack ? 'min-[721px]:hidden' : ''}
      data-testid="btn-zone-c-mobile-back"
      onClick={goBack}
    >
      <ArrowLeft size={15} />
      <span>{backLabel}</span>
    </Button>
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
      data-testid="zone-c-semantics-panel"
      className="min-w-0 space-y-4 text-sm [overflow-wrap:anywhere]"
    >
      <PageHeader title="语义资产" actions={
        <div className="flex flex-wrap items-center gap-2">
          {tab !== 'contract' && tab !== 'scenarios' && !ledger && !denied && (
            <Button
              disabled={archived}
              data-testid="btn-open-zone-c-editor"
              variant="primary" className="order-last"
              onClick={() => setEditor('new')}
            >
              <Plus size={16} />
              新建草稿
            </Button>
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
            <IconButton variant="border" label="更多操作"
              aria-expanded={more}
              onClick={() => setMore(!more)}
            >
              <Ellipsis size={17} />
            </IconButton>
            {more && (
              <div className="wb-session-popup absolute right-0 z-10 mt-2 grid w-64 max-w-[85vw] gap-1 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-1.5">
                <Button
                  type="button"
                  variant="ghost" className="w-full justify-start"
                  onClick={() => switchTab('scenarios')}
                >
                  按场景浏览
                </Button>
                {!knowledgeOnly && (
                  <>
                    <Button
                      type="button"
                      variant="ghost" className="w-full justify-start"
                      disabled={archived}
                      onClick={() => {
                        setPublished(!published);
                        setMore(false);
                      }}
                    >
                      核对发布
                    </Button>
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
      <WorkbenchTabs label="语义资产" testPrefix="tab-zone-c-" active={selectedTab}
        tabs={Object.fromEntries(tabs.map(t => [t, labels[t]]))}
        select={key => switchTab(key as Tab)}>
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
          <Notice tone="danger">
            <span>{denied ? '无权浏览业务场景' : error.message}</span>
            {error.requestId && <code>request_id: {error.requestId}</code>}
            <Button onClick={files.reload}>
              重试
            </Button>
          </Notice>
        )}
        {tab === 'contract' ? (
          <OssieContractPanel />
        ) : tab === 'scenarios' ? null : ledger ? (
          <Panel variant="section" ref={content} tabIndex={-1} className="space-y-3">
            {backButton}
            <MappingLedgerPanel
              {...common}
              key={JSON.stringify([view.commit, view.batch, entry])}
              commitSha={view.commit || null}
              batchId={view.batch || null}
              entityRef={entry || null}
            />
          </Panel>
        ) : (
          <>
            {!detail && previous && backButton}
            {tab === 'mappings' && !denied && (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-[var(--tint2)] px-3.5 py-2 text-[13px]">
                <span className="text-[var(--sub)]">需要核对绑定状态、关联唯一性证明或反查物理变更影响？</span>
                <Button
                  type="button"
                  variant="ghost" className="whitespace-normal text-left text-[var(--accent)]"
                  onClick={() => openLedger()}
                >
                  <span>映射台账 · 绑定、关联证明与影响反查</span>
                  <ChevronRight size={14} />
                </Button>
              </div>
            )}
            {error && (
              <Notice tone="danger">
                <span>{error.message}</span>
                {error.requestId && <code className="text-[12px]">request_id: {error.requestId}</code>}
                <Button
                  type="button"
                  size="sm"
                  onClick={() => {
                    files.reload();
                    entities.reload();
                  }}
                >
                  重试
                </Button>
              </Notice>
            )}
            <SplitPane mobileShowDetail={detail} className="min-[721px]:max-h-[max(24rem,calc(100dvh-240px))]" master={
              <div
                ref={index}
                tabIndex={-1}
                data-testid="zone-c-index-pane"
                className="min-w-0 space-y-3 p-1"
              >
                <div className="flex items-end gap-2">
                  <div className="min-w-0 flex-1">
                    <TextField id={`${panelId}-search`} size="medium" type="search" maxLength={120}
                      label={repository ? '全库实体检索' : '已加载文件名筛选'}
                      placeholder={repository ? '跨文件搜索名称、标识、描述或路径' : '筛选本页文件名'}
                      value={repository ? view.search : view.filter}
                      onValue={value => filter(repository ? { search: value } : { filter: value, page, modelName: undefined })}
                    />
                  </div>
                  <IconButton variant="border" label="筛选条件" title="切换文件名筛选与全库实体检索" className="shrink-0 aria-expanded:bg-[var(--tint)]"
                    aria-expanded={showFilters}
                    onClick={() => {
                      setFilterOpen(!showFilters);
                      if (showFilters && (repository || view.binding)) {
                        filter({ repository: false, binding: '', search: '', filter: view.search || view.filter });
                      }
                    }}
                  >
                    <SlidersHorizontal size={15} />
                  </IconButton>
                </div>
                {showFilters && (
                  <div className="grid gap-2">
                    <SelectField id={`${panelId}-scope`} label="搜索范围"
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
                    </SelectField>
                    {repository && !knowledgeOnly && (
                      <SelectField id={`${panelId}-binding`} label="绑定状态"
                        value={view.binding}
                        onChange={(e) => filter({ binding: e.target.value })}
                      >
                        <option value="">全部绑定状态</option>
                        <option value="bound">已绑定</option>
                        {Object.entries(mappingStatuses).map(([key, label]) => (
                          <option key={key} value={key}>{label}</option>
                        ))}
                      </SelectField>
                    )}
                  </div>
                )}
                {repository && (
                  <Button
                    type="button"
                    className="text-[13px] font-medium text-[var(--accent)] hover:underline"
                    onClick={() => {
                      setFilterOpen(false);
                      filter({ repository: false, search: '', binding: '', filter: '' });
                    }}
                  >
                    清空并返回文件列表
                  </Button>
                )}
                {!repository && !loading && (
                  <div className="flex flex-wrap items-center justify-between gap-1 px-0.5 text-[12px] text-[var(--muted)]">
                    <span>模型文件 · {directory?.length ?? 0}</span>
                    {!denied && files.data?.current_head && (
                      <span className="max-w-[55%] truncate font-mono text-[12px]" title={files.data.current_head}>
                        最新提交 · {files.data.current_head.slice(0, 10)}
                      </span>
                    )}
                  </div>
                )}
                {!repository && view.commit && !detail && (
                  <p className="rounded-lg bg-[var(--tint2)] px-2.5 py-1.5 text-[12px] text-[var(--sub)]">
                    列表按提交 {view.commit} 筛选，详情始终读取当前文件。
                  </p>
                )}
                <div className="space-y-1">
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
                        className="group relative flex w-full items-center gap-2.5 overflow-hidden rounded-lg px-3 py-2.5 text-left transition-colors hover:bg-[var(--tint2)] aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)] aria-pressed:before:absolute aria-pressed:before:inset-y-0 aria-pressed:before:left-0 aria-pressed:before:w-[3px] aria-pressed:before:bg-[var(--accent)]"
                      >
                        <FileIcon size={17} className="shrink-0 text-[var(--muted)] group-aria-pressed:text-[var(--accent)]" />
                        <span className="min-w-0 flex-1">
                          {names[f.content_sha256] && names[f.content_sha256] !== filename(f.file_path) && (
                            <strong className="block truncate text-[14px]">{names[f.content_sha256]}</strong>
                          )}
                          <code className="block text-[13px] leading-5 text-[var(--sub)]">
                            {f.file_path.slice(0, f.file_path.lastIndexOf('/') + 1)}<span className="font-medium text-[var(--ink)]">{filename(f.file_path)}</span>
                          </code>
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
                          <code className="block truncate px-1 text-[12px] text-[var(--muted)]">{path}</code>
                          {hits.map((hit) => (
                            <button
                              type="button"
                              aria-pressed={entry === hit.entity_ref}
                              className="block w-full rounded-lg px-2.5 py-2 text-left transition-colors hover:bg-[var(--tint2)] aria-pressed:bg-[var(--tint)]"
                              key={hit.entity_ref}
                              data-location={hit.entity_ref}
                              onClick={() =>
                                visit({ path, tab: folder, entry: hit.entity_ref }, hit.entity_ref)
                              }
                            >
                              <div className="flex items-center justify-between gap-2">
                                <strong className="truncate text-[13px] text-[var(--ink)]">{hit.display_name}</strong>
                                {!knowledgeOnly && mappingStatuses[hit.binding_status] && (
                                  <span className="shrink-0 text-[12px] text-[var(--muted)]">
                                    {mappingStatuses[hit.binding_status]}
                                  </span>
                                )}
                              </div>
                              <code className="block truncate text-[12px] text-[var(--muted)]">{hit.entity_ref}</code>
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
                      <EmptyState title="暂无匹配结果" />
                    )}
                </div>
                {pages > 1 && (
                  <nav aria-label="资产翻页" className="flex items-center justify-between gap-2 border-t border-[var(--line)] pt-2 text-[12px]">
                    <Button
                      type="button"
                      size="sm"
                      disabled={page <= 1}
                      onClick={() => filter({ page: page - 1 })}
                    >
                      上一页
                    </Button>
                    <span className="tabular-nums text-[var(--muted)]">
                      {page} / {pages}
                    </span>
                    <Button
                      type="button"
                      size="sm"
                      disabled={page >= pages}
                      onClick={() => filter({ page: page + 1 })}
                    >
                      下一页
                    </Button>
                  </nav>
                )}
                {!denied &&
                  files.data?.drafts
                    ?.filter((d) => fileFolder(d.file_path) === tab)
                    .map((d) => (
                      <p key={d.draft_id || d.proposal_id} className="rounded-lg bg-[var(--warm)] px-2.5 py-1.5 text-[12px] text-[var(--warning)]">
                        待审草稿 · {d.file_path} · {d.status} · 未提交
                      </p>
                    ))}
              </div>
            } detail={
              <Panel ref={content} tabIndex={-1} data-testid="zone-c-detail-pane" className="space-y-3">
                {detail && backButton}
                {detail && !repository && view.commit && (
                  <Notice>列表按提交 {view.commit} 筛选，详情始终读取当前文件。</Notice>
                )}
                {!detail ? (
                  <EmptyState title={repository ? '选择实体查看条目' : '选择文件查看内容'} />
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
                      editScenario={() => setScenarioEdit({
                        selection: { scenario_ref: entry },
                        ownerPath: file.file_path,
                        commit: entity?.tree_commit_sha || files.data?.current_head || '',
                      })}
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
              </Panel>
            } />
          </>
        )}
      </WorkbenchTabs>
      {scenarioEdit && !archived && !denied && (
        <ScenarioEditor
          {...common}
          {...scenarioEdit}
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
