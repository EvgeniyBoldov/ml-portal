/**
 * AgentVersionPage - Admin page for managing Agent Versions
 *
 * Tabs:
 * 1. Промпт — prompt parts (identity, mission, scope, rules, tool_use_rules, output_format, examples)
 * 2. Выполнение — safety knobs + заметки
 */
import { useState } from 'react';
import { useParams } from 'react-router-dom';
import { EntityPageV2, Tab, type BreadcrumbItem } from '@/shared/ui';
import { AIGenerateButton } from '@/shared/ui/AIGenerateButton';
import { ContractAwareEditor } from '@/shared/ui/ContractAwareEditor/ContractAwareEditor';
import { Block, type FieldConfig } from '@/shared/ui/GridLayout';
import {
  getVersionStatusPresentation,
  useVersionLifecycleActions,
} from '@/shared/hooks/useVersionLifecycleActions';
import { useAgentVersionEditor } from '@/shared/api/hooks';
import { Textarea, ConfirmDialog } from '@/shared/ui';

/* ─── Field configs ─── */

const IDENTITY_FIELDS: FieldConfig[] = [
  {
    key: 'identity',
    type: 'custom',
    label: 'Идентичность',
    tooltip:
      'Роль и персона агента (Identity): кем является агент и в каком качестве отвечает. Входит в системный промпт версии и влияет на стиль и экспертизу ответов. Рекомендуется: 1–3 предложения, например «Ты — опытный сетевой инженер».',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Identity"
        disabled={!editable}
        rows={4}
        placeholder="Ты — опытный сетевой инженер..."
      />
    ),
  },
  {
    key: 'mission',
    type: 'custom',
    label: 'Миссия',
    tooltip:
      'Предназначение агента (Mission): какую задачу выполняет и для кого. Входит в системный промпт версии, определяет приоритеты при принятии решений. Рекомендуется формулировать через глагол: «Помогаешь диагностировать и решать сетевые проблемы».',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Mission"
        disabled={!editable}
        rows={4}
        placeholder="Помогаешь диагностировать и решать сетевые проблемы..."
      />
    ),
  },
  {
    key: 'scope',
    type: 'custom',
    label: 'Границы применения',
    tooltip:
      'Границы применимости (Scope): что агент делает и что явно НЕ делает. Входит в системный промпт версии, снижает риск выхода за пределы компетенции. Рекомендуется явно указывать и позитивные, и негативные границы.',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Scope"
        disabled={!editable}
        rows={4}
        placeholder="Работаешь только с сетевым оборудованием. НЕ занимаешься серверами..."
      />
    ),
  },
  {
    key: 'planner_short_info',
    type: 'custom',
    label: 'Краткая информация (для планера)',
    tooltip:
      'Короткое описание агента, используемое только планером (planner) при выборе агента под запрос. В системный промпт агента не входит. Рекомендуется 1–2 предложения: какие запросы должен закрывать этот агент и когда его вызывать.',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Short Info (Planner)"
        disabled={!editable}
        rows={3}
        placeholder="Коротко: когда этот агент должен вызываться планером"
      />
    ),
  },
];

const RULES_FIELDS: FieldConfig[] = [
  {
    key: 'rules',
    type: 'custom',
    label: 'Правила',
    tooltip:
      'Алгоритм работы и гайдлайны агента (Rules): пошаговые правила поведения при выполнении задач. Входят в системный промпт версии и напрямую влияют на качество и предсказуемость ответов. Рекомендуется: нумерованный список конкретных действий.',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Rules"
        disabled={!editable}
        rows={6}
        placeholder="1. Сначала уточни hostname или IP..."
      />
    ),
  },
  {
    key: 'tool_use_rules',
    type: 'custom',
    label: 'Правила вызова инструментов',
    tooltip:
      'Когда и как агенту вызывать инструменты (Tool Use Rules): порядок вызовов, обязательные проверки, запреты. Входит в системный промпт версии; неправильные правила ведут к лишним или опасным вызовам инструментов. Рекомендуется указывать обязательные проверки перед операциями изменения данных.',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Tool Use Rules"
        disabled={!editable}
        rows={6}
        placeholder="Всегда вызывай netbox_search перед изменениями..."
      />
    ),
  },
];

const OUTPUT_FIELDS: FieldConfig[] = [
  {
    key: 'output_format',
    type: 'custom',
    label: 'Формат вывода',
    tooltip:
      'Структура ответа агента (Output Format): заголовки, разделы, обязательные блоки. Входит в системный промпт версии и определяет, как ответ будет выглядеть в интерфейсе и как его обработает рантайм. Рекомендуется задавать явные разделы, например «Диагноз / Шаги / Результат».',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Output Format"
        disabled={!editable}
        rows={5}
        placeholder={'Отвечай в формате:\n## Диагноз\n## Шаги\n## Результат'}
      />
    ),
  },
  {
    key: 'examples',
    type: 'custom',
    label: 'Примеры',
    tooltip:
      'Few-shot примеры диалога (Examples): образцы «вопрос — ответ» для подстройки стиля и формата. Добавляются в системный промпт версии, сильно влияют на качество генерации. Рекомендуется 1–5 репрезентативных примеров реальных сценариев.',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Examples"
        disabled={!editable}
        rows={5}
        placeholder={'User: проверь статус свитча...\nAssistant: ...'}
      />
    ),
  },
];

const SAFETY_FIELDS: FieldConfig[] = [
  {
    key: 'never_do',
    type: 'custom',
    label: 'Запрещённые действия',
    tooltip:
      'Список действий, которые агенту категорически запрещено выполнять (Never Do). Встраивается в системный промпт версии как жёсткое ограничение и проверяется рантаймом. Рекомендуется перечислять конкретные операции: «удаление данных без подтверждения», «изменение VLAN без согласования».',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Never Do"
        disabled={!editable}
        rows={3}
        placeholder="Никогда не удаляй данные без подтверждения..."
      />
    ),
  },
  {
    key: 'allowed_ops',
    type: 'custom',
    label: 'Допустимые операции',
    tooltip:
      'Перечень операций, которые агенту разрешено выполнять (Allowed Ops): read, search, create_ticket и т.д. Определяет границы разрешённых действий при работе с данными. Рекомендуется перечислять операции явно; всё, что не указано, — запрещено.',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Allowed Ops"
        disabled={!editable}
        rows={3}
        placeholder="read, search, create_ticket..."
      />
    ),
  },
  {
    key: 'supports_dynamic_contracts',
    type: 'boolean',
    label: 'Разрешить динамические контракты',
    tooltip:
      'Разрешает компилятору задач принимать проверенные динамические контракты, сгенерированные во время выполнения. Расширяет гибкость агента, но повышает требования к проверкам безопасности. Рекомендуется: включено для агентов с разнообразными задачами, выключено — для строго регламентированных сценариев.',
  },
  {
    key: 'requires_fresh_retrieval',
    type: 'boolean',
    label: 'Требовать свежий поиск',
    tooltip:
      'Каждая задача должна получать свежие данные через инструменты поиска, а не полагаться на заученные знания. Снижает риск устаревших данных в ответах. Рекомендуется: включено для агентов, работающих с изменяющимися данными инфраструктуры.',
  },
  {
    key: 'task_contracts_json',
    type: 'custom',
    label: 'Контракты задач (JSON)',
    tooltip:
      'Массив опубликованных именованных контрактов задач (task contracts) в формате JSON. Контракт описывает входные данные, шаги и ожидаемый результат задачи. Валидная JSON-структура обязательна — ошибки синтаксиса блокируют загрузку версии. Рекомендуется поддерживать контракты только для устойчивых типовых задач.',
    render: (value, editable, onChange) => (
      <Textarea
        id="agent-task-contracts-json"
        aria-label="Task contracts (JSON)"
        rows={10}
        value={String(value ?? '[]')}
        disabled={!editable}
        onChange={event => onChange(event.target.value)}
        spellCheck={false}
      />
    ),
  },
];

const NOTES_FIELDS: FieldConfig[] = [
  {
    key: 'notes',
    type: 'custom',
    label: 'Заметки к версии',
    tooltip:
      'Служебные заметки к конкретной версии агента: что изменено относительно предыдущей версии, причины изменений. Не входят в системный промпт, видны только в админ-панели. Рекомендуется фиксировать суть изменений для аудита.',
    render: (value, editable, onChange) => (
      <ContractAwareEditor
        value={String(value ?? '')}
        onChange={onChange}
        fieldLabel="Заметки к версии"
        disabled={!editable}
        rows={3}
        placeholder="Описание изменений в этой версии..."
      />
    ),
  },
];

const META_FIELDS: FieldConfig[] = [
  { key: 'version', type: 'code', label: 'Версия', editable: false },
  {
    key: 'status',
    type: 'badge',
    label: 'Статус',
    badgeTone: 'neutral',
    editable: false,
  },
  {
    key: 'is_primary',
    type: 'badge',
    label: 'Основная версия',
    badgeTone: 'info',
    editable: false,
  },
  { key: 'created_at', type: 'date', label: 'Создана', editable: false },
  { key: 'updated_at', type: 'date', label: 'Обновлена', editable: false },
];

/* ─── Component ─── */

export function AgentVersionPage() {
  const { id, version: versionParam } = useParams<{
    id: string;
    version: string;
  }>();
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);

  const {
    mode,
    isCreate,
    versionNumber,
    saving,
    isLoading,
    canSave,
    sourceError,
    parent: agent,
    existingVersion,
    formData,
    handleFieldChange,
    handleSave,
    handleEdit,
    handleCancel,
    activateMutation: publishMutation,
    deactivateMutation: archiveMutation,
    setRecommendedMutation,
    deleteMutation,
    onActivate: onPublish,
    onDeactivate: onArchive,
    onSetRecommended,
    onDuplicate,
  } = useAgentVersionEditor(id!, versionParam);

  const isDraft = existingVersion?.status === 'draft';
  const canEdit = isCreate || isDraft;
  const isEditable = (mode === 'edit' || mode === 'create') && canEdit;

  // ─── AI Generation ───
  const availableFields = [
    {
      key: 'identity',
      label: 'Идентичность',
      description: 'Кем является агент',
    },
    { key: 'mission', label: 'Миссия', description: 'Основная задача агента' },
    {
      key: 'scope',
      label: 'Границы применения',
      description: 'Границы возможностей',
    },
    { key: 'rules', label: 'Правила', description: 'Правила поведения' },
    {
      key: 'tool_use_rules',
      label: 'Правила вызова инструментов',
      description: 'Правила использования инструментов',
    },
    {
      key: 'output_format',
      label: 'Формат вывода',
      description: 'Формат вывода',
    },
    { key: 'examples', label: 'Примеры', description: 'Примеры использования' },
    { key: 'tags', label: 'Теги', description: 'Теги для категоризации' },
  ];

  const handleAIGenerate = (filledFields: Record<string, unknown>) => {
    // Заполнить форму сгенерированными данными
    Object.entries(filledFields).forEach(([field, value]) => {
      handleFieldChange(field, value);
    });
  };

  const isPrimary = Boolean(
    agent?.current_version_id &&
      existingVersion?.id &&
      agent.current_version_id === existingVersion.id
  );

  // ─── Derived data ───
  const viewData =
    mode === 'edit' || mode === 'create'
      ? formData
      : {
          identity: existingVersion?.identity ?? '',
          mission: existingVersion?.mission ?? '',
          scope: existingVersion?.scope ?? '',
          planner_short_info: existingVersion?.planner_short_info ?? '',
          rules: existingVersion?.rules ?? '',
          tool_use_rules: existingVersion?.tool_use_rules ?? '',
          output_format: existingVersion?.output_format ?? '',
          examples: existingVersion?.examples ?? '',
          never_do: existingVersion?.never_do ?? '',
          allowed_ops: existingVersion?.allowed_ops ?? '',
          tags: existingVersion?.tags ?? [],
          task_contracts_json: JSON.stringify(
            existingVersion?.task_contracts ?? [],
            null,
            2
          ),
          supports_dynamic_contracts:
            existingVersion?.supports_dynamic_contracts ?? true,
          requires_fresh_retrieval:
            existingVersion?.requires_fresh_retrieval ?? false,
          notes: existingVersion?.notes ?? '',
        };

  const metaData = {
    version: versionNumber,
    status: getVersionStatusPresentation(existingVersion?.status).label,
    is_primary: isPrimary ? 'Да' : 'Нет',
    created_at: existingVersion?.created_at ?? '',
    updated_at: existingVersion?.updated_at ?? '',
  };

  const breadcrumbs: BreadcrumbItem[] = [
    { label: 'Агенты', href: '/admin/agents' },
    { label: agent?.name || id || '', href: `/admin/agents/${id}` },
    { label: isCreate ? 'Новая версия' : `Версия ${versionNumber}` },
  ];

  const actionButtons = useVersionLifecycleActions({
    status: existingVersion?.status,
    isCreate,
    isPrimary,
    callbacks: {
      onEdit: handleEdit,
      onPublish,
      onSetPrimary: onSetRecommended,
      onArchive,
      onClone: onDuplicate,
      onDelete: () => setShowDeleteConfirm(true),
    },
    loading: {
      publish: publishMutation.isPending,
      primary: setRecommendedMutation.isPending,
      archive: archiveMutation.isPending,
      delete: deleteMutation.isPending,
    },
  });

  // ─── Render ───
  return (
    <>
      <EntityPageV2
        title={isCreate ? 'Новая версия' : `Версия ${versionNumber}`}
        mode={mode}
        breadcrumbs={breadcrumbs}
        loading={isLoading}
        loadError={sourceError}
        saving={saving}
        backPath={`/admin/agents/${id}`}
        onSave={isEditable && canSave ? handleSave : undefined}
        onCancel={isEditable ? handleCancel : undefined}
        actionButtons={isEditable ? undefined : actionButtons}
      >
        {/* ── Tab 1: Промпт ── */}
        <Tab title="Промпт" layout="grid" id="prompt">
          <Block
            title="Identity & Mission"
            icon="user"
            iconVariant="info"
            width="1/2"
            fields={IDENTITY_FIELDS}
            data={viewData}
            editable={isEditable}
            onChange={handleFieldChange}
            headerActions={
              isEditable ? (
                <AIGenerateButton
                  entityType="agent"
                  entityId={id!}
                  description={agent?.description || ''}
                  availableFields={availableFields}
                  onFieldsFilled={handleAIGenerate}
                  context={{ agent_name: agent?.name }}
                  disabled={!agent?.description}
                  size="sm"
                />
              ) : undefined
            }
          />

          <Block
            title="Rules & Tool Use"
            icon="list"
            iconVariant="primary"
            width="1/2"
            fields={RULES_FIELDS}
            data={viewData}
            editable={isEditable}
            onChange={handleFieldChange}
          />

          <Block
            title="Output Format & Examples"
            icon="file-text"
            iconVariant="neutral"
            width="full"
            fields={OUTPUT_FIELDS}
            data={viewData}
            editable={isEditable}
            onChange={handleFieldChange}
          />
        </Tab>

        {/* ── Tab 2: Выполнение ── */}
        <Tab title="Выполнение" layout="grid" id="execution">
          <Block
            title="Safety Knobs"
            icon="shield"
            iconVariant="warn"
            width="1/2"
            fields={SAFETY_FIELDS}
            data={viewData}
            editable={isEditable}
            onChange={handleFieldChange}
          />

          <Block
            title="Заметки & Метаданные"
            icon="database"
            iconVariant="neutral"
            width="1/2"
            fields={[...NOTES_FIELDS, ...META_FIELDS]}
            data={{ ...viewData, ...metaData }}
            editable={isEditable}
            onChange={handleFieldChange}
          />
        </Tab>
      </EntityPageV2>
      <ConfirmDialog
        open={showDeleteConfirm}
        title="Удалить версию?"
        message={`Версия ${versionNumber} будет удалена без возможности восстановления.`}
        confirmLabel="Удалить"
        cancelLabel="Отмена"
        confirmLoading={deleteMutation.isPending}
        onCancel={() => setShowDeleteConfirm(false)}
        onConfirm={() => deleteMutation.mutate()}
      />
    </>
  );
}
