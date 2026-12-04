import { useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { agentRunsApi } from '@/shared/api/admin';
import { EntityPageV2, Tab, type BreadcrumbItem } from '@/shared/ui/EntityPage';
import { Button } from '@/shared/ui';
import {
  ExecutionTrace,
  downloadTraceLog,
} from '@/domains/sandbox/components/ExecutionTrace';
import { TraceInspector } from '@/domains/sandbox/components/traceInspector/TraceInspector';
import { replayRuntimeJournal } from '@/domains/sandbox/traceState';
import {
  resolveTraceInspectionTarget,
  traceElapsedMs,
  type TraceInspectionTarget,
} from '@/domains/sandbox/traceProjection';
import { agentRunTraceEvents, normalizeAgentRunEvents } from '../agentRunTrace';

export default function AgentRunPage({
  assignment = false,
}: {
  assignment?: boolean;
}) {
  const { id = '' } = useParams<{ id: string }>();
  const [target, setTarget] = useState<TraceInspectionTarget | null>(null);
  const isTerminal = (event: {
    event_type: string;
    payload: Record<string, unknown>;
  }) =>
    assignment
      ? (event.event_type === 'run_end' &&
          ['completed', 'failed', 'cancelled'].includes(
            String(event.payload.status)
          )) ||
        event.payload.stage === 'timer_cancelled'
      : event.event_type === 'agent_end';
  const {
    data: run,
    isLoading,
    isError,
  } = useQuery({
    queryKey: ['admin', assignment ? 'assignment-trace' : 'agent-runs', id],
    queryFn: () =>
      assignment ? agentRunsApi.getAssignmentTrace(id) : agentRunsApi.get(id),
    enabled: Boolean(id),
    refetchInterval: query =>
      query.state.data?.events.some(isTerminal) ? false : 5000,
  });
  const rawTrace = useMemo(
    () => replayRuntimeJournal(run ? normalizeAgentRunEvents(run.events) : []),
    [run]
  );
  const trace = useMemo(
    () =>
      replayRuntimeJournal(
        run
          ? assignment
            ? normalizeAgentRunEvents(run.events)
            : agentRunTraceEvents(run)
          : []
      ),
    [run, assignment]
  );
  const selectedTarget = target
    ? (resolveTraceInspectionTarget(trace, target.key) ?? target)
    : null;
  const agentEntity = trace.rootEntityKey
    ? trace.entitiesByKey[trace.rootEntityKey]
    : Object.values(trace.entitiesByKey).find(
        entity => entity.type === 'agent_execution'
      );
  const inferredAgentName =
    agentEntity?.eventIds
      .map(eventId => trace.eventsById[eventId]?.payload.agent_slug)
      .find(
        (value): value is string => typeof value === 'string' && Boolean(value)
      ) || 'Запуск агента';
  const agentName = assignment
    ? 'Трейс поручения'
    : run?.agent_name || inferredAgentName;
  const agentSlug = assignment ? id : run?.agent_slug || inferredAgentName;
  const backPath = assignment
    ? `/admin/assignments/${id}`
    : '/admin/agent-runs';
  const breadcrumbs: BreadcrumbItem[] = [
    { label: assignment ? 'Поручение' : 'Запуски агентов', href: backPath },
    { label: 'Трейс' },
  ];
  const running = Boolean(run && !run.events.some(isTerminal));
  return (
    <EntityPageV2
      title={agentName}
      subtitle={agentSlug}
      mode="view"
      breadcrumbs={breadcrumbs}
      backPath={backPath}
      loading={isLoading}
      headerActions={
        <>
          {run?.external_request_id && (
            <Link to={`/admin/assignments/${run.external_request_id}`}>
              Открыть поручение
            </Link>
          )}
          <Button
            onClick={() =>
              downloadTraceLog(rawTrace, [], traceElapsedMs(rawTrace))
            }
            disabled={!run?.events.length}
          >
            Скачать лог
          </Button>
        </>
      }
    >
      <Tab title="Трейс" id="trace" layout="custom">
        {isError && <p role="alert">Не удалось загрузить запуск.</p>}
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'minmax(0, 1fr) minmax(340px, 32%)',
            gap: 16,
            minHeight: 600,
          }}
        >
          <section
            style={{
              minWidth: 0,
              border: '1px solid var(--border)',
              borderRadius: 8,
              padding: 12,
              overflow: 'auto',
            }}
          >
            {run ? (
              <ExecutionTrace
                trace={trace}
                rawEvents={rawTrace}
                showHeader={false}
                isRunning={running}
                defaultExpanded
                defaultCallsExpanded
                onSelectTarget={setTarget}
                selectedTargetKey={selectedTarget?.key}
              />
            ) : null}
          </section>
          <aside
            style={{
              minWidth: 0,
              border: '1px solid var(--border)',
              borderRadius: 8,
              padding: 12,
              overflow: 'auto',
            }}
          >
            {selectedTarget ? (
              <TraceInspector target={selectedTarget} trace={trace} />
            ) : (
              <p style={{ color: 'var(--muted)' }}>
                Выберите элемент трейса для просмотра деталей.
              </p>
            )}
          </aside>
        </div>
      </Tab>
    </EntityPageV2>
  );
}
