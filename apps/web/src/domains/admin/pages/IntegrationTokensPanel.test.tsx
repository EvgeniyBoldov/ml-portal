import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';

import { IntegrationTokensPanel } from './IntegrationTokensPanel';

const { api } = vi.hoisted(() => ({
  api: {
    subjects: vi
      .fn()
      .mockResolvedValue([
        { id: 'clouds', name: 'Clouds', source: 'clouds:express' },
      ]),
    tokens: vi.fn().mockResolvedValue([
      {
        id: 'first-token',
        integration_id: 'clouds',
        token_prefix: 'mlp_int_visible',
        description: 'Доступ к агенту',
        requested_by: 'Клаудс',
        is_active: true,
        expires_at: null,
        last_used_at: null,
        created_at: '2026-01-01T00:00:00Z',
      },
    ]),
    issue: vi.fn().mockResolvedValue({ token: 'mlp_int_full_secret' }),
  },
}));

vi.mock('@/shared/api/assignmentIntegrations', () => ({
  assignmentIntegrationsApi: api,
}));
vi.mock('@/shared/ui/Toast', () => ({
  useErrorToast: () => vi.fn(),
  useSuccessToast: () => vi.fn(),
}));

it('issues an integration token with requester metadata and reveals the secret once', async () => {
  const user = userEvent.setup();
  const onClose = vi.fn();
  const client = new QueryClient();
  const { rerender } = render(
    <QueryClientProvider client={client}>
      <IntegrationTokensPanel issuing onClose={onClose} />
    </QueryClientProvider>
  );
  const dialog = within(
    screen.getByRole('dialog', { name: 'Выпустить токен' })
  );
  const submit = dialog.getByRole('button', { name: 'Выпустить' });
  expect(submit).toBeDisabled();
  await user.type(
    dialog.getByRole('textbox', { name: /Имя интеграции/ }),
    'Clouds'
  );
  await user.type(
    dialog.getByRole('textbox', { name: /Описание/ }),
    'Тестовая интеграция'
  );
  await user.type(
    dialog.getByRole('textbox', { name: /Кто запросил/ }),
    'Команда Клаудса'
  );
  await user.click(submit);

  expect(api.issue).toHaveBeenCalledWith({
    integration_name: 'Clouds',
    description: 'Тестовая интеграция',
    requested_by: 'Команда Клаудса',
    expires_days: null,
  });
  expect(
    await screen.findByDisplayValue('mlp_int_full_secret')
  ).toBeInTheDocument();
  expect(screen.getByText('mlp_int_visible…')).toBeInTheDocument();
  expect(onClose).toHaveBeenCalledOnce();
  rerender(
    <QueryClientProvider client={client}>
      <IntegrationTokensPanel issuing={false} onClose={onClose} />
    </QueryClientProvider>
  );
  await user.click(screen.getByRole('button', { name: 'Готово' }));
  expect(
    screen.queryByDisplayValue('mlp_int_full_secret')
  ).not.toBeInTheDocument();
});
