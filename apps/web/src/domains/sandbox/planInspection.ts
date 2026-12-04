export interface PlanTaskViewModel {
  taskId: string;
  kind: 'agent';
  title: string;
  intent?: string;
  objective?: string;
  instructions?: string;
  executor?: string;
  status?: string;
  dependencies: string[];
  expectedOutputs: string[];
  expectedResultDescriptions?: string[];
  responseFormat?: string;
  inputs?: unknown;
  iterationNumber?: number;
  change?:
    | 'new'
    | 'continuation'
    | 'superseded'
    | 'excluded'
    | 'cancelled'
    | 'partial'
    | 'unresolved';
  relatedTaskIds?: string[];
  changeReason?: string;
  inactive?: boolean;
}

export interface PlanCheckpointViewModel {
  id: string;
  iteration: number;
  declaredNext?: string;
  effectiveNext?: string;
  reason?: string;
  decided: boolean;
}

export type PlanEntry =
  | { kind: 'task'; task: PlanTaskViewModel }
  | { kind: 'checkpoint'; checkpoint: PlanCheckpointViewModel };

export interface PlanViewModel {
  iteration?: number;
  terminal?: string;
  goal?: string;
  trigger?: string;
  tasks: PlanTaskViewModel[];
  entries?: PlanEntry[];
  historyIncomplete?: boolean;
}

const record = (value: unknown): Record<string, unknown> => {
  if (value && typeof value === 'object' && !Array.isArray(value))
    return value as Record<string, unknown>;
  if (typeof value === 'string') {
    try {
      const parsed = JSON.parse(value) as unknown;
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
        ? (parsed as Record<string, unknown>)
        : {};
    } catch {
      return {};
    }
  }
  return {};
};

const text = (value: unknown): string | undefined =>
  typeof value === 'string' && value.trim() ? value.trim() : undefined;

export function taskStatusLabel(value: unknown): string | undefined {
  const status = text(value);
  if (!status) return undefined;
  return (
    (
      {
        pending: 'Ожидает',
        running: 'Выполняется',
        waiting_retry: 'Ожидает повтора',
        waiting_input: 'Ожидает ответа',
        waiting_confirmation: 'Ожидает подтверждения',
        needs_dependency: 'Требуются данные',
        blocked: 'Заблокирована',
        completed: 'Готово',
        failed: 'Ошибка',
        unfulfillable: 'Невыполнима',
        cancelled: 'Отменена',
      } as Record<string, string>
    )[status] ?? status
  );
}

function dependencyValues(
  value: unknown,
  taskNames?: Map<string, string>
): string[] {
  if (!Array.isArray(value)) return [];
  return value.map(item => {
    const id = String(item);
    return taskNames?.get(id) ?? id;
  });
}

export function projectPlanTask(
  value: unknown,
  fallbackTaskId = 'task'
): PlanTaskViewModel {
  const task = record(value);
  const taskId = text(task.task_id ?? task.id) ?? fallbackTaskId;
  const kind = 'agent' as const;
  const intent = text(task.intent);
  const objective = text(
    task.objective ?? task.description ?? task.task_objective
  );
  const title =
    text(task.title ?? task.name ?? intent ?? objective ?? taskId) ??
    'Задача без названия';
  const responseMode = text(
    record(task.response_spec ?? record(task.contract).response_spec).mode
  );
  const responseFormat = responseMode
    ? (
        {
          any: 'Свободный ответ',
          text: 'Текст',
          structured: 'Структурированные данные',
          artifact: 'Файл',
        } as Record<string, string>
      )[responseMode]
    : undefined;
  const expectedResultDescriptions = Array.isArray(task.expected_outputs)
    ? task.expected_outputs
        .map(item => text(record(item).description ?? record(item).key) ?? '')
        .filter(Boolean)
    : [];
  return {
    taskId,
    kind,
    title,
    intent,
    objective,
    instructions: text(task.instructions ?? task.task_instructions),
    executor: text(task.executor ?? task.agent_slug ?? task.assigned_agent),
    status: taskStatusLabel(task.status),
    dependencies: dependencyValues(task.depends_on ?? task.dependencies),
    expectedOutputs: text(
      record(task.response_spec ?? record(task.contract).response_spec).mode
    )
      ? [
          (
            {
              any: 'Свободный ответ',
              text: 'Текстовый ответ',
              structured: 'Структурированный ответ; схема рекомендательная',
              artifact: 'Обязательный файл',
            } as Record<string, string>
          )[
            String(
              record(task.response_spec ?? record(task.contract).response_spec)
                .mode
            )
          ] ?? 'Ответ',
        ]
      : Array.isArray(task.expected_outputs)
        ? task.expected_outputs
            .map(
              item => text(record(item).description ?? record(item).key) ?? ''
            )
            .filter(Boolean)
        : [],
    ...(expectedResultDescriptions.length
      ? { expectedResultDescriptions }
      : {}),
    ...(responseFormat ? { responseFormat } : {}),
    inputs: kind === 'agent' ? (task.inputs ?? task.task_inputs) : undefined,
  };
}

export function projectPlan(value: unknown): PlanViewModel {
  const event = record(value);
  const proposal = record(event.proposal ?? event);
  const taskRecords = Array.isArray(proposal.tasks)
    ? proposal.tasks.map(record)
    : [];
  const taskNames = new Map(
    taskRecords.map(task => [
      text(task.task_id) ?? '',
      text(task.title) ?? text(task.task_id) ?? 'Задача',
    ])
  );
  return {
    iteration:
      typeof event.sequence === 'number'
        ? event.sequence
        : typeof event.iteration === 'number'
          ? event.iteration
          : undefined,
    terminal: text(proposal.terminal ?? event.terminal),
    goal: text(event.goal),
    trigger: text(event.trigger),
    tasks: taskRecords.map(task => {
      const projected = projectPlanTask(task);
      return {
        ...projected,
        dependencies: dependencyValues(
          task.depends_on ?? task.dependencies,
          taskNames
        ),
      };
    }),
  };
}
