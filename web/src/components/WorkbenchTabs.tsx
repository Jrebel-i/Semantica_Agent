import {useId, type ReactNode} from 'react';

export function WorkbenchTabs({label, tabs, active, select, disabled, testPrefix, aside, children}: {
  label:string; tabs:Record<string,string>; active:string; select:(id:string)=>boolean|void;
  disabled?:boolean; testPrefix?:string; aside?:ReactNode; children:ReactNode;
}) {
  const id=useId();
  const keys=Object.keys(tabs);
  return <>
    <div className="flex items-end justify-between gap-3 border-b border-[var(--line)]">
      <div role="tablist" aria-label={label} className="flex min-w-0 max-w-full gap-1 overflow-x-auto text-[14px]">
      {keys.map((key,index)=><button key={key} type="button" role="tab" id={`${id}-${key}`}
        data-testid={testPrefix && testPrefix+key} aria-selected={key===active} aria-controls={id}
        tabIndex={key===active?0:-1} disabled={disabled}
        onClick={()=>{ if(select(key)===false) document.getElementById(`${id}-${active}`)?.focus(); }}
        className="relative min-h-[42px] shrink-0 rounded-t-lg px-3 text-[var(--sub)] transition-colors duration-150 after:absolute after:inset-x-2 after:bottom-0 after:h-[3px] after:rounded-t-full hover:bg-[var(--tint2)] focus-visible:-outline-offset-2 aria-selected:font-semibold aria-selected:text-[var(--accent)] aria-selected:after:bg-[var(--accent)]"
        onKeyDown={event=>{
          const next={ArrowLeft:index-1,ArrowRight:index+1,Home:0,End:keys.length-1}[event.key];
          if(next===undefined) return;
          event.preventDefault();
          const target=keys[(next+keys.length)%keys.length];
          if(select(target)!==false) document.getElementById(`${id}-${target}`)?.focus();
        }}>{tabs[key]}</button>)}
      </div>
      {aside}
    </div>
    <div id={id} role="tabpanel" tabIndex={0} aria-labelledby={`${id}-${active}`} className="min-w-0 space-y-4 [overflow-wrap:anywhere]">{children}</div>
  </>;
}
