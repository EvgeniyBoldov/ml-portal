import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { chatRunsApi, type ChatRunListItem } from '@/shared/api/admin';
import { DataTable, type DataTableColumn, Badge } from '@/shared/ui';
import { EntityPageV2, Tab } from '@/shared/ui/EntityPage';

const formatDate = (value: string): string =>
  new Date(value).toLocaleString('ru-RU');

const loggingLevelLabel: Record<string, string> = {
  error: 'Только ошибки',
  errors: 'Только ошибки',
  brief: 'Краткий',
  full: 'Полный',
  none: 'Выключено',
};

export default function ChatRunsPage() {
  const navigate = useNavigate();
  const [page, setPage] = useState(1);
  const pageSize = 20;
  const { data, isLoading, isError } = useQuery({
    queryKey: ['admin', 'chat-runs', 'list'],
    queryFn: () => chatRunsApi.list(),
    refetchInterval: 15_000,
  });
  const runs = data ?? [];
  const columns: DataTableColumn<ChatRunListItem>[] = [
    {
      key: 'run_id',
      label: 'RUN ID',
      width: 340,
      render: run => <code>{run.run_id}</code>,
    },
    {
      key: 'chat_id',
      label: 'ЧАТ',
      width: 340,
      render: run => <code>{run.chat_id || '—'}</code>,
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
      key: 'logging_level',
      label: 'ЛОГИРОВАНИЕ',
      width: 150,
      render: run => (
        <Badge tone="neutral">
          {loggingLevelLabel[run.logging_level ?? ''] ||
            run.logging_level ||
            '—'}
        </Badge>
      ),
    },
  ];
  return (
    <EntityPageV2
      title="Чат-раны"
      mode="view"
      breadcrumbs={[{ label: 'Чат-раны' }]}
    >
      <Tab title="Ходы чата" id="chat-runs" layout="full" badge={runs.length}>
        {isError && <p role="alert">Не удалось загрузить чат-раны.</p>}
        <DataTable
          columns={columns}
          data={runs}
          keyField="run_id"
          loading={isLoading}
          emptyText="Чат-ранов пока нет."
          paginated
          pageSize={pageSize}
          currentPage={page}
          onPageChange={setPage}
          onRowClick={run => navigate(`/admin/chat-runs/${run.run_id}`)}
        />
      </Tab>
    </EntityPageV2>
  );
}
