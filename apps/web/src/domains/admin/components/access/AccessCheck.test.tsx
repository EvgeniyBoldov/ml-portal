import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, it, vi } from 'vitest';

import { AccessCheck } from './AccessCheck';

const { explainAccess } = vi.hoisted(() => ({
  explainAccess: vi.fn().mockResolvedValue({
    effect: 'allow',
    layers: [
      {
        level: 'integration',
        owner_name: 'Клаудс',
        effect: 'allow',
        rule_id: null,
      },
    ],
  }),
}));

vi.mock('@/shared/api/rbac', () => ({ rbacApi: { explainAccess } }));
vi.mock('@/shared/api/assignmentIntegrations', () => ({
  assignmentIntegrationsApi: {
    subjects: async () => [{ id: 'clouds', name: 'Клаудс' }],
  },
}));
vi.mock('@/shared/api/admin', () => ({
  adminApi: { getUsers: async () => ({ users: [] }) },
}));
vi.mock('@/shared/api/agents', () => ({
  agentsApi: { list: async () => [{ id: 'agent', name: 'Отчёты' }] },
}));

it('checks access for the selected integration and displays its rule', async () => {
  Element.prototype.scrollIntoView = vi.fn();
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <AccessCheck />
      </MemoryRouter>
    </QueryClientProvider>
  );

  async function choose(label: string, option: string) {
    const field = screen.getByRole('combobox', { name: label });
    await waitFor(() => expect(field).toBeEnabled());
    await user.click(field);
    await user.click(await screen.findByRole('option', { name: option }));
  }

  await choose('Для кого', 'Интеграция');
  await choose('Интеграция', 'Клаудс');
  await choose('Тип ресурса', 'Агент');
  await choose('Агент', 'Отчёты');
  await user.click(screen.getByRole('button', { name: 'Проверить доступ' }));

  expect(await screen.findByText('Правило интеграции')).toBeInTheDocument();
  expect(explainAccess).toHaveBeenCalledWith({
    integration_id: 'clouds',
    resource_type: 'agent',
    resource_id: 'agent',
  });
});
