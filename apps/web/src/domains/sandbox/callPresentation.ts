import type { RuntimeJournalEvent } from './traceState';
import type { TraceCall } from './traceProjection';
import {
  llmOutcome,
  llmResponseStatus,
  safeFailureMessage,
  toolResult,
  type LlmOutcome,
} from './callInspection';

export type CallPresentationStatus =
  | 'running'
  | 'waiting_retry'
  | 'ok'
  | 'error'
  | 'cancelled'
  | 'unknown';

export type CallErrorDetails = {
  name: string;
  code?: string;
  message?: string;
  statusCode?: number;
  providerCode?: string;
  retryable?: boolean;
  retryAfterMs?: number;
  diagnostic?: unknown;
};

export type CallPresentation = {
  status: CallPresentationStatus;
  durationMs?: number;
  retryCount: number;
  outcome?: LlmOutcome;
  error?: CallErrorDetails;
  tokensIn?: number;
  tokensOut?: number;
  tokensTotal?: number;
  rawEvents: RuntimeJournalEvent[];
  linkedToolCalls: RuntimeJournalEvent[];
};

const numberField = (value: unknown): number | undefined =>
  typeof value === 'number' && Number.isFinite(value) ? value : undefined;

const textField = (value: unknown): string | undefined =>
  typeof value === 'string' && value.trim() ? value : undefined;

function durationFor(call: TraceCall): number | undefined {
  const response = call.response;
  const payloadDuration = numberField(
    response?.payload.logical_duration_ms ?? response?.payload.duration_ms
  );
  if (payloadDuration !== undefined) return payloadDuration;
  if (response?.duration_ms !== null && response?.duration_ms !== undefined)
    return response.duration_ms;
  if (!response) return undefined;
  const startedAt = new Date(call.request.occurred_at).getTime();
  const finishedAt = new Date(response.occurred_at).getTime();
  const elapsed = finishedAt - startedAt;
  return Number.isFinite(elapsed) && elapsed >= 0 ? elapsed : undefined;
}

function errorForLlm(
  payload: Record<string, unknown>,
  emptyResponse: boolean
): CallErrorDetails {
  return {
    name:
      textField(payload.error_type) ??
      (emptyResponse ? 'Пустой ответ модели' : 'Ошибка выполнения LLM'),
    code: textField(payload.error_code),
    message:
      textField(payload.safe_message) ??
      textField(payload.user_message) ??
      (numberField(payload.status_code) === 413
        ? 'Запрос превышает ограничение провайдера. Уменьшите контекст или лимит ответа.'
        : undefined),
    statusCode: numberField(payload.status_code),
    providerCode: textField(payload.provider_code),
    retryable:
      typeof payload.retryable === 'boolean' ? payload.retryable : undefined,
    retryAfterMs: numberField(payload.retry_after_ms),
  };
}

function errorForTool(payload: Record<string, unknown>): CallErrorDetails {
  const result = toolResult(payload);
  return {
    name: result.failure
      ? 'Операция не выполнена'
      : 'Ошибка выполнения операции',
    code: result.failure?.code ?? textField(payload.error_code),
    message: result.message,
    diagnostic: result.diagnostic,
    statusCode: numberField(payload.status_code),
    providerCode: textField(payload.provider_code),
    retryable:
      typeof payload.retryable === 'boolean' ? payload.retryable : undefined,
    retryAfterMs: numberField(payload.retry_after_ms),
  };
}

function isWaitingForRetry(call: TraceCall): boolean {
  const lastResponse = call.response;
  const lastRetry = call.retryEvents[call.retryEvents.length - 1];
  return Boolean(
    lastResponse &&
      lastRetry &&
      lastRetry.sequence > call.response!.sequence &&
      lastResponse.payload.retryable === true
  );
}

/**
 * The single operator-facing interpretation of a call. Views must not read
 * raw payload status, timing or usage fields directly.
 */
export function callPresentation(call: TraceCall): CallPresentation {
  const response = call.response?.payload;
  const rawEvents = [
    ...call.events,
    ...call.retryEvents,
    ...(call.extraction?.events ?? []),
  ]
    .filter(
      (event, index, events) =>
        events.findIndex(candidate => candidate.id === event.id) === index
    )
    .sort((left, right) => left.sequence - right.sequence);
  const base = {
    durationMs: durationFor(call),
    retryCount: call.retryEvents.length,
    rawEvents,
    linkedToolCalls: call.linkedToolCalls,
  };

  if (call.kind === 'error') {
    const payload = call.request.payload;
    const code = textField(payload.error_code) ?? textField(payload.code);
    const category =
      textField(payload.category) ?? textField(payload.error_type);
    const diagnostic = {
      safe_message: payload.safe_message,
      user_message: payload.user_message,
      message: payload.message,
      error: payload.error,
    };
    return {
      ...base,
      status: 'error',
      error: {
        name: 'Ошибка выполнения',
        code,
        message: safeFailureMessage(category, code),
        statusCode: numberField(payload.status_code),
        providerCode: textField(payload.provider_code),
        retryable:
          typeof payload.retryable === 'boolean'
            ? payload.retryable
            : undefined,
        retryAfterMs: numberField(payload.retry_after_ms),
        diagnostic,
      },
    };
  }
  if (!response)
    return {
      ...base,
      status: call.retryEvents.length ? 'waiting_retry' : 'running',
    };

  if (call.kind === 'llm') {
    if (response.status === 'cancelled') {
      return { ...base, status: 'cancelled' };
    }
    const responseStatus = llmResponseStatus(response);
    const outcome = llmOutcome(response, call.toolCallCount);
    const emptyResponse = responseStatus === 'empty';
    // Native tool calling legitimately has an empty text body.  The canonical
    // tool_call rows linked by llm_call_id are the response in that case.
    const hasToolOutcome =
      outcome.kind === 'tools' || call.linkedToolCalls.length > 0;
    const waitingRetry =
      response.status === 'waiting_retry' || isWaitingForRetry(call);
    const failed =
      !waitingRetry &&
      (response.status === 'failed' ||
        responseStatus === 'error' ||
        (emptyResponse && !hasToolOutcome));
    const terminal = call.response?.payload.terminal;
    const usage =
      response.usage && typeof response.usage === 'object'
        ? (response.usage as Record<string, unknown>)
        : {};
    const tokensIn =
      numberField(response.tokens_in) ??
      numberField(usage.prompt_tokens) ??
      numberField(usage.input_tokens);
    const tokensOut =
      numberField(response.tokens_out) ??
      numberField(usage.completion_tokens) ??
      numberField(usage.output_tokens);
    return {
      ...base,
      status: waitingRetry
        ? 'waiting_retry'
        : failed
          ? 'error'
          : terminal === false || response.status === 'running'
            ? 'running'
            : 'ok',
      outcome,
      error:
        failed || waitingRetry
          ? errorForLlm(response, emptyResponse)
          : undefined,
      tokensIn,
      tokensOut,
      tokensTotal:
        numberField(response.tokens_total) ??
        numberField(usage.total_tokens) ??
        (tokensIn !== undefined && tokensOut !== undefined
          ? tokensIn + tokensOut
          : undefined),
    };
  }

  if (call.kind === 'tool') {
    if (
      response.status === 'cancelled' ||
      response.error_code === 'operation_cancelled'
    ) {
      return { ...base, status: 'cancelled' };
    }
    if (
      call.retryEvents.length &&
      call.retryEvents[call.retryEvents.length - 1].sequence >
        call.response!.sequence
    ) {
      return { ...base, status: 'waiting_retry' };
    }
    const result = toolResult(response);
    const inProgress =
      response.terminal === false ||
      response.status === 'running' ||
      response.status === 'pending';
    const failed = result.success === false;
    const inconsistent = result.failure?.inconsistentSuccess === true;
    return {
      ...base,
      status: inconsistent
        ? 'unknown'
        : failed
          ? 'error'
          : inProgress
            ? 'running'
            : result.success === true
              ? 'ok'
              : 'unknown',
      error: failed || inconsistent ? errorForTool(response) : undefined,
    };
  }

  return { ...base, status: 'ok' };
}

export function callStatusPresentation(status: CallPresentationStatus): {
  label: string;
  tone: 'success' | 'warn' | 'danger';
} {
  if (status === 'waiting_retry')
    return { label: 'Ожидает повтора', tone: 'warn' };
  if (status === 'error') return { label: 'Ошибка', tone: 'danger' };
  if (status === 'cancelled') return { label: 'Отменён', tone: 'warn' };
  if (status === 'running') return { label: 'Выполняется', tone: 'warn' };
  if (status === 'unknown')
    return { label: 'Результат не подтверждён', tone: 'warn' };
  return { label: 'Готово', tone: 'success' };
}

export function formatCallDuration(durationMs: number | undefined): string {
  if (durationMs === undefined) return '—';
  return durationMs >= 1000
    ? `${(durationMs / 1000).toFixed(1)} с`
    : `${durationMs} мс`;
}
