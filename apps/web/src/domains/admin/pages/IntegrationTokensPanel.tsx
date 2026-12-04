import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import {
  assignmentIntegrationsApi,
  type IntegrationToken,
  type IntegrationTokenCreate,
} from '@/shared/api/assignmentIntegrations';
import { qk } from '@/shared/api/keys';
import {
  Badge,
  Button,
  ConfirmDialog,
  DataTable,
  FormModal,
  Input,
  Modal,
  Textarea,
  type DataTableColumn,
} from '@/shared/ui';
import { Block, type FieldConfig } from '@/shared/ui/GridLayout';
import { useErrorToast, useSuccessToast } from '@/shared/ui/Toast';

const metadataFields = [
  {
    key: 'integration_name',
    label: 'Имя интеграции',
    control: Input,
    maxLength: 255,
  },
  { key: 'description', label: 'Описание', control: Textarea, maxLength: 4000 },
  {
    key: 'requested_by',
    label: 'Кто запросил',
    control: Input,
    maxLength: 255,
  },
];

const fields: FieldConfig[] = [
  ...metadataFields.map(
    ({ key, label, control: Control, maxLength }): FieldConfig => ({
      key,
      label,
      type: 'custom',
      required: true,
      render: (value: string, _, onChange) => (
        <Control
          aria-label={label}
          value={value}
          maxLength={maxLength}
          required
          onChange={event => onChange(event.target.value)}
        />
      ),
    })
  ),
  {
    key: 'days',
    type: 'custom',
    label: 'Срок действия (дней)',
    tooltip:
      'Через сколько дней после выпуска токен перестанет приниматься (`expires_at`). Пустое значение — бессрочный токен. Короткий срок ограничивает ущерб при утечке, но требует регулярной ротации. Рекомендуется 90–365 дней.',
    render: (value: string, _editable, onChange) => (
      <Input
        type="number"
        aria-label="Срок действия (дней)"
        placeholder="Без срока"
        min={1}
        max={3650}
        value={value}
        onChange={event => onChange(event.target.value)}
      />
    ),
  },
];

const date = (value: string | null) =>
  value ? new Date(value).toLocaleString('ru-RU') : '—';

export function IntegrationTokensPanel({
  issuing,
  onClose,
}: {
  issuing: boolean;
  onClose: () => void;
}) {
  const [form, setForm] = useState({
    integration_name: '',
    description: '',
    requested_by: '',
    days: '',
  });
  const [secret, setSecret] = useState('');
  const [toRevoke, setToRevoke] = useState<IntegrationToken | null>(null);
  const queryClient = useQueryClient();
  const showError = useErrorToast();
  const showSuccess = useSuccessToast();
  const queryKey = qk.assignmentIntegrations.tokens;
  const {
    data: tokens = [],
    isLoading,
    isError,
  } = useQuery({
    queryKey,
    queryFn: assignmentIntegrationsApi.tokens,
  });
  const subjects = useQuery({
    queryKey: qk.assignmentIntegrations.subjects,
    queryFn: assignmentIntegrationsApi.subjects,
  });
  const subjectById = new Map(
    subjects.data?.map(subject => [subject.id, subject])
  );
  const refresh = () => queryClient.invalidateQueries({ queryKey });
  const issue = useMutation({
    mutationFn: (data: IntegrationTokenCreate) =>
      assignmentIntegrationsApi.issue(data),
    onSuccess: value => {
      setSecret(value.token);
      setForm({
        integration_name: '',
        description: '',
        requested_by: '',
        days: '',
      });
      onClose();
      void refresh();
      void queryClient.invalidateQueries({
        queryKey: qk.assignmentIntegrations.subjects,
      });
    },
    onError: () => showError('Не удалось выпустить токен'),
  });
  const revoke = useMutation({
    mutationFn: (tokenId: string) => assignmentIntegrationsApi.revoke(tokenId),
    onSuccess: () => {
      setToRevoke(null);
      void refresh();
    },
    onError: () => showError('Не удалось отозвать токен'),
  });
  const days = String(form.days ?? '').trim() === '' ? null : Number(form.days);
  const valid =
    Boolean(
      form.integration_name.trim() &&
        form.description.trim() &&
        form.requested_by.trim()
    ) &&
    (days === null || (Number.isInteger(days) && days >= 1 && days <= 3650));
  const columns: DataTableColumn<IntegrationToken>[] = [
    {
      key: 'integration_id',
      label: 'Интеграция',
      render: row => subjectById.get(row.integration_id)?.name,
    },
    {
      key: 'assignments',
      label: 'Поручения',
      render: row => (
        <a
          href={`/admin/assignments?integration=${encodeURIComponent(row.integration_id)}`}
        >
          Открыть
        </a>
      ),
    },
    {
      key: 'source',
      label: 'Ключ callback',
      render: row => <code>{subjectById.get(row.integration_id)?.source}</code>,
    },
    { key: 'description', label: 'Описание' },
    { key: 'requested_by', label: 'Кто запросил' },
    {
      key: 'token_prefix',
      label: 'Токен',
      render: row => <code>{row.token_prefix}…</code>,
    },
    {
      key: 'is_active',
      label: 'Статус',
      render: row => {
        if (!row.is_active) return <Badge tone="neutral">Отозван</Badge>;
        if (row.expires_at && Date.parse(row.expires_at) <= Date.now())
          return <Badge tone="warn">Истёк</Badge>;
        return <Badge tone="success">Действует</Badge>;
      },
    },
    { key: 'created_at', label: 'Создан', render: row => date(row.created_at) },
    {
      key: 'expires_at',
      label: 'Действует до',
      render: row => date(row.expires_at),
    },
    {
      key: 'last_used_at',
      label: 'Использован',
      render: row => date(row.last_used_at),
    },
    {
      key: 'actions',
      label: '',
      render: row =>
        row.is_active && (
          <Button variant="danger" onClick={() => setToRevoke(row)}>
            Отозвать
          </Button>
        ),
    },
  ];

  return (
    <>
      {isError && <p role="alert">Не удалось загрузить токены.</p>}
      <DataTable
        columns={columns}
        data={tokens}
        keyField="id"
        loading={isLoading}
        emptyText="Токены ещё не выданы."
      />
      <FormModal
        open={issuing}
        title="Выпустить токен"
        size="md"
        onClose={() => {
          if (!issue.isPending) onClose();
        }}
        onSubmit={() => {
          if (valid)
            issue.mutate({
              integration_name: form.integration_name.trim(),
              description: form.description.trim(),
              requested_by: form.requested_by.trim(),
              expires_days: days,
            });
        }}
        saving={issue.isPending}
        submitDisabled={!valid}
        submitLabel="Выпустить"
      >
        <Block
          title="Параметры токена"
          width="full"
          fields={fields}
          data={form}
          editable
          onChange={(key, value) =>
            setForm(previous => ({ ...previous, [key]: value }))
          }
        />
      </FormModal>
      <Modal
        open={Boolean(secret)}
        title="Токен выпущен"
        onClose={() => setSecret('')}
        footer={<Button onClick={() => setSecret('')}>Готово</Button>}
      >
        <p>Скопируйте токен сейчас. Он отображается только один раз.</p>
        <Input aria-label="Токен авторизации" value={secret} readOnly />
        <Button
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(secret);
              showSuccess('Токен скопирован');
            } catch {
              showError('Не удалось скопировать токен');
            }
          }}
        >
          Скопировать
        </Button>
      </Modal>
      <ConfirmDialog
        open={Boolean(toRevoke)}
        title="Отозвать токен?"
        message={`Запросы с токеном «${toRevoke ? (subjectById.get(toRevoke.integration_id)?.name ?? '') : ''}» будут отклонены.`}
        confirmLabel="Отозвать"
        cancelLabel="Отмена"
        variant="danger"
        onConfirm={() => {
          if (toRevoke && !revoke.isPending) revoke.mutate(toRevoke.id);
        }}
        onCancel={() => setToRevoke(null)}
      />
    </>
  );
}
