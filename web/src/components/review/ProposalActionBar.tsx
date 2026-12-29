import { Button } from '../ui/Button';
import { useId, useRef, useState } from 'react';

type Props = {
  dirty: boolean;
  pending: boolean;
  rejected: boolean;
  summaryNote: string;
  setSummaryNote: (note: string) => void;
  submitting: boolean;
  reset: () => void;
  jointDirty: boolean;
  canSaveDraft: boolean;
  save: (check: boolean) => void;
  batchVisible: boolean;
  canBatch: boolean;
  reviewed: boolean;
  toggleBatch: () => void;
  canDecide: boolean;
  rejecting: boolean;
  toggleReject: () => void;
  rejectReason: string;
  setRejectReason: (text: string) => void;
  reject: () => void;
  canEdit: boolean;
  edit: () => void;
  canApprove: boolean;
  approveLabel: string;
  openCheck: () => void;
  canReopen: boolean;
  handleReopen: () => void;
};

export function ProposalActionBar({
  dirty,
  pending,
  rejected,
  summaryNote,
  setSummaryNote,
  submitting,
  reset,
  jointDirty,
  canSaveDraft,
  save,
  batchVisible,
  canBatch,
  reviewed,
  toggleBatch,
  canDecide,
  rejecting,
  toggleReject,
  rejectReason,
  setRejectReason,
  reject,
  canEdit,
  edit,
  canApprove,
  approveLabel,
  openCheck,
  canReopen,
  handleReopen,
}: Props) {
  const errorId = useId();
  const input = useRef<HTMLInputElement>(null);
  const [validationRequested, setInvalid] = useState(false);
  const invalid = (validationRequested || reviewed) && !rejectReason.trim();
  return (
    <div
      role="group"
      aria-label="审校操作"
      className="sticky bottom-0 z-10 flex flex-wrap items-center justify-end gap-2 border-t border-[var(--line)] bg-[var(--paper)] py-3"
    >
      {dirty ? (
        <>
          <input
            aria-label="修订说明"
            placeholder="修订说明（选填）"
            data-testid="input-distill-summary-note"
            value={summaryNote}
            className="wb-field min-h-9 min-w-0 flex-[1_1_14rem]"
            disabled={submitting}
            onChange={(event) => setSummaryNote(event.target.value)}
          />
          <Button variant="ghost" disabled={submitting} onClick={reset}>
            撤销全部修改
          </Button>
          {jointDirty && <span role="status">请在「联合修改其他关联文件」中预览整份修订并联合送审。</span>}
          <Button data-testid="btn-distill-save-draft" disabled={!canSaveDraft} onClick={() => save(false)}>
            仅保存草稿
          </Button>
          <Button variant="primary" disabled={!canSaveDraft} onClick={() => save(true)}>
            保存并进入核对
          </Button>
        </>
      ) : pending ? (
        <>
          {batchVisible && (
            <Button disabled={!canBatch || submitting} onClick={toggleBatch}>
              {reviewed ? '移出批量' : '逐文件核对'}
            </Button>
          )}
          <Button
            variant="ghost"
            disabled={!canDecide}
            aria-expanded={rejecting}
            onClick={() => {
              setInvalid(false);
              toggleReject();
            }}
          >
            {rejecting ? '取消驳回' : '驳回'}
          </Button>
          {rejecting && (
            <>
              <input
                autoFocus
                ref={input}
                aria-required="true"
                aria-invalid={invalid}
                aria-describedby={invalid ? errorId : undefined}
                className="wb-field min-h-9 min-w-0 flex-[1_1_14rem]"
                aria-label="驳回理由"
                placeholder="请填写驳回理由"
                data-testid="distill-review-comment"
                disabled={!canDecide}
                value={rejectReason}
                onChange={(event) => {
                  setRejectReason(event.target.value);
                  if (event.target.value.trim()) setInvalid(false);
                }}
              />
              <Button
                variant="danger"
                disabled={!canDecide || (reviewed && !rejectReason.trim())}
                data-testid="btn-distill-reject"
                onClick={() => {
                  if (rejectReason.trim()) return reject();
                  setInvalid(true);
                  input.current?.focus();
                }}
              >
                确认驳回
              </Button>
              {invalid && (
                <span id={errorId} role="alert" className="text-[var(--danger)]">
                  请填写驳回理由
                </span>
              )}
            </>
          )}
          {canEdit && !rejecting && (
            <Button disabled={!canDecide} onClick={edit}>
              不同意，直接修改
            </Button>
          )}
          <Button variant="primary" disabled={rejecting || !canApprove} data-testid="btn-distill-approve" onClick={() => openCheck()}>
            核对并{approveLabel}
          </Button>
        </>
      ) : (
        <Button disabled={!canReopen} data-testid="btn-distill-reopen" onClick={handleReopen}>
          {rejected ? '重开并修改' : '重开修订'}
        </Button>
      )}
    </div>
  );
}
