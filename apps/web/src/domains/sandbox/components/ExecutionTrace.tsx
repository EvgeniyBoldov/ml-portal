import { timerPauseLabel } from '../traceProjection';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { SandboxTraceState } from '../traceState';
import type { RuntimeProgress } from '../types';
import {
  projectTraceStages,
  stepFor,
  traceElapsedMs,
  withTraceInspectorTabs,
  type TraceCall,
  type TraceExecutorRun,
  type TraceInspectionTarget,
  type TraceMetrics,
  type TraceStage,
} from '../traceProjection';
import { callStatusPresentation } from '../callPresentation';
import { normalizeTraceStatus, traceStatusLabel } from '../traceStatus';
import styles from './ExecutionTrace.module.css';

interface ExecutionTraceProps {
  trace: SandboxTraceState;
  isRunning: boolean;
  progress?: RuntimeProgress[];
  onSelectTarget?: (target: TraceInspectionTarget) => void;
  selectedTargetKey?: string | null;
  /** Keep sandbox's compact defaults unless an embedding explicitly opts in. */
  defaultExpanded?: boolean;
  defaultCallsExpanded?: boolean;
  /** Presentation traces may add display-only ancestors; never export them. */
  rawEvents?: SandboxTraceState;
  showHeader?: boolean;
}

const formatDuration = (ms: number | undefined): string => {
  if (!ms) return '0 с';
  return `${Math.max(1, Math.round(ms / 1000))} с`;
};

export function downloadTraceLog(
  trace: SandboxTraceState,
  progress: RuntimeProgress[],
  elapsedMs: number | undefined
): void {
  const events = trace.eventIdsBySequence
    .map(eventId => trace.eventsById[eventId])
    .filter(Boolean);
  const embeddedProgress = events
    .map(event => event.payload._progress)
    .filter((item): item is RuntimeProgress =>
      Boolean(item && typeof item === 'object' && 'description' in item)
    )
    .map(item => ({
      run_id: String(item.run_id ?? trace.runId ?? ''),
      phase: String(item.phase ?? ''),
      kind: String(item.kind ?? ''),
      description: String(item.description ?? ''),
      status: typeof item.status === 'string' ? item.status : null,
    }));
  const exportedProgress = progress.length ? progress : embeddedProgress;
  const exportedAt = new Date();
  const journalLastAt = events.at(-1)?.occurred_at;
  const journalAheadMs = journalLastAt
    ? Date.parse(journalLastAt) - exportedAt.getTime()
    : 0;
  const lines = [
    'TRACE LOG EXPORT',
    `run_id: ${trace.runId ?? 'unknown'}`,
    `exported_at: ${exportedAt.toISOString()}`,
    'exported_at_source: browser_clock',
    ...(journalLastAt ? [`journal_last_at: ${journalLastAt}`] : []),
    ...(journalAheadMs > 0
      ? [`journal_ahead_of_browser_ms: ${journalAheadMs}`]
      : []),
    `elapsed: ${formatDuration(elapsedMs)}`,
    `events: ${events.length}`,
    `progress_items: ${exportedProgress.length}`,
    '',
    '=== RAW JOURNAL EVENTS ===',
    ...events.map(event => JSON.stringify(event, null, 2)),
    '',
    '=== RAW PROGRESS ===',
    ...exportedProgress.map(item => JSON.stringify(item, null, 2)),
    '',
  ];
  const blob = new Blob([lines.join('\n')], {
    type: 'text/plain;charset=utf-8',
  });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = `trace-${trace.runId ?? 'unknown'}-${exportedAt.toISOString().replace(/[:.]/g, '-')}.txt`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

function StatusBadge({ status }: { status: string }) {
  const normalizedStatus = normalizeTraceStatus(status);
  const normalized =
    normalizedStatus === 'completed'
      ? 'complete'
      : normalizedStatus === 'failed' || normalizedStatus === 'unfulfillable'
        ? 'fail'
        : normalizedStatus;
  const label = traceStatusLabel(status);
  return (
    <span
      className={`${styles.status} ${styles[`status-${normalized}`] ?? ''}`}
    >
      {label}
    </span>
  );
}

function statusClass(status: string): string {
  const normalized = normalizeTraceStatus(status);
  if (normalized === 'completed') return styles.executorComplete;
  if (['failed', 'unfulfillable', 'stalled', 'aborted'].includes(normalized))
    return styles.executorFailed;
  if (['waiting_input', 'waiting_confirmation', 'paused'].includes(normalized))
    return styles.executorWaiting;
  return styles.executorRunning;
}

function Metrics({
  metrics,
  hideElapsed,
}: {
  metrics: TraceMetrics;
  hideElapsed?: boolean;
}) {
  if (
    (!metrics.elapsedMs || hideElapsed) &&
    !metrics.tokens &&
    !metrics.retries &&
    !metrics.calls
  )
    return null;
  return (
    <div className={styles.metrics} aria-label="Метрики выполнения">
      {metrics.calls ? <span>Вызовы: {metrics.calls}</span> : null}
      {metrics.successfulCalls ? (
        <span>Успешно: {metrics.successfulCalls}</span>
      ) : null}
      {metrics.failedCalls ? <span>Ошибки: {metrics.failedCalls}</span> : null}
      {metrics.tokens ? <span>Токены: {metrics.tokens}</span> : null}
      {!hideElapsed && metrics.elapsedMs ? (
        <span title="Фактическое время выполнения этапа">
          Время исполнения: {formatDuration(metrics.elapsedMs)}
        </span>
      ) : null}
      {metrics.retries ? <span>Повторы: {metrics.retries}</span> : null}
    </div>
  );
}

function CallCard({
  call,
  executor,
  stage,
  onSelect,
  selected,
}: {
  call: TraceCall;
  executor: TraceExecutorRun;
  stage: TraceStage;
  onSelect?: (target: TraceInspectionTarget) => void;
  selected?: boolean;
}) {
  const typeLabel = {
    llm: 'LLM',
    tool: 'TOOL',
    clarify: 'УТОЧНЕНИЕ',
    confirm: 'ПОДТВЕРЖДЕНИЕ',
    error: 'ОШИБКА',
  }[call.kind];
  const status =
    call.kind === 'clarify' && call.info.status === 'running'
      ? { label: 'Ожидает ответ', tone: 'warn' as const }
      : call.kind === 'confirm' && call.info.status === 'running'
        ? { label: 'Ожидает решения', tone: 'warn' as const }
        : callStatusPresentation(call.info.status);
  const statusClass =
    call.info.status === 'running'
      ? styles.callStatusRunning
      : status.tone === 'danger'
        ? styles.callStatusError
        : status.tone === 'success'
          ? styles.callStatusComplete
          : styles.callStatusWarning;
  return (
    <div className={styles.callWrap}>
      <button
        type="button"
        className={`${styles.call} ${styles[`call-${call.kind}`]} ${selected ? styles.isSelected : ''}`}
        onClick={() =>
          onSelect?.(
            withTraceInspectorTabs(
              call.kind === 'error'
                ? {
                    kind: 'error',
                    key: call.entity.key,
                    call,
                    executor,
                    stage,
                    tabs: [],
                  }
                : {
                    kind: 'call',
                    key: call.entity.key,
                    call,
                    executor,
                    stage,
                    tabs: [],
                  }
            )
          )
        }
      >
        <span className={styles.callType}>
          <i className={styles.typeMarker} />
          {typeLabel}
        </span>
        <span className={styles.callTitle}>
          {call.title}
          {call.summary ? <small>{call.summary}</small> : null}
        </span>
        <span className={`${styles.callStatus} ${statusClass}`}>
          <span>{status.label}</span>
          {call.info.outcome?.count ? (
            <span className={styles.callStatusCount}>
              · {call.info.outcome.count}
            </span>
          ) : null}
        </span>
      </button>
    </div>
  );
}

function CallSummary({ calls }: { calls: TraceCall[] }) {
  const counts = calls.reduce<Record<string, number>>(
    (result, call) => ({
      ...result,
      [call.kind]: (result[call.kind] ?? 0) + 1,
    }),
    {}
  );
  const labels: Array<[TraceCall['kind'], string]> = [
    ['llm', 'LLM'],
    ['tool', 'tool'],
    ['clarify', 'уточнение'],
    ['confirm', 'подтверждение'],
    ['error', 'ошибка'],
  ];
  return (
    <span className={styles.callSummary}>
      {labels
        .filter(([kind]) => counts[kind])
        .map(([kind, label]) => (
          <span key={kind} className={styles[`summary-${kind}`]}>
            {counts[kind]} {label}
          </span>
        ))}
    </span>
  );
}

function ExecutorRunCard({
  executor,
  stage,
  onSelect,
  selectedTargetKey,
  defaultCallsExpanded = false,
}: {
  executor: TraceExecutorRun;
  stage: TraceStage;
  onSelect?: (target: TraceInspectionTarget) => void;
  selectedTargetKey?: string | null;
  defaultCallsExpanded?: boolean;
}) {
  const [expanded, setExpanded] = useState(
    defaultCallsExpanded || executor.kind === 'preflight'
  );
  const isTerminal = [
    'completed',
    'complete',
    'failed',
    'fail',
    'error',
    'stalled',
  ].includes(executor.entity.status);
  return (
    <article
      className={`${styles.executor} ${statusClass(executor.entity.status)} ${selectedTargetKey === executor.inspectorKey ? styles.isSelected : ''}`}
    >
      <div className={styles.executorBody}>
        <button
          type="button"
          className={styles.executorLabel}
          onClick={() =>
            onSelect?.(
              withTraceInspectorTabs({
                kind: 'executor',
                key: executor.inspectorKey,
                executor,
                stage,
                tabs: [],
              })
            )
          }
        >
          <span className={styles.executorType}>{executor.executorType}</span>
          <span className={styles.executorName}>
            {executor.executorName}
            <small>{executor.task}</small>
          </span>
          {executor.calls.length > 0 ? (
            <CallSummary calls={executor.calls} />
          ) : null}
          <span className={styles.executorStatus}>
            <StatusBadge status={executor.entity.status} />
          </span>
        </button>
        <button
          type="button"
          className={styles.executorExpand}
          aria-label={
            expanded
              ? 'Скрыть вызовы исполнителя'
              : 'Показать вызовы исполнителя'
          }
          aria-expanded={expanded}
          disabled={executor.calls.length === 0}
          onClick={() => setExpanded(value => !value)}
        >
          ⌄
        </button>
      </div>
      <Metrics metrics={executor.metrics} hideElapsed={isTerminal} />
      {expanded && executor.calls.length > 0 && (
        <div className={styles.callList}>
          {executor.calls.map(call => (
            <CallCard
              key={call.entity.key}
              call={call}
              executor={executor}
              stage={stage}
              onSelect={onSelect}
              selected={selectedTargetKey === call.entity.key}
            />
          ))}
        </div>
      )}
    </article>
  );
}

function StepCard({
  step,
  onSelect,
  selectedTargetKey,
  defaultCallsExpanded,
}: {
  step: ReturnType<typeof stepFor>;
  onSelect?: (target: TraceInspectionTarget) => void;
  selectedTargetKey?: string | null;
  defaultCallsExpanded?: boolean;
}) {
  const { stage } = step;
  return (
    <div className={styles.stageRow}>
      <button
        type="button"
        className={`${styles.stageNumber} ${selectedTargetKey === step.key ? styles.isSelected : ''}`}
        onClick={() =>
          onSelect?.(
            withTraceInspectorTabs({
              kind: 'step',
              key: step.key,
              step,
              tabs: [],
            })
          )
        }
      >
        {step.number || stage.iterationNumber || 1}
      </button>
      <div className={styles.stage}>
        {step.attempts?.length ? (
          step.attempts.map((attempt, index) => (
            <section
              className={styles.executorList}
              key={attempt.id}
              aria-label={`Попытка ${index + 1}`}
            >
              <div className={styles.executorType}>Попытка {index + 1}</div>
              {attempt.steps
                .flatMap(item => item.executorRuns)
                .map(executor => (
                  <ExecutorRunCard
                    key={executor.entity.key}
                    executor={executor}
                    stage={stage}
                    onSelect={onSelect}
                    selectedTargetKey={selectedTargetKey}
                    defaultCallsExpanded={defaultCallsExpanded}
                  />
                ))}
            </section>
          ))
        ) : (
          <div className={styles.executorList}>
            {step.executorRuns.map(executor => (
              <ExecutorRunCard
                key={executor.entity.key}
                executor={executor}
                stage={stage}
                onSelect={onSelect}
                selectedTargetKey={selectedTargetKey}
                defaultCallsExpanded={defaultCallsExpanded}
              />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

function StageCard({
  stage,
  onSelect,
  selectedTargetKey,
  defaultCallsExpanded,
}: {
  stage: TraceStage;
  onSelect?: (target: TraceInspectionTarget) => void;
  selectedTargetKey?: string | null;
  defaultCallsExpanded?: boolean;
}) {
  if (stage.kind === 'agent_execution')
    return (
      <div className={styles.executorList}>
        {stage.executorRuns.map(executor => (
          <ExecutorRunCard
            key={executor.entity.key}
            executor={executor}
            stage={stage}
            onSelect={onSelect}
            selectedTargetKey={selectedTargetKey}
            defaultCallsExpanded={defaultCallsExpanded}
          />
        ))}
      </div>
    );
  const steps = stage.steps.length > 0 ? stage.steps : [stepFor(stage)];
  return (
    <div className={styles.stepList}>
      {steps.map(step => (
        <StepCard
          key={step.key}
          step={step}
          onSelect={onSelect}
          selectedTargetKey={selectedTargetKey}
          defaultCallsExpanded={defaultCallsExpanded}
        />
      ))}
    </div>
  );
}

export function ExecutionTrace({
  trace,
  isRunning,
  progress = [],
  onSelectTarget,
  selectedTargetKey,
  defaultExpanded = false,
  defaultCallsExpanded = false,
  rawEvents,
  showHeader = true,
}: ExecutionTraceProps) {
  const [expanded, setExpanded] = useState(defaultExpanded);
  const lastEventId = trace.eventIdsBySequence.at(-1);
  const [liveElapsed, setLiveElapsed] = useState<{
    eventId: string;
    ms: number;
  }>();
  const stages = useMemo(() => projectTraceStages(trace), [trace]);
  const autoExpandedRunsRef = useRef(new Set<string>());
  const latestProgress = progress[progress.length - 1]?.description;
  const hasRootRouting = stages.some(
    stage => stage.kind === 'turn_preflight' || stage.kind === 'route_policy'
  );
  useEffect(() => {
    const runId = trace.runId;
    if (!hasRootRouting || !runId || autoExpandedRunsRef.current.has(runId))
      return;
    autoExpandedRunsRef.current.add(runId);
    setExpanded(true);
  }, [hasRootRouting, trace.runId]);
  useEffect(() => {
    if (!isRunning || !lastEventId) return undefined;
    const observedAt = performance.now();
    const timer = window.setInterval(() => {
      setLiveElapsed({
        eventId: lastEventId,
        ms: performance.now() - observedAt,
      });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [isRunning, lastEventId]);
  if (stages.length === 0 && !latestProgress) return null;
  const elapsedMs = traceElapsedMs(
    trace,
    isRunning && liveElapsed && liveElapsed.eventId === lastEventId
      ? liveElapsed.ms
      : 0
  );
  return (
    <section className={showHeader ? styles.trace : styles.traceBare}>
      {showHeader && (
        <header className={styles.summary}>
          <button
            type="button"
            className={styles.summaryToggle}
            onClick={() => setExpanded(value => !value)}
            aria-expanded={expanded}
          >
            <span className={styles.summaryTitle}>
              Трейс выполнения ({formatDuration(elapsedMs)})
            </span>
            {isRunning && <span className={styles.running}>выполняется</span>}
            {latestProgress ? (
              <span className={styles.progress}>{latestProgress}</span>
            ) : null}
            <span
              className={`${styles.chevron} ${expanded ? styles.chevronOpen : ''}`}
            >
              ⌄
            </span>
          </button>
          <button
            type="button"
            className={styles.download}
            onClick={() =>
              downloadTraceLog(rawEvents ?? trace, progress, elapsedMs)
            }
            disabled={
              (rawEvents ?? trace).eventIdsBySequence.length === 0 &&
              progress.length === 0
            }
            title="Скачать все raw-события и progress текущего трейса"
          >
            ↓ Скачать лог
          </button>
        </header>
      )}
      {expanded && (
        <div className={styles.iterations}>
          {stages.map(stage => (
            <article
              key={stage.entity.key}
              className={`${styles.iteration} ${styles[`iteration-${stage.iterationType}`] ?? ''} ${selectedTargetKey === stage.entity.key ? styles.isSelected : ''}`}
            >
              <header className={styles.iterationHeader}>
                <button
                  type="button"
                  className={styles.iterationType}
                  onClick={() =>
                    onSelectTarget?.(
                      withTraceInspectorTabs({
                        kind: 'stage',
                        key: stage.entity.key,
                        stage,
                        tabs: [],
                      })
                    )
                  }
                >
                  {stage.label}
                </button>
                <span className={styles.iterationTask}>
                  {stage.timer ? timerPauseLabel(stage.timer) : stage.task}
                </span>
                <StatusBadge
                  status={
                    stage.timer?.cancelledAt
                      ? 'cancelled'
                      : stage.timer?.resumedAt
                        ? 'completed'
                        : stage.entity.status
                  }
                />
              </header>
              <Metrics metrics={stage.metrics} />
              <div className={styles.iterationBody}>
                <StageCard
                  stage={stage}
                  onSelect={onSelectTarget}
                  selectedTargetKey={selectedTargetKey}
                  defaultCallsExpanded={defaultCallsExpanded}
                />
              </div>
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
