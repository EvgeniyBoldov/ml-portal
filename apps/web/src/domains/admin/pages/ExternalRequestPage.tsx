import { useQuery } from '@tanstack/react-query';
import { Link, useParams } from 'react-router-dom';

import { ApiError } from '@/shared/api/errors';
import {
  getExternalRequest,
  type ExternalRequestDetail,
} from '@/shared/api/externalRequests';
import { qk } from '@/shared/api/keys';
import { Alert, Badge, Button } from '@/shared/ui';
import { EntityPageV2, Tab } from '@/shared/ui/EntityPage';
import { Block } from '@/shared/ui/GridLayout';

import { runStatusLabel, runStatusTone } from './agentRunStatus';
import styles from './ExternalRequestPage.module.css';
import { duration, ExternalRequestTimeline } from './ExternalRequestTimeline';

const externalRequestsPath = '/admin/assignments';

function RequestDetails({
  request,
  refreshedAt,
}: {
  request: ExternalRequestDetail;
  refreshedAt: number;
}) {
  return (
    <>
      <Block
        title="Ход поручения"
        icon="activity"
        iconVariant="primary"
        width="2/3"
        className={styles['overview-block']}
        headerActions={
          <div role="status">
            <Badge tone={runStatusTone(request.status)}>
              {runStatusLabel[request.status] ?? request.status}
            </Badge>
          </div>
        }
      >
        <ExternalRequestTimeline request={request} />
      </Block>
      <Block
        title="Сведения о запросе"
        icon="file-text"
        iconVariant="info"
        width="1/3"
        className={styles['overview-block']}
        fields={[
          {
            key: 'source',
            type: 'text',
            label: 'Источник',
          },
          { key: 'task_id', type: 'text', label: 'ID поручения' },
          { key: 'conversation_id', type: 'text', label: 'ID диалога' },
          { key: 'initiatorLabel', type: 'text', label: 'Инициатор' },
          { key: 'responseMode', type: 'text', label: 'Получение результата' },
          { key: 'created_at', type: 'date', label: 'Принято' },
          request.completed_at
            ? { key: 'completed_at', type: 'date', label: 'Завершено' }
            : { key: 'updated_at', type: 'date', label: 'Обновлено' },
          {
            key: 'duration',
            type: 'text',
            label: request.completed_at ? 'Длительность' : 'Прошло с принятия',
            tooltip: request.completed_at
              ? 'Время от приёма поручения (`created_at`) до его завершения (`completed_at`). Показывает, как долго выполнялось поручение, и используется для оценки производительности агента. Если значение близко к таймауту выполнения, стоит разобрать ход поручения в таймлайне.'
              : 'Время, прошедшее с приёма поручения (`created_at`) до текущего момента; пока поручение не завершено, значение растёт. Если оно приближается к таймауту выполнения, проверьте шаги поручения в таймлайне.',
          },
        ]}
        data={{
          ...request,
          initiatorLabel: request.initiator
            ? Object.values(request.initiator)
                .filter(
                  value =>
                    typeof value === 'string' || typeof value === 'number'
                )
                .join(' · ')
            : undefined,
          responseMode:
            request.response_mode === 'polling'
              ? 'Опрос'
              : request.response_mode === 'callback'
                ? 'Callback'
                : undefined,
          duration: duration(
            request.created_at,
            request.completed_at ?? refreshedAt
          ),
        }}
      />
      {(request.route === 'planner' ||
        Boolean(request.agent_execution_ids?.length)) && (
        <Block title="Исполнение" width="full">
          {request.route === 'planner' && (
            <Link to={`/admin/assignments/${request.run_id}/trace`}>
              Открыть трейс поручения
            </Link>
          )}
          <ul>
            {request.agent_execution_ids?.map(id => (
              <li key={id}>
                <Link to={`/admin/agent-runs/${id}`}>{id}</Link>
              </li>
            ))}
          </ul>
        </Block>
      )}
    </>
  );
}

export default function ExternalRequestPage() {
  const { id = '' } = useParams();
  const { data, dataUpdatedAt, error, isLoading, isFetching, refetch } =
    useQuery({
      queryKey: qk.admin.externalRequest(id),
      queryFn: () => getExternalRequest(id),
      enabled: Boolean(id),
      retry: (count, failure) =>
        count < 1 && (!(failure instanceof ApiError) || failure.status >= 500),
      refetchInterval: query => {
        const request = query.state.data;
        return request &&
          (!request.completed_at ||
            request.timeline.some(
              step =>
                step.delivery_status === 'pending' ||
                step.delivery_status === 'sending'
            ))
          ? 15_000
          : false;
      },
    });
  const isNotFound = error instanceof ApiError && error.status === 404;

  return (
    <EntityPageV2
      title="Поручение"
      subtitle={id}
      mode="view"
      loading={isLoading}
      breadcrumbs={[
        { label: 'Поручения', href: externalRequestsPath },
        { label: 'Поручение' },
      ]}
    >
      <Tab title="Обзор" id="overview" layout="grid">
        {error && (
          <Alert
            className={styles['full-width']}
            variant={isNotFound ? 'neutral' : 'danger'}
            title={
              isNotFound
                ? 'Поручение не найдено'
                : data
                  ? 'Не удалось обновить поручение'
                  : 'Не удалось загрузить поручение'
            }
          >
            {!isNotFound && (
              <Button
                size="sm"
                variant="outline"
                loading={isFetching}
                onClick={() => void refetch()}
              >
                Повторить
              </Button>
            )}
          </Alert>
        )}
        {data && !isNotFound && (
          <RequestDetails request={data} refreshedAt={dataUpdatedAt} />
        )}
      </Tab>
    </EntityPageV2>
  );
}
