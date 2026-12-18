import {Pin} from 'lucide-react';
import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';
import {ShareDialog} from './ChatShares';

type Item = components['schemas']['ChatSessionItem'];

export function SessionRow({row,open}:{row:Item;open:(id:string)=>void}) {
  const chat = useChatSessions();
  const trigger = useRef<HTMLButtonElement>(null);
  const [menu,setMenu] = useState(false);
  const [pos,setPos] = useState<{top:number;left:number}>({top:0,left:0});
  const [dialog,setDialog] = useState<'rename'|'delete'|'share'|null>(null);
  const [name,setName] = useState('');
  const sid = row.session_id;
  const active = row.lifecycle==='active';
  const busy = chat.pending || chat.rowPending || !!chat.writeCheck;
  function closeMenu() {
    trigger.current?.focus();
    setMenu(false);
  }
  function toggleMenu() {
    if (menu) {
      setMenu(false);
      return;
    }
    const rect = trigger.current?.getBoundingClientRect();
    if (rect) {
      const width = 168;
      const estimatedHeight = 148;
      const left = Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8));
      const top = rect.bottom + estimatedHeight + 8 > window.innerHeight
        ? Math.max(8, rect.top - estimatedHeight - 4)
        : rect.bottom + 4;
      setPos({top, left});
    }
    setMenu(true);
  }
  useEffect(() => {
    if (!menu) return;
    const dismiss = () => setMenu(false);
    window.addEventListener('scroll', dismiss, true);
    window.addEventListener('resize', dismiss);
    return () => {
      window.removeEventListener('scroll', dismiss, true);
      window.removeEventListener('resize', dismiss);
    };
  }, [menu]);
  return <div className="relative" onBlur={e=>{if (!e.currentTarget.contains(e.relatedTarget)) setMenu(false);}}>
    <div className="flex items-center rounded-lg hover:bg-[var(--hover)]" onKeyDown={e=>{
      if (menu && e.key==='Escape') { e.preventDefault(); closeMenu(); }
    }}>
      <button type="button" title={row.title} aria-pressed={chat.current?.session_id===sid} disabled={chat.pending || chat.rowPending}
        className="flex min-w-0 flex-1 items-center gap-1 rounded-lg px-2 py-1.5 text-left aria-pressed:bg-[var(--tint)]"
        onClick={()=>open(sid)}>
        {row.pinned && <Pin size={13} className="shrink-0 text-[var(--accent)]" aria-label="已置顶"/>}
        <span className="truncate">{row.title}</span>
      </button>
      {chat.writable && !chat.runs.blocked && <button ref={trigger} aria-expanded={menu} aria-label={row.title+'的会话操作'}
        disabled={busy} className="rounded-lg px-2 py-1 hover:bg-[var(--tint)]" onClick={toggleMenu}>…</button>}
    </div>
    {menu && <div role="group" aria-label="会话操作" style={{top: pos.top, left: pos.left}}
      className="wb-session-popup fixed z-40 grid w-[168px] grid-cols-2 gap-1 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-2 [&>button]:rounded-lg [&>button]:py-2 [&>button:hover]:bg-[var(--hover)]"
      onKeyDown={e=>{if (e.key==='Escape') {e.preventDefault();closeMenu();}}}
      onClick={closeMenu}>
      {active && <>
        <button onClick={()=>void chat.changeFor(sid,{pinned:!row.pinned})}>{row.pinned?'取消置顶':'置顶'}</button>
        <button onClick={()=>setDialog('share')}>分享</button>
        <button onClick={()=>{setName(row.title);setDialog('rename');}}>改名</button>
      </>}
      {!active && <button onClick={()=>setDialog('share')}>管理链接</button>}
      <button onClick={()=>void chat.changeFor(sid,{lifecycle:active?'archived':'active'})}>{active?'归档':'恢复'}</button>
      <button className="text-red-700 dark:text-red-300" onClick={()=>setDialog('delete')}>删除</button>
    </div>}
    {dialog==='share' && <ShareDialog target={row} close={()=>setDialog(null)}/>}
    <AccessibleModal open={dialog==='rename'||dialog==='delete'} title={dialog==='rename'?'会话改名':'永久删除会话？'}
      onClose={()=>{if (!busy) setDialog(null);}}>
      <form className="space-y-4" onSubmit={async e=>{
        e.preventDefault();
        if (busy) return;
        const result = dialog==='rename'?await chat.changeFor(sid,{title:name.trim()}):await chat.removeFor(sid);
        if (result?.applied) setDialog(null);
      }}>
        {dialog==='rename'?<input data-initial-focus aria-label="新名称" className="w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2"
          maxLength={128} value={name} onChange={e=>setName(e.target.value)}/>:
          <p className="break-all">将永久删除「{row.title}」及草稿，已分享的链接也将失效。此操作无法撤销。</p>}
        {chat.rowError && <p role="alert">{chat.rowError}</p>}
        <div className="flex justify-end gap-4">
          <button type="button" disabled={busy} onClick={()=>setDialog(null)}>取消</button>
          <button disabled={busy || (dialog==='rename' && !name.trim())} className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white">
            {dialog==='rename'?'保存名称':'确认永久删除'}
          </button>
        </div>
      </form>
    </AccessibleModal>
  </div>;
}
