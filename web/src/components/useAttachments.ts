import type { components } from '../api/schema.generated';
import { useEffect, useRef, useState } from 'react';
import { apiRequest, RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';

type Attachment = components['schemas']['AttachmentItem'];

function validList(items:Attachment[]) {
  const ids = new Set<string>();
  let total = 0;
  if (!Array.isArray(items) || items.length>5) return false;
  for (const file of items) {
    if (!file || typeof file.attachment_id!=='string' || !file.attachment_id || ids.has(file.attachment_id) ||
        typeof file.filename!=='string' || !file.filename ||
        !['text/plain','text/csv','text/markdown','image/png'].includes(file.media_type) ||
        !Number.isSafeInteger(file.size_bytes) || file.size_bytes<1 || file.size_bytes>256*1024) return false;
    ids.add(file.attachment_id);
    total += file.size_bytes;
  }
  return total<=512*1024;
}

export function useAttachments(projectId:string|null, onUnauthorized:ApiRequestOptions['onUnauthorized'], revoke:()=>void) {
  const [items,setItems] = useState<Attachment[]>([]);
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState('');
  const [unknown,setUnknown] = useState(false);
  const guard = useRef(new RequestGenerationGuard());
  useEffect(()=>{
    const requests = guard.current;
    return ()=>requests.abort();
  },[]);

  function clear() {
    guard.current.abort();
    setItems([]);
    setBusy(false);
    setError('');
    setUnknown(false);
  }

  function validate(file:File, vision:boolean) {
    let issue = '';
    if (!file.size) issue = '附件不能为空';
    else if (file.size>256*1024) issue = '单个附件不能超过 256 KiB';
    else if (items.length>=5) issue = '最多选择 5 个附件';
    else if (items.reduce((sum,a)=>sum+a.size_bytes,file.size)>512*1024) issue = '附件合计不能超过 512 KiB';
    else if (!/\.(txt|csv|md|png)$/i.test(file.name)) issue = '请选择文本、CSV、Markdown 或 PNG 文件。';
    else if (/\.png$/i.test(file.name) && !vision) issue = '当前模型不支持图片。';
    setError(issue);
    return !issue;
  }

  async function request(id:string, method:'POST'|'GET'|'DELETE', file?:File, attachmentId?:string) {
    const {signal} = guard.current.next();
    setBusy(true);
    setError('');
    const path = '/api/v1/chat/sessions/'+encodeURIComponent(id)+'/attachments'+
      (attachmentId?'/'+encodeURIComponent(attachmentId):'')+'?'+new URLSearchParams({project_id:projectId!});
    const form = file ? new FormData() : undefined;
    if (file) form?.set('file',file);
    const response = await apiRequest<Attachment|components['schemas']['Drafts']>(path,{
      method,signal,onUnauthorized,body:form,cache:'no-store',
    });
    if (signal.aborted) return;
    setBusy(false);
    if ([401,403].includes(response.httpStatus) || (response.httpStatus===404 && method!=='DELETE')) {
      clear();
      revoke();
      return;
    }
    const result = response.data;
    if (response.ok && result && typeof result==='object') {
      if (method==='GET' && 'items' in result && validList(result.items)) {
        setItems(result.items);
        setUnknown(false);
        return;
      }
      if ('attachment_id' in result && result.attachment_id) {
        if (method==='POST' && result.filename===file?.name && validList([...items,result])) {
          setItems(prev=>[...prev,result]);
          return;
        }
        if (method==='DELETE' && result.attachment_id===attachmentId) {
          setItems(prev=>prev.filter(a=>a.attachment_id!==attachmentId));
          return;
        }
      }
    }
    if (method==='POST' && [413,422].includes(response.httpStatus)) {
      setError('附件未上传，请检查格式、内容和大小。');
      return;
    }
    setUnknown(true);
    setError('无法确认附件状态，请重新加载。');
  }

  function load(id:string) {
    clear();
    void request(id,'GET');
  }
  return {pause: () => guard.current.abort(), items,busy,error,unknown,clear,load,validate,upload:(id:string,file:File)=>request(id,'POST',file),
    remove:(id:string,attachmentId:string)=>request(id,'DELETE',undefined,attachmentId)};
}
