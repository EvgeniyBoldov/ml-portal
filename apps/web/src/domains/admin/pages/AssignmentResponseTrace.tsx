import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';

import { ExecutionTrace } from '@/domains/sandbox/components/ExecutionTrace';
import { TraceInspector } from '@/domains/sandbox/components/traceInspector/TraceInspector';
import {
  resolveTraceInspectionTarget,
  type TraceInspectionTarget,
} from '@/domains/sandbox/traceProjection';
import { replayRuntimeJournal } from '@/domains/sandbox/traceState';
import { agentRunsApi } from '@/shared/api/admin';
import { Button } from '@/shared/ui';

import { agentRunTraceEvents, normalizeAgentRunEvents } from '../agentRunTrace';
import styles from './ExternalRequestPage.module.css';

export function AssignmentResponseTrace({
  runId,
  eventId,
  agentExecutionId,
  executor,
}: {
  runId: string;
  eventId?: string;
  agentExecutionId?: string;
  executor: string;
}) {
  const [open, setOpen] = useState(false);
  const [target, setTarget] = useState<TraceInspectionTarget | null>(null);
  const { data, isPending, isError, refetch } = useQuery({
    queryKey: [
      'admin',
      'assignment-response-trace',
      runId,
      eventId,
      agentExecutionId,
    ],
    queryFn: () =>
      agentExecutionId
        ? agentRunsApi.get(agentExecutionId)
        : agentRunsApi.getAssignmentTrace(runId, eventId),
    enabled: open,
  });
  const trace = useMemo(
    () =>
      replayRuntimeJournal(
        data
          ? agentExecutionId
            ? agentRunTraceEvents(data)
            : normalizeAgentRunEvents(data.events)
          : []
      ),
    [data, agentExecutionId]
  );
  const selectedTarget =
    target && resolveTraceInspectionTarget(trace, target.key);

  return (
    <details
      className={styles['response-trace']}
      onToggle={event => setOpen(event.currentTarget.open)}
    >
      <summary>
        <span>Ход выполнения</span>
        <span className={styles['trace-executor']}>{executor}</span>
      </summary>
      {open && (
        <>
          {isPending && <p role="status">Загружается трейс…</p>}
          {isError && (
            <p role="alert">
              Не удалось загрузить трейс.{' '}
              <Button
                size="sm"
                variant="outline"
                onClick={() => void refetch()}
              >
                Повторить
              </Button>
            </p>
          )}
          {data &&
            (data.events.length ? (
              <div
                className={styles['response-trace-content']}
                data-inspecting={Boolean(selectedTarget)}
              >
                <div className={styles['response-tree']}>
                  <ExecutionTrace
                    trace={trace}
                    showHeader={false}
                    isRunning={false}
                    defaultExpanded
                    defaultCallsExpanded
                    onSelectTarget={setTarget}
                    selectedTargetKey={selectedTarget?.key}
                  />
                </div>
                <div className={styles['response-inspector']}>
                  {selectedTarget ? (
                    <>
                      <div className={styles['trace-back']}>
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => setTarget(null)}
                        >
                          ← К дереву выполнения
                        </Button>
                      </div>
                      <TraceInspector target={selectedTarget} trace={trace} />
                    </>
                  ) : (
                    <p className={styles['inspector-placeholder']}>
                      Выберите шаг, чтобы посмотреть детали.
                    </p>
                  )}
                </div>
              </div>
            ) : (
              <p>
                Трейс этого ответа недоступен.{' '}
                <Link to={`/admin/assignments/${runId}/trace`}>
                  Открыть полный трейс поручения
                </Link>
              </p>
            ))}
        </>
      )}
    </details>
  );
}
