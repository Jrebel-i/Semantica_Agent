import { fireEvent, screen, within } from '@testing-library/react';
import type { BatchRequest } from '../lib/distillationApi';
import { okResponse } from './httpFixtures';

export function previewResponse(init?: RequestInit) {
  const request: BatchRequest = JSON.parse(String(init?.body));
  const members = request.items.map((item) => ({
    proposal_id: item.proposal_id,
    revision: item.expected_revision,
    manifest_sha256: item.expected_manifest_sha256,
    evidence_sha256: item.expected_evidence_sha256,
  }));
  return okResponse('preview', {
    preview_digest: 'server',
    expires_at: Math.ceil(Date.now() / 1000) + 300,
    mergeable_groups: [{ members }],
    standalone_evidence_only: [],
    requires_disclosure: [],
    blocked_items: [],
    conflict_items: [],
    reject_items: [],
  });
}
export function decisionResponse(proposal_id: string) {
  return okResponse('decision', { items: [{ proposal_id, ok: true, code: 'OK', message: 'approved' }] });
}
export function openClues() {
  const history = screen.getByRole('button', { name: '历史提案查询' });
  if (history.getAttribute('aria-pressed') === 'true') fireEvent.click(history);
}
export function openSource(filePath: string) {
  const file = within(screen.getByRole('region', { name: filePath }));
  fireEvent.click(file.getByText('源码差异'));
  fireEvent.click(file.getByText('直接编辑源码'));
  return file.getByLabelText(`源码 ${filePath}`);
}
