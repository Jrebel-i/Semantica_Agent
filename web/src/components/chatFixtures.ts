export function draftPng() {
  const bytes = atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=');
  return new File([Uint8Array.from(bytes,c=>c.charCodeAt(0))], 'draft.png', {type:'image/png'});
}

export const pngItem = {attachment_id:'image1',filename:'draft.png',media_type:'image/png',size_bytes:68};
