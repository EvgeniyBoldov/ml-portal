import { useMemo } from 'react';
import { useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { collectionsApi } from '@/shared/api';
import { qk } from '@/shared/api/keys';
import { EntityPageV2, Tab } from '@/shared/ui';
import { Block, type FieldConfig } from '@/shared/ui/GridLayout';
import {
  getVersionStatusPresentation,
  useVersionLifecycleActions,
} from '@/shared/hooks/useVersionLifecycleActions';
import { useCollectionVersionEditor } from '@/shared/api/hooks';

const DETAILS_FIELDS: FieldConfig[] = [
  {
    key: 'data_description',
    type: 'textarea',
    label: 'Описание данных',
    tooltip:
      'Краткое описание состава и смысла данных коллекции простым текстом. Показывается агентам и используется при подборе коллекции под задачу. Рекомендуется: 1–3 предложения о сущностях и связях, например «Справочник активов инфраструктуры: устройства, площадки, стойки».',
    placeholder:
      'Например: Справочник активов инфраструктуры: устройства, площадки, стойки, статусы и связи между ними.',
    rows: 4,
  },
  {
    key: 'usage_purpose',
    type: 'textarea',
    label: 'Назначение данных',
    tooltip:
      'Для каких сценариев в системе используется эта коллекция. Влияет на то, в каких задачах коллекция будет предлагаться агентам. Рекомендуется перечислять конкретные сценарии: ответы по инвентарю, проверки доступности, эскалация инцидентов.',
    placeholder:
      'Например: Используется агентом поддержки для ответов по инвентарю, проверок доступности и эскалации инцидентов.',
    rows: 4,
  },
  {
    key: 'usage_rules',
    type: 'textarea',
    label: 'Правила использования',
    tooltip:
      'Как агент должен работать с этой коллекцией: порядок вызова операций, обязательные проверки, запреты. Встраивается в промпт агента и влияет на корректность запросов к коллекции. Рекомендуется описать порядок действий: «начни с поиска; если результат пустой — уточни запрос».',
    placeholder:
      'Например: начни с поиска; если результат пустой или поля неясны, вызови collection.info и уточни запрос.',
    rows: 5,
  },
  {
    key: 'notes',
    type: 'textarea',
    label: 'Заметки к версии',
    tooltip:
      'Произвольные служебные заметки для команды о том, что изменилось в этой версии. Не используются в рантайме, видны только в админ-панели. Рекомендуется фиксировать суть изменений для аудита.',
    placeholder:
      'Например: обновили описание коллекции и entity_type на карточке коллекции.',
    rows: 6,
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

export function CollectionVersionPage() {
  const { id, version: versionParam } = useParams<{
    id: string;
    version: string;
  }>();

  const {
    mode,
    isCreate,
    versionNumber,
    saving,
    isLoading: versionEditorLoading,
    canSave,
    sourceError,
    parent: collection,
    existingVersion,
    formData,
    handleFieldChange,
    handleSave,
    handleEdit,
    handleCancel,
    activateMutation,
    deactivateMutation,
    setRecommendedMutation,
    onActivate,
    onDeactivate,
    onSetRecommended,
    onDuplicate,
  } = useCollectionVersionEditor(id!, versionParam);

  const { data: versions, isLoading: versionsLoading } = useQuery({
    queryKey: qk.collections.versions(id ?? ''),
    queryFn: () => collectionsApi.listVersions(id!),
    enabled: !!id,
  });

  const { data: collectionDetail, isLoading: collectionLoading } = useQuery({
    queryKey: qk.collections.detail(id ?? ''),
    queryFn: () => collectionsApi.getById(id!),
    enabled: !!id,
  });

  const nextVersionNumber = useMemo(() => {
    if (!isCreate) {
      return versionNumber ?? null;
    }
    const maxVersion =
      versions?.reduce((max, current) => Math.max(max, current.version), 0) ??
      0;
    return maxVersion + 1;
  }, [isCreate, versionNumber, versions]);
  const canEdit = isCreate || existingVersion?.status === 'draft';
  const isEditable = (mode === 'edit' || mode === 'create') && canEdit;
  const viewData = formData;
  const isPrimaryVersion = Boolean(
    !isCreate &&
      existingVersion?.id &&
      (collectionDetail?.current_version_id ||
        collection?.current_version_id) === existingVersion.id
  );

  const metaData = useMemo(
    () => ({
      version: isCreate
        ? `v${nextVersionNumber ?? ''}`
        : `v${existingVersion?.version ?? versionNumber ?? ''}`,
      status: getVersionStatusPresentation(existingVersion?.status).label,
      is_primary: isPrimaryVersion ? 'Да' : 'Нет',
      created_at: existingVersion?.created_at ?? '',
      updated_at: existingVersion?.updated_at ?? '',
    }),
    [
      existingVersion,
      isCreate,
      versionNumber,
      nextVersionNumber,
      isPrimaryVersion,
    ]
  );

  const breadcrumbs = [
    { label: 'Коллекции', href: '/admin/collections' },
    {
      label: collectionDetail?.name || collection?.name || id || '',
      href: `/admin/collections/${id}`,
    },
    {
      label: isCreate
        ? `Версия ${nextVersionNumber ?? ''}`
        : `Версия ${versionNumber}`,
    },
  ];

  const actionButtons = useVersionLifecycleActions({
    status: existingVersion?.status,
    isCreate,
    isPrimary: isPrimaryVersion,
    callbacks: {
      onEdit: handleEdit,
      onPublish: onActivate,
      onSetPrimary: onSetRecommended,
      onArchive: onDeactivate,
      onClone: onDuplicate,
    },
    loading: {
      publish: activateMutation.isPending,
      primary: setRecommendedMutation.isPending,
      archive: deactivateMutation.isPending,
    },
  });

  return (
    <EntityPageV2
      title={`Версия ${nextVersionNumber ?? ''}${isCreate ? ' (новая)' : ''}`}
      mode={mode}
      breadcrumbs={breadcrumbs}
      loading={collectionLoading || versionsLoading || versionEditorLoading}
      loadError={sourceError}
      saving={saving}
      backPath={`/admin/collections/${id}`}
      onSave={isEditable && canSave ? handleSave : undefined}
      onCancel={isEditable ? handleCancel : undefined}
      actionButtons={isEditable ? undefined : actionButtons}
    >
      <Tab title="Версия" layout="grid" id="version">
        <Block
          title="Сведения"
          icon="file-text"
          iconVariant="info"
          width="2/3"
          fields={DETAILS_FIELDS}
          data={viewData}
          editable={isEditable}
          onChange={handleFieldChange}
        />
        <Block
          title="Информация о версии"
          icon="info"
          iconVariant="neutral"
          width="1/3"
          fields={META_FIELDS}
          data={metaData}
          editable={false}
        />
      </Tab>
    </EntityPageV2>
  );
}
