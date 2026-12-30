import type {ProposalFileSnapshot} from '../lib/distillationApi';
import {object,records} from './semanticBrowser';

// Match parse_topic: headings separate paragraphs but do not receive a pN anchor.
function paragraphs(text:string) {
  const result:string[]=[];
  let lines:string[]=[];
  for(const line of [...text.split(/\r?\n/),'']) {
    if(line.trim() && !/^ {0,3}#{1,6}[ \t]+.+/.test(line)) lines.push(line);
    else if(lines.length){
      result.push(lines.join('\n'));
      lines=[];
    }
  }
  return result;
}

export function migrationLocations(files:ProposalFileSnapshot[] = []) {
  const paths=new Map<string,ProposalFileSnapshot|null>();
  for(const file of files) paths.set(file.file_path,paths.has(file.file_path) || file.operation==='delete' ? null : file);
  const models=new Map<string,string|undefined>();
  for(const file of paths.values()){
    if(file?.layer!=='semantic' || !/^semantic_models\/[a-z][a-z0-9_]*\.semantic_model\.yaml$/.test(file.file_path)) continue;
    const doc=object(file.structured_doc);
    for(const scope of [doc,...records(doc.datasets)]){
      for(const metric of records(scope.metrics)){
        const extension=records(metric.nonportable_extensions).find(ext=>ext.vendor_name==='SEMANTICA');
        const {ref}=object(extension?.data);
        if(typeof ref==='string') models.set(ref,models.has(ref)?undefined:file.file_path);
      }
    }
  }
  const bodies=new Map<string,string[]>();
  return {
    paragraph(ref:string){
      const match=/^knowledge:([a-z][a-z0-9_]*?)#p([1-9]\d*)$/.exec(ref);
      if(!match) return;
      const path=`knowledge/${match[1].replace('__','/')}.md`;
      const file=paths.get(path);
      if(file?.layer!=='knowledge' || !file.yaml_content) return;
      if(!bodies.has(path)) bodies.set(path,paragraphs(file.yaml_content));
      return {path,text:bodies.get(path)?.[Number(match[2])-1]};
    },
    model(ref?:string|null){
      return ref ? models.get(ref) : undefined;
    },
  };
}
