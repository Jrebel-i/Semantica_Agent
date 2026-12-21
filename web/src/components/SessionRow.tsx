import {Archive, ArchiveRestore, MoreHorizontal, Pencil, Pin, Share2, Trash2} from 'lucide-react';
import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';
import {ShareDialog} from './ChatShares';

type Item = components['schemas']['ChatSessionItem'];

const menuItemClass =
  'flex w-full items-center gap-2.5 px-3 py-2 text-left text-[13px] text-[var(--ink)] transition-colors hover:bg-[var(--hover)]';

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
      const width = 192;
      const estimatedHeight = active ? 248 : 172;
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
  const isCurrent = chat.current?.session_id===sid;
  return <div className="relative" onBlur={e=>{if (!e.currentTarget.contains(e.relatedTarget)) setMenu(false);}}>
    <div className={`group flex items-center rounded-lg transition-colors ${isCurrent ? 'bg-[var(--tint)]' : 'hover:bg-[var(--hover)]'}`} onKeyDown={e=>{
      if (menu && e.key==='Escape') { e.preventDefault(); closeMenu(); }
    }}>
      <button type="button" title={row.title} aria-pressed={isCurrent} disabled={chat.pending || chat.rowPending}
        className="flex min-w-0 flex-1 items-center gap-1.5 rounded-lg px-2 py-1.5 text-left text-[13.5px] aria-pressed:font-medium aria-pressed:text-[var(--accent)]"
        onClick={()=>open(sid)}>
        {row.pinned && <Pin size={13} className="shrink-0 text-[var(--accent)]" aria-label="已置顶"/>}
        <span className="truncate">{row.title}</span>
      </button>
      {chat.writable && !chat.runs.blocked && <button ref={trigger} type="button" aria-expanded={menu} aria-label={row.title+'的会话操作'}
        disabled={busy} className="mr-0.5 flex size-7 shrink-0 items-center justify-center rounded-md text-[var(--muted)] transition-colors hover:bg-[var(--tint)] hover:text-[var(--ink)]" onClick={toggleMenu}>
        <MoreHorizontal size={15} aria-hidden="true"/>
      </button>}
    </div>
    {menu && <div role="group" aria-label="会话操作" style={{top: pos.top, left: pos.left}}
      className="wb-session-popup fixed z-40 flex w-[192px] flex-col overflow-hidden rounded-xl border border-[var(--line)] bg-[var(--sheet)] py-1"
      onKeyDown={e=>{if (e.key==='Escape') {e.preventDefault();closeMenu();}}}
      onClick={closeMenu}>
      <div className="truncate border-b border-[var(--line)] px-3 py-1.5 text-xs text-[var(--muted)]" title={row.title}>
        {row.title}
      </div>
      {active && <>
        <button type="button" className={menuItemClass} onClick={()=>void chat.changeFor(sid,{pinned:!row.pinned})}>
          <Pin size={14} className="shrink-0 text-[var(--muted)]" aria-hidden="true"/>{row.pinned?'取消置顶':'置顶'}
        </button>
        <button type="button" className={menuItemClass} onClick={()=>setDialog('share')}>
          <Share2 size={14} className="shrink-0 text-[var(--muted)]" aria-hidden="true"/>分享
        </button>
        <button type="button" className={menuItemClass} onClick={()=>{setName(row.title);setDialog('rename');}}>
          <Pencil size={14} className="shrink-0 text-[var(--muted)]" aria-hidden="true"/>改名
        </button>
      </>}
      {!active && <button type="button" className={menuItemClass} onClick={()=>setDialog('share')}>
        <Share2 size={14} className="shrink-0 text-[var(--muted)]" aria-hidden="true"/>管理链接
      </button>}
      <button type="button" className={menuItemClass} onClick={()=>void chat.changeFor(sid,{lifecycle:active?'archived':'active'})}>
        {active
          ? <Archive size={14} className="shrink-0 text-[var(--muted)]" aria-hidden="true"/>
          : <ArchiveRestore size={14} className="shrink-0 text-[var(--muted)]" aria-hidden="true"/>}
        {active?'归档':'恢复'}
      </button>
      <div className="my-1 border-t border-[var(--line)]"/>
      <button type="button" className="flex w-full items-center gap-2.5 px-3 py-2 text-left text-[13px] text-[var(--danger)] transition-colors hover:bg-[var(--rose)]" onClick={()=>setDialog('delete')}>
        <Trash2 size={14} className="shrink-0" aria-hidden="true"/>删除
      </button>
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
