import type { CollectionType } from '@/shared/api';
import type { FieldConfig } from '@/shared/ui/GridLayout';

const COLLECTION_TYPE_OPTIONS = [
  { value: 'table', label: 'Таблица' },
  { value: 'document', label: 'Документы (RAG)' },
  { value: 'sql', label: 'SQL' },
  { value: 'api', label: 'API' },
  { value: 'template', label: 'Шаблоны' },
];

export const INFO_FIELDS: FieldConfig[] = [
  {
    key: 'slug',
    type: 'text',
    label: 'Slug (ID)',
    tooltip:
      'Уникальный машинный идентификатор коллекции (slug). Используется в URL и API, при вызове коллекции. Если не заполнен, генерируется автоматически из названия. Рекомендуется: латиница, цифры и дефисы, например `customer_data`.',
    editable: false,
    placeholder: 'customer_data',
  },
  {
    key: 'name',
    type: 'text',
    label: 'Название',
    tooltip:
      'Отображаемое название коллекции в каталоге и интерфейсе. Показывается агентам при подборе коллекции под задачу. Рекомендуется описательное название, отражающее содержание данных, например «Данные клиентов».',
    required: true,
    placeholder: 'Данные клиентов',
  },
  {
    key: 'tenant_id',
    type: 'select',
    label: 'Рабочая группа',
    tooltip:
      'Рабочая группа (тенант), которой принадлежит коллекция. Определяет, кому доступна коллекция и её данные. После создания изменить нельзя.',
    required: true,
    editable: false,
  },
];

const CONFIG_BASE_FIELDS: FieldConfig[] = [
  {
    key: 'collection_type',
    type: 'select',
    label: 'Тип коллекции',
    tooltip:
      'Тип хранилища данных коллекции: таблица — табличные данные (CSV), документы — файлы с RAG-пайплайном, SQL — внешняя база данных, API — внешний сервис, шаблоны. Определяет доступные настройки и операции. После создания изменить нельзя.',
    required: true,
    editable: false,
    options: COLLECTION_TYPE_OPTIONS,
  },
  {
    key: 'is_active',
    type: 'boolean',
    label: 'Активна',
    tooltip:
      'Флаг доступности коллекции для агентов и рантайма. Неактивная коллекция не предлагается агентам. Рекомендуется включать после того, как данные готовы, и выключать при технических работах.',
  },
];

const TABLE_NAME_FIELD: FieldConfig = {
  key: 'table_name',
  type: 'text',
  label: 'Имя таблицы',
  placeholder: 'customer_data',
  tooltip:
    'Имя таблицы в базе данных платформы, где хранятся данные коллекции. Генерируется автоматически из slug. Рекомендуется: латиница, цифры и подчёркивания, без кириллицы.',
};

const DATA_CONNECTOR_FIELD: FieldConfig = {
  key: 'data_instance_id',
  type: 'select',
  label: 'Коннектор данных',
  tooltip:
    'Data-коннектор (инстанс), через который коллекция получает данные: внешняя база данных или API. Определяет источник данных. Рекомендуется указывать рабочий коннектор с нужными правами доступа.',
  required: true,
  editable: true,
};

const MEMORY_POLICY_FIELD: FieldConfig = {
  key: 'memory_enabled',
  type: 'boolean',
  label: 'Извлекать знания в память',
  tooltip:
    'Если включено, из загруженных документов извлекаются термины, правила и процедуры в долгоживущую память (document memory). Влияет на знания агентов. Рекомендуется включать только для нормативных и справочных документов.',
  editable: true,
};

type ConfigStrategyCtx = {
  editableCollectionType: boolean;
  editableDataInstance: boolean;
  connectorOptions: Array<{ value: string; label: string }>;
};

type ConfigStrategy = (ctx: ConfigStrategyCtx) => FieldConfig[];

const CONFIG_FIELDS_BY_TYPE: Record<CollectionType, ConfigStrategy> = {
  table: () => [TABLE_NAME_FIELD],
  document: () => [MEMORY_POLICY_FIELD],
  sql: ({ connectorOptions, editableDataInstance }) => [
    {
      ...DATA_CONNECTOR_FIELD,
      options: connectorOptions,
      editable: editableDataInstance,
    },
  ],
  api: ({ connectorOptions, editableDataInstance }) => [
    {
      ...DATA_CONNECTOR_FIELD,
      options: connectorOptions,
      editable: editableDataInstance,
    },
  ],
  template: () => [],
};

export function buildConfigFieldsByType(
  collectionType: CollectionType,
  ctx: ConfigStrategyCtx
): FieldConfig[] {
  const strategy =
    CONFIG_FIELDS_BY_TYPE[collectionType] ?? CONFIG_FIELDS_BY_TYPE.table;
  return [
    {
      ...CONFIG_BASE_FIELDS[0],
      editable: ctx.editableCollectionType,
      options: COLLECTION_TYPE_OPTIONS,
    },
    ...strategy(ctx),
    CONFIG_BASE_FIELDS[1],
  ];
}

export const VECTOR_FIELDS: FieldConfig[] = [
  {
    key: 'chunk_strategy',
    type: 'select',
    label: 'Стратегия чанков',
    tooltip:
      'Как разбивать текст на чанки перед векторизацией: по токенам, параграфам, предложениям или структуре Markdown. Влияет на качество векторного поиска. Рекомендуется `by_paragraphs` для произвольного текста и `by_markdown` для структурированных документов.',
    placeholder: 'by_paragraphs',
    options: [
      { value: 'by_tokens', label: 'По токенам' },
      { value: 'by_paragraphs', label: 'По параграфам' },
      { value: 'by_sentences', label: 'По предложениям' },
      { value: 'by_markdown', label: 'По Markdown' },
    ],
  },
  {
    key: 'chunk_size',
    type: 'number',
    label: 'Размер чанка (токены)',
    tooltip:
      'Размер одного чанка в токенах. Влияет на гранулярность поиска: большие чанки дают больший контекст, но снижают точность совпадения. Рекомендуется 256–1024 токена, по умолчанию 512.',
    placeholder: '512',
  },
  {
    key: 'overlap',
    type: 'number',
    label: 'Перекрытие чанков (токены)',
    tooltip:
      'Количество токенов, перекрывающихся между соседними чанками. Предотвращает потерю контекста на границах чанков. Рекомендуется 10–20% от размера чанка, например 50 для чанка 512.',
    placeholder: '50',
  },
];

export const META_FIELDS: FieldConfig[] = [
  { key: 'id', type: 'code', label: 'ID', editable: false },
  { key: 'created_at', type: 'date', label: 'Создана', editable: false },
  { key: 'updated_at', type: 'date', label: 'Обновлена', editable: false },
];

export const STATS_FIELDS: FieldConfig[] = [
  {
    key: 'row_count',
    type: 'badge',
    label: 'Записей',
    tooltip:
      'Количество записей (строк) в таблице коллекции. Значение обновляется при загрузке данных.',
    badgeTone: 'neutral',
    editable: false,
  },
  {
    key: 'fields_count',
    type: 'badge',
    label: 'Полей',
    tooltip:
      'Количество полей (колонн) в схеме коллекции. Изменяется при редактировании схемы в версии.',
    badgeTone: 'info',
    editable: false,
  },
  {
    key: 'has_vector_search',
    type: 'badge',
    label: 'Векторный поиск',
    tooltip:
      'Включён ли для коллекции векторный поиск (RAG). Включается для коллекций документов и при наличии полей с векторным поиском. Влияет на доступность семантического поиска по коллекции.',
    badgeTone: 'success',
    editable: false,
  },
  {
    key: 'is_active',
    type: 'badge',
    label: 'Активна',
    tooltip:
      'Флаг доступности коллекции для агентов и рантайма. Неактивная коллекция не предлагается агентам.',
    badgeTone: 'neutral',
    editable: false,
  },
];

export const VECTOR_STATS_FIELDS: FieldConfig[] = [
  {
    key: 'total_rows',
    type: 'badge',
    label: 'Всего строк',
    tooltip: 'Общее количество строк в коллекции, подлежащих векторизации.',
    badgeTone: 'neutral',
    editable: false,
  },
  {
    key: 'vectorized_rows',
    type: 'badge',
    label: 'Векторизовано',
    tooltip: 'Количество строк, для которых эмбеддинги вычислены и сохранены.',
    badgeTone: 'success',
    editable: false,
  },
  {
    key: 'total_chunks',
    type: 'badge',
    label: 'Чанков',
    tooltip:
      'Общее количество чанков, на которые разбит текст строк коллекции.',
    badgeTone: 'info',
    editable: false,
  },
  {
    key: 'failed_rows',
    type: 'badge',
    label: 'Ошибки',
    tooltip:
      'Количество строк, для которых векторизация завершилась с ошибкой (например, сбой embedding-сервиса). Рекомендуется проверить логи и перезапустить векторизацию.',
    badgeTone: 'warn',
    editable: false,
  },
  {
    key: 'vectorization_progress',
    type: 'badge',
    label: 'Прогресс',
    tooltip:
      'Прогресс векторизации коллекции в процентах: векторизованные строки от общего количества.',
    badgeTone: 'info',
    editable: false,
    render: (value: number) => `${Math.round(value)}%`,
  },
  {
    key: 'is_fully_vectorized',
    type: 'badge',
    label: 'Готова',
    tooltip:
      'Показывает, что векторизация всех строк завершена и векторный поиск по коллекции полностью доступен.',
    badgeTone: 'success',
    editable: false,
  },
];
