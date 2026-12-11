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

**Побочное наблюдение (не баг).** Статус API-коллекции без схемы отображается как
`created` / `no_schema_discovered` (`collection/status_snapshot_service.py`,
стр. 64–89), но рантайм это **не блокирует**: `OperationRouter` пропускает
коллекции только по `readiness_reason` инстанса (`operation_router.py`,
стр. 131–137), а статус-снапшот используется лишь для readiness-DTO
(стр. 142, 176–182). Тулзы API-коллекции резолвятся из каталога инструментов
MCP-провайдера, схема не нужна. Отображаемый статус может смущать администратора.

---

## 2026-12-11 · Первый реальный чат-ход упал на стадии planning: planner-модель возвращает пустой tool_call

**Суть.** Ход «Найди работы по тикету CRQ000003792068» (чат `0cc124af`,
run `00000000-0000-4000-8000-de8daff7aa00`) завершился `failed` /
`runtime_execution_failed` **до запуска любого агента**. Planner-LLM
(роль `planner`, модель `llm.chat.default` → `qwen4-35b`, temp 0.2) на всех
3 попытки вернула `{"tool_call":{},"kind":"tool_call"}` — пустой payload.

**Доказательства.**
- Логи API: `StructuredLLMCall schema mismatch role=SystemLLMRoleType.PLANNER
  attempt=1..3: schema validation failed: [{"path": "$.tool_call.tool",
  "type": "missing"}, {"path": "$.tool_call.arguments", "type": "missing"}]`.
- `runtime_execution_events`: seq 26–37 (3 × llm_request/llm_response
  `schema_validation` → `protocol_retry` → `planner_iteration_end`
  `failure_code=planner_execution_failed`), seq 38 `plan_failed`
  (`initial_planning_failed`).
- Схема `PlannerStep` (`runtime/planner/response_contract.py`, стр. 63–99):
  при `kind=tool_call` payload `tool_call` (MemoryToolCall) обязателен с
  полями `tool`/`arguments`; для задачи такого типа верным решением был бы
  `kind=proposal` с делегированием агенту.
- Подключение при этом **сработало**: RBAC-фильтр планировщика
  `allowed: ['dcplaner-expert']` (единственный кандидат), агент виден в
  `access_snapshot` с корректным short_info.

**Влияние.** Агент `dcplaner-expert` не запускался, MCP-вызовов ноль
(ни одного `tool_call`-события). Сообщение, которое увидел пользователь,
сгенерировал fallback-synthesis (`synthesis_run`, seq 39–49, purpose
`final_answer`) — текст без данных. UI показывает уведомление о сбое, но сам
текст выглядит как содержательный ответ («список связанных работ не
получен…»), что может вводил в заблуждение.

**Статус.** Не исправлено (проблема модели/конфигурации, не баг кода).
Варианты: (а) повторить вопрос — возможно, транзиентно; (б) назначить роли
`planner` модель с более стабильным structured output (System LLM Roles;
сейчас в `models` единственная запись `qwen4-35b`).

**Побочное наблюдение (robustness, не баг).** `PlannerStep.accept_legacy_proposal`
(`response_contract.py`, стр. 101–132) восстанавливает решение, когда модель
опускает дискриминатор `kind`, но **не** восстанавливает пустой payload `{}`:
`{"tool_call":{},"kind":"tool_call"}` уходит в `schema_validation` без
нормализации. Для reasoning-модели с ~700 reasoning-токенами на ход
(`completion_tokens=715, reasoning_tokens=703`) Degenerate-вывод повторялся
3 раза подряд.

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
  Чат-ран, упавший до запуска агента (как planning-провал выше), туда не попадает.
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