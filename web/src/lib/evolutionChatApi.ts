import type { components } from '../api/schema.generated';
import { apiRequest, type ApiRequestOptions } from './apiClient';

type Schema = components['schemas'];
export type PersonalCorrection = Schema['PersonalCorrection'];
export type CliContribution = Schema['CliContributionReceipt'];
type Options = Pick<ApiRequestOptions, 'signal' | 'onUnauthorized'>;

function corrections(sessionId:string, projectId:string) {
  return `/api/v1/chat/sessions/${encodeURIComponent(sessionId)}/corrections?` + new URLSearchParams({project_id:projectId});
}

export function readCorrections(sessionId:string, projectId:string, ids:string[], options:Options) {
  const query = new URLSearchParams();
  for (const id of ids) query.append('message_ids',id);
  return apiRequest<Schema['PersonalCorrectionsData']>(corrections(sessionId,projectId)+'&'+query,{...options,cache:'no-store'});
}

export function registerCorrection(sessionId:string, projectId:string, body:Schema['Correction'], options:Options) {
  return apiRequest<Schema['FeedbackReceipt']>(corrections(sessionId,projectId),{...options,method:'POST',body,cache:'no-store'});
}

const contributions = '/api/v1/chat/cli-contributions';
export function readContributions(projectId:string|null, options:Options) {
  const query = projectId ? '?'+new URLSearchParams({project_id:projectId}) : '';
  return apiRequest<CliContribution[]>(contributions+query,{...options,cache:'no-store'});
}

export function revokeContribution(row:CliContribution, body:Schema['Revocation'], options:Options) {
  const query = new URLSearchParams({project_id:row.project_id});
  return apiRequest<CliContribution>(`${contributions}/${encodeURIComponent(row.clue_id)}/revoke?${query}`,
    {...options,method:'POST',body,cache:'no-store'});
}
