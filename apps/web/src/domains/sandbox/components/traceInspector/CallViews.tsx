import {
  InspectorExpandableValue,
  InspectorFieldGroup,
  InspectorFieldRow,
  InspectorScalar,
  InspectorStatus,
  InspectorTextBlock,
} from '@/shared/ui/Inspector';
import {
  memoryContextFromTool,
  type TraceCall,
} from '@domains/sandbox/traceProjection';
import {
  callDisplayName,
  toDisplayEntries,
  type ToolNameMap,
} from '@domains/sandbox/callInspection';
import {
  callStatusPresentation,
  formatCallDuration,
} from '@domains/sandbox/callPresentation';
import { MemoryContextViewer } from './viewers/MemoryContextViewer';
import { ExtractionResultViewer } from './viewers/ExtractionResultViewer';
import { PlanView } from './TraceDataViews';
import { InspectorSection, InspectorStack } from './InspectorPrimitives';
import { ToolDataViewer } from './ToolDataViewer';
import { StoredResultCard } from './StoredResultCard';
import { ToolResultMeta } from './ToolResultMeta';
import styles from './CallViews.module.css';

function LlmTokenUsage({
  input,
  output,
  total,
}: {
  input?: number;
  output?: number;
  total?: number;
}) {
  const format = (value: number | undefined) =>
    value === undefined ? '—' : new Intl.NumberFormat('ru-RU').format(value);
  return (
    <div className={styles.tokenUsage} aria-label="Расход токенов">
      <span className={styles.tokensIn}>Вход: {format(input)}</span>
      <span className={styles.tokensOut}>Выход: {format(output)}</span>
      <span className={styles.tokensTotal}>Всего: {format(total)}</span>
    </div>
  );
}

export function LlmInfoView({ call }: { call: TraceCall }) {
  const request = call.requestView;
  const status = callStatusPresentation(call.info.status);
  const result = call.info.status !== 'error' ? call.info.outcome : undefined;
  const purpose =
    request.purpose === 'document_memory_extractor'
      ? 'Извлечение памяти из документа'
      : request.purpose;
  return (
    <InspectorFieldGroup>
      <InspectorFieldRow label="Статус">
        <InspectorStatus label={status.label} tone={status.tone} />
      </InspectorFieldRow>
      {purpose ? (
        <InspectorFieldRow label="Назначение">
          <InspectorScalar value={purpose} />
        </InspectorFieldRow>
      ) : null}
      {request.model ? (
        <InspectorFieldRow label="Модель">
          <InspectorScalar value={request.model} />
        </InspectorFieldRow>
      ) : null}
      {result ? (
        <InspectorFieldRow label="Результат">
          <InspectorStatus
            label={
              result.count ? `${result.label} · ${result.count}` : result.label
            }
            tone="info"
          />
        </InspectorFieldRow>
      ) : null}
      <InspectorFieldRow label="Расход">
        <LlmTokenUsage
          input={call.info.tokensIn}
          output={call.info.tokensOut}
          total={call.info.tokensTotal}
        />
      </InspectorFieldRow>
      <InspectorFieldRow label="Длительность">
        <InspectorScalar value={formatCallDuration(call.info.durationMs)} />
      </InspectorFieldRow>
      <InspectorFieldRow label="Повторы">
        <InspectorStatus
          label={String(call.info.retryCount)}
          tone={call.info.retryCount > 0 ? 'warn' : 'neutral'}
        />
      </InspectorFieldRow>
    </InspectorFieldGroup>
  );
}

export function LlmErrorView({ call }: { call: TraceCall }) {
  const error = call.errorView;
  return (
    <InspectorFieldGroup>
      <InspectorFieldRow label="Статус">
        <InspectorStatus label="Ошибка" tone="danger" />
      </InspectorFieldRow>
      <InspectorFieldRow label="Название ошибки">
        <InspectorScalar value={error?.name} />
      </InspectorFieldRow>
      {error?.code ? (
        <InspectorFieldRow label="Код ошибки">
          <InspectorScalar value={error.code} />
        </InspectorFieldRow>
      ) : null}
      {error?.message ? (
        <InspectorFieldRow label="Сообщение">
          <InspectorTextBlock text={error.message} />
        </InspectorFieldRow>
      ) : null}
      {error?.statusCode !== undefined ? (
        <InspectorFieldRow label="HTTP-статус">
          <InspectorScalar value={error.statusCode} />
        </InspectorFieldRow>
      ) : null}
      {error?.providerCode ? (
        <InspectorFieldRow label="Код провайдера">
          <InspectorScalar value={error.providerCode} />
        </InspectorFieldRow>
      ) : null}
      {error?.retryable !== undefined ? (
        <InspectorFieldRow label="Можно повторить">
          <InspectorStatus
            label={error.retryable ? 'Да' : 'Нет'}
            tone={error.retryable ? 'warn' : 'neutral'}
          />
        </InspectorFieldRow>
      ) : null}
      {error?.retryAfterMs !== undefined ? (
        <InspectorFieldRow label="Повтор через">
          <InspectorScalar value={formatCallDuration(error.retryAfterMs)} />
        </InspectorFieldRow>
      ) : null}
      <InspectorFieldRow label="Повторы">
        <InspectorScalar value={call.info.retryCount} />
      </InspectorFieldRow>
    </InspectorFieldGroup>
  );
}

export function CallInfoView({ call }: { call: TraceCall }) {
  const request = call.requestView;
  const status = callStatusPresentation(call.info.status);
  return (
    <InspectorFieldGroup>
      <InspectorFieldRow label="Статус">
        <InspectorStatus label={status.label} tone={status.tone} />
      </InspectorFieldRow>
      {request.model ? (
        <InspectorFieldRow label="Модель">
          <InspectorScalar value={request.model} />
        </InspectorFieldRow>
      ) : null}
      {request.purpose ? (
        <InspectorFieldRow label="Назначение">
          <InspectorScalar value={request.purpose} />
        </InspectorFieldRow>
      ) : null}
      {request.toolName ? (
        <InspectorFieldRow label="Операция">
          <InspectorScalar value={callDisplayName(request.toolName)} />
        </InspectorFieldRow>
      ) : null}
      <InspectorFieldRow label="Длительность">
        <InspectorScalar value={formatCallDuration(call.info.durationMs)} />
      </InspectorFieldRow>
    </InspectorFieldGroup>
  );
}

export function ToolInfoView({
  call,
  toolNames,
  description,
}: {
  call: TraceCall;
  toolNames?: ToolNameMap;
  description?: string;
}) {
  const request = call.requestView;
  const status = callStatusPresentation(call.info.status);
  const task = request.description ?? description ?? '—';
  return (
    <InspectorFieldGroup>
      <InspectorFieldRow label="Статус">
        <InspectorStatus label={status.label} tone={status.tone} />
      </InspectorFieldRow>
      <InspectorFieldRow label="Название тулза">
        <InspectorScalar
          value={callDisplayName(request.toolName ?? '', toolNames)}
        />
      </InspectorFieldRow>
      <InspectorFieldRow label="Задача">
        <InspectorTextBlock text={task} />
      </InspectorFieldRow>
      <InspectorFieldRow label="Длительность">
        <InspectorScalar value={formatCallDuration(call.info.durationMs)} />
      </InspectorFieldRow>
    </InspectorFieldGroup>
  );
}

export function LlmRequestSnapshotView({ call }: { call: TraceCall }) {
  const request = call.requestView;
  return (
    <InspectorStack>
      <InspectorFieldGroup>
        {request.maxTokens !== undefined ? (
          <InspectorFieldRow label="Лимит токенов">
            <InspectorScalar value={request.maxTokens} />
          </InspectorFieldRow>
        ) : null}
        {request.temperature !== undefined ? (
          <InspectorFieldRow label="Температура">
            <InspectorScalar value={request.temperature} />
          </InspectorFieldRow>
        ) : null}
        {request.requestBytes !== undefined ? (
          <InspectorFieldRow label="Размер запроса">
            <InspectorScalar value={request.requestBytes} />
          </InspectorFieldRow>
        ) : null}
        {request.inputTokensEstimate !== undefined ? (
          <InspectorFieldRow label="Оценка токенов входа">
            <InspectorScalar value={request.inputTokensEstimate} />
          </InspectorFieldRow>
        ) : null}
        {request.responseSchemaBytes !== undefined ? (
          <InspectorFieldRow label="Размер схемы ответа">
            <InspectorScalar value={request.responseSchemaBytes} />
          </InspectorFieldRow>
        ) : null}
      </InspectorFieldGroup>
      {request.nativeToolCalls?.length ||
      request.tools?.length ||
      request.responseSchema !== undefined ? (
        <InspectorFieldGroup>
          {request.tools?.length ? (
            <InspectorFieldRow label="Инструменты модели">
              <InspectorExpandableValue
                value={JSON.stringify(request.tools, null, 2)}
                title="Определения инструментов"
              />
            </InspectorFieldRow>
          ) : null}
          {request.nativeToolCalls?.length ? (
            <InspectorFieldRow label="Вызовы модели">
              <InspectorExpandableValue
                value={JSON.stringify(request.nativeToolCalls, null, 2)}
                title="Вызовы инструментов модели"
              />
            </InspectorFieldRow>
          ) : null}
          {request.responseSchema !== undefined ? (
            <InspectorFieldRow label="Схема ответа">
              <InspectorExpandableValue
                value={JSON.stringify(request.responseSchema, null, 2)}
                title="Схема ответа"
              />
            </InspectorFieldRow>
          ) : null}
        </InspectorFieldGroup>
      ) : null}
      <InspectorFieldGroup>
        <InspectorFieldRow label="Контекст вызова">
          {request.messageTranscript ? (
            <InspectorExpandableValue
              value={request.messageTranscript}
              title="Контекст LLM-вызова"
            />
          ) : (
            <InspectorScalar value="Нет сообщений" />
          )}
        </InspectorFieldRow>
      </InspectorFieldGroup>
    </InspectorStack>
  );
}

export function LlmResponseSnapshotView({
  call,
  toolNames,
}: {
  call: TraceCall;
  toolNames?: ToolNameMap;
}) {
  const response = call.responseView;
  if (!response)
    return (
      <InspectorFieldGroup>
        <InspectorFieldRow label="Статус">
          <InspectorStatus label="Ожидается" tone="warn" />
        </InspectorFieldRow>
      </InspectorFieldGroup>
    );
  if (call.info.status === 'waiting_retry')
    return (
      <InspectorFieldGroup>
        <InspectorFieldRow label="Статус">
          <InspectorStatus label="Ожидает повтора" tone="warn" />
        </InspectorFieldRow>
        {call.errorView?.retryAfterMs !== undefined ? (
          <InspectorFieldRow label="Повтор через">
            <InspectorScalar
              value={formatCallDuration(call.errorView.retryAfterMs)}
            />
          </InspectorFieldRow>
        ) : null}
      </InspectorFieldGroup>
    );
  if (call.info.status === 'error')
    return (
      <InspectorFieldGroup>
        <InspectorFieldRow label="Результат">
          <InspectorScalar value="Нет результата" />
        </InspectorFieldRow>
      </InspectorFieldGroup>
    );
  const semanticOutcome = call.info.outcome;
  const parsed = response.content;
  const metadata = (
    <InspectorFieldGroup>
      {semanticOutcome ? (
        <InspectorFieldRow label="Результат">
          <InspectorStatus
            label={
              semanticOutcome.count
                ? `${semanticOutcome.label} · ${semanticOutcome.count}`
                : semanticOutcome.label
            }
            tone="info"
          />
        </InspectorFieldRow>
      ) : null}
    </InspectorFieldGroup>
  );
  if (semanticOutcome?.kind === 'tools') {
    const calls = response.toolCall
      ? [response.toolCall]
      : response.linkedToolCalls;
    return (
      <InspectorStack>
        {metadata}
        <InspectorFieldGroup>
          <InspectorFieldRow label="Запрошенные операции">
            <InspectorScalar
              value={
                calls.length
                  ? calls
                      .map(toolCall =>
                        callDisplayName(toolCall.name, toolNames)
                      )
                      .join(', ')
                  : 'Нет данных'
              }
            />
          </InspectorFieldRow>
        </InspectorFieldGroup>
      </InspectorStack>
    );
  }
  if (semanticOutcome?.kind === 'plan')
    return (
      <InspectorStack>
        {metadata}
        <PlanView plan={call.plan} />
      </InspectorStack>
    );
  const answer = parsed?.kind === 'text' ? parsed.text : parsed?.data;
  return (
    <InspectorStack>
      {metadata}
      <InspectorFieldGroup>
        <InspectorFieldRow label="Ответ модели">
          {answer === undefined ? (
            <InspectorScalar value="Нет данных" />
          ) : (
            <InspectorExpandableValue value={answer} title="Ответ LLM" />
          )}
        </InspectorFieldRow>
      </InspectorFieldGroup>
    </InspectorStack>
  );
}

export function ToolRequest({ value }: { value: unknown }) {
  const empty =
    value === undefined ||
    value === null ||
    (typeof value === 'object' &&
      !Array.isArray(value) &&
      !Object.keys(value).length);
  const fields = toDisplayEntries(value);
  const record =
    value && typeof value === 'object' && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {};
  const referenceLabels: Record<string, string> = {
    result_id: 'Набор данных',
    source_result_id: 'Источник результата',
    artifact_id: 'Файл',
    collection_id: 'Коллекция',
    data_instance_id: 'Источник данных',
    provider_id: 'Провайдер',
    credential_id: 'Учётные данные',
  };
  const references = Object.entries(referenceLabels).flatMap(([key, label]) => {
    const value = record[key];
    if (value === undefined || value === null || value === '') return [];
    const isUuid =
      typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f-]{27,}$/i.test(value);
    const display = isUuid
      ? key.includes('result')
        ? 'Ранее полученный набор данных'
        : key === 'artifact_id'
          ? 'Выбранный файл'
          : key === 'collection_id'
            ? 'Выбранная коллекция'
            : key === 'credential_id'
              ? 'Настроенные учётные данные'
              : 'Подключённый источник данных'
      : value;
    return [{ label, value: display }];
  });
  return (
    <InspectorFieldGroup>
      {empty ? (
        <InspectorFieldRow label="Параметры">
          <InspectorScalar value="Параметры не переданы" />
        </InspectorFieldRow>
      ) : null}
      {[...references, ...fields].map(field => (
        <InspectorFieldRow key={field.label} label={field.label}>
          {typeof field.value === 'string' ||
          typeof field.value === 'number' ||
          typeof field.value === 'boolean' ? (
            <InspectorScalar value={field.value} />
          ) : (
            <InspectorExpandableValue value={field.value} title={field.label} />
          )}
        </InspectorFieldRow>
      ))}
      {!empty && !references.length && !fields.length ? (
        <InspectorFieldRow label="Аргументы">
          <InspectorExpandableValue value={value} title="Параметры операции" />
        </InspectorFieldRow>
      ) : null}
    </InspectorFieldGroup>
  );
}

export function ToolRequestView({ call }: { call: TraceCall }) {
  return <ToolRequest value={call.requestView.arguments} />;
}

export function ToolResponse({
  call,
  sessionId,
  runId,
}: {
  call: TraceCall;
  sessionId?: string;
  runId?: string;
}) {
  const presentation = call.info;
  const result = call.responseView?.toolResult;
  if (!result)
    return (
      <InspectorFieldGroup>
        <InspectorFieldRow label="Статус">
          <InspectorStatus
            label={
              presentation.status === 'waiting_retry'
                ? 'Ожидает повтора'
                : 'Ожидается'
            }
            tone="warn"
          />
        </InspectorFieldRow>
      </InspectorFieldGroup>
    );
  const memory = memoryContextFromTool(call);
  if (memory) return <MemoryContextViewer context={memory} />;
  const recorded =
    result.data &&
    typeof result.data === 'object' &&
    !Array.isArray(result.data)
      ? (result.data as Record<string, unknown>)
      : undefined;
  const inlineKey =
    recorded &&
    ['rows', 'value', 'data'].find(key =>
      Object.prototype.hasOwnProperty.call(recorded, key)
    );
  const hasEventInline =
    result.delivery === 'stored' &&
    !result.storedDescriptor &&
    (Array.isArray(result.data) || Boolean(inlineKey));
  const hasInlineData =
    result.inlineDataAvailable === true ||
    (result.inlineComplete === true && hasEventInline);
  const hasStoredCard =
    !hasInlineData &&
    result.delivery === 'stored' &&
    Boolean(result.resultId && sessionId && runId);
  const hasData =
    hasInlineData ||
    result.directRecovery !== undefined ||
    (result.data !== undefined && result.data !== null && !hasStoredCard);
  const visibleResult = hasInlineData
    ? {
        ...result,
        data: result.inlineDataAvailable
          ? result.inlineData
          : inlineKey && recorded
            ? recorded[inlineKey]
            : result.data,
        storedDescriptor: false,
      }
    : result;
  return (
    <InspectorStack>
      <InspectorFieldGroup>
        <InspectorFieldRow label="Статус">
          <InspectorStatus
            label={
              result.success === false
                ? 'Не выполнено'
                : result.success === true
                  ? 'Выполнено'
                  : 'Результат не подтверждён'
            }
            tone={
              result.success === false
                ? 'danger'
                : result.success === true
                  ? 'success'
                  : 'warn'
            }
          />
        </InspectorFieldRow>
        {!hasStoredCard && !hasData ? (
          <InspectorFieldRow label="Результат">
            <InspectorScalar value={result.summary} />
          </InspectorFieldRow>
        ) : null}
        {result.message ? (
          <InspectorFieldRow label="Сообщение">
            <InspectorExpandableValue
              value={result.message}
              title="Сообщение tool-вызова"
            />
          </InspectorFieldRow>
        ) : null}
      </InspectorFieldGroup>
      {hasStoredCard && result.resultId && sessionId && runId ? (
        <StoredResultCard
          key={result.resultId}
          sessionId={sessionId}
          runId={runId}
          resultId={result.resultId}
          traceData={result.data}
          returnedCount={result.returnedCount}
          sourceTotal={result.sourceTotal}
          result={result}
        />
      ) : (
        <>
          {hasData ? (
            <InspectorSection title="Результат">
              <ToolDataViewer result={visibleResult} />
            </InspectorSection>
          ) : null}
          <ToolResultMeta result={result} inlineResult={hasInlineData} />
        </>
      )}
      <ExtractionResultViewer extraction={call.extraction} />
    </InspectorStack>
  );
}
