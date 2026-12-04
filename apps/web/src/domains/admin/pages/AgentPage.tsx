/**
 * AgentPage - Admin page for managing Agents
 *
 * Uses Block + GridLayout system for structured layout.
 * Data flows: API types → formData state → Block fields.
 * No mappers, no intermediate interfaces.
 */
import { useMemo, useState } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  agentsApi,
  adminApi,
  collectionsApi,
  type Collection,
  type Model,
} from '@/shared/api';
import { qk } from '@/shared/api/keys';
import { agentLaunchModes, type AgentLaunchMode } from '@/shared/api/agents';
import { useAgentDetail } from '@/shared/api/hooks/useAgents';
import {
  useAgentExecutionLimits,
  useUpdateAgentExecutionLimits,
} from '@/shared/api/hooks/usePlatformSettings';
import { Checkbox, EntityPageV2, Tab } from '@/shared/ui';
import { buildEntityCrudActions } from '@/shared/ui/EntityPage/entityCrudActions';
import { Block, type FieldConfig } from '@/shared/ui/GridLayout';
import { VersionsBlock } from '@/shared/ui/VersionsBlock';
import DataTable, { type DataTableColumn } from '@/shared/ui/DataTable';
import Button from '@/shared/ui/Button';
import LifecycleDeleteDialog from '@/shared/ui/LifecycleDeleteDialog';
import LifecycleRestoreDialog from '@/shared/ui/LifecycleRestoreDialog';
import FormModal from '@/shared/ui/FormModal';
import { Select } from '@/shared/ui/Select';

/* ─── Field configs ─── */

// Prompt parts
const PROMPT_FIELDS: FieldConfig[] = [
  {
    key: 'identity',
    type: 'textarea',
    label: 'Идентичность',
    tooltip:
      'Роль и персона агента (Identity): кем является агент и в каком качестве отвечает. Входит в системный промпт и влияет на стиль и экспертизу ответов. Рекомендуется: 1–3 предложения, например «Ты — senior network engineer».',
    placeholder: 'Ты — senior network engineer...',
    rows: 3,
  },
  {
    key: 'mission',
    type: 'textarea',
    label: 'Миссия',
    tooltip:
      'Предназначение агента (Mission): какую задачу выполняет и для кого. Входит в системный промпт, определяет приоритеты при принятии решений. Рекомендуется формулировать через глагол: «Помогаешь диагностировать и решать сетевые проблемы».',
    placeholder: 'Помогаешь диагностировать и решать сетевые проблемы...',
    rows: 4,
  },
  {
    key: 'scope',
    type: 'textarea',
    label: 'Границы применения',
    tooltip:
      'Границы применимости (Scope): что агент делает и что явно НЕ делает. Входит в системный промпт, снижает риск выхода за пределы компетенции. Рекомендуется явно указывать и позитивные, и негативные границы.',
    placeholder:
      'Работаешь только с сетевым оборудованием. НЕ занимаешься серверами...',
    rows: 4,
  },
];

const RULES_FIELDS: FieldConfig[] = [
  {
    key: 'rules',
    type: 'textarea',
    label: 'Правила',
    tooltip:
      'Алгоритм работы и гайдлайны агента (Rules): пошаговые правила поведения при выполнении задач. Входят в системный промпт и напрямую влияют на качество и предсказуемость ответов. Рекомендуется: нумерованный список конкретных действий.',
    placeholder: '1. Сначала уточни hostname или IP...',
    rows: 6,
  },
  {
    key: 'tool_use_rules',
    type: 'textarea',
    label: 'Правила вызова инструментов',
    tooltip:
      'Когда и как агенту вызывать инструменты (Tool Use Rules): порядок вызовов, обязательные проверки, запреты. Входит в системный промпт; неправильные правила ведут к лишним или опасным вызовам инструментов. Рекомендуется указывать обязательные проверки перед операциями изменения данных.',
    placeholder: 'Всегда вызывай netbox_search перед изменениями...',
    rows: 6,
  },
];

const OUTPUT_FIELDS: FieldConfig[] = [
  {
    key: 'output_format',
    type: 'textarea',
    label: 'Формат вывода',
    tooltip:
      'Структура ответа агента (Output Format): заголовки, разделы, обязательные блоки. Входит в системный промпт и определяет, как ответ будет выглядеть в интерфейсе и как его обработает рантайм. Рекомендуется задавать явные разделы, например «Диагноз / Шаги / Результат».',
    placeholder: 'Отвечай в формате:\n## Диагноз\n## Шаги\n## Результат',
    rows: 5,
  },
  {
    key: 'examples',
    type: 'textarea',
    label: 'Примеры',
    tooltip:
      'Few-shot примеры диалога (Examples): образцы «вопрос — ответ» для подстройки стиля и формата. Добавляются в системный промпт, сильно влияют на качество генерации. Рекомендуется 1–5 репрезентативных примеров реальных сценариев.',
    placeholder: 'User: проверь статус свитча...\nAssistant: ...',
    rows: 5,
  },
];

// Agent-level execution config (editable on Overview tab)
const AGENT_EXEC_FIELDS: FieldConfig[] = [
  {
    key: 'model',
    type: 'select',
    label: 'Модель',
    tooltip:
      'LLM-модель, назначенная этому агенту (override глобальной модели платформы). Определяет качество, стоимость и скорость генерации. Рекомендуется: модель, проверенная на сценариях агента; пустое значение — модель по умолчанию платформы.',
    options: [],
  },
  {
    key: 'temperature',
    type: 'number',
    label: 'Температура',
    tooltip:
      'Температура генерации (0.0–1.0): степень случайности ответов модели. Низкие значения — детерминированный ответ, высокие — более творческий, но менее предсказуемый. Рекомендуется 0–0.3 для агентов с операциями изменения данных, 0.5–0.7 для аналитики и описаний.',
    placeholder: '0.7',
    step: 0.1,
    min: 0,
    max: 1,
  },
  {
    key: 'requires_confirmation_for_write',
    type: 'boolean',
    label: 'Подтверждение операций записи',
    tooltip:
      'Требует подтверждения пользователя перед операциями изменения данных (write). Повышает безопасность за счёт дополнительных действий. Рекомендуется: включено для агентов, работающих с production-данными; выключено для read-only агентов.',
  },
  {
    key: 'risk_level',
    type: 'select',
    label: 'Уровень риска',
    tooltip:
      'Оценка риска действий агента (low/medium/high). Влияет на политику платформы: требования к подтверждениям и аудит. Рекомендуется: high — для агентов с разрушительными операциями, low — для read-only.',
    options: [
      { value: 'low', label: 'Low' },
      { value: 'medium', label: 'Medium' },
      { value: 'high', label: 'High' },
    ],
  },
  {
    key: 'logging_level',
    type: 'select',
    label: 'Уровень логирования',
    tooltip:
      'Уровень детализации трейса запуска агента (none/error/brief/full). Влияет на объём хранимых логов и возможности отладки. Рекомендуется brief для production, full — при отладке; full хранит полные промпты и ответы.',
    options: [
      { value: 'none', label: 'None — не логировать' },
      { value: 'error', label: 'Errors — только ошибки' },
      { value: 'brief', label: 'Brief — метаданные (по умолчанию)' },
      { value: 'full', label: 'Full — всё включая промты и ответы' },
    ],
  },
  {
    key: 'allow_all_collections',
    type: 'boolean',
    label: 'Разрешить все коллекции',
    tooltip:
      'Автоматически разрешает агенту все текущие и будущие коллекции, которые не заблокированы RBAC. Упрощает настройку, но расширяет доступ к данным. Рекомендуется: включено для универсальных агентов, выключено — для специализированных.',
  },
];

const AGENT_LIMIT_FIELDS: FieldConfig[] = [
  {
    key: 'llm_calls_max',
    type: 'number',
    label: 'Лимит LLM-вызовов',
    tooltip:
      'Максимальное число вызовов LLM в одном запуске агента. При превышении запуск останавливается с ошибкой. Пустое поле наследует значение по умолчанию платформы. Рекомендуется 20–100 в зависимости от сложности задач.',
  },
  {
    key: 'tool_calls_max',
    type: 'number',
    label: 'Лимит вызовов инструментов',
    tooltip:
      'Максимальное число вызовов инструментов в одном запуске агента. Ограничивает время и стоимость выполнения, защищает от циклов. Пустое поле наследует значение по умолчанию платформы. Рекомендуется 20–100.',
  },
  {
    key: 'wall_time_ms_max',
    type: 'number',
    label: 'Таймаут выполнения (мс)',
    tooltip:
      'Максимальное реальное время (wall time) одного запуска агента в миллисекундах. При превышении запуск принудительно останавливается. Пустое поле наследует значение по умолчанию платформы. Рекомендуется 300000 (5 мин) для сложных задач, 60000 для быстрых.',
  },
];

const INFO_FIELDS: FieldConfig[] = [
  {
    key: 'launch_modes',
    type: 'custom',
    label: 'Способы запуска',
    tooltip:
      'Каналы запуска агента: Runtime (запуск из чата платформы) и A2A (agent-to-agent — вызов другим агентом как инструментом). Определяет, как агент доступен в системе. Рекомендуется: Runtime всегда, A2A — если агент планируется в многоагентных сценариях.',
    required: true,
    render: (value: AgentLaunchMode[] = [], editable, onChange) => (
      <div
        role="group"
        aria-label="Способы запуска"
        style={{ display: 'flex', flexWrap: 'wrap', gap: 16 }}
      >
        {(['runtime', 'a2a'] as const).map(mode => (
          <Checkbox
            key={mode}
            label={mode === 'runtime' ? 'Runtime' : 'A2A'}
            checked={value.includes(mode)}
            disabled={!editable}
            onChange={checked =>
              onChange(
                checked ? [...value, mode] : value.filter(item => item !== mode)
              )
            }
          />
        ))}
      </div>
    ),
  },
  {
    key: 'name',
    type: 'text',
    label: 'Название',
    tooltip:
      'Отображаемое название агента в каталоге и интерфейсе. Не влияет на работу агента. Рекомендуется: короткое и понятное, отражающее назначение, например `Network Engineer Helper`.',
    required: true,
    placeholder: 'Network Engineer Helper',
  },
  {
    key: 'slug',
    type: 'text',
    label: 'Slug (ID)',
    tooltip:
      'Уникальный машинный идентификатор агента (slug). Используется в URL и API, при вызове агента. После создания изменить нельзя. Рекомендуется: латиница, цифры и дефисы, например `network-assistant`.',
    required: true,
    editable: false,
    placeholder: 'network-assistant',
  },
  {
    key: 'status',
    type: 'badge',
    label: 'Статус',
    tooltip:
      'Статус жизненного цикла агента (active/draft/archived и т.д.). Определяет, доступен ли агент для запуска, и какие действия разрешены. Изменяется операциями публикации/архивации/удаления.',
    badgeTone: 'success',
    editable: false,
  },
  {
    key: 'description',
    type: 'textarea',
    label: 'Описание',
    tooltip:
      'Описание назначения агента: какие задачи решает, для кого предназначен. Используется в каталоге агентов и в планировщике (router) для выбора подходящего агента. Рекомендуется 1–3 предложения с ключевыми сценариями.',
    placeholder: 'Описание агента...',
    rows: 3,
  },
  {
    key: 'tags',
    type: 'tags',
    label: 'Теги',
    tooltip:
      'Категории агента для каталога и семантического роутинга. Влияют на поиск по каталогу и подбор агента планировщиком. Рекомендуется 3–6 значимых тегов: область, инструменты, тип задач.',
    placeholder: 'network, netbox, diagnostics',
  },
  {
    key: 'provides_keys',
    type: 'tags',
    label: 'Предоставляемые ключи',
    tooltip:
      'Machine-readable ключи, которые агент умеет предоставлять при needs-роутинге (например: lun_uuid, vlan_id). Планировщик по ним сопоставляет запросы с агентами. Рекомендуется указывать ключи в snake_case, реально выдаваемые агентом.',
    placeholder: 'lun_uuid, vlan_id, ip_address',
  },
];

/* ─── Component ─── */

export function AgentPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [showRestoreConfirm, setShowRestoreConfirm] = useState(false);
  const [limitsMode, setLimitsMode] = useState<'view' | 'edit'>('view');
  const [limitsForm, setLimitsForm] = useState<Record<string, unknown>>({});
  const [isAddDataModalOpen, setIsAddDataModalOpen] = useState(false);
  const [selectedCollectionId, setSelectedCollectionId] = useState('');
  const [selectedCollectionIds, setSelectedCollectionIds] = useState<
    Set<string>
  >(new Set());

  const {
    mode,
    isNew,
    entity: agent,
    isLoading,
    saving,
    formData,
    handleFieldChange,
    handleSave,
    handleEdit,
    handleCancel,
    breadcrumbs,
  } = useAgentDetail(id ?? 'new');

  const handleDelete = () => setShowDeleteConfirm(true);

  // Load LLM models for dropdown
  const { data: modelsData } = useQuery({
    queryKey: qk.admin.models.list({}),
    queryFn: () => adminApi.getModels({ type: 'llm_chat', enabled_only: true }),
  });
  const models: Model[] = modelsData?.items ?? [];

  // Filter only LLM models and create options
  const modelOptions = [
    { value: '', label: '— по умолчанию —' },
    ...models
      .filter(m => m.type === 'llm_chat' && m.enabled)
      .map(m => ({ value: m.alias, label: `${m.name} (${m.alias})` })),
  ];

  const { data: agentLimits } = useAgentExecutionLimits(agent?.slug);
  const updateAgentLimits = useUpdateAgentExecutionLimits(agent?.slug);

  // Update INFO_FIELDS: slug editable only on create
  const infoFieldsWithModels = INFO_FIELDS.map(field => {
    if (field.key === 'slug') {
      return { ...field, editable: mode === 'create' };
    }
    if (field.key === 'status') {
      return {
        ...field,
        badgeTone: (agent?.lifecycle_status === 'deprecated'
          ? 'warn'
          : 'success') as 'warn' | 'success',
      };
    }
    return field;
  });

  // Update AGENT_EXEC_FIELDS with dynamic model options
  const execFieldsWithModels = AGENT_EXEC_FIELDS.map(field => {
    if (field.key === 'model') {
      return { ...field, options: modelOptions };
    }
    return field;
  });

  // Load current version data (by version number)
  const currentVersionInfo =
    agent?.versions?.find(v => v.id === agent?.current_version_id) ||
    agent?.versions?.find(v => v.status === 'published');
  const { data: currentVersion } = useQuery({
    queryKey: qk.agents.version(id!, currentVersionInfo?.version || 1),
    queryFn: () => agentsApi.getVersion(id!, currentVersionInfo?.version || 1),
    enabled: !isNew && !!currentVersionInfo,
  });

  const { data: collectionsData } = useQuery({
    queryKey: qk.collections.adminList({ page: 1, size: 100 }),
    queryFn: () => collectionsApi.listAll({ page: 1, size: 100 }),
    enabled: !isNew,
    staleTime: 30_000,
  });

  const versions = agent?.versions ?? [];

  // ─── Derived data for blocks ───
  const infoData =
    mode === 'edit' || mode === 'create'
      ? {
          ...formData,
          status:
            agent?.lifecycle_status === 'deprecated' ? 'Deprecated' : 'Active',
        }
      : {
          launch_modes: agentLaunchModes(agent),
          slug: agent?.slug || '',
          name: agent?.name || '',
          status:
            agent?.lifecycle_status === 'deprecated' ? 'Deprecated' : 'Active',
          description: agent?.description || '',
          tags: agent?.tags || [],
          provides_keys: agent?.provides_keys || [],
        };

  const execData =
    mode === 'edit' || mode === 'create'
      ? formData
      : {
          model: agent?.model || '',
          temperature: agent?.temperature ?? null,
          requires_confirmation_for_write:
            agent?.requires_confirmation_for_write ?? false,
          risk_level: agent?.risk_level || '',
          logging_level: agent?.logging_level || 'brief',
          allow_all_collections: agent?.allow_all_collections ?? false,
        };

  // Version data (read-only from current version)
  const versionData = currentVersion
    ? {
        // Prompt parts
        identity: currentVersion.identity ?? '',
        mission: currentVersion.mission ?? '',
        scope: currentVersion.scope ?? '',
        rules: currentVersion.rules ?? '',
        tool_use_rules: currentVersion.tool_use_rules ?? '',
        output_format: currentVersion.output_format ?? '',
        examples: currentVersion.examples ?? '',
        // Safety prompt constraints
        never_do: currentVersion.never_do ?? '',
        allowed_ops: currentVersion.allowed_ops ?? '',
        tags: currentVersion.tags ?? [],
        notes: currentVersion.notes ?? '',
      }
    : {
        identity: '',
        mission: '',
        scope: '',
        rules: '',
        tool_use_rules: '',
        output_format: '',
        examples: '',
        never_do: '',
        allowed_ops: '',
        tags: [],
        notes: '',
      };

  const allowAllCollections = Boolean(
    mode === 'edit' || mode === 'create'
      ? formData.allow_all_collections
      : agent?.allow_all_collections
  );
  const allowedCollectionIds = useMemo(
    () =>
      Array.isArray(agent?.allowed_collection_ids)
        ? agent.allowed_collection_ids
        : [],
    [agent?.allowed_collection_ids]
  );

  const collectionsWithBindings = useMemo(() => {
    const source = collectionsData?.items ?? [];
    return source.filter(collection => !!collection.data_instance_id);
  }, [collectionsData?.items]);

  const availableCollectionOptions = useMemo(() => {
    return collectionsWithBindings
      .filter(collection => !allowedCollectionIds.includes(collection.id))
      .map(collection => ({
        value: collection.id,
        label: `${collection.name} (${collection.slug})`,
      }));
  }, [collectionsWithBindings, allowedCollectionIds]);

  const dataBindingRows = useMemo(() => {
    const collectionById = new Map<string, Collection>(
      collectionsWithBindings.map(collection => [collection.id, collection])
    );
    return allowedCollectionIds.map(collectionId => {
      const collection = collectionById.get(collectionId);
      return {
        id: collectionId,
        collection_name: collection?.name ?? '—',
        collection_slug: collection?.slug ?? '—',
        collection_type: collection?.collection_type ?? '—',
        collection_id: collectionId,
      };
    });
  }, [allowedCollectionIds, collectionsWithBindings]);

  const dataBindingColumns: DataTableColumn<{
    id: string;
    collection_name: string;
    collection_slug: string;
    collection_type: string;
    collection_id: string;
  }>[] = [
    {
      key: 'collection_name',
      label: 'Коллекция',
      render: row => row.collection_name,
    },
    {
      key: 'collection_slug',
      label: 'Slug коллекции',
      render: row => <code>{row.collection_slug}</code>,
    },
    {
      key: 'collection_type',
      label: 'Тип',
      render: row => row.collection_type,
    },
    {
      key: 'collection_id',
      label: 'ID коллекции',
      render: row => <code>{row.collection_id}</code>,
    },
  ];

  const updateBindingsMutation = useMutation({
    mutationFn: async (payload: {
      allowed_collection_ids?: string[];
      allow_all_collections?: boolean;
    }) => {
      if (!id) return;
      await agentsApi.update(id, payload);
    },
    onSuccess: async () => {
      if (!id) return;
      await queryClient.invalidateQueries({ queryKey: qk.agents.detail(id) });
      setSelectedCollectionIds(new Set());
    },
  });

  const openAddDataModal = () => {
    setSelectedCollectionId(availableCollectionOptions[0]?.value ?? '');
    setIsAddDataModalOpen(true);
  };

  const handleAddDataBinding = async () => {
    const selectedCollection = collectionsWithBindings.find(
      collection => collection.id === selectedCollectionId
    );
    if (!selectedCollection) return;
    const next = Array.from(
      new Set([...allowedCollectionIds, selectedCollection.id])
    );
    await updateBindingsMutation.mutateAsync({
      allowed_collection_ids: next,
      allow_all_collections: false,
    });
    setIsAddDataModalOpen(false);
  };

  const handleRemoveSelectedBindings = async () => {
    const toRemove = selectedCollectionIds;
    if (toRemove.size === 0) return;
    const next = allowedCollectionIds.filter(
      collectionId => !toRemove.has(collectionId)
    );
    await updateBindingsMutation.mutateAsync({
      allowed_collection_ids: next,
      allow_all_collections: false,
    });
  };

  // ─── Render ───
  return (
    <>
      <EntityPageV2
        title={isNew ? 'Новый агент' : agent?.name || 'Агент'}
        mode={mode}
        breadcrumbs={breadcrumbs}
        loading={!isNew && isLoading}
        saving={saving}
        backPath="/admin/agents"
        onSave={handleSave}
        onCancel={handleCancel}
        onDelete={handleDelete}
        headerActions={
          mode === 'view' && agent?.lifecycle_status === 'deprecated' ? (
            <Button
              variant="outline"
              onClick={() => setShowRestoreConfirm(true)}
            >
              Восстановить
            </Button>
          ) : undefined
        }
      >
        <Tab
          title="Обзор"
          layout="grid"
          id="overview"
          actions={buildEntityCrudActions({
            mode,
            saving,
            tone: 'default',
            lifecycleStatus: agent?.lifecycle_status,
            onEdit: handleEdit,
            onSave: handleSave,
            onCancel: handleCancel,
            onDelete: () => setShowDeleteConfirm(true),
          })}
        >
          {/* Row 1: Basic Info (1/2) + Routing (1/2) */}
          <Block
            title="Основная информация"
            icon="agent"
            iconVariant="info"
            width="1/2"
            fields={infoFieldsWithModels}
            data={infoData}
            editable={mode === 'edit' || mode === 'create'}
            onChange={handleFieldChange}
          />

          {/* Row 1 right: Execution config */}
          <Block
            title="Конфигурация исполнения"
            icon="settings"
            iconVariant="primary"
            width="1/2"
            fields={execFieldsWithModels}
            data={execData}
            editable={mode === 'edit' || mode === 'create'}
            onChange={handleFieldChange}
          />
        </Tab>

        {!isNew && (
          <Tab
            title="Лимиты"
            layout="grid"
            actions={buildEntityCrudActions({
              mode: limitsMode,
              saving: updateAgentLimits.isPending,
              tone: 'default',
              onEdit: () => {
                setLimitsForm({ ...(agentLimits?.own || {}) });
                setLimitsMode('edit');
              },
              onSave: async () => {
                await updateAgentLimits.mutateAsync(limitsForm);
                setLimitsMode('view');
              },
              onCancel: () => {
                setLimitsMode('view');
                setLimitsForm({});
              },
            })}
          >
            <Block
              title="Лимиты агента"
              icon="gauge"
              iconVariant="warning"
              width="full"
              fields={AGENT_LIMIT_FIELDS}
              data={
                limitsMode === 'edit'
                  ? limitsForm
                  : agentLimits?.effective || {}
              }
              editable={limitsMode === 'edit'}
              onChange={
                limitsMode === 'edit'
                  ? (key, value) =>
                      setLimitsForm(prev => ({ ...prev, [key]: value }))
                  : undefined
              }
            />
          </Tab>
        )}

        {/* ── Tab 2: Промпт (только для просмотра) ── */}
        {!isNew && currentVersionInfo && (
          <Tab title="Промпт" layout="grid" id="prompt" actions={undefined}>
            <Block
              title="Identity & Mission"
              icon="user"
              iconVariant="primary"
              width="1/2"
              fields={PROMPT_FIELDS}
              data={versionData}
              editable={false}
            />
            <Block
              title="Rules & Tool Use"
              icon="list"
              iconVariant="primary"
              width="1/2"
              fields={RULES_FIELDS}
              data={versionData}
              editable={false}
            />
            <Block
              title="Output Format & Examples"
              icon="file-text"
              iconVariant="info"
              width="full"
              fields={OUTPUT_FIELDS}
              data={versionData}
              editable={false}
            />
          </Tab>
        )}

        {/* ── Tab 3: Выполнение — только safety prompt constraints ── */}
        {!isNew && currentVersionInfo && (
          <Tab
            title="Выполнение"
            layout="grid"
            id="execution"
            actions={undefined}
          >
            <Block
              title="Safety Constraints"
              icon="shield"
              iconVariant="info"
              width="full"
              fields={[
                {
                  key: 'never_do',
                  type: 'textarea',
                  label: 'Запрещённые действия',
                  tooltip:
                    'Список действий, которые агенту категорически запрещено выполнять (Never Do). Встраивается в системный промпт как жёсткое ограничение и проверяется рантаймом. Рекомендуется перечислять конкретные операции: «удаление устройств», «изменение VLAN без согласования».',
                  rows: 4,
                },
                {
                  key: 'allowed_ops',
                  type: 'textarea',
                  label: 'Допустимые операции',
                  tooltip:
                    'Перечень операций, которые агенту разрешено выполнять (Allowed Ops). Определяет границы разрешённых действий при работе с данными. Рекомендуется перечислять операции явно; всё, что не указано, — запрещено.',
                  rows: 4,
                },
              ]}
              data={versionData}
              editable={false}
            />
          </Tab>
        )}

        {!isNew && (
          <Tab
            title="Допустимые коллекции"
            layout="full"
            id="available-data"
            badge={dataBindingRows.length}
            actions={[
              <Button
                key="add-data-binding"
                onClick={openAddDataModal}
                disabled={
                  allowAllCollections ||
                  availableCollectionOptions.length === 0 ||
                  updateBindingsMutation.isPending
                }
              >
                Добавить коллекцию
              </Button>,
              <Button
                key="remove-data-binding"
                variant="danger"
                onClick={handleRemoveSelectedBindings}
                disabled={
                  allowAllCollections ||
                  selectedCollectionIds.size === 0 ||
                  updateBindingsMutation.isPending
                }
              >
                Удалить
              </Button>,
            ]}
          >
            <div
              style={{
                marginBottom: 12,
                color: 'var(--text-secondary)',
                fontSize: 13,
              }}
            >
              {allowAllCollections
                ? 'Для этого агента включен режим "разрешить все коллекции". Ему доступны все текущие и будущие коллекции, которые не запрещены RBAC.'
                : 'Пустой список означает, что агенту не разрешена ни одна коллекция. В этом режиме ему остаются только системные операции без collection binding.'}
            </div>
            <DataTable
              columns={dataBindingColumns}
              data={dataBindingRows}
              keyField="id"
              emptyText={
                allowAllCollections
                  ? 'Доступ ко всем коллекциям включен переключателем.'
                  : 'Нет разрешенных коллекций. Добавьте связь с коллекцией или включите доступ ко всем коллекциям.'
              }
              selectable
              selectedKeys={selectedCollectionIds}
              onSelectionChange={keys => {
                if (allowAllCollections) return;
                setSelectedCollectionIds(new Set(Array.from(keys).map(String)));
              }}
            />
          </Tab>
        )}

        <Tab
          title="Версии"
          layout="full"
          badge={versions.length}
          actions={[
            <Button
              key="create"
              onClick={() => navigate(`/admin/agents/${id}/versions/new`)}
            >
              Создать версию
            </Button>,
          ]}
        >
          <VersionsBlock
            entityType="agent"
            versions={versions}
            recommendedVersionId={agent?.current_version_id ?? undefined}
            onSelectVersion={v =>
              navigate(`/admin/agents/${id}/versions/${v.version}`)
            }
          />
        </Tab>
      </EntityPageV2>

      <LifecycleDeleteDialog
        open={showDeleteConfirm}
        kind="agent"
        entityId={id || ''}
        entityLabel={agent?.name || 'Агент'}
        onCancel={() => setShowDeleteConfirm(false)}
        onSuccess={() => {
          queryClient.invalidateQueries({ queryKey: qk.agents.list({}) });
          if (id) {
            queryClient.invalidateQueries({ queryKey: qk.agents.detail(id) });
          }
          setShowDeleteConfirm(false);
          navigate('/admin/agents');
        }}
      />

      <LifecycleRestoreDialog
        open={showRestoreConfirm}
        kind="agent"
        entityId={id || ''}
        entityLabel={agent?.name || 'Агент'}
        onCancel={() => setShowRestoreConfirm(false)}
        onSuccess={() => {
          queryClient.invalidateQueries({ queryKey: qk.agents.list({}) });
          if (id) {
            queryClient.invalidateQueries({ queryKey: qk.agents.detail(id) });
          }
          setShowRestoreConfirm(false);
        }}
      />

      <FormModal
        open={isAddDataModalOpen}
        title="Добавить доступные данные"
        onClose={() => setIsAddDataModalOpen(false)}
        onSubmit={handleAddDataBinding}
        saving={updateBindingsMutation.isPending}
        submitDisabled={!selectedCollectionId}
        submitLabel="Добавить"
      >
        <div style={{ display: 'grid', gap: 8 }}>
          <div style={{ fontSize: 12, color: 'var(--text-tertiary)' }}>
            Коллекция
          </div>
          <Select
            value={selectedCollectionId}
            onChange={setSelectedCollectionId}
            options={availableCollectionOptions}
            placeholder="Выберите коллекцию"
          />
        </div>
      </FormModal>
    </>
  );
}
