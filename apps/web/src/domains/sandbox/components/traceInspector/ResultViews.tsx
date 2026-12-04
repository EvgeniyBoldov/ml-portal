import Badge from '@/shared/ui/Badge';
import {
  InspectorFieldGroup,
  InspectorFieldRow,
  InspectorJsonBlock,
  InspectorScalar,
  InspectorStatus,
  InspectorTextBlock,
} from '@/shared/ui/Inspector';
import type {
  TraceExecutorResult,
  TraceExecutorRun,
  TraceStage,
  TraceStep,
} from '@domains/sandbox/traceProjection';
import { InspectorEmptyState, InspectorStack } from './InspectorPrimitives';
import styles from './ResultViews.module.css';

function tone(
  status: TraceExecutorResult['status']
): 'neutral' | 'success' | 'warn' | 'danger' | 'info' {
  if (status === 'completed') return 'success';
  if (status === 'failed' || status === 'unfulfillable' || status === 'aborted')
    return 'danger';
  if (status === 'waiting' || status === 'paused') return 'warn';
  return 'info';
}

function Output({ value }: { value: unknown }) {
  if (typeof value === 'string') return <InspectorTextBlock text={value} />;
  if (value === null || typeof value === 'number' || typeof value === 'boolean')
    return <InspectorScalar value={value} />;
  return <InspectorJsonBlock value={value} />;
}

const completionKindLabel = (value: string): string =>
  ({ answer: 'Ответ', completed: 'Завершено', plan: 'План', failed: 'Ошибка' })[
    value
  ] ?? value;

function ExecutorResultFields({ result }: { result: TraceExecutorResult }) {
  return (
    <InspectorFieldGroup>
      <InspectorFieldRow label="Статус">
        <InspectorStatus
          label={result.statusLabel}
          tone={tone(result.status)}
        />
      </InspectorFieldRow>
      {result.completionKind ? (
        <InspectorFieldRow label="Тип завершения">
          <InspectorScalar value={completionKindLabel(result.completionKind)} />
        </InspectorFieldRow>
      ) : null}
      {result.sufficientForPhase !== undefined ? (
        <InspectorFieldRow label="Достаточно для этапа">
          <InspectorScalar value={result.sufficientForPhase} />
        </InspectorFieldRow>
      ) : null}
      {result.message ? (
        <InspectorFieldRow label="Итог">
          <InspectorTextBlock text={result.message} />
        </InspectorFieldRow>
      ) : null}
      {result.output !== undefined ? (
        <InspectorFieldRow label="Результат">
          <Output value={result.output} />
        </InspectorFieldRow>
      ) : null}
      {result.missingInputs !== undefined ? (
        <InspectorFieldRow label="Недостающие входные данные">
          <Output value={result.missingInputs} />
        </InspectorFieldRow>
      ) : null}
      {result.needs !== undefined ? (
        <InspectorFieldRow label="Потребности">
          <Output value={result.needs} />
        </InspectorFieldRow>
      ) : null}
      {result.artifacts !== undefined ? (
        <InspectorFieldRow label="Артефакты">
          <Output value={result.artifacts} />
        </InspectorFieldRow>
      ) : null}
      {result.sources !== undefined ? (
        <InspectorFieldRow label="Источники">
          <Output value={result.sources} />
        </InspectorFieldRow>
      ) : null}
    </InspectorFieldGroup>
  );
}

function ExecutorResultCard({ result }: { result: TraceExecutorResult }) {
  const operations = result.operations;
  return (
    <article className={styles.card}>
      <div className={styles.cardHeader}>
        <span className={styles.name}>{result.name}</span>
        <Badge size="small" tone={tone(result.status)}>
          {result.statusLabel}
        </Badge>
      </div>
      {operations.total ? (
        <div className={styles.operations}>
          Операции: {operations.total}, успешно: {operations.succeeded}, с
          ошибкой: {operations.failed}
        </div>
      ) : null}
      {result.completionKind ? (
        <InspectorFieldGroup>
          <InspectorFieldRow label="Тип завершения">
            <InspectorScalar value={result.completionKind} />
          </InspectorFieldRow>
          {result.sufficientForPhase !== undefined ? (
            <InspectorFieldRow label="Достаточно для этапа">
              <InspectorScalar
                value={result.sufficientForPhase ? 'Да' : 'Нет'}
              />
            </InspectorFieldRow>
          ) : null}
        </InspectorFieldGroup>
      ) : null}
      {result.message ? (
        <div className={styles.message}>
          <InspectorTextBlock text={result.message} />
        </div>
      ) : null}
      {result.output !== undefined ? (
        <div className={styles.output}>
          <Output value={result.output} />
        </div>
      ) : null}
      {result.missingInputs !== undefined ? (
        <InspectorFieldGroup>
          <InspectorFieldRow label="Недостающие входные данные">
            <Output value={result.missingInputs} />
          </InspectorFieldRow>
        </InspectorFieldGroup>
      ) : null}
      {result.needs !== undefined ? (
        <InspectorFieldGroup>
          <InspectorFieldRow label="Потребности">
            <Output value={result.needs} />
          </InspectorFieldRow>
        </InspectorFieldGroup>
      ) : null}
      {result.artifacts !== undefined ? (
        <InspectorFieldGroup>
          <InspectorFieldRow label="Артефакты">
            <Output value={result.artifacts} />
          </InspectorFieldRow>
        </InspectorFieldGroup>
      ) : null}
      {result.sources !== undefined ? (
        <InspectorFieldGroup>
          <InspectorFieldRow label="Источники">
            <Output value={result.sources} />
          </InspectorFieldRow>
        </InspectorFieldGroup>
      ) : null}
      {!result.message && result.output === undefined && !operations.total ? (
        <div className={styles.empty}>
          Исполнитель не записал содержательный результат.
        </div>
      ) : null}
    </article>
  );
}

export function ExecutorResultView({
  executor,
}: {
  executor: TraceExecutorRun;
}) {
  return <ExecutorResultFields result={executor.result} />;
}

type MemoryOutput = Record<string, unknown>;

const memoryStageLabel = (stage: unknown): string =>
  ({
    memory_screening_completed: 'Оценка документа',
    memory_batch_persisted: 'Извлечение из секций',
    memory_candidates_finalized: 'Кандидаты подготовлены',
    memory_conflicts_checked: 'Проверка конфликтов',
  })[String(stage)] ?? 'Итог этапа';

const memoryDecisionLabel = (decision: unknown): string =>
  ({ study: 'Изучать документ', skip: 'Не извлекать' })[String(decision)] ??
  String(decision);
const memorySnapshotStatusLabel = (status: unknown): string =>
  ({
    awaiting_review: 'Ожидает проверки в админке',
    published: 'Опубликовано',
    rejected: 'Отклонено',
  })[String(status)] ?? String(status);

function MemoryField({ label, value }: { label: string; value: unknown }) {
  if (value === undefined || value === null) return null;
  const scalar =
    typeof value === 'string' ||
    typeof value === 'number' ||
    typeof value === 'boolean'
      ? value
      : JSON.stringify(value);
  return (
    <InspectorFieldRow label={label}>
      <InspectorScalar value={scalar} />
    </InspectorFieldRow>
  );
}

/** Human-readable summary of the deterministic memory-extraction status payload. */
export function MemoryExtractionResultView({
  result,
}: {
  result: TraceExecutorResult;
}) {
  const output = result.output;
  if (!output || typeof output !== 'object' || Array.isArray(output))
    return <ExecutorResultFields result={result} />;
  const value = output as MemoryOutput;
  const sections = Array.isArray(value.section_ids)
    ? value.section_ids
        .filter((item): item is string => typeof item === 'string')
        .join(', ')
    : undefined;
  return (
    <InspectorFieldGroup>
      <InspectorFieldRow label="Статус">
        <InspectorStatus
          label={result.statusLabel}
          tone={tone(result.status)}
        />
      </InspectorFieldRow>
      <MemoryField label="Этап" value={memoryStageLabel(value.stage)} />
      {value.decision !== undefined ? (
        <MemoryField
          label="Решение"
          value={memoryDecisionLabel(value.decision)}
        />
      ) : null}
      <MemoryField label="Тип документа" value={value.document_kind} />
      <MemoryField label="Секции" value={sections} />
      <MemoryField label="Обработано секций" value={value.section_count} />
      <MemoryField label="Найдено кандидатов" value={value.item_count} />
      <MemoryField label="Создано" value={value.created} />
      <MemoryField label="Дополнено" value={value.extended} />
      <MemoryField label="Отклонено валидацией" value={value.rejected} />
      <MemoryField label="Всего кандидатов" value={value.candidates} />
      <MemoryField label="Конфликтов" value={value.conflicts} />
      <MemoryField label="Дубликатов" value={value.duplicates} />
      <MemoryField label="Автоодобрено" value={value.autoeligible} />
      {value.snapshot_status !== undefined ? (
        <MemoryField
          label="Статус снимка"
          value={memorySnapshotStatusLabel(value.snapshot_status)}
        />
      ) : null}
    </InspectorFieldGroup>
  );
}

export function StageResultView({ stage }: { stage: TraceStage }) {
  const results = stage.executorRuns.map(executor => executor.result);
  return (
    <InspectorStack>
      {results.length ? (
        results.map((result, index) => (
          <ExecutorResultCard key={`${result.name}:${index}`} result={result} />
        ))
      ) : (
        <InspectorEmptyState message="Исполнители ещё не запускались." />
      )}
    </InspectorStack>
  );
}

/** Shows only the executor results that belong to the selected logical step. */
export function StepResultView({ step }: { step: TraceStep }) {
  const results = step.executorRuns.map(executor => executor.result);
  return (
    <InspectorStack>
      {results.length ? (
        results.map((result, index) => (
          <ExecutorResultCard key={`${result.name}:${index}`} result={result} />
        ))
      ) : (
        <InspectorEmptyState message="Исполнители этого шага ещё не запускались." />
      )}
    </InspectorStack>
  );
}
