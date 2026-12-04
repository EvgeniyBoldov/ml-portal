import {
  InspectorFieldGroup,
  InspectorFieldRow,
  InspectorScalar,
  InspectorStatus,
} from '@/shared/ui/Inspector';
import {
  timerPauseLabel,
  type TraceTimerPause,
  type TraceCheckpointDecision,
} from '@domains/sandbox/traceProjection';

const destinationLabel = (value: string | undefined): string => {
  if (value === 'planner') return 'Планирование';
  if (value === 'synthesis') return 'Синтез ответа';
  return value || 'Не задано';
};

const reasonLabel = (value: string | undefined): string => {
  if (value === 'task_failure') return 'Предыдущая задача завершилась ошибкой';
  if (value === 'all_tasks_completed') return 'Все задачи завершены';
  if (value === 'planner_terminal') return 'Планировщик завершил план';
  return value || 'Причина не записана';
};

export function TimerPauseViewer({ timer }: { timer: TraceTimerPause }) {
  const date = (value: string) => new Date(value).toLocaleString('ru-RU');
  return (
    <InspectorFieldGroup>
      <InspectorFieldRow label="Состояние">
        <InspectorStatus
          label={timerPauseLabel(timer)}
          tone={
            timer.cancelledAt ? 'neutral' : timer.resumedAt ? 'success' : 'warn'
          }
        />
      </InspectorFieldRow>
      <InspectorFieldRow label="Пауза началась">
        <InspectorScalar value={date(timer.pausedAt)} />
      </InspectorFieldRow>
      <InspectorFieldRow label="Запланированное пробуждение">
        <InspectorScalar value={date(timer.wakeAt)} />
      </InspectorFieldRow>
      {timer.firedAt && (
        <InspectorFieldRow label="Таймер сработал">
          <InspectorScalar value={date(timer.firedAt)} />
        </InspectorFieldRow>
      )}
      {timer.resumedAt && (
        <InspectorFieldRow label="Исполнение продолжилось">
          <InspectorScalar value={date(timer.resumedAt)} />
        </InspectorFieldRow>
      )}
      {timer.cancelledAt && (
        <InspectorFieldRow label="Отменено">
          <InspectorScalar value={date(timer.cancelledAt)} />
        </InspectorFieldRow>
      )}
      {timer.reason && (
        <InspectorFieldRow label="Причина">
          <InspectorScalar value={timer.reason} />
        </InspectorFieldRow>
      )}
      {timer.message && (
        <InspectorFieldRow label="Сообщение">
          <InspectorScalar value={timer.message} />
        </InspectorFieldRow>
      )}
    </InspectorFieldGroup>
  );
}

export function CheckpointViewer({
  decision,
}: {
  decision: TraceCheckpointDecision | undefined;
}) {
  if (decision?.timer) return <TimerPauseViewer timer={decision.timer} />;
  if (!decision)
    return (
      <InspectorFieldGroup>
        <InspectorFieldRow label="Решение">Нет данных</InspectorFieldRow>
      </InspectorFieldGroup>
    );
  return (
    <InspectorFieldGroup>
      <InspectorFieldRow label="Состояние">
        <InspectorStatus
          label={decision.decided ? 'Решение принято' : 'Ожидает решения'}
          tone={decision.decided ? 'success' : 'warn'}
        />
      </InspectorFieldRow>
      {decision.declaredNext ? (
        <InspectorFieldRow label="Планировщик предложил">
          <InspectorScalar value={destinationLabel(decision.declaredNext)} />
        </InspectorFieldRow>
      ) : null}
      {decision.decided ? (
        <InspectorFieldRow label="Фактический переход">
          <InspectorScalar value={destinationLabel(decision.effectiveNext)} />
        </InspectorFieldRow>
      ) : null}
      {decision.reason ? (
        <InspectorFieldRow label="Причина">
          <InspectorScalar value={reasonLabel(decision.reason)} />
        </InspectorFieldRow>
      ) : null}
    </InspectorFieldGroup>
  );
}
