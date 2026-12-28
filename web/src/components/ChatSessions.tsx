import { Button } from './ui/Button';
import { IconButton } from './ui/IconButton';
import { Notice } from './ui/Notice';
import { EmptyState } from './ui/EmptyState';
import { History } from 'lucide-react';
import {SessionRow} from './SessionRow';
import { useLocation, useNavigationType } from 'react-router-dom';
import { usePageDirty, useUnsavedChanges } from './UnsavedChanges';
import {useAttachments} from './useAttachments';
import {useChatRuns} from './useChatRuns';
import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import type { components } from '../api/schema.generated';
import type { Turn } from '../lib/chatRun';
import { chatShareId } from '../lib/routes';
import { apiRequest, RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';

type Schema = components['schemas'];
type Item = Schema['ChatSessionItem'];
type Page = Schema['PaginatedData_ChatSessionItem_'];
type Change = Schema['UpdateChatSession'];
type Create = Schema['CreateChatSession'];
type Props = {
  projectId: string | null;
  projectName?: string;
  writable: boolean;
  scope: string;
  shareId: string|null;
  listEnabled: boolean;
  activeEnabled: boolean;
  onUnauthorized: ApiRequestOptions['onUnauthorized'];
};
const root = '/api/v1/chat/sessions';

export function sharePath(projectId:string, shareId:string, clone=false) {
  return '/api/v1/chat/shares/'+encodeURIComponent(shareId)+(clone?'/clone':'')+'?'+new URLSearchParams({project_id:projectId});
}

type WriteCheck = {
  method: 'POST' | 'PATCH' | 'DELETE';
  sessionId: string;
  requestId: string | null;
  verified: boolean;
};

type EvidenceState = {runId:string; trigger:HTMLButtonElement|null};

export function isPhysicalCheckTurn(turn: Turn) {
  return turn.sql?.original?.request_type === 'physical_check' || turn.content.trim().startsWith('独立物理核查');
}

function useSessions({projectId, projectName, writable, scope, listEnabled, activeEnabled, onUnauthorized, shareId}: Props) {
  const location = useLocation();
  const navigationType = useNavigationType();
  const [writeCheck, setWriteCheck] = useState<WriteCheck | null>(null);
  const [evidence, setEvidence] = useState<EvidenceState|null>(null);
  const wasActive = useRef(false);
  const runningWrite = useRef<WriteCheck | null>(null);
  const resume = useRef(false);
  const runs = useChatRuns(projectId,onUnauthorized);
  const attachments = useAttachments(projectId,onUnauthorized,runs.revoke);
  useEffect(()=>{
    if (runs.blocked) attachments.clear();
  },[runs.blocked]);
  const storageKey = 'chat-selection:' + scope;
  const [current, setCurrent] = useState<Item | null>(null);
  const [history, setHistory] = useState<Page | null>(null);
  const [filter, setFilter] = useState({ lifecycle: 'active', search: '', page: 1 });
  const [revision, setRevision] = useState(0);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [historyError, setHistoryError] = useState('');
  const listing = useRef(new RequestGenerationGuard());
  const mutation = useRef(new RequestGenerationGuard());
  const [rowTarget,setRowTarget] = useState<string|null>(null);
  const rowPending = rowTarget!==null;
  const [rowError,setRowError] = useState('');
  const selected = useRef(current);
  selected.current = current;
  useLayoutEffect(()=>{
    const guard = mutation.current;
    if (!writable || !listEnabled) {
      setRowTarget(null);
      setRowError('');
    }
    return ()=>{
      guard.abort();
      setRowTarget(null);
    };
  },[listEnabled,projectId,writable]);
  const selection = useRef(new RequestGenerationGuard());
  const reading = useRef<string|null>(null);
  const deleted = useRef(new Set<string>());
  // An interrupted revoke must not expose the cached address on the next dialog open.
  const unverifiedShares = useRef(new Set<string>());
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const savedConfigs = useRef<Record<string, Pick<Draft, 'agent' | 'model' | 'level' | 'dialect'>>>({});
  const unresolvedWrite = useRef<WriteCheck | null>(null);
  unresolvedWrite.current = writeCheck;
  const hasDirtyDraft = Object.entries(drafts).some(([sid, value]) => {
    if (value.text || value.title || value.skills?.length) return true;
    if (sid === '') return Boolean(value.agent || value.model || value.level || value.dialect);
    const baseline = savedConfigs.current[sid] ?? (current && sid === current.session_id ? {
      agent: current.agent_runner,
      model: current.model_id,
      level: current.thinking_level ?? undefined,
      dialect: current.dialect ?? undefined,
    } : null);
    if (!baseline) return false;
    return value.agent !== baseline.agent ||
      value.model !== baseline.model ||
      (value.level ?? undefined) !== baseline.level ||
      (value.dialect ?? undefined) !== baseline.dialect;
  });
  useUnsavedChanges(hasDirtyDraft, 'project');
  const pageDirty = usePageDirty();
  const id = current?.session_id ?? '';
  const draft: Draft = drafts[id] ?? { text: '', agent: current?.agent_runner, model: current?.model_id,
    level: current?.thinking_level ?? undefined, dialect: current?.dialect ?? undefined };
  function setDraft(value: Draft, sessionId=id) {
    setDrafts(prev => ({ ...prev, [sessionId]: value.text ? value : {...value,source:undefined} }));
  }

  useLayoutEffect(() => {
    setEvidence(null);
  }, [projectId, current?.session_id, shareId, activeEnabled, runs.blocked]);

  function closeEvidence(fallback?: HTMLButtonElement) {
    const trigger = evidence?.trigger?.isConnected ? evidence.trigger : fallback;
    setEvidence(null);
    if (trigger?.isConnected) trigger.focus({preventScroll:true});
  }

  async function readHistory(project: string, query: typeof filter, signal: AbortSignal) {
    const params = new URLSearchParams({project_id: project, ...query, page: String(query.page), page_size: '10'});
    const res = await apiRequest<Page>(root + '?' + params, {signal, cache: 'no-store', onUnauthorized});
    const data = res.data;
    const valid = res.ok && Array.isArray(data?.items) && data.items.every(row => row.project_id === project && row.session_id);
    return { res, page: valid ? data : null };
  }

  useEffect(() => {
    if (!listEnabled || !projectId) return;
    const guard = listing.current;
    const {generation, signal} = guard.next();
    setHistory(null);
    setHistoryError('');
    void readHistory(projectId, filter, signal).then(({ res, page }) => {
      if (!guard.isCurrent(generation) || res.aborted) return;
      if (res.kind === 'forbidden') runs.revoke();
      if (page) setHistory(page);
      else setHistoryError(res.kind === 'forbidden' ? '无权查看会话' : '会话列表加载失败');
    });
    return () => guard.abort();
  }, [listEnabled, projectId, filter, revision, onUnauthorized]);

  useEffect(() => {
    const guard = selection.current;
    return () => guard.abort();
  }, []);

  // Store only the opaque selection. The server must authorize it again after a reload.
  function remember(sessionId?: string) {
    try {
      if (sessionId) sessionStorage.setItem(storageKey, sessionId);
      else sessionStorage.removeItem(storageKey);
    } catch {
      // Storage is optional. The history list still allows manual recovery.
    }
  }

  // Consume navigation intent only after the router (and any draft blocker) commits it.
  useLayoutEffect(() => {
    const returning = !wasActive.current;
    wasActive.current = activeEnabled;
    if (!activeEnabled || !projectId) {
      reading.current = null;
      selection.current.abort();
      setPending(false);
      resume.current ||= runs.busy || attachments.busy;
      runs.pause();
      attachments.pause();
      return;
    }
    if (runningWrite.current) {
      if (returning) void reconcile(runningWrite.current);
      return;
    }
    const intent = navigationType === 'POP' ? undefined : location.state?.chatSelection;
    const revalidate = resume.current;
    resume.current = false;
    if (intent === null) return newSession();
    if (typeof intent === 'string') {
      void request('GET', intent);
      return;
    }
    if (current) {
      if (revalidate) void request('GET', current.session_id);
      return;
    }
    let saved;
    try {
      saved = sessionStorage.getItem(storageKey);
    } catch {
      return;
    }
    if (saved) void request('GET', saved);
  }, [activeEnabled, projectId, storageKey, location.key]);

  function newSession(clearWrite = false, keepRead = false) {
    setEvidence(null);
    if (clearWrite) {
      setWriteCheck(null);
      setError('');
    } else if (!unresolvedWrite.current) {
      setError('');
    }
    remember();
    if (!keepRead) {
      reading.current = null;
      selection.current.abort();
      setPending(false);
    }
    runs.load('',[]);
    attachments.clear();
    setCurrent(null);
    setFilter({lifecycle:'active', search:'', page:1});
  }

  function forgetSession(sessionId: string) {
    runs.forget(sessionId);
    delete savedConfigs.current[sessionId];
    setDrafts(prev => {
      const copy = { ...prev };
      delete copy[sessionId];
      return copy;
    });
  }

  function clearDeletedSession(sessionId: string) {
    deleted.current.add(sessionId);
    if (reading.current===sessionId) {
      reading.current = null;
      selection.current.abort();
      setPending(false);
    }
    forgetSession(sessionId);
    if (selected.current?.session_id===sessionId) {
      newSession(true,reading.current!==null);
    } else {
      try { if (sessionStorage.getItem(storageKey)===sessionId) remember(); } catch { /* optional storage */ }
    }
  }

  async function reconcile(check: WriteCheck) {
    if (!projectId || !activeEnabled) return;
    const { signal } = selection.current.next();
    runningWrite.current = check;
    setPending(true);
    setWriteCheck(null);
    const requestId = check.requestId ? ` (request_id: ${check.requestId})` : '';
    setError('会话写入结果未知，正在回读核实。' + requestId);
    const query = { lifecycle: current?.lifecycle ?? 'active', search: '', page: 1 };
    const { res, page } = await readHistory(projectId, query, signal);
    if (signal.aborted) return;
    let verified = !!page;
    let message = '已回读近期会话，请核实是否已创建，避免重复提交。';
    if (page && check.method === 'POST') {
      const matching = page.items.filter(row => row.title === (draft.title?.trim() || '新会话'));
      if (matching.length) message = `近期列表有 ${matching.length} 条同名会话，请先核实是否已创建，避免重复提交。`;
    }
    if (page && filter.page === 1 && !filter.search && filter.lifecycle === query.lifecycle) {
      listing.current.abort();
      setHistory(page);
      setHistoryError('');
    }
    // A paginated list cannot prove that a particular session was deleted or changed.
    if (page && check.sessionId) {
      const detail = await apiRequest<Item>(root + '/' + encodeURIComponent(check.sessionId) + '?' +
        new URLSearchParams({ project_id: projectId }), { signal, cache: 'no-store', onUnauthorized });
      if (signal.aborted) return;
      const row = detail.data;
      if (detail.ok && row?.project_id === projectId && row.session_id === check.sessionId) {
        savedConfigs.current[row.session_id] = {
          agent: row.agent_runner, model: row.model_id,
          level: row.thinking_level ?? undefined, dialect: row.dialect ?? undefined,
        };
        if (current?.session_id === check.sessionId) setCurrent({ ...row, runs: [] });
        message = `已回读会话「${row.title}」${row.lifecycle === 'active' ? '活跃' : '已归档'}，请核实操作结果。`;
      } else if (check.method === 'DELETE' && detail.httpStatus === 404 && detail.code === 'CHAT_SESSION_NOT_FOUND') {
        runningWrite.current = null;
        clearDeletedSession(check.sessionId);
        setWriteCheck(null);
        setPending(false);
        setError('已回读核实，原会话已不存在，无需重复删除。' + requestId);
        return;
      } else {
        verified = false;
        if ([403, 404].includes(detail.httpStatus) && current?.session_id === check.sessionId) runs.revoke();
      }
    }
    if (res.kind === 'forbidden') runs.revoke();
    runningWrite.current = null;
    setWriteCheck({ ...check, verified });
    setError((verified ? message : '无法核实写入结果，请重新回读。') + requestId);
    setPending(false);
  }

  function askAgain(turn:Turn, round:number, separate:boolean) {
    if (!current || !projectId || pending || runs.busy || attachments.busy || writeCheck || !writable) return;
    if (isPhysicalCheckTurn(turn)) return;
    const source = {round,release:turn.release};
    if (separate) {
      if (pageDirty() && !window.confirm('当前页面有未保存的更改，确认离开并创建新会话吗？')) return;
      const {agent_runner,model_id,thinking_level,dialect} = current;
      void request('POST','',{project_id:projectId,title:'新会话',agent_runner,model_id,thinking_level,dialect},
        {text:turn.content,source});
      return;
    }
    if (attachments.unknown) return;
    if (draft.text.trim() && !window.confirm('已有未发送的草稿。确认用原问题替换草稿吗？取消可保留草稿。')) return;
    const excludedFiles = Array.from(new Set([
      ...draft.excludedFiles ?? [], ...attachments.items.map(file=>file.attachment_id),
    ]));
    runs.forget(id);
    attachments.clear();
    setDraft({...draft,text:turn.content,skills:[],source,excludedFiles});
  }

  async function request(method: 'POST'|'GET'|'PATCH'|'DELETE', sessionId: string, body?: Create | Change, prefill?: Draft) {
    if (!projectId || !wasActive.current || deleted.current.has(sessionId) || (rowTarget===sessionId && method!=='GET') || runningWrite.current || (method !== 'GET' && writeCheck)) return false;
    reading.current = method==='GET'?sessionId:null;
    if (method !== 'GET') runningWrite.current = { method, sessionId, requestId: null, verified: false };
    const {generation, signal} = selection.current.next();
    const path = sessionId ? root + '/' + encodeURIComponent(sessionId) + '?' + new URLSearchParams({project_id:projectId}) : root;
    setPending(true);
    if (method !== 'GET' || !unresolvedWrite.current) setError('');
    const result = await apiRequest<Item>(path, {method, signal, body, cache:'no-store'});
    if (!selection.current.isCurrent(generation) || result.aborted) return false;
    reading.current = null;
    if (deleted.current.has(sessionId)) {
      setPending(false);
      return false;
    }
    const row = result.data;
    const valid = result.ok && row?.session_id && row.project_id === projectId && (!sessionId || row.session_id === sessionId);
    if (!valid && method !== 'GET' && (result.httpStatus >= 500 || result.httpStatus === 408 || result.httpStatus < 300)) {
      await reconcile({ method, sessionId, requestId: result.requestId, verified: false });
      return false;
    }
    runningWrite.current = null;
    setPending(false);
    if (result.kind === 'unauthorized') onUnauthorized?.(result);
    if (!valid || !row) {
      if ([401,403,404].includes(result.httpStatus) && sessionId===id) runs.revoke();
      if (result.httpStatus === 404 && !current) remember();
      setError(result.ok ? '会话信息不匹配，请重新选择。' : `${result.message || '会话操作失败，请重试。'}${result.requestId ? ` (request_id: ${result.requestId})` : ''}`);
      return false;
    }
    if (method !== 'GET') setWriteCheck(null);
    if (method === 'DELETE') {
      clearDeletedSession(sessionId);
      return row;
    }
    remember(row.session_id);
    if (method==='GET' && row.lifecycle==='active') attachments.load(row.session_id);
    else if (method==='PATCH' && body && 'lifecycle' in body && row.lifecycle==='active') attachments.load(row.session_id);
    else if (method==='POST' || row.lifecycle==='archived') attachments.clear();
    const acknowledged = method!=='PATCH' && runs.load(row.session_id,row.runs ?? []);
    if (acknowledged) {
      setDrafts(prev=>{
        const savedDraft = prev[row.session_id];
        if (savedDraft?.text.trim()!==acknowledged.content) return prev;
        return {...prev,[row.session_id]:{...savedDraft,text:'',source:undefined}};
      });
    }
    savedConfigs.current[row.session_id] = {
      agent: row.agent_runner, model: row.model_id,
      level: row.thinking_level ?? undefined, dialect: row.dialect ?? undefined,
    };
    setCurrent({...row,runs:[]});
    if (method === 'POST' || (body && 'configuration' in body)) {
      setDrafts(prev => {
        const next = { ...prev };
        const { text, skills, source, excludedFiles } = prefill ?? prev[id] ?? draft;
        if (method === 'POST' && !prefill) delete next[''];
        next[row.session_id] = {
          text, skills, source, excludedFiles, agent: row.agent_runner, model: row.model_id,
          level: row.thinking_level ?? undefined, dialect: row.dialect ?? undefined,
        };
        return next;
      });
    }
    if (method !== 'GET' || row.lifecycle !== filter.lifecycle) setFilter({lifecycle:row.lifecycle, search:'', page:1});
    return row;
  }
  // Row actions have their own request lifetime. They never select the target or load its files.
  async function mutateFor(sessionId:string, body?:Change) {
    const target = current?.session_id===sessionId ? current : history?.items.find(r=>r.session_id===sessionId);
    if (!sessionId || !listEnabled || !writable || !projectId || target?.project_id!==projectId ||
        pending || rowPending || runningWrite.current || writeCheck || runs.blocked) return;
    const {signal} = mutation.current.next();
    setRowTarget(sessionId);
    setRowError('');
    const path = root+'/'+encodeURIComponent(sessionId)+'?'+new URLSearchParams({project_id:projectId});
    const options = {signal,cache:'no-store' as const,onUnauthorized};
    const result = await apiRequest<Item>(path,{...options,method:body?'PATCH':'DELETE',body});
    if (signal.aborted) return;
    const matches = (row?:Item|null):row is Item => {
      if (row?.project_id!==projectId || row.session_id!==sessionId) return false;
      if (body?.share) {
        if (row.lifecycle!=='active' || !Array.isArray(row.shares)) return false;
        if (row.shares.some(s=>!s || s.project_id!==projectId || !s.share_id || chatShareId('?'+new URLSearchParams({share:s.share_id}))!==s.share_id || !Number.isFinite(Date.parse(s.expires_at)))) return false;
      }
      return true;
    };
    let row = result.ok && matches(result.data) ? result.data : null;
    const uncertain = !row && (result.httpStatus<300 || result.httpStatus===408 || result.httpStatus>=500);
    let forbidden = result.kind==='forbidden' || result.httpStatus===403 || result.httpStatus===401;
    if (uncertain) {
      const detail = await apiRequest<Item>(path,options);
      if (signal.aborted) return;
      forbidden ||= detail.kind==='forbidden' || detail.httpStatus===403 || detail.httpStatus===401;
      if (body && detail.ok && matches(detail.data)) row = detail.data;
      if (!body && detail.httpStatus===404 && detail.code==='CHAT_SESSION_NOT_FOUND') row = target;
    }
    setRowTarget(null);
    if (!row) {
      if (forbidden) runs.revoke();
      if (!body?.share) setRowError(uncertain?'无法核实变更，请重新读取列表。':'会话操作失败，请刷新后重试。');
      return {row:null,applied:false,code:result.code,uncertain,forbidden};
    }
    const applied = body?.share ? !uncertain :
      (!body || ((body.title==null || row.title===body.title) &&
        (body.pinned==null || row.pinned===body.pinned) &&
        (body.lifecycle==null || row.lifecycle===body.lifecycle)));
    if (!applied && !body?.share) {
      // Keep the row mounted so a rename can be retried with the original input.
      setRowError('未确认变更，回读的会话与提交内容不一致，请核对后重试。');
      return {row,applied,code:result.code,uncertain,forbidden:false};
    }
    if (!body) {
      clearDeletedSession(sessionId);
    } else if (selected.current?.session_id===sessionId) {
      setCurrent({...row,runs:[]});
      if (body.lifecycle) {
        if (row.lifecycle==='archived') {
          attachments.clear();
          runs.settle();
        }
        if (wasActive.current && (!reading.current || reading.current===sessionId)) void request('GET',sessionId);
        else resume.current=true;
      }
    } else if (body.lifecycle && wasActive.current && reading.current===sessionId) {
      void request('GET',sessionId);
    }
    if (!body?.share) {
      setRevision(n=>n+1);
      if (uncertain) setRowError('已回读并确认变更。');
    }
    return {row,applied,code:result.code,uncertain,forbidden:false};
  }

  function syncShares(sessionId:string,shares:Schema['ShareItem'][]) {
    setCurrent(prev=>prev?.session_id===sessionId && prev.project_id===projectId ? {...prev,shares} : prev);
  }

  // Reopening a session reloads staged server files. Keep excludedFiles independent of draft.source.
  const excluded = draft.excludedFiles;
  const visibleFiles = excluded?.length ? attachments.items.filter(file=>!excluded.includes(file.attachment_id)) : attachments.items;
  return { projectName,writable, askAgain, rowError,rowPending,rowTarget,syncShares,unverifiedShares,
    changeFor:(sessionId:string,body:Change)=>mutateFor(sessionId,body),
    removeFor:(sessionId:string)=>mutateFor(sessionId),
    shareId, remember, attachments:{...attachments,items:visibleFiles}, runs, onUnauthorized, current, draft, setDraft, history, filter, setFilter, historyError, pending, error,
    evidence, setEvidence, closeEvidence,
    retry: () => {setRowError('');setRevision(n => n+1);}, writeCheck,
    verifyWrite: () => {
      if (!writeCheck) return;
      if (!writeCheck.verified) return void reconcile(writeCheck);
      setWriteCheck(null);
      setError('');
    },
    create: (payload:Create) => request('POST','',payload),
    change: (payload:Change) => request('PATCH',id,payload),
    remove: () => request('DELETE',id),
  };
}

interface Draft {
  source?: {round:number;release?:string};
  excludedFiles?: string[];
  text: string;
  skills?: {skill_id:string;version:number}[];
  title?: string;
  agent?: string;
  model?: string;
  level?: string;
  dialect?: 'Doris' | 'Presto';
}

const Context = createContext<ReturnType<typeof useSessions> | null>(null);

export function ChatSessions(props: Props & {children: ReactNode}) {
  const sessions = useSessions(props);
  return <Context.Provider value={sessions}>{props.children}</Context.Provider>;
}

export function useChatSessions() {
  const sessions = useContext(Context);
  if (!sessions) throw new Error('Missing chat session provider');
  return sessions;
}

export function SessionHistory({open}: {open: (id: string) => void}) {
  const {history, historyError, filter, setFilter, retry,rowError} = useChatSessions();
  const [filterOpen, setFilterOpen] = useState(false);
  const showFilters = filterOpen || filter.lifecycle !== 'active' || !!filter.search;
  return <div className="mt-2 space-y-2 text-[13px]">
    <div className="flex items-center justify-between px-2">
      <span className="text-xs text-[var(--muted)]">近期对话</span>
      <IconButton size="sm" label="筛选会话" title="搜索与归档会话" aria-expanded={showFilters} onClick={()=>{
          if (showFilters) {
            setFilterOpen(false);
            if (filter.lifecycle !== 'active' || filter.search) setFilter({...filter, page:1, lifecycle:'active', search:''});
          } else setFilterOpen(true);
        }}>
        <History size={16}/>
      </IconButton>
    </div>
    {showFilters && <>
      <div className="flex gap-1">
        {['active','archived'].map(value => <Button key={value} variant="ghost" size="sm"
          className="flex-1 aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)]"
          aria-pressed={filter.lifecycle===value} onClick={()=>setFilter({...filter, page:1, lifecycle:value})}>
          {value === 'active' ? '活跃' : '已归档'}
        </Button>)}
      </div>
      <input type="search" maxLength={128} aria-label="搜索会话" placeholder="搜索会话" value={filter.search}
        className="wb-field min-h-10"
        onChange={event=>setFilter({...filter,page:1,search:event.target.value})}/>
    </>}
    {rowError && <Notice tone="danger">{rowError} <Button size="sm" onClick={retry}>刷新列表</Button></Notice>}
    {historyError ? <Notice tone="warning">{historyError} <Button size="sm" onClick={retry}>重试列表</Button></Notice>
      : !history ? <p role="status">正在读取会话…</p> : !history.items.length ?
        <EmptyState title={filter.search ? '没有匹配的会话' : filter.lifecycle==='archived' ? '暂无归档会话' : '暂无近期对话'}/>
      : history.items.map(row => <SessionRow key={row.session_id} row={row} open={open}/>)}
    {history && (history.total_pages>1 || filter.page>1) && <div className="flex flex-wrap items-center justify-between">
      <Button size="sm" variant="ghost" disabled={filter.page===1} onClick={()=>setFilter({...filter,page:filter.page-1})}>上一页</Button>
      <span>{filter.page} / {history.total_pages}</span>
      <Button size="sm" variant="ghost" disabled={filter.page>=history.total_pages} onClick={()=>setFilter({...filter,page:filter.page+1})}>下一页</Button>
    </div>}
  </div>;
}
