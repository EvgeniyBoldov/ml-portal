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
import {
  duration,
  ExternalRequestTimeline,
  Timestamp,
} from './ExternalRequestTimeline';

const externalRequestsPath = '/admin/assignments';

function RequestDetails({
  request,
  refreshedAt,
}: {
  request: ExternalRequestDetail;
  refreshedAt: number;
}) {
  const recipient =
    request.route === 'agent'
      ? request.agent_name || request.agent_slug || 'Агент'
      : 'Почемучка';
  const initiator = [
    request.initiator?.name,
    request.initiator?.ad_login,
    request.initiator?.mail,
  ].find(value => typeof value === 'string' && value.trim());
  const integration =
    request.source === 'A2A' || request.source.startsWith('user:')
      ? undefined
      : request.source;
  const sender = [
    ...new Set(
      [
        integration,
        initiator ??
          (request.user_name.startsWith('@integration:')
            ? undefined
            : request.user_name),
      ].filter(Boolean)
    ),
  ].join(' · ');

  const agentExecutionId = request.agent_execution_ids?.[0];
  const tracePath =
    request.route === 'planner'
      ? `/admin/assignments/${request.run_id}/trace`
      : agentExecutionId
        ? `/admin/agent-runs/${agentExecutionId}`
        : undefined;

  return (
    <Block
      title="Ход поручения"
      icon="activity"
      iconVariant="primary"
      width="full"
      headerActions={
        <div className={styles['timeline-actions']}>
          {tracePath && <Link to={tracePath}>Полный трейс</Link>}
          <div role="status">
            <Badge tone={runStatusTone(request.status)}>
              {runStatusLabel[request.status] ?? request.status}
            </Badge>
          </div>
        </div>
      }
    >
      <div className={styles['request-overview']}>
        <div className={styles['request-heading']}>
          <div
            className={styles['assignment-route']}
            aria-label="Отправитель и получатель"
          >
            {sender && (
              <>
                <span>{sender}</span>
                <span aria-hidden="true">→</span>
              </>
            )}
            <strong>{recipient}</strong>
          </div>
          <Badge tone="neutral" size="sm">
            {request.route === 'agent' ? 'Прямой запуск' : 'Durable'}
          </Badge>
          <span
            className={styles['step-time']}
            title={
              request.completed_at
                ? 'Время от приёма до завершения'
                : 'Прошло с принятия'
            }
          >
            {duration(request.created_at, request.completed_at ?? refreshedAt)}
          </span>
        </div>
        <details className={styles['request-details']}>
          <summary>Детали запроса</summary>
          <dl className={styles['request-metadata']}>
            {request.task_id && (
              <div>
                <dt>ID поручения</dt>
                <dd>{request.task_id}</dd>
              </div>
            )}
            {request.conversation_id && (
              <div>
                <dt>ID диалога</dt>
                <dd>{request.conversation_id}</dd>
              </div>
            )}
            {request.response_mode && (
              <div>
                <dt>Получение результата</dt>
                <dd>
                  {request.response_mode === 'polling' ? 'Опрос' : 'Callback'}
                </dd>
              </div>
            )}
            <div>
              <dt>{request.completed_at ? 'Завершено' : 'Обновлено'}</dt>
              <dd>
                <Timestamp value={request.completed_at ?? request.updated_at} />
              </dd>
            </div>
          </dl>
        </details>
      </div>
      <ExternalRequestTimeline request={request} />
    </Block>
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
