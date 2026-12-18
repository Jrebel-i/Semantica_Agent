import { useLocation, useNavigationType } from 'react-router-dom';
import { useUnsavedChanges } from './UnsavedChanges';
import {useAttachments} from './useAttachments';
import {useChatRuns} from './useChatRuns';
import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import type { components } from '../api/schema.generated';
import { apiRequest, RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';

type Schema = components['schemas'];
type Item = Schema['ChatSessionItem'];
type Page = Schema['PaginatedData_ChatSessionItem_'];
type Change = Schema['UpdateChatSession'];
type Create = Schema['CreateChatSession'];
type Props = {
  projectId: string | null;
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

function useSessions({projectId, scope, listEnabled, activeEnabled, onUnauthorized, shareId}: Props) {
  const location = useLocation();
  const navigationType = useNavigationType();
  const [writeCheck, setWriteCheck] = useState<WriteCheck | null>(null);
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
  const selection = useRef(new RequestGenerationGuard());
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
  const id = current?.session_id ?? '';
  const draft: Draft = drafts[id] ?? { text: '', agent: current?.agent_runner, model: current?.model_id,
    level: current?.thinking_level ?? undefined, dialect: current?.dialect ?? undefined };
  function setDraft(value: Draft, sessionId=id) {
    setDrafts(prev => ({ ...prev, [sessionId]: value }));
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
      selection.current.abort();
      setPending(false);
      resume.current = runs.busy || attachments.busy;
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

  function newSession(clearWrite = false) {
    if (clearWrite) {
      setWriteCheck(null);
      setError('');
    } else if (!unresolvedWrite.current) {
      setError('');
    }
    remember();
    selection.current.abort();
    runs.load('',[]);
    attachments.clear();
    setCurrent(null);
    setPending(false);
    setFilter({lifecycle:'active', search:'', page:1});
  }

  function clearDeletedSession(sessionId: string) {
    runs.forget(sessionId);
    delete savedConfigs.current[sessionId];
    setDrafts(prev => {
      const copy = { ...prev };
      delete copy[sessionId];
      return copy;
    });
    newSession(true);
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
        if (current?.session_id === check.sessionId) {
          clearDeletedSession(check.sessionId);
        } else {
          runs.forget(check.sessionId);
          delete savedConfigs.current[check.sessionId];
          setDrafts(prev => { const copy = { ...prev }; delete copy[check.sessionId]; return copy; });
          setWriteCheck(null);
          setPending(false);
        }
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

  async function request(method: 'POST'|'GET'|'PATCH'|'DELETE', sessionId: string, body?: Create | Change) {
    if (!projectId || !activeEnabled || runningWrite.current || (method !== 'GET' && writeCheck)) return false;
    if (method !== 'GET') runningWrite.current = { method, sessionId, requestId: null, verified: false };
    const {generation, signal} = selection.current.next();
    const path = sessionId ? root + '/' + encodeURIComponent(sessionId) + '?' + new URLSearchParams({project_id:projectId}) : root;
    setPending(true);
    if (method !== 'GET' || !unresolvedWrite.current) setError('');
    const result = await apiRequest<Item>(path, {method, signal, body, cache:'no-store'});
    if (!selection.current.isCurrent(generation) || result.aborted) return false;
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
        return {...prev,[row.session_id]:{...savedDraft,text:''}};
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
        const { text, skills } = prev[id] ?? draft;
        if (method === 'POST') delete next[''];
        next[row.session_id] = {
          text, skills, agent: row.agent_runner, model: row.model_id,
          level: row.thinking_level ?? undefined, dialect: row.dialect ?? undefined,
        };
        return next;
      });
    }
    if (method !== 'GET' || row.lifecycle !== filter.lifecycle) setFilter({lifecycle:row.lifecycle, search:'', page:1});
    return row;
  }
  async function revokeShare(shareId:string) {
    if (!current || !projectId || pending) return;
    const {signal} = selection.current.next();
    setPending(true);
    setError('');
    const result = await apiRequest<Schema['ShareItem']>(sharePath(projectId,shareId),{
      method:'DELETE',signal,cache:'no-store',onUnauthorized,
    });
    if (signal.aborted) return;
    setPending(false);
    if (result.ok && result.data?.project_id===projectId && result.data.share_id===shareId) {
      setCurrent({...current,shares:current.shares?.filter(s=>s.share_id!==shareId)});
      return true;
    } else {
      if (result.httpStatus===403) runs.revoke();
      setError('未能确认撤销，请重新打开会话核对。');
    }
  }

  return { shareId, remember, revokeShare, attachments, runs, onUnauthorized, current, draft, setDraft, history, filter, setFilter, historyError, pending, error,
    retry: () => setRevision(n => n+1), writeCheck,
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
  const {history, historyError, filter, setFilter, retry, current, pending} = useChatSessions();
  return <div className="mt-2 space-y-2 text-[13px]">
    <div className="flex gap-1">
      {['active','archived'].map(value => <button key={value} type="button"
        className="rounded-lg px-2 py-1 aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)]"
        aria-pressed={filter.lifecycle===value} onClick={()=>setFilter({...filter, page:1, lifecycle:value})}>
        {value === 'active' ? '活跃' : '已归档'}
      </button>)}
    </div>
    <input type="search" maxLength={128} aria-label="搜索会话" placeholder="搜索会话" value={filter.search}
      className="w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2 py-1.5"
      onChange={event=>setFilter({...filter,page:1,search:event.target.value})}/>
    {historyError ? <p>{historyError} <button className="underline" onClick={retry}>重试列表</button></p>
      : !history ? <p>正在读取会话…</p> : !history.items.length ?
        <p className="px-2 text-[var(--muted)]">{filter.search ? '没有匹配的会话' : filter.lifecycle==='active' ? '暂无活跃会话' : '暂无归档会话'}</p>
      : history.items.map(row => <button key={row.session_id} type="button" title={row.title}
          aria-pressed={current?.session_id===row.session_id} disabled={pending}
          className="block w-full truncate rounded-lg px-2 py-1.5 text-left hover:bg-[var(--hover)] aria-pressed:bg-[var(--tint)]"
          onClick={()=>open(row.session_id)}>{row.title}</button>)}
    {history && (history.total_pages>1 || filter.page>1) && <div className="flex justify-between">
      <button disabled={filter.page===1} onClick={()=>setFilter({...filter,page:filter.page-1})}>上一页</button>
      <span>{filter.page} / {history.total_pages}</span>
      <button disabled={filter.page>=history.total_pages} onClick={()=>setFilter({...filter,page:filter.page+1})}>下一页</button>
    </div>}
  </div>;
}
