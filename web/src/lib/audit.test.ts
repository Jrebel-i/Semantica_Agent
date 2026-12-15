import {expect,it} from 'vitest';
import {validAuditPage,type AuditPage} from './audit';

const item={audit_id:'a',category:'iam',request_id:'r',action:'grant',outcome:'success',
  actor_user_id:'user',project_id:null,target_id:null,release_id:null,created_at:'2026-01-01T00:00:00Z'};
const page={cutoff:'snap',total_pages:1,items:[item],page:1,page_size:20,total:1,traces_dropped:0};
it.each([
  [page,true],[{...page,items:[],total:0,total_pages:0},true],[{...page,page:2},false],
  [{...page,cutoff:' '},false],[{...page,cutoff:null},false],[{...page,total_pages:2},false],
  [{...page,page_size:0},false],[{...page,traces_dropped:-1},false],[{...page,total:null},false],
  [{...page,items:[null]},false],[{...page,items:[{...item,created_at:'bad'}]},false],
  [{...page,items:[{...item,actor_user_id:undefined}]},false],[{...page,items:[{...item,category:'trace'}]},false],
  [{...page,items:[{...item,action:{}}]},false],[null,false],
])('accepts only the requested audit page and valid metadata %#',(value,ok)=>{
  expect(validAuditPage(value as AuditPage|null,1)).toBe(ok);
});
