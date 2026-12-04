import { TimerPauseViewer } from './viewers/CheckpointViewer';
import {
  InspectorFieldGroup,
  InspectorFieldRow,
  InspectorHeader,
  InspectorJsonBlock,
  InspectorPanel,
  InspectorScalar,
  InspectorStatus,
  InspectorTabs,
} from '@/shared/ui/Inspector';
import type { SandboxTraceState } from '@domains/sandbox/traceState';
import {
  memoryContextFromTool,
  type TraceExecutorRun,
  type TraceInspectionTarget,
} from '@domains/sandbox/traceProjection';
import { PlanView, TextValue } from './TraceDataViews';
import {
  CallInfoView,
  LlmErrorView,
  LlmInfoView,
  LlmRequestSnapshotView,
  LlmResponseSnapshotView,
  ToolInfoView,
  ToolRequestView,
  ToolResponse,
} from './CallViews';
import {
  ExecutorResultView,
  MemoryExtractionResultView,
  StageResultView,
  StepResultView,
} from './ResultViews';
import { callDisplayName } from '@domains/sandbox/callInspection';
import {
  callPresentation,
  callStatusPresentation,
  formatCallDuration,
} from '@domains/sandbox/callPresentation';
import type { ToolNameMap } from '@domains/sandbox/callInspection';
import { PlanTaskCard } from './PlanTaskCard';
import {
  traceStatusLabel,
  traceStatusTone,
} from '@domains/sandbox/traceStatus';
import {
  AccessSnapshotViewer,
  AgentLimitsViewer,
  CheckpointViewer,
  ExecutorInfoViewer,
  FactsViewer,
  LimitsViewer,
  MemoryContextViewer,
  PromptViewer,
  RawEventsViewer,
  RbacViewer,
  RouteViewer,
  TaskViewer,
  ToolOverridesViewer,
} from './viewers';
import { AgentInspectorHeader } from './viewers/AgentInspectorHeader';
import { AgentResultViewer } from './viewers/AgentResultViewer';
import { RoutePolicyViewer } from './viewers/RoutePolicyViewer';

interface Props {
  target: TraceInspectionTarget | null;
  trace: SandboxTraceState | null;
  toolNames?: ToolNameMap;
  sessionId?: string;
}
function statusTone(
  status: string
): 'neutral' | 'success' | 'warn' | 'danger' | 'info' {
  return traceStatusTone(status);
}
const isDocumentMemoryExecutor = (executorSlug: string | undefined): boolean =>
  executorSlug === 'document_memory_extractor';
const isOrdinaryAgent = (executor: TraceExecutorRun): boolean =>
  executor.kind === 'agent' &&
  !['document_memory_extractor', 'checkpoint'].includes(executor.executorSlug);

export function TraceInspector({ target, trace, toolNames, sessionId }: Props) {
  if (!target) return null;
  const entity =
    target.kind === 'stage'
      ? target.stage.entity
      : target.kind === 'step'
        ? target.step.entity
        : target.kind === 'call' || target.kind === 'error'
          ? target.call.entity
          : target.executor.entity;
  const title =
    target.kind === 'stage'
      ? target.stage.label
      : target.kind === 'step'
        ? target.step.title
        : target.kind === 'executor'
          ? target.executor.executorName
          : target.call.kind === 'tool'
            ? callDisplayName(target.call.requestView.toolName ?? '', toolNames)
            : target.call.title;
  const kindLabel = {
    stage: 'Этап',
    step: 'Шаг',
    executor: 'Запуск исполнителя',
    call: 'Вызов',
    error: 'Ошибка',
  }[target.kind];
  const stage =
    target.kind === 'stage'
      ? target.stage
      : target.kind === 'step'
        ? target.step.stage
        : target.stage;
  const selectedTask =
    target.kind === 'step'
      ? target.step.taskPresentation
      : target.kind === 'executor'
        ? target.executor.taskPresentation
        : undefined;
  const targetMetrics =
    target.kind === 'stage'
      ? target.stage.metrics
      : target.kind === 'step'
        ? target.step.metrics
        : target.kind === 'executor'
          ? target.executor.metrics
          : undefined;
  const common = (
    <InspectorFieldGroup>
      <InspectorFieldRow label="Статус">
        <InspectorStatus
          label={traceStatusLabel(entity.status)}
          tone={statusTone(entity.status)}
        />
      </InspectorFieldRow>
      {targetMetrics?.elapsedMs ? (
        <InspectorFieldRow label="Время исполнения">
          <InspectorScalar
            value={`${(targetMetrics.elapsedMs / 1000).toFixed(1)} с`}
          />
        </InspectorFieldRow>
      ) : null}
      {targetMetrics?.calls ? (
        <InspectorFieldRow label="Вызовы">
          <InspectorScalar value={targetMetrics.calls} />
        </InspectorFieldRow>
      ) : null}
      {targetMetrics?.successfulCalls ? (
        <InspectorFieldRow label="Успешно">
          <InspectorScalar value={targetMetrics.successfulCalls} />
        </InspectorFieldRow>
      ) : null}
      {targetMetrics?.failedCalls ? (
        <InspectorFieldRow label="Ошибки">
          <InspectorScalar value={targetMetrics.failedCalls} />
        </InspectorFieldRow>
      ) : null}
      {targetMetrics?.tokens ? (
        <InspectorFieldRow label="Токены">
          <InspectorScalar value={targetMetrics.tokens} />
        </InspectorFieldRow>
      ) : null}
      {targetMetrics?.retries ? (
        <InspectorFieldRow label="Повторы">
          <InspectorScalar value={targetMetrics.retries} />
        </InspectorFieldRow>
      ) : null}
    </InspectorFieldGroup>
  );
  const tabs = target.tabs.map(item => ({ key: item.id, label: item.label }));
  const render = (tab: string) => {
    if (tab === 'info' && target.kind === 'call' && target.call.kind === 'llm')
      return <LlmInfoView call={target.call} />;
    if (tab === 'info' && target.kind === 'call' && target.call.kind === 'tool')
      return (
        <ToolInfoView
          call={target.call}
          toolNames={toolNames}
          description={target.executor.task}
        />
      );
    if (tab === 'info' && target.kind === 'call')
      return <CallInfoView call={target.call} />;
    if (tab === 'info' && target.kind === 'executor')
      return <ExecutorInfoViewer info={target.executor.info} />;
    if (tab === 'checkpoint' && target.kind === 'executor')
      return <CheckpointViewer decision={target.executor.checkpoint} />;
    if (tab === 'error' && target.kind === 'stage' && target.stage.failure)
      return (
        <InspectorFieldGroup>
          <InspectorFieldRow label="Причина">
            <InspectorScalar value={target.stage.failure.label} />
          </InspectorFieldRow>
          {target.stage.failure.code ? (
            <InspectorFieldRow label="Код ошибки">
              <InspectorScalar value={target.stage.failure.code} />
            </InspectorFieldRow>
          ) : null}
          {target.stage.failure.message ? (
            <InspectorFieldRow label="Сообщение">
              <InspectorScalar value={target.stage.failure.message} />
            </InspectorFieldRow>
          ) : null}
        </InspectorFieldGroup>
      );
    if (tab === 'route_policy' && target.kind === 'stage')
      return <RoutePolicyViewer decision={target.stage.routePolicy} />;
    if (
      tab === 'route_policy' &&
      target.kind === 'executor' &&
      target.executor.kind === 'route_policy'
    )
      return <RoutePolicyViewer decision={target.executor.routePolicy} />;
    if (tab === 'info' && target.kind === 'stage' && target.stage.timer)
      return <TimerPauseViewer timer={target.stage.timer} />;
    if (tab === 'info') return common;
    if (tab === 'plan')
      return (
        <PlanView
          plan={
            target.kind === 'stage' || target.kind === 'step'
              ? (stage.fullPlan ?? stage.plan)
              : stage.plan
          }
        />
      );
    if (tab === 'task' && target.kind === 'executor')
      return (
        <TaskViewer
          task={selectedTask}
          variant={isOrdinaryAgent(target.executor) ? 'agent' : 'standard'}
        />
      );
    if (
      tab === 'input' &&
      target.kind === 'executor' &&
      target.executor.kind === 'planner'
    )
      return (
        <InspectorFieldGroup>
          <InspectorFieldRow label="Вход planner">
            <InspectorJsonBlock value={target.executor.input} />
          </InspectorFieldRow>
        </InspectorFieldGroup>
      );
    if (tab === 'task' && target.kind === 'step' && selectedTask)
      return <PlanTaskCard task={selectedTask} variant="compact" />;
    if (tab === 'facts' && target.kind === 'executor')
      return (
        <FactsViewer
          result={target.executor.memoryResult}
          mode={
            target.executor.kind === 'fact_extractor'
              ? 'candidates'
              : 'decisions'
          }
        />
      );
    if (tab === 'published' && target.kind === 'executor')
      return (
        <FactsViewer result={target.executor.memoryResult} mode="published" />
      );
    if (tab === 'memory' && target.kind === 'call')
      return (
        <MemoryContextViewer context={memoryContextFromTool(target.call)} />
      );
    if (tab === 'memory' && target.kind === 'executor')
      return <MemoryContextViewer context={target.executor.memoryContext} />;
    if (
      tab === 'result' &&
      target.kind === 'stage' &&
      target.stage.executorRuns.length === 1 &&
      isDocumentMemoryExecutor(target.stage.executorRuns[0].executorSlug)
    )
      return (
        <MemoryExtractionResultView
          result={target.stage.executorRuns[0].result}
        />
      );
    if (tab === 'result' && target.kind === 'stage')
      return <StageResultView stage={target.stage} />;
    if (
      tab === 'result' &&
      target.kind === 'step' &&
      target.step.executorRuns.length === 1 &&
      isDocumentMemoryExecutor(target.step.executorRuns[0].executorSlug)
    )
      return (
        <MemoryExtractionResultView
          result={target.step.executorRuns[0].result}
        />
      );
    if (tab === 'result' && target.kind === 'step')
      return <StepResultView step={target.step} />;
    if (tab === 'result' && target.kind === 'executor')
      return target.executor.kind === 'planner' ? (
        <PlanView plan={stage.plan} />
      ) : target.executor.kind === 'preflight' ? (
        <RouteViewer route={target.executor.route} />
      ) : isDocumentMemoryExecutor(target.executor.executorSlug) ? (
        <MemoryExtractionResultView result={target.executor.result} />
      ) : isOrdinaryAgent(target.executor) ? (
        target.executor.result.agentResponse ? (
          <AgentResultViewer response={target.executor.result.agentResponse} />
        ) : (
          <div>Исполнитель не записал содержательный результат.</div>
        )
      ) : (
        <ExecutorResultView executor={target.executor} />
      );
    if (tab === 'prompt' && target.kind === 'executor')
      return <PromptViewer prompt={target.executor.prompt} />;
    if (tab === 'rbac' && target.kind === 'executor')
      return target.executor.accessSnapshot ? (
        <AccessSnapshotViewer snapshot={target.executor.accessSnapshot} />
      ) : target.executor.kind === 'planner' && target.executor.access ? (
        <RbacViewer access={target.executor.access} />
      ) : (
        <AccessSnapshotViewer />
      );
    if (tab === 'limits' && target.kind === 'executor')
      return isOrdinaryAgent(target.executor) ? (
        <AgentLimitsViewer
          limits={target.executor.limits}
          statistics={target.executor.info.statistics}
        />
      ) : (
        <LimitsViewer limits={target.executor.limits} />
      );
    if (tab === 'operations' && target.kind === 'executor')
      return <ToolOverridesViewer snapshot={target.executor.toolOverrides} />;
    if (tab === 'error' && target.kind === 'call' && target.call.kind === 'llm')
      return <LlmErrorView call={target.call} />;
    if (
      tab === 'error' &&
      (target.kind === 'error' || target.kind === 'call')
    ) {
      const error = target.call.errorView;
      const callStatus = callStatusPresentation(target.call.info.status);
      return (
        <InspectorFieldGroup>
          <InspectorFieldRow label="Статус">
            <InspectorStatus label={callStatus.label} tone={callStatus.tone} />
          </InspectorFieldRow>
          {error ? (
            <>
              <InspectorFieldRow label="Название ошибки">
                <InspectorScalar value={error.name} />
              </InspectorFieldRow>
              {error.code ? (
                <InspectorFieldRow label="Код ошибки">
                  <InspectorScalar value={error.code} />
                </InspectorFieldRow>
              ) : null}
              {error.message ? (
                <InspectorFieldRow label="Сообщение">
                  <InspectorScalar value={error.message} />
                </InspectorFieldRow>
              ) : null}
              {error.statusCode !== undefined ? (
                <InspectorFieldRow label="HTTP-статус">
                  <InspectorScalar value={error.statusCode} />
                </InspectorFieldRow>
              ) : null}
              {error.providerCode ? (
                <InspectorFieldRow label="Код провайдера">
                  <InspectorScalar value={error.providerCode} />
                </InspectorFieldRow>
              ) : null}
              {error.diagnostic !== undefined ? (
                <InspectorFieldRow label="Технические сведения">
                  <details>
                    <summary>Показать технические сведения</summary>
                    <InspectorJsonBlock value={error.diagnostic} />
                  </details>
                </InspectorFieldRow>
              ) : null}
              {error.retryable !== undefined ? (
                <InspectorFieldRow label="Можно повторить">
                  <InspectorStatus
                    label={error.retryable ? 'Да' : 'Нет'}
                    tone={error.retryable ? 'warn' : 'neutral'}
                  />
                </InspectorFieldRow>
              ) : null}
              {error.retryAfterMs !== undefined ? (
                <InspectorFieldRow label="Повтор через">
                  <InspectorScalar
                    value={formatCallDuration(error.retryAfterMs)}
                  />
                </InspectorFieldRow>
              ) : null}
            </>
          ) : (
            <InspectorFieldRow label="Сообщение">Нет данных</InspectorFieldRow>
          )}
        </InspectorFieldGroup>
      );
    }
    if (tab === 'request' && target.kind === 'call')
      return target.call.kind === 'llm' ? (
        <LlmRequestSnapshotView call={target.call} />
      ) : target.call.kind === 'tool' ? (
        <ToolRequestView call={target.call} />
      ) : (
        <InspectorFieldGroup>
          <TextValue
            label="Запрос"
            value={
              target.call.requestView.question ??
              target.call.requestView.message
            }
          />
        </InspectorFieldGroup>
      );
    if (tab === 'response' && target.kind === 'call')
      return target.call.kind === 'llm' ? (
        <LlmResponseSnapshotView call={target.call} toolNames={toolNames} />
      ) : target.call.kind === 'tool' ? (
        <ToolResponse
          key={target.key}
          call={target.call}
          sessionId={sessionId}
          runId={trace?.runId ?? undefined}
        />
      ) : (
        <InspectorFieldGroup>
          <TextValue
            label="Ответ"
            value={
              target.call.responseView?.content?.text ??
              (target.call.responseView?.content?.data !== undefined
                ? JSON.stringify(target.call.responseView.content.data, null, 2)
                : 'Ожидается')
            }
          />
        </InspectorFieldGroup>
      );
    if (tab === 'raw' && (target.kind === 'call' || target.kind === 'error')) {
      return (
        <RawEventsViewer
          events={callPresentation(target.call).rawEvents.map(event => ({
            sequence: event.sequence,
            eventType: event.event_type,
            value: event,
          }))}
        />
      );
    }
    if (tab === 'raw')
      return (
        <RawEventsViewer
          events={entity.eventIds
            .map(id => trace?.eventsById[id])
            .filter((event): event is NonNullable<typeof event> =>
              Boolean(event)
            )
            .map(event => ({
              sequence: event.sequence,
              eventType: event.event_type,
              value: event,
            }))}
        />
      );
    return (
      <InspectorFieldGroup>
        <InspectorFieldRow label="Данные">Нет данных</InspectorFieldRow>
      </InspectorFieldGroup>
    );
  };
  const ordinaryAgentTarget =
    target.kind === 'executor' && isOrdinaryAgent(target.executor);
  const header = ordinaryAgentTarget ? (
    <AgentInspectorHeader executor={target.executor} />
  ) : (
    <InspectorHeader
      tone={traceStatusTone(entity.status)}
      kindLabel={kindLabel}
      title={title}
    />
  );
  return (
    <InspectorPanel header={header}>
      <InspectorTabs
        entityId={target.key}
        tabs={tabs}
        defaultTab={ordinaryAgentTarget ? 'task' : 'info'}
        render={render}
        onActiveTabChange={
          ordinaryAgentTarget
            ? () =>
                document.dispatchEvent(
                  new CustomEvent('agent-inspector-section-change')
                )
            : undefined
        }
      />
    </InspectorPanel>
  );
}
