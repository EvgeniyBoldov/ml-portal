import { Badge, LifecycleStatusBadge, type DataTableColumn } from '@/shared/ui';
import {
  RBAC_EFFECT_LABELS,
  RBAC_EFFECT_TONES,
  RBAC_LEVEL_LABELS,
  RBAC_LEVEL_TONES,
  RBAC_RESOURCE_TYPE_LABELS,
  RBAC_RESOURCE_TYPE_TONES,
} from './rbacLabels';
import type { Agent } from '@/shared/api/agents';
import type { ToolInstance } from '@/shared/api/toolInstances';
import type { EnrichedRule, ResourceType, RbacEffect } from '@/shared/api/rbac';

interface BuildRbacRuleColumnsArgs {
  showOwner?: boolean;
  agentById?: Map<string, Agent>;
  instanceById?: Map<string, ToolInstance>;
}

function resolveRbacOwnerLabel(row: EnrichedRule): string {
  return row.owner.name?.trim() || RBAC_LEVEL_LABELS[row.owner.level] || '—';
}

function resolveRbacResourceLabel(
  row: EnrichedRule,
  agentById?: Map<string, Agent>,
  instanceById?: Map<string, ToolInstance>
): string {
  if (row.resource.type === 'agent') {
    const agent = agentById?.get(row.resource.id);
    if (agent) {
      return (
        agent.name?.trim() ||
        agent.slug?.trim() ||
        row.resource.name?.trim() ||
        row.resource.slug?.trim() ||
        RBAC_RESOURCE_TYPE_LABELS.agent
      );
    }
  }

  if (row.resource.type === 'instance') {
    const instance = instanceById?.get(row.resource.id);
    if (instance) {
      return (
        instance.name?.trim() ||
        instance.slug?.trim() ||
        row.resource.name?.trim() ||
        row.resource.slug?.trim() ||
        RBAC_RESOURCE_TYPE_LABELS.instance
      );
    }
  }

  return (
    row.resource.name?.trim() ||
    row.resource.slug?.trim() ||
    RBAC_RESOURCE_TYPE_LABELS[row.resource.type as ResourceType] ||
    '—'
  );
}

export function resolveRbacSearchText(
  row: EnrichedRule,
  agentById?: Map<string, Agent>,
  instanceById?: Map<string, ToolInstance>
): string {
  return [
    resolveRbacOwnerLabel(row),
    row.owner.level,
    resolveRbacResourceLabel(row, agentById, instanceById),
    row.resource.type,
    row.effect,
    row.created_by_name || '',
    new Date(row.created_at).toLocaleString('ru-RU'),
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
}

function effectBadge(effect: RbacEffect) {
  return (
    <Badge tone={RBAC_EFFECT_TONES[effect]}>{RBAC_EFFECT_LABELS[effect]}</Badge>
  );
}

export function buildRbacRuleColumns({
  showOwner = true,
  agentById,
  instanceById,
}: BuildRbacRuleColumnsArgs): DataTableColumn<EnrichedRule>[] {
  const columns: DataTableColumn<EnrichedRule>[] = [];

  if (showOwner) {
    columns.push({
      key: 'target',
      label: 'На кого действует',
      width: 240,
      sortable: true,
      sortValue: row => row.owner.level,
      filter: {
        kind: 'select',
        placeholder: 'Все уровни',
        options: [
          { value: 'platform', label: 'Все (платформа)' },
          { value: 'tenant', label: 'Рабочая группа' },
          { value: 'user', label: 'Пользователь' },
        ],
        getValue: row => row.owner.level,
      },
      render: row => {
        const levelLabel = RBAC_LEVEL_LABELS[row.owner.level];
        const name =
          row.owner.level === 'platform'
            ? 'Все'
            : row.owner.name?.trim() || '—';
        return (
          <Badge tone={RBAC_LEVEL_TONES[row.owner.level]}>
            {levelLabel}: {name}
          </Badge>
        );
      },
    });
  }

  columns.push(
    {
      key: 'effect',
      label: 'Эффект',
      width: 120,
      sortable: true,
      sortValue: row => row.effect,
      filter: {
        kind: 'select',
        placeholder: 'Все эффекты',
        options: [
          { value: 'allow', label: 'Разрешён' },
          { value: 'deny', label: 'Запрещён' },
        ],
        getValue: row => row.effect,
      },
      render: row => effectBadge(row.effect),
    },
    {
      key: 'resource',
      label: 'Ресурс',
      width: 240,
      sortable: true,
      sortValue: row => resolveRbacResourceLabel(row, agentById, instanceById),
      filter: {
        kind: 'select',
        placeholder: 'Все ресурсы',
        options: [
          { value: 'agent', label: 'Агенты' },
          { value: 'instance', label: 'Данные' },
        ],
        getValue: row => row.resource.type,
      },
      render: row => {
        const type = row.resource.type as ResourceType;
        const name = resolveRbacResourceLabel(row, agentById, instanceById);
        const tone = RBAC_RESOURCE_TYPE_TONES[type] ?? 'neutral';
        return (
          <Badge tone={tone}>
            {RBAC_RESOURCE_TYPE_LABELS[type]}: {name}
          </Badge>
        );
      },
    },
    {
      key: 'lifecycle_status',
      label: 'Статус',
      width: 150,
      sortable: true,
      sortValue: row => row.lifecycle_status ?? 'active',
      filter: {
        kind: 'select',
        placeholder: 'Все статусы',
        options: [
          { value: 'active', label: 'Active' },
          { value: 'deprecated', label: 'Deprecated' },
        ],
        getValue: row => row.lifecycle_status ?? 'active',
      },
      render: row => (
        <LifecycleStatusBadge
          lifecycleStatus={row.lifecycle_status}
          deprecatedAt={row.deprecated_at}
          retentionDays={row.retention_days}
        />
      ),
    },
    {
      key: 'created_at',
      label: 'Создано',
      width: 170,
      sortable: true,
      sortValue: row => row.created_at,
      filter: {
        kind: 'date-range',
        fromPlaceholder: 'От',
        toPlaceholder: 'До',
        getValue: row => row.created_at,
      },
      render: row => (
        <span style={{ color: 'var(--text-secondary)' }}>
          {new Date(row.created_at).toLocaleString('ru-RU', {
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
            hour: '2-digit',
            minute: '2-digit',
          })}
        </span>
      ),
    }
  );

  return columns;
}
