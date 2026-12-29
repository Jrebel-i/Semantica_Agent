import type { ComponentProps } from 'react';
import { AlignmentReview } from '../AlignmentReview';
import { dispatchReviewSummaryRefresh } from '../ReviewOverview';

export function AlignmentWorkspace({
  onAlignmentChanged,
  ...props
}: ComponentProps<typeof AlignmentReview> & {
  onAlignmentChanged?: () => void;
}) {
  const reviewProps = {
    ...props,
    onChanged: onAlignmentChanged ?? (() => dispatchReviewSummaryRefresh(props.projectId)),
  };
  return <AlignmentReview {...reviewProps} />;
}
