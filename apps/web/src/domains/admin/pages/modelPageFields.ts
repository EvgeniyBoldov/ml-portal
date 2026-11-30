import type { FieldConfig } from '@/shared/ui/GridLayout';

const hasModelCharacteristic = (value: unknown): boolean =>
  typeof value === 'number'
    ? Number.isFinite(value) && value > 0
    : typeof value === 'string' && value.trim().length > 0;

export function modelCharacteristicFields(
  type: string,
  manifest: Record<string, unknown>
): FieldConfig[] {
  const fields: {
    key: string;
    source: string;
    label: string;
    type: 'text' | 'number';
    tooltip: string;
  }[] = [
    {
      key: 'model_version',
      source: 'version',
      label: 'Версия модели',
      type: 'text',
      tooltip:
        'Версия модели из манифеста сервиса (version). Используется для аудита и отладки: показывает, какая именно версия модели обслуживает трафик. Не влияет на логику платформы. Рекомендуется сверять версию с релизными заметками провайдера при смене модели.',
    },
    ...(type === 'llm_chat'
      ? [
          {
            key: 'context_window_tokens',
            source: 'context_window_tokens',
            label: 'Размер контекста (токены)',
            type: 'number' as const,
            tooltip:
              'Максимальное число токенов, которое модель может обработать за один запрос (prompt + completion). Определяет объём истории диалога и документов, передаваемых в запрос. Рекомендуется настраивать лимиты агентов с запасом ~20% от этого значения.',
          },
        ]
      : []),
    ...(type === 'embedding'
      ? [
          {
            key: 'embedding_dimensions',
            source: 'dimensions',
            label: 'Размерность вектора',
            type: 'number' as const,
            tooltip:
              'Размерность векторного представления текста (embedding), например 768 или 1536. Должна совпадать с размерностью коллекции векторной БД: смена размерности требует пересоздания коллекции и полной переиндексации. Рекомендуется ≥ 768 для качественного семантического поиска.',
          },
        ]
      : []),
    ...(['embedding', 'reranker'].includes(type)
      ? [
          {
            key: 'max_input_tokens',
            source: 'max_tokens',
            label:
              type === 'reranker'
                ? 'Лимит пары запрос–документ (токены)'
                : 'Максимальный вход (токены)',
            type: 'number' as const,
            tooltip:
              type === 'reranker'
                ? 'Максимальное суммарное число токенов запроса и документа при переупорядочивании (rerank). При превышении сервис отклонит запрос. Рекомендуется ограничивать длину чанков с запасом на формулировку запроса.'
                : 'Максимальное число токенов входного текста за один запрос эмбеддинга. При превышении запрос отклоняется сервисом. Рекомендуется нарезать документы на чанки с запасом ~10% от этого лимита.',
          },
        ]
      : []),
  ];
  return fields.map(({ source, ...field }) => {
    const value = manifest[source];
    const reported =
      field.type === 'number'
        ? typeof value === 'number' && Number.isInteger(value) && value > 0
        : hasModelCharacteristic(value);
    return {
      ...field,
      editable: !reported,
      tooltip:
        field.tooltip +
        (reported
          ? ' Значение получено от сервиса.'
          : ' Сервис не сообщил значение — его можно заполнить вручную.'),
    };
  });
}

export const executionFields: FieldConfig[] = [
  {
    key: 'request_timeout_s',
    type: 'number',
    label: 'Таймаут запроса (сек)',
    placeholder: 'По умолчанию платформы',
    tooltip:
      'Максимальное время ожидания ответа сервиса модели в секундах. При превышении запрос считается упавшим и повторяется (если включены повторы). Рекомендуется: LLM — 60–120 с, Embedding/Reranker — 10–30 с; пустое значение — таймаут по умолчанию платформы.',
  },
  {
    key: 'max_retries',
    type: 'number',
    label: 'Повторы запроса',
    placeholder: 'По умолчанию платформы',
    tooltip:
      'Число повторных попыток запроса при ошибке или таймауте сервиса модели. Повышает устойчивость к сбоям, но увеличивает время ответа при проблемах сервиса. Рекомендуется 2–3 повтора; 0 — повторы отключены; пустое значение — значение по умолчанию платформы.',
  },
];
