import {useEffect, useLayoutEffect, useRef, useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest, RequestGenerationGuard} from '../lib/apiClient';
import type {Turn} from '../lib/chatRun';
import {buildWorkbenchPath, chatShareId} from '../lib/routes';
import {AccessibleModal} from './AccessibleModal';
import {sharePath, useChatSessions} from './ChatSessions';

type Schema = components['schemas'];
type Item = Schema['ChatSessionItem'];
type Share = Schema['ShareItem'];
type Preview = Schema['SharePreview'];
type Round = {message_id:string; release?:string; number:number};
import {Button} from './ui/Button';
import {Panel} from './ui/Panel';
import {Notice} from './ui/Notice';
import {SelectField} from './ui/FormControls';
import {StatusBadge} from './ui/StatusBadge';
import {Toolbar} from './ui/Toolbar';

export function SummaryText({summary}:{summary:Schema['SharedSummary']}) {
  return <Panel variant="subtle" className="space-y-3 text-base leading-7 [overflow-wrap:anywhere]">
    <p className="whitespace-pre-wrap font-semibold">{summary.question_summary}</p>
    <p className="whitespace-pre-wrap border-t border-[var(--line)] pt-3">{summary.answer_summary}</p>
    <StatusBadge tone="neutral" className="whitespace-normal">发布版本 {summary.release_id}</StatusBadge>
  </Panel>;
}

function validShares(row:Item) {
  return (row.shares ?? []).filter(s=>s.project_id===row.project_id && Date.parse(s.expires_at)>Date.now() &&
    !!s.share_id && chatShareId('?'+new URLSearchParams({share:s.share_id}))===s.share_id);
}

function address(share:Share) {
  const url = new URL(buildWorkbenchPath({projectId:share.project_id,view:'ask'}),window.location.origin);
  url.searchParams.set('share',share.share_id);
  return url.href;
}

type Props = {target:Item; turns?:Turn[]; messageId?:string; close:()=>void};
export function ShareDialog({target,turns,messageId,close}:Props) {
  const {projectName,onUnauthorized,changeFor,syncShares,unverifiedShares,rowPending,retry,runs} = useChatSessions();
  const manageOnly = target.lifecycle==='archived';
  const {project_id:pid,session_id:sid} = target;
  const path = '/api/v1/chat/sessions/'+encodeURIComponent(sid);
  const query = '?'+new URLSearchParams({project_id:pid});
  const guard = useRef(new RequestGenerationGuard());
  const clipboardGuard = useRef(new RequestGenerationGuard());
  const [denied,setDenied] = useState(false);
  const [rounds,setRounds] = useState<Round[]|null>(null);
  const [mid,setMid] = useState('');
  const [preview,setPreview] = useState<Preview|null>(null);
  const [days,setDays] = useState<1|7|30>(7);
  const [links,setLinks] = useState<Share[]>([]);
  const [manage,setManage] = useState(manageOnly);
  const [unconfirmed,setUnconfirmed] = useState<string|null>(null);
  const [previewFailed,setPreviewFailed] = useState(false);
  const [notice,setNotice] = useState('');
  const [problem,setProblem] = useState('');
  const [revision,setRevision] = useState(0);
  const [reload,setReload] = useState(0);
  const [confirm,setConfirm] = useState<Share|null>(null);
  const [revoking,setRevoking] = useState(false);
  const [focus,setFocus] = useState<number|null>(null);
  const list = useRef<HTMLDivElement>(null);
  const compose = useRef<HTMLButtonElement>(null);
  const empty = useRef<HTMLParagraphElement>(null);
  const autoSelect = useRef(!messageId);
  const changed = useRef(false);
  const busy = revoking || rowPending;
  const round = rounds?.find(r=>r.message_id===mid);

  async function readSession(signal:AbortSignal) {
    const result = await apiRequest<Item>(path+query,{signal,cache:'no-store',onUnauthorized});
    const forbidden = result.kind==='forbidden' || result.httpStatus===403 || result.httpStatus===401;
    const row = result.data;
    if (!result.ok || row?.project_id!==pid || row.session_id!==sid ||
        (row.lifecycle!=='active' && row.lifecycle!=='archived')) return {row:null,forbidden};
    return {row,forbidden:false};
  }

  function clearForbidden() {
    setDenied(true);
    setLinks([]);
    setPreview(null);
    setRounds([]);
    setUnconfirmed(null);
    setConfirm(null);
    syncShares(sid,[]);
    runs.revoke();
    setNotice('');
    setProblem('无权访问该会话的分享链接。');
  }

  useEffect(()=>()=>{clipboardGuard.current.abort();},[]);

  useEffect(()=>{
    const requests = guard.current;
    const {signal} = requests.next();
    async function load() {
      let row = target;
      let source:(Turn|Schema['RunItem'])[];
      const recheck = unverifiedShares.current.has(sid);
      if (turns && !reload && !recheck) source = turns;
      else {
        const {row:detail,forbidden} = await readSession(signal);
        if (signal.aborted) return;
        if (forbidden) return clearForbidden();
        if (!detail || detail.lifecycle!==target.lifecycle || (recheck && !Array.isArray(detail.shares))) {
          setProblem('无法读取目标会话，请重新核对。');
          return;
        }
        row = detail;
        source = row.runs ?? [];
      }
      const items = (manageOnly?[]:source).flatMap((run,i)=>{
        if (run.status!=='completed' || run.is_evaluation || run.content?.trim().startsWith('独立物理核查')) return [];
        const ready = 'events' in run ? run.events?.find(e=>e.event==='session.ready')?.data : undefined;
        if (ready && (ready.session_id!==sid || ready.message_id!==run.message_id || ready.run_id!==run.run_id)) return [];
        const release = 'events' in run ? ready?.release_id : run.release;
        if ('sql' in run && run.sql?.original?.request_type==='physical_check') return [];
        if (typeof release!=='string' || !release || !run.message_id) return [];
        return [{message_id:run.message_id,release,number:i+1}];
      });
      const valid = validShares(row);
      setLinks(valid);
      setManage(manageOnly || ((!messageId || !!reload || recheck) && valid.length>0));
      setRounds(items);
      setMid(messageId ?? items.at(-1)?.message_id ?? '');
      if (reload || recheck) {
        unverifiedShares.current.delete(sid);
        syncShares(sid,valid);
      }
    }
    void load();
    return ()=>requests.abort();
  },[pid,sid,reload,manageOnly]);

  useEffect(()=>{
    if (!round || manage || manageOnly || denied || unverifiedShares.current.has(sid)) return;
    setPreviewFailed(false);
    const requests = guard.current;
    const {signal,generation} = requests.next();
    setPreview(null);
    setProblem('');
    void apiRequest<Preview>(path+'/share-preview'+query,{
      signal,method:'POST',body:{message_id:mid},cache:'no-store',onUnauthorized,
    }).then(result=>{
      if (!requests.isCurrent(generation)) return;
      if (result.kind==='forbidden' || result.httpStatus===403 || result.httpStatus===401) return clearForbidden();
      const value = result.data;
      if (result.code==='CHAT_SHARE_UNSAFE' && autoSelect.current && rounds) {
        const remaining = rounds.filter(r=>r.message_id!==mid);
        const previous = remaining.at(-1);
        if (previous) {
          setRounds(remaining);
          setMid(previous.message_id);
          return;
        }
      }
      autoSelect.current = false;
      if (result.ok && value?.preview_digest && value.release_id===round.release && value.question_summary && value.answer_summary) setPreview(value);
      else {
        setPreviewFailed(true);
        setProblem(result.code==='CHAT_SHARE_UNSAFE'?'本轮没有可安全分享的内容。':'无法核验本轮摘要，请重试。');
      }
    });
    return ()=>requests.abort();
  },[mid,manage,manageOnly,denied,round,revision,rounds]);

  useLayoutEffect(()=>{
    if (focus===null) return;
    const buttons = list.current?.querySelectorAll<HTMLButtonElement>('[data-share-copy]');
    (buttons?.[Math.min(focus,buttons.length-1)] ?? compose.current ?? empty.current)?.focus();
    setFocus(null);
  },[focus]);

  useEffect(()=>{
    if (!links.length) return;
    const expiry = Math.min(...links.map(s=>Date.parse(s.expires_at)));
    const timer = window.setTimeout(()=>{
      const valid = links.filter(s=>Date.parse(s.expires_at)>Date.now());
      setLinks(valid);
      if (unconfirmed && !valid.some(s=>s.share_id===unconfirmed)) setUnconfirmed(null);
    },Math.min(86400000,expiry-Date.now()));
    return ()=>window.clearTimeout(timer);
  },[links,unconfirmed]);

  const [manual,setManual] = useState('');
  useLayoutEffect(()=>{
    if (!manual) return;
    const input = Array.from(list.current?.querySelectorAll('input') ?? []).find(el=>el.value===manual);
    input?.focus();
    input?.select();
    setManual('');
  },[manual]);

  async function copy(share:Share) {
    if (busy || denied || unconfirmed===share.share_id) return;
    if (Date.parse(share.expires_at)<=Date.now()) return setNotice('链接已过期。');
    const {signal} = clipboardGuard.current.next();
    setNotice('');
    try {
      await navigator.clipboard.writeText(address(share));
      if (!signal.aborted) setNotice('分享链接已复制');
    } catch {
      if (signal.aborted) return;
      setNotice('复制失败，请手动复制已选中的链接。');
      setManual(address(share));
    }
  }

  async function create() {
    if (busy || manageOnly || denied || !preview || !round || unverifiedShares.current.has(sid)) return;
    const before = new Set(links.map(s=>s.share_id));
    unverifiedShares.current.add(sid);
    const {signal} = guard.current.next();
    const result = await changeFor(sid,{share:{message_id:mid,preview_digest:preview.preview_digest,expires_days:days}});
    if (signal.aborted) return;
    setPreview(null);
    if (result?.forbidden) {
      unverifiedShares.current.delete(sid);
      return clearForbidden();
    }
    if (result?.code==='CHAT_SHARE_PREVIEW_STALE') {
      unverifiedShares.current.delete(sid);
      setNotice('预览已变化，请重新核对后再生成。');
      setRevision(n=>n+1);
      return;
    }
    if (!result?.row || result.row.lifecycle!=='active' || !Array.isArray(result.row.shares)) {
      if (result && !result.uncertain) unverifiedShares.current.delete(sid);
      setProblem(result?.uncertain?'无法核实生成结果，请先回读链接，避免重复生成。':'生成失败，请重新读取会话。');
      return;
    }
    unverifiedShares.current.delete(sid);
    const valid = validShares(result.row);
    const added = valid.filter(s=>!before.has(s.share_id));
    changed.current = true;
    setLinks(valid);
    setManage(true);
    if (result.uncertain) return setNotice('已回读链接，请核对生成结果，避免重复生成。');
    const [fresh] = added;
    if (added.length!==1 || fresh.release_id!==preview.release_id || fresh.question_summary!==preview.question_summary || fresh.answer_summary!==preview.answer_summary) {
      return setNotice('无法唯一确定新链接，请核对有效链接后手动复制。');
    }
    await copy(fresh);
  }

  function reconcileLinks(share:Share,next:Share[]) {
    unverifiedShares.current.delete(sid);
    setUnconfirmed(null);
    setFocus(links.indexOf(share));
    setLinks(next);
    syncShares(sid,next);
    setNotice(next.some(s=>s.share_id===share.share_id)?'未能确认撤销，回读显示链接仍有效。':'分享链接已撤销');
  }

  async function checkLinks(share:Share) {
    const {signal} = guard.current.next();
    setRevoking(true);
    setNotice('正在核对链接…');
    const {row,forbidden} = await readSession(signal);
    if (signal.aborted) return;
    setRevoking(false);
    if (forbidden) return clearForbidden();
    if (!row || !Array.isArray(row.shares) || row.shares.some(s=>!s || s.project_id!==pid || !s.share_id || chatShareId('?'+new URLSearchParams({share:s.share_id}))!==s.share_id || !Number.isFinite(Date.parse(s.expires_at)))) {
      setUnconfirmed(share.share_id);
      setNotice('未能确认撤销，链接状态未知，请重新核对。');
      return;
    }
    reconcileLinks(share,validShares(row));
  }

  async function revoke(share:Share) {
    const {signal} = guard.current.next();
    unverifiedShares.current.add(sid);
    setRevoking(true);
    const result = await apiRequest<Share>(sharePath(pid,share.share_id),{method:'DELETE',signal,cache:'no-store',onUnauthorized});
    if (signal.aborted) return;
    setConfirm(null);
    if (result.kind==='forbidden' || result.httpStatus===403 || result.httpStatus===401) {
      setRevoking(false);
      return clearForbidden();
    }
    if (!result.ok || result.data?.project_id!==pid || result.data.share_id!==share.share_id) {
      setUnconfirmed(share.share_id);
      return checkLinks(share);
    }
    setRevoking(false);
    reconcileLinks(share,links.filter(s=>s.share_id!==share.share_id));
  }

  function switchView(value:boolean) {
    guard.current.abort();
    clipboardGuard.current.abort();
    setManage(value);
    setPreview(null);
    setNotice('');
    setProblem('');
  }
  return <AccessibleModal open maxWidthClass="max-w-2xl" title={manage?'管理链接':'分享对话'}
    footer={manage ? !manageOnly && !denied && <Button ref={compose} disabled={busy || !!unconfirmed} onClick={()=>switchView(false)}>分享其他轮次</Button> :
      (preview || links.length>0) && <>
        {!!links.length && <Button disabled={busy} onClick={()=>switchView(true)}>管理链接</Button>}
        {preview && <Button variant="primary" disabled={busy} onClick={()=>void create()}>生成并复制链接</Button>}
      </>}
    onClose={()=>{
    if (busy) return;
    close();
    if (changed.current) retry();
  }}>
    <div className="space-y-4 text-sm [overflow-wrap:anywhere]">
      <p className="font-medium text-[var(--sub)]">{projectName ?? pid} · {target.title}</p>
      {notice && <Notice tone={notice==='分享链接已复制' || notice==='分享链接已撤销' ? 'success' : 'warning'}>{notice}</Notice>}
      {problem && <Notice tone="danger">{problem} {!denied && <Button size="sm" onClick={()=>{
        if (previewFailed && round && !unverifiedShares.current.has(sid)) {
          setRevision(n=>n+1);
          return;
        }
        switchView(manageOnly);setRounds(null);setReload(n=>n+1);
      }}>重新读取</Button>}</Notice>}
      {manage ? <div className="space-y-3" ref={list}>
        {links.map(share=><Panel key={share.share_id} className="space-y-3">
          <SummaryText summary={share}/>
          <p>{new Date(share.expires_at).toLocaleString()} 到期</p>
          {unconfirmed!==share.share_id && <input className="wb-field min-h-10" readOnly aria-label="分享链接" value={address(share)} onClick={e=>e.currentTarget.select()}/>}
          <Toolbar actions={unconfirmed===share.share_id ?
            <Button disabled={busy} onClick={()=>void checkLinks(share)}>重新核对链接</Button> :
            <Button variant="danger" disabled={busy || !!unconfirmed} onClick={()=>setConfirm(share)}>撤销分享</Button>}>
            <Button data-share-copy disabled={busy || unconfirmed===share.share_id} onClick={()=>void copy(share)}>复制分享链接</Button>
          </Toolbar>
        </Panel>)}
        {!links.length && !problem && <p ref={empty} tabIndex={-1}>{rounds?'暂无有效链接。':'正在读取链接…'}</p>}
        <AccessibleModal open={!!confirm} title="撤销分享？" tone="danger" onClose={()=>{if (!revoking) setConfirm(null);}}
          footer={<>
            <Button data-initial-focus disabled={revoking} onClick={()=>setConfirm(null)}>取消</Button>
            <Button variant="danger" loading={revoking} onClick={()=>confirm && void revoke(confirm)}>确认撤销</Button>
          </>}>
          <p>链接将立即失效，已克隆的独立会话不受影响。</p>
        </AccessibleModal>
      </div> : <>
        {rounds && rounds.length>1 && <SelectField id="share-round" size="medium" label="选择分享轮次" disabled={busy} value={mid} onChange={e=>{
          autoSelect.current=false;switchView(false);setMid(e.target.value);
        }}>{rounds.map(r=><option key={r.message_id} value={r.message_id}>第 {r.number} 轮</option>)}</SelectField>}
        {preview ? <>
          <SummaryText summary={preview}/>
          <Notice role="note">仅限有问数权限的项目成员登录查看。不含原文、SQL、查询结果、附件、工具轨迹、凭据和后续对话。</Notice>
          <SelectField id="share-expiry" size="medium" label="分享有效期" disabled={busy} value={days} onChange={e=>setDays(Number(e.target.value) as 1|7|30)}>
            {[1,7,30].map(value=><option key={value} value={value}>{value} 天</option>)}
          </SelectField>
        </> : !problem && <p role="status">{rounds && !round?'暂无可分享的已完成问答。':'正在读取分享预览…'}</p>}
      </>}
    </div>
  </AccessibleModal>;
}
