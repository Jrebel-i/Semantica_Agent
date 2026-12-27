import {Archive, ArchiveRestore, MoreHorizontal, Pencil, Pin, Share2, Trash2} from 'lucide-react';
import {useLayoutEffect, useRef, useState} from 'react';
import type {components} from '../api/schema.generated';
import {ChatSessionDialog} from './ChatSessionDialog';
import {useChatSessions} from './ChatSessions';
import {ShareDialog} from './ChatShares';
import {Button} from './ui/Button';
import {IconButton} from './ui/IconButton';
import {Notice} from './ui/Notice';

type Item = components['schemas']['ChatSessionItem'];
const menuItem = 'w-full shrink-0 justify-start';

export function SessionRow({row,open}:{row:Item;open:(id:string)=>void}) {
  const chat = useChatSessions();
  const trigger = useRef<HTMLButtonElement>(null);
  const popup = useRef<HTMLDivElement>(null);
  const [menu,setMenu] = useState(false);
  const [dialog,setDialog] = useState<'rename'|'delete'|'share'|null>(null);
  const sid = row.session_id;
  const active = row.lifecycle==='active';
  const busy = chat.pending || chat.rowPending || !!chat.writeCheck;
  function closeMenu() {
    trigger.current?.focus({preventScroll:true});
    setMenu(false);
  }
  useLayoutEffect(() => {
    const panel = popup.current;
    const rect = trigger.current?.getBoundingClientRect();
    if (!menu || !panel || !rect) return;
    const margin = 8;
    const gap = 4;
    const {width,height} = panel.getBoundingClientRect();
    const below = window.innerHeight - margin - rect.bottom - gap;
    const above = rect.top - gap - margin;
    const top = below >= height || below >= above ? rect.bottom + gap : rect.top - gap - height;
    panel.style.left = `${Math.max(margin, Math.min(rect.right, window.innerWidth - margin) - width)}px`;
    panel.style.top = `${Math.max(margin, Math.min(top, window.innerHeight - margin - height))}px`;
    const dismiss = (event:Event) => {
      if (event.target instanceof Node && panel.contains(event.target)) return;
      // A scroll queued before opening can arrive after the trigger is already in view.
      const current = trigger.current?.getBoundingClientRect();
      if (event.type==='scroll' && current?.top===rect.top && current.right===rect.right) return;
      setMenu(false);
    };
    window.addEventListener('scroll', dismiss, true);
    window.addEventListener('resize', dismiss);
    return () => {
      window.removeEventListener('scroll', dismiss, true);
      window.removeEventListener('resize', dismiss);
    };
  }, [menu,active]);
  const isCurrent = chat.current?.session_id===sid;
  return <div className="relative" onBlur={e=>{if (!e.currentTarget.contains(e.relatedTarget)) setMenu(false);}}
    onKeyDown={e=>{if (menu && e.key==='Escape') {e.preventDefault();closeMenu();}}}>
    <div className={`flex items-center rounded-lg transition-colors ${isCurrent ? 'bg-[var(--tint)]' : 'hover:bg-[var(--hover)]'}`}>
      <Button variant="ghost" size="sm" title={row.title} aria-pressed={isCurrent} disabled={chat.pending || chat.rowPending}
        className="min-w-0 flex-1 justify-start px-2 text-left font-normal aria-pressed:font-medium aria-pressed:text-[var(--accent)]"
        onClick={()=>open(sid)}>
        {row.pinned && <Pin size={14} className="shrink-0 text-[var(--accent)]" aria-label="已置顶"/>}
        <span className="truncate">{row.title}</span>
      </Button>
      {chat.writable && !chat.runs.blocked && <IconButton ref={trigger} size="sm" aria-expanded={menu} label={row.title+'的会话操作'}
        disabled={busy} onClick={()=>setMenu(value=>!value)}>
        <MoreHorizontal size={16} aria-hidden="true"/>
      </IconButton>}
    </div>
    {menu && <div ref={popup} role="group" aria-label="会话操作"
      className="wb-session-popup fixed z-40 flex max-h-[calc(100dvh-16px)] w-52 max-w-[calc(100vw-16px)] flex-col overflow-y-auto overscroll-contain rounded-xl border border-[var(--line)] bg-[var(--surface-raised)] p-1"
      onClick={event=>{if ((event.target as Element).closest('button')) closeMenu();}}>
      <div className="shrink-0 truncate border-b border-[var(--line)] px-3 py-2 text-sm text-[var(--muted)]" title={row.title}>{row.title}</div>
      {active && <Button variant="ghost" className={menuItem} leadingIcon={<Pin size={16}/>}
        onClick={()=>void chat.changeFor(sid,{pinned:!row.pinned})}>{row.pinned?'取消置顶':'置顶'}</Button>}
      <Button variant="ghost" className={menuItem} leadingIcon={<Share2 size={16}/>}
        onClick={()=>setDialog('share')}>{active?'分享':'管理链接'}</Button>
      {active && <Button variant="ghost" className={menuItem} leadingIcon={<Pencil size={16}/>}
        onClick={()=>setDialog('rename')}>改名</Button>}
      <Button variant="ghost" className={menuItem} leadingIcon={active?<Archive size={16}/>:<ArchiveRestore size={16}/>}
        onClick={()=>void chat.changeFor(sid,{lifecycle:active?'archived':'active'})}>{active?'归档':'恢复'}</Button>
      <div className="my-1 border-t border-[var(--line)]"/>
      <Button variant="danger" className={menuItem} leadingIcon={<Trash2 size={16}/>} onClick={()=>setDialog('delete')}>删除</Button>
    </div>}
    {dialog==='share' && <ShareDialog target={row} close={()=>setDialog(null)}/>}
    {(dialog==='rename'||dialog==='delete') && <ChatSessionDialog action={dialog} title={row.title}
      pending={chat.pending || chat.rowPending} blocked={!!chat.writeCheck} close={()=>setDialog(null)}
      feedback={chat.rowError && <Notice tone="danger">{chat.rowError}</Notice>}
      submit={async name=>(dialog==='rename'?await chat.changeFor(sid,{title:name}):await chat.removeFor(sid))?.applied}/>}
  </div>;
}
