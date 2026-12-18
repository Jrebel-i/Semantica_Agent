import {useLayoutEffect,useRef} from 'react';

// At lg the list remains visible and keyboard focus can stay in it.
export function useDetailFocus(selectedId:string|null) {
  const back=useRef<HTMLButtonElement>(null);
  const filter=useRef<HTMLInputElement>(null);
  const origin=useRef<HTMLButtonElement|null>(null);
  const previous=useRef<string|null>(null);
  useLayoutEffect(()=>{
    const from=previous.current;
    previous.current=selectedId;
    if(window.innerWidth>=1024) return;
    if(selectedId) back.current?.focus();
    else if(from) {
      const row=origin.current;
      (row?.isConnected && row.dataset.rowId===from ? row : filter.current)?.focus({preventScroll:true});
      origin.current=null;
    }
  },[selectedId]);
  return {back,filter,origin};
}
