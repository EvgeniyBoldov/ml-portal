import { useEffect, useMemo, useState } from 'react';
import ConfirmDialog from './ConfirmDialog';
import styles from './LifecycleDeleteDialog.module.css';
import {
  lifecycleApi,
  type DependencyEntity,
  type DependencyEntry,
  type LifecycleKind,
  type LifecycleReportResponse,
} from '@/shared/api/lifecycle';
import { ApiError } from '@/shared/api/errors';

type LifecycleAction = 'delete' | 'restore';

type Props = {
  open: boolean;
  action?: LifecycleAction;
  kind: LifecycleKind;
  entityId: string;
  entityLabel: string;
  isPlatformDefault?: boolean;
  onCancel: () => void;
  onSuccess: (report: LifecycleReportResponse) => void;
};

const GROUP_ORDER: Array<DependencyEntry['will_be']> = [
  'cascade_deprecated',
  'cascade_deleted',
  'migrated',
  'set_null',
  'already_deprecated',
  'blocker',
];

const GROUP_TITLE: Record<string, string> = {
  cascade_deprecated: 'Будет помечено на удаление',
  cascade_deleted: 'Будет удалено',
  migrated: 'Будет перенесено',
  set_null: 'Будет отвязано',
  already_deprecated: 'Уже помечено',
  blocker: 'Блокирует удаление',
};

const RESTORE_GROUP_TITLE: Record<string, string> = {
  cascade_deprecated: 'Будет восстановлено',
  cascade_deleted: 'Будет восстановлено',
  migrated: 'Будет возвращено',
  set_null: 'Будет привязано',
  already_deprecated: 'Уже восстановлено',
  blocker: 'Блокирует восстановление',
};

const RESOURCE_TITLE: Record<string, string> = {
  users: 'Пользователи',
  tenants: 'Рабочие группы',
  collections: 'Коллекции',
  chats: 'Чаты',
  sandbox_sessions: 'Sandbox-сессии',
  rbac_rules: 'RBAC-правила',
  tenant_bindings: 'Привязки к рабочим группам',
  admin_guard: 'Ограничения',
  memory_claims: 'Утверждения памяти',
  memory_scopes: 'Скоупы памяти',
  memory_items: 'Факты памяти',
  memory_candidates: 'Кандидаты памяти',
  document_scope_hints: 'Подсказки скоупа у документов',
};

function resourceLabel(type: string): string {
  return RESOURCE_TITLE[type] ?? type.replace(/_/g, ' ');
}

function groupAckLabel(groupType: string): string {
  if (groupType === 'cascade_deprecated')
    return 'Подтверждаю каскадную пометку на удаление';
  if (groupType === 'cascade_deleted') return 'Подтверждаю каскадное удаление';
  if (groupType === 'migrated') return 'Подтверждаю перенос зависимостей';
  if (groupType === 'set_null') return 'Подтверждаю отвязку зависимостей';
  if (groupType === 'already_deprecated') return 'Подтверждаю текущий статус';
  return 'Подтверждаю';
}

type TreeNode = {
  id: string;
  title: string;
  count?: number;
  entities?: DependencyEntity[];
  children?: TreeNode[];
};

function AccordionTree({
  nodes,
  level = 0,
}: {
  nodes: TreeNode[];
  level?: number;
}) {
  if (!nodes.length) return null;
  return (
    <>
      {nodes.map(node => {
        const hasChildren = Boolean(
          (node.children && node.children.length) ||
            (node.entities && node.entities.length)
        );
        if (!hasChildren) return null;
        return (
          <details
            key={node.id}
            className={level === 0 ? styles.accordion : styles.nestedAccordion}
          >
            <summary
              className={
                level === 0
                  ? styles.accordionSummary
                  : styles.nestedAccordionSummary
              }
            >
              <span>{node.title}</span>
              <span>
                {node.count ??
                  (node.entities?.length || node.children?.length || 0)}
              </span>
            </summary>
            <div className={styles.entityList}>
              {node.entities?.map(entity => (
                <a
                  key={entity.uuid}
                  className={styles.entityLink}
                  href={entity.url || '#'}
                  onClick={e => {
                    if (!entity.url) e.preventDefault();
                  }}
                  title={entity.uuid}
                >
                  {entity.name}
                </a>
              ))}
              {node.children && (
                <AccordionTree nodes={node.children} level={level + 1} />
              )}
            </div>
          </details>
        );
      })}
    </>
  );
}

function buildGroupTree(entries: DependencyEntry[]): TreeNode[] {
  const byResource = new Map<
    string,
    { count: number; entities: DependencyEntity[] }
  >();
  for (const entry of entries) {
    // Skip technical join tables
    if (entry.resource_type === 'tenant_bindings') continue;
    const curr = byResource.get(entry.resource_type) ?? {
      count: 0,
      entities: [],
    };
    curr.count += entry.count || 0;
    curr.entities.push(...(entry.entities ?? []));
    byResource.set(entry.resource_type, curr);
  }
  return Array.from(byResource.entries())
    .filter(([, data]) => data.count > 0)
    .map(([resourceType, data]) => ({
      id: `resource-${resourceType}`,
      title: resourceLabel(resourceType),
      count: data.count,
      entities: data.entities,
    }));
}

export default function LifecycleDeleteDialog({
  open,
  action = 'delete',
  kind,
  entityId,
  entityLabel,
  isPlatformDefault = false,
  onCancel,
  onSuccess,
}: Props) {
  const [deleteNow, setDeleteNow] = useState(false);
  const [retentionDays, setRetentionDays] = useState<number>(14);
  const [deps, setDeps] = useState<DependencyEntry[]>([]);
  const [deleteDependents, setDeleteDependents] = useState(false);
  const [loadingDeps, setLoadingDeps] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [ack, setAck] = useState<Record<string, boolean>>({});

  useEffect(() => {
    if (!open) return;
    setError('');
    setAck({});
    setDeleteNow(kind === 'memory_scope');
    setRetentionDays(14);
    setDeleteDependents(kind === 'memory_scope');
  }, [open, kind]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoadingDeps(true);
    lifecycleApi
      .getDependencies(kind, entityId, {
        mode: action === 'restore' ? 'soft' : deleteNow ? 'hard' : 'soft',
        cascade: action === 'restore' ? true : deleteDependents,
        fullEntities: true,
      })
      .then(res => {
        if (!cancelled) setDeps(res.dependencies || []);
      })
      .catch(e => {
        if (!cancelled)
          setError(
            e instanceof Error ? e.message : 'Не удалось загрузить зависимости'
          );
      })
      .finally(() => {
        if (!cancelled) setLoadingDeps(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, action, kind, entityId, deleteDependents, deleteNow]);

  const renderGroups = useMemo(() => {
    // Filter out technical join tables that shouldn't be shown in UI
    const visibleDeps = deps.filter(d => d.resource_type !== 'tenant_bindings');
    const byType = new Map<DependencyEntry['will_be'], DependencyEntry[]>();
    visibleDeps.forEach(item => {
      // Skip technical join tables from processing
      if (item.resource_type === 'tenant_bindings') return;
      const arr = byType.get(item.will_be) ?? [];
      arr.push(item);
      byType.set(item.will_be, arr);
    });
    return GROUP_ORDER.map(groupType => {
      const entries = byType.get(groupType) ?? [];
      // Filter out any remaining tenant_bindings just in case
      const filteredEntries = entries.filter(
        e => e.resource_type !== 'tenant_bindings'
      );
      const total = filteredEntries.reduce(
        (acc, i) => acc + Number(i.count || 0),
        0
      );
      return { groupType, entries: filteredEntries, total };
    }).filter(g => g.entries.length > 0 && g.total > 0);
  }, [deps]);

  const requiresAckKeys = useMemo(() => {
    if (action === 'restore') return [];
    return renderGroups
      .filter(g => g.groupType !== 'blocker')
      .map(g => g.groupType);
  }, [renderGroups]);

  const hasBlockers = useMemo(
    () => renderGroups.some(g => g.groupType === 'blocker' && g.total > 0),
    [renderGroups]
  );

  const hasAllAcks = useMemo(
    () => requiresAckKeys.every(k => ack[k] === true),
    [requiresAckKeys, ack]
  );

  const confirmLabel =
    action === 'restore'
      ? 'Восстановить сейчас'
      : kind === 'memory_scope'
        ? 'Удалить скоуп и очистить LongMemory'
        : deleteNow
          ? 'Удалить сейчас'
          : 'Пометить на удаление';
  const isDeleteDisabled =
    action === 'restore'
      ? saving
      : isPlatformDefault || saving || hasBlockers || !hasAllAcks;
  const dialogSize: 'md' | 'half' | 'lg' | 'xl' = 'lg';
  const dialogTitle =
    action === 'restore'
      ? `Восстановление: ${entityLabel}`
      : `Удаление: ${entityLabel}`;
  const dialogMessage =
    action === 'restore'
      ? 'Проверьте зависимые элементы перед восстановлением.'
      : kind === 'memory_scope'
        ? 'Записи LongMemory этого скоупа будут удалены. Документы останутся в коллекциях, но после переиндексации больше не будут индексироваться в LongMemory.'
        : 'Выберите режим удаления и проверьте последствия.';
  const groupTitles = action === 'restore' ? RESTORE_GROUP_TITLE : GROUP_TITLE;

  const handleConfirm = async () => {
    setSaving(true);
    setError('');
    try {
      const report =
        action === 'restore'
          ? await lifecycleApi.restoreEntity(kind, entityId)
          : await lifecycleApi.deleteEntity(kind, entityId, {
              mode: deleteNow ? 'hard' : 'soft',
              force: deleteNow,
              cascade: deleteDependents,
              retention_days: !deleteNow ? retentionDays : undefined,
            });
      onSuccess(report);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setError(
          typeof e.details === 'string'
            ? e.details
            : action === 'restore'
              ? 'Восстановление заблокировано зависимостями'
              : 'Удаление заблокировано зависимостями'
        );
      } else {
        setError(
          e instanceof Error
            ? e.message
            : action === 'restore'
              ? 'Не удалось выполнить восстановление'
              : 'Не удалось выполнить удаление'
        );
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <ConfirmDialog
      open={open}
      title={dialogTitle}
      confirmLabel={confirmLabel}
      cancelLabel="Отмена"
      variant={action === 'restore' ? 'info' : 'danger'}
      size={dialogSize}
      confirmDisabled={isDeleteDisabled || loadingDeps}
      confirmLoading={saving}
      onConfirm={handleConfirm}
      onCancel={onCancel}
      message={dialogMessage}
    >
      <div className={styles.stack}>
        {action === 'delete' && kind !== 'memory_scope' && (
          <div className={styles.section}>
            <div className={styles.sectionTitle}>Режим удаления</div>
            <label className={styles.modeCheckbox}>
              <input
                type="checkbox"
                checked={deleteNow}
                onChange={e => setDeleteNow(e.target.checked)}
              />
              <span>Удалить сейчас</span>
            </label>
            {!deleteNow && (
              <label className={`${styles.fieldRow} ${styles.fieldRowInline}`}>
                <span className={styles.label}>Срок хранения (дней)</span>
                <input
                  className={styles.input}
                  type="number"
                  min={0}
                  max={3650}
                  value={retentionDays}
                  onChange={e => setRetentionDays(Number(e.target.value || 14))}
                />
                <span className={styles.hint}>
                  Через сколько дней GC удалит запись окончательно
                </span>
              </label>
            )}
            <label className={styles.modeCheckbox}>
              <input
                type="checkbox"
                checked={deleteDependents}
                onChange={e => setDeleteDependents(e.target.checked)}
              />
              <span>
                {deleteNow
                  ? 'Удалить зависимую память и связи'
                  : 'Пометить зависимую память на удаление'}
              </span>
            </label>
          </div>
        )}

        {action === 'restore' && (
          <div className={styles.section}>
            <div className={styles.sectionTitle}>Режим восстановления</div>
            <div className={styles.depMeta}>
              Будут восстановлены только сущности в состоянии deprecated.
              Удалённые записи восстановить нельзя.
            </div>
          </div>
        )}

        {action === 'delete' && isPlatformDefault && (
          <div className={styles.warningBox}>
            Нельзя удалить рабочую группу платформы по умолчанию
          </div>
        )}

        <div className={`${styles.section} ${styles.depsSection}`}>
          <div className={styles.hardHeaderRow}>
            <div className={styles.sectionTitle}>
              {action === 'restore'
                ? 'Что будет восстановлено'
                : 'Последствия удаления сейчас'}
            </div>
          </div>
          {loadingDeps && (
            <div className={styles.depMeta}>Загрузка зависимостей...</div>
          )}
          {!loadingDeps && renderGroups.length === 0 && (
            <div className={styles.depMeta}>Зависимости не найдены</div>
          )}
          {!loadingDeps && renderGroups.length > 0 && (
            <div className={styles.groupsRow}>
              {renderGroups.map(({ groupType, entries, total }) => {
                const tree = buildGroupTree(entries);

                return (
                  <div key={groupType} className={styles.groupWrap}>
                    <div
                      className={`${styles.groupCard} ${styles[`group_${groupType}`]} ${groupType === 'blocker' ? styles.groupBlocker : ''}`}
                    >
                      <div className={styles.groupHeader}>
                        <span className={styles.groupTitle}>
                          {groupTitles[groupType] ?? groupType}
                        </span>
                        <strong className={styles.groupTotal}>{total}</strong>
                      </div>
                      <div className={styles.groupBody}>
                        <AccordionTree nodes={tree} />
                      </div>
                    </div>
                    {action === 'delete' && (
                      <label className={styles.groupAck}>
                        <input
                          type="checkbox"
                          checked={
                            groupType === 'blocker'
                              ? true
                              : ack[groupType] === true
                          }
                          onChange={e => {
                            if (groupType === 'blocker') return;
                            setAck(prev => ({
                              ...prev,
                              [groupType]: e.target.checked,
                            }));
                          }}
                          disabled={groupType === 'blocker'}
                        />
                        <span>
                          {groupType === 'blocker'
                            ? 'Требует устранения блокера'
                            : groupAckLabel(groupType)}
                        </span>
                      </label>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {error && <div className={styles.error}>{error}</div>}
      </div>
    </ConfirmDialog>
  );
}
