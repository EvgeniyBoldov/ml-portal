import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { expect, it, vi } from 'vitest';

import AgentRunsPage, { ExternalRequestsPage } from './AgentRunsPage';
import ExternalRequestPage from './ExternalRequestPage';
import { agentRunsApi } from '@/shared/api/admin';

const { getExternalRequest, listExternalRequests } = vi.hoisted(() => ({
  getExternalRequest: vi.fn().mockResolvedValue({
    run_id: 'run-1',
    source: 'clouds:express',
    status: 'completed',
    route: 'planner',
    text: 'Проверить завтра и сообщить результат',
    user_name: 'Иван',
    created_at: '2026-11-27T09:00:00Z',
    updated_at: '2026-11-27T09:01:00Z',
    completed_at: '2026-11-27T09:01:00Z',
    timeline: [
      {
        id: 'accepted',
        kind: 'accepted',
        occurred_at: '2026-11-27T09:00:00Z',
        delivery_status: 'delivered',
        delivery_attempts: 1,
      },
      {
        id: 'timer',
        kind: 'waiting_timer',
        occurred_at: '2026-11-27T09:00:03Z',
        text: 'Проверка запланирована.',
        wake_at: '2026-11-27T09:00:15Z',
        resolved_at: '2026-11-27T09:00:15Z',
        delivery_status: 'delivered',
        delivery_attempts: 1,
      },
      {
        id: 'resumed',
        kind: 'timer_elapsed',
        occurred_at: '2026-11-27T09:00:15Z',
        delivery_attempts: 0,
      },
      {
        id: 'question',
        kind: 'waiting_confirmation',
        occurred_at: '2026-11-27T09:00:20Z',
        text: 'Продолжить проверку?',
        delivery_status: 'delivered',
        delivered_at: '2026-11-27T09:00:22Z',
        resolved_at: '2026-11-27T09:00:30Z',
        delivery_attempts: 1,
      },
      {
        id: 'answer',
        kind: 'answer',
        occurred_at: '2026-11-27T09:00:30Z',
        answer: false,
        delivery_attempts: 0,
      },
      {
        id: 'final',
        kind: 'completed',
        occurred_at: '2026-11-27T09:01:00Z',
        text: 'Проверка завершена.',
        delivery_status: 'pending',
        delivery_attempts: 0,
      },
    ],
  }),
  listExternalRequests: vi.fn().mockResolvedValue({
    total: 1,
    items: [
      {
        run_id: 'run-1',
        source: 'clouds:express',
        status: 'waiting_timer',
        text_preview: 'Проверить завтра',
        user_name: 'Иван',
        created_at: '2026-11-27T09:00:00Z',
        updated_at: '2026-11-27T09:01:00Z',
      },
    ],
  }),
}));

vi.mock('@/shared/api/admin', () => ({
  agentRunsApi: {
    list: vi.fn().mockResolvedValue([]),
    get: vi.fn().mockResolvedValue({ events: [] }),
    getAssignmentTrace: vi.fn().mockResolvedValue({ events: [] }),
  },
}));
vi.mock('@/shared/api/externalRequests', () => ({
  getExternalRequest,
  listExternalRequests,
}));

it('opens an assignment from its row and returns to the assignments list', async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        initialEntries={['/admin/agent-runs?tab=external-requests']}
      >
        <Routes>
          <Route path="/admin/agent-runs" element={<AgentRunsPage />} />
          <Route path="/admin/assignments" element={<ExternalRequestsPage />} />
          <Route
            path="/admin/assignments/:id"
            element={<ExternalRequestPage />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );

  expect(await screen.findByText('Проверить завтра')).toBeInTheDocument();
  expect(screen.getByText('clouds:express')).toBeInTheDocument();
  expect(screen.getByText('Ожидает по таймеру')).toBeInTheDocument();
  expect(listExternalRequests).toHaveBeenCalledWith(25, 0);
  expect(screen.getByRole('link', { name: 'run-1' })).toHaveAttribute(
    'href',
    '/admin/assignments/run-1'
  );

  fireEvent.click(screen.getByText('Проверить завтра'));
  expect(
    screen.getByRole('heading', { name: 'Поручение' })
  ).toBeInTheDocument();
  expect(screen.getByText('run-1')).toBeInTheDocument();
  expect(
    await screen.findByText('Проверить завтра и сообщить результат')
  ).toBeInTheDocument();
  expect(getExternalRequest).toHaveBeenCalledWith('run-1');
  expect(
    screen.getByRole('heading', { name: 'Ход поручения' })
  ).toBeInTheDocument();
  expect(
    screen.queryByRole('heading', { name: 'Сведения о запросе' })
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole('heading', { name: 'Исполнение' })
  ).not.toBeInTheDocument();
  expect(screen.getByRole('link', { name: 'Полный трейс' })).toHaveAttribute(
    'href',
    '/admin/assignments/run-1/trace'
  );
  expect(screen.getByRole('status')).toHaveTextContent('Завершён');
  const timeline = within(
    screen.getByRole('list', { name: 'Сообщения и события поручения' })
  );
  const steps = timeline.getAllByRole('listitem');
  expect(
    steps.map(
      step => within(step).getByRole('heading', { level: 3 }).textContent
    )
  ).toEqual([
    'Входящее сообщение',
    'Поручение принято',
    'Промежуточный ответ',
    'Таймер сработал',
    'Запрос подтверждения',
    'Ответ пользователя',
    'Итоговый ответ',
  ]);
  const incoming = within(steps[0]);
  const route = within(screen.getByLabelText('Отправитель и получатель'));
  expect(route.getByText('clouds:express · Иван')).toBeInTheDocument();
  expect(route.getByText('Почемучка')).toBeInTheDocument();
  expect(screen.getByText('Durable')).toBeInTheDocument();
  expect(screen.getByText('1 мин 0 с')).toBeInTheDocument();
  expect(incoming.queryByText('Durable')).not.toBeInTheDocument();
  expect(
    screen.getByText('Детали запроса').closest('details')
  ).not.toHaveAttribute('open');
  expect(
    within(steps[2]).getByText('Проверка запланирована.')
  ).toBeInTheDocument();
  expect(within(steps[2]).getByText('Доставлено')).toBeInTheDocument();
  expect(within(steps[2]).getByText('Ожидание 12 с')).toBeInTheDocument();
  expect(screen.getByText(/задержка 2 с/)).toBeInTheDocument();
  expect(screen.getByText('Нет')).toBeInTheDocument();
  expect(screen.getByText('Ожидает доставки')).toBeInTheDocument();
  expect(agentRunsApi.getAssignmentTrace).not.toHaveBeenCalled();
  fireEvent.click(within(steps[2]).getByText('Ход выполнения'));
  await waitFor(() =>
    expect(agentRunsApi.getAssignmentTrace).toHaveBeenCalledWith(
      'run-1',
      'timer'
    )
  );
  expect(
    await screen.findByText('Открыть полный трейс поручения')
  ).toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: 'Назад: Поручения' }));
  expect(await screen.findByText('Проверить завтра')).toBeInTheDocument();
});

it('loads the direct agent run when the result trace is opened', async () => {
  getExternalRequest.mockResolvedValueOnce({
    run_id: 'direct-1',
    route: 'agent',
    agent_name: 'Агент заявок',
    agent_execution_ids: ['execution-1'],
    source: 'A2A',
    user_name: 'Иван',
    status: 'completed',
    text: '',
    created_at: '2026-11-27T09:00:00Z',
    updated_at: '2026-11-27T09:01:00Z',
    completed_at: '2026-11-27T09:01:00Z',
    timeline: [],
    result: { status: 'ok' },
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/admin/assignments/direct-1']}>
        <Routes>
          <Route
            path="/admin/assignments/:id"
            element={<ExternalRequestPage />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );

  expect(
    await screen.findByLabelText('Отправитель и получатель')
  ).toHaveTextContent('Агент заявок');
  expect(screen.getByText('Прямой запуск')).toBeInTheDocument();
  expect(agentRunsApi.get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('Ход выполнения'));
  await waitFor(() =>
    expect(agentRunsApi.get).toHaveBeenCalledWith('execution-1')
  );
});
