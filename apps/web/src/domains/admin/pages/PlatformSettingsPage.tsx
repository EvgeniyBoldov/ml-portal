/**
 * PlatformSettingsPage - Global platform configuration (singleton)
 *
 * Tabs: Модели | Ограничения | Фолбеки | Лимиты | Общие доступы | Токены интеграций
 * Uses EntityPageV2 + Tab architecture.
 */
import { modelTableColumns } from './ModelTableColumns';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { credentialsApi } from '@/shared/api/credentials';
import {
  adminApi,
  type Model,
  type ModelListResponse,
  type PlatformSettings,
  type PlatformSettingsUpdate,
} from '@/shared/api/admin';
import { qk } from '@/shared/api/keys';
import { DataTable, Button } from '@/shared/ui';
import { EntityPageV2, Tab } from '@/shared/ui';
import { buildEntityCrudActions } from '@/shared/ui/EntityPage/entityCrudActions';
import {
  ADMIN_ACTION_LABELS,
  ADMIN_ENTITY_LABELS,
} from '@/shared/constants/adminLabels';
import { IntegrationTokensPanel } from './IntegrationTokensPanel';
import { CredentialsPanel } from '@/shared/ui/CredentialsPanel';
import { Block, type FieldConfig } from '@/shared/ui/GridLayout';
import {
  usePlatformSettings,
  useUpdatePlatformSettings,
  useFillPlatformSettingsDefaults,
  usePlatformExecutionLimits,
  useUpdatePlatformExecutionLimits,
  useAgentDefaultExecutionLimits,
  useUpdateAgentDefaultExecutionLimits,
  useOrchestratorDefaultExecutionLimits,
  useUpdateOrchestratorDefaultExecutionLimits,
} from '@/shared/api/hooks/usePlatformSettings';
import { useState } from 'react';
import ConfirmDialog from '@/shared/ui/ConfirmDialog';

/* ─── Field configs ─── */

// Policy Text field
const POLICY_TEXT_FIELDS: FieldConfig[] = [
  {
    key: 'policies_text',
    type: 'textarea',
    label: 'Политики (markdown)',
    tooltip:
      'Markdown-текст правил платформы для planner и executor. Подмешивается в системные промпты агентов и влияет на их поведение. Рекомендуется краткий и однозначный список: безопасность, правила write-операций, запрещённые действия.',
    rows: 8,
    placeholder:
      '# Правила платформы\n\n## Безопасность\n- Все write операции требуют подтверждения\n- Destructive операции запрещены...\n',
  },
];

// Policy Gates fields
const POLICY_GATES_FIELDS: FieldConfig[] = [
  {
    key: 'require_confirmation_for_write',
    type: 'boolean',
    label: 'Подтверждение операций записи (write)',
    tooltip:
      'Требует подтверждения всех операций записи (создание, изменение) перед исполнением. Влияет на скорость и безопасность работы агентов. Рекомендуется включать в production.',
  },
  {
    key: 'require_confirmation_for_destructive',
    type: 'boolean',
    label: 'Подтверждение разрушительных операций (destructive)',
    tooltip:
      'Требует подтверждения разрушительных операций: необратимое удаление, очистка таблиц и т.п. Влияет на риск потери данных. Рекомендуется включать всегда.',
  },
  {
    key: 'forbid_destructive',
    type: 'boolean',
    label: 'Запрет разрушительных операций (destructive)',
    tooltip:
      'Полностью запрещает исполнение разрушительных операций — агенты не смогут выполнять необратимое удаление. Рекомендуется включать в production, отключать только в dev/test-окружениях.',
  },
  {
    key: 'forbid_write_in_prod',
    type: 'boolean',
    label: 'Запрет операций записи (write) в production',
    tooltip:
      'Запрещает операции записи в production-окружении: все записи становятся недоступны для агентов. Рекомендуется включать для production-инстансов и отключать в тестовых.',
  },
  {
    key: 'require_backup_before_write',
    type: 'boolean',
    label: 'Обязательный бэкап перед записью (write)',
    tooltip:
      'Требует создать резервную копию перед исполнением операций записи. Защищает данные, но увеличивает время выполнения. Рекомендуется включать при работе с критичными данными.',
  },
];

const FALLBACK_RUNTIME_RULES_FIELDS: FieldConfig[] = [
  {
    key: 'required_operation_retry_instruction',
    type: 'textarea',
    label: 'Инструкция повтора операции',
    tooltip:
      'Текст, который подмешивается в протокол, если агент ответил без обязательного operation_call. Влияет на поведение агента, не вызвавшего операцию. Рекомендуется явно указывать, что нужно сделать: «вызови хотя бы одну операцию перед ответом».',
    rows: 4,
    placeholder: 'Необходимо вызвать хотя бы одну операцию перед ответом...',
  },
  {
    key: 'operations_rules_text',
    type: 'textarea',
    label: 'Правила операций',
    tooltip:
      'Полная замена блока обязательных правил в промпте агентов с операциями. Влияет на формат и содержание протокола операций для всех агентов. Рекомендуется менять только при необходимости кастомизации протокола.',
    rows: 8,
    placeholder: 'ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА — соблюдай без исключений...',
  },
  {
    key: 'intent_messages',
    type: 'json',
    label: 'Сообщения намерений',
    tooltip:
      'JSON-словарь системных сообщений рантайма: agent_start, final_answer, operation_call. Определяет текст сообщений, которые видит пользователь. Рекомендуется сохранять ключи и формат без изменений.',
    rows: 6,
  },
];

const FALLBACK_NUMERIC_FIELDS: FieldConfig[] = [
  {
    key: 'default_max_iters',
    type: 'number',
    label: 'Лимит итераций по умолчанию',
    tooltip:
      'Значение по умолчанию для лимита итераций (шагов) агента. Используется, если в лимитах выполнения агента лимит не задан. Влияет на максимальную длительность работы агента. Рекомендуется 10–50.',
  },
];

const RUN_LIMIT_FIELDS: FieldConfig[] = [
  {
    key: 'wall_time_ms_max',
    type: 'number',
    label: 'Таймаут выполнения (мс)',
    tooltip:
      'Максимальное время выполнения run в миллисекундах. При превышении run останавливается. Рекомендуется 300000 (5 минут) или больше в зависимости от длительности задач.',
  },
  {
    key: 'max_parallel_tasks',
    type: 'number',
    label: 'Параллельные задачи',
    tooltip:
      'Максимальное количество задач, исполняемых одновременно в одном run. Влияет на скорость параллельного выполнения и расход ресурсов. Рекомендуется 1–10.',
  },
  {
    key: 'max_iterations',
    type: 'number',
    label: 'Итерации выполнения',
    tooltip:
      'Максимальное количество итераций (шагов) рантайма за run, включая первоначальную. Влияет на продолжительность работы агента. Рекомендуется 10–50.',
  },
  {
    key: 'max_task_executions',
    type: 'number',
    label: 'Запуски задач',
    tooltip:
      'Максимальное количество фактических запусков задач за run, включая повторы после неудачи. Влияет на устойчивость выполнения к временным сбоям. Рекомендуется 2–5.',
  },
];

const AGENT_LIMIT_FIELDS: FieldConfig[] = [
  {
    key: 'llm_calls_max',
    type: 'number',
    label: 'Лимит LLM-вызовов',
    tooltip:
      'Значение по умолчанию для максимального числа запросов к LLM за один запуск агента. Может переопределяться собственными лимитами агента. Рекомендуется 20–100.',
  },
  {
    key: 'tool_calls_max',
    type: 'number',
    label: 'Лимит вызовов инструментов',
    tooltip:
      'Значение по умолчанию для максимального числа вызовов инструментов за один запуск агента. Может переопределяться собственными лимитами агента. Рекомендуется 20–100.',
  },
  {
    key: 'wall_time_ms_max',
    type: 'number',
    label: 'Таймаут выполнения (мс)',
    tooltip:
      'Значение по умолчанию для максимального времени одного запуска агента в миллисекундах. Может переопределяться собственными лимитами агента. Рекомендуется 300000 (5 минут).',
  },
];

const ORCHESTRATOR_LIMIT_FIELDS: FieldConfig[] = [
  {
    key: 'llm_calls_max',
    type: 'number',
    label: 'Лимит LLM-вызовов',
    tooltip:
      'Значение по умолчанию для максимального числа запросов к LLM за один запуск роли оркестрации (planner, preflight, synthesizer и др.). Может переопределяться собственными лимитами роли.',
  },
  {
    key: 'wall_time_ms_max',
    type: 'number',
    label: 'Таймаут выполнения (мс)',
    tooltip:
      'Значение по умолчанию для максимального времени одного запуска роли оркестрации в миллисекундах. Может переопределяться собственными лимитами роли. Рекомендуется 300000 (5 минут).',
  },
];

const CHAT_UPLOAD_FIELDS: FieldConfig[] = [
  {
    key: 'chat_upload_max_bytes',
    type: 'number',
    label: 'Максимальный размер файла (байт)',
    tooltip:
      'Максимальный размер файла, который можно загрузить в чат, в байтах. Ограничивает вложения пользователей. Рекомендуется 52428800 (50 МБ).',
    placeholder: '52428800',
  },
  {
    key: 'chat_upload_allowed_extensions',
    type: 'text',
    label: 'Разрешённые расширения',
    tooltip:
      'Список разрешённых расширений файлов для загрузки в чат, через запятую. Файлы с другими расширениями отклоняются. Рекомендуется: txt,md,pdf,doc,docx,xls,xlsx,csv.',
    placeholder: 'txt,md,pdf,doc,docx,xls,xlsx,csv',
  },
];

export function PlatformSettingsPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [issuingIntegrationToken, setIssuingIntegrationToken] = useState(false);
  const [showConfirmDialog, setShowConfirmDialog] = useState(false);
  const [pendingUpdates, setPendingUpdates] =
    useState<PlatformSettingsUpdate | null>(null);
  const [mode, setMode] = useState<'view' | 'edit'>('view');
  const [formData, setFormData] = useState<Partial<PlatformSettings>>({});

  // Limits tab — execution limits
  const [limitsMode, setLimitsMode] = useState<'view' | 'edit'>('view');
  const [limitsForm, setLimitsForm] = useState<Record<string, unknown>>({});
  const [agentDefaultsForm, setAgentDefaultsForm] = useState<
    Record<string, unknown>
  >({});
  const [orchestratorDefaultsForm, setOrchestratorDefaultsForm] = useState<
    Record<string, unknown>
  >({});

  // ─── Queries ───────────────────────────────────────────────────────

  const { data: modelsData, isLoading: modelsLoading } =
    useQuery<ModelListResponse>({
      queryKey: qk.admin.models.list({}),
      queryFn: () => adminApi.getModels({ size: 100 }),
    });
  const models: Model[] = modelsData?.items ?? [];

  // Platform settings
  const { data: platformSettings } = usePlatformSettings();
  const updateSettings = useUpdatePlatformSettings();
  const fillPlatformDefaults = useFillPlatformSettingsDefaults();

  const { data: platformLimits } = usePlatformExecutionLimits();
  const updatePlatformLimits = useUpdatePlatformExecutionLimits();
  const { data: agentDefaultLimits } = useAgentDefaultExecutionLimits();
  const updateAgentDefaultLimits = useUpdateAgentDefaultExecutionLimits();
  const { data: orchestratorDefaultLimits } =
    useOrchestratorDefaultExecutionLimits();
  const updateOrchestratorDefaultLimits =
    useUpdateOrchestratorDefaultExecutionLimits();

  // Credentials query
  const { data: credentials = [] } = useQuery({
    queryKey: qk.credentials.list({ owner_platform: true }),
    queryFn: () => credentialsApi.list({ owner_platform: true }),
  });

  // ─── Handlers ───────────────────────────────────────────────────────

  const handleEdit = () => {
    setFormData(platformSettings || {});
    setMode('edit');
  };

  const handleCancel = () => {
    setFormData({});
    setMode('view');
  };

  const handleSave = async () => {
    setPendingUpdates(formData);
    setShowConfirmDialog(true);
  };

  const handleFieldChange = (key: string, value: any) => {
    setFormData(prev => ({ ...prev, [key]: value }));
  };

  const handleConfirmSave = () => {
    if (pendingUpdates) {
      updateSettings.mutate(pendingUpdates);
      setShowConfirmDialog(false);
      setPendingUpdates(null);
      setMode('view');
    }
  };

  const handleCancelSave = () => {
    setShowConfirmDialog(false);
    setPendingUpdates(null);
  };

  const fallbackTabActions =
    mode === 'view'
      ? [
          <Button
            key="fill-defaults"
            variant="outline"
            onClick={() => fillPlatformDefaults.mutate()}
            disabled={fillPlatformDefaults.isPending}
          >
            {fillPlatformDefaults.isPending
              ? 'Заполнение...'
              : 'Заполнить дефолтами'}
          </Button>,
          ...buildEntityCrudActions({
            mode,
            saving: updateSettings.isPending,
            tone: 'default',
            onEdit: handleEdit,
            onSave: handleSave,
            onCancel: handleCancel,
          }),
        ]
      : buildEntityCrudActions({
          mode,
          saving: updateSettings.isPending,
          tone: 'default',
          onEdit: handleEdit,
          onSave: handleSave,
          onCancel: handleCancel,
        });

  // ─── Render ────────────────────────────────────────────────────────

  return (
    <>
      <EntityPageV2
        title="Настройки платформы"
        defaultTab={
          searchParams.get('tab') === 'integrations'
            ? 'integrations'
            : undefined
        }
        mode={mode}
        breadcrumbs={[{ label: 'Настройки платформы' }]}
      >
        <Tab
          title="Модели"
          layout="full"
          id="models"
          badge={models.length}
          actions={[
            <Button
              key="add-model"
              variant="primary"
              onClick={() => navigate('/admin/platform/models/new')}
            >
              {`${ADMIN_ACTION_LABELS.add} ${ADMIN_ENTITY_LABELS.model}`}
            </Button>,
          ]}
        >
          <DataTable
            columns={modelTableColumns}
            data={models}
            keyField="id"
            loading={modelsLoading}
            emptyText="Модели не найдены."
            paginated
            pageSize={20}
            onRowClick={(m: Model) =>
              navigate(`/admin/platform/models/${m.id}`)
            }
          />
        </Tab>

        {/* ── Tab 2: Ограничения — политики, gates, файлы ── */}
        <Tab
          title="Ограничения"
          layout="grid"
          id="restrictions"
          actions={buildEntityCrudActions({
            mode,
            saving: updateSettings.isPending,
            tone: 'default',
            onEdit: handleEdit,
            onSave: handleSave,
            onCancel: handleCancel,
          })}
        >
          <Block
            title="Политики (текст)"
            icon="file-text"
            iconVariant="primary"
            width="full"
            fields={POLICY_TEXT_FIELDS}
            data={mode === 'edit' ? formData : platformSettings || {}}
            editable={mode === 'edit'}
            onChange={mode === 'edit' ? handleFieldChange : undefined}
          />

          <Block
            title="Policy Gates"
            icon="shield"
            iconVariant="primary"
            width="1/2"
            fields={POLICY_GATES_FIELDS}
            data={mode === 'edit' ? formData : platformSettings || {}}
            editable={mode === 'edit'}
            onChange={mode === 'edit' ? handleFieldChange : undefined}
          />

          <Block
            title="Файлы чата"
            icon="upload"
            iconVariant="primary"
            width="1/2"
            fields={CHAT_UPLOAD_FIELDS}
            data={mode === 'edit' ? formData : platformSettings || {}}
            editable={mode === 'edit'}
            onChange={mode === 'edit' ? handleFieldChange : undefined}
          />
        </Tab>

        {/* ── Tab 3: Фолбеки ── */}
        <Tab
          title="Фолбеки"
          layout="grid"
          id="fallbacks"
          actions={fallbackTabActions}
        >
          <Block
            title="Runtime правила"
            icon="clipboard-list"
            iconVariant="warning"
            width="2/3"
            fields={FALLBACK_RUNTIME_RULES_FIELDS}
            data={mode === 'edit' ? formData : platformSettings || {}}
            editable={mode === 'edit'}
            onChange={mode === 'edit' ? handleFieldChange : undefined}
          />

          <Block
            title="Числовые фолбеки"
            icon="settings"
            iconVariant="success"
            width="1/3"
            fields={FALLBACK_NUMERIC_FIELDS}
            data={mode === 'edit' ? formData : platformSettings || {}}
            editable={mode === 'edit'}
            onChange={mode === 'edit' ? handleFieldChange : undefined}
          />
        </Tab>

        {/* ── Tab 4: Runtime guards ── */}
        <Tab
          title="Лимиты runtime"
          layout="grid"
          id="limits"
          actions={
            limitsMode === 'view'
              ? [
                  <Button
                    key="edit"
                    onClick={() => {
                      setLimitsForm({ ...(platformLimits || {}) });
                      setLimitsMode('edit');
                    }}
                  >
                    {ADMIN_ACTION_LABELS.edit}
                  </Button>,
                ]
              : [
                  <Button
                    key="save"
                    onClick={async () => {
                      await updatePlatformLimits.mutateAsync(
                        Object.fromEntries(
                          RUN_LIMIT_FIELDS.map(field => [
                            field.key,
                            limitsForm[field.key],
                          ])
                        )
                      );
                      setLimitsMode('view');
                    }}
                    disabled={updatePlatformLimits.isPending}
                  >
                    {updatePlatformLimits.isPending
                      ? 'Сохранение...'
                      : 'Сохранить'}
                  </Button>,
                  <Button
                    key="cancel"
                    variant="outline"
                    onClick={() => setLimitsMode('view')}
                  >
                    Отмена
                  </Button>,
                ]
          }
        >
          <Block
            title="Лимиты run"
            icon="settings"
            iconVariant="info"
            width="1/2"
            tooltip="Ограничения, общие для одного выполнения графа."
            fields={RUN_LIMIT_FIELDS}
            data={
              limitsMode === 'edit' ? limitsForm : { ...(platformLimits || {}) }
            }
            editable={limitsMode === 'edit'}
            onChange={
              limitsMode === 'edit'
                ? (k, v) => setLimitsForm(prev => ({ ...prev, [k]: v }))
                : undefined
            }
          />
        </Tab>

        <Tab
          title="Лимиты по умолчанию"
          layout="grid"
          id="default-limits"
          actions={[
            <Button
              key="save-defaults"
              onClick={async () => {
                await Promise.all([
                  updateAgentDefaultLimits.mutateAsync(agentDefaultsForm),
                  updateOrchestratorDefaultLimits.mutateAsync(
                    orchestratorDefaultsForm
                  ),
                ]);
              }}
            >
              Сохранить
            </Button>,
          ]}
        >
          <Block
            title="Агенты"
            icon="bot"
            iconVariant="info"
            width="1/2"
            fields={AGENT_LIMIT_FIELDS}
            data={
              Object.keys(agentDefaultsForm).length
                ? agentDefaultsForm
                : agentDefaultLimits?.effective || {}
            }
            editable
            onChange={(key, value) =>
              setAgentDefaultsForm(prev => ({
                ...(Object.keys(prev).length
                  ? prev
                  : agentDefaultLimits?.effective || {}),
                [key]: value,
              }))
            }
          />
          <Block
            title="Оркестраторы"
            icon="route"
            iconVariant="info"
            width="1/2"
            fields={ORCHESTRATOR_LIMIT_FIELDS}
            data={
              Object.keys(orchestratorDefaultsForm).length
                ? orchestratorDefaultsForm
                : orchestratorDefaultLimits?.effective || {}
            }
            editable
            onChange={(key, value) =>
              setOrchestratorDefaultsForm(prev => ({
                ...(Object.keys(prev).length
                  ? prev
                  : orchestratorDefaultLimits?.effective || {}),
                [key]: value,
              }))
            }
          />
        </Tab>

        <Tab
          title="Общие доступы"
          layout="single"
          id="credentials"
          badge={credentials?.length || 0}
          actions={[
            <Button
              key="add-credential"
              variant="primary"
              onClick={() => navigate('/admin/credentials/new')}
            >
              {`${ADMIN_ACTION_LABELS.add} ${ADMIN_ENTITY_LABELS.access}`}
            </Button>,
          ]}
        >
          <CredentialsPanel mode="platform" />
        </Tab>

        <Tab
          title="Токены интеграций"
          layout="full"
          id="integrations"
          actions={[
            <Button
              key="issue-integration-token"
              variant="primary"
              onClick={() => setIssuingIntegrationToken(true)}
            >
              Выпустить токен
            </Button>,
          ]}
        >
          <IntegrationTokensPanel
            issuing={issuingIntegrationToken}
            onClose={() => setIssuingIntegrationToken(false)}
          />
        </Tab>
      </EntityPageV2>

      <ConfirmDialog
        open={showConfirmDialog}
        title="Подтвердите сохранение"
        message="Вы уверены, что хотите сохранить изменения в глобальных настройках платформы? Это повлияет на всех пользователей и агентов."
        confirmLabel={updateSettings.isPending ? 'Сохранение...' : 'Сохранить'}
        cancelLabel="Отмена"
        variant="warning"
        onConfirm={handleConfirmSave}
        onCancel={handleCancelSave}
      />
    </>
  );
}
