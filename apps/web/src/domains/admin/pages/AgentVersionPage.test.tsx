import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { agentsApi, type AgentVersion } from '@/shared/api/agents';
import { qk } from '@/shared/api/keys';
import { ToastProvider } from '@/shared/ui/Toast';
import { AgentVersionPage } from './AgentVersionPage';

vi.mock('@/shared/api/agents', () => ({
  agentsApi: {
    get: vi.fn(),
    getVersion: vi.fn(),
    createVersion: vi.fn(),
  },
}));

const source: AgentVersion = {
  id: 'version-1',
  agent_id: 'agent-1',
  version: 1,
  status: 'active',
  identity: 'Исходная роль',
  mission: 'Исходная миссия',
  created_at: '',
  updated_at: '',
};

function mount(search = '?from=1') {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <MemoryRouter
          initialEntries={[`/admin/agents/agent-1/versions/new${search}`]}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <Routes>
            <Route
              path="/admin/agents/:id/versions/new"
              element={<AgentVersionPage />}
            />
            <Route
              path="/admin/agents/:id/versions/:version"
              element={<p>Версия создана</p>}
            />
          </Routes>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>
  );
  return client;
}

beforeEach(() => {
  vi.mocked(agentsApi.get).mockResolvedValue({
    id: 'agent-1',
    slug: 'agent',
    name: 'Агент',
    created_at: '',
    updated_at: '',
    versions: [],
  });
  vi.mocked(agentsApi.createVersion).mockResolvedValue({
    ...source,
    id: 'version-2',
    version: 2,
  });
});

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe('creating an agent version', () => {
  it('waits for the clone source and preserves edits when source data refreshes', async () => {
    let resolveSource!: (value: AgentVersion) => void;
    vi.mocked(agentsApi.getVersion).mockReturnValue(
      new Promise(resolve => {
        resolveSource = resolve;
      })
    );
    const client = mount();
    const save = screen.getByRole('button', { name: 'Создать' });

    expect(save).toBeDisabled();
    expect(
      screen.queryByPlaceholderText('Ты — опытный сетевой инженер...')
    ).not.toBeInTheDocument();
    fireEvent.click(save);
    expect(agentsApi.createVersion).not.toHaveBeenCalled();

    resolveSource(source);
    const identity = await screen.findByPlaceholderText(
      'Ты — опытный сетевой инженер...'
    );
    expect(identity).toHaveValue('Исходная роль');
    expect(save).toBeEnabled();
    fireEvent.change(identity, { target: { value: 'Изменённая роль' } });
    act(() => {
      client.setQueryData(qk.agents.version('agent-1', 1), {
        ...source,
        identity: 'Обновлённая роль на сервере',
      });
    });
    expect(identity).toHaveValue('Изменённая роль');

    fireEvent.click(save);
    await waitFor(() =>
      expect(agentsApi.createVersion).toHaveBeenCalledWith(
        'agent-1',
        expect.objectContaining({
          parent_version_id: source.id,
          identity: 'Изменённая роль',
          mission: 'Исходная миссия',
        })
      )
    );
    await screen.findByText('Версия создана', { selector: 'p' });
  });

  it('keeps cloning disabled when the requested source cannot load', async () => {
    vi.mocked(agentsApi.getVersion).mockRejectedValue(
      new Error('Source deleted')
    );
    mount();

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Не удалось загрузить исходную версию'
    );
    expect(screen.getByRole('button', { name: 'Создать' })).toBeDisabled();
    expect(agentsApi.createVersion).not.toHaveBeenCalled();
  });

  it('still permits creating a version with no clone source', () => {
    mount('');

    expect(screen.getByRole('button', { name: 'Создать' })).toBeEnabled();
    expect(agentsApi.getVersion).not.toHaveBeenCalled();
  });
});
