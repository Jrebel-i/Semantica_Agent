import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

export type ChangeAdminPasswordData = components['schemas']['ChangeAdminPasswordData'];
export type VerificationPolicyData = components['schemas']['VerificationPolicyData'];
export type PlatformModelBudgetData = components['schemas']['PlatformModelBudgetData'];
export type PlatformSkConfigData = components['schemas']['PlatformSkConfigData'];

export type ModelSlots = Pick<PlatformSkConfigData, 'default_distill_model' | 'default_verify_model' | 'secondary_verify_model'>;

export function modelSlotError(slots: ModelSlots) {
  const first = slots.default_verify_model.trim();
  const second = slots.secondary_verify_model?.trim();
  if (second && !first) return '请先配置第一个核验模型';
  const names = [slots.default_distill_model.trim(), first, second].filter(Boolean);
  if (new Set(names).size !== names.length) return '生成模型和各核验模型不能重复';
}
export type UpdatePlatformSkConfigInput = Omit<
  components['schemas']['UpdatePlatformSkConfigInput'],
  keyof ModelSlots
> &
  Partial<ModelSlots>;
export type InfraServiceItem = components['schemas']['InfraServiceItem'];
export type InfraServicesListData = components['schemas']['InfraServicesListData'];
export type UpdateInfraServiceInput = components['schemas']['UpdateInfraServiceInput'];
export type AgentRunnerItem = components['schemas']['AgentRunnerItem'];
export type AgentRunnersListData = components['schemas']['AgentRunnersListData'];
export type CreateAgentRunnerInput = components['schemas']['CreateAgentRunnerInput'];
export type UpdateAgentRunnerInput = components['schemas']['UpdateAgentRunnerInput'];
export type VerifyAgentRunnerInput = components['schemas']['VerifyAgentRunnerInput'];
export type AgentRunnerVerifyData = components['schemas']['AgentRunnerVerifyData'];
export type ModelCapabilityItem = components['schemas']['ModelCapabilityItem'];
export type ModelCapabilitiesListData = components['schemas']['ModelCapabilitiesListData'];
export type ProbeModelCapabilityInput = components['schemas']['ProbeModelCapabilityInput'];
export type ModelCapabilityProbeResultData =
  components['schemas']['ModelCapabilityProbeResultData'];

export async function changeAdminPassword(payload: {
  old_password: string;
  new_password: string;
}): Promise<ApiResult<ChangeAdminPasswordData>> {
  return apiRequest<ChangeAdminPasswordData>('/api/v1/admin/password', {
    method: 'PUT',
    body: payload,
  });
}

export async function fetchPlatformSkConfig(
  signal?: AbortSignal,
): Promise<ApiResult<PlatformSkConfigData>> {
  return apiRequest<PlatformSkConfigData>('/api/v1/admin/platform-sk', {
    method: 'GET',
    signal,
  });
}

export async function updatePlatformSkConfig(
  payload: UpdatePlatformSkConfigInput,
  signal?: AbortSignal,
): Promise<ApiResult<PlatformSkConfigData>> {
  return apiRequest<PlatformSkConfigData>('/api/v1/admin/platform-sk', {
    signal,
    method: 'PUT',
    body: payload,
  });
}

export async function fetchInfraServices(
  signal?: AbortSignal,
): Promise<ApiResult<InfraServicesListData>> {
  return apiRequest<InfraServicesListData>('/api/v1/admin/infra/services', {
    method: 'GET',
    signal,
  });
}

export async function updateInfraService(
  serviceId: string,
  payload: UpdateInfraServiceInput,
): Promise<ApiResult<InfraServiceItem>> {
  return apiRequest<InfraServiceItem>(
    `/api/v1/admin/infra/services/${encodeURIComponent(serviceId)}`,
    {
      method: 'PUT',
      body: payload,
    },
  );
}

export async function runInfraServiceHealthcheck(
  serviceId: string,
): Promise<ApiResult<InfraServiceItem>> {
  return apiRequest<InfraServiceItem>(
    `/api/v1/admin/infra/services/${encodeURIComponent(serviceId)}/healthcheck`,
    {
      method: 'POST',
    },
  );
}

export async function fetchAgentRunners(
  signal?: AbortSignal,
): Promise<ApiResult<AgentRunnersListData>> {
  return apiRequest<AgentRunnersListData>('/api/v1/admin/agent-runners', {
    method: 'GET',
    signal,
  });
}

export async function createAgentRunner(
  payload: CreateAgentRunnerInput,
): Promise<ApiResult<AgentRunnerItem>> {
  return apiRequest<AgentRunnerItem>('/api/v1/admin/agent-runners', {
    method: 'POST',
    body: payload,
  });
}

export async function updateAgentRunner(
  agentId: string,
  payload: UpdateAgentRunnerInput,
): Promise<ApiResult<AgentRunnerItem>> {
  return apiRequest<AgentRunnerItem>(
    `/api/v1/admin/agent-runners/${encodeURIComponent(agentId)}`,
    {
      method: 'PATCH',
      body: payload,
    },
  );
}

export async function verifyAgentRunner(
  agentId: string,
  payload: VerifyAgentRunnerInput,
): Promise<ApiResult<AgentRunnerVerifyData>> {
  return apiRequest<AgentRunnerVerifyData>(
    `/api/v1/admin/agent-runners/${encodeURIComponent(agentId)}/verify`,
    {
      method: 'POST',
      body: payload,
    },
  );
}

export async function fetchModelCapabilities(
  signal?: AbortSignal,
): Promise<ApiResult<ModelCapabilitiesListData>> {
  return apiRequest<ModelCapabilitiesListData>('/api/v1/admin/litellm/models/capabilities', {
    method: 'GET',
    signal,
  });
}

export async function probeModelCapability(
  modelId: string,
  payload: ProbeModelCapabilityInput,
): Promise<ApiResult<ModelCapabilityProbeResultData>> {
  return apiRequest<ModelCapabilityProbeResultData>(
    `/api/v1/admin/litellm/models/${encodeURIComponent(modelId)}/probe`,
    {
      method: 'POST',
      body: payload,
    },
  );
}
