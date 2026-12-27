import type { DistillationProposalDetail as Detail, ProposalFileSnapshot } from './distillationApi';

export const fileKey = (file: ProposalFileSnapshot) => JSON.stringify([file.file_path, file.content_sha256]);

export function isEvidenceOnly(detail: Detail) {
  return Boolean(detail.evidence_only || detail.impact_summary?.evidence_only || detail.commit_status === 'evidence_only');
}

export function requiresFileReview(detail: Detail) {
  return detail.files.length > 0 && !isEvidenceOnly(detail);
}

export function missingReason(file: ProposalFileSnapshot, duplicatePath: boolean) {
  if (duplicatePath) return '存在重复文件路径，无法核对确认，请返回修正修订。';
  if (!file.content_sha256?.trim()) return '缺少内容指纹 (SHA-256)，暂不可核对确认。';
  if (file.operation === 'delete') return file.diff_text?.trim() ? '' : '缺少删除差异正文，暂不可核对确认。';
  return file.yaml_content?.trim() ? '' : '缺少完整候选正文，暂不可核对确认。';
}

export function filesConfirmed(detail: Detail, confirmed?: string[]) {
  if (isEvidenceOnly(detail)) return true;
  const { files } = detail;
  if (!files.length || confirmed?.length !== files.length) return false;
  const keys = new Set(confirmed);
  return keys.size === files.length && new Set(files.map(file => file.file_path)).size === files.length &&
    files.every(file => !missingReason(file, false) && keys.has(fileKey(file)));
}
