import { useEffect, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  factsApi,
  type Fact,
  type FactInput,
  type FactOwner,
} from '@/shared/api/facts';
import { qk } from '@/shared/api/keys';
import Button from '../Button';
import DataTable, { type DataTableColumn } from '../DataTable/DataTable';
import Modal from '../Modal';
import Input from '../Input';
import ConfirmDialog from '../ConfirmDialog';
import { useErrorToast, useSuccessToast } from '../Toast';
import styles from './FactsPanel.module.css';

type FactsPanelMode = 'profile' | 'admin-user' | 'admin-tenant';

const FACT_SOURCE_LABELS: Record<string, string> = {
  user_utterance: 'Из сообщения пользователя',
  tool_result: 'Из результата инструмента',
  manual: 'Добавлен вручную',
  system: 'Системный',
  agent_result: 'Из ответа агента',
};

function formatFactSource(source: string): string {
  const normalized = source.trim().toLocaleLowerCase('en-US');
  return FACT_SOURCE_LABELS[normalized] ?? normalized.replace(/[_-]+/g, ' ');
}

interface FactsPanelProps {
  mode: FactsPanelMode;
  ownerId?: string;
  createRequest?: number;
  hideCreateButton?: boolean;
}

function FactForm({
  initial,
  onSubmit,
  saving,
}: {
  initial?: Fact;
  onSubmit: (data: FactInput) => void;
  saving: boolean;
}) {
  const [subject, setSubject] = useState(initial?.subject ?? '');
  const [value, setValue] = useState(initial?.value ?? '');
  return (
    <div className={styles.form}>
      <label>
        Subject
        <Input
          value={subject}
          maxLength={200}
          onChange={event => setSubject(event.target.value)}
        />
      </label>
      <label>
        Значение
        <Input
          value={value}
          maxLength={500}
          onChange={event => setValue(event.target.value)}
        />
      </label>
      <Button
        disabled={saving || !subject.trim() || !value.trim()}
        onClick={() => onSubmit({ subject, value })}
      >
        {saving ? 'Сохранение...' : 'Сохранить'}
      </Button>
    </div>
  );
}

export function FactsPanel({
  mode,
  ownerId,
  createRequest,
  hideCreateButton = false,
}: FactsPanelProps) {
  const queryClient = useQueryClient();
  const showError = useErrorToast();
  const showSuccess = useSuccessToast();
  const owner: FactOwner = mode === 'admin-tenant' ? 'tenant' : 'user';
  const isProfile = mode === 'profile';
  const queryKey = isProfile
    ? qk.profile.facts()
    : ownerId
      ? owner === 'user'
        ? qk.admin.users.facts(ownerId)
        : qk.admin.tenants.facts(ownerId)
      : qk.admin.all();
  const [editing, setEditing] = useState<Fact | null>(null);
  const [creating, setCreating] = useState(false);
  const [deleting, setDeleting] = useState<Fact | null>(null);
  const [selectedKeys, setSelectedKeys] = useState<Set<string | number>>(
    new Set()
  );
  const [confirmBulkDelete, setConfirmBulkDelete] = useState(false);
  const previousCreateRequest = useRef(createRequest ?? 0);

  useEffect(() => {
    if ((createRequest ?? 0) !== previousCreateRequest.current) {
      previousCreateRequest.current = createRequest ?? 0;
      setCreating(true);
    }
  }, [createRequest]);

  const { data = [], isLoading } = useQuery({
    queryKey,
    queryFn: () =>
      isProfile ? factsApi.listProfile() : factsApi.listAdmin(owner, ownerId!),
    enabled: isProfile || Boolean(ownerId),
  });
  const invalidate = () => queryClient.invalidateQueries({ queryKey });
  const mutation = useMutation({
    mutationFn: (input: FactInput) =>
      editing
        ? isProfile && editing.owner_type === 'tenant' && editing.owner_id
          ? factsApi.updateAdmin('tenant', editing.owner_id, editing.id, input)
          : isProfile
            ? factsApi.updateProfile(editing.id, input)
            : factsApi.updateAdmin(owner, ownerId!, editing.id, input)
        : isProfile
          ? factsApi.createProfile(input)
          : factsApi.createAdmin(owner, ownerId!, input),
    onSuccess: () => {
      invalidate();
      setEditing(null);
      setCreating(false);
      showSuccess(editing ? 'Факт обновлён' : 'Факт добавлен');
    },
    onError: (error: Error) =>
      showError(error.message || 'Не удалось сохранить факт'),
  });
  const deleteMutation = useMutation({
    mutationFn: async (fact: Fact): Promise<void> => {
      if (isProfile && fact.owner_type === 'tenant' && fact.owner_id) {
        await factsApi.deleteAdmin('tenant', fact.owner_id, fact.id);
      } else if (isProfile) {
        await factsApi.deleteProfile([fact.id]);
      } else {
        await factsApi.deleteAdmin(owner, ownerId!, fact.id);
      }
    },
    onSuccess: () => {
      invalidate();
      setDeleting(null);
      showSuccess('Факт удалён');
    },
    onError: (error: Error) =>
      showError(error.message || 'Не удалось удалить факт'),
  });
  const selectedFacts = data.filter(
    fact => selectedKeys.has(fact.id) && fact.can_edit !== false
  );
  const deleteManyMutation = useMutation({
    mutationFn: async () => {
      const ids = (facts: Fact[]) => facts.map(fact => fact.id);
      if (isProfile) {
        const personal = selectedFacts.filter(
          fact => fact.owner_type !== 'tenant'
        );
        const tenantGroups = new Map<string, Fact[]>();
        selectedFacts
          .filter(fact => fact.owner_type === 'tenant' && fact.owner_id)
          .forEach(fact => {
            const group = tenantGroups.get(fact.owner_id!) ?? [];
            group.push(fact);
            tenantGroups.set(fact.owner_id!, group);
          });
        await Promise.all([
          ...(personal.length ? [factsApi.deleteProfile(ids(personal))] : []),
          ...[...tenantGroups].map(([tenantId, facts]) =>
            factsApi.deleteAdminMany('tenant', tenantId, ids(facts))
          ),
        ]);
      } else {
        await factsApi.deleteAdminMany(owner, ownerId!, ids(selectedFacts));
      }
    },
    onSuccess: () => {
      invalidate();
      setSelectedKeys(new Set());
      setConfirmBulkDelete(false);
      showSuccess(`Удалено фактов: ${selectedFacts.length}`);
    },
    onError: (error: Error) =>
      showError(error.message || 'Не удалось удалить выбранные факты'),
  });
  const columns: DataTableColumn<Fact>[] = [
    {
      key: 'subject',
      label: 'СУБЪЕКТ',
      render: fact => <code>{fact.subject}</code>,
    },
    {
      key: 'value',
      label: 'ЗНАЧЕНИЕ',
      render: fact => <span className={styles.value}>{fact.value}</span>,
    },
    {
      key: 'source',
      label: 'ИСТОЧНИК',
      render: fact => formatFactSource(fact.source),
    },
    { key: 'scope', label: 'ОБЛАСТЬ' },
    {
      key: 'observed_at',
      label: 'ОБНОВЛЕНО',
      render: fact => new Date(fact.observed_at).toLocaleDateString('ru-RU'),
    },
    {
      key: 'actions',
      label: 'ДЕЙСТВИЯ',
      render: fact =>
        fact.can_edit === false ? (
          <span className={styles.value}>Только просмотр</span>
        ) : (
          <div className={styles.actions}>
            <Button
              size="sm"
              variant="outline"
              onClick={() => setEditing(fact)}
            >
              Изменить
            </Button>
            <Button
              size="sm"
              variant="danger"
              onClick={() => setDeleting(fact)}
            >
              Удалить
            </Button>
          </div>
        ),
    },
  ];
  return (
    <div className={styles.container}>
      <div className={styles.header}>
        <p>
          {isProfile
            ? 'Личные и доступные факты памяти'
            : 'Подтверждённые факты памяти'}
        </p>
        {!hideCreateButton && (
          <Button onClick={() => setCreating(true)}>Добавить факт</Button>
        )}
      </div>
      {isProfile && (
        <p className={styles.tableHint}>
          Таблицу можно прокручивать по горизонтали, чтобы увидеть все поля.
        </p>
      )}
      <DataTable
        columns={columns}
        data={data}
        keyField="id"
        loading={isLoading}
        emptyText="Факты пока отсутствуют"
        selectable
        selectedKeys={selectedKeys}
        onSelectionChange={setSelectedKeys}
        bulkActions={
          <Button
            size="sm"
            variant="danger"
            disabled={!selectedFacts.length || deleteManyMutation.isPending}
            onClick={() => setConfirmBulkDelete(true)}
          >
            Удалить выбранные
          </Button>
        }
      />
      <Modal
        open={creating || Boolean(editing)}
        title={editing ? 'Изменить факт' : 'Добавить факт'}
        onClose={() => {
          setCreating(false);
          setEditing(null);
        }}
      >
        <FactForm
          initial={editing ?? undefined}
          onSubmit={input => mutation.mutate(input)}
          saving={mutation.isPending}
        />
      </Modal>
      <ConfirmDialog
        open={Boolean(deleting)}
        title="Удалить факт?"
        message={deleting?.subject ?? ''}
        confirmLabel="Удалить"
        cancelLabel="Отмена"
        variant="danger"
        onCancel={() => setDeleting(null)}
        onConfirm={() => deleting && deleteMutation.mutate(deleting)}
      />
      <ConfirmDialog
        open={confirmBulkDelete}
        title={`Удалить факты (${selectedFacts.length})?`}
        message="Выбранные факты будут мягко удалены и перестанут участвовать в памяти."
        confirmLabel="Удалить выбранные"
        cancelLabel="Отмена"
        variant="danger"
        confirmLoading={deleteManyMutation.isPending}
        onCancel={() => setConfirmBulkDelete(false)}
        onConfirm={() => deleteManyMutation.mutate()}
      />
    </div>
  );
}
