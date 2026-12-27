import { locateSemanticField } from '../components/SemanticFile';
import type { DistillationProposalDetail, PatchDraftRequest, ProposalFileSnapshot } from './distillationApi';

type Detail = Pick<DistillationProposalDetail, 'files'>;
type FieldEdit = { ref: string; key: string; sha: string; text: string };
type FileDraft = {
  fieldEdits: Record<string, FieldEdit>;
  rawContent?: string;
  baseSha: string;
  mode?: 'structured' | 'source';
};
export type ReviewDraftState = Record<string, FileDraft>;
type PatchFiles = NonNullable<PatchDraftRequest['files']>;
export const fieldEditId = (ref: string, key: string) => JSON.stringify([ref, key]);
const pretty = (value: unknown) => JSON.stringify(value, null, 2);

export function createEmptyDraft(): ReviewDraftState { return {}; }
export function clearDraft(): ReviewDraftState { return createEmptyDraft(); }

export function setFieldEdit(draft: ReviewDraftState, edit: FieldEdit & ({ path: string } | { filePath: string })): ReviewDraftState {
  const path = 'path' in edit ? edit.path : edit.filePath;
  const { ref, key, sha, text } = edit;
  const file = draft[path];
  const fieldEdits = { ...file?.fieldEdits, [fieldEditId(ref, key)]: { ref, key, sha, text } };
  const nextBaseSha = !sha || (file?.baseSha !== undefined && file.baseSha !== sha) ? '' : sha;
  return { ...draft, [path]: { ...file, fieldEdits, baseSha: nextBaseSha, mode: 'structured' } };
}
export function undoFileEdit(draft: ReviewDraftState, filePath: string): ReviewDraftState {
  const next = { ...draft };
  delete next[filePath];
  return next;
}
export function undoFieldEdit(draft: ReviewDraftState, filePath: string, ref: string, key: string): ReviewDraftState {
  const file = draft[filePath];
  const id = fieldEditId(ref, key);
  if (!file || !Object.hasOwn(file.fieldEdits, id)) return draft;
  const fieldEdits = { ...file.fieldEdits };
  delete fieldEdits[id];
  if (Object.keys(fieldEdits).length) return { ...draft, [filePath]: { ...file, fieldEdits } };
  return file.rawContent === undefined
    ? undoFileEdit(draft, filePath)
    : setFileSourceEdit(draft, filePath, file.rawContent, file.baseSha);
}
// Source input is the complete editor buffer, including any edits already shown in the preview.
// baseSha is required to bind the source edit to content_sha256 so stale source drafts never overwrite newer revisions.
export function setFileSourceEdit(
  draft: ReviewDraftState,
  filePath: string,
  rawContent: string,
  baseSha: string,
): ReviewDraftState {
  const priorSha = draft[filePath]?.baseSha;
  const resolvedSha = typeof baseSha === 'string' && baseSha.length > 0 && (priorSha === undefined || priorSha === baseSha)
    ? baseSha
    : '';
  return {
    ...draft,
    [filePath]: {
      fieldEdits: {},
      rawContent,
      baseSha: resolvedSha,
      mode: 'source',
    },
  };
}

function uniqueFile(detail: Detail, path: string) {
  const matches = detail.files.filter(file => file.file_path === path);
  return matches.length === 1 ? matches[0] : undefined;
}
function locate(detail: Detail, file: ProposalFileSnapshot, doc: ProposalFileSnapshot['structured_doc'], ref: string, key: string) {
  if (file.layer === 'knowledge') {
    if (ref && file.structured_doc.ref === ref && key === 'markdown') return { owner: doc, key, apply: undefined };
    return;
  }
  const ontologies = detail.files.filter(f => f.layer === 'ontology' && f.operation !== 'delete').map(f => f.structured_doc);
  return locateSemanticField(doc, ref, key, ontologies);
}
function sourceDoc(file: ProposalFileSnapshot, raw?: string): ProposalFileSnapshot['structured_doc'] {
  if (file.layer === 'knowledge') return { markdown: raw ?? file.yaml_content };
  if (raw === undefined || raw === file.yaml_content) return structuredClone(file.structured_doc);
  // Structured previews round-trip as JSON. Never overwrite free-form YAML with an older snapshot.
  const parsed: unknown = JSON.parse(raw);
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('需要对象');
  return parsed as Record<string, unknown>;
}
export function getEffectiveFieldText(detail: Detail, draft: ReviewDraftState, filePath: string, ref: string, key: string): string {
  const state = draft[filePath];
  const edit = state?.fieldEdits[fieldEditId(ref, key)];
  if (edit) return edit.text;
  const file = uniqueFile(detail, filePath);
  if (!file || file.operation === 'delete') return '';
  try {
    const target = locate(detail, file, sourceDoc(file, state?.rawContent), ref, key);
    if (!target) return '';
    const value = target.owner[target.key];
    return typeof value === 'string' ? value : pretty(value);
  } catch { return ''; }
}

type Preview = { content: string; parseError?: string; dirty: boolean };
type Materialized = Preview & { structured_doc?: ProposalFileSnapshot['structured_doc'] };
function materialize(detail: Detail, file: ProposalFileSnapshot | undefined, state?: FileDraft): Materialized {
  const edits = Object.values(state?.fieldEdits ?? {});
  const raw = state?.rawContent;
  const original = file?.yaml_content ?? '';
  const invalid = (parseError: string, content = raw ?? original): Materialized => ({
    content: [content, ...edits.map(edit => `${edit.ref} · ${edit.key}\n${edit.text}`)].join('\n'),
    parseError, dirty: true,
  });
  if (!file) return invalid('文件不存在或路径重复，请重新核对。');
  if (!state) return { content: original, dirty: false };
  if (file.operation === 'delete') return invalid('不能修改已删除的文件。');
  if (!state.baseSha || state.baseSha !== file.content_sha256) {
    return invalid('文件摘要不匹配，请重新核对修订。');
  }
  if (!edits.length) return { content: raw ?? original, dirty: raw !== undefined && raw !== original };
  if (edits.some(edit => !edit.sha || edit.sha !== file.content_sha256)) return invalid('文件摘要不匹配，请重新核对修订。');
  let doc;
  try { doc = sourceDoc(file, raw); }
  catch { return invalid('无法在当前源码中定位字段，请核对源码或使用 JSON 对象。'); }
  const markdown = file.layer === 'knowledge';
  for (const edit of edits) {
    const target = locate(detail, file, doc, edit.ref, edit.key);
    if (!target) return invalid(`字段 ${edit.key} 无法唯一定位。`);
    const { owner, key, apply } = target;
    let value: unknown = edit.text;
    if (typeof owner[key] !== 'string') {
      try { value = JSON.parse(edit.text); }
      catch { return invalid(`字段 ${edit.key} 需要合法 JSON。`, pretty(doc)); }
    }
    if (apply) {
      if (!apply(value)) return invalid(`字段 ${edit.key} 的值不符合约束。`);
    } else owner[key] = value;
  }
  if (markdown) return { content: String(doc.markdown), dirty: doc.markdown !== original };
  const content = pretty(doc);
  if (raw === undefined && content === pretty(file.structured_doc)) return { content: original, dirty: false };
  return { content, dirty: content !== original, structured_doc: doc };
}
export function getEffectiveFilePreview(detail: Detail, draft: ReviewDraftState, filePath: string): Preview {
  const { content, dirty, parseError } = materialize(detail, uniqueFile(detail, filePath), draft[filePath]);
  return { content, dirty, parseError };
}
export function getDirtyFilePaths(detail: Detail, draft: ReviewDraftState): string[] {
  return Object.keys(draft).filter(path => getEffectiveFilePreview(detail, draft, path).dirty);
}
export function isDraftDirty(detail: Detail, draft: ReviewDraftState): boolean {
  return Object.keys(draft).some(path => getEffectiveFilePreview(detail, draft, path).dirty);
}
export function buildPatchFilesPayload(detail: Detail, draft: ReviewDraftState):
  { ok: true; files: PatchFiles } | { ok: false; error: string } {
  const paths = new Set(detail.files.map(file => file.file_path));
  if (paths.size !== detail.files.length || Object.keys(draft).some(path => !paths.has(path)))
    return { ok: false, error: '文件不存在或路径重复，请重新核对。' };
  const files: PatchFiles = [];
  for (const file of detail.files) {
    const { file_path, operation } = file;
    const result = materialize(detail, file, draft[file_path]);
    if (result.parseError) return { ok: false, error: `${file_path} · ${result.parseError}` };
    if (operation === 'delete') files.push({ file_path, operation });
    else files.push({ file_path, operation: operation === 'create' ? 'create' : 'update',
      ...(result.structured_doc ? { structured_doc: result.structured_doc } : { yaml_content: result.content }) });
  }
  return { ok: true, files };
}

type DiffLine = { type: 'context' | 'add' | 'del'; text: string; oldLine?: number; newLine?: number };
export function computeLineDiff(beforeText: string, afterText: string): DiffLine[] {
  const lines = (text: string) => text ? text.split(/\r?\n/) : [];
  const before = lines(beforeText), after = lines(afterText);
  const result: DiffLine[] = [];
  let i = 0, j = 0;
  const context = () => result.push({ type: 'context', text: before[i], oldLine: ++i, newLine: ++j });
  const del = () => result.push({ type: 'del', text: before[i], oldLine: ++i });
  const add = () => result.push({ type: 'add', text: after[j], newLine: ++j });
  let end = before.length, nextEnd = after.length;
  while (i < end && j < nextEnd && before[i] === after[j]) context();
  while (end > i && nextEnd > j && before[end - 1] === after[nextEnd - 1]) { end--; nextEnd--; }
  if (Math.max(before.length, after.length) > 800) {
    while (i < end) del();
    while (j < nextEnd) add();
  } else {
    const lcs = Array.from({ length: end + 1 }, () => new Uint16Array(nextEnd + 1));
    for (let a = end - 1; a >= i; a--) {
      for (let b = nextEnd - 1; b >= j; b--)
        lcs[a][b] = before[a] === after[b] ? 1 + lcs[a + 1][b + 1] : Math.max(lcs[a + 1][b], lcs[a][b + 1]);
    }
    while (i < end || j < nextEnd) {
      if (i < end && j < nextEnd && before[i] === after[j]) context();
      else if (j === nextEnd || (i < end && lcs[i + 1][j] >= lcs[i][j + 1])) del();
      else add();
    }
  }
  while (i < before.length) context();
  return result;
}
