/**
 * InstancePage v3 — просмотр/создание/редактирование/удаление коннектора.
 *
 * Classification axes: connector_type (data|mcp|model|integration), connector_subtype (sql|api), placement (local|remote).
 */
import { useParams, useNavigate } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useMemo } from 'react';
import {
  toolInstancesApi,
  credentialsApi,
  type ToolInstanceDetail,
  type ToolInstanceCreate,
  type ToolInstanceUpdate,
  type ToolInstance,
} from '@/shared/api';
import { qk } from '@/shared/api/keys';
import { useEntityEditor } from '@/shared/hooks/useEntityEditor';
import { useErrorToast, useSuccessToast } from '@/shared/ui/Toast';
import {
  ADMIN_ACTION_LABELS,
  ADMIN_ENTITY_LABELS,
} from '@/shared/constants/adminLabels';
import { EntityPageV2, Tab } from '@/shared/ui/EntityPage';
import {
  buildEntityCrudActions,
  composeEntityActions,
} from '@/shared/ui/EntityPage/entityCrudActions';
import { Block, type FieldConfig } from '@/shared/ui/GridLayout';
import { Button, ConfirmDialog, Badge, HealthIndicator } from '@/shared/ui';
import DataTable, {
  type DataTableColumn,
} from '@/shared/ui/DataTable/DataTable';
import { type Credential } from '@/shared/api/credentials';
import { TOOLS_PATH } from '../shared/toolCatalog';

/* ─── Field configs ─── */

const INFO_FIELDS: FieldConfig[] = [
  {
    key: 'slug',
    type: 'text',
    label: 'Slug (ID)',
    tooltip:
      'Уникальный идентификатор коннектора (slug). Используется в URL и API. После создания изменить нельзя. Рекомендуется: короткие имена из латиницы, цифр и дефисов, например `my-instance`.',
    placeholder: 'my-instance',
    editable: false,
  },
  {
    key: 'name',
    type: 'text',
    label: 'Название',
    tooltip:
      'Отображаемое название коннектора в интерфейсе платформы. Не влияет на работу коннектора. Рекомендуется описательное название с окружением, например `Postgres NetBox (prod)`.',
    required: true,
    placeholder: 'My Tool Instance',
  },
  {
    key: 'description',
    type: 'textarea',
    label: 'Описание',
    tooltip:
      'Свободное текстовое описание коннектора: для чего используется, окружение, особенности. Отображается только в интерфейсе платформы. Рекомендуется указывать окружение (dev/prod) и владельца.',
    placeholder: 'Описание коннектора...',
    rows: 3,
  },
  {
    key: 'is_active',
    type: 'boolean',
    label: 'Активен',
    tooltip:
      'Разрешает использовать коннектор платформой. Неактивный коннектор не предлагается в агентах и инструментах, но сам внешний сервис останавливается. Рекомендуется отключать, а не удалять, временно неиспользуемые коннекторы.',
  },
];

const CLASSIFICATION_FIELDS: FieldConfig[] = [
  {
    key: 'connector_type',
    type: 'select',
    label: 'Тип коннектора',
    tooltip:
      'Категория коннектора: Data (источник данных), MCP (провайдер инструментов), Model (провайдер моделей), Integration (внешняя интеграция). Определяет, каким сущностям доступен коннектор, и какие настройки конфигурации отображаются. Рекомендуется не менять тип у рабочих коннекторов — сохранённый config может стать несовместимым.',
    options: [
      { value: 'data', label: 'Data — источник данных' },
      { value: 'mcp', label: 'MCP — провайдер инструментов' },
      { value: 'model', label: 'Model — провайдер моделей' },
      { value: 'integration', label: 'Integration — внешняя интеграция' },
    ],
  },
  {
    key: 'connector_subtype',
    type: 'select',
    label: 'Подтип',
    tooltip:
      'Способ подключения data-коннектора к источнику данных: SQL (база данных) или API (HTTP-сервис). Отображается и обязателен только для типа Data. Определяет, какие поля конфигурации показываются. Рекомендуется: SQL — для прямых подключений к БД, API — для HTTP-сервисов.',
    options: [
      { value: 'sql', label: 'SQL' },
      { value: 'api', label: 'API' },
    ],
  },
  {
    key: 'mcp_connection_mode',
    type: 'select',
    label: 'Режим подключения MCP',
    tooltip:
      'Способ подключения к MCP-серверу. Adapter — платформа ходит через собственный шлюз (broker/shim). Direct — платформа обращается к внешнему MCP-серверу напрямую по HTTP, передавая статический токен провайдера в заголовке Authorization. Отображается только для типа MCP. Рекомендуется Direct для внешних нативных MCP-серверов.',
    options: [
      { value: 'adapter', label: 'Adapter — через платформенный шлюз' },
      { value: 'direct', label: 'Direct — внешний сервер напрямую' },
    ],
  },
  {
    key: 'access_via_instance_id',
    type: 'select',
    label: 'MCP-коннектор',
    tooltip:
      'Коннектор (MCP-провайдер), через который доступен data-коннектор. Запросы к данным выполняются инструментами выбранного MCP-коннектора. Рекомендуется выбирать проверенный MCP-коннектор с нужным набором инструментов.',
  },
  {
    key: 'placement',
    type: 'select',
    label: 'Размещение',
    tooltip:
      'Локальный (auto-managed — создаётся платформой автоматически) или удалённый (user-managed — создан вручную). Определяет доступные действия над коннектором. Рекомендуется: локальные коннекторы не редактировать, новые создавать как удалённые.',
    editable: false,
    options: [
      { value: 'local', label: 'Локальный (auto-managed)' },
      { value: 'remote', label: 'Удалённый (user-managed)' },
    ],
  },
];

const CONNECTION_FIELDS: FieldConfig[] = [
  {
    key: 'url',
    type: 'text',
    label: 'URL сервиса',
    tooltip:
      'Базовый URL (endpoint) сервиса коннектора, например `https://api.example.com/v1`. Платформа шлёт запросы к этому адресу. Рекомендуется указывать полный URL с протоколом и базовым путём версии API.',
    placeholder: 'https://api.example.com/v1',
  },
];

const SQL_CONFIG_FIELDS: FieldConfig[] = [
  {
    key: 'database_name',
    type: 'text',
    label: 'Имя базы данных',
    tooltip:
      'Имя базы данных для SQL-подключения. Определяет, к какой БД выполняется подключение. Рекомендуется указывать имя БД, соответствующее окружению (dev/staging/prod).',
    required: true,
    placeholder: 'netbox',
  },
  {
    key: 'schema_name',
    type: 'text',
    label: 'Схема БД',
    tooltip:
      'Схема (namespace) внутри базы данных, например `public`. Определяет, объекты какой схемы доступны коннектору. Пустое значение — схема по умолчанию сервера.',
    placeholder: 'public',
  },
];

const API_CONFIG_FIELDS: FieldConfig[] = [
  {
    key: 'base_path',
    type: 'text',
    label: 'Базовый путь API',
    tooltip:
      'Базовый путь HTTP API, например `/v1`. Добавляется к URL сервиса. Рекомендуется указывать версию API, если сервис поддерживает несколько.',
    placeholder: '/v1',
  },
  {
    key: 'timeout_seconds',
    type: 'number',
    label: 'Таймаут запроса (сек)',
    tooltip:
      'Максимальное время ожидания ответа сервиса коннектора в секундах. При превышении запрос считается упавшим. Рекомендуется 10–30 с для HTTP API и до 60 с для тяжёлых SQL-запросов.',
    placeholder: '30',
  },
];

const META_FIELDS: FieldConfig[] = [
  { key: 'id', type: 'code', label: 'ID', editable: false },
  { key: 'created_at', type: 'date', label: 'Создан', editable: false },
  { key: 'updated_at', type: 'date', label: 'Обновлён', editable: false },
];

const AUTH_TYPE_LABELS: Record<string, string> = {
  token: 'API Token',
  bearer: 'Bearer Token',
  basic: 'Basic Auth',
  api_key: 'API Key Header',
  litellm_api_key: 'LiteLLM API Key',
  oauth: 'OAuth 2.0',
};

const credentialColumns: DataTableColumn<Credential>[] = [
  {
    key: 'auth_type',
    label: 'Тип',
    render: (c: Credential) => (
      <Badge tone="neutral">
        {AUTH_TYPE_LABELS[c.auth_type] || c.auth_type}
      </Badge>
    ),
  },
  {
    key: 'is_active',
    label: 'Статус',
    render: (c: Credential) => (
      <Badge tone={c.is_active ? 'success' : 'warn'}>
        {c.is_active ? 'Активен' : 'Отключен'}
      </Badge>
    ),
  },
  {
    key: 'owner_platform',
    label: 'Уровень',
    render: (c: Credential) => {
      if (c.owner_platform) return <Badge tone="info">Platform</Badge>;
      if (c.owner_tenant_id) return <Badge tone="neutral">Tenant</Badge>;
      return <Badge tone="neutral">User</Badge>;
    },
  },
  {
    key: 'created_at',
    label: 'Создан',
    render: (c: Credential) =>
      new Date(c.created_at).toLocaleDateString('ru-RU'),
  },
];

function isSystemRuntimeInstance(instance: ToolInstance): boolean {
  const providerKind =
    typeof instance.provider_kind === 'string'
      ? instance.provider_kind.toLowerCase()
      : typeof instance.config?.provider_kind === 'string'
        ? String(instance.config.provider_kind).toLowerCase()
        : '';
  return (
    providerKind === 'local_documents' ||
    providerKind === 'local_tables' ||
    providerKind === 'local_runtime'
  );
}

/* ─── Component ─── */

export function InstancePage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const showError = useErrorToast();
  const showSuccess = useSuccessToast();

  // ─── useEntityEditor ───

  const {
    mode,
    isNew,
    isEditable,
    entity: instance,
    isLoading,
    formData,
    saving,
    showDeleteConfirm,
    setShowDeleteConfirm,
    breadcrumbs,
    handleFieldChange,
    handleSave,
    handleEdit,
    handleCancel,
    handleDelete,
    handleDeleteConfirm,
  } = useEntityEditor<
    ToolInstanceDetail,
    ToolInstanceCreate,
    ToolInstanceUpdate
  >({
    entityType: 'instance',
    entityNameLabel: 'Коннекторы',
    entityTypeLabel: 'коннектор',
    basePath: '/admin/connectors',
    listPath: '/admin/connectors',
    api: {
      get: entityId => toolInstancesApi.get(entityId),
      create: data =>
        toolInstancesApi.create(data) as Promise<ToolInstanceDetail>,
      update: (entityId, data) =>
        toolInstancesApi.update(entityId, data) as Promise<ToolInstanceDetail>,
      delete: entityId => toolInstancesApi.delete(entityId),
    },
    queryKeys: {
      list: qk.toolInstances.list({ placement: 'remote' }),
      detail: entityId => qk.toolInstances.detail(entityId),
    },
    getInitialFormData: inst => ({
      slug: inst?.slug ?? '',
      name: inst?.name ?? '',
      description: inst?.description ?? '',
      connector_type: inst?.connector_type ?? 'data',
      connector_subtype: inst?.connector_subtype ?? 'api',
      mcp_connection_mode: inst?.mcp_connection_mode ?? 'adapter',
      placement: inst?.placement ?? 'remote',
      url: inst?.url ?? '',
      access_via_instance_id: inst?.access_via_instance_id ?? '',
      is_active: inst?.is_active ?? true,
      database_name: String(inst?.config?.database_name ?? ''),
      schema_name: String(inst?.config?.schema_name ?? ''),
      base_path: String(inst?.config?.base_path ?? ''),
      timeout_seconds: Number(inst?.config?.timeout_seconds ?? 30),
    }),
    validateCreate: data => {
      if (!data.name?.trim()) return 'Введите название';
      if (data.connector_type === 'data' && !data.connector_subtype) {
        return 'Выберите подтип data-коннектора';
      }
      if (
        data.connector_type === 'data' &&
        data.connector_subtype === 'sql' &&
        !String(data.database_name ?? '').trim()
      ) {
        return 'Для SQL-коннектора укажите database_name';
      }
      return null;
    },
    transformCreate: data => {
      const config =
        data.connector_type === 'data'
          ? data.connector_subtype === 'sql'
            ? {
                database_name: String(data.database_name ?? '').trim(),
                schema_name: String(data.schema_name ?? '').trim() || undefined,
              }
            : {
                base_path: String(data.base_path ?? '').trim() || undefined,
                timeout_seconds: Number(data.timeout_seconds ?? 30),
              }
          : undefined;
      return {
        slug: data.slug || undefined,
        name: data.name,
        description: data.description || undefined,
        connector_type: data.connector_type || 'data',
        connector_subtype:
          data.connector_type === 'data'
            ? data.connector_subtype || 'api'
            : undefined,
        mcp_connection_mode:
          data.connector_type === 'mcp'
            ? data.mcp_connection_mode || 'adapter'
            : undefined,
        url: data.url || undefined,
        access_via_instance_id: data.access_via_instance_id || undefined,
        config,
      };
    },
    transformUpdate: data => {
      const config =
        data.connector_type === 'data'
          ? data.connector_subtype === 'sql'
            ? {
                database_name: String(data.database_name ?? '').trim(),
                schema_name: String(data.schema_name ?? '').trim() || undefined,
              }
            : {
                base_path: String(data.base_path ?? '').trim() || undefined,
                timeout_seconds: Number(data.timeout_seconds ?? 30),
              }
          : undefined;
      return {
        name: data.name,
        description: data.description,
        connector_type: data.connector_type,
        connector_subtype:
          data.connector_type === 'data'
            ? data.connector_subtype || 'api'
            : null,
        mcp_connection_mode:
          data.connector_type === 'mcp'
            ? data.mcp_connection_mode || undefined
            : undefined,
        url: data.url || undefined,
        access_via_instance_id: data.access_via_instance_id || null,
        config,
        is_active: data.is_active,
      };
    },
    messages: {
      create: 'Коннектор создан',
      update: 'Коннектор обновлён',
      delete: 'Коннектор удалён',
    },
  });

  // ─── Queries ───

  const { data: allInstances = [] } = useQuery({
    queryKey: qk.toolInstances.list({
      connector_type: 'mcp',
      placement: 'remote',
    }),
    queryFn: () =>
      toolInstancesApi.list({ connector_type: 'mcp', placement: 'remote' }),
    staleTime: 300_000,
  });

  const { data: credentials = [] } = useQuery({
    queryKey: [...qk.credentials.list({ instance_id: id! }), 'instance'],
    queryFn: () => credentialsApi.list({ instance_id: id! }),
    enabled: !isNew && !!id,
  });

  // ─── Health check ───

  const healthCheckMutation = useMutation({
    mutationFn: () => toolInstancesApi.healthCheck(id!),
    onSuccess: result => {
      showSuccess(`Health: ${result.status}`);
      queryClient.invalidateQueries({ queryKey: qk.toolInstances.detail(id!) });
    },
    onError: (err: Error) => showError(err.message),
  });

  // ─── Derived ───

  const isDataInstance =
    (isEditable ? formData.connector_type : instance?.connector_type) ===
    'data';
  const isMcpInstance =
    (isEditable ? formData.connector_type : instance?.connector_type) ===
    'mcp';
  const isRemote =
    (isEditable ? formData.placement : instance?.placement) === 'remote';
  const isSystemInstance = instance ? isSystemRuntimeInstance(instance) : false;

  const serviceInstanceOptions = allInstances
    .filter((i: ToolInstance) => i.connector_type === 'mcp' && i.id !== id)
    .map((i: ToolInstance) => ({ value: i.id, label: i.name }));

  const viewData = {
    slug: instance?.slug ?? '',
    name: instance?.name ?? '',
    description: instance?.description ?? '',
    connector_type: instance?.connector_type ?? 'data',
    connector_subtype: instance?.connector_subtype ?? 'api',
    mcp_connection_mode: instance?.mcp_connection_mode ?? 'adapter',
    placement: instance?.placement ?? 'remote',
    url: instance?.url ?? '',
    access_via_instance_id: instance?.access_via_instance_id ?? '',
    is_active: instance?.is_active ?? false,
    database_name: String(instance?.config?.database_name ?? ''),
    schema_name: String(instance?.config?.schema_name ?? ''),
    base_path: String(instance?.config?.base_path ?? ''),
    timeout_seconds: Number(instance?.config?.timeout_seconds ?? 30),
    health_status: instance?.health_status ?? 'unknown',
    id: instance?.id ?? '',
    created_at: instance?.created_at ?? '',
    updated_at: instance?.updated_at ?? '',
  };

  const blockData = isEditable ? formData : viewData;

  // Slug editable only on create
  const infoFieldsForMode = isNew
    ? INFO_FIELDS.map(f => (f.key === 'slug' ? { ...f, editable: true } : f))
    : INFO_FIELDS;

  const classificationFieldsForMode = useMemo(() => {
    const connectorOptions = [
      { value: '', label: 'Без MCP (напрямую)' },
      ...serviceInstanceOptions,
    ];

    let fields = CLASSIFICATION_FIELDS.map(field =>
      field.key === 'access_via_instance_id'
        ? { ...field, options: connectorOptions }
        : field
    );

    if (isEditable) {
      fields = fields.filter(field => field.key !== 'placement');
    }

    // mcp_connection_mode is relevant only for MCP providers.
    fields = fields.filter(
      field => field.key !== 'mcp_connection_mode' || isMcpInstance
    );

    if (!isDataInstance) {
      return fields.filter(
        field =>
          field.key !== 'access_via_instance_id' &&
          field.key !== 'connector_subtype'
      );
    }

    return fields;
  }, [isDataInstance, isMcpInstance, isEditable, serviceInstanceOptions]);

  const connectionFieldsForMode = useMemo(
    () => (isRemote ? CONNECTION_FIELDS : []),
    [isRemote]
  );
  const dataSubtype =
    (isEditable ? formData.connector_subtype : viewData.connector_subtype) ||
    'api';
  const connectorConfigFields = useMemo(() => {
    if (!isDataInstance) return [];
    return dataSubtype === 'sql' ? SQL_CONFIG_FIELDS : API_CONFIG_FIELDS;
  }, [isDataInstance, dataSubtype]);

  // ─── Create mode ───

  if (isNew) {
    return (
      <EntityPageV2
        title="Новый коннектор"
        mode="create"
        saving={saving}
        breadcrumbs={breadcrumbs}
        backPath="/admin/connectors"
        onSave={handleSave}
        onCancel={handleCancel}
      >
        <Tab title="Создание" layout="grid">
          <Block
            title="Основная информация"
            icon="server"
            iconVariant="info"
            width="1/2"
            fields={infoFieldsForMode}
            data={formData}
            editable
            onChange={handleFieldChange}
            headerActions={
              <HealthIndicator
                healthStatus={formData.health_status}
                isActive={formData.is_active}
              />
            }
          />
          <Block
            title="Классификация"
            icon="layers"
            iconVariant="primary"
            width="1/2"
            height="stretch"
            fields={classificationFieldsForMode}
            data={formData}
            editable
            onChange={handleFieldChange}
          />
          {connectionFieldsForMode.length > 0 && (
            <Block
              title="Подключение"
              icon="link"
              iconVariant="info"
              width="1/2"
              fields={connectionFieldsForMode}
              data={formData}
              editable
              onChange={handleFieldChange}
            />
          )}
          {connectorConfigFields.length > 0 && (
            <Block
              title="Параметры коннектора"
              icon="code"
              iconVariant="info"
              width="full"
              fields={connectorConfigFields}
              data={formData}
              editable
              onChange={handleFieldChange}
            />
          )}
        </Tab>
      </EntityPageV2>
    );
  }

  // ─── View / Edit mode ───

  const placementLabel =
    instance?.placement === 'local' ? 'локальный' : 'удалённый';
  const kindLabel = instance?.connector_type ?? 'data';

  return (
    <>
      <EntityPageV2
        title={
          instance
            ? `${instance.name} (${kindLabel} · ${placementLabel})`
            : 'Коннектор'
        }
        mode={mode}
        loading={isLoading}
        saving={saving}
        breadcrumbs={breadcrumbs}
        headerActions={
          isSystemInstance ? (
            <Badge tone="warn">system managed</Badge>
          ) : undefined
        }
      >
        {/* ── Tab 1: Обзор ── */}
        <Tab
          title="Обзор"
          layout="grid"
          id="overview"
          actions={composeEntityActions({
            crud: buildEntityCrudActions({
              mode,
              saving,
              tone: 'default',
              onEdit: isSystemInstance ? undefined : handleEdit,
              onSave: handleSave,
              onCancel: handleCancel,
              onDelete: isSystemInstance ? undefined : handleDelete,
              showDeleteInView: !isSystemInstance,
            }),
            extra:
              mode === 'view'
                ? [
                    ...(instance?.connector_type === 'mcp'
                      ? [
                          <Button
                            key="tools"
                            variant="outline"
                            onClick={() =>
                              navigate(
                                `${TOOLS_PATH}?${new URLSearchParams({ provider: instance.id })}`
                              )
                            }
                          >
                            Инструменты
                          </Button>,
                        ]
                      : []),
                    ...(instance?.connector_type !== 'integration'
                      ? [
                          <Button
                            key="health"
                            variant="success"
                            onClick={() => healthCheckMutation.mutate()}
                            disabled={healthCheckMutation.isPending}
                          >
                            {healthCheckMutation.isPending
                              ? 'Проверка...'
                              : ADMIN_ACTION_LABELS.check}
                          </Button>,
                        ]
                      : []),
                  ]
                : [],
            extraPosition: 'beforeCrud',
          })}
        >
          <Block
            title="Основная информация"
            icon="server"
            iconVariant="info"
            width="1/2"
            fields={infoFieldsForMode}
            data={blockData}
            editable={isEditable}
            onChange={handleFieldChange}
            headerActions={
              <HealthIndicator
                healthStatus={viewData.health_status}
                isActive={blockData.is_active}
              />
            }
          />
          <Block
            title="Классификация"
            icon="layers"
            iconVariant="primary"
            width="1/2"
            height="stretch"
            fields={classificationFieldsForMode}
            data={blockData}
            editable={isEditable}
            onChange={handleFieldChange}
          />
          {connectionFieldsForMode.length > 0 && (
            <Block
              title="Подключение"
              icon="link"
              iconVariant="info"
              width="1/2"
              fields={connectionFieldsForMode}
              data={blockData}
              editable={isEditable}
              onChange={handleFieldChange}
            />
          )}
          <Block
            title="Метаданные"
            icon="database"
            iconVariant="info"
            width="1/2"
            fields={META_FIELDS}
            data={viewData}
          />
        </Tab>

        {connectorConfigFields.length > 0 && (
          <Tab title="Параметры" layout="grid" id="config">
            <Block
              title="Параметры коннектора"
              icon="code"
              iconVariant="info"
              width="full"
              fields={connectorConfigFields}
              data={blockData}
              editable={isEditable}
              onChange={handleFieldChange}
            />
          </Tab>
        )}

        {/* ── Tab 3: Креденшалы ── */}
        <Tab
          title="Креденшалы"
          layout="full"
          id="credentials"
          badge={credentials.length}
          actions={[
            <Button
              key="add"
              onClick={() =>
                navigate(`/admin/credentials/new?instance_id=${id}`)
              }
            >
              {`${ADMIN_ACTION_LABELS.add} ${ADMIN_ENTITY_LABELS.access}`}
            </Button>,
          ]}
        >
          <DataTable<Credential>
            columns={credentialColumns}
            data={credentials}
            keyField="id"
            emptyText="Нет доступов. Нажмите «Добавить доступ»."
            onRowClick={c => navigate(`/admin/credentials/${c.id}`)}
          />
        </Tab>
      </EntityPageV2>

      <ConfirmDialog
        open={showDeleteConfirm}
        title="Удалить коннектор?"
        message={`Удаление коннектора "${instance?.name}" также удалит все привязанные доступы. Это действие необратимо.`}
        confirmLabel="Удалить"
        cancelLabel="Отмена"
        variant="danger"
        onConfirm={handleDeleteConfirm}
        onCancel={() => setShowDeleteConfirm(false)}
      />
    </>
  );
}
