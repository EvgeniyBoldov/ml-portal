import { apiRequest } from './http';

export interface IntegrationSubject {
  id: string;
  name: string;
  source: string;
}

export interface IntegrationToken {
  id: string;
  integration_id: string;
  description: string;
  requested_by: string;
  token_prefix: string;
  is_active: boolean;
  expires_at: string | null;
  last_used_at: string | null;
  created_at: string;
}

export interface IntegrationTokenCreate {
  integration_name: string;
  description: string;
  requested_by: string;
  expires_days: number | null;
}

const path = '/admin/integration-tokens';

export const assignmentIntegrationsApi = {
  subjects: () => apiRequest<IntegrationSubject[]>(`${path}/subjects`),
  tokens: () => apiRequest<IntegrationToken[]>(path),
  issue: (data: IntegrationTokenCreate) =>
    apiRequest<IntegrationToken & { token: string }>(path, {
      method: 'POST',
      body: data,
    }),
  revoke: (tokenId: string) =>
    apiRequest<void>(`${path}/${tokenId}`, { method: 'DELETE' }),
};
