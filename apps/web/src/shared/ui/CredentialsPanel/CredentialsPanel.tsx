/**
 * CredentialsPanel - панель управления credentials.
 *
 * Только список credential с DataTable.
 * Создание/редактирование - на отдельной странице CredentialPage.
 *
 * mode:
 * - platform: platform-level креды
 * - user: user/tenant креды с переключателем
 */
import { useEffect, useRef, useState, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  credentialsApi,
  type Credential,
  type CredentialInstance,
} from '@/shared/api/credentials';
import {
  toolInstancesApi,
  type ToolInstance,
} from '@/shared/api/toolInstances';
import { qk } from '@/shared/api/keys';
import Button from '../Button';
import Badge from '../Badge';
import DataTable, { type DataTableColumn } from '../DataTable/DataTable';
import ConfirmDialog from '../ConfirmDialog';
import Modal from '../Modal';
import Input from '../Input';
import { Select } from '../Select';
import { useErrorToast, useSuccessToast } from '../Toast';
import styles from './CredentialsPanel.module.css';

type CredentialsPanelMode =
  | 'platform'
  | 'user'
  | 'tenant-admin'
  | 'readonly-owner';

export interface CredentialsPanelProps {
  mode: CredentialsPanelMode;
  userId?: string;
  tenantId?: string;
  ownerUserId?: string;
  ownerTenantId?: string;
  title?: string;
  description?: string;
  createRequest?: number;
  hideCreateButton?: boolean;
}

const AUTH_TYPE_LABELS: Record<string, string> = {
  token: 'API-токен',
  bearer: 'Bearer-токен',
  basic: 'Логин и пароль',
  api_key: 'API-ключ в заголовке',
  litellm_api_key: 'Ключ LiteLLM',
  oauth: 'OAuth 2.0',
};

const PAYLOAD_FIELD_LABELS: Record<string, string> = {
  token: 'Токен',
  username: 'Имя пользователя',
  password: 'Пароль',
  api_key: 'API-ключ',
  client_id: 'ID клиента',
  client_secret: 'Секрет клиента',
};

export function CredentialsPanel({
  mode,
  userId,
  tenantId,
  ownerUserId,
  ownerTenantId,
  title,
  description,
  createRequest,
  hideCreateButton = false,
}: CredentialsPanelProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const showError = useErrorToast();
  const showSuccess = useSuccessToast();

  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [selectedInstanceId, setSelectedInstanceId] = useState('');
  const [authType, setAuthType] = useState('token');
  const [payload, setPayload] = useState<Record<string, string>>({ token: '' });
  const previousCreateRequest = useRef(createRequest ?? 0);

  // ─── Queries ───────────────────────────────────────────────────────

  const listParams = useMemo(() => {
    if (mode === 'platform') {
      return { owner_platform: true };
    }
    if (mode === 'readonly-owner') return {};
    if (mode === 'tenant-admin' && tenantId) {
      return { owner_tenant_id: tenantId };
    }
    if (userId) {
      return { owner_user_id: userId };
    }
    return {};
  }, [mode, userId, tenantId]);

  const {
    data: credentials = [],
    isLoading,
    isError,
    refetch,
  } = useQuery({
    queryKey:
      mode === 'readonly-owner'
        ? qk.credentials.list({
            owner_user_id: ownerUserId,
            owner_tenant_id: ownerTenantId,
            summary: true,
          })
        : mode === 'user' || mode === 'tenant-admin'
          ? qk.profile.credentials(mode === 'tenant-admin' ? 'tenant' : 'user')
          : qk.credentials.list(listParams),
    queryFn: () =>
      mode === 'readonly-owner'
        ? credentialsApi.listSummary({
            owner_user_id: ownerUserId,
            owner_tenant_id: ownerTenantId,
          })
        : mode === 'user' || mode === 'tenant-admin'
          ? credentialsApi.listProfile(
              mode === 'tenant-admin' ? 'tenant' : 'user'
            )
          : credentialsApi.list(listParams),
    enabled: mode !== 'readonly-owner' || Boolean(ownerUserId || ownerTenantId),
  });

  const { data: allInstances = [] } = useQuery({
    queryKey:
      mode === 'user' || mode === 'tenant-admin'
        ? qk.profile.credentialInstances()
        : qk.toolInstances.list(),
    queryFn: (): Promise<ToolInstance[] | CredentialInstance[]> =>
      mode === 'user' || mode === 'tenant-admin'
        ? credentialsApi.listProfileInstances()
        : toolInstancesApi.list(),
  });

  // ─── Helpers ───────────────────────────────────────────────────────

  const instanceMap = useMemo(() => {
    const map = new Map<string, ToolInstance>();
    allInstances.forEach(i => map.set(i.id, i as ToolInstance));
    return map;
  }, [allInstances]);

  const instanceOptions = useMemo(
    () => allInstances.map(i => ({ value: i.id, label: i.name })),
    [allInstances]
  );

  const payloadFields: Record<string, string[]> = {
    token: ['token'],
    bearer: ['token'],
    basic: ['username', 'password'],
    api_key: ['api_key'],
    litellm_api_key: ['api_key'],
    oauth: ['client_id', 'client_secret'],
  };

  const openCreate = () => {
    setSelectedInstanceId(instanceOptions[0]?.value ?? '');
    setAuthType('token');
    setPayload({ token: '' });
    setCreateOpen(true);
  };

  useEffect(() => {
    if ((createRequest ?? 0) !== previousCreateRequest.current) {
      previousCreateRequest.current = createRequest ?? 0;
      openCreate();
    }
    // The request is an event counter; openCreate uses the current instance options.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [createRequest]);

  const createMutation = useMutation({
    mutationFn: () =>
      credentialsApi.createProfile({
        instance_id: selectedInstanceId,
        auth_type: authType,
        payload,
        level: mode === 'tenant-admin' ? 'tenant' : 'user',
      }),
    onSuccess: () => {
      showSuccess('Учётные данные добавлены');
      queryClient.invalidateQueries({
        queryKey: qk.profile.credentials(
          mode === 'tenant-admin' ? 'tenant' : 'user'
        ),
      });
      setCreateOpen(false);
    },
    onError: () => showError('Не удалось добавить учётные данные'),
  });

  // ─── Mutations ─────────────────────────────────────────────────────

  const deleteMutation = useMutation({
    mutationFn: (id: string) =>
      mode === 'user' || mode === 'tenant-admin'
        ? credentialsApi.deleteProfile(
            id,
            mode === 'tenant-admin' ? 'tenant' : 'user'
          )
        : credentialsApi.delete(id),
    onSuccess: () => {
      showSuccess('Учётные данные удалены');
      queryClient.invalidateQueries({ queryKey: qk.credentials.all() });
      if (mode === 'user' || mode === 'tenant-admin') {
        queryClient.invalidateQueries({
          queryKey: qk.profile.credentials(
            mode === 'tenant-admin' ? 'tenant' : 'user'
          ),
        });
      }
      setConfirmDeleteId(null);
    },
    onError: () => {
      showError('Не удалось удалить учётные данные');
    },
  });

  // ─── Table columns ────────────────────────────────────────────────

  const columns: DataTableColumn<Credential>[] = useMemo(
    () => [
      {
        key: 'instance_id',
        label: 'ИНСТАНС',
        render: (c: Credential) => {
          const inst = instanceMap.get(c.instance_id);
          return (
            <span style={{ fontWeight: 500 }}>
              {inst?.name || c.instance_id.slice(0, 8) + '...'}
            </span>
          );
        },
      },
      {
        key: 'auth_type',
        label: 'ТИП',
        render: (c: Credential) => (
          <Badge tone="neutral" size="small">
            {AUTH_TYPE_LABELS[c.auth_type] || c.auth_type}
          </Badge>
        ),
      },
      {
        key: 'is_active',
        label: 'СТАТУС',
        render: (c: Credential) => (
          <Badge tone={c.is_active ? 'success' : 'warn'} size="small">
            {c.is_active ? 'Активен' : 'Отключен'}
          </Badge>
        ),
      },
      {
        key: 'created_at',
        label: 'СОЗДАН',
        render: (c: Credential) =>
          new Date(c.created_at).toLocaleDateString('ru-RU'),
      },
      {
        key: 'actions',
        label: 'ДЕЙСТВИЯ',
        render: (c: Credential) =>
          mode === 'platform' || mode === 'readonly-owner' ? null : (
            <div style={{ display: 'flex', gap: '0.5rem' }}>
              <Button
                variant="danger"
                size="sm"
                onClick={() => setConfirmDeleteId(c.id)}
              >
                Удалить
              </Button>
            </div>
          ),
      },
    ],
    [instanceMap, navigate, mode]
  );

  const credentialCount = !isLoading && !isError ? credentials.length : null;
  const emptyState = isError ? (
    <div className={styles.emptyState} role="alert">
      <strong>Не удалось загрузить учётные данные</strong>
      <span>Попробуйте обновить список.</span>
      <Button variant="outline" onClick={() => void refetch()}>
        Повторить
      </Button>
    </div>
  ) : (
    <div className={styles.emptyState}>
      <strong>Учётные данные ещё не добавлены</strong>
      <span>Добавьте их, чтобы подключаться к доступным инструментам.</span>
    </div>
  );

  return (
    <div className={styles.container}>
      {title && (
        <div className={styles.panelHeader}>
          <div className={styles.panelIntro}>
            <div className={styles.panelTitleRow}>
              <h2 className={styles.panelTitle}>{title}</h2>
              {credentialCount !== null && (
                <span
                  className={styles.countBadge}
                  aria-label={`Учётных данных: ${credentialCount}`}
                >
                  {credentialCount}
                </span>
              )}
            </div>
            {description && (
              <p className={styles.panelDescription}>{description}</p>
            )}
          </div>
          {(mode === 'user' || mode === 'tenant-admin') &&
            !hideCreateButton && (
              <Button onClick={openCreate} disabled={!instanceOptions.length}>
                Добавить учётные данные
              </Button>
            )}
        </div>
      )}

      {/* Table */}
      {isLoading ? (
        <div className={styles.loading}>Загрузка учётных данных…</div>
      ) : isError || credentials.length === 0 ? (
        emptyState
      ) : (
        <>
          {(mode === 'user' || mode === 'tenant-admin') && (
            <p className={styles.tableHint} role="note">
              Таблицу можно прокрутить по горизонтали: справа находятся дата
              создания и действия.
            </p>
          )}
          <DataTable<Credential>
            columns={columns}
            data={credentials}
            keyField="id"
            emptyText="Учётные данные не найдены"
            onRowClick={
              mode === 'readonly-owner' || mode === 'user'
                ? undefined
                : (cred: Credential) =>
                    navigate(`/admin/credentials/${cred.id}`)
            }
          />
        </>
      )}

      {(mode === 'user' || mode === 'tenant-admin') &&
        !title &&
        !hideCreateButton && (
          <Button onClick={openCreate} disabled={!instanceOptions.length}>
            Добавить учётные данные
          </Button>
        )}

      <Modal
        open={createOpen}
        title="Добавить учётные данные"
        onClose={() => setCreateOpen(false)}
        footer={
          <div className={styles.formActions}>
            <Button variant="ghost" onClick={() => setCreateOpen(false)}>
              Отмена
            </Button>
            <Button
              onClick={() => createMutation.mutate()}
              disabled={
                !selectedInstanceId ||
                Object.values(payload).some(value => !value.trim())
              }
              loading={createMutation.isPending}
            >
              Сохранить
            </Button>
          </div>
        }
      >
        <div className={styles.createForm}>
          <label className={styles.formGroup}>
            <span className={styles.formLabel}>Источник данных</span>
            <Select
              options={instanceOptions}
              value={selectedInstanceId}
              onChange={setSelectedInstanceId}
              placeholder="Выберите источник"
            />
          </label>
          <label className={styles.formGroup}>
            <span className={styles.formLabel}>Тип авторизации</span>
            <Select
              options={Object.entries(AUTH_TYPE_LABELS).map(
                ([value, label]) => ({ value, label })
              )}
              value={authType}
              onChange={value => {
                setAuthType(value);
                setPayload(
                  Object.fromEntries(
                    (payloadFields[value] ?? []).map(key => [key, ''])
                  )
                );
              }}
            />
          </label>
          {(payloadFields[authType] ?? []).map(key => (
            <label className={styles.formGroup} key={key}>
              <span className={styles.formLabel}>
                {PAYLOAD_FIELD_LABELS[key] ?? key}
              </span>
              <Input
                type={
                  key.includes('password') ||
                  key.includes('secret') ||
                  key.includes('token') ||
                  key.includes('key')
                    ? 'password'
                    : 'text'
                }
                value={payload[key] ?? ''}
                onChange={event =>
                  setPayload(current => ({
                    ...current,
                    [key]: event.target.value,
                  }))
                }
              />
            </label>
          ))}
        </div>
      </Modal>

      {/* Delete Confirmation */}
      <ConfirmDialog
        open={!!confirmDeleteId}
        title="Удалить учётные данные?"
        message="Удалённые учётные данные больше не будут использоваться. Это действие нельзя отменить."
        confirmLabel="Удалить"
        cancelLabel="Отмена"
        variant="danger"
        onConfirm={() => {
          if (confirmDeleteId) deleteMutation.mutate(confirmDeleteId);
        }}
        onCancel={() => setConfirmDeleteId(null)}
      />
    </div>
  );
}
