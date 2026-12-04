/**
 * Agents hooks - concrete implementations for Agent entities
 *
 * Uses universal hooks with Agent-specific configuration
 */
import { useSearchParams } from 'react-router-dom';
import { useEntityList } from '@/shared/hooks/useEntityList';
import { useEntityEditor } from '@/shared/hooks/useEntityEditor';
import { useVersionEditor } from '@/shared/hooks/useVersionEditor';
import {
  agentLaunchModes,
  agentsApi,
  type Agent,
  type AgentDetail,
  type AgentCreate,
  type AgentUpdate,
  type AgentVersion,
  type AgentVersionCreate,
} from '@/shared/api/agents';
import { qk } from '@/shared/api/keys';
import type { QueryKey } from '@tanstack/react-query';
import {
  buildAgentVersionPayload,
  type AgentVersionFormData,
} from '@/shared/api/agentVersionForm';

/* ─── List Hook ─── */
export function useAgentList(includeDeprecated = false) {
  return useEntityList<Agent>({
    queryKey: qk.agents.list({
      q: includeDeprecated ? 'with_deprecated' : 'active_only',
    }) as QueryKey,
    queryFn: () => agentsApi.list({ include_deprecated: includeDeprecated }),
    deleteFn: id => agentsApi.delete(id),
    invalidateKeys: [qk.agents.all() as QueryKey],
    searchFields: ['name', 'slug', 'description'],
    messages: { deleted: 'Агент удален' },
    basePath: '/admin/agents',
    idField: 'id',
  });
}

/* ─── Detail Hook ─── */
export function useAgentDetail(_id: string) {
  return useEntityEditor<AgentDetail, AgentCreate, AgentUpdate>({
    entityType: 'agent',
    entityNameLabel: 'Агенты',
    entityTypeLabel: 'агента',
    basePath: '/admin/agents',
    listPath: '/admin/agents',
    api: {
      get: agentsApi.get,
      create: (data: AgentCreate) =>
        agentsApi.create(data) as Promise<AgentDetail>,
      update: (id, data) => agentsApi.update(id, data) as Promise<AgentDetail>,
      delete: agentsApi.delete,
    },
    queryKeys: {
      list: qk.agents.list({}) as QueryKey,
      detail: id => qk.agents.detail(id) as QueryKey,
    },
    getInitialFormData: entity => ({
      launch_modes: agentLaunchModes(entity),
      slug: entity?.slug ?? '',
      name: entity?.name ?? '',
      status:
        entity?.lifecycle_status === 'deprecated' ? 'Deprecated' : 'Active',
      description: entity?.description ?? '',
      model: entity?.model ?? '',
      temperature: entity?.temperature ?? null,
      requires_confirmation_for_write:
        entity?.requires_confirmation_for_write ?? null,
      risk_level: entity?.risk_level ?? '',
      allow_all_collections: entity?.allow_all_collections ?? false,
      logging_level: entity?.logging_level ?? 'brief',
      tags: entity?.tags ?? [],
      allowed_collection_ids: entity?.allowed_collection_ids ?? [],
    }),
    validateCreate: data => {
      const slug = typeof data?.slug === 'string' ? data.slug.trim() : '';
      if (!slug) return 'Поле slug обязательно';
      if (!data.launch_modes?.length) return 'Выберите способ запуска агента';
      return null;
    },
    validateUpdate: data =>
      data.launch_modes?.length ? null : 'Выберите способ запуска агента',
    messages: {
      create: 'Агент создан',
      update: 'Агент обновлен',
      delete: 'Агент удален',
    },
  });
}

/* ─── Version Editor Hook ─── */
export function useAgentVersionEditor(
  agentId: string,
  versionParam: string | undefined
) {
  const [searchParams] = useSearchParams();
  const fromVersionParam = searchParams.get('from');

  return useVersionEditor<
    AgentDetail,
    AgentVersion,
    AgentVersionFormData,
    AgentVersionCreate
  >({
    slug: agentId,
    versionParam,
    fromVersionParam,
    queryKeys: {
      parentDetail: id => qk.agents.detail(id) as QueryKey,
      versionsList: id => qk.agents.versions(id) as QueryKey,
      versionDetail: (id, v) => qk.agents.version(id, v) as QueryKey,
    },
    api: {
      getParent: agentsApi.get,
      getVersion: agentsApi.getVersion,
      createVersion: agentsApi.createVersion,
      updateVersion: (id, v, data) => agentsApi.updateVersion(id, v, data),
      activateVersion: agentsApi.publishVersion,
      deactivateVersion: agentsApi.archiveVersion,
      setRecommendedVersion: agentsApi.setCurrentVersion,
      deleteVersion: agentsApi.deleteVersion,
    },
    getInitialFormData: version => ({
      // Prompt parts
      identity: version?.identity ?? '',
      mission: version?.mission ?? '',
      scope: version?.scope ?? '',
      planner_short_info: version?.planner_short_info ?? '',
      rules: version?.rules ?? '',
      tool_use_rules: version?.tool_use_rules ?? '',
      output_format: version?.output_format ?? '',
      examples: version?.examples ?? '',
      never_do: version?.never_do ?? '',
      allowed_ops: version?.allowed_ops ?? '',
      tags: version?.tags ?? [],
      task_contracts_json: JSON.stringify(
        version?.task_contracts ?? [],
        null,
        2
      ),
      supports_dynamic_contracts: version?.supports_dynamic_contracts ?? true,
      requires_fresh_retrieval: version?.requires_fresh_retrieval ?? false,
      notes: version?.notes ?? '',
    }),
    buildCreatePayload: (formData, sourceVersion) =>
      buildAgentVersionPayload(formData, sourceVersion?.id),
    basePath: '/admin/agents',
    messages: {
      created: 'Версия агента создана',
      updated: 'Версия агента обновлена',
      published: 'Версия агента опубликована',
      archived: 'Версия агента отправлена в архив',
      setRecommended: 'Версия сделана основной',
      deleted: 'Версия агента удалена',
    },
  });
}
