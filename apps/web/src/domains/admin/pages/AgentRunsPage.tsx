import { useState } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { agentRunsApi, type AgentRunListItem } from '@/shared/api/admin';
import {
  listExternalRequests,
  type ExternalRequestListItem,
} from '@/shared/api/externalRequests';
import { qk } from '@/shared/api/keys';
import {
  DataTable,
  type DataTableColumn,
  Badge,
  Button,
  Input,
} from '@/shared/ui';
import { EntityPageV2, Tab } from '@/shared/ui/EntityPage';
import { runStatusLabel, runStatusTone } from './agentRunStatus';
import styles from './AgentRunsPage.module.css';

const formatDate = (value: string): string =>
  new Date(value).toLocaleString('ru-RU');
const loggingLevelLabel: Record<string, string> = {
  error: 'Только ошибки',
  errors: 'Только ошибки',
  brief: 'Краткий',
  full: 'Полный',
  none: 'Выключено',
};
export default function AgentRunsPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [page, setPage] = useState(1);
  const pageSize = 20;
  const { data, isLoading, isError } = useQuery({
    queryKey: ['admin', 'agent-runs', 'page', page],
    queryFn: () => agentRunsApi.page(pageSize, (page - 1) * pageSize),
    placeholderData: keepPreviousData,
    refetchInterval: 15_000,
    enabled: searchParams.get('tab') !== 'external-requests',
  });
  const runs = data?.items ?? [];
  const columns: DataTableColumn<AgentRunListItem>[] = [
    {
      key: 'agent_slug',
      label: 'АГЕНТ',
      sortable: true,
      width: 180,
      render: run => (
        <>
          <strong title={run.agent_name || run.agent_slug || 'agent'}>
            {run.agent_name || run.agent_slug || 'agent'}
          </strong>
          <small style={{ display: 'block', color: 'var(--text-secondary)' }}>
            {run.agent_slug}
          </small>
        </>
      ),
    },
    {
      key: 'agent_type',
      label: 'ТИП',
      width: 120,
      render: run => (
        <Badge tone={run.agent_type === 'shadow' ? 'info' : 'neutral'}>
          {run.agent_type === 'shadow'
            ? 'Теневой'
            : run.agent_type === 'regular'
              ? 'Обычный'
              : '—'}
        </Badge>
      ),
    },
    {
      key: 'status',
      label: 'СТАТУС',
      width: 150,
      render: run => (
        <Badge tone={runStatusTone(run.status)}>
          {runStatusLabel[run.status] || run.status}
        </Badge>
      ),
    },
    {
      key: 'task_title',
      label: 'ЗАДАЧА',
      width: 540,
      render: run => (
        <span title={run.task_title || undefined}>
          {run.task_title
            ? `${run.task_title.slice(0, 180)}${run.task_title.length > 180 ? '…' : ''}`
            : 'Задача не записана'}
        </span>
      ),
    },
    {
      key: 'agent_version',
      label: 'ВЕРСИЯ',
      width: 100,
      render: run => (
        <span title={run.agent_version_id ?? undefined}>
          {run.agent_version ?? '—'}
        </span>
      ),
    },
    {
      key: 'launch_source',
      label: 'ИСТОЧНИК',
      width: 130,
      render: run =>
        ({
          a2a: 'A2A',
          shadow_api: 'Shadow API',
          chat: 'Чат',
          shadow: 'Прямой вызов',
        })[run.launch_source ?? ''] ??
        run.launch_source ??
        '—',
    },
    {
      key: 'outcome',
      label: 'ИСХОД ЗАДАЧИ',
      width: 180,
      render: run =>
        run.outcome ? runStatusLabel[run.outcome] || run.outcome : '—',
    },
    {
      key: 'logging_level',
      label: 'ЛОГИРОВАНИЕ',
      width: 150,
      render: run => (
        <Badge tone="neutral">
          {loggingLevelLabel[run.logging_level] || run.logging_level}
        </Badge>
      ),
    },
    {
      key: 'started_at',
      label: 'ЗАПУЩЕН',
      sortable: true,
      width: 190,
      render: run => (
        <span style={{ color: 'var(--text-secondary)' }}>
          {formatDate(run.started_at)}
        </span>
      ),
    },
    {
      key: 'duration_ms',
      label: 'ВРЕМЯ',
      width: 115,
      render: run =>
        run.duration_ms == null
          ? '—'
          : `${(run.duration_ms / 1000).toLocaleString('ru-RU', { maximumFractionDigits: 1 })} с`,
    },
    {
      key: 'user_name',
      label: 'ВЛАДЕЛЕЦ',
      width: 180,
      render: run => (
        <span title={run.user_name || undefined}>{run.user_name || '—'}</span>
      ),
    },
  ];
  if (searchParams.get('tab') === 'external-requests')
    return <Navigate to="/admin/assignments" replace />;
  return (
    <EntityPageV2
      title="Запуски агентов"
      mode="view"
      breadcrumbs={[{ label: 'Запуски агентов' }]}
    >
      <Tab title="Агенты" id="agents" layout="full" badge={data?.total}>
        {isError && <p role="alert">Не удалось загрузить запуски.</p>}
        <DataTable
          columns={columns}
          data={runs}
          keyField="agent_execution_id"
          loading={isLoading}
          emptyText="Нет запусков с включённым логированием."
          paginated
          serverPaginated
          pageSize={pageSize}
          currentPage={page}
          totalItems={data?.total ?? 0}
          onPageChange={setPage}
          onRowClick={run =>
            navigate(`/admin/agent-runs/${run.agent_execution_id}`)
          }
        />
      </Tab>
    </EntityPageV2>
  );
}

const externalRequestPath = (id: string) =>
  `/admin/assignments/${encodeURIComponent(id)}`;

export function ExternalRequestsPage() {
  return (
    <EntityPageV2
      title="Поручения"
      mode="view"
      breadcrumbs={[{ label: 'Интеграции' }, { label: 'Поручения' }]}
    >
      <Tab title="Поручения" id="assignments" layout="full">
        <ExternalRequestsTable />
      </Tab>
    </EntityPageV2>
  );
}

const externalRequestColumns: DataTableColumn<ExternalRequestListItem>[] = [
  { key: 'source', label: 'Источник', width: 160 },
  {
    key: 'text_preview',
    label: 'Поручение',
    render: row =>
      row.text_preview.length > 180
        ? `${row.text_preview.slice(0, 180)}…`
        : row.text_preview || '—',
  },
  {
    key: 'route',
    label: 'Маршрут',
    width: 135,
    render: row => (row.route === 'agent' ? 'Агент' : 'Планировщик'),
  },
  { key: 'user_name', label: 'Владелец', width: 180 },
  {
    key: 'status',
    label: 'Статус',
    width: 190,
    render: row => (
      <Badge tone={runStatusTone(row.status)}>
        {row.status === 'waiting_timer' && row.wake_at
          ? `Ожидает до ${formatDate(row.wake_at)}`
          : runStatusLabel[row.status] || row.status}
      </Badge>
    ),
  },
  {
    key: 'created_at',
    label: 'Принято',
    width: 180,
    render: row => formatDate(row.created_at),
  },
  {
    key: 'updated_at',
    label: 'Обновлено',
    width: 180,
    render: row => formatDate(row.updated_at),
  },
  {
    key: 'run_id',
    label: 'ID поручения',
    render: row => (
      <Link
        to={externalRequestPath(row.run_id)}
        onClick={event => event.stopPropagation()}
      >
        <code>{row.task_id || row.run_id}</code>
      </Link>
    ),
  },
];

function ExternalRequestsTable() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const integrationId = params.get('integration') || undefined;
  const taskId = params.get('task') || undefined;
  const [taskFilter, setTaskFilter] = useState(taskId ?? '');
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  const offset = (page - 1) * pageSize;
  const { data, isPending, isError } = useQuery({
    queryKey: [
      ...qk.admin.externalRequests(pageSize, offset),
      integrationId,
      taskId,
    ],
    queryFn: () =>
      integrationId || taskId
        ? listExternalRequests(pageSize, offset, {
            integration_id: integrationId,
            task_id: taskId,
          })
        : listExternalRequests(pageSize, offset),
    placeholderData: keepPreviousData,
    refetchInterval: 15_000,
  });

  if (isError && !data)
    return <p role="alert">Не удалось загрузить внешние запросы.</p>;

  return (
    <>
      <form
        className={styles['assignment-filters']}
        onSubmit={event => {
          event.preventDefault();
          const next = new URLSearchParams(params);
          if (taskFilter.trim()) next.set('task', taskFilter.trim());
          else next.delete('task');
          setParams(next);
          setPage(1);
        }}
      >
        <Input
          aria-label="ID поручения"
          placeholder="ID поручения"
          value={taskFilter}
          maxLength={255}
          onChange={event => setTaskFilter(event.target.value)}
        />
        <Button type="submit">Найти</Button>
        {integrationId && <Link to="/admin/assignments">Все интеграции</Link>}
      </form>
      <DataTable
        columns={externalRequestColumns}
        data={data?.items ?? []}
        keyField="run_id"
        rowClassName={() => styles['external-request-row']}
        onRowClick={row => navigate(externalRequestPath(row.run_id))}
        loading={isPending}
        emptyText="Внешних поручений пока нет."
        paginated
        serverPaginated
        currentPage={page}
        pageSize={pageSize}
        totalItems={data?.total ?? 0}
        onPageChange={setPage}
        onPageSizeChange={size => {
          setPageSize(size);
          setPage(1);
        }}
      />
    </>
  );
}
