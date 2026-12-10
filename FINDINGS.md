# FINDINGS

Журнал находок, обнаруженных в ходе работ над проектом: баги, расхождения
«ORM-модель ↔ реальная схема БД», технический долг. Файл ведётся для отслеживания;
код правится только по отдельному решению (не автоматически).

Формат записи: `дата · заголовок` → суть → доказательства → влияние → статус / варианты.

---

## 2026-12-10 · discovered_tools: FK объявлены в модели, но отсутствуют в схеме БД (migration drift)

**Суть.** ORM-модель `apps/api/src/app/models/discovered_tool.py` объявляет внешние
ключи, которых **нет** в реальной схеме PostgreSQL:

| Колонка | Объявлено в модели | В живой БД |
|---|---|---|
| `provider_instance_id` | `ForeignKey("tool_instances.id", ondelete="CASCADE")` (стр. 55–60) | нет FK, только индекс |
| `tool_id` | `ForeignKey("tools.id", ondelete="SET NULL")` (стр. 42–48) | нет FK, только индекс |

**Доказательства.**
- `SELECT ... FROM pg_constraint WHERE conrelid='discovered_tools'::regclass AND contype='f'` → **0 строк** (ни одного FK у таблицы).
- Initial-миграция `apps/api/src/app/migrations/versions/7ac97d34b0aa_initial_migration.py` (стр. 456–477) создаёт обе колонки как обычные `sa.UUID()` + индексы, **без `create_foreign_key`**.
- Последующие миграции (0170, 0207, 0208, 0209) трогали только `risk_level` / `result_delivery` / check-констрейнты, FK не добавляли.

**Влияние.** При удалении MCP-провайдера (`tool_instances`) каскад на уровне БД не
срабатывает — Postgres'у нечего каскадировать. Строки `discovered_tools` остаются
сиротами. Рескан (`_delete_inactive_tools`) их не чистит: он пропускает тулзы с
заполненным `risk_level` (у dcplaner-тулзов risk_level проставлен из аннотаций).
DELETE-эндпоинта и UI-кнопки для discovered tools нет — только список.

**Текущее состояние (временно, уже в коде).** В `delete_instance`
(`apps/api/src/app/services/tool_instance_service.py`) добавлен явный `DELETE`
discovered_tools провайдера перед удалением инстанса (+ тест
`test_delete_instance_removes_its_discovered_tools`). Работает независимо от схемы БД.
Сироты за раз почищены ручным SQL (удалено 4 строки dcplaner: `ping`,
`search_job_cards`, `search_time_slots`, `discard_timeslot`).

**Варианты proper-фикса (решение НЕ принято, пока ничего не меняем).**
- **(а)** оставить явное удаление в сервисе (как сейчас) — работает вне зависимости от схемы;
- **(б)** миграция, добавляющая недостающие FK (`provider_instance_id → tool_instances.id
  ON DELETE CASCADE`, `tool_id → tools.id ON DELETE SET NULL`); тогда каскад работает на
  уровне БД, а явный `DELETE` в коде становится избыточным (можно убрать).
- Чистый вариант — (б) + убрать ручной delete, раз модель уже декларирует каскад. Но это
  изменение схемы, поэтому отложено по решению.

**Побочное наблюдение (стиль, не баг).** В `tool_instance_service.py` импорты
(`sqlalchemy.select/delete/update`, `DiscoveredTool`) расположены **внутри методов** —
это существующее соглашение файла (так уже было в `_invalidate_discovered_tools` и в
оригинальном `delete_instance`). Объективной необходимости нет: циклического импорта
не возникает — модель `Collection` уже импортирована наверху (стр. 25), а
`discovered_tool.py` не импортирует сервисы (`tool_instance` тянется только под
`TYPE_CHECKING`). Можно вынести наверх; пока не меняем.

---

## 2026-12-10 · Tenant cascade: в `delete_collection` передаётся id коллекции вместо slug

**Суть.** `apps/api/src/app/services/lifecycle_admin_service.py` (ветка каскадного
удаления tenant, стр. 417–428) выбирает `Collection.id` (UUID) и передаёт его в
`delete_collection(coll_id)`, хотя метод ожидает **slug** (внутри вызывает
`get_by_slug`). Исключение проглатывается `except Exception: pass` (стр. 427–428).

```python
collection_ids_result = await self.session.execute(
    select(Collection.id).where(Collection.tenant_id == entity_id)   # id, не slug
)
collection_ids = [r for r in collection_ids_result.scalars()]
for coll_id in collection_ids:
    try:
        await collection_service.delete_collection(coll_id)          # ждёт slug
        ...
    except Exception:
        pass                                                          # глотает ошибку
```

**Влияние.** При каскадном удалении tenant коллекции фактически **не удаляются
вообще** (ошибка тихая). Latent-баг: путь удаления tenant не используется в текущих
задачах, поэтому не проявляется.

**Статус.** Не исправлено (вне текущего скоупа, по решению). Возможный фикс:
выбирать `Collection.slug` вместо `Collection.id` и передавать slug в
`delete_collection` (+ обновить тест
`test_hard_delete_tenant_cascade_deletes_users_collections_sandboxes`).