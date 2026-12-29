import {
  createEmptyDraft,
  setFieldEdit,
  undoFieldEdit,
  setFileSourceEdit,
  undoFileEdit,
  getEffectiveFilePreview,
  getEffectiveFieldText,
  computeLineDiff,
} from '../../lib/reviewDraft';
import { locateSemanticField } from '../SemanticFile';
import { ProposalChangesView, fieldOverrideKey, type ActiveFieldEdit, type FileDraftOverlay } from '../ProposalChangesView';
import { useMemo, useState } from 'react';
import { type DistillationProposalDetail } from '../../lib/distillationApi';

export function useFileEdits(detail: DistillationProposalDetail | null) {
  const [target, setTarget] = useState<ActiveFieldEdit>();
  const [reviewDraft, setReviewDraft] = useState(createEmptyDraft);
  const overlays = useMemo(() => {
    const result: Record<string, FileDraftOverlay> = {};
    if (detail)
      for (const file of detail.files) {
        const path = file.file_path;
        const preview = getEffectiveFilePreview(detail, reviewDraft, path);
        const edits = Object.values(reviewDraft[path]?.fieldEdits ?? {});
        const diff = preview.dirty && !preview.parseError ? computeLineDiff(file.yaml_content, preview.content) : undefined;
        result[path] = {
          dirty: preview.dirty,
          effectiveContent: preview.content,
          parseError: preview.parseError,
          fieldOverrides: Object.fromEntries(edits.map((edit) => [fieldOverrideKey(edit.ref, edit.key), edit.text])),
          liveDiffText:
            diff &&
            [
              `@@ -1,${diff.filter((line) => line.type !== 'add').length} +1,${diff.filter((line) => line.type !== 'del').length} @@`,
              ...diff.map((line) => ({ add: '+', del: '-', context: ' ' })[line.type] + line.text),
            ].join('\n'),
        };
      }
    return result;
  }, [detail, reviewDraft]);
  const effectiveFiles = useMemo(
    () => Object.fromEntries(Object.entries(overlays).map(([path, overlay]) => [path, overlay.effectiveContent])),
    [overlays]
  );
  const fileDirty = Object.values(overlays).some((file) => file.dirty);
  const handlers: Pick<
    React.ComponentProps<typeof ProposalChangesView>,
    | 'onStartFieldEdit'
    | 'onChangeFieldEditText'
    | 'onCancelFieldEdit'
    | 'onApplyFieldEdit'
    | 'onUndoFieldEdit'
    | 'onChangeFileSource'
    | 'onUndoFileEdit'
  > = {
    onStartFieldEdit: (edit) => {
      if (!detail) return;
      const file = detail.files.find((file) => file.file_path === edit.filePath);
      if (!file || target) return;
      const field =
        file.layer === 'knowledge'
          ? undefined
          : locateSemanticField(
              file.structured_doc,
              edit.ref,
              edit.fieldKey,
              detail.files.filter((file) => file.layer === 'ontology' && file.operation !== 'delete').map((file) => file.structured_doc)
            );
      const targetValid =
        !!edit.sha &&
        file.content_sha256 === edit.sha &&
        (!!field || (file.layer === 'knowledge' && file.structured_doc.ref === edit.ref && edit.fieldKey === 'markdown'));
      setTarget({
        ...edit,
        targetValid,
        isStructuredJson: !!field && typeof field.owner[field.key] !== 'string',
        currentText: getEffectiveFieldText(detail, reviewDraft, edit.filePath, edit.ref, edit.fieldKey),
      });
    },
    onChangeFieldEditText: (currentText) => target && setTarget({ ...target, currentText }),
    onCancelFieldEdit: () => setTarget(undefined),
    onApplyFieldEdit: () => {
      if (target?.targetValid) {
        setReviewDraft(setFieldEdit(reviewDraft, { ...target, key: target.fieldKey, text: target.currentText }));
        setTarget(undefined);
      }
    },
    onUndoFieldEdit: (path, ref, key) => setReviewDraft(undoFieldEdit(reviewDraft, path, ref, key)),
    onChangeFileSource: target
      ? undefined
      : (path, value) => {
          if (!detail) return;
          const file = detail.files.find((file) => file.file_path === path);
          if (file) setReviewDraft(setFileSourceEdit(reviewDraft, path, value, file.content_sha256));
        },
    onUndoFileEdit: (path) => setReviewDraft(undoFileEdit(reviewDraft, path)),
  };
  return { target, setTarget, reviewDraft, setReviewDraft, overlays, effectiveFiles, fileDirty, fileHandlers: handlers };
}
