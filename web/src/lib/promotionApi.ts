import type { components } from '../api/schema.generated';
import { apiRequest, type ApiRequestOptions } from './apiClient';

type Schema = components['schemas'];
export type PromotionRequest = Schema['PromotionRequest'];
export type PromotionPreview = Schema['PromotionPreview'];
type Options = Pick<ApiRequestOptions, 'onUnauthorized'>;

function promotions(projectId: string) {
  return `/api/v1/distillation/${encodeURIComponent(projectId)}/promotions`;
}

export function planPromotion(projectId: string, body: PromotionRequest, signal: AbortSignal, options?: Options) {
  return apiRequest<PromotionPreview>(`${promotions(projectId)}/plan`, {
    method: 'POST', body, signal, cache: 'no-store', ...options,
  });
}

export function registerPromotion(projectId: string, body: PromotionRequest, signal: AbortSignal, options?: Options) {
  return apiRequest<Schema['DistillationProposalDetail']>(promotions(projectId), {
    method: 'POST', body, signal, cache: 'no-store', ...options,
  });
}

export function startColdstartBuild(projectId: string, signal: AbortSignal, options?: Options) {
  return apiRequest<Schema['BuildItem']>(`/api/v1/builds/${encodeURIComponent(projectId)}/coldstart`, {
    method: 'POST', signal, cache: 'no-store', ...options,
  });
}
