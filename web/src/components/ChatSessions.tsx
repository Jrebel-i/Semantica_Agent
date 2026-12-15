import {useAttachments} from './useAttachments';
import {useChatRuns} from './useChatRuns';
import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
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
  enabled: boolean;
  onUnauthorized: ApiRequestOptions['onUnauthorized'];
};
const root = '/api/v1/chat/sessions';

export function sharePath(projectId:string, shareId:string, clone=false) {
  return '/api/v1/chat/shares/'+encodeURIComponent(shareId)+(clone?'/clone':'')+'?'+new URLSearchParams({project_id:projectId});
}

function useSessions({projectId, scope, enabled, onUnauthorized, shareId}: Props) {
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
  const id = current?.session_id ?? '';
  const draft: Draft = drafts[id] ?? { text: '', agent: current?.agent_runner, model: current?.model_id,
    level: current?.thinking_level ?? undefined, dialect: current?.dialect ?? undefined };
  function setDraft(value: Draft, sessionId=id) {
    setDrafts(prev => ({ ...prev, [sessionId]: value }));
  }

  useEffect(() => {
    if (!enabled || !projectId) return;
    const guard = listing.current;
    const {generation, signal} = guard.next();
    const params = new URLSearchParams({project_id: projectId, ...filter, page: String(filter.page), page_size: '10'});
    setHistory(null);
    setHistoryError('');
    void apiRequest<Page>(root + '?' + params, {signal}).then(res => {
      if (!guard.isCurrent(generation) || res.aborted) return;
      if (res.kind === 'forbidden') runs.revoke();
      if (res.kind === 'unauthorized') onUnauthorized?.(res);
      const data = res.data;
      if (!res.ok || !data || !Array.isArray(data.items) || data.items.some(row => row.project_id !== projectId)) {
        setHistoryError(res.kind === 'forbidden' ? '无权查看会话' : '会话列表加载失败');
      } else {
        setHistory(data);
      }
    });
    return () => guard.abort();
  }, [enabled, projectId, filter, revision, onUnauthorized]);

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

  useEffect(() => {
    if (!enabled || !projectId || current) return;
    let saved;
    try {
      saved = sessionStorage.getItem(storageKey);
    } catch {
      return;
    }
    if (saved) void request('GET', saved);
  }, [enabled, projectId, storageKey]);

  function newSession() {
    remember();
    selection.current.abort();
    runs.load('',[]);
    attachments.clear();
    setCurrent(null);
    setError('');
    setPending(false);
    setFilter({lifecycle:'active', search:'', page:1});
  }

  async function request(method: 'POST'|'GET'|'PATCH'|'DELETE', sessionId: string, body?: Create | Change) {
    if (!projectId) return false;
    const {generation, signal} = selection.current.next();
    const path = sessionId ? root + '/' + encodeURIComponent(sessionId) + '?' + new URLSearchParams({project_id:projectId}) : root;
    setPending(true);
    setError('');
    const result = await apiRequest<Item>(path, {method, signal, body, cache:'no-store'});
    if (!selection.current.isCurrent(generation) || result.aborted) return false;
    setPending(false);
    if (result.kind === 'unauthorized') onUnauthorized?.(result);
    const row = result.data;
    if (!result.ok || !row?.session_id || row.project_id !== projectId || (sessionId && row.session_id !== sessionId)) {
      if ([401,403,404].includes(result.httpStatus) && sessionId===id) runs.revoke();
      if (result.httpStatus === 404 && !current) remember();
      setError(result.ok ? '会话信息不匹配，请重新选择。' : result.message || '会话操作失败，请重试。');
      return false;
    }
    if (method === 'DELETE') {
      runs.forget(sessionId);
      setDrafts(prev => {
        const copy = {...prev};
        delete copy[sessionId];
        return copy;
      });
      newSession();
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
    retry: () => setRevision(n => n+1), newSession,
    open: (sessionId:string) => request('GET', sessionId),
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

export function SessionHistory({close}: {close: () => void}) {
  const {history, historyError, filter, setFilter, retry, open, current, pending} = useChatSessions();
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
          onClick={()=>{void open(row.session_id);close();}}>{row.title}</button>)}
    {history && (history.total_pages>1 || filter.page>1) && <div className="flex justify-between">
      <button disabled={filter.page===1} onClick={()=>setFilter({...filter,page:filter.page-1})}>上一页</button>
      <span>{filter.page} / {history.total_pages}</span>
      <button disabled={filter.page>=history.total_pages} onClick={()=>setFilter({...filter,page:filter.page+1})}>下一页</button>
    </div>}
  </div>;
}
