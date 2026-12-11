import { useMemo, useState } from 'react';
import { useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { chatRunsApi } from '@/shared/api/admin';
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
import { normalizeAgentRunEvents } from '../agentRunTrace';

const isRunEnd = (event: {
  entity_type?: string | null;
  event_type: string;
}): boolean => event.entity_type === 'run' && event.event_type === 'run_end';

export default function ChatRunPage() {
  const { id = '' } = useParams<{ id: string }>();
  const [target, setTarget] = useState<TraceInspectionTarget | null>(null);
  const { data: run, isLoading } = useQuery({
    queryKey: ['admin', 'chat-runs', id],
    queryFn: () => chatRunsApi.get(id),
    enabled: Boolean(id),
    // Keep polling while the run has no terminal event; stop once finished.
    refetchInterval: query =>
      query.state.data?.events.some(isRunEnd) ? false : 5_000,
  });

  const finished = useMemo(
    () => run?.events.some(isRunEnd) ?? false,
    [run]
  );
  const trace = useMemo(
    () => replayRuntimeJournal(run ? normalizeAgentRunEvents(run.events) : []),
    [run]
  );
  const selectedTarget = target
    ? (resolveTraceInspectionTarget(trace, target.key) ?? target)
    : null;
  const breadcrumbs: BreadcrumbItem[] = [
    { label: 'Чат-раны', href: '/admin/chat-runs' },
    { label: id ? `${id.slice(0, 8)}…` : '' },
  ];
  return (
    <EntityPageV2
      title="Чат-ран"
      subtitle={id}
      mode="view"
      breadcrumbs={breadcrumbs}
      backPath="/admin/chat-runs"
      loading={isLoading}
      headerActions={
        <Button
          onClick={() => downloadTraceLog(trace, [], traceElapsedMs(trace))}
          disabled={!run?.events.length}
        >
          Скачать лог
        </Button>
      }
    >
      <Tab title="Трейс" id="trace" layout="custom">
        {run?.has_more ? (
          <p role="status" style={{ color: 'var(--muted)' }}>
            Показаны первые 2000 событий рана; полный трейс доступен через API.
          </p>
        ) : null}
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
                rawEvents={trace}
                showHeader={false}
                isRunning={!finished}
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
                Выберите этап или LLM-вызов для просмотра деталей.
              </p>
            )}
          </aside>
        </div>
      </Tab>
    </EntityPageV2>
  );
}
