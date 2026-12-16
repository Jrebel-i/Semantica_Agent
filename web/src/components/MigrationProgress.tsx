import {field,type Run} from './useMigration';

const phases:Record<string,string>={
  queued:'排队或分析中',pausing:'正在暂停',paused:'已暂停',cancelled:'已取消',merged:'已归并',
  discovered:'已发现',blocked:'待核对',failed:'失败',
};
export function phase(run:Run){
  return phases[run.phase] ?? run.phase;
}
export function Pager({page,pages,change}:{page:number;pages:number;change:(n:number)=>void}){
  return pages>1?<div className="flex flex-wrap items-center justify-between gap-2">
    <button className={field} disabled={page===1} onClick={()=>change(page-1)}>上一页</button>
    <span>第 {page} / {pages} 页</span>
    <button className={field} disabled={page>=pages} onClick={()=>change(page+1)}>下一页</button>
  </div>:null;
}
