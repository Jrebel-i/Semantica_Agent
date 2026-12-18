import {useId, type ReactNode} from 'react';

export function WorkbenchTabs({label, tabs, active, select, disabled, testPrefix, children}: {
  label:string; tabs:Record<string,string>; active:string; select:(id:string)=>void;
  disabled?:boolean; testPrefix?:string; children:ReactNode;
}) {
  const id=useId();
  const keys=Object.keys(tabs);
  return <>
    <div role="tablist" aria-label={label} className="flex max-w-full gap-6 overflow-x-auto border-b border-[var(--line)] text-[14px]">
      {keys.map((key,index)=><button key={key} type="button" role="tab" id={`${id}-${key}`}
        data-testid={testPrefix && testPrefix+key} aria-selected={key===active} aria-controls={id}
        tabIndex={key===active?0:-1} disabled={disabled} onClick={()=>select(key)}
        className="shrink-0 py-2 pb-[13px] focus-visible:-outline-offset-2 aria-selected:border-b-[2.5px] aria-selected:border-[var(--accent)] aria-selected:font-semibold aria-selected:text-[var(--accent)]"
        onKeyDown={event=>{
          const next={ArrowLeft:index-1,ArrowRight:index+1,Home:0,End:keys.length-1}[event.key];
          if(next===undefined) return;
          event.preventDefault();
          const target=keys[(next+keys.length)%keys.length];
          document.getElementById(`${id}-${target}`)?.focus();
          select(target);
        }}>{tabs[key]}</button>)}
    </div>
    <div id={id} role="tabpanel" tabIndex={0} aria-labelledby={`${id}-${active}`} className="min-w-0 space-y-4 [overflow-wrap:anywhere]">{children}</div>
  </>;
}
