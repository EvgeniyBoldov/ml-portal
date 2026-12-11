# FINDINGS

Журнал находок, обнаруженных в ходе работ над проектом. **Записывается только то,
что чинится правкой кода**: баги кода и блокирующие задачу вещи, которые нельзя
решить конфигурацией/деплоем/UI. Инсталляционные/деплойные нюансы и настройки UI
сюда не заносятся (примеры — в `scripts/chat_bot_experiment/README.md`);
нестабильность вывода моделей тоже не баг кода. Код правится только по
отдельному решению (не автоматически).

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

---

## 2026-12-11 · Remote data-инстанс с `access_via` требует непустой URL, который не используется

**Суть.** `create_instance` (`apps/api/src/app/services/tool_instance_service.py`,
стр. 219–220) требует непустой `url` для любого remote-инстанса:

```python
if placement == InstancePlacement.REMOTE.value and not (url or "").strip():
    raise ToolInstanceError("Remote instances require non-empty url")
```

Проверка выполняется **независимо** от `access_via_instance_id`. Для data-инстанса
подтипа `api`, привязанного к MCP-провайдеру через `access_via`, URL фактически
нигде не используется:

- выполнение инструментов идёт через провайдера (`operation_builder.py`:
  `provider_for_target = provider`, транспорт/креды — у MCP-инстанса);
- health-check `_check_api_connector`
  (`apps/api/src/app/services/tool_instance/health_service.py`, стр. 249–305)
  проверяет только непустоту URL data-инстанса, а реальный зонд —
  `mcp_list_tools(provider_url)` у провайдера (`api_endpoint_probed: False`).

**Влияние.** Пользователь, создающий data-коннектор «через MCP» в UI, обязан
ввести URL-заглушку. Тултип поля URL вводит в заблуждение («Платформа шлёт
запросы к этому адресу») — для такой схемы запросы уходят на URL провайдера.

**Статус.** Не исправлено (вне текущего скоупа, по решению). Варианты:
(а) не требовать URL при заданном `access_via_instance_id`;
(б) уточнить тултип для data-инстансов с `access_via`.

---

## 2026-12-11 · Трейс чат-рана есть на бэкенде, но во фронте не показывается (UI-пробел)

**Суть.** Бэкенд отдаёт полный персистентный трейс чат-рана:
`GET /admin/runtime-runs` (список ранов по `run_start`/`origin=chat`) и
`GET /admin/runtime-runs/{run_id}` (все `runtime_execution_events` рана,
`api/v1/routers/admin/runtime_runs.py`). **Фронт эти эндпоинты не вызывает**:
grep по `apps/web/src` на `runtime-runs|runtimeRuns|runtime_runs` — 0 совпадений.

**Что во фронте есть вместо этого.**
- Живой прогресс чата: карточка `ChatRunStatus` (`domains/chat/components/`) —
  статус + последние 2 этапа + раскрываемая история (10), по SSE
  `/chats/{chatId}/runs/{runId}/events` (`chat/messages.py`, стр. 412; только
  для observable-ранов).
- `/admin/agent-runs` + `/admin/agent-runs/:id` (`AgentRunsPage`/`AgentRunPage`,
  трейс `ExecutionTrace`+`TraceInspector`, кнопка «Скачать лог») — но только
  **agent_execution**-события (`runtime_event_journal_service.py`, стр. 68–92).
  Чат-ран, упавший до запуска агента (например, planner-провал), туда не попадает.
- `/admin/audit` (`AuditPage`) — аудит админ-действий (CRUD), не рантайм-трейс.

**Влияние.** Полный трейс чат-рана (preflight/planner LLM-вызовы, ошибки
schema_validation, synthesis-fallback) в UI не посмотреть — только через API
(`/admin/runtime-runs/{run_id}`) или напрямую в БД (`runtime_execution_events`).
Для отладки чат-сценариев это заметно: страница «Запуски агентов» пустая, хотя
ран в БД есть.

**Статус.** Исправлено 2026-12-11 по явному запросу пользователя («давай добавим
с минимальными правками страничку для просмотра»): добавлены страницы
`/admin/chat-runs` (список) и `/admin/chat-runs/:id` (трейс) под уже готовый
бэкенд `/admin/runtime-runs`. Бэкенд не менялся. Подробности — FIXED.md, раздел J.

---

## 2026-12-11 · Смена MCP-аннотаций риска не применяется при рескане: `coalesce` блокирует обновление

**Суть.** При рескане `ToolDiscoveryService._upsert` (tool_discovery_service.py,
стр. 574–604) для существующей строки ставит
`risk_level = coalesce(DiscoveredTool.risk_level, effective_risk)` — любое
существующее ненулевое значение побеждает новое. При этом в схеме
`discovered_tools` **нет признака «ручное vs аннотационное» происхождение**
(единственная колонка `risk_level`), поэтому `coalesce` не может отличить
ручной override оператора от устаревшего значения, выведенного из аннотаций
предыдущего скана.

**Воспроизведение (2026-12-11, dcplaner).** Тулз `search_job_cards` изначально
был аннотирован `readOnlyHint=True` → скан 02:52 записал `risk_level='safe'`.
Пользователь сменил в dcplaner на `destructiveHint=True, read_only_hint=False`
и сделал рескан (03:57, `updated_at` обновился — скан прошёл). Проверка живого
MCP-ответа (read-only скрипт в api-контейнере): dcplaner отдаёт
`{"destructiveHint": true, "readOnlyHint": false}` → `parse_discovered_operation`
→ `reported_risk_level='destructive'` → `_normalize_policy_risk` → `risky`.
Но `coalesce('safe', 'risky') = 'safe'` — в БД осталось `safe`.

**Влияние.** Рантайм читает именно колонку БД: `ToolResolver.resolve`
(tool_resolver.py, стр. 151–161) — `stored_risk` приоритетнее всего остального;
MCP-тулз без `safe`/`risky` вообще исключается из рантайма. Устаревший `safe`
означает, что тулз, помеченный в dcplaner как destructive, продолжит исполняться
**без confirmation-gate** (`operation_is_risky = resolution.risk_level != "safe"`,
operation_builder.py стр. 142). То есть смена аннотаций на стороне MCP-сервера
не доезжает до политики безопасности платформы.

**Варианты исправления (код).** A) колонка `risk_level_source`
(manual/discovery): `coalesce` сохраняет только manual; B) отдельная колонка
`risk_level_override` для ручных значений, рескан всегда перезаписывает
производный `risk_level`; C) минимально: при рескане перезаписывать
`risk_level`, если новое значение отличается от выведенного из текущих
аннотаций, а старое совпадает с предыдущим производным (требует хранения
предыдущей аннотации — сложно). Предпочтительнее A или B.

**Статус.** Не исправлено (код по находкам не меняется без явного заказа).