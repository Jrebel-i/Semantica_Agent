import type {components} from '../api/schema.generated';
import {apiRequest, type ApiRequestOptions} from './apiClient';

type Schema = components['schemas'];
type Options = Pick<ApiRequestOptions, 'signal' | 'onUnauthorized'>;
const runs = (projectId:string) => `/api/v1/evaluations/${encodeURIComponent(projectId)}/runs`;

export function getDiagnostics(projectId:string, runId:string, options:Options) {
  return apiRequest<Schema['Diagnostics']>(`${runs(projectId)}/${encodeURIComponent(runId)}/diagnostics`, {
    ...options, cache:'no-store',
  });
}

export function compareRuns(projectId:string, body:Schema['CompareRuns'], options:Options) {
  return apiRequest<Schema['ComparisonReport']>(`${runs(projectId)}/compare`, {
    ...options, method:'POST', body, cache:'no-store',
  });
}

export function transferTicket(projectId:string, ticketId:string, body:Schema['EvolutionSelection'] | undefined, options:Options) {
  const path = `/api/v1/tickets/${encodeURIComponent(projectId)}/${encodeURIComponent(ticketId)}/evolution`;
  return apiRequest<Schema['EvolutionReceipt']>(path, {...options, method:'POST', body, cache:'no-store'});
}
