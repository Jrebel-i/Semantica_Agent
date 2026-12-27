import { useLayoutEffect, useRef, useState } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { DistillationProposalDetail } from '../lib/distillationApi';
import type { ApproveActionResolution } from '../lib/reviewPresentation';
import { fetchSignedDecisionPreview, isPreviewFresh, isValidSignedRequest, type SignedBatchRequest } from '../lib/reviewPreview';
import { InlineFinalCheck, type DeliveryModeOption, type InlinePreviewState } from './InlineFinalCheck';
import { filesConfirmed } from './LayeredCandidateReader';

type Preview = InlinePreviewState & { signedRequest?: SignedBatchRequest | null; fetchedAt?: number; expiresAt?: number | null };
const expired: Preview = { status: 'expired', blockers: [] };

// The parent keys this session by the frozen revision and decision inputs.
export function SignedProposalCheck({
  detail,
  resolution,
  evidenceOnly,
  disclosed,
  comment,
  batchOnly,
  submitting,
  close,
  confirm,
  add,
  onFailure,
}: {
  detail: DistillationProposalDetail;
  resolution: ApproveActionResolution;
  evidenceOnly: boolean;
  disclosed: boolean;
  comment: string;
  batchOnly: boolean;
  submitting: boolean;
  close: () => void;
  confirm: (request: SignedBatchRequest) => void;
  add?: (keys: string[]) => void;
  onFailure: (status: number, code: string, message: string, requestId: string | null) => void;
}) {
  const guard = useRef(new RequestGenerationGuard());
  const root = useRef<HTMLDivElement>(null);
  const [checked, setChecked] = useState(new Set<string>());
  const [mode, setMode] = useState<DeliveryModeOption>(resolution.primaryMode ?? 'approve_publish');
  const [attempt, retry] = useState(0);
  const [preview, setPreview] = useState<Preview>({ status: 'idle', blockers: [] });
  const { project_id: projectId, proposal_id, current_revision: revision, manifest_sha256, evidence_sha256 } = detail;
  useLayoutEffect(() => {
    const section = root.current?.querySelector('section');
    section?.focus({ preventScroll: true });
    section?.scrollIntoView?.({ block: 'start' });
  }, []);
  useLayoutEffect(() => {
    if (batchOnly || !resolution.enabled) return;
    const requests = guard.current;
    const { generation, signal } = requests.next();
    setPreview({ status: 'loading', blockers: [] });
    void fetchSignedDecisionPreview({
      projectId,
      deliveryMode: mode,
      signal,
      items: [
        {
          proposal_id,
          action: 'approve',
          expected_revision: revision,
          expected_manifest_sha256: manifest_sha256,
          expected_evidence_sha256: evidence_sha256,
          comment,
          ...(disclosed ? { disclosure: 'confirmed' as const } : {}),
        },
      ],
    }).then((result) => {
      if (result.aborted || !requests.isCurrent(generation)) return;
      const { httpStatus, message, requestId, blockers, signedRequest, fetchedAt, expiresAt } = result;
      if ([401, 403, 409].includes(httpStatus)) return onFailure(httpStatus, result.code, message, requestId);
      setPreview({
        revision,
        deliveryMode: mode,
        blockers,
        signedRequest,
        fetchedAt,
        expiresAt,
        requestId,
        status: !result.ok ? 'error' : blockers.length ? 'blocked' : 'ready',
        errorMessage: message,
      });
    });
    return () => requests.abort();
  }, [projectId, proposal_id, revision, manifest_sha256, evidence_sha256, mode, attempt, comment, disclosed, batchOnly, resolution.enabled, onFailure]);
  useLayoutEffect(() => {
    if (preview.status !== 'ready') return;
    const timer = window.setInterval(() => {
      if (!isPreviewFresh(preview.fetchedAt!, Date.now(), preview.expiresAt)) setPreview(expired);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [preview]);
  function submit() {
    const request = preview.signedRequest;
    if (submitting || batchOnly || !resolution.enabled || !filesConfirmed(detail, [...checked])) return;
    if (
      !isValidSignedRequest(request) ||
      request.delivery_mode !== mode ||
      preview.revision !== revision ||
      !isPreviewFresh(preview.fetchedAt!, Date.now(), preview.expiresAt)
    )
      return setPreview(expired);
    confirm(request);
  }
  return (
    <div ref={root}>
      <InlineFinalCheck
        detail={detail}
        evidenceOnly={evidenceOnly}
        primaryMode={resolution.primaryMode ?? mode}
        primaryLabel={resolution.primaryLabel ?? '批准'}
        allowedModes={resolution.allowedModes}
        selectedMode={mode}
        onChangeMode={setMode}
        preview={preview}
        onRetryPreview={() => retry((value) => value + 1)}
        checkedFileKeys={checked}
        onToggleFile={(key, value) =>
          setChecked((previous) => {
            const next = new Set(previous);
            if (value) next.add(key);
            else next.delete(key);
            return next;
          })
        }
        submitting={submitting}
        onCancel={close}
        onConfirm={submit}
        allowBatch={!!add}
        onAddToBatch={() => {
          if (filesConfirmed(detail, [...checked])) add?.([...checked]);
        }}
      />
    </div>
  );
}
